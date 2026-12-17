"""工作流槽位：节点列表、自动检测、按映射写入。

运行时不再猜节点。人在配置/WebUI 下拉框里选定
「哪个节点是提示词 / KSampler / 底模 / LoRA / 尺寸」，
检测结果只作为下拉的初始建议。
"""

from __future__ import annotations

import ast
import json
import math
import re
from typing import Any

from astrbot.api import logger

# 对外保留原槽位接口，检测与导入模块均不依赖写入逻辑。
from .slot_detection import (
    _find_prompt_roles as _find_prompt_roles,
    detect_slots as detect_slots,
    looks_like_anima as looks_like_anima,
)
from .slot_nodes import (
    ANIMA_DROP_NODES as ANIMA_DROP_NODES,
    POWER_LORA_CLASS,
    SAMPLER_CLASSES,
    SEED_NODE_CLASSES,
    SLOT_CLASS_HINTS as SLOT_CLASS_HINTS,
    _int_field,
    _is_int_node,
    _is_link,
    _linked_node_id,
    format_node_option as format_node_option,
    infer_field,
    list_nodes as list_nodes,
    node_matches_slot as node_matches_slot,
    node_options_for_slot as node_options_for_slot,
    parse_node_option,
)
from .workflow_import import (
    is_api_workflow as is_api_workflow,
    is_ui_workflow as is_ui_workflow,
    normalize_workflow as normalize_workflow,
    ui_to_api as ui_to_api,
)

# 配置/WebUI 下拉框的槽位角色。值写入配方 defaults，节点 id 写入配方 slots。
SLOT_ROLES: tuple[tuple[str, str], ...] = (
    ("prompt", "用户要画的内容"),
    ("source_image", "编辑来源图片"),
    ("source_images", "编辑参考图输入（多选）"),
    ("resolution", "编辑输出分辨率"),
    ("custom_size", "按参考图自适配画布"),
    ("model", "底模"),
    ("loras", "LoRA"),
    ("size", "画面大小"),
    ("aspect_ratio", "分辨率选择器画幅比例"),
    ("megapixels", "分辨率选择器目标 MP"),
    ("sampler", "出图采样"),
    ("sampler_2", "第二段采样"),
    ("negative", "不要出现的东西"),
    ("artist", "画师风格"),
    ("quality", "画质词"),
    ("trigger_words", "LoRA 触发词"),
    ("clip", "文本编码器(CLIP)"),
    ("vae", "VAE"),
    ("guidance", "引导强度(Flux)"),
)
SLOT_BASIC = ("prompt", "model", "loras", "size", "sampler")
SLOT_HELP: dict[str, str] = {
    "prompt": "机器人会把用户的描述写到这里。必选。",
    "source_image": "图片编辑工作流中的 LoadImage 节点。上传后的图片文件名写到这里。",
    "source_images": "多参考图工作流的 LoadImage 节点，按节点顺序对应 images.image_1、images.image_2 等输入。",
    "resolution": "编辑分辨率输入；也可复用画面大小槽位，按参考图宽高比写入 EmptyLatentImage.width/height。0 保留原始尺寸。",
    "custom_size": "编辑工作流的 custom_size 开关；开启时由工作流使用分辨率选择器画布。",
    "aspect_ratio": "T2I 分辨率选择器的比例输入，例如 1:1、16:9；没有该节点时按画面大小槽位换算宽高。",
    "megapixels": "T2I 分辨率选择器的目标百万像素数，例如 1.0；没有该节点时按画面大小槽位换算宽高。",
    "model": "这套默认用哪颗底模。用户说换模型时也写到这里。",
    "loras": "这套默认挂哪些 LoRA。用户点名 LoRA 时覆盖这里。",
    "size": "生图时写入宽高；编辑时可按参考图比例把 resolution 换算后写入 EmptyLatentImage.width/height。",
    "sampler": "步数、精细程度写到这里。必选。双采样时选第一段。",
    "sampler_2": "双采样的第二段。可留空；映射后才会同步它的步数和种子，共享外联节点会自然联动。",
    "negative": "不想看到的东西。没有可留空。",
    "artist": "用户点名画师时写到这里。没有可留空。",
    "quality": "画质词。一般不用动。",
    "trigger_words": "某些 LoRA 必须带的触发词。选 LoRA 后会自动填。",
    "clip": "换文本编码器。Flux/Krea/Qwen 这类独立 CLIP 的模型才需要，可留空。",
    "vae": "换 VAE。模型用独立 VAE 时才需要，可留空。",
    "guidance": "FluxGuidance 之类的引导值节点。可留空。",
}


LORA_STRENGTH_MIN = -10.0
LORA_STRENGTH_MAX = 10.0


def normalize_lora_strength(value: Any, default: float = 0.8) -> float:
    """Validate a LoRA weight before putting it into a ComfyUI workflow."""
    try:
        strength = float(default if value is None else value)
    except (TypeError, ValueError) as e:
        raise ValueError("LoRA strength 必须是数字") from e
    if not math.isfinite(strength):
        raise ValueError("LoRA strength 不能是 NaN 或无穷大")
    if not LORA_STRENGTH_MIN <= strength <= LORA_STRENGTH_MAX:
        raise ValueError(
            f"LoRA strength 必须在 {LORA_STRENGTH_MIN:g} 到 {LORA_STRENGTH_MAX:g} 之间"
        )
    return strength


