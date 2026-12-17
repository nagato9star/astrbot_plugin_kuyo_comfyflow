"""槽位对应的节点类型、连线遍历与输入字段识别。"""

from __future__ import annotations

from typing import Any


SLOT_CLASS_HINTS: dict[str, tuple[str, ...]] = {
    "source_image": ("LoadImage",),
    "source_images": ("LoadImage",),
    "prompt": (
        "TextEncodeQwenImageEdit",
        "TextEncodeQwenImage21",
        "CR Prompt Text",
        "CLIPTextEncode",
        "DanbooruText",
        "String Literal",
        "PrimitiveStringMultiline",
        "CLIPTextEncodeSDXL",
    ),
    "negative": ("CLIPTextEncode", "CR Prompt Text", "CLIPTextEncodeSDXL"),
    "artist": ("CR Prompt Text", "DanbooruText", "CLIPTextEncode"),
    "quality": ("CR Prompt Text", "CLIPTextEncode"),
    "trigger_words": ("CR Prompt Text", "CLIPTextEncode"),
    "model": (
        "UNETLoader",
        "MOSSImageUNETLoader",
        "MOSSImageHFDiTLoader",
        "CheckpointLoaderSimple",
        "UNETLoaderGGUF",
        "CheckpointLoader",
        "UnetLoaderGGUF",
        "CheckpointLoaderNF4",
        "UnetLoaderGGUFAdvanced",
        "DiffusersLoader",
    ),
    "clip": (
        "CLIPLoader",
        "MOSSImageCLIPLoader",
        "DualCLIPLoader",
        "TripleCLIPLoader",
        "QuadrupleCLIPLoader",
        "CLIPLoaderGGUF",
        "DualCLIPLoaderGGUF",
    ),
    "vae": ("VAELoader",),
    "guidance": ("FluxGuidance",),
    "loras": (
        "Power Lora Loader (rgthree)",
        "LoraLoaderModelOnly",
        "LoraLoader",
        "LoraLoaderModelOnly (rgthree)",
    ),
    "size": (
        "EmptyLatentImage",
        "EmptySD3LatentImage",
        "EmptyFluxLatentImage",
        "EmptyFlux2LatentImage",
        "EmptyHunyuanLatentImage",
    ),
    "sampler": (
        "KSampler",
        "KSamplerAdvanced",
        "XB_ROCmKSampler",
        "XB_ROCmKSamplerAdvanced",
        "KSamplerSelect",
        "SamplerCustom",
        "SamplerCustomAdvanced",
    ),
    "sampler_2": (
        "KSampler",
        "KSamplerAdvanced",
        "XB_ROCmKSampler",
        "XB_ROCmKSamplerAdvanced",
        "KSamplerSelect",
        "SamplerCustom",
        "SamplerCustomAdvanced",
    ),
}

SAMPLER_CLASSES = set(SLOT_CLASS_HINTS["sampler"])
POWER_LORA_CLASS = "Power Lora Loader (rgthree)"
ANIMA_DROP_NODES = ("445", "446", "447")

# 外联整数 / 种子节点：双采样时 steps、seed 常接到这些节点而不是写在采样器 widget 上
INT_NODE_CLASSES = {
    "Int",
    "INT",
    "Integer",
    "PrimitiveInt",
    "Primitive integer",
    "easy int",
    "ImpactInt",
    "CR Integer",
    "JWInteger",
    "Int Literal",
    "CM_Int",
    "Seed",
    "Seed Everywhere",
    "ttN seed",
    "easy seed",
}
SEED_NODE_CLASSES = {
    "RandomNoise",
    "Noise_RandomNoise",
    "Seed",
    "Seed Everywhere",
    "easy seed",
    "ttN seed",
}
INT_VALUE_KEYS = ("value", "int", "integer", "number", "Number", "seed", "noise_seed")


def _is_link(val: Any) -> bool:
    return (
        isinstance(val, list) and len(val) == 2
        and isinstance(val[0], (str, int)) and not isinstance(val[0], bool)
        and isinstance(val[1], int) and not isinstance(val[1], bool) and val[1] >= 0
    )


