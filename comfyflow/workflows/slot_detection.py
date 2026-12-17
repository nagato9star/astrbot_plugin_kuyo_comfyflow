"""沿工作流输出分支识别编辑、采样和提示词槽位。"""

from __future__ import annotations

import re
from typing import Any

from astrbot.api import logger

from .slot_nodes import (
    POWER_LORA_CLASS, SLOT_CLASS_HINTS, _is_int_node, _is_link, _linked_node_id,
    _rank_sampler_ids, _slot, _upstream_ids, infer_field, node_matches_slot,
)


ARTIST_PATTERN = re.compile(r"\(\s*@[^)]*?:\s*[\d.]+\s*\)")
QUALITY_KEYWORDS = ("masterpiece", "best quality", "score_")
NEGATIVE_MARKERS = ("lowres", "worst quality")


def _unique_class_on_path(wf: dict, roots: list[str], classes: tuple[str, ...]) -> str | None:
    matches = [
        nid for nid in _upstream_ids(wf, roots)
        if wf[nid].get("class_type") in classes
    ]
    return matches[0] if len(matches) == 1 else None


def _edit_canvas_switch(wf: dict, sampler_ids: list[str], edit_id: str) -> str | None:
    """Find a switch selecting the Qwen edit latent or an explicit size canvas."""
    for sampler_id in sampler_ids:
        sampler_inputs = wf[sampler_id].get("inputs") or {}
        for key in ("latent", "latent_image"):
            switch_id = _linked_node_id(wf, sampler_inputs.get(key))
            switch = wf.get(switch_id or "") or {}
            switch_class = str(switch.get("class_type") or "").casefold()
            if not switch_id or "switch" not in switch_class:
                continue
            switch_inputs = switch.get("inputs") or {}
            edit_branch = _linked_node_id(wf, switch_inputs.get("on_false"))
            canvas_branch = _linked_node_id(wf, switch_inputs.get("on_true"))
            if (
                edit_branch and canvas_branch
                and edit_id in _upstream_ids(wf, [edit_branch])
                and _unique_class_on_path(wf, [canvas_branch], SLOT_CLASS_HINTS["size"])
                and "switch" in switch_inputs
            ):
                return switch_id
    return None


def _output_node_ids(wf: dict, object_info: dict | None = None) -> list[str]:
    """Prefer final outputs over preview branches; honor custom-node schemas."""
    finals, previews = [], []
    for nid, node in wf.items():
        if not isinstance(node, dict):
            continue
        cls = node.get("class_type")
        if cls == "PreviewImage":
            previews.append(str(nid))
        elif cls in {"SaveImage", "SaveImageAdvanced", "SaveImageWithAlpha", "SwarmSaveImageWS"} or (
            ((object_info or {}).get(cls) or {}).get("output_node") is True
        ):
            finals.append(str(nid))
    return finals or previews


