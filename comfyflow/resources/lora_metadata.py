"""LoRA 路径索引、元数据合并、Safetensors 规格推理与训练标签提取，不访问网络。"""

from __future__ import annotations

import html
import json
import re
from typing import Any

MODEL_EXTS = (".safetensors", ".ckpt", ".pt", ".pth", ".sft", ".bin", ".gguf")

LORA_CATEGORY_ALIASES: dict[str, tuple[str, ...]] = {
    "style": ("style", "styles", "风格", "画风"),
    "character": ("character", "characters", "角色", "人物"),
    "concept": ("concept", "concepts", "概念"),
    "outfit": ("outfit", "clothing", "服装", "穿搭"),
    "pose": ("pose", "poses", "姿势"),
    "background": ("background", "背景"),
    "effect": ("effect", "effects", "特效"),
    "object": ("object", "物体"),
}

# 触发词候选元数据键（author-declared 优先，其次训练集统计）
TRIGGER_KEYS = (
    "modelspec.trigger_phrase",
    "ss_activation_tags",
    "ss_tag_frequency",
    "ss_dataset_tags",
)
# tag_frequency 按出现次数取 top N 展示
TRIGGER_TOP_N = 12

# 通用 danbooru 标签黑名单：出现在 ss_tag_frequency 高频区但不是风格触发词。
# 这些 tag 几乎出现在所有训练集里，作为"触发词"只会污染提示词。
_GENERIC_TAG_BLACKLIST: set[str] = {
    "1girl", "1boy", "solo", "looking at viewer", "smile", "open mouth",
    "closed mouth", "blush", "simple background", "white background",
    "long hair", "short hair", "black hair", "blonde hair", "brown hair",
    "blue eyes", "red eyes", "green eyes", "brown eyes", "purple eyes",
    "bangs", "hair between eyes", "upper body", "full body", "close-up",
    "breasts", "large breasts", "small breasts", "medium breasts",
    "sitting", "standing", "lying", "kneeling", "walking",
    "outdoors", "indoors", "sky", "cloudy sky", "blue sky",
    "shirt", "skirt", "dress", "pants", "shoes", "socks",
    "gloves", "hat", "glasses", "jewelry", "hair ornament",
    "collared shirt", "long sleeves", "short sleeves", "sleeveless",
    "bare shoulders", "bare legs", "bare arms", "barefoot",
    "blush stickers", "hetero", "twintails", "ponytail",
    "artwork", "official art", "highres", "lowres",
}


def _metadata_values(value: Any) -> list[str]:
    if isinstance(value, (list, tuple, set)):
        values = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, list):
            values = parsed
        else:
            values = text.split(",")
    else:
        return []
    result: list[str] = []
    for item in values:
        text = str(item or "").strip(" \ufeff\u200b\u200c")
        if text and text not in result:
            result.append(text)
    return result


def _clean_description(value: Any, limit: int | None = None) -> str:
    if value is None:
        return ""
    text = html.unescape(re.sub(r"<[^>]+>", " ", str(value)))
    text = re.sub(r"\s+", " ", text).strip()
    if limit is None or limit <= 0 or len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def _parse_int(value: Any) -> int | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        num = float(str(value).strip())
        return int(num) if num.is_integer() else None
    except (TypeError, ValueError):
        return None


def _parse_float(value: Any) -> float | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        num = float(str(value).strip())
        return num
    except (TypeError, ValueError):
        return None


def _clean_resolution(value: Any) -> str:
    """规范化 safetensors 的分辨率字段（如 '1024x1024' 或 '(1024, 1024)'）。"""
    if value in (None, ""):
        return ""
    text = str(value).strip()
    if not text:
        return ""
    match = re.search(r"(\d{3,5})\s*[xX×,]\s*(\d{3,5})", text)
    if match:
        return f"{match.group(1)}x{match.group(2)}"
    return text[:40]


def _lora_categories(tags: list[str]) -> list[str]:
    categories: list[str] = []
    for tag in tags:
        lowered = tag.casefold().strip()
        for category, aliases in LORA_CATEGORY_ALIASES.items():
            if any(lowered == alias.casefold() for alias in aliases):
                if category not in categories:
                    categories.append(category)
                break
    return categories


def _usage_tips(value: Any) -> dict | str | None:
    if isinstance(value, dict):
        return value or None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            return _clean_description(text, 4000)
        if isinstance(parsed, dict):
            return parsed or None
        return _clean_description(text, 4000)
    return None


