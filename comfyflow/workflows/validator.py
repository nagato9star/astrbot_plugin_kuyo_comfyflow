"""Fast pre-flight ComfyUI workflow graph validator using targeted per-class node schemas.

Validates structure, class existence (with deprecation/replacement hints), required inputs,
link integrity & output/input type compatibility (legacy + V3 schemas), combo enum values
(legacy list + V3 COMBO options), numeric min/max bounds, cycle detection, and output nodes.
"""

from __future__ import annotations

import inspect
import math
import re
from typing import Any, Awaitable, Callable, Iterable

from ..resources.search_index import suggest_candidates

_NODE_ID_RE = re.compile(r"^\d+(?::\d+)*$")
_KNOWN_OUTPUT_CLASSES = {
    "SaveImage",
    "PreviewImage",
    "SaveAnimatedWEBP",
    "SaveAnimatedPNG",
    "SaveAudio",
    "SaveVideo",
    "VHS_VideoCombine",
    "SaveImageWebsocket",
}
_WILDCARD_TYPES = {"*", "ANY", "UNIVERSAL"}


def _is_link(value: Any) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 2
        and isinstance(value[0], (str, int))
        and not isinstance(value[0], bool)
        and isinstance(value[1], int)
        and not isinstance(value[1], bool)
    )


def extract_combo_options(spec: Any) -> list[Any] | None:
    """Extract allowed enum/combo values from legacy ``[[...], {...}]`` or V3 ``["COMBO", {"options": [...]}]``."""
    if not isinstance(spec, (list, tuple)) or not spec:
        return None
    head = spec[0]
    meta = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
    if isinstance(head, list):
        return head
    if isinstance(head, str) and head.upper() == "COMBO":
        options = meta.get("options")
        if isinstance(options, list):
            return options
    return None


def parse_input_spec(spec: Any) -> dict[str, Any]:
    """Normalize a ComfyUI input spec (legacy or V3) into a uniform descriptor."""
    if not isinstance(spec, (list, tuple)) or not spec:
        return {"type": "*", "options": None, "meta": {}, "force_input": False}
    head = spec[0]
    meta = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
    combo_options = extract_combo_options(spec)
    if combo_options is not None:
        in_type = "COMBO"
    elif isinstance(head, str):
        in_type = head
    else:
        in_type = "*"
    return {
        "type": in_type,
        "options": combo_options,
        "meta": meta,
        "force_input": bool(meta.get("forceInput")),
    }


def _types_compatible(
    source_type: Any,
    target_type: Any,
    *,
    source_matchtype: Any = None,
) -> bool:
    """Check ComfyUI link type compatibility, honoring wildcards, COMBO/STRING, and V3 matchtypes."""
    if source_matchtype is not None:
        return True
    if source_type is None or target_type is None:
        return True

    def _split_types(raw: Any) -> set[str]:
        if isinstance(raw, (list, tuple, set)):
            out: set[str] = set()
            for item in raw:
                out.update(_split_types(item))
            return out
        text = str(raw or "").strip()
        if not text:
            return {"*"}
        return {part.strip().upper() for part in text.split(",") if part.strip()}

    src_set = _split_types(source_type)
    tgt_set = _split_types(target_type)
    if (src_set & _WILDCARD_TYPES) or (tgt_set & _WILDCARD_TYPES):
        return True
    if src_set & tgt_set:
        return True
    # ComfyUI allows STRING <-> COMBO wiring (dynamic prompt/filename loaders) and INT -> FLOAT coercion
    if ("COMBO" in tgt_set and "STRING" in src_set) or ("COMBO" in src_set and "STRING" in tgt_set):
        return True
    if "FLOAT" in tgt_set and "INT" in src_set:
        return True
    return False


def _replacement_hint(class_type: str, node_replacements: dict | None) -> str:
    if not isinstance(node_replacements, dict):
        return ""
    raw = node_replacements.get(class_type)
    if not raw:
        return ""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, dict):
        return str(raw.get("new_node_id") or raw.get("replacement") or raw.get("new_class_type") or "").strip()
    if isinstance(raw, list):
        names: list[str] = []
        for item in raw:
            if isinstance(item, str) and item.strip():
                names.append(item.strip())
            elif isinstance(item, dict):
                cand = str(item.get("new_node_id") or item.get("replacement") or item.get("new_class_type") or "").strip()
                if cand:
                    names.append(cand)
        return ", ".join(dict.fromkeys(names))
    return ""