def _write_int_node(node: dict, value: int) -> bool:
    field = _int_field(node)
    if not field:
        return False
    node.setdefault("inputs", {})[field] = int(value)
    return True


def _resolve_linked_value(wf: dict, val: Any) -> Any:
    """外联整数节点上的当前数值；不是链接则原样返回。"""
    if not _is_link(val):
        return val
    node = wf.get(str(val[0]))
    if not isinstance(node, dict):
        return None
    field = _int_field(node)
    if not field:
        return None
    inner = (node.get("inputs") or {}).get(field)
    if inner is None or _is_link(inner):
        return None
    return inner


def _write_numeric_input(wf: dict, node: dict, field: str, value: int | float, *, as_int: bool = True) -> bool:
    """写采样器字段：若该口外联了数值节点，改目标节点且不断开连线。"""
    ins = node.setdefault("inputs", {})
    if field not in ins:
        return False
    written: int | float = int(value) if as_int else float(value)
    cur = ins.get(field)
    if _is_link(cur):
        target = wf.get(str(cur[0]))
        if isinstance(target, dict) and (
            _is_int_node(target) or str(target.get("class_type") or "") in SEED_NODE_CLASSES
        ):
            if as_int:
                return _write_int_node(target, int(value))
            target_field = _int_field(target)
            if target_field:
                target.setdefault("inputs", {})[target_field] = float(value)
                return True
        return False
    ins[field] = written
    return True


def collect_trigger_words(lora_meta: dict[str, Any] | None, loras: Any) -> str:
    """从 lora_meta 按已选 LoRA 拼触发词，去重保序。"""
    try:
        parsed = parse_lora(loras)
    except (ValueError, TypeError):
        return ""
    if not parsed or not lora_meta:
        return ""
    seen: set[str] = set()
    unique: list[str] = []
    for item in parsed:
        name = str(item.get("name") or "").strip()
        info = lora_meta.get(name) or {}
        for word in info.get("trigger_words") or []:
            text = str(word).strip()
            if text and text not in seen:
                seen.add(text)
                unique.append(text)
    return ", ".join(unique)


def slots_from_config(raw: Any) -> dict[str, Any]:
    """把配置对象 node_slots 收成配方 slots。"""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for role, _label in SLOT_ROLES:
        if role == "source_images":
            value = raw.get(role)
            if isinstance(value, str):
                values = value.split(",")
            elif isinstance(value, list):
                values = value
            else:
                values = []
            specs = []
            for item in values:
                node = parse_node_option(item.get("node") if isinstance(item, dict) else item)
                if node:
                    specs.append({"node": node, "field": "image", "mode": "replace"})
            if specs:
                out[role] = specs
            continue
        nid = parse_node_option(raw.get(role))
        if nid:
            out[role] = {"node": nid, "mode": "append" if role in ("negative", "quality") else "replace"}
    return out


def merge_slots(detected: dict[str, dict], configured: dict[str, dict]) -> dict[str, dict]:
    merged = dict(detected)
    merged.update(configured)
    return merged


def read_current_values(wf: dict, slots: dict[str, dict]) -> dict[str, Any]:
    """从映射节点读出配方要保存的值：底模、LoRA、尺寸、KSampler。"""
    values: dict[str, Any] = {}
    model_slot = slots.get("model")
    if model_slot:
        node = wf.get(str(model_slot["node"])) or {}
        field = model_slot.get("field") or infer_field(node, "model")
        val = (node.get("inputs") or {}).get(field)
        if isinstance(val, str) and val:
            values["model"] = val

    for role in ("clip", "vae"):
        spec = slots.get(role)
        if not spec:
            continue
        node = wf.get(str(spec["node"])) or {}
        field = spec.get("field") or infer_field(node, role)
        val = (node.get("inputs") or {}).get(field)
        if isinstance(val, str) and val:
            values[role] = val

    guidance_slot = slots.get("guidance")
    if guidance_slot:
        node = wf.get(str(guidance_slot["node"])) or {}
        val = (node.get("inputs") or {}).get("strength")
        if isinstance(val, (int, float)) and not _is_link(val):
            values["guidance"] = float(val)

    lora_slot = slots.get("loras")
    if lora_slot:
        values["loras"] = _read_loras(wf.get(str(lora_slot["node"])) or {})

    size_slot = slots.get("size")
    if size_slot:
        ins = (wf.get(str(size_slot["node"])) or {}).get("inputs") or {}
        if isinstance(ins.get("width"), (int, float)):
            values["width"] = int(ins["width"])
        if isinstance(ins.get("height"), (int, float)):
            values["height"] = int(ins["height"])

    sampler_slot = slots.get("sampler")
    if sampler_slot:
        node = wf.get(str(sampler_slot["node"])) or {}
        ins = node.get("inputs") or {}
        if _is_int_node(node):
            field = _int_field(node)
            raw = ins.get(field) if field else None
            if isinstance(raw, (int, float)):
                values["steps"] = int(raw)
        else:
            for key in ("steps", "cfg", "sampler_name", "sampler", "scheduler", "denoise"):
                val = ins.get(key)
                if _is_link(val):
                    val = _resolve_linked_value(wf, val)
                if val is None or isinstance(val, list):
                    continue
                if key == "sampler" and "sampler" not in values:
                    values["sampler_name"] = val
                else:
                    values[key] = val
    return values