def _is_int_node(node: dict | None) -> bool:
    if not isinstance(node, dict):
        return False
    cls = str(node.get("class_type") or "")
    if cls in INT_NODE_CLASSES:
        return True
    return cls.lower() in {"int", "integer", "primitiveint", "primitive integer"}


def _int_field(node: dict) -> str | None:
    ins = node.get("inputs") or {}
    for key in INT_VALUE_KEYS:
        if key in ins and not _is_link(ins.get(key)):
            return key
    for key in INT_VALUE_KEYS:
        if key in ins:
            return key
    return "value" if _is_int_node(node) else None


def _rank_sampler_ids(wf: dict) -> list[str]:
    """按「能控步数」排序：带 steps / 外联 Int 的 KSampler 优先于 KSamplerSelect。"""
    ranked: list[tuple[int, str]] = []
    for nid, node in wf.items():
        if not isinstance(node, dict):
            continue
        cls = str(node.get("class_type") or "")
        if cls not in SAMPLER_CLASSES:
            continue
        ins = node.get("inputs") or {}
        score = 0
        if "steps" in ins:
            score += 4
        if _is_link(ins.get("steps")):
            score += 3
        if cls in ("KSampler", "KSamplerAdvanced", "XB_ROCmKSamplerAdvanced"):
            score += 2
        if "seed" in ins or "noise_seed" in ins:
            score += 1
        ranked.append((score, str(nid)))
    ranked.sort(key=lambda x: (-x[0], int(x[1]) if x[1].isdigit() else 0))
    return [nid for _, nid in ranked]


