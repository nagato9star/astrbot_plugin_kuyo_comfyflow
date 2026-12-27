"""External character, artist, copyright & Civitai reference tool (`comfyui_tags`)."""

from __future__ import annotations

import asyncio
from typing import Any

from astrbot.api import FunctionTool

try:
    from astrbot.api.agents import AstrAgentContext, ContextWrapper
except ImportError:
    from astrbot.core.agent.run_context import ContextWrapper
    from astrbot.core.astr_agent_context import AstrAgentContext

from ..arguments import as_bool
from ..resources.characters import format_character_result
from ..resources.sources import lookup_animadex, lookup_booru
from .formatters import ErrorCode, err, ok_item, ok_list
from .reference import (
    _CIVITAI_IMAGE_SORTS,
    _CIVITAI_MODEL_SORTS,
    _civitai_base_models,
    _civitai_lora_summary,
    _civitai_model_label,
    _civitai_norm_period,
    _civitai_norm_sort,
    _has_recipe_meta,
    _meta_first,
    _truncate,
)


_TAGS_DESCRIPTION = (
    "Look up external character/artist/copyright tags (Danbooru, Gelbooru, AnimaDex, local Anima KB) "
    "and Civitai recipes, models, versions, or exact safetensors hash metadata.\n"
    "When NOT to use: do not use for locally installed ComfyUI models/LoRAs/nodes/workflows "
    "(use comfyui_assets) or local recipes (use comfyui_recipe).\n"
    "Typical flow: for characters pass the user's original name without self-translating "
    "(type='character'); for exact local LoRA triggers pass model_hash from comfyui_assets "
    "to type='civitai_by_hash'; for reference recipes use type='civitai_images'."
)


def _build_tags_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "type": {
                "type": "string",
                "enum": [
                    "character",
                    "character_posts",
                    "artist",
                    "copyright",
                    "civitai_images",
                    "civitai_models",
                    "civitai_version",
                    "civitai_by_hash",
                ],
                "description": (
                    "Lookup type: character=canonical tag & appearance, character_posts=post tag sampling, "
                    "artist=artist tag & style, copyright=series lookup via AnimaDex, "
                    "civitai_images=reference image recipes, civitai_models=search models/triggers, "
                    "civitai_version=inspect version by ID, civitai_by_hash=exact safetensors hash lookup."
                ),
            },
            "query": {
                "type": "string",
                "description": "Character/artist/series name (keep user's original name for characters) or Civitai search query.",
            },
            "hash": {
                "type": "string",
                "description": "Model SHA256/AutoV2 hash (required for type='civitai_by_hash').",
            },
            "source": {
                "type": "string",
                "enum": ["auto", "danbooru", "gelbooru", "animadex"],
                "description": "Booru/AnimaDex source selector (default auto).",
            },
            "model_family": {
                "type": "string",
                "description": "Plugin model family for Civitai baseModel filtering (e.g. anima, moss, flux, sdxl).",
            },
            "base_model": {
                "type": "string",
                "description": "Exact Civitai baseModel filter (e.g. 'Flux.1 D', 'Illustrious'); overrides model_family.",
            },
            "types": {
                "type": "string",
                "enum": ["LORA", "Checkpoint"],
                "description": "Filter civitai_models by asset type (LORA or Checkpoint).",
            },
            "model_id": {
                "type": "integer",
                "minimum": 1,
                "description": "Civitai model ID to narrow civitai_images.",
            },
            "model_version_id": {
                "type": "integer",
                "minimum": 1,
                "description": "Civitai model version ID (required for civitai_version; optional filter for civitai_images).",
            },
            "sort": {
                "type": "string",
                "description": "Civitai sort order (images: Most Reactions/Most Comments/Newest; models: Highest Rated/Most Downloaded/Newest).",
            },
            "period": {
                "type": "string",
                "enum": ["Day", "Week", "Month", "Year", "AllTime"],
                "description": "Civitai time window (default AllTime).",
            },
            "nsfw": {
                "type": "boolean",
                "description": "Include NSFW Civitai results (default false).",
            },
            "detail": {
                "type": "boolean",
                "description": "Include deeper tag statistics or version details (default false).",
            },
            "sample_limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 50,
                "description": "Post sampling count for detailed booru lookups (1-50, default 30).",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 10,
                "description": "Maximum results to return (1-10, default 5).",
            },
            "page": {
                "type": "integer",
                "minimum": 1,
                "maximum": 50,
                "description": "AnimaDex page number (1-50, default 1).",
            },
        },
        "required": ["type"],
    }


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _clamp_int(value: Any, default: int, lo: int, hi: int) -> int:
    parsed = _int_or_none(value)
    if parsed is None:
        return default
    return max(lo, min(hi, parsed))