def _read_loras(node: dict) -> list[dict]:
    ins = node.get("inputs") or {}
    cls = node.get("class_type")
    if cls == POWER_LORA_CLASS:
        out = []
        slots = sorted(
            (k for k, v in ins.items() if k.startswith("lora_") and isinstance(v, dict)),
            key=lambda k: int(k.split("_")[1]) if k.split("_")[1].isdigit() else 0,
        )
        for key in slots:
            spec = ins[key]
            if not spec.get("on"):
                continue
            name = str(spec.get("lora") or "").strip()
            if not name:
                continue
            try:
                strength = normalize_lora_strength(spec.get("strength", 0.8))
            except ValueError:
                strength = 0.8
            out.append({"name": name, "strength": strength})
        return out
    name = str(ins.get("lora_name") or "").strip()
    if not name:
        return []
    try:
        strength = normalize_lora_strength(
            ins.get("strength_model", ins.get("strength", 0.8))
        )
    except ValueError:
        strength = 0.8
    return [{"name": name, "strength": strength}]


def parse_lora(lora: Any) -> list[dict]:
    if lora is None:
        return []
    if isinstance(lora, list):
        parsed = lora
    elif isinstance(lora, dict):
        parsed = [lora]
    else:
        txt = str(lora).strip()
        if not txt or txt.lower() in ("none", "null"):
            return []
        try:
            parsed = json.loads(txt)
        except ValueError:
            try:
                parsed = ast.literal_eval(txt)
            except (ValueError, SyntaxError) as e:
                raise ValueError(f"lora 参数格式错误: {lora}") from e
    if isinstance(parsed, dict):
        parsed = [parsed]
    elif isinstance(parsed, str):
        parsed = [parsed]
    elif not isinstance(parsed, list):
        raise ValueError(f"lora 参数格式错误: {lora}")

    out: list[dict] = []
    for item in parsed:
        if isinstance(item, dict):
            if not str(item.get("name") or "").strip():
                continue  # 空名条目（杂交配方残留）直接忽略
            out.append(item)
        elif isinstance(item, str) and item.strip():
            out.append({"name": item})
        else:
            raise ValueError(f"lora 参数格式错误: {lora}")
    return out


_SNAP16_FAMILIES = ("moss", "qwen", "flux", "krea", "sd3", "anima", "chroma", "hidream", "zimage", "z-image")
_SNAP16_CLASSES = ("flux", "sd3", "hunyuan", "moss", "qwen")


def _prefer_snap16(family: str = "", size_class: str = "") -> bool:
    fam = str(family or "").strip().casefold()
    cls = str(size_class or "").strip().casefold()
    return any(tok in fam for tok in _SNAP16_FAMILIES) or any(tok in cls for tok in _SNAP16_CLASSES)


def resolve_size(
    width: int | None,
    height: int | None,
    size: str | None,
    presets: dict | None = None,
    *,
    family: str = "",
) -> tuple[int | None, int | None]:
    """画幅 token → 宽高。配方可带 size_presets（如 Flux/Qwen 家族的分辨率档）；
    方形画布按原生像素面积（及 DiT 16 像素对齐）换算，避免 Qwen/MOSS 被硬切回 SDXL 832x1216。"""
    token = str(size or "same").strip().lower()
    if presets and token in presets:
        preset = presets.get(token)
        if isinstance(preset, (list, tuple)) and len(preset) >= 2:
            try:
                pw, ph = int(preset[0]), int(preset[1])
            except (TypeError, ValueError):
                pw = ph = 0
            if pw > 0 and ph > 0:
                return pw, ph
    w, h = width or 0, height or 0
    if not w or not h:
        if "qwen" in str(family or "").casefold():
            if token == "portrait":
                return 1136, 1472
            if token == "landscape":
                return 1472, 1136
            if token == "square":
                return 1328, 1328
        if token == "portrait":
            return 832, 1216
        if token == "landscape":
            return 1216, 832
        if token == "square":
            return 1024, 1024
        return (w or None), (h or None)
    if token in ("", "same"):
        return w, h
    snap = 16 if _prefer_snap16(family) else 64
    if token == "portrait":
        if w == h:
            if w == 1024:
                return 832, 1216
            # 按 832:1216 (~0.684) 保持工作流原生总像素面积并按 16/64 对齐
            area = float(w) * float(h)
            ratio = 832.0 / 1216.0
            pw = min(8192, max(64, int(round(math.sqrt(area * ratio) / snap)) * snap))
            ph = min(8192, max(64, int(round(math.sqrt(area / ratio) / snap)) * snap))
            return pw, ph
        return min(w, h), max(w, h)
    if token == "landscape":
        if w == h:
            if w == 1024:
                return 1216, 832
            area = float(w) * float(h)
            ratio = 1216.0 / 832.0
            pw = min(8192, max(64, int(round(math.sqrt(area * ratio) / snap)) * snap))
            ph = min(8192, max(64, int(round(math.sqrt(area / ratio) / snap)) * snap))
            return pw, ph
        return max(w, h), min(w, h)
    if token == "square":
        sq_snap = 16 if _prefer_snap16(family) else 64
        side = int(round(math.sqrt(float(w) * float(h)) / sq_snap)) * sq_snap or 1024
        return side, side
    return w, h


_RATIO_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*[:x×/]\s*(\d+(?:\.\d+)?)")


