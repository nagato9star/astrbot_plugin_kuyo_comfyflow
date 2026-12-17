"""LoRA 路径索引、元数据合并与训练标签提取，不访问网络。"""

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


def normalize_lora_metadata(
    metadata: dict | None, fallback: dict | None = None
) -> dict:
    """统一 LoRA Manager、Civitai 和本地模型头部的元数据字段。"""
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
        fallback.get("tags"),
    ):
        for tag in _metadata_values(value):
            if tag not in tags:
                tags.append(tag)

    trigger_words: list[str] = []
    for value in (
        civitai.get("trainedWords"),
        metadata.get("trainedWords"),
        fallback.get("trigger_words"),
    ):
        for word in _metadata_values(value):
            if word not in trigger_words:
                trigger_words.append(word)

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
        or fallback.get("description")
    )
    usage_tips = _usage_tips(
        metadata.get("usage_tips") or fallback.get("usage_tips")
    )
    notes = _clean_description(
        metadata.get("notes") or fallback.get("notes"), 6000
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
        or fallback.get("model_name")
    )
    source = (
        metadata.get("_source")
        or metadata.get("metadata_source")
        or fallback.get("source")
        or ("lora_manager" if metadata else "")
    )

    result: dict[str, Any] = {}
    if trigger_words:
        # Explicit trigger words (Civitai trainedWords / ss_activation_tags) can exceed 12 on multi-character packs.
        cap = TRIGGER_TOP_N if source in {"tag_frequency", "dataset"} else 64
        result["trigger_words"] = trigger_words[:cap]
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
    return result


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

# 触发词候选元数据键（civitai 训练器写入 __metadata__）
TRIGGER_KEYS = ("ss_activation_tags", "ss_tag_frequency", "ss_dataset_tags")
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


def extract_trigger_words(meta: dict | None) -> tuple[list[str], str]:
    """从 safetensors 头部元数据提取 LoRA 触发词。

    优先级：ss_activation_tags（作者显式指定）> ss_tag_frequency（按频率 top N）
    > ss_dataset_tags（训练集全部 tag 截断）。返回 (触发词列表, 来源标识)。

    ss_tag_frequency 回退时会过滤通用 danbooru 标签，只保留可能为
    风格/角色触发词的 tag。频率极低（≤1）的也排除。
    """
    if not meta:
        return [], ""

    def _clean(tag: str) -> str:
        # 清洗训练器写入的脏字符（BOM/零宽/空白）
        return tag.strip(" \ufeff\u200b\u200c").strip()

    activation = meta.get("ss_activation_tags")
    if activation:
        tags = [_clean(t) for t in str(activation).split(",") if _clean(t)]
        if tags:
            return tags, "activation"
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
                    if c > 1 and t not in bl
                ]
                if tags:
                    return tags, "tag_frequency"
        except (ValueError, TypeError):
            pass
    dataset = meta.get("ss_dataset_tags")
    if dataset:
        tags = [_clean(t) for t in str(dataset).split(",") if _clean(t)]
        if tags:
            return tags[: TRIGGER_TOP_N], "dataset"
    return [], ""