def _dedupe(items: list[str], cap: int | None = None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        key = item.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
        if cap is not None and len(out) >= cap:
            break
    return out


def extract_trigger_words(meta: dict | None) -> tuple[list[str], str]:
    """从 safetensors 头部元数据提取 LoRA 触发词。

    优先级：modelspec.trigger_phrase / ss_activation_tags（作者显式指定）
    > ss_tag_frequency（按频率 top N）> ss_dataset_tags（训练集全部 tag 截断）。
    返回 (触发词列表, 来源标识)。

    ss_tag_frequency 回退时会过滤通用 danbooru 标签，只保留可能为
    风格/角色触发词的 tag。频率极低（≤1）的也排除。
    """
    if not meta or not isinstance(meta, dict):
        return [], ""

    def _clean(tag: str) -> str:
        # 清洗训练器写入的脏字符（BOM/零宽/空白）
        return tag.strip(" \ufeff\u200b\u200c").strip()

    explicit_tags: list[str] = []
    for key in ("modelspec.trigger_phrase", "ss_activation_tags"):
        raw = meta.get(key)
        if raw:
            for item in _metadata_values(raw):
                cleaned = _clean(item)
                if cleaned and cleaned not in explicit_tags:
                    explicit_tags.append(cleaned)
    if explicit_tags:
        return explicit_tags[:64], "activation"

    freq = meta.get("ss_tag_frequency")
    if freq:
        try:
            data = json.loads(freq) if isinstance(freq, str) else freq
            if isinstance(data, dict):
                def _cnt(v: Any) -> float:
                    try:
                        return float(v)
                    except (TypeError, ValueError):
                        return 0.0

                counts: dict[str, float] = {}
                for k, v in data.items():
                    if isinstance(v, dict):
                        # kohya 标准格式: {class: {tag: count}}，合并各 class
                        for t, c in v.items():
                            t = _clean(t)
                            if t:
                                counts[t] = counts.get(t, 0.0) + _cnt(c)
                    else:
                        k = _clean(k)
                        if k:
                            counts[k] = counts.get(k, 0.0) + _cnt(v)
                # 过滤通用标签 + 频率 ≤1 的杂项
                bl = _GENERIC_TAG_BLACKLIST
                ranked = sorted(counts.items(), key=lambda x: x[1], reverse=True)
                tags = [
                    t
                    for t, c in ranked[: TRIGGER_TOP_N]
                    if c > 1 and t.casefold() not in bl
                ]
                if tags:
                    return tags, "tag_frequency"
        except (ValueError, TypeError):
            pass

    dataset = meta.get("ss_dataset_tags")
    if dataset:
        tags = [_clean(t) for t in _metadata_values(dataset) if _clean(t)]
        if tags:
            return tags[: TRIGGER_TOP_N], "dataset"
    return [], ""


def extract_training_tag_hints(meta: dict | None) -> list[str]:
    """单独提取非 author-declared 的训练高频标签提示，用于检索与参考。"""
    if not meta or not isinstance(meta, dict):
        return []
    subset = {
        k: meta[k]
        for k in ("ss_tag_frequency", "ss_dataset_tags")
        if k in meta
    }
    if not subset:
        return []
    words, _ = extract_trigger_words(subset)
    return words


def infer_model_specs_from_safetensors(meta: dict | None) -> dict[str, Any]:
    """从 safetensors 头部 `__metadata__` 推断底模/LoRA 规格、家族与哈希。"""
    if not isinstance(meta, dict) or not meta:
        return {}
    from .catalog import infer_family

    out: dict[str, Any] = {}
    arch = str(meta.get("modelspec.architecture") or "").strip()
    ss_base = str(meta.get("ss_base_model_version") or "").strip()
    base_model = (
        ss_base
        or arch
        or str(meta.get("base_model") or meta.get("baseModel") or "").strip()
    )
    if base_model:
        out["base_model"] = _clean_description(base_model, 120)
    if arch:
        out["architecture"] = _clean_description(arch, 120)

    family = ""
    for candidate in (
        ss_base,
        arch,
        meta.get("base_model"),
        meta.get("baseModel"),
        meta.get("ss_sd_model_name"),
        meta.get("modelspec.title"),
    ):
        if candidate:
            family = infer_family(str(candidate))
            if family:
                break
    if family:
        out["model_family"] = family

    pred = str(meta.get("modelspec.prediction_type") or "").strip()
    if not pred and str(meta.get("ss_v_parameterization") or "").strip().lower() in {"1", "true", "yes"}:
        pred = "v"
    if pred:
        out["prediction_type"] = _clean_description(pred, 64)

    resolution = _clean_resolution(meta.get("modelspec.resolution") or meta.get("ss_resolution"))
    if resolution:
        out["native_resolution"] = resolution

    model_hash = str(
        meta.get("sshs_model_hash")
        or meta.get("sshs_legacy_hash")
        or meta.get("sha256")
        or ""
    ).strip()
    if model_hash:
        out["model_hash"] = model_hash
    legacy_hash = str(meta.get("sshs_legacy_hash") or "").strip()
    if legacy_hash and legacy_hash != model_hash:
        out["legacy_hash"] = legacy_hash

    title = _clean_description(
        meta.get("modelspec.title")
        or meta.get("ss_title")
        or meta.get("ss_output_name")
        or meta.get("sd_models/name")
        or "",
        200,
    )
    if title:
        out["title"] = title

    description = _clean_description(
        meta.get("modelspec.description") or meta.get("ss_comment") or "",
        2000,
    )
    if description:
        out["description"] = description

    usage_hint = _clean_description(meta.get("modelspec.usage_hint") or "", 1000)
    if usage_hint:
        out["usage_hint"] = usage_hint

    comment = _clean_description(meta.get("ss_comment") or "", 1000)
    if comment and comment != description:
        out["comment"] = comment

    network_dim = _parse_int(meta.get("ss_network_dim"))
    if network_dim is not None:
        out["network_dim"] = network_dim
    network_alpha = _parse_float(meta.get("ss_network_alpha"))
    if network_alpha is not None:
        out["network_alpha"] = int(network_alpha) if network_alpha.is_integer() else network_alpha
    clip_skip = _parse_int(meta.get("ss_clip_skip"))
    if clip_skip is not None:
        out["clip_skip"] = clip_skip

    triggers, trigger_source = extract_trigger_words(meta)
    if triggers:
        out["trigger_words"] = triggers
        out["trigger_source"] = trigger_source
        if trigger_source == "activation":
            out["trusted_trigger_words"] = list(triggers)
            hints = [w for w in extract_training_tag_hints(meta) if w not in triggers]
            if hints:
                out["training_tag_hints"] = hints
        else:
            out["trusted_trigger_words"] = []
            out["training_tag_hints"] = list(triggers)

    return out


def normalize_lora_metadata(
    metadata: dict | None, fallback: dict | None = None
) -> dict:
    """统一 LoRA Manager、rgthree、Civitai 和本地 safetensors 头部的元数据字段。"""
    metadata = metadata if isinstance(metadata, dict) else {}
    fallback = fallback if isinstance(fallback, dict) else {}
    civitai = metadata.get("civitai")
    civitai = civitai if isinstance(civitai, dict) else {}
    civitai_model = civitai.get("model")
    civitai_model = civitai_model if isinstance(civitai_model, dict) else {}

    tags: list[str] = []
    for value in (
        metadata.get("tags"),
        civitai_model.get("tags"),
        civitai.get("tags"),
        metadata.get("modelspec.tags"),
        metadata.get("ss_tags"),
        fallback.get("tags"),
    ):
        for tag in _metadata_values(value):
            if tag not in tags:
                tags.append(tag)

    # 区分作者/平台显式确认的触发词（trusted）与训练集频率推测标签（training_tag_hints）
    explicit_triggers: list[str] = []
    for value in (
        civitai.get("trainedWords"),
        metadata.get("trainedWords"),
        metadata.get("trusted_trigger_words"),
        metadata.get("modelspec.trigger_phrase"),
        metadata.get("ss_activation_tags"),
        fallback.get("trusted_trigger_words"),
    ):
        for word in _metadata_values(value):
            if word not in explicit_triggers:
                explicit_triggers.append(word)

    meta_source = str(
        metadata.get("_source")
        or metadata.get("metadata_source")
        or ""
    ).strip()
    fallback_source = str(fallback.get("source") or "").strip()

    trigger_words: list[str] = list(explicit_triggers)
    if metadata.get("trigger_words") and meta_source not in {"tag_frequency", "dataset"}:
        for word in _metadata_values(metadata.get("trigger_words")):
            if word not in trigger_words:
                trigger_words.append(word)
    if fallback.get("trigger_words") and fallback_source not in {"tag_frequency", "dataset"}:
        for word in _metadata_values(fallback.get("trigger_words")):
            if word not in trigger_words:
                trigger_words.append(word)

    training_hints: list[str] = []
    for value in (
        metadata.get("training_tag_hints"),
        fallback.get("training_tag_hints"),
        extract_training_tag_hints(metadata),
    ):
        for word in _metadata_values(value):
            if word not in training_hints:
                training_hints.append(word)
    if meta_source in {"tag_frequency", "dataset"}:
        for word in _metadata_values(metadata.get("trigger_words")):
            if word not in training_hints:
                training_hints.append(word)
    if fallback_source in {"tag_frequency", "dataset"}:
        for word in _metadata_values(fallback.get("trigger_words")):
            if word not in training_hints:
                training_hints.append(word)

    # 若无显式触发词，仍沿用兼容字段 trigger_words 放训练推测标签（调用方通过 source/trusted_trigger_words 区分）
    if not trigger_words and training_hints:
        trigger_words = list(training_hints)

    categories = _lora_categories(tags)
    for value in (
        metadata.get("categories"),
        metadata.get("category"),
        civitai_model.get("categories"),
        civitai_model.get("category"),
    ):
        for category in _metadata_values(value):
            if category not in categories:
                categories.append(category)
    for category in _metadata_values(fallback.get("categories")):
        if category not in categories:
            categories.append(category)

    description = (
        metadata.get("modelDescription")
        or civitai_model.get("description")
        or metadata.get("description")
        or civitai.get("description")
        or metadata.get("modelspec.description")
        or fallback.get("description")
    )
    usage_tips = _usage_tips(
        metadata.get("usage_tips")
        or metadata.get("modelspec.usage_hint")
        or fallback.get("usage_tips")
    )
    notes = _clean_description(
        metadata.get("notes")
        or metadata.get("userNote")
        or metadata.get("ss_comment")
        or fallback.get("notes"),
        6000,
    )
    base_model = (
        metadata.get("base_model")
        or metadata.get("baseModel")
        or metadata.get("ss_base_model_version")
        or metadata.get("modelspec.architecture")
        or civitai.get("baseModel")
        or fallback.get("base_model")
    )
    model_name = (
        metadata.get("model_name")
        or civitai_model.get("name")
        or metadata.get("modelspec.title")
        or fallback.get("model_name")
    )
    source = (
        meta_source
        or fallback_source
        or ("lora_manager" if metadata else "")
    )
    model_hash = str(
        metadata.get("model_hash")
        or metadata.get("sha256")
        or metadata.get("sshs_model_hash")
        or metadata.get("sshs_legacy_hash")
        or fallback.get("model_hash")
        or ""
    ).strip()
    prediction_type = _clean_description(
        metadata.get("prediction_type")
        or metadata.get("modelspec.prediction_type")
        or fallback.get("prediction_type")
        or "",
        64,
    )
    native_resolution = _clean_resolution(
        metadata.get("native_resolution")
        or metadata.get("modelspec.resolution")
        or metadata.get("ss_resolution")
        or fallback.get("native_resolution")
    )
    network_dim = _parse_int(metadata.get("network_dim") or metadata.get("ss_network_dim") or fallback.get("network_dim"))
    network_alpha = _parse_float(
        metadata.get("network_alpha") or metadata.get("ss_network_alpha") or fallback.get("network_alpha")
    )
    clip_skip = _parse_int(metadata.get("clip_skip") or metadata.get("ss_clip_skip") or fallback.get("clip_skip"))

    result: dict[str, Any] = {}
    if trigger_words:
        # Explicit trigger words (Civitai trainedWords / ss_activation_tags) can exceed 12 on multi-character packs.
        cap = TRIGGER_TOP_N if (source in {"tag_frequency", "dataset"} and not explicit_triggers) else 64
        result["trigger_words"] = _dedupe(trigger_words, cap)
    if explicit_triggers:
        result["trusted_trigger_words"] = _dedupe(explicit_triggers, 64)
    elif "trusted_trigger_words" in fallback:
        result["trusted_trigger_words"] = list(fallback["trusted_trigger_words"] or [])
    if training_hints:
        trusted_set = {w.casefold() for w in result.get("trusted_trigger_words") or []}
        filtered_hints = [w for w in _dedupe(training_hints, 32) if w.casefold() not in trusted_set]
        if filtered_hints:
            result["training_tag_hints"] = filtered_hints
    if source:
        result["source"] = source
    if categories:
        result["categories"] = categories
    if tags:
        result["tags"] = tags[:64]
    if model_name:
        result["model_name"] = _clean_description(model_name, 200)
    if base_model:
        result["base_model"] = _clean_description(base_model, 120)
    description = _clean_description(description, 6000)
    if description:
        result["description"] = description
    if usage_tips:
        result["usage_tips"] = usage_tips
    if notes:
        result["notes"] = notes
    if model_hash:
        result["model_hash"] = model_hash
    if prediction_type:
        result["prediction_type"] = prediction_type
    if native_resolution:
        result["native_resolution"] = native_resolution
    if network_dim is not None:
        result["network_dim"] = network_dim
    if network_alpha is not None:
        result["network_alpha"] = int(network_alpha) if network_alpha.is_integer() else network_alpha
    if clip_skip is not None:
        result["clip_skip"] = clip_skip
    return result


def parse_rgthree_lora_info(data: dict | None) -> dict[str, Any]:
    """将 rgthree `/rgthree/api/loras/info` 响应适配为统一 LoRA 元数据。"""
    if not isinstance(data, dict) or not data:
        return {}
    # rgthree 响应可能是 {"data": {...}} 或直接返回单条对象
    payload = data.get("data") if isinstance(data.get("data"), dict) else data
    if not isinstance(payload, dict) or not payload:
        return {}

    raw_meta = payload.get("raw") if isinstance(payload.get("raw"), dict) else {}
    civitai_block = payload.get("civitai") if isinstance(payload.get("civitai"), dict) else {}
    usage_tips: dict[str, Any] = {}
    strength = _parse_float(payload.get("strength"))
    s_min = _parse_float(payload.get("strengthMin"))
    s_max = _parse_float(payload.get("strengthMax"))
    if strength is not None:
        usage_tips["strength"] = strength
    if s_min is not None and s_max is not None:
        usage_tips["strength_range"] = [s_min, s_max]

    trained_words: list[str] = []
    for candidate in (
        payload.get("trainedWords"),
        civitai_block.get("trainedWords"),
    ):
        if isinstance(candidate, list):
            for entry in candidate:
                if isinstance(entry, dict):
                    word = str(entry.get("word") or entry.get("text") or "").strip()
                    if word:
                        trained_words.append(word)
                elif isinstance(entry, str) and entry.strip():
                    trained_words.append(entry.strip())
        elif isinstance(candidate, str) and candidate.strip():
            trained_words.extend(_metadata_values(candidate))

    adapted: dict[str, Any] = {
        **raw_meta,
        "_source": "rgthree",
        "model_name": payload.get("name") or (civitai_block.get("model") or {}).get("name") or "",
        "base_model": payload.get("baseModel") or civitai_block.get("baseModel") or raw_meta.get("ss_base_model_version") or "",
        "trainedWords": trained_words,
        "notes": payload.get("userNote") or payload.get("notes") or "",
        "description": payload.get("description") or civitai_block.get("description") or "",
        "tags": payload.get("tags") or (civitai_block.get("model") or {}).get("tags") or [],
        "sha256": payload.get("sha256") or "",
        "civitai": civitai_block,
    }
    if usage_tips:
        adapted["usage_tips"] = usage_tips
    return normalize_lora_metadata(adapted)


def civitai_item_metadata(item: dict) -> dict:
    version = (item.get("modelVersions") or [{}])[0]
    if not isinstance(version, dict):
        version = {}
    model = {
        "name": item.get("name") or "",
        "description": item.get("description") or "",
        "tags": item.get("tags") or [],
        "type": item.get("type") or "",
    }
    return {
        "_source": "civitai",
        "model_name": item.get("name") or "",
        "base_model": version.get("baseModel") or "",
        "modelDescription": item.get("description") or "",
        "tags": item.get("tags") or [],
        "civitai": {
            "type": item.get("type") or version.get("type") or "",
            "baseModel": version.get("baseModel") or "",
            "trainedWords": version.get("trainedWords") or [],
            "description": version.get("description") or "",
            "model": model,
        },
    }


def lora_key_variants(value: Any) -> list[str]:
    text = str(value or "").replace("\\", "/").strip().strip("/")
    if not text:
        return []
    lowered = text.casefold()
    base = lowered.rsplit("/", 1)[-1]
    stem = base
    for ext in MODEL_EXTS:
        if stem.endswith(ext):
            stem = stem[: -len(ext)]
            break
    return list(dict.fromkeys((lowered, base, stem)))


def index_lora_manager_items(items: list[dict]) -> dict[str, dict]:
    index: dict[str, dict] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        metadata = item.get("metadata")
        if isinstance(metadata, dict):
            merged = dict(metadata)
            for key, value in item.items():
                merged.setdefault(key, value)
            item = merged
        for field in ("file_path", "relative_path", "file_name", "model_name", "name"):
            for key in lora_key_variants(item.get(field)):
                index.setdefault(key, item)
    return index