def _ratio_from_text(raw: Any) -> float:
    """把 '16:9' / '4x3' / '3/2' / '1.78' 解析为正的宽高比。"""
    if isinstance(raw, bool):
        raise ValueError("aspect_ratio 格式无效，应为 宽:高（如 16:9）或正数")
    if isinstance(raw, (int, float)):
        ratio = float(raw)
    else:
        text = str(raw or "").strip()
        if not text:
            raise ValueError("aspect_ratio 必须是非空字符串")
        match = _RATIO_PATTERN.fullmatch(text)
        try:
            ratio = float(match.group(1)) / float(match.group(2)) if match else float(text)
        except (TypeError, ValueError) as e:
            raise ValueError("aspect_ratio 格式无效，应为 宽:高（如 16:9）或正数") from e
    if not math.isfinite(ratio) or ratio <= 0:
        raise ValueError("aspect_ratio 必须是正数比例")
    return ratio


def _fold_ratio_into_size(wf: dict, slots: dict, values: dict, *, family: str = "") -> None:
    """无专用分辨率选择器时，把 aspect_ratio/megapixels 请求换算成画布宽高。

    MOSS、Anima 等家族没有分辨率选择器节点，但都有画面大小槽位；
    这里按选择器语义折算：比例决定形状，MP（缺省沿用当前画布像素量）决定大小。
    已被换算消费的角色会从 values 中移除，剩余的交给专用槽位写入。
    """
    ratio_raw = values.get("aspect_ratio")
    mp_raw = values.get("megapixels")
    need_ratio = ratio_raw not in (None, "") and not slots.get("aspect_ratio")
    need_mp = mp_raw not in (None, "") and not slots.get("megapixels")
    if not need_ratio and not need_mp:
        return
    size_spec = slots.get("size")
    if not size_spec:
        missing = "aspect_ratio" if need_ratio else "megapixels"
        raise ValueError(f"工作流未映射 {missing} 输入，请先在工作台保存节点映射")
    size_node = wf.get(str(size_spec.get("node") or "")) or {}
    ins = size_node.get("inputs") or {}
    cur_w = values.get("width") if isinstance(values.get("width"), (int, float)) else ins.get("width")
    cur_h = values.get("height") if isinstance(values.get("height"), (int, float)) else ins.get("height")
    cur_ok = (
        isinstance(cur_w, (int, float)) and isinstance(cur_h, (int, float))
        and not isinstance(cur_w, bool) and not isinstance(cur_h, bool)
        and cur_w > 0 and cur_h > 0
    )

    if ratio_raw not in (None, ""):
        ratio = _ratio_from_text(ratio_raw)
    elif cur_ok:
        ratio = float(cur_w) / float(cur_h)
    else:
        ratio = 1.0
    if mp_raw not in (None, ""):
        try:
            mp = float(mp_raw)
        except (TypeError, ValueError) as e:
            raise ValueError("megapixels 必须是数字") from e
        if not math.isfinite(mp) or not 0.1 <= mp <= 64:
            raise ValueError("megapixels 必须在 0.1 到 64 之间")
        area = mp * 1_000_000.0
    elif cur_ok:
        area = float(cur_w) * float(cur_h)
    else:
        area = 1_048_576.0

    # DiT 系（MOSS/Qwen/Flux/SD3/Anima/Krea）画布按 16 对齐，其余按 ComfyUI 常规的 8 对齐
    snap = 16 if _prefer_snap16(family, str(size_node.get("class_type") or "")) else 8
    width = min(8192, max(64, int(round(math.sqrt(area * ratio) / snap)) * snap))
    height = min(8192, max(64, int(round(math.sqrt(area / ratio) / snap)) * snap))
    values["width"], values["height"] = width, height
    if need_ratio:
        values.pop("aspect_ratio", None)
    if need_mp:
        values.pop("megapixels", None)


def source_image_slots(wf: dict, slots: Any) -> list[dict]:
    """Resolve ordered image mappings without silently dropping or reordering ports."""
    if not isinstance(slots, dict):
        raise ValueError("工作流节点映射必须是对象")
    if "source_images" in slots:
        specs = slots["source_images"]
        if not isinstance(specs, list):
            raise ValueError("source_images 必须是有序节点列表")
        if not specs and slots.get("source_image") not in (None, ""):
            specs = [slots["source_image"]]
    else:
        spec = slots.get("source_image")
        specs = [spec] if spec not in (None, "") else []
    result, seen = [], set()
    for spec in specs:
        if isinstance(spec, str):
            spec = {"node": spec}
        if not isinstance(spec, dict):
            raise ValueError("参考图映射必须包含 node 字段")
        nid = parse_node_option(spec.get("node"))
        node = wf.get(nid)
        if not isinstance(node, dict) or node.get("class_type") != "LoadImage":
            raise ValueError(f"参考图映射 {nid or '(空)'} 未指向有效 LoadImage")
        if "image" not in (node.get("inputs") or {}):
            raise ValueError(f"参考图节点 {nid} 缺少 image 输入")
        if nid in seen:
            raise ValueError(f"参考图节点 {nid} 重复映射，会覆盖前一张图片")
        seen.add(nid)
        result.append({**spec, "node": nid, "field": "image"})
    return result


def _artist_core(text: str) -> str:
    """取画师串的可比较核心：去掉 (@名字:1.2) 这类外层权重写法。"""
    t = text.strip()
    m = re.fullmatch(r"\(\s*(@.*?)\s*:\s*[\d.]+\s*\)", t)
    return m.group(1).strip() if m else t