def _edit_branch_slots(wf: dict, object_info: dict | None = None) -> dict[str, dict] | None:
    """Map only the Qwen edit branch that reaches an image output.

    None means there is no active Qwen edit branch. An empty result means the
    branch is ambiguous, so the user must provide a workflow profile/config.
    """
    output_ids = _output_node_ids(wf, object_info)
    active = _upstream_ids(wf, output_ids) if output_ids else set(wf)
    edit_ids = [
        str(nid) for nid, node in wf.items()
        if str(nid) in active and isinstance(node, dict)
        and node.get("class_type") in {"TextEncodeQwenImageEdit", "TextEncodeQwenImage21"}
    ]
    if not edit_ids:
        return None
    if len(edit_ids) != 1:
        logger.warning("[slot_mapping] 多条 Qwen 图片编辑分支，需手动指定节点映射")
        return {}

    edit_id = edit_ids[0]
    edit_node = wf[edit_id]
    edit_inputs = edit_node.get("inputs") or {}
    slots: dict[str, dict] = {}
    prompt_link = _linked_node_id(wf, edit_inputs.get("prompt"))
    if prompt_link:
        prompt_id = _unique_class_on_path(
            wf, [prompt_link], ("CR Prompt Text", "String Literal", "PrimitiveStringMultiline")
        )
        if prompt_id:
            slots["prompt"] = _slot(prompt_id, wf, "prompt")
    elif isinstance(edit_inputs.get("prompt"), str):
        slots["prompt"] = _slot(edit_id, wf, "prompt")
    if isinstance(edit_inputs.get("negative_prompt"), str) or _is_link(edit_inputs.get("negative_prompt")):
        slots["negative"] = {"node": edit_id, "field": "negative_prompt", "mode": "append"}

    image_inputs = [
        (key, value) for key, value in edit_inputs.items()
        if key == "image" or re.fullmatch(r"images\.image_\d+", str(key))
    ]
    image_inputs.sort(
        key=lambda item: 0 if item[0] == "image" else int(str(item[0]).rsplit("_", 1)[-1])
    )
    source_specs: list[dict] = []
    for input_field, value in image_inputs:
        image_link = _linked_node_id(wf, value)
        if not image_link:
            continue
        source_ids = [
            nid for nid in _upstream_ids(wf, [image_link])
            if wf[nid].get("class_type") == "LoadImage"
        ]
        if len(source_ids) == 1:
            spec = _slot(source_ids[0], wf, "source_image")
            spec["field"] = "image"
            spec["input_field"] = str(input_field)
            source_specs.append(spec)
    if source_specs:
        slots["source_images"] = source_specs
        slots["source_image"] = dict(source_specs[0])

    for role in ("resolution", "custom_size", "aspect_ratio", "megapixels"):
        value = edit_inputs.get(role)
        if value is None:
            continue
        linked = _linked_node_id(wf, value)
        if linked is None:
            slots[role] = _slot(edit_id, wf, role)
            continue
        candidates = [
            nid for nid in _upstream_ids(wf, [linked])
            if node_matches_slot(wf[nid], role)
        ]
        if len(candidates) == 1:
            slots[role] = _slot(candidates[0], wf, role)
        elif not candidates:
            source_node = wf.get(linked) or {}
            source_cls = str(source_node.get("class_type") or "").casefold()
            if role == "resolution" and _is_int_node(source_node):
                slots[role] = _slot(linked, wf, role)
            elif role == "custom_size" and ("bool" in source_cls or "boolean" in source_cls):
                slots[role] = _slot(linked, wf, role)
            elif role == "megapixels" and ("float" in source_cls or "primitive" in source_cls):
                slots[role] = _slot(linked, wf, role)
            elif role == "aspect_ratio" and any(tag in source_cls for tag in ("combo", "string", "primitive")):
                slots[role] = _slot(linked, wf, role)

    sampler_ids = [
        nid for nid in _rank_sampler_ids(wf)
        if nid in active and edit_id in _upstream_ids(wf, [nid])
    ]
    if sampler_ids:
        slots["sampler"] = _slot(sampler_ids[0], wf, "sampler")
        if len(sampler_ids) > 1:
            slots["sampler_2"] = _slot(sampler_ids[1], wf, "sampler")
        if not slots.get("custom_size"):
            switch_id = _edit_canvas_switch(wf, sampler_ids, edit_id)
            if switch_id:
                slots["custom_size"] = _slot(switch_id, wf, "custom_size")

    for role in ("clip", "vae"):
        root = _linked_node_id(wf, edit_inputs.get(role))
        found = _unique_class_on_path(wf, [root], SLOT_CLASS_HINTS[role]) if root else None
        if found:
            slots[role] = _slot(found, wf, role)

    model_roots: list[str] = []
    latent_roots: list[str] = []
    negative_roots: list[str] = []
    for sid in sampler_ids:
        inputs = wf[sid].get("inputs") or {}
        for key, target in (("model", model_roots), ("negative", negative_roots)):
            root = _linked_node_id(wf, inputs.get(key))
            if root:
                target.append(root)
        for key in ("latent_image", "latent"):
            root = _linked_node_id(wf, inputs.get(key))
            if root:
                latent_roots.append(root)
    for role, roots, classes in (
        ("model", model_roots, SLOT_CLASS_HINTS["model"]),
        ("loras", model_roots, (POWER_LORA_CLASS,)),
        ("size", latent_roots, SLOT_CLASS_HINTS["size"]),
        ("negative", negative_roots, SLOT_CLASS_HINTS["negative"]),
    ):
        found = _unique_class_on_path(wf, roots, classes) if roots else None
        if found:
            slots[role] = _slot(found, wf, role, mode="append" if role == "negative" else "replace")
    return slots


