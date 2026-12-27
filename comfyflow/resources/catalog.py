"""Shared family classification and bounded resource discovery; no network requests."""

from __future__ import annotations

import fnmatch
import re
from collections import Counter
from difflib import SequenceMatcher
from functools import lru_cache

_FAMILY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pat), fam)
    for pat, fam in (
        (r"moss[ _.-]*image|(?:^|[/_. -])moss(?:[/_. -]|$)", "moss"),
        (r"krea[ _.-]*2|^krea$", "krea2"), (r"flux", "flux"),
        (r"anima(?![a-z])", "anima"), (r"illustrious|noobai", "illustrious"),
        (r"pony", "pony"), (r"sd[ _.-]*xl|stable.diffusion.xl", "sdxl"),
        (r"qwen", "qwen"), (r"chroma", "chroma"),
        (r"sd[ _.-]*1[._-]?5|stable.diffusion.v1|v1-5", "sd15"),
        (r"sd[ _.-]*3", "sd3"),
        (r"(?:^|[/_. -])wan(?:[0-9/_. -]|$)", "wan"),
        (r"hunyuan", "hunyuan"), (r"hidream", "hidream"), (r"ltx", "ltxv"),
    )
)
_SLASH_RE = re.compile(r"[/\\]+")
_EXT_RE = re.compile(r"\.(?:safetensors|ckpt|pt|pth|sft|bin|gguf)$")
_NON_WORD_RE = re.compile(r"[\W_]+")


def canonical_family(value: str) -> str:
    text = str(value or "").strip().casefold()
    aliases = {"krea": "krea2", "krea 2": "krea2", "sd_xl": "sdxl",
               "sd xl": "sdxl", "sdxl 1.0": "sdxl", "sd 1.5": "sd15"}
    return aliases.get(text, text)


@lru_cache(maxsize=4096)
def _infer_family_cached(text: str) -> str:
    for pattern, family in _FAMILY_PATTERNS:
        if pattern.search(text):
            return family
    return ""


def infer_family(value: str) -> str:
    text = str(value or "").casefold().replace("\\", "/")
    return _infer_family_cached(text)


def resource_family(name: str, metadata: dict | None = None, rules=None,
                    kind: str = "lora") -> tuple[str, str]:
    """Return family + evidence. Rules override metadata, then path/name hints."""
    normalized = str(name).replace("\\", "/").casefold()
    for rule in rules or []:
        if not isinstance(rule, dict) or rule.get("kind", "all") not in {kind, "all"}:
            continue
        pattern = str(rule.get("pattern") or "").replace("\\", "/").casefold()
        family = canonical_family(rule.get("family"))
        if pattern and family and fnmatch.fnmatchcase(normalized, pattern):
            return family, "配置"
    metadata = metadata or {}
    if metadata.get("model_family"):
        return canonical_family(metadata["model_family"]), "元数据"
    for key in ("base_model", "baseModel", "ss_base_model_version", "modelspec.architecture"):
        if metadata.get(key):
            family = infer_family(str(metadata[key]))
            # Unrecognized explicit metadata must not be overwritten by a guess.
            return family, "元数据" if family else "未知元数据"
    return infer_family(name), "目录/文件名推断"


def metadata_for(resources: dict, kind: str) -> dict:
    return resources.get("lora_meta" if kind == "lora" else "model_meta") or {}


def family_summary(names: list[str], metadata: dict, rules=None, kind="lora") -> str:
    counts = Counter(resource_family(n, metadata.get(n), rules, kind)[0] or "unknown" for n in names)
    return "，".join(f"{f}={count}" for f, count in sorted(counts.items())) or "无"


def filter_family(names: list[str], metadata: dict, family: str, rules=None,
                  kind="lora", include_unknown=False) -> list[str]:
    target = canonical_family(family)
    result = []
    for name in sorted(set(names), key=str.casefold):
        found, _ = resource_family(name, metadata.get(name), rules, kind)
        if found == target or (not found and (include_unknown or target == "unknown")):
            result.append(name)
    return result


@lru_cache(maxsize=4096)
def _resource_path(value: str) -> str:
    return _SLASH_RE.sub("/", str(value)).casefold()


def exact_matches(names: list[str], query: str) -> list[str]:
    path = _resource_path(query)
    full = [name for name in names if _resource_path(name) == path]
    if full:
        return full
    return [name for name in names if _resource_path(name).rsplit("/", 1)[-1] == path]


def model_argument(name: str, names: list[str]) -> str:
    """返回可交给生图工具的模型名，只有文件名有歧义时才保留目录。"""
    path = name.replace("\\", "/")
    basename = path.rsplit("/", 1)[-1]
    return basename if set(exact_matches(names, basename)) == {name} else path


@lru_cache(maxsize=4096)
def _name_key(value: str) -> str:
    text = str(value).replace("\\", "/").casefold()
    text = _EXT_RE.sub("", text)
    return _NON_WORD_RE.sub("", text)


def explicitly_named(name: str, query: str) -> bool:
    """Allow an unclassified file only when its full name or stem was named."""
    key = _name_key(query)
    basename = str(name).replace("\\", "/").rsplit("/", 1)[-1]
    return bool(key) and key in {_name_key(name), _name_key(basename)}