def _merge_artist_into_prompt(prompt: str, artist: str) -> tuple[str, bool]:
    """工作流没有画师槽位时，把画师串并入正面提示词。

    已经出现过同名画师就不再重复追加；返回 (新提示词, 是否发生合并)。
    """
    a = artist.strip()
    if not a:
        return prompt, False
    p = prompt.strip()
    core = _artist_core(a)
    if core and core in p:
        return prompt, False
    if not p:
        return a, True
    return f"{p}, {a}", True


def _prepend_trigger_words(prompt: str, trigger_words: str) -> str:
    """把正文里没有的 LoRA 触发词按原样放在开头。"""
    missing = []
    seen: set[str] = set()
    for word in re.split("[,，]", trigger_words):
        word = word.strip()
        if not word or word in seen:
            continue
        seen.add(word)
        if not re.search(rf"(?<!\w){re.escape(word)}(?!\w)", prompt):
            missing.append(word)
    if not missing:
        return prompt
    return ", ".join([*missing, prompt] if prompt else missing)


def apply_slots(
    wf: dict,
    slots: dict[str, Any],
    values: dict[str, Any],
    *,
    prefix: str | None = None,
    drop_nodes: list[str] | None = None,
    family: str = "",
) -> dict:
    """按已确认的槽位写节点。None 值跳过。"""
    if values.get("prompt") is not None:
        prompt_node = str((slots.get("prompt") or {}).get("node") or "")
        if prompt_node not in wf or prompt_node in {str(n) for n in (drop_nodes or [])}:
            raise ValueError("主提示词映射已失效，请在工作台重新确认工作流节点映射")
    if drop_nodes:
        for nid in drop_nodes:
            wf.pop(str(nid), None)

    # 槽位指向的节点必须存在，否则对应值会被静默丢弃；统一先告警。
    for role, spec in (slots or {}).items():
        specs = spec if role == "source_images" and isinstance(spec, list) else [spec]
        for item in specs:
            nid = str((item or {}).get("node") or "") if isinstance(item, dict) else ""
            if nid and nid not in wf:
                logger.warning(
                    f"[slot_mapping] 配方槽位 {role} 指向节点 {nid}，但当前工作流里没有它，该槽位本轮不会写入"
                )

    prompt = values.get("prompt")
    trigger_words = values.get("trigger_words")
    trigger_slot = slots.get("trigger_words")
    if trigger_slot:
        node = wf.get(str(trigger_slot["node"])) or {}
        field = trigger_slot.get("field") or infer_field(node, "trigger_words")
        if field not in (node.get("inputs") or {}):
            trigger_slot = None
    if prompt is not None and trigger_words and not trigger_slot:
        prompt = _prepend_trigger_words(str(prompt), str(trigger_words))

    artist_value = values.get("artist")
    if prompt is not None and artist_value and not slots.get("artist"):
        merged_prompt, merged = _merge_artist_into_prompt(str(prompt), str(artist_value))
        if merged:
            prompt = merged_prompt
            logger.info("[slot_mapping] 工作流没有映射画师槽位，画师串已并入正面提示词")
    if prompt is not None and slots.get("prompt"):
        _write_text(wf, slots["prompt"], str(prompt), role="prompt")

    source_image = values.get("source_image")
    if source_image is not None and slots.get("source_image"):
        spec = slots["source_image"]
        node = wf.get(str(spec["node"]))
        if node is not None:
            field = spec.get("field") or infer_field(node, "source_image")
            node.setdefault("inputs", {})[field] = str(source_image)

    source_images = values.get("source_images")
    if source_images is not None:
        source_specs = source_image_slots(wf, slots)
        if not isinstance(source_images, list):
            raise ValueError("多图来源映射必须是图片名与节点列表")
        if len(source_images) > len(source_specs):
            raise ValueError(f"工作流只映射了 {len(source_specs)} 个参考图输入")
        for spec, filename in zip(source_specs, source_images):
            node = wf.get(str((spec or {}).get("node") or ""))
            if node is None:
                raise ValueError("多图来源映射的 LoadImage 节点不存在")
            field = (spec or {}).get("field") or infer_field(node, "source_image")
            node.setdefault("inputs", {})[field] = str(filename)

    if artist_value is not None and slots.get("artist"):
        spec = slots["artist"]
        if values.get("artist_mode") in {"append", "replace"}:
            spec = {**spec, "mode": values["artist_mode"]}
        _write_text(wf, spec, str(artist_value), role="artist")
    if trigger_words is not None and trigger_slot:
        _write_text(wf, trigger_slot, str(trigger_words), role="trigger_words")

    for role in ("negative", "quality"):
        val = values.get(role)
        if val is not None and slots.get(role):
            _write_text(wf, slots[role], str(val), role=role)

    model = values.get("model")
    if model is not None and slots.get("model"):
        spec = slots["model"]
        node = wf.get(str(spec["node"]))
        if node is not None:
            field = spec.get("field") or infer_field(node, "model")
            node.setdefault("inputs", {})[field] = str(model)

    # 文本编码器 / VAE：与底模同类的字符串覆盖（换家族模型时由配方模板保证结构正确）
    for role in ("clip", "vae"):
        val = values.get(role)
        if val is None or not slots.get(role):
            continue
        spec = slots[role]
        node = wf.get(str(spec["node"]))
        if node is not None:
            field = spec.get("field") or infer_field(node, role)
            node.setdefault("inputs", {})[field] = str(val)

    guidance = values.get("guidance")
    if guidance is not None and slots.get("guidance"):
        spec = slots["guidance"]
        node = wf.get(str(spec["node"]))
        if node is not None:
            try:
                node.setdefault("inputs", {})["strength"] = float(guidance)
            except (TypeError, ValueError):
                pass

    _fold_ratio_into_size(wf, slots, values, family=family)

    for role in ("resolution", "custom_size", "aspect_ratio", "megapixels"):
        value = values.get(role)
        if value is None:
            continue
        spec = slots.get(role)
        if not spec:
            raise ValueError(f"工作流未映射 {role} 输入，请先在工作台保存节点映射")
        node = wf.get(str(spec.get("node") or ""))
        if node is None:
            raise ValueError(f"{role} 槽位映射的节点不存在")
        field = spec.get("field") or infer_field(node, role)
        if not field or field not in (node.get("inputs") or {}):
            raise ValueError(f"{role} 映射节点缺少输入字段 {field or '(空)'}，请重新确认映射")
        if role == "resolution":
            if isinstance(value, bool):
                raise ValueError("resolution 必须是 0 到 8192 之间的整数")
            try:
                numeric = float(value)
            except (TypeError, ValueError) as e:
                raise ValueError("resolution 必须是 0 到 8192 之间的整数") from e
            if not math.isfinite(numeric) or not numeric.is_integer() or not 0 <= numeric <= 8192:
                raise ValueError("resolution 必须是 0 到 8192 之间的整数")
            value = int(numeric)
        elif role == "custom_size" and not isinstance(value, bool):
            raise ValueError("custom_size 必须是布尔值")
        elif role == "aspect_ratio":
            if not isinstance(value, str) or not value.strip():
                raise ValueError("aspect_ratio 必须是非空字符串")
            value = value.strip()
        elif role == "megapixels":
            try:
                value = float(value)
            except (TypeError, ValueError) as e:
                raise ValueError("megapixels 必须是数字") from e
            if not math.isfinite(value) or not 0.1 <= value <= 64:
                raise ValueError("megapixels 必须在 0.1 到 64 之间")
        node.setdefault("inputs", {})[field] = value

    if values.get("loras") is not None and slots.get("loras"):
        _apply_loras(wf, str(slots["loras"]["node"]), parse_lora(values.get("loras")))
    elif values.get("lora") is not None and slots.get("loras"):
        _apply_loras(wf, str(slots["loras"]["node"]), parse_lora(values.get("lora")))

    width, height = values.get("width"), values.get("height")
    size_token = values.get("size")
    if isinstance(size_token, str) and size_token and size_token not in ("same",):
        rw = width if isinstance(width, int) else None
        rh = height if isinstance(height, int) else None
        if slots.get("size") and (rw is None or rh is None):
            ins = (wf.get(str(slots["size"]["node"])) or {}).get("inputs") or {}
            rw = rw or (int(ins["width"]) if isinstance(ins.get("width"), (int, float)) else None)
            rh = rh or (int(ins["height"]) if isinstance(ins.get("height"), (int, float)) else None)
        width, height = resolve_size(rw, rh, size_token)

    if (width is not None or height is not None) and slots.get("size"):
        node = wf.get(str(slots["size"]["node"]))
        if not isinstance(node, dict):
            raise ValueError("画面大小映射的节点不存在")
        ins = node.setdefault("inputs", {})
        if any(value is not None and key not in ins for key, value in (("width", width), ("height", height))):
            raise ValueError("画面大小映射节点缺少 width/height 输入，请重新确认映射")
        if width is not None:
            ins["width"] = int(width)
        if height is not None:
            ins["height"] = int(height)

    sampler_spec = slots.get("sampler")
    sampler2_spec = slots.get("sampler_2")
    sampler_keys = ("steps", "cfg", "sampler_name", "scheduler", "denoise", "seed")
    target_id = str(sampler_spec["node"]) if sampler_spec else (
        str(sampler2_spec["node"]) if sampler2_spec else ""
    )
    extra_ids = []
    if sampler2_spec and str(sampler2_spec["node"]) != target_id:
        extra_ids.append(str(sampler2_spec["node"]))
    if target_id and any(values.get(k) is not None for k in sampler_keys):
        _apply_sampler(wf, target_id, values, extra_ids=extra_ids)

    if prefix is not None:
        for node in wf.values():
            if isinstance(node, dict) and node.get("class_type") == "SaveImage":
                node.setdefault("inputs", {})["filename_prefix"] = prefix
                break
    return wf