def detect_slots(wf: dict, object_info: dict | None = None) -> dict[str, dict]:
    """Suggest unambiguous slots on the final output graph; manual mappings win."""
    edit_slots = _edit_branch_slots(wf, object_info)
    if edit_slots is not None:
        return edit_slots
    slots: dict[str, dict] = {}
    active = _upstream_ids(wf, _output_node_ids(wf, object_info))
    scoped = {nid: node for nid, node in wf.items() if str(nid) in active} if active else wf
    sampler_ids = _rank_sampler_ids(scoped)
    positive_roots, negative_roots, model_roots, latent_roots = [], [], [], []
    for sid in sampler_ids:
        ins = wf[sid].get("inputs") or {}
        for field, roots in (
            ("positive", positive_roots), ("negative", negative_roots),
            ("model", model_roots), ("guider", model_roots),
            ("latent_image", latent_roots), ("latent", latent_roots),
        ):
            root = _linked_node_id(wf, ins.get(field))
            if root:
                roots.append(root)
        guider = _linked_node_id(wf, ins.get("guider"))
        if guider:
            for field, roots in (("positive", positive_roots), ("conditioning", positive_roots), ("negative", negative_roots)):
                root = _linked_node_id(wf, (wf[guider].get("inputs") or {}).get(field))
                if root:
                    roots.append(root)
    graph_bound = bool(positive_roots or model_roots)
    # Legacy/incomplete templates without sampler links retain their suggestions.
    if not graph_bound:
        scoped = wf
    positive_ids = _upstream_ids(wf, positive_roots)
    prompt_graph = {nid: node for nid, node in scoped.items() if str(nid) in positive_ids} if positive_roots else scoped
    encoders = [nid for nid, node in prompt_graph.items() if node.get("class_type") in {"CLIPTextEncode", "CLIPTextEncodeSDXL"}]
    roles = _find_prompt_roles(prompt_graph) if len(encoders) <= 1 else {}
    if positive_roots and len(encoders) == 1 and not roles.get("main"):
        # A positive conditioning edge is stronger evidence than prompt wording.
        encoder = prompt_graph[encoders[0]]
        if infer_field(encoder, "prompt") in (encoder.get("inputs") or {}):
            roles["main_alt"] = encoders[0]
    if roles.get("main"):
        slots["prompt"] = _slot(roles["main"], wf, "prompt")
    elif roles.get("main_alt"):
        slots["prompt"] = _slot(roles["main_alt"], wf, "prompt")
    source_image_ids = [
        str(nid) for nid, node in wf.items()
        if isinstance(node, dict) and node.get("class_type") == "LoadImage"
        and (not active or str(nid) in active)
    ]
    if len(source_image_ids) == 1:
        slots["source_image"] = _slot(source_image_ids[0], wf, "source_image")
    for role in ("resolution", "custom_size", "aspect_ratio", "megapixels"):
        matches = [nid for nid in active if node_matches_slot(wf[nid], role)]
        if len(matches) == 1:
            slots[role] = _slot(matches[0], wf, role)
    if roles.get("artist"):
        slots["artist"] = _slot(roles["artist"], wf, "artist", mode="append")
    if roles.get("quality"):
        slots["quality"] = _slot(roles["quality"], wf, "quality", mode="append")
    if roles.get("triggers"):
        slots["trigger_words"] = _slot(roles["triggers"], wf, "trigger_words")

    neg = _unique_class_on_path(wf, negative_roots, SLOT_CLASS_HINTS["negative"]) if negative_roots else _find_negative_node(scoped)
    if neg:
        slots["negative"] = _slot(neg, wf, "negative", mode="append")

    model_id = _unique_class_on_path(wf, model_roots, SLOT_CLASS_HINTS["model"]) if graph_bound else _first_class(scoped, SLOT_CLASS_HINTS["model"])
    if model_id:
        slots["model"] = _slot(model_id, wf, "model")

    clip_id = _unique_class_on_path(scoped, list(prompt_graph), SLOT_CLASS_HINTS["clip"]) if graph_bound else _first_class(scoped, SLOT_CLASS_HINTS["clip"])
    if clip_id:
        slots["clip"] = _slot(clip_id, wf, "clip")

    vae_id = _unique_class_on_path(scoped, list(scoped), SLOT_CLASS_HINTS["vae"]) if graph_bound else _first_class(scoped, SLOT_CLASS_HINTS["vae"])
    if vae_id:
        slots["vae"] = _slot(vae_id, wf, "vae")

    guidance_id = _unique_class_on_path(prompt_graph, list(prompt_graph), SLOT_CLASS_HINTS["guidance"]) if graph_bound else _first_class(scoped, SLOT_CLASS_HINTS["guidance"])
    if guidance_id:
        slots["guidance"] = _slot(guidance_id, wf, "guidance")

    # Model-only loaders may be fixed accelerators. They require explicit ownership.
    lora_id = _unique_class_on_path(wf, model_roots, (POWER_LORA_CLASS,)) if graph_bound else _first_class(scoped, (POWER_LORA_CLASS,))
    if not lora_id:
        lora_id = _unique_class_on_path(wf, model_roots, ("LoraLoader",)) if graph_bound else _first_class(scoped, ("LoraLoader",))
    if lora_id:
        slots["loras"] = _slot(lora_id, wf, "loras")

    size_id = _unique_class_on_path(wf, latent_roots, SLOT_CLASS_HINTS["size"]) if graph_bound else _first_class(scoped, SLOT_CLASS_HINTS["size"])
    if size_id is None:
        # latent 输入名不在常见字段或链路缺失时，全图唯一画布节点兜底
        size_candidates = [nid for nid, n in scoped.items() if n.get("class_type") in SLOT_CLASS_HINTS["size"]]
        if len(size_candidates) == 1:
            size_id = size_candidates[0]
    if size_id:
        slots["size"] = _slot(size_id, wf, "size")

    sampler_ids = _rank_sampler_ids(scoped)
    if graph_bound:
        sampler_ids = [sid for sid in sampler_ids if wf[sid].get("class_type") != "KSamplerSelect"]
        upstream_map = {sid: _upstream_ids(wf, [sid]) for sid in sampler_ids}
        independent = [sid for sid in sampler_ids if not any(sid in upstream_map[other] for other in sampler_ids if sid != other)]
        if len(independent) > 1:
            # Multiple independent outputs have no safe single generation target.
            logger.warning("[slot_mapping] Multiple generation branches require manual mappings")
            return {}
        sampler_set = set(sampler_ids)
        sampler_ids.sort(key=lambda sid: len(sampler_set & upstream_map[sid]))
    if sampler_ids:
        slots["sampler"] = _slot(sampler_ids[0], wf, "sampler")
        if len(sampler_ids) > 1:
            slots["sampler_2"] = _slot(sampler_ids[1], wf, "sampler")

    return slots