def _compact_civitai_image(item: dict[str, Any]) -> dict[str, Any]:
    meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
    out: dict[str, Any] = {
        "model": _civitai_model_label(item, meta),
        "model_version_id": item.get("modelVersionId")
        or ((item.get("modelVersionIds") or [None])[0]),
        "url": item.get("url") or "",
    }
    prompt = _meta_first(meta, "prompt", "Prompt")
    if prompt:
        out["prompt"] = _truncate(prompt, 320)
    neg = _meta_first(meta, "negativePrompt", "Negative prompt", "negative_prompt")
    if neg:
        out["negative"] = _truncate(neg, 160)
    lora_summary = _civitai_lora_summary(meta)
    if lora_summary:
        out["loras"] = lora_summary
    for k, keys in (
        ("sampler", ("sampler", "Sampler")),
        ("steps", ("steps", "Steps")),
        ("cfg", ("cfgScale", "CFG scale", "cfg")),
        ("seed", ("seed", "Seed")),
    ):
        v = _meta_first(meta, *keys)
        if v is not None:
            out[k] = v
    return {k: v for k, v in out.items() if v not in (None, "")}


def _filter_version_images(version: dict | None, nsfw: bool, model_name: str = "") -> list[dict]:
    if not isinstance(version, dict):
        return []
    images = version.get("images") or []
    if not nsfw:
        images = [
            img
            for img in images
            if int(img.get("nsfwLevel") or 1) <= 1 and not img.get("nsfw")
        ]
    m_name = model_name or (version.get("model") or {}).get("name") or ""
    base_model = version.get("baseModel") or ""
    vid = version.get("id")
    enriched: list[dict] = []
    for img in images:
        if not isinstance(img, dict):
            continue
        row = dict(img)
        if vid and not row.get("modelVersionId"):
            row["modelVersionId"] = vid
        if m_name and not row.get("modelName"):
            row["modelName"] = m_name
        if base_model and not row.get("baseModel"):
            row["baseModel"] = base_model
        enriched.append(row)
    return enriched


def _compact_civitai_version(v: dict[str, Any], *, nsfw: bool) -> dict[str, Any]:
    model = v.get("model") if isinstance(v.get("model"), dict) else {}
    tw = [str(t).strip() for t in (v.get("trainedWords") or []) if str(t).strip()]
    files = v.get("files") or []
    f0 = files[0] if files and isinstance(files[0], dict) else {}
    size_kb = f0.get("sizeKB")
    imgs = _filter_version_images(v, nsfw)[:3]
    out: dict[str, Any] = {
        "model_id": v.get("modelId"),
        "model_version_id": v.get("id"),
        "model_name": model.get("name") or "",
        "model_type": model.get("type") or "",
        "version_name": v.get("name") or "",
        "base_model": v.get("baseModel") or "",
        "trained_words": tw[:32],
        "description": _truncate(v.get("description") or model.get("description") or "", 600),
        "file_name": f0.get("name") or "",
        "size_mb": round(float(size_kb) / 1024.0, 1) if isinstance(size_kb, (int, float)) else None,
        "sample_recipes": [_compact_civitai_image(img) for img in imgs],
    }
    return {k: v for k, v in out.items() if v not in (None, "", [])}