def _write_text(wf: dict, spec: dict, text: str, *, role: str) -> None:
    node = wf.get(str(spec["node"]))
    if node is None:
        return
    field = spec.get("field") or infer_field(node, role)
    ins = node.setdefault("inputs", {})
    seen = {str(spec["node"])}
    while _is_link(ins.get(field)):
        target_id = _linked_node_id(wf, ins[field])
        if target_id is None or target_id in seen:
            raise ValueError(f"{role} 文本映射的连线无效，请重新确认节点映射")
        seen.add(target_id)
        node = wf[target_id]
        ins = node.setdefault("inputs", {})
        fields = [key for key in ("prompt", "text", "string", "value") if isinstance(ins.get(key), str) or _is_link(ins.get(key))]
        if len(fields) != 1:
            raise ValueError(f"{role} 文本由多个输入组合，请映射实际可编辑的文本节点")
        field = fields[0]
    mode = spec.get("mode") or ("append" if role in ("negative", "quality") else "replace")
    if mode == "append":
        existing = str(ins.get(field) or "").strip()
        if existing:
            if not text:
                return
            # 词级大小写无关去重，防止 negative/quality/artist 重复叠加（如 3d, 3d, realistic）
            existing_tokens = {
                re.sub(r"\s+", " ", part).strip().casefold()
                for part in existing.split(",")
                if part.strip()
            }
            additions: list[str] = []
            seen_add: set[str] = set()
            for part in text.split(","):
                clean = part.strip()
                norm = re.sub(r"\s+", " ", clean).strip().casefold()
                if not clean or norm in existing_tokens or norm in seen_add:
                    continue
                seen_add.add(norm)
                additions.append(clean)
            if additions:
                sep = " " if existing.endswith(",") else ", "
                ins[field] = f"{existing}{sep}{', '.join(additions)}"
            return
    ins[field] = text