def looks_like_anima(wf: dict) -> bool:
    has_join = any(n.get("class_type") == "JoinStringMulti" for n in wf.values() if isinstance(n, dict))
    has_cr = any(n.get("class_type") == "CR Prompt Text" for n in wf.values() if isinstance(n, dict))
    return has_join and has_cr


def _first_class(wf: dict, classes: tuple[str, ...]) -> str | None:
    wanted = set(classes)
    for nid, node in wf.items():
        if isinstance(node, dict) and node.get("class_type") in wanted:
            return str(nid)
    return None


def _classify_prompt_role(text: str) -> str:
    t = text.strip()
    if not t:
        return "main"
    if ARTIST_PATTERN.search(t):
        return "artist"
    if t.startswith("@"):
        return "triggers"
    if any(k in t for k in QUALITY_KEYWORDS):
        return "quality"
    return "main"


_PROMPT_ROLE_TITLES = {
    "画师": "artist", "画师串": "artist", "artist": "artist", "artist prompt": "artist",
    "质量": "quality", "质量(不动)": "quality", "quality": "quality", "quality prompt": "quality",
    "简单描述提示词": "main", "主提示词": "main", "正面提示词": "main",
    "main prompt": "main", "positive prompt": "main",
    "触发词": "triggers", "lora 触发词": "triggers",
    "trigger words": "triggers", "lora trigger words": "triggers",
}