def _detect_cycles(nodes: dict[str, dict]) -> list[list[str]]:
    """Detect directed cycles in node dependency links via iterative 3-color DFS."""
    # state: 0=unvisited, 1=visiting, 2=done
    state: dict[str, int] = {}
    cycles: list[list[str]] = []

    def dfs(nid: str, path: list[str]) -> None:
        state[nid] = 1
        path.append(nid)
        inputs = nodes.get(nid, {}).get("inputs") or {}
        if isinstance(inputs, dict):
            for val in inputs.values():
                if not _is_link(val):
                    continue
                src = str(val[0])
                if src not in nodes:
                    continue
                st = state.get(src, 0)
                if st == 1:
                    start_idx = path.index(src)
                    cycles.append(path[start_idx:] + [src])
                elif st == 0:
                    dfs(src, path)
        path.pop()
        state[nid] = 2

    for nid in nodes:
        if state.get(nid, 0) == 0:
            dfs(nid, [])
    return cycles


def _normalize_option_value(opt: Any) -> Any:
    if isinstance(opt, dict) and "content" in opt:
        return opt["content"]
    return opt


def _validate_loaded(
    workflow: Any,
    node_infos: dict[str, dict],
    *,
    node_replacements: dict | None = None,
    known_classes: Iterable[str] | None = None,
) -> dict[str, Any]:
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    def add_error(
        node_id: str | None,
        class_type: str | None,
        input_name: str | None,
        value: Any,
        reason: str,
        valid_sample: list[Any] | None = None,
    ) -> None:
        errors.append(
            {
                "node_id": node_id,
                "class_type": class_type,
                "input": input_name,
                "value": value,
                "reason": reason,
                "valid_sample": list(valid_sample or []),
            }
        )

    def add_warning(
        node_id: str | None,
        class_type: str | None,
        input_name: str | None,
        reason: str,
    ) -> None:
        warnings.append(
            {
                "node_id": node_id,
                "class_type": class_type,
                "input": input_name,
                "reason": reason,
            }
        )

    if not isinstance(workflow, dict) or not workflow:
        add_error(None, None, None, None, "工作流必须是非空 JSON 对象（node_id -> node）")
        return {
            "valid": False,
            "errors": errors,
            "warnings": warnings,
            "node_count": 0,
            "output_nodes": [],
            "checked_classes": 0,
        }

    if len(workflow) > 2000:
        add_error(None, None, None, len(workflow), "工作流节点数量超过上限（2000）")

    nodes: dict[str, dict] = {}
    for raw_id, node in workflow.items():
        nid = str(raw_id).strip()
        if not nid:
            add_error(str(raw_id), None, None, raw_id, "节点 ID 不能为空")
            continue
        if not _NODE_ID_RE.fullmatch(nid):
            add_warning(nid, None, None, f"节点 ID「{nid}」不是标准数字/子图格式（如 '1' 或 '1:2'）")
        if not isinstance(node, dict):
            add_error(nid, None, None, type(node).__name__, "节点定义必须是 JSON 对象")
            continue
        ct = node.get("class_type")
        if not isinstance(ct, str) or not ct.strip():
            add_error(nid, None, None, ct, "节点缺少有效的 class_type")
            continue
        ins = node.get("inputs")
        if not isinstance(ins, dict):
            add_error(nid, ct, None, type(ins).__name__, "节点缺少有效的 inputs 对象")
            continue
        nodes[nid] = node

    class_pool = list(
        dict.fromkeys(
            [*(str(c) for c in (known_classes or ())), *node_infos.keys()]
        )
    )
    checked_classes: set[str] = set()
    output_nodes: list[str] = []
    all_classes_resolved = True

    for nid, node in nodes.items():
        ct = str(node["class_type"])
        info = node_infos.get(ct)
        if not isinstance(info, dict) or not info:
            all_classes_resolved = False
            repl = _replacement_hint(ct, node_replacements)
            suggestions = suggest_candidates(class_pool, ct, limit=5, kind="node") if class_pool else []
            if repl and repl not in suggestions:
                suggestions = [repl, *suggestions[:4]]
            reason = f"服务端未安装节点类「{ct}」"
            if repl:
                reason += f"（推荐替换为：{repl}）"
            add_error(nid, ct, None, ct, reason, suggestions)
            if ct in _KNOWN_OUTPUT_CLASSES:
                output_nodes.append(nid)
            continue

        checked_classes.add(ct)
        if info.get("output_node") is True:
            output_nodes.append(nid)
        if info.get("deprecated"):
            repl = _replacement_hint(ct, node_replacements)
            msg = f"节点类「{ct}」已弃用" + (f"，建议替换为 {repl}" if repl else "")
            add_warning(nid, ct, None, msg)
        if info.get("experimental"):
            add_warning(nid, ct, None, f"节点类「{ct}」标记为 experimental")

        inputs_schema = info.get("input") if isinstance(info.get("input"), dict) else {}
        required_schema = inputs_schema.get("required") if isinstance(inputs_schema.get("required"), dict) else {}
        optional_schema = inputs_schema.get("optional") if isinstance(inputs_schema.get("optional"), dict) else {}
        node_inputs = node.get("inputs") or {}

        # 1. Check required inputs presence
        for req_name, raw_spec in required_schema.items():
            if req_name not in node_inputs or node_inputs[req_name] is None:
                parsed = parse_input_spec(raw_spec)
                sample = (parsed["options"] or [])[:5] if parsed["options"] else []
                add_error(
                    nid,
                    ct,
                    req_name,
                    None,
                    f"缺少必填输入「{req_name}」（期望类型：{parsed['type']}）",
                    sample,
                )

        # 2. Check every provided input (required + optional)
        combined_schema = {**optional_schema, **required_schema}
        for in_name, val in node_inputs.items():
            raw_spec = combined_schema.get(in_name)
            parsed = parse_input_spec(raw_spec) if raw_spec is not None else None

            if _is_link(val):
                src_id, slot_idx = str(val[0]), int(val[1])
                if src_id not in nodes:
                    add_error(nid, ct, in_name, val, f"连线目标节点「{src_id}」不存在")
                    continue
                if slot_idx < 0:
                    add_error(nid, ct, in_name, val, f"连线输出端口索引不能为负数：{slot_idx}")
                    continue
                src_ct = str(nodes[src_id]["class_type"])
                src_info = node_infos.get(src_ct)
                if isinstance(src_info, dict) and src_info:
                    src_outputs = src_info.get("output") or []
                    if isinstance(src_outputs, list) and slot_idx >= len(src_outputs):
                        add_error(
                            nid,
                            ct,
                            in_name,
                            val,
                            f"源节点 {src_id}({src_ct}) 只有 {len(src_outputs)} 个输出端口，索引 {slot_idx} 越界",
                            [f"[{src_id}, {i}] ({t})" for i, t in enumerate(src_outputs[:5])],
                        )
                        continue
                    if parsed is not None and isinstance(src_outputs, list) and slot_idx < len(src_outputs):
                        src_type = src_outputs[slot_idx]
                        matchtypes = src_info.get("output_matchtypes")
                        src_mt = (
                            matchtypes[slot_idx]
                            if isinstance(matchtypes, list) and slot_idx < len(matchtypes)
                            else None
                        )
                        if not _types_compatible(src_type, parsed["type"], source_matchtype=src_mt):
                            add_error(
                                nid,
                                ct,
                                in_name,
                                val,
                                f"连线类型不兼容：源节点 {src_id}({src_ct}) 输出 {src_type}，但输入「{in_name}」期望 {parsed['type']}",
                            )
                continue

            if parsed is None:
                continue

            # forceInput requires a link, not a literal
            if parsed["force_input"] and val is not None:
                add_error(
                    nid,
                    ct,
                    in_name,
                    val,
                    f"输入「{in_name}」标记为 forceInput，必须连接上游节点输出（期望类型：{parsed['type']}）",
                )
                continue

            # Link-only non-primitive types must not receive plain literals (unless None on optional)
            in_type_upper = str(parsed["type"]).upper()
            if val is None:
                continue
            if parsed["options"] is not None:
                raw_options = parsed["options"]
                normalized_options = [_normalize_option_value(o) for o in raw_options]
                if val not in normalized_options:
                    # Check if only slash direction differs (common Windows vs POSIX path pitfall)
                    str_val = str(val)
                    slash_match = next(
                        (
                            opt
                            for opt in normalized_options
                            if isinstance(opt, str)
                            and opt.replace("\\", "/") == str_val.replace("\\", "/")
                        ),
                        None,
                    )
                    if slash_match is not None:
                        add_error(
                            nid,
                            ct,
                            in_name,
                            val,
                            f"枚举值路径分隔符不匹配：请改为「{slash_match}」",
                            [slash_match],
                        )
                    else:
                        str_options = [str(o) for o in normalized_options if o is not None]
                        sample = suggest_candidates(str_options, str_val, limit=5, kind="plain")
                        if not sample:
                            sample = str_options[:5]
                        add_error(
                            nid,
                            ct,
                            in_name,
                            val,
                            f"输入「{in_name}」的值「{str_val[:80]}」不在服务端允许列表中（共 {len(normalized_options)} 项）",
                            sample,
                        )
                continue

            if in_type_upper in {"INT", "FLOAT"}:
                if isinstance(val, bool) or not isinstance(val, (int, float)):
                    add_error(
                        nid,
                        ct,
                        in_name,
                        val,
                        f"输入「{in_name}」期望数值类型 {in_type_upper}，实际为 {type(val).__name__}",
                    )
                    continue
                if not math.isfinite(val):
                    add_error(nid, ct, in_name, val, f"输入「{in_name}」不能为 NaN 或无穷大")
                    continue
                if in_type_upper == "INT" and isinstance(val, float) and not val.is_integer():
                    add_error(nid, ct, in_name, val, f"输入「{in_name}」期望整数 INT，实际为浮点数 {val}")
                    continue
                meta = parsed["meta"]
                min_v = meta.get("min")
                max_v = meta.get("max")
                if isinstance(min_v, (int, float)) and not isinstance(min_v, bool) and val < min_v:
                    add_error(
                        nid,
                        ct,
                        in_name,
                        val,
                        f"输入「{in_name}」的值 {val} 小于允许最小值 {min_v}",
                        [min_v],
                    )
                elif isinstance(max_v, (int, float)) and not isinstance(max_v, bool) and val > max_v:
                    add_error(
                        nid,
                        ct,
                        in_name,
                        val,
                        f"输入「{in_name}」的值 {val} 大于允许最大值 {max_v}",
                        [max_v],
                    )
            elif in_type_upper == "BOOLEAN":
                if not isinstance(val, bool):
                    add_error(
                        nid,
                        ct,
                        in_name,
                        val,
                        f"输入「{in_name}」期望布尔值 BOOLEAN，实际为 {type(val).__name__}",
                    )

    # 3. Cycle detection
    for cycle in _detect_cycles(nodes):
        add_error(
            cycle[0],
            str(nodes[cycle[0]].get("class_type") or ""),
            None,
            cycle,
            "检测到循环依赖：" + " -> ".join(cycle),
        )

    # 4. Output node presence check
    if nodes and all_classes_resolved and not output_nodes:
        add_warning(
            None,
            None,
            None,
            "工作流中未检测到 output_node（如 SaveImage/PreviewImage），提交可能不会产生输出",
        )

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "node_count": len(nodes),
        "output_nodes": output_nodes,
        "checked_classes": len(checked_classes),
    }