def _near_name_score(query: str, name: str) -> float:
    """Compare a possibly abbreviated query with the closest part of a filename."""
    if len(query) < 5:
        return 0.0
    base = _name_key(name.replace("\\", "/").rsplit("/", 1)[-1])
    if not base:
        return 0.0
    matcher = SequenceMatcher(None, query, base)
    if matcher.real_quick_ratio() < 0.35:
        return 0.0
    block = max(matcher.get_matching_blocks(), key=lambda item: item.size)
    if block.size < max(3, len(query) // 2):
        return 0.0
    center = max(0, block.b - block.a)
    best = matcher.ratio()
    for start in range(max(0, center - 2), min(len(base), center + 3)):
        for length in range(max(1, len(query) - 2), len(query) + 3):
            sub = base[start:start + length]
            sub_matcher = SequenceMatcher(None, query, sub)
            if sub_matcher.quick_ratio() <= best:
                continue
            score = sub_matcher.ratio()
            if score > best:
                best = score
    return best


def filename_matches(
    names: list[str], query: str, *, include_near: bool = True
) -> list[tuple[str, str, float]]:
    """Rank exact, normalized-substring, multi-token/alias, then optional approximate hits."""
    names = sorted(set(names), key=str.casefold)
    exact = exact_matches(names, query)
    if exact:
        return [(name, "exact", 1.0) for name in exact]
    normalized_query = _name_key(query)
    if not normalized_query:
        return []
    raw_query = _resource_path(query)
    directory, _, basename = raw_query.rpartition("/")
    if directory and basename:
        names = [name for name in names if _resource_path(name).rpartition("/")[0] == directory]
    stem_matches = [name for name in names if explicitly_named(name, query)]
    if stem_matches:
        return [(name, "exact", 1.0) for name in stem_matches]
    contained = [name for name in names if raw_query in _resource_path(name)
                 or normalized_query in _name_key(name)]
    if contained:
        return [(name, "name", 1.0) for name in sorted(
            contained, key=lambda item: (len(_name_key(item)), item.casefold())
        )]
    # Multi-token AND + bilingual alias matching across path segments & CamelCase tokens
    from .search_index import expand_query_tokens, tokenize

    query_groups = expand_query_tokens(basename if (directory and basename) else query)
    if query_groups:
        token_hits: list[tuple[str, float]] = []
        for name in names:
            doc_tokens = set(tokenize(name))
            doc_raw = _resource_path(name)
            matched = 0
            direct_bonus = 0.0
            for _, variants in query_groups:
                hit_variant = False
                for idx, variant in enumerate(variants):
                    if variant in doc_tokens or (len(variant) >= 2 and any(t.startswith(variant) for t in doc_tokens)):
                        hit_variant = True
                        direct_bonus += 1.0 if idx == 0 else 0.9
                        break
                    if len(variant) >= 2 and variant in doc_raw:
                        hit_variant = True
                        direct_bonus += 0.8 if idx == 0 else 0.72
                        break
                if hit_variant:
                    matched += 1
            if matched == len(query_groups):
                token_hits.append((name, min(0.99, 0.88 + 0.1 * (direct_bonus / len(query_groups)))))
        if token_hits:
            token_hits.sort(key=lambda item: (-item[1], len(_name_key(item[0])), item[0].casefold()))
            return [(name, "name", round(score, 3)) for name, score in token_hits]
    if not include_near:
        return []
    if directory and basename:
        normalized_query = _name_key(basename)
    near = [(name, score) for name in names
            if (score := _near_name_score(normalized_query, name)) >= 0.82]
    near.sort(key=lambda item: (-item[1], item[0].casefold()))
    return [(name, "near", score) for name, score in near[:20]]


def match_lora_resources(
    names: list[str],
    metadata: dict[str, dict],
    query: str,
    *,
    limit: int = 8,
    family: str = "",
    rules=None,
    include_unknown: bool = False,
) -> list[str]:
    """Match LoRAs across filename, triggers, training hints, categories, tags & notes."""
    from .search_index import search_loras

    result = search_loras(
        names,
        query,
        model_family=family or None,
        include_unknown=include_unknown or not family,
        rules=rules,
        metadata=metadata,
        limit=max(1, int(limit or 8)),
    )
    return [
        item["name"]
        for item in result["items"]
        if item.get("match") != "near"
    ]


def page_number(value, default=0, maximum=100000) -> int:
    try:
        return max(0, min(maximum, int(value)))
    except (TypeError, ValueError, OverflowError):
        return default


def selection_error(resources: dict, values: dict, family: str, rules=None) -> str | None:
    """Reject confirmed cross-family overrides, including saved recipe overrides."""
    target = canonical_family(family)
    if not target:
        return None
    selected = [("model", values.get("model"))]
    loras = values.get("loras") or []
    if isinstance(loras, list):
        selected.extend(("lora", item.get("name")) for item in loras if isinstance(item, dict))
    for kind, name in selected:
        if not name:
            continue
        names = resources.get("lora_name" if kind == "lora" else "unet_name") or []
        matches = exact_matches(names, name)
        if len(matches) > 1:
            return f"资源名 {name} 有歧义，请使用含目录的完整文件名。"
        if matches:
            name = matches[0]
        found, source = resource_family(name, metadata_for(resources, kind).get(name), rules, kind)
        if found and found != target:
            return f"家族不匹配：{name} 属于 {found}（{source}），当前工作流家族为 {target}。请按 model_family 查询。"
    return None
