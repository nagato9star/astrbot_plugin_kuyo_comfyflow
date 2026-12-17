"""识别导入格式，将画布工作流转换为 API 工作流。"""

from __future__ import annotations

from typing import Any

from astrbot.api import logger

from .slot_nodes import POWER_LORA_CLASS, _upstream_ids


_WIDGET_SKIP = {"fixed", "randomize", "increment", "decrement", "increment-1", "decrement-1"}


def is_api_workflow(data: Any) -> bool:
    if not isinstance(data, dict) or not data:
        return False
    if isinstance(data.get("nodes"), list):
        return False
    vals = [v for v in data.values() if isinstance(v, dict)]
    if not vals:
        return False
    return sum(1 for v in vals if "class_type" in v) >= max(1, len(vals) // 2)


def is_ui_workflow(data: Any) -> bool:
    return isinstance(data, dict) and isinstance(data.get("nodes"), list)


def normalize_workflow(data: dict, object_info: dict | None = None) -> dict:
    """把导入的 JSON 收成 API 格式。UI 格式需要 object_info 才能可靠转换。"""
    if is_api_workflow(data):
        return {str(k): v for k, v in data.items() if isinstance(v, dict) and "class_type" in v}
    if is_ui_workflow(data):
        wf = ui_to_api(data, object_info)
        if object_info is not None:
            missing = {
                nid: str(node.get("class_type") or "")
                for nid, node in wf.items()
                if node.get("class_type") not in object_info
            }
            if missing:
                outputs = [
                    nid for nid, node in wf.items()
                    if (object_info.get(str(node.get("class_type") or "")) or {}).get("output_node")
                    or node.get("class_type") in {"SaveImage", "PreviewImage", "SaveImageWithAlpha"}
                ]
                if not outputs:
                    raise ValueError("工作流中没有可识别的输出节点，无法判断缺失节点是否可移除")
                active = _upstream_ids(wf, outputs)
                required_missing = {nid: cls for nid, cls in missing.items() if nid in active}
                if required_missing:
                    detail = "、".join(f"{nid} ({cls})" for nid, cls in required_missing.items())
                    raise ValueError(f"工作流输出依赖未安装节点：{detail}")
                for nid in missing:
                    wf.pop(nid)
                logger.info(
                    "[ComfyUIDirect] 导入时移除 %d 个未安装且不参与输出的 UI 节点",
                    len(missing),
                )
        return wf
    raise ValueError("无法识别工作流格式。请在 ComfyUI 使用 Save (API Format) 再导入。")


def ui_to_api(ui: dict, object_info: dict | None = None) -> dict:
    """ComfyUI 前端 {nodes, links} → API {nid: {class_type, inputs}}。"""
    nodes = ui.get("nodes") or []
    raw_links = ui.get("links") or []
    links_by_id: dict[int, list] = {}
    for link in raw_links:
        if isinstance(link, list) and len(link) >= 5:
            links_by_id[int(link[0])] = link

    out: dict[str, dict] = {}
    for node in nodes:
        if not isinstance(node, dict):
            continue
        nid = str(node.get("id"))
        cls = str(node.get("type") or node.get("class_type") or "")
        if not nid or not cls:
            continue
        inputs: dict[str, Any] = {}
        for inp in node.get("inputs") or []:
            if not isinstance(inp, dict):
                continue
            name = inp.get("name")
            link_id = inp.get("link")
            if name is None or link_id is None:
                continue
            link = links_by_id.get(int(link_id))
            if not link:
                continue
            inputs[str(name)] = [str(link[1]), int(link[2])]

        widgets = list(node.get("widgets_values") or [])
        widget_names = _widget_input_names(cls, object_info)
        # Seed controls live only in UI workflows. Keep literal strings such as
        # a prompt of "fixed" intact on nodes without a seed widget.
        if "seed" in widget_names or "noise_seed" in widget_names:
            widgets = [v for v in widgets if not (isinstance(v, str) and v.lower() in _WIDGET_SKIP)]
        used = set(inputs)
        # ComfyUI may retain widget values even when those inputs are linked.
        # Other UI exports compact them away. Choose by the actual array size.
        full_widget_layout = len(widgets) >= len(widget_names)
        wi = 0
        for name in widget_names:
            if name in used:
                if full_widget_layout and wi < len(widgets):
                    wi += 1
                continue
            if wi >= len(widgets):
                break
            inputs[name] = widgets[wi]
            wi += 1

        if cls == POWER_LORA_CLASS:
            lora_index = 1
            for value in node.get("widgets_values") or []:
                if not isinstance(value, dict) or not {"on", "lora", "strength"} <= value.keys():
                    continue
                inputs[f"lora_{lora_index}"] = {
                    "on": bool(value["on"]),
                    "lora": value["lora"],
                    "strength": value["strength"],
                }
                lora_index += 1
        # 没有 object_info 时：把剩余 widgets 按常见字段名尽量填
        if object_info is None and wi < len(widgets):
            for guess, val in zip(
                ("seed", "steps", "cfg", "sampler_name", "scheduler", "denoise", "text", "prompt"),
                widgets[wi:],
            ):
                if guess not in inputs:
                    inputs[guess] = val

        meta = {}
        title = node.get("title")
        if title:
            meta["title"] = title
        pos = node.get("pos")
        if isinstance(pos, (list, tuple)) and len(pos) >= 2:
            meta["pos"] = {"x": pos[0], "y": pos[1]}
        elif isinstance(pos, dict):
            meta["pos"] = pos
        entry: dict[str, Any] = {"class_type": cls, "inputs": inputs}
        if meta:
            entry["_meta"] = meta
        out[nid] = entry

    if not out:
        raise ValueError("UI 工作流里没有可转换的节点。请改用 Save (API Format)。")
    if object_info is None:
        logger.warning("[ComfyUIDirect] UI 格式在无 object_info 时按启发式转换，字段可能错位")
    return out


def _widget_input_names(cls: str, object_info: dict | None) -> list[str]:
    if not object_info:
        return []
    info = object_info.get(cls) or {}
    spec = info.get("input") or {}
    input_order = info.get("input_order") or {}
    names: list[str] = []
    for bucket in ("required", "optional"):
        block = spec.get(bucket) or {}
        if not isinstance(block, dict):
            continue
        ordered = input_order.get(bucket) if isinstance(input_order, dict) else None
        keys = list(ordered) if isinstance(ordered, list) else []
        keys.extend(name for name in block if name not in keys)
        for name in keys:
            typ = block.get(name)
            if _is_widget_spec(typ):
                names.append(name)
    return names


def _is_widget_spec(typ: Any) -> bool:
    if not isinstance(typ, list) or not typ:
        return False
    # 强制连线输入没有控件，不能占用 widgets_values 的位置。
    if len(typ) > 1 and isinstance(typ[1], dict) and typ[1].get("forceInput"):
        return False
    head = typ[0]
    if isinstance(head, list):
        return True
    return head in ("INT", "FLOAT", "STRING", "BOOLEAN", "COMBO")
