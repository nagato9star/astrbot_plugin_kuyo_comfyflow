"""Chinese character-name lookup with a small local index and cached references.

Names: Jannchie/danbooru-tag-index's wiki-name selection and reviewed corrections.
Appearance: AnimaDex's public JSON gallery API. These sources are kept separate.
No post/image downloads or query-time LLM translation are used.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import time
import unicodedata
from pathlib import Path
from typing import Any

import httpx

NAME_ROOT = "https://raw.githubusercontent.com/Jannchie/danbooru-tag-index/master/data/translations/"
NAME_MIRROR_ROOT = "https://cdn.jsdelivr.net/gh/Jannchie/danbooru-tag-index@master/data/translations/"
NAME_FILES = ("character_official.json", "character_manual.json", "zh_rejected.json")
MAX_BYTES = 4 * 1024 * 1024


def normalize_name(value: str) -> str:
    value = unicodedata.normalize("NFKC", str(value)).casefold().strip()
    return "_".join(value.replace("\\(", "(").replace("\\)", ")").split())


def _tags(value: Any) -> list[str]:
    values = (
        value
        if isinstance(value, list)
        else str(value or "").replace("，", ",").split(",")
    )
    return list(
        dict.fromkeys(
            str(v).strip() for v in values if isinstance(v, str) and v.strip()
        )
    )[:32]


def name_entries(official: dict, manual: dict, rejected: dict) -> list[dict]:
    """Reject known bad names while keeping the canonical tag available for search."""
    entries = []
    for tag, value in official.items():
        if not isinstance(tag, str) or not isinstance(value, dict):
            continue
        labels = [
            value.get(language) for language in ("zh_hans", "zh_hant", "ja", "ko")
        ]
        bad = normalize_name(rejected.get(tag, ""))
        names = [
            s
            for s in labels
            if isinstance(s, str) and s.strip() and normalize_name(s) != bad
        ]
        entries.append(
            {"tag": tag, "names": names, "source": "中文名字索引（Wiki 别名选取）"}
        )
    by_tag = {entry["tag"]: entry for entry in entries}
    for tag, label in manual.items():
        if not isinstance(tag, str) or not isinstance(label, str) or not label.strip():
            continue
        entry = by_tag.setdefault(tag, {"tag": tag, "names": []})
        # A correction replaces previous Chinese names, preserving other languages.
        entry["names"] = [
            name
            for name in entry["names"]
            if not any("\u4e00" <= c <= "\u9fff" for c in name)
        ]
        entry["names"].insert(0, label)
        entry["source"] = "中文名字索引（人工校订）"
    return list(by_tag.values())


class CharacterTagLookup:
    def __init__(
        self,
        data_dir: Path,
        *,
        danbooru=None,
        enabled: bool = True,
        names_file: str = "",
        aliases: list[dict] | None = None,
        reference_url: str = "https://animadex.net",
        timeout: float = 6.0,
        cache_hours: float = 168.0,
    ) -> None:
        self.cache_path = Path(data_dir) / "character_tags.json"
        self.danbooru = danbooru
        self.enabled = enabled
        self.names_file = Path(names_file).expanduser() if names_file else None
        self.aliases = aliases or []
        self.reference_url = reference_url.rstrip("/")
        self.timeout = max(1.0, min(float(timeout), 30.0))
        self.ttl = max(60.0, float(cache_hours) * 3600)
        self.entries: list[dict] = []
        self.base_entries: list[dict] = []
        self.exact: dict[str, list[dict]] = {}
        self.overrides: dict[str, list[dict]] = {}
        self.details: dict[str, dict] = {}
        self.loaded = False
        self.loaded_at = 0.0
        self.file_stamp = None
        self._names_task: asyncio.Task | None = None
        self._detail_tasks: dict[str, asyncio.Task] = {}
        self._misses: dict[str, float] = {}
        self._remote_names: dict[str, tuple[float, list[dict]]] = {}
        self._retry_at = 0.0
        self._write_lock = asyncio.Lock()
        self._client: httpx.AsyncClient | None = None
        self._index([])

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self.timeout,
                follow_redirects=True,
                headers={"User-Agent": "AstrBot-ComfyUIDirect/character-lookup"},
            )
        return self._client

    async def _json(self, url: str, params: dict | None = None) -> Any:
        async with self.client.stream("GET", url, params=params) as response:
            response.raise_for_status()
            chunks = bytearray()
            async for chunk in response.aiter_bytes():
                chunks.extend(chunk)
                if len(chunks) > MAX_BYTES:
                    raise ValueError("角色数据响应过大")
            return json.loads(chunks)

    def _index(self, entries: list[dict]) -> None:
        self.base_entries = [
            copy.deepcopy(entry)
            for entry in entries
            if isinstance(entry, dict)
            and isinstance(entry.get("tag"), str)
            and isinstance(entry.get("names", []), list)
        ]
        merged = {entry["tag"]: copy.deepcopy(entry) for entry in self.base_entries}
        override_tags: dict[str, set[str]] = {}
        for row in self.aliases:
            if not isinstance(row, dict) or not row.get("name") or not row.get("tag"):
                continue
            tag = normalize_name(row["tag"])
            entry = merged.setdefault(tag, {"tag": tag, "names": []})
            entry["names"] = list(
                dict.fromkeys([str(row["name"]).strip(), *entry.get("names", [])])
            )
            entry["source"] = "配置别名"
            override_tags.setdefault(normalize_name(row["name"]), set()).add(tag)
            if row.get("appearance_tags"):
                entry["appearance_tags"] = _tags(row["appearance_tags"])
        self.entries = list(merged.values())
        self.overrides = {
            name: [merged[tag] for tag in tags] for name, tags in override_tags.items()
        }
        self.exact = {}
        self._search_index: list[tuple[tuple[str, ...], dict]] = []
        for entry in self.entries:
            entry.setdefault("source", "本地角色名字库")
            names = {
                normalize_name(name)
                for name in [entry["tag"], *entry.get("names", [])]
                if isinstance(name, str)
            }
            self._search_index.append((tuple(names), entry))
            for name in names:
                self.exact.setdefault(name, []).append(entry)

    async def _persist(self) -> None:
        async with self._write_lock:
            payload = {
                "version": 1,
                "loaded_at": self.loaded_at,
                "entries": self.base_entries,
                "details": self.details,
            }

            def write():
                text = json.dumps(payload, ensure_ascii=False)
                self.cache_path.parent.mkdir(parents=True, exist_ok=True)
                temporary = self.cache_path.with_suffix(".tmp")
                temporary.write_text(text, encoding="utf-8")
                os.replace(temporary, self.cache_path)

            try:
                await asyncio.to_thread(write)
            except OSError:
                pass  # The in-memory lookup remains usable on a read-only filesystem.

    async def _download_names_file(self, name: str) -> dict | None:
        """单个文件失败时改走同一数据集的镜像。"""
        for root in (NAME_ROOT, NAME_MIRROR_ROOT):
            try:
                async with asyncio.timeout(self.timeout):
                    data = await self._json(root + name)
                if isinstance(data, dict):
                    return data
            except (httpx.HTTPError, ValueError, TimeoutError):
                continue
        return None

    async def _load_names(self, allow_download: bool = True) -> None:
        if not self.loaded:
            try:
                cached = await asyncio.to_thread(
                    lambda: json.loads(self.cache_path.read_text(encoding="utf-8"))
                )
                if cached.get("version") == 1 and isinstance(
                    cached.get("entries"), list
                ):
                    await asyncio.to_thread(self._index, cached["entries"])
                    self.details = (
                        cached.get("details", {})
                        if isinstance(cached.get("details"), dict)
                        else {}
                    )
                    self.loaded_at = float(cached.get("loaded_at", 0))
            except (OSError, ValueError, TypeError, AttributeError):
                pass
            self.loaded = True
            if not self.entries:
                self._index([])
        if self.names_file:
            try:
                stamp = self.names_file.stat().st_mtime_ns
                if stamp != self.file_stamp:
                    data = await asyncio.to_thread(
                        lambda: json.loads(self.names_file.read_text(encoding="utf-8"))
                    )
                    if isinstance(data, list):
                        entries = data
                    elif isinstance(data, dict):
                        entries = name_entries(data, {}, {})
                    else:
                        return
                    await asyncio.to_thread(self._index, entries)
                    self.file_stamp = stamp
            except (OSError, ValueError, TypeError):
                pass
            return
        if (
            not allow_download
            or not self.enabled
            or time.time() - self.loaded_at < self.ttl
            or time.monotonic() < self._retry_at
        ):
            return
        self._retry_at = time.monotonic() + 60
        data = await asyncio.gather(*(self._download_names_file(name) for name in NAME_FILES))
        if not all(isinstance(item, dict) for item in data):
            return
        entries = await asyncio.to_thread(name_entries, *data)
        if not entries:
            return
        await asyncio.to_thread(self._index, entries)
        self.loaded_at = time.time()
        await self._persist()

    async def _ensure_names(self) -> None:
        if self._names_task is None or self._names_task.done():
            self._names_task = asyncio.create_task(self._load_names())
        # A cancelled caller must not cancel the refresh shared by other lookups.
        await asyncio.shield(self._names_task)

    async def _animadex_reference(self, tag: str) -> dict | None:
        try:
            async with asyncio.timeout(self.timeout):
                data = await self._json(
                    self.reference_url + "/api/characters/search", {"q": tag, "page": 1}
                )
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, TypeError, TimeoutError):
            return None
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            return None
        rows = [
            row
            for row in data["results"]
            if isinstance(row, dict)
            and normalize_name(row.get("slug", "")) == normalize_name(tag)
        ]
        if len(rows) != 1:
            return None
        row = rows[0]
        return {
            "appearance_source": "AnimaDex 角色样例",
            "appearance_tags": _tags(row.get("tags")),
            "trigger": str(row.get("trigger") or ""),
            "copyright": str(row.get("copyright") or ""),
        }

    async def _wiki_reference(self, tag: str) -> tuple[list[str], str]:
        wiki_details = getattr(self.danbooru, "character_wiki_details", None)
        wiki_tags = getattr(self.danbooru, "character_wiki_appearance", None)
        if wiki_details is None and wiki_tags is None:
            return [], ""
        try:
            async with asyncio.timeout(self.timeout):
                if wiki_details is not None:
                    data = await wiki_details(tag)
                    if isinstance(data, dict):
                        return _tags(data.get("tags")), str(data.get("summary") or "").strip()
                    return [], ""
                return _tags(await wiki_tags(tag)), ""
        except (httpx.HTTPError, ValueError, TypeError, TimeoutError):
            return [], ""

    async def _reference(self, tag: str) -> dict | None:
        try:
            has_wiki = (
                getattr(self.danbooru, "character_wiki_details", None) is not None
                or getattr(self.danbooru, "character_wiki_appearance", None) is not None
            )
            if has_wiki:
                animadex_detail, (wiki_tags, wiki_summary) = await asyncio.gather(
                    self._animadex_reference(tag),
                    self._wiki_reference(tag),
                )
            else:
                animadex_detail = await self._animadex_reference(tag)
                wiki_tags, wiki_summary = [], ""

            detail = dict(animadex_detail or {})
            animadex_tags = list(detail.get("appearance_tags") or [])
            if wiki_tags:
                merged: list[str] = []
                seen_norm: set[str] = set()
                for t in [*wiki_tags, *animadex_tags]:
                    nk = normalize_name(t)
                    if nk and nk not in seen_norm:
                        seen_norm.add(nk)
                        merged.append(t)
                detail["appearance_tags"] = merged[:32]
                detail["appearance_source"] = (
                    "AnimaDex + Danbooru 角色 Wiki" if animadex_tags else "Danbooru 角色 Wiki"
                )
            if wiki_summary:
                detail["appearance_summary"] = wiki_summary
            if has_wiki:
                detail["wiki_enriched"] = True
            if not detail or (not detail.get("appearance_tags") and not detail.get("appearance_summary") and not detail.get("copyright") and not detail.get("trigger")):
                return None
            detail.update(saved_at=time.time(), reference_url=self.reference_url)
            self.details[tag] = detail
            if len(self.details) > 512:
                oldest = min(self.details, key=lambda key: self.details[key].get("saved_at", 0))
                self.details.pop(oldest, None)
            await self._persist()
            return detail
        finally:
            self._misses[tag] = time.monotonic()
            if len(self._misses) > 512:
                self._misses.pop(next(iter(self._misses)))

    async def _get_reference(self, tag: str) -> dict | None:
        cached = self.details.get(tag)
        has_wiki = (
            getattr(self.danbooru, "character_wiki_details", None) is not None
            or getattr(self.danbooru, "character_wiki_appearance", None) is not None
        )
        if (
            isinstance(cached, dict)
            and cached.get("reference_url") == self.reference_url
            and time.time() - cached.get("saved_at", 0) < self.ttl
            and (cached.get("appearance_tags") or cached.get("appearance_source") or not has_wiki)
            and (not has_wiki or cached.get("wiki_enriched"))
        ):
            return copy.deepcopy(cached)
        if not self.reference_url or time.monotonic() - self._misses.get(tag, -60) < 60:
            return None
        task = self._detail_tasks.get(tag)
        if task is None:
            task = asyncio.create_task(self._reference(tag))
            self._detail_tasks[tag] = task
            task.add_done_callback(lambda done: self._detail_tasks.pop(tag, None))
        return await asyncio.shield(task)

    async def lookup(self, query: str, limit: int = 5, *, include_appearance: bool = True) -> dict:
        query = str(query).strip()[:160]
        key = normalize_name(query)
        if not key:
            return {"query": query, "matches": []}
        limit = max(1, min(int(limit or 5), 8))
        if key not in self.overrides:
            await self._ensure_names()
        elif not self.loaded:
            # Read a previous cache before fetching a configured alias's reference.
            # This avoids replacing an existing name index with an empty index.
            await self._load_names(allow_download=False)
        matches = self.overrides.get(key) or self.exact.get(key, [])
        exact = bool(matches)
        local_partial: list[dict] = []
        if not exact:
            search_index = getattr(self, "_search_index", None)
            if search_index:
                local_partial = [
                    entry
                    for norm_names, entry in search_index
                    if any(key in name for name in norm_names)
                ]
            else:
                local_partial = [
                    entry
                    for entry in self.entries
                    if any(
                        key in normalize_name(name)
                        for name in [entry["tag"], *entry.get("names", [])]
                    )
                ]
        if not exact and self.danbooru is not None:
            cached = self._remote_names.get(key)
            if cached and time.monotonic() - cached[0] < 60:
                remote_matches = copy.deepcopy(cached[1])
            else:
                try:
                    async with asyncio.timeout(self.timeout):
                        # Keep enough candidates to detect ambiguity even with limit=1.
                        remote_matches = await self.danbooru.character_candidates(query, 8)
                except (httpx.HTTPError, ValueError, TimeoutError):
                    remote_matches = []
                self._remote_names[key] = (time.monotonic(), copy.deepcopy(remote_matches))
                if len(self._remote_names) > 512:
                    self._remote_names.pop(next(iter(self._remote_names)))
            if remote_matches:
                # Only exact aliases are learned; partial searches stay candidates.
                exact_matches = [
                    entry
                    for entry in remote_matches
                    if any(
                        key == normalize_name(name)
                        for name in [entry["tag"], *entry.get("names", [])]
                    )
                ]
                if exact_matches:
                    matches, exact = exact_matches, True
                    merged = {
                        entry["tag"]: copy.deepcopy(entry)
                        for entry in self.base_entries
                    }
                    for entry in matches:
                        previous = merged.get(entry["tag"], {})
                        merged[entry["tag"]] = {
                            **entry,
                            "names": list(
                                dict.fromkeys(
                                    [
                                        *previous.get("names", []),
                                        *entry.get("names", []),
                                    ]
                                )
                            ),
                        }
                    await asyncio.to_thread(self._index, list(merged.values()))
                    await self._persist()
                else:
                    seen_tags = {entry["tag"] for entry in remote_matches}
                    matches = [*remote_matches, *(e for e in local_partial if e["tag"] not in seen_tags)]
            else:
                matches = local_partial
        elif not exact:
            matches = local_partial
        matches = sorted(matches, key=lambda entry: (len(entry["tag"]), entry["tag"]))
        total = len(matches)
        selected = copy.deepcopy(matches[:limit])
        if include_appearance and total == 1 and exact:
            entry = selected[0]
            if not entry.get("appearance_tags"):
                detail = await self._get_reference(entry["tag"])
                if detail:
                    entry.update(detail)
                    entry.setdefault("appearance_source", "AnimaDex 角色样例")
            else:
                entry["appearance_source"] = "配置／本地角色库"
        return {
            "query": query, "matches": selected, "total": total, "exact": exact,
            "index_unavailable": self.enabled and not self.base_entries,
        }

    async def close(self) -> None:
        tasks = [
            task
            for task in [self._names_task, *self._detail_tasks.values()]
            if task and not task.done()
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._client is not None:
            await self._client.aclose()
            self._client = None


_OUTFIT_TAG_RE = re.compile(
    r"(?:^|[\s_-])(?:"
    r"dress|skirt|shirt|blouse|jacket|coat|hoodie|sweater|cardigan|vest|blazer|"
    r"uniform|sailor|kimono|yukata|cheongsam|qipao|armor|cape|cloak|robe|apron|"
    r"pants|shorts|jeans|leggings|tights|pantyhose|stockings|thighhighs|kneehighs|socks|"
    r"boots|shoes|sandals|heels|loafers|slippers|sneakers|footwear|"
    r"hat|cap|beret|hood|helmet|veil|bonnet|visor|"
    r"necktie|bowtie|scarf|choker|collar|gloves|gauntlets|mittens|belt|suspenders|sash|"
    r"bikini|swimsuit|lingerie|bra|panties|bodysuit|leotard|maid|garter|sleeves"
    r")(?:$|[\s_-])",
    re.IGNORECASE,
)


def _split_identity_and_outfit_tags(tags: list[str]) -> tuple[list[str], list[str]]:
    """将固有体貌特征与默认服饰词分开，防止用户指定换装时混入原版服装。"""
    identity: list[str] = []
    outfit: list[str] = []
    for tag in tags:
        spaced = str(tag).replace("_", " ").strip()
        if _OUTFIT_TAG_RE.search(spaced):
            outfit.append(tag)
        else:
            identity.append(tag)
    return identity, outfit


def format_character_result(result: dict) -> str:
    matches = result.get("matches") or []
    if not matches:
        if result.get("index_unavailable"):
            return f"角色查询暂不可用：{result['query']}。名字索引尚未就绪，在线兜底也没有确认到角色。可稍后重试或使用已核实的 tag。"
        return f"未找到角色：{result['query']}。可换日文／英文名，或在 character_aliases 中添加已核实的映射。"
    if result.get("total", len(matches)) > 1 or not result.get("exact"):
        lines = [
            f"【角色候选 {result['query']}】共 {result.get('total', len(matches))} 项，显示 {len(matches)} 项；请结合所属作品核对 tag："
        ]
        lines.extend(
            f"- {entry['tag']}（{' / '.join(entry.get('names', [])[:2]) or entry['tag']}；{entry.get('source', 'Danbooru')}）"
            for entry in matches
        )
        return "\n".join(lines)
    entry = matches[0]
    lines = [
        f"【角色 {result['query']}】",
        f"角色 tag: {entry['tag']}",
        f"名称来源: {entry.get('source', 'Danbooru')}",
        f"名称关键词: {entry['tag'].split('_(', 1)[0].replace('_', ' ')}",
    ]
    if entry.get("copyright"):
        lines.append(f"作品 tag: {entry['copyright']}")
    if entry.get("appearance_tags"):
        colors = {
            "aqua",
            "black",
            "blue",
            "brown",
            "green",
            "grey",
            "gray",
            "orange",
            "pink",
            "purple",
            "red",
            "silver",
            "white",
            "yellow",
            "golden",
            "blonde",
        }
        alternatives = {}
        normalized = {normalize_name(tag) for tag in entry["appearance_tags"]}
        for part in ("eyes", "hair"):
            if part == "eyes" and "heterochromia" in normalized:
                continue
            if part == "hair" and normalized.intersection(
                {
                    "multicolored_hair",
                    "two-tone_hair",
                    "two_tone_hair",
                    "gradient_hair",
                    "split-color_hair",
                    "split_color_hair",
                    "streaked_hair",
                    "colored_inner_hair",
                }
            ):
                continue
            group = [
                tag
                for tag in entry["appearance_tags"]
                if normalize_name(tag) in {f"{color}_{part}" for color in colors}
            ]
            if len(group) > 1:
                alternatives[part] = group
        choices = {tag for group in alternatives.values() for tag in group}
        shared = [tag for tag in entry["appearance_tags"] if tag not in choices]
        identity_tags, outfit_tags = _split_identity_and_outfit_tags(shared)
        if identity_tags:
            lines.append(
                f"外观参考 tag（{entry.get('appearance_source', '本地角色库')}）: "
                + ", ".join(identity_tags[:32])
            )
        else:
            lines.append(
                f"外观参考 tag（{entry.get('appearance_source', '本地角色库')}）: "
                + ", ".join(shared[:32])
            )
        if identity_tags and outfit_tags:
            lines.append(
                "默认服饰参考（用户指定换装/常服/泳装等新服装时请忽略）: "
                + ", ".join(outfit_tags[:20])
            )
        for part, group in alternatives.items():
            label = "眼色" if part == "eyes" else "发色"
            lines.append(
                f"{label}候选: " + " / ".join(group) + "（按角色版本选用，勿同时拼入）"
            )
        if entry.get("appearance_summary"):
            lines.append(f"外观说明（Wiki）: {entry['appearance_summary']}")
        if "disembodied_linked_eye" in normalized:
            lines.append(
                "特征结构提示: 含 disembodied_linked_eye（脱离身体的绳索连接眼/游离第三只眼，通常悬垂于身前，而非长在额头上；睁闭与连接形态按外观说明编写）。"
            )
        lines.append("样例标签可能含默认服饰；按本次绘图需求取用。")
    else:
        lines.append("外观标签暂无可用来源；角色 tag 可单独使用。")
    return "\n".join(lines)