def _find_prompt_roles(wf: dict) -> dict[str, str | None]:
    roles: dict[str, str | None] = {
        "artist": None,
        "quality": None,
        "main": None,
        "triggers": None,
        "main_alt": None,
    }
    # 此处收到的是正向编码器的上游图，标题优先于文本与拼接顺序。
    titled: dict[str, list[str]] = {}
    for nid, node in wf.items():
        if node.get("class_type") == "CR Prompt Text":
            title = str((node.get("_meta") or {}).get("title") or "").strip().casefold()
            if role := _PROMPT_ROLE_TITLES.get(title.replace("（", "(").replace("）", ")")):
                titled.setdefault(role, []).append(nid)
    roles.update({role: nodes[0] for role, nodes in titled.items() if len(nodes) == 1})
    named_ids = {nid for nodes in titled.values() for nid in nodes}
    joins = [nid for nid, n in wf.items() if isinstance(n, dict) and n.get("class_type") == "JoinStringMulti"]
    if joins:
        for jid in joins:
            node = wf[jid]
            entries: list[tuple[int, Any]] = []
            for key, val in (node.get("inputs") or {}).items():
                if not key.startswith("string_"):
                    continue
                try:
                    idx = int(key.split("_")[1])
                except ValueError:
                    continue
                entries.append((idx, val))
            pending: list[str] = []
            seen_at = False
            for _, link in sorted(entries):
                if not isinstance(link, list) or not link:
                    continue
                tid, tn = _follow_prompt_node(wf, str(link[0]))
                if tn.get("class_type") != "CR Prompt Text" or tid in named_ids:
                    continue
                text = str((tn.get("inputs") or {}).get("prompt", ""))
                if not text.strip():
                    pending.append(tid)
                    continue
                role = _classify_prompt_role(text)
                if role == "triggers" and not seen_at and roles["artist"] is None:
                    role = "artist"
                if role == "artist":
                    seen_at = True
                if roles.get(role) is None:
                    roles[role] = tid
            multi = roles["quality"] is not None or roles["triggers"] is not None
            for tid in pending:
                if multi and roles["artist"] is None:
                    roles["artist"] = tid
                elif roles["main"] is None:
                    roles["main"] = tid
                elif multi and roles["triggers"] is None:
                    roles["triggers"] = tid
        return roles

    candidates = [
        (nid, str((n.get("inputs") or {}).get("prompt", "")))
        for nid, n in wf.items()
        if isinstance(n, dict) and n.get("class_type") == "CR Prompt Text" and nid not in named_ids
    ]
    seen_at = False
    for nid, text in candidates:
        role = _classify_prompt_role(text)
        if role == "triggers" and not seen_at and roles["artist"] is None:
            role = "artist"
        if role == "artist" and roles["artist"] is None:
            roles["artist"] = nid
            seen_at = True
            break
    others = [(nid, t) for nid, t in candidates if nid != roles["artist"]]
    if roles["main"] is not None:
        return roles
    if others:
        roles["main"] = max(others, key=lambda x: len(x[1]))[0]
    else:
        best = None
        for nid, node in wf.items():
            if not isinstance(node, dict) or node.get("class_type") != "CLIPTextEncode":
                continue
            text = str((node.get("inputs") or {}).get("text", ""))
            if any(m in text for m in NEGATIVE_MARKERS):
                continue
            if best is None or len(text) > best[1]:
                best = (nid, len(text))
        if best:
            roles["main_alt"] = best[0]
    return roles


def _follow_prompt_node(wf: dict, tid: str) -> tuple[str, dict]:
    tn = wf.get(tid) or {}
    for _ in range(5):
        if tn.get("class_type") == "CR Prompt Text":
            return tid, tn
        sub = tn.get("inputs") or {}
        ref = sub.get("string") or sub.get("text")
        if isinstance(ref, list) and ref:
            tid = str(ref[0])
            tn = wf.get(tid) or {}
            continue
        break
    return tid, tn


def _find_negative_node(wf: dict) -> str | None:
    for nid, node in wf.items():
        if not isinstance(node, dict) or node.get("class_type") != "CLIPTextEncode":
            continue
        title = str((node.get("_meta") or {}).get("title") or "").lower()
        text = str((node.get("inputs") or {}).get("text", ""))
        if "negative" in title or any(m in text for m in NEGATIVE_MARKERS):
            return str(nid)
    return None