def parse_node_option(raw: Any) -> str:
    """配置下拉保存的是 '353 — CR Prompt Text — 主提示词'，取出节点 id。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    for sep in (" — ", " - ", " | ", "|"):
        if sep in text:
            text = text.split(sep, 1)[0].strip()
            break
    return text


def format_node_option(nid: str, node: dict) -> str:
    cls = str(node.get("class_type") or "?")
    title = str((node.get("_meta") or {}).get("title") or "").strip()
    if title and title != cls:
        return f"{nid} — {cls} — {title}"
    return f"{nid} — {cls}"


def list_nodes(wf: dict) -> list[dict]:
    """给下拉框用的节点摘要。"""
    rows = []
    for nid, node in wf.items():
        if not isinstance(node, dict) or "class_type" not in node:
            continue
        cls = str(node.get("class_type") or "")
        title = str((node.get("_meta") or {}).get("title") or "")
        rows.append(
            {
                "id": str(nid),
                "class_type": cls,
                "title": title,
                "label": format_node_option(str(nid), node),
            }
        )
    rows.sort(key=lambda r: (r["class_type"], int(r["id"]) if str(r["id"]).isdigit() else 0))
    return rows


def node_options_for_slot(
    wf: dict,
    slot: str,
    selected: str = "",
    *,
    nodes: list[dict[str, str]] | None = None,
) -> list[str]:
    """某个槽位的下拉选项：候选类优先，当前选中值始终保留（O(N) 集合去重）。"""
    hints = set(SLOT_CLASS_HINTS.get(slot) or ())
    selected_id = parse_node_option(selected)
    rows = nodes if nodes is not None else list_nodes(wf)
    options = [""]
    seen: set[str] = {""}
    rest: list[str] = []
    for row in rows:
        label = row["label"]
        node = wf.get(row["id"]) or {}
        matches = node_matches_slot(node, slot)
        if (hints or slot in {"resolution", "custom_size", "aspect_ratio", "megapixels"}) and not matches and row["id"] != selected_id:
            rest.append(label)
            continue
        if label not in seen:
            seen.add(label)
            options.append(label)
    options.extend(rest)
    seen.update(rest)
    # selected 可能是裸节点 id（配置存 label、调用方传 node），去重须按 label 比较
    if selected and selected not in seen and selected_id:
        for row in rows:
            if row["id"] == selected_id:
                if row["label"] not in seen:
                    options.insert(1, row["label"])
                break
        else:
            options.insert(1, selected)
    return options


def node_matches_slot(node: dict, slot: str) -> bool:
    """Match an editable slot to a node class or a named workflow input."""
    if not isinstance(node, dict):
        return False
    classes = set(SLOT_CLASS_HINTS.get(slot) or ())
    cls = str(node.get("class_type") or "")
    if cls in classes:
        return True
    if slot not in {"resolution", "custom_size", "aspect_ratio", "megapixels"}:
        return False

    wanted = slot.casefold()
    title = str((node.get("_meta") or {}).get("title") or "")
    normalized_name = f"{cls} {title}".casefold().replace(" ", "_").replace("-", "_")
    fields = node.get("inputs") or {}
    aliases = {
        "resolution": {"resolution"},
        "custom_size": {"custom_size"},
        "aspect_ratio": {"aspect_ratio", "aspect", "ratio"},
        "megapixels": {"megapixels", "megapixel", "mp", "target_megapixels"},
    }[slot]
    if aliases.intersection(fields):
        return True
    if wanted in normalized_name and infer_field(node, slot) in fields:
        return True
    if slot == "custom_size" and "switch" in fields and "switch" in cls.casefold():
        return True
    return False


def _linked_node_id(wf: dict, value: Any) -> str | None:
    if not _is_link(value):
        return None
    nid = str(value[0])
    return nid if nid in wf else None


def _upstream_ids(wf: dict, roots: list[str]) -> set[str]:
    """Walk API-format input links without treating widget arrays as edges."""
    found: set[str] = set()
    pending = list(roots)
    while pending:
        nid = pending.pop()
        if nid in found or not isinstance(wf.get(nid), dict):
            continue
        found.add(nid)
        for value in (wf[nid].get("inputs") or {}).values():
            linked = _linked_node_id(wf, value)
            if linked is not None and linked not in found:
                pending.append(linked)
    return found


def _slot(nid: str, wf: dict, role: str, mode: str = "replace") -> dict:
    node = wf.get(nid) or {}
    field = infer_field(node, role)
    out: dict[str, Any] = {"node": str(nid), "mode": mode}
    if field:
        out["field"] = field
    return out


def infer_field(node: dict, role: str) -> str:
    ins = node.get("inputs") or {}
    cls = str(node.get("class_type") or "")
    if role == "source_image":
        return "image"
    if role == "source_images":
        return "image"
    if role in ("prompt", "artist", "quality", "trigger_words"):
        if "prompt" in ins:
            return "prompt"
        if "text" in ins:
            return "text"
        return "prompt" if cls == "CR Prompt Text" else "text"
    if role == "negative":
        return "text" if "text" in ins else "prompt"
    if role == "model":
        for key in ("unet_name", "ckpt_name"):
            if key in ins:
                return key
        if "Checkpoint" in cls:
            return "ckpt_name"
        return "unet_name"
    if role == "clip":
        for key in ("clip_name", "clip_name1", "clip_name2", "clip_name3", "clip_name4"):
            if key in ins:
                return key
        return "clip_name"
    if role == "vae":
        return "vae_name"
    if role == "guidance":
        return "strength"
    if role == "resolution":
        if "resolution" in ins:
            return "resolution"
        if _is_int_node(node):
            return _int_field(node) or "resolution"
        return "resolution"
    if role == "custom_size":
        for key in ("custom_size", "switch", "value", "boolean", "bool", "enabled"):
            if key in ins:
                return key
        return "custom_size"
    if role == "aspect_ratio":
        for key in ("aspect_ratio", "aspect", "ratio", "value"):
            if key in ins:
                return key
        return "aspect_ratio"
    if role == "megapixels":
        for key in ("megapixels", "megapixel", "target_megapixels", "mp", "value"):
            if key in ins:
                return key
        return "megapixels"
    if role == "size":
        return "width"
    if role == "sampler":
        if _is_int_node(node):
            return _int_field(node) or "value"
        if "noise_seed" in ins and "seed" not in ins:
            return "noise_seed"
        return "seed"
    if role == "loras":
        return "lora" if cls == POWER_LORA_CLASS else "lora_name"
    return ""