class ComfyuiTagsTool(FunctionTool[AstrAgentContext]):
    """External character/artist/copyright & Civitai reference lookup tool (`comfyui_tags`)."""

    def __init__(
        self,
        external_client: Any = None,
        config: dict[str, Any] | None = None,
        *,
        character_service: Any = None,
        animadex_client: Any = None,
        **kwargs: Any,
    ) -> None:
        self.name = "comfyui_tags"
        self.description = _TAGS_DESCRIPTION
        self.parameters = _build_tags_schema()
        self.handler = None
        self.handler_module_path = None
        self.active = True
        self.is_background_task = False
        self.execution_timeout = None

        self.config = config or {}
        self.character_service = character_service or kwargs.get("character_lookup")
        self.animadex = animadex_client or kwargs.get("animadex")
        self.prompt_kb = kwargs.get("prompt_kb")

        # 支持传入单个 CivitaiClient，或包含 danbooru/gelbooru/civitai 的容器 dict/object
        self.danbooru = kwargs.get("danbooru")
        self.gelbooru = kwargs.get("gelbooru")
        self.civitai = kwargs.get("civitai")
        if isinstance(external_client, dict):
            self.danbooru = self.danbooru or external_client.get("danbooru")
            self.gelbooru = self.gelbooru or external_client.get("gelbooru")
            self.civitai = self.civitai or external_client.get("civitai")
        elif external_client is not None:
            if hasattr(external_client, "danbooru") or hasattr(external_client, "civitai"):
                self.danbooru = self.danbooru or getattr(external_client, "danbooru", None)
                self.gelbooru = self.gelbooru or getattr(external_client, "gelbooru", None)
                self.civitai = self.civitai or getattr(external_client, "civitai", None)
            else:
                self.civitai = self.civitai or external_client

    async def _civitai_images(self, query: str, kwargs: dict[str, Any], limit: int, nsfw: bool) -> str:
        if self.civitai is None:
            return err(ErrorCode.COMFYUI_UNREACHABLE, "Civitai 客户端未配置。")
        sort = _civitai_norm_sort(kwargs.get("sort"), _CIVITAI_IMAGE_SORTS, "Most Reactions")
        period = _civitai_norm_period(kwargs.get("period"))
        model_id = _int_or_none(kwargs.get("model_id"))
        version_id = _int_or_none(kwargs.get("model_version_id"))
        if not query and model_id is None and version_id is None:
            return err(
                ErrorCode.INVALID_ARGUMENT,
                "type='civitai_images' 需要 query、model_id 或 model_version_id 至少一个。",
            )

        items: list[dict] = []
        if model_id is not None or version_id is not None:
            items = await self.civitai.search_images(
                query,
                limit=min(max(limit * 3, 12), 20),
                nsfw=nsfw,
                sort=sort,
                period=period,
                model_id=model_id,
                model_version_id=version_id,
            )
            if version_id is not None and not any(_has_recipe_meta(x) for x in items):
                v = await self.civitai.get_model_version(version_id)
                items = _filter_version_images(v, nsfw) + items
        else:
            base_models = _civitai_base_models(kwargs)
            models = await self.civitai.search_models(
                query,
                limit=min(max(limit, 3), 5),
                sort="Highest Rated",
                period=period,
                base_models=base_models,
                nsfw=nsfw,
            )

            async def _fetch_model_imgs(m: dict) -> list[dict]:
                versions = m.get("modelVersions") or []
                v0 = versions[0] if versions and isinstance(versions[0], dict) else None
                vid = _int_or_none(v0.get("id") if v0 else None)
                if vid is None:
                    return []
                m_name = str(m.get("name") or "")
                b_model = str(v0.get("baseModel") or "")
                batch = await self.civitai.search_images(
                    "",
                    limit=min(max(limit * 2, 6), 12),
                    nsfw=nsfw,
                    sort=sort,
                    period=period,
                    model_version_id=vid,
                )
                collected: list[dict] = []
                for img in batch:
                    row = dict(img)
                    row.setdefault("modelName", m_name)
                    if b_model and not row.get("baseModel"):
                        row["baseModel"] = b_model
                    row.setdefault("modelVersionId", vid)
                    collected.append(row)
                if not any(_has_recipe_meta(x) for x in batch):
                    v_detail = await self.civitai.get_model_version(vid)
                    collected.extend(_filter_version_images(v_detail, nsfw, model_name=m_name))
                return collected

            batches = await asyncio.gather(*(_fetch_model_imgs(m) for m in models[:4]))
            for b in batches:
                items.extend(b)

        # 去重并优先保留带完整生成配方的图片
        seen: set[str] = set()
        with_meta: list[dict] = []
        without_meta: list[dict] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            key = str(item.get("id") or item.get("url") or id(item))
            if key in seen:
                continue
            seen.add(key)
            (with_meta if _has_recipe_meta(item) else without_meta).append(item)
        picked = (with_meta + without_meta)[:limit]
        if not picked:
            return err(
                ErrorCode.NOT_FOUND,
                f"Civitai 未找到相关图片：{query or version_id or model_id}。",
                recovery=["放宽 query 或去掉 base_model 限制后重试。"],
            )
        return ok_list(
            "civitai_images",
            [_compact_civitai_image(it) for it in picked],
            total=len(picked),
            scope={"query": query or None, "sort": sort, "period": period},
            hint="可用 model_version_id 调 type='civitai_version' 查完整版本与触发词。",
        )

    async def _civitai_models(self, query: str, kwargs: dict[str, Any], limit: int, nsfw: bool) -> str:
        if self.civitai is None:
            return err(ErrorCode.COMFYUI_UNREACHABLE, "Civitai 客户端未配置。")
        if not query:
            return err(ErrorCode.INVALID_ARGUMENT, "type='civitai_models' 必须提供 query。")
        sort = _civitai_norm_sort(kwargs.get("sort"), _CIVITAI_MODEL_SORTS, "Highest Rated")
        period = _civitai_norm_period(kwargs.get("period"))
        types = str(kwargs.get("types") or "").strip()
        base_models = _civitai_base_models(kwargs)
        items = await self.civitai.search_models(
            query,
            types=types,
            limit=limit,
            sort=sort,
            period=period,
            base_models=base_models,
            nsfw=nsfw,
        )
        if not items:
            return err(
                ErrorCode.NOT_FOUND,
                f"Civitai 未找到匹配模型：{query}。",
                recovery=["换英文关键词或移除 types/base_model 过滤后重试。"],
            )
        compact = []
        for item in items:
            versions = []
            for v in (item.get("modelVersions") or [])[:3]:
                if not isinstance(v, dict):
                    continue
                versions.append(
                    {
                        "id": v.get("id"),
                        "name": v.get("name") or "",
                        "base_model": v.get("baseModel") or "",
                        "triggers": [t for t in (v.get("trainedWords") or []) if t][:10],
                    }
                )
            compact.append(
                {
                    "model_id": item.get("id"),
                    "name": item.get("name") or "",
                    "type": item.get("type") or "",
                    "creator": (item.get("creator") or {}).get("username") or "",
                    "downloads": (item.get("stats") or {}).get("downloadCount", 0),
                    "versions": versions,
                    "tags": [str(t) for t in (item.get("tags") or [])[:8]],
                    "desc": _truncate(item.get("description") or "", 180),
                }
            )
        return ok_list(
            "civitai_models",
            compact,
            total=len(compact),
            scope={"query": query, "types": types or None, "base_models": base_models},
            hint="取 versions[].id 传给 type='civitai_version' 或 type='civitai_images'。",
        )

    async def _civitai_version(self, kwargs: dict[str, Any], nsfw: bool) -> str:
        if self.civitai is None:
            return err(ErrorCode.COMFYUI_UNREACHABLE, "Civitai 客户端未配置。")
        version_id = _int_or_none(kwargs.get("model_version_id"))
        if version_id is None:
            return err(ErrorCode.INVALID_ARGUMENT, "type='civitai_version' 必须提供 model_version_id。")
        v = await self.civitai.get_model_version(version_id)
        if not v:
            return err(ErrorCode.NOT_FOUND, f"Civitai 未找到版本 {version_id}。")
        return ok_item("civitai_version", _compact_civitai_version(v, nsfw=nsfw), budget=4000)

    async def _civitai_by_hash(self, model_hash: str, nsfw: bool) -> str:
        if self.civitai is None:
            return err(ErrorCode.COMFYUI_UNREACHABLE, "Civitai 客户端未配置。")
        if not model_hash:
            return err(
                ErrorCode.INVALID_ARGUMENT,
                "type='civitai_by_hash' 必须提供 hash（可从 comfyui_assets(detail=true) 获取 model_hash）。",
            )
        by_hash_fn = getattr(self.civitai, "get_civitai_version_by_hash", None)
        if not callable(by_hash_fn):
            return err(ErrorCode.INTERNAL_ERROR, "当前 Civitai 客户端不支持哈希查询。")
        v = await by_hash_fn(model_hash)
        if not v:
            return err(
                ErrorCode.NOT_FOUND,
                f"Civitai 未收录哈希 {model_hash} 对应的模型版本。",
                recovery=["可改用 type='civitai_models' 按模型名关键词搜索。"],
            )
        return ok_item("civitai_by_hash", _compact_civitai_version(v, nsfw=nsfw), budget=4000)

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> str:
        kind = str(kwargs.get("type") or "").strip().lower()
        query = str(kwargs.get("query") or "").strip()
        model_hash = str(kwargs.get("hash") or "").strip()
        limit = _clamp_int(kwargs.get("limit"), 5, 1, 10)
        nsfw = as_bool(kwargs.get("nsfw", False))

        if kind == "civitai_images":
            return await self._civitai_images(query, kwargs, limit, nsfw)
        if kind == "civitai_models":
            return await self._civitai_models(query, kwargs, limit, nsfw)
        if kind == "civitai_version":
            return await self._civitai_version(kwargs, nsfw)
        if kind == "civitai_by_hash":
            return await self._civitai_by_hash(model_hash, nsfw)

        posts_only = kind == "character_posts"
        base_kind = "character" if posts_only else kind
        if base_kind not in {"character", "artist", "copyright"}:
            return err(
                ErrorCode.INVALID_ARGUMENT,
                f"不支持的 type='{kind}'。",
                recovery=["请选择 character / character_posts / artist / copyright / civitai_* 之一。"],
            )
        if not query:
            return err(ErrorCode.INVALID_ARGUMENT, f"type='{kind}' 时 query 不能为空。")

        source = str(kwargs.get("source") or "auto").strip().lower()
        detail = posts_only or as_bool(kwargs.get("detail", False))
        sample_limit = _clamp_int(kwargs.get("sample_limit"), 30, 1, 50)
        page = _clamp_int(kwargs.get("page"), 1, 1, 50)

        if source not in {"auto", "danbooru", "gelbooru", "animadex"}:
            return err(ErrorCode.INVALID_ARGUMENT, "source 仅支持 auto/danbooru/gelbooru/animadex。")
        if posts_only and source == "animadex":
            return err(ErrorCode.INVALID_ARGUMENT, "character_posts 作品取样仅支持 auto/danbooru/gelbooru。")

        if source == "animadex" or base_kind == "copyright":
            if base_kind == "copyright" and source not in {"auto", "animadex"}:
                return err(ErrorCode.INVALID_ARGUMENT, "copyright 查询请使用 source='animadex' 或 'auto'。")
            text = await lookup_animadex(self.animadex, base_kind, query, page=page)
            if "失败" in text:
                return err(ErrorCode.COMFYUI_UNREACHABLE, text)
            return ok_item(base_kind, {"query": query, "source": "animadex", "page": page, "result": text})

        if source == "auto" and base_kind == "character":
            if self.character_service is not None:
                resolved = await self.character_service.lookup(
                    query, min(limit, 8), include_appearance=not posts_only
                )
                matches = resolved.get("matches") or []
                payload: dict[str, Any] = {
                    "query": query,
                    "exact": bool(resolved.get("exact")),
                    "matches": matches[:limit],
                    "summary": format_character_result(resolved),
                }
                if detail and resolved.get("exact") and resolved.get("total") == 1 and matches:
                    sample = await lookup_booru(
                        self.danbooru,
                        None,
                        "character",
                        matches[0]["tag"],
                        source="danbooru",
                        detail=True,
                        sample_limit=sample_limit,
                    )
                    payload["post_sample"] = sample
                if not matches:
                    return err(
                        ErrorCode.NOT_FOUND,
                        f"未找到角色「{query}」。",
                        recovery=["可换日文/英文名，或改用 source='danbooru'/'animadex' 查询。"],
                    )
                return ok_item(kind, payload)
            if not detail and self.animadex is not None:
                text = await lookup_animadex(self.animadex, "character", query, page=page)
                return ok_item(kind, {"query": query, "source": "animadex", "result": text})

        if source == "auto" and base_kind == "artist" and not detail and self.prompt_kb is not None and self.prompt_kb.exists():
            try:
                local_artists = (await asyncio.to_thread(self.prompt_kb.search, query, "artists", 5)).get("artists") or []
            except Exception:
                local_artists = []
            clean_q = query.lstrip("@").strip().replace("_", " ").casefold()
            exact_local = [
                row
                for row in local_artists
                if str(row.get("name_plain") or "").replace("_", " ").casefold() == clean_q
                or str(row.get("tag") or "").lstrip("@").replace("_", " ").casefold() == clean_q
            ]
            if exact_local:
                top = exact_local[0]
                return ok_item(
                    "artist",
                    {
                        "query": query,
                        "source": "local_anima_kb",
                        "tag": top["tag"],
                        "rank_order": top.get("rank_order"),
                    },
                    hint="可直接填入 comfyui_draw 的 artist 参数。",
                )

        booru_res = await lookup_booru(
            self.danbooru,
            self.gelbooru,
            base_kind,
            query,
            source="danbooru" if source == "auto" else source,
            detail=detail,
            sample_limit=sample_limit,
            artist_gallery=(
                self.animadex.gallery_artist
                if source == "auto" and base_kind == "artist" and self.animadex
                else None
            ),
        )
        if "未找到" in booru_res or "失败" in booru_res:
            cands: list[str] = []
            if base_kind == "artist" and self.prompt_kb is not None and self.prompt_kb.exists():
                try:
                    local_artists = (await asyncio.to_thread(self.prompt_kb.search, query, "artists", 5)).get("artists") or []
                    cands = [f"{r['tag']}" for r in local_artists[:5] if r.get("tag")]
                except Exception:
                    pass
            return err(
                ErrorCode.NOT_FOUND,
                booru_res,
                candidates=cands or None,
                recovery=["可换用英文/日文原名或切换 source='gelbooru'/'animadex'。"],
            )
        return ok_item(kind, {"query": query, "source": source, "result": booru_res})