def _apply_sampler(
    wf: dict,
    nid: str,
    values: dict[str, Any],
    extra_ids: list[str] | None = None,
) -> None:
    node = wf.get(nid)
    if node is None:
        return

    # 采样参数只属于工作流档案明确映射的节点。共享的外联 Int 会自然联动，
    # 未映射的其它采样器保持模板原值。
    mapped_ids = list(dict.fromkeys([nid, *(extra_ids or [])]))
    sampler_ids = [
        sid
        for sid in mapped_ids
        if str((wf.get(sid) or {}).get("class_type") or "") in SAMPLER_CLASSES
    ]
    primary = nid if nid in sampler_ids else ""

    seed = values.get("seed")
    if seed is not None:
        _apply_seed_all(wf, sampler_ids or [nid], int(seed))

    steps = values.get("steps")
    if steps is not None:
        if _is_int_node(node):
            _write_int_node(node, int(steps))
        if sampler_ids:
            _apply_steps_dual(wf, primary, sampler_ids, int(steps))

    target = wf.get(primary) if primary else None
    if target is None:
        return
    ins = target.setdefault("inputs", {})
    if values.get("cfg") is not None:
        if not _write_numeric_input(wf, target, "cfg", float(values["cfg"]), as_int=False):
            if "cfg" in ins and not _is_link(ins.get("cfg")):
                ins["cfg"] = float(values["cfg"])
    if values.get("sampler_name"):
        sname = str(values["sampler_name"])
        if "sampler_name" in ins and not _is_link(ins.get("sampler_name")):
            ins["sampler_name"] = sname
        elif "sampler" in ins and not _is_link(ins.get("sampler")):
            ins["sampler"] = sname
    if values.get("scheduler") and "scheduler" in ins and not _is_link(ins.get("scheduler")):
        ins["scheduler"] = str(values["scheduler"])
    if values.get("denoise") is not None:
        if not _write_numeric_input(wf, target, "denoise", float(values["denoise"]), as_int=False):
            if "denoise" in ins and not _is_link(ins.get("denoise")):
                ins["denoise"] = float(values["denoise"])


def _apply_seed_all(wf: dict, sampler_ids: list[str], seed: int) -> None:
    seen: set[str] = set()
    for sid in sampler_ids:
        snode = wf.get(sid)
        if not isinstance(snode, dict):
            continue
        ins = snode.get("inputs") or {}
        for field in ("seed", "noise_seed"):
            if field in ins:
                _write_numeric_input(wf, snode, field, seed)
        noise = ins.get("noise")
        if _is_link(noise):
            tid = str(noise[0])
            tnode = wf.get(tid)
            if tid not in seen and isinstance(tnode, dict) and str(tnode.get("class_type") or "") in SEED_NODE_CLASSES:
                _write_int_node(tnode, seed)
                seen.add(tid)


def _apply_steps_to_node(wf: dict, node: dict | None, steps: int, written_ints: set[str]) -> None:
    if not isinstance(node, dict):
        return
    ins = node.get("inputs") or {}
    if "steps" in ins:
        cur = ins.get("steps")
        if _is_link(cur):
            tid = str(cur[0])
            tnode = wf.get(tid)
            if tid not in written_ints and isinstance(tnode, dict) and _is_int_node(tnode):
                _write_int_node(tnode, steps)
                written_ints.add(tid)
            return
        ins["steps"] = int(steps)
        return
    sigmas = ins.get("sigmas")
    hops = 0
    while _is_link(sigmas) and hops < 6:
        hops += 1
        snode = wf.get(str(sigmas[0]))
        if not isinstance(snode, dict):
            break
        sins = snode.get("inputs") or {}
        if "steps" in sins:
            _apply_steps_to_node(wf, snode, steps, written_ints)
            return
        sigmas = sins.get("sigmas") or sins.get("input")