async def validate_workflow_graph(
    workflow: Any,
    node_info_provider: Callable[[list[str]], Awaitable[dict[str, dict]] | dict[str, dict]],
    *,
    node_replacements: dict | None = None,
    known_classes: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Validate a ComfyUI API workflow by fetching ONLY the unique node classes it uses."""
    if not isinstance(workflow, dict) or not workflow:
        return _validate_loaded(workflow, {}, node_replacements=node_replacements, known_classes=known_classes)

    unique_classes = sorted(
        {
            str(node["class_type"]).strip()
            for node in workflow.values()
            if isinstance(node, dict) and isinstance(node.get("class_type"), str) and node["class_type"].strip()
        }
    )
    fetched = node_info_provider(unique_classes)
    if inspect.isawaitable(fetched):
        node_infos = await fetched
    else:
        node_infos = fetched
    node_infos = node_infos if isinstance(node_infos, dict) else {}
    return _validate_loaded(
        workflow,
        node_infos,
        node_replacements=node_replacements,
        known_classes=known_classes,
    )


def validate_workflow_with_object_info(
    workflow: Any,
    object_info: dict[str, dict],
    *,
    node_replacements: dict | None = None,
) -> dict[str, Any]:
    """Synchronous convenience wrapper when ``object_info`` is already in memory."""
    obj = object_info if isinstance(object_info, dict) else {}
    return _validate_loaded(
        workflow,
        obj,
        node_replacements=node_replacements,
        known_classes=obj.keys(),
    )


class GraphValidator:
    """Reusable validator bound to a targeted node-info provider (e.g. ``client.get_nodes_info``)."""

    def __init__(
        self,
        node_info_provider: Callable[[list[str]], Awaitable[dict[str, dict]] | dict[str, dict]],
        *,
        node_replacements: dict | None = None,
        known_classes: Iterable[str] | None = None,
    ) -> None:
        self.node_info_provider = node_info_provider
        self.node_replacements = node_replacements
        self.known_classes = list(known_classes) if known_classes is not None else None

    async def validate(
        self,
        workflow: Any,
        *,
        node_replacements: dict | None = None,
        known_classes: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        return await validate_workflow_graph(
            workflow,
            self.node_info_provider,
            node_replacements=node_replacements if node_replacements is not None else self.node_replacements,
            known_classes=known_classes if known_classes is not None else self.known_classes,
        )