def _apply_steps_dual(
    wf: dict,
    primary: str,
    sampler_ids: list[str],
    steps: int,
) -> None:
    """步数写入主采样器；若第二段采样器为独立低步数精修/加速段（非外联共享或续采），保留其原步数防过曝。"""
    written: set[str] = set()
    primary_node = wf.get(primary) if primary else None
    primary_orig_steps = (
        (primary_node.get("inputs") or {}).get("steps")
        if isinstance(primary_node, dict)
        else None
    )
    if primary:
        _apply_steps_to_node(wf, primary_node, steps, written)
    for sid in dict.fromkeys(sampler_ids):
        if not sid or sid == primary:
            continue
        snode = wf.get(sid)
        if not isinstance(snode, dict):
            continue
        sins = snode.get("inputs") or {}
        sec_steps = sins.get("steps")
        # 独立低步数精修/Turbo 加速二段（如主采样 28 步、二段 4-8 步且无 start_at_step）不强行覆写
        if (
            isinstance(primary_orig_steps, (int, float))
            and isinstance(sec_steps, (int, float))
            and not isinstance(sec_steps, bool)
            and primary_orig_steps >= 16
            and 1 <= sec_steps <= primary_orig_steps * 0.45
            and "start_at_step" not in sins
        ):
            continue
        _apply_steps_to_node(wf, snode, steps, written)


def _apply_loras(wf: dict, nid: str, parsed: list[dict]) -> None:
    node = wf.get(nid)
    if node is None:
        logger.warning(
            f"[slot_mapping] 配方的 loras 槽位指向节点 {nid}，但它不在当前工作流里，本轮 LoRA 全部未写入"
        )
        return
    if node.get("class_type") == POWER_LORA_CLASS:
        # loras 槽位只拥有当前 Power Loader 的 lora_N。其它 LoRA 节点属于
        # 工作流固定结构；例如 Anima 独立加速节点服务于第二段采样，不随
        # 可选画风/角色 LoRA 的覆盖或清空而改变。
        ins = node.setdefault("inputs", {})
        slots = sorted(
            (k for k, v in ins.items() if k.startswith("lora_") and isinstance(v, dict)),
            key=lambda k: int(k.split("_")[1]) if k.split("_")[1].isdigit() else 0,
        )
        # Power Lora Loader 的 lora_N 是动态可选输入。有些 API 工作流未序列化
        # lora_N，不能只覆盖已有插槽；需按保存的配方主动创建它们。
        numeric_slots = [
            int(slot.split("_", 1)[1])
            for slot in slots
            if slot.split("_", 1)[1].isdigit()
        ]
        next_slot = max(numeric_slots, default=0) + 1
        used_slots: list[str] = []
        unused_slots = list(slots)
        for spec in parsed:
            name = str(spec.get("name") or "").strip()
            normalized_name = name.replace("/", "\\").casefold()
            # 工作流经常预留多个带文件名的槽位（krea2.json 的
            # masterpieces 在 lora_2）。优先复用同名槽位，保持工作流槽位语义。
            slot = next(
                (
                    candidate
                    for candidate in unused_slots
                    if str(ins[candidate].get("lora") or "")
                    .replace("/", "\\")
                    .casefold()
                    == normalized_name
                ),
                None,
            )
            if slot is None and unused_slots:
                slot = unused_slots[0]
            if slot is None:
                while f"lora_{next_slot}" in ins:
                    next_slot += 1
                slot = f"lora_{next_slot}"
                next_slot += 1
            existing_strength = (
                ins[slot].get("strength")
                if slot in ins
                and isinstance(ins[slot], dict)
                and str(ins[slot].get("lora") or "").replace("/", "\\").casefold() == normalized_name
                else None
            )
            raw_strength = spec.get("strength")
            if raw_strength is None:
                raw_strength = existing_strength if existing_strength is not None else 0.8
            ins[slot] = {
                "on": True,
                "lora": name,
                "strength": normalize_lora_strength(raw_strength),
            }
            used_slots.append(slot)
            if slot in unused_slots:
                unused_slots.remove(slot)
        for slot in slots:
            if slot not in used_slots:
                ins[slot]["on"] = False
        return

    # 单节点 LoraLoader / 从该节点起的 LoraLoaderModelOnly 链
    chain = _collect_lora_chain(wf, start=nid)
    if not chain and node.get("class_type") in ("LoraLoader", "LoraLoaderModelOnly"):
        chain = [nid]
    for i, cid in enumerate(chain):
        target = wf.get(cid)
        if target is None:
            continue
        tins = target.setdefault("inputs", {})
        if i < len(parsed):
            spec = parsed[i]
            if spec.get("name"):
                tins["lora_name"] = str(spec["name"])
            if "strength" in spec:
                tins["strength_model"] = normalize_lora_strength(spec["strength"])
                if "strength_clip" in tins and not isinstance(tins.get("strength_clip"), list):
                    tins["strength_clip"] = normalize_lora_strength(spec["strength"])
        else:
            tins["strength_model"] = 0.0


def _collect_lora_chain(wf: dict, start: str | None = None) -> list[str]:
    if start and (wf.get(start) or {}).get("class_type") in (
        "LoraLoaderModelOnly",
        "LoraLoader",
    ):
        cur = start
    else:
        cur = None
        for nid, node in wf.items():
            if isinstance(node, dict) and node.get("class_type") == "UNETLoader":
                cur = nid
                break
        if cur is None:
            return []
    chain: list[str] = []
    seen = {cur}
    for _ in range(50):
        nxt = None
        for nid, node in wf.items():
            if nid in seen or not isinstance(node, dict):
                continue
            ins = node.get("inputs") or {}
            if (
                node.get("class_type") == "LoraLoaderModelOnly"
                and isinstance(ins.get("model"), list)
                and str(ins["model"][0]) == str(cur)
            ):
                chain.append(nid)
                nxt = nid
                seen.add(nid)
                break
        if nxt is None:
            break
        cur = nxt
    return chain
