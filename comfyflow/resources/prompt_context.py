"""从工作流、LoRA 目录与角色索引提取润色上下文。"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from .characters import format_character_result, normalize_name


def _normalize_lora_inputs(loras: Any) -> list[dict[str, Any]]:
    if not loras:
        return []
    if isinstance(loras, str):
        text = loras.strip()
        if not text:
            return []
        try:
            loras = json.loads(text)
        except ValueError:
            return [{"name": part.strip()} for part in text.split(",") if part.strip()]
    if not isinstance(loras, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for item in loras:
        if isinstance(item, str) and item.strip():
            out.append({"name": item.strip()})
        elif isinstance(item, dict) and item.get("name"):
            out.append({"name": str(item["name"]).strip(), "strength": item.get("strength")})
    return out


def _read_slot_text(wf: dict, slots: dict, role: str) -> str:
    spec = slots.get(role)
    if not isinstance(spec, dict) or spec.get("node") is None:
        return ""
    try:
        from ..workflows.slots import infer_field
    except Exception:
        return ""
    node = wf.get(str(spec["node"])) or {}
    if not isinstance(node, dict):
        return ""
    field = spec.get("field") or infer_field(node, role)
    val = (node.get("inputs") or {}).get(field)
    return str(val).strip() if isinstance(val, str) and val.strip() else ""


def _get_cached_resources(comfy_client: Any) -> dict[str, Any]:
    """Read cached ComfyUI resources via the public accessor, with mock fallback."""
    if comfy_client is None:
        return {}
    getter = getattr(comfy_client, "get_cached_resources", None)
    if callable(getter):
        try:
            resources = getter()
            if isinstance(resources, dict):
                return resources
        except Exception:
            pass
    mem = getattr(comfy_client, "_memory_cache", None)
    if isinstance(mem, dict):
        resources = mem.get("resources")
        if isinstance(resources, dict):
            return resources
    loader = getattr(comfy_client, "_load_cache", None)
    if callable(loader):
        try:
            disk = loader()
            if isinstance(disk, dict):
                resources = disk.get("resources")
                if isinstance(resources, dict):
                    return resources
        except Exception:
            pass
    return {}


def suggest_character_loras(
    *,
    char_tags: list[str],
    model_family: str,
    comfy_client: Any,
    already_active: set[str],
    limit: int = 3,
) -> list[dict[str, Any]]:
    """当 idea 命中已知角色且本地缓存已有兼容 LoRA 时，顺手推荐给主代理以省去额外 lookup 轮次。"""
    if not char_tags or comfy_client is None:
        return []
    resources = _get_cached_resources(comfy_client)
    lora_names = resources.get("lora_name") or []
    lora_meta = resources.get("lora_meta") or {}
    if not lora_names:
        return []
    try:
        from .catalog import filter_family
    except Exception:
        return []
    rules = getattr(comfy_client, "resource_family_rules", [])
    candidates = (
        filter_family(lora_names, lora_meta, model_family, rules, "lora")
        if model_family
        else list(lora_names)
    )
    if not candidates:
        return []

    keywords = []
    for tag in char_tags:
        base = str(tag).split("_(", 1)[0].replace("_", " ").strip().casefold()
        compact = base.replace(" ", "")
        if len(compact) >= 3:
            keywords.append((base, compact))
    if not keywords:
        return []

    active_norm = {a.replace("\\", "/").casefold() for a in already_active if a}
    hits: list[dict[str, Any]] = []
    for name in candidates:
        if len(hits) >= limit:
            break
        if name.replace("\\", "/").casefold() in active_norm:
            continue
        info = lora_meta.get(name) or {}
        haystack = " ".join(
            str(v)
            for v in (name, info.get("model_name"), info.get("tags"), info.get("description"))
            if v
        ).casefold()
        hay_compact = re.sub(r"[\W_]+", "", haystack)
        if any(base in haystack or compact in hay_compact for base, compact in keywords):
            tips = info.get("usage_tips")
            if isinstance(tips, str):
                try:
                    tips = json.loads(tips)
                except ValueError:
                    tips = None
            rec_strength = (
                tips.get("strength")
                if isinstance(tips, dict) and tips.get("strength") not in (None, "")
                else info.get("recommended_weight")
            )
            triggers = info.get("trusted_trigger_words") or info.get("trigger_words") or []
            hits.append(
                {
                    "name": name,
                    "strength": rec_strength,
                    "triggers": [str(t) for t in triggers[:6]],
                }
            )
    return hits


def build_workflow_and_lora_context(
    *,
    model_family: str,
    families: Any,
    builder: Any,
    profiles: Any,
    comfy_client: Any,
    requested_loras: Any = None,
    recipe_data: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """读取绑定工作流（底模/预置槽位/内置LoRA）、可选配方覆写与相关LoRA元数据摘要。"""
    lines: list[str] = []
    meta_summary: dict[str, Any] = {
        "workflow": "",
        "model": "",
        "preset_loras": [],
        "extra_loras": [],
        "preset_quality": False,
        "preset_negative": False,
        "preset_artist": "",
        "recipe": "",
    }
    preset_loras: list[dict[str, Any]] = []
    if isinstance(recipe_data, dict) and recipe_data:
        r_name = str(recipe_data.get("name") or recipe_data.get("id") or "").strip()
        r_defaults = recipe_data.get("defaults") or {}
        if r_name:
            meta_summary["recipe"] = r_name
            lines.append(f"- Target Saved Recipe: {r_name}")
        if r_defaults.get("model"):
            meta_summary["model"] = str(r_defaults["model"])
            lines.append(f"- Recipe Override Model: {r_defaults['model']}")
        if r_defaults.get("artist"):
            meta_summary["preset_artist"] = str(r_defaults["artist"])[:120]
            lines.append(f"- Recipe Preset Artist Base: {str(r_defaults['artist'])[:120]}")
        if r_defaults.get("quality"):
            meta_summary["preset_quality"] = True
            lines.append(
                f"- Recipe Preset Quality: ALREADY POPULATED ({str(r_defaults['quality'])[:120]}) — do NOT repeat quality buzzwords."
            )
        if r_defaults.get("negative"):
            meta_summary["preset_negative"] = True
            lines.append(
                f"- Recipe Preset Negative: ALREADY POPULATED ({str(r_defaults['negative'])[:120]}) — keep 'negative' incremental/empty."
            )
        if r_defaults.get("trigger_words"):
            lines.append(f"- Recipe Preset Triggers: {r_defaults['trigger_words']}")
        if isinstance(r_defaults.get("loras"), list):
            preset_loras = list(r_defaults["loras"])

    fam = families.get(model_family) if (families is not None and model_family) else None

    if fam is not None:
        meta_summary["workflow"] = fam.workflow
        lines.append(
            f"- Model Family: {fam.name} | Workflow: {fam.workflow}"
            + (f" ({fam.description})" if fam.description else "")
        )
        if builder is not None:
            try:
                wf = builder.load_template(fam.workflow)
            except (FileNotFoundError, OSError, ValueError):
                wf = None
            if isinstance(wf, dict):
                try:
                    from ..workflows.slots import detect_slots, read_current_values
                    slots = (
                        profiles.effective(fam.workflow, wf).get("slots")
                        if profiles is not None
                        else detect_slots(wf)
                    )
                    values = read_current_values(wf, slots)
                except Exception:
                    slots, values = {}, {}
                if values.get("model"):
                    meta_summary["model"] = str(values["model"])
                    lines.append(f"- Workflow Base Model: {values['model']}")
                if values.get("steps") or values.get("cfg"):
                    sampler_parts = []
                    if values.get("steps"):
                        sampler_parts.append(f"steps={values['steps']}")
                    if values.get("cfg") is not None:
                        sampler_parts.append(f"cfg={values['cfg']}")
                    if values.get("sampler_name"):
                        sampler_parts.append(f"sampler={values['sampler_name']}")
                    if values.get("scheduler"):
                        sampler_parts.append(f"scheduler={values['scheduler']}")
                    lines.append("- Workflow Sampler Defaults: " + ", ".join(sampler_parts))
                quality_val = _read_slot_text(wf, slots, "quality")
                if quality_val:
                    meta_summary["preset_quality"] = True
                    lines.append(
                        f"- Workflow Preset Quality Slot: ALREADY POPULATED ({quality_val[:400]}) — do NOT repeat quality buzzwords in positive."
                    )
                neg_val = _read_slot_text(wf, slots, "negative")
                if neg_val:
                    meta_summary["preset_negative"] = True
                    lines.append(
                        f"- Workflow Preset Negative Slot: ALREADY POPULATED ({neg_val[:400]}) — keep 'negative' incremental/empty unless scene needs exclusions."
                    )
                artist_val = _read_slot_text(wf, slots, "artist")
                if artist_val:
                    meta_summary["preset_artist"] = artist_val[:400]
                    lines.append(f"- Workflow Preset Artist Base: {artist_val[:400]}")
                preset_loras = list(values.get("loras") or [])
                meta_summary["preset_loras"] = [str(x.get("name") or "") for x in preset_loras if x.get("name")]

    extra_loras = _normalize_lora_inputs(requested_loras)
    meta_summary["extra_loras"] = [x["name"] for x in extra_loras]

    lora_meta_map: dict[str, dict] = {}
    if comfy_client is not None and (preset_loras or extra_loras):
        lora_meta_map = _get_cached_resources(comfy_client).get("lora_meta") or {}

    def _format_lora_line(prefix: str, item: dict[str, Any]) -> str:
        name = str(item.get("name") or "").strip()
        strength = item.get("strength")
        label = f"{name} (strength={strength})" if strength is not None else name
        info = lora_meta_map.get(name) or {}
        if not info and lora_meta_map:
            tail = name.replace("\\", "/").rsplit("/", 1)[-1].casefold()
            for k, v in lora_meta_map.items():
                if k.replace("\\", "/").rsplit("/", 1)[-1].casefold() == tail:
                    info = v or {}
                    break
        bits: list[str] = []
        tw = info.get("trusted_trigger_words") or info.get("trigger_words") or []
        if tw:
            bits.append("triggers=" + ", ".join(str(w) for w in tw))
        tips = info.get("usage_tips")
        if isinstance(tips, str):
            try:
                tips = json.loads(tips)
            except ValueError:
                tips = None
        if isinstance(tips, dict) and tips.get("strength") not in (None, ""):
            bits.append(f"recommended_strength={tips['strength']}")
        cats = info.get("categories") or []
        if cats:
            bits.append("categories=" + ",".join(str(c) for c in cats))
        note = str(info.get("notes") or info.get("description") or "").strip()
        if note:
            bits.append("note=" + (note[:500] + "…" if len(note) > 500 else note))
        return f"- {prefix}: {label}" + (f" | {' | '.join(bits)}" if bits else "")

    extra_trusted_triggers: list[str] = []
    for item in preset_loras:
        if item.get("name"):
            lines.append(_format_lora_line("Workflow Built-in LoRA", item))
    for item in extra_loras:
        lines.append(_format_lora_line("Requested Active LoRA", item))
        info = lora_meta_map.get(item["name"]) or {}
        for tw in (info.get("trusted_trigger_words") or ()):
            s = str(tw).strip()
            if s and s not in extra_trusted_triggers:
                extra_trusted_triggers.append(s)
    meta_summary["extra_lora_triggers"] = extra_trusted_triggers

    return "\n".join(lines), meta_summary


_CJK_SPAN_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]{2,}")
_EN_WORD_RE = re.compile(r"[a-z0-9]+")


def _extract_candidate_keys(idea: str, exact_index: dict[str, list[dict]]) -> list[tuple[int, str]]:
    """O(|idea|) 探测角色索引，彻底避免遍历数万角色键并动态编译正则。"""
    hits: dict[str, int] = {}
    idea_lower = idea.casefold()
    idea_norm = normalize_name(idea)

    # 1) CJK 子串探测（长度 2..10，涵盖绝大多数中文/日文角色名与昵称）
    for span in _CJK_SPAN_RE.findall(idea_lower):
        n = len(span)
        max_len = min(n, 10)
        for length in range(max_len, 1, -1):
            for start in range(n - length + 1):
                sub = span[start : start + length]
                for probe in (sub, normalize_name(sub)):
                    if probe in exact_index:
                        hits[probe] = max(hits.get(probe, 0), len(probe))

    # 2) 英文/数字词 1..4-gram 探测（同时检查下划线与空格形式）
    words = _EN_WORD_RE.findall(idea_lower)
    wn = len(words)
    for start in range(wn):
        for span_len in range(1, min(5, wn - start + 1)):
            phrase_space = " ".join(words[start : start + span_len])
            if len(phrase_space) < 4:
                continue
            phrase_under = "_".join(words[start : start + span_len])
            for probe in (phrase_under, phrase_space, normalize_name(phrase_under)):
                if probe in exact_index:
                    hits[probe] = max(hits.get(probe, 0), len(probe))

    # 3) 整句直接命中检查（如用户直接输入单角色名）
    if len(idea_norm) >= 2 and idea_norm in exact_index:
        hits[idea_norm] = max(hits.get(idea_norm, 0), len(idea_norm))

    return sorted(((length, key) for key, length in hits.items()), reverse=True)


def _pick_best_entry(entries: list[dict], idea_lower: str) -> dict | None:
    """单条目直接返回；多条目按作品线索或最短规范主词条择优。"""
    if not entries:
        return None
    if len(entries) == 1:
        return entries[0]
    # 若 idea 提及了某个候选的作品名或括号后缀，优先命中它
    for entry in entries:
        tag = str(entry.get("tag") or "")
        if "_(" in tag:
            series = tag.split("_(", 1)[1].rstrip(")").replace("_", " ").casefold()
            if series and series in idea_lower:
                return entry
        cp = str(entry.get("copyright") or "").replace("_", " ").casefold()
        if cp and cp in idea_lower:
            return entry
    # 否则优先选择不带服装后缀、长度最短的主角色 tag
    ranked = sorted(entries, key=lambda e: (len(str(e.get("tag") or "")), str(e.get("tag") or "")))
    return ranked[0]


async def build_character_context(idea: str, character_lookup: Any) -> tuple[str, list[str]]:
    """当 idea 提及已知角色名时，以 O(|idea|) 查表自动注入核验外观与防串衣规则。"""
    if character_lookup is None or not idea:
        return "", []
    try:
        if not getattr(character_lookup, "loaded", False):
            if hasattr(character_lookup, "_load_names"):
                await character_lookup._load_names(allow_download=False)
            if not getattr(character_lookup, "loaded", False) and hasattr(character_lookup, "_ensure_names"):
                await asyncio.wait_for(character_lookup._ensure_names(), timeout=2.5)
    except Exception:
        return "", []

    exact_index = getattr(character_lookup, "exact", None)
    if not isinstance(exact_index, dict) or not exact_index:
        return "", []

    idea_lower = idea.casefold()
    candidates = _extract_candidate_keys(idea, exact_index)
    if not candidates:
        return "", []

    # 去重提取最多 2 个不重叠的角色
    chosen: list[tuple[str, str]] = []
    seen_tags: set[str] = set()
    used_keys: list[str] = []
    for _, key in candidates:
        if len(chosen) >= 2:
            break
        # 若该 key 是已选更长 key 的子串，跳过（避免如 "雷电将军" 同时命中 "雷电"）
        if any(key in longer for longer in used_keys):
            continue
        entries = exact_index.get(key) or []
        picked = _pick_best_entry(entries, idea_lower)
        if not picked:
            continue
        tag = str(picked.get("tag") or "")
        if not tag or tag in seen_tags:
            continue
        seen_tags.add(tag)
        used_keys.append(key)
        chosen.append((key, tag))

    async def _fetch_one(key: str, tag: str) -> tuple[str, str] | None:
        # 多条目时直接用规范 tag 查精确外观，单条目用 key 查
        query = tag if len(exact_index.get(key) or []) > 1 else key
        try:
            resolved = await asyncio.wait_for(
                character_lookup.lookup(query, limit=1, include_appearance=True),
                timeout=4.0,
            )
        except Exception:
            return None
        matches = resolved.get("matches") or []
        if not (resolved.get("exact") and resolved.get("total") == 1 and matches):
            return None
        return tag, format_character_result(resolved)

    fetched = await asyncio.gather(*(_fetch_one(k, t) for k, t in chosen), return_exceptions=True)
    blocks: list[str] = []
    matched_tags: list[str] = []
    for item in fetched:
        if isinstance(item, tuple):
            matched_tags.append(item[0])
            blocks.append(item[1])

    return "\n\n".join(blocks), matched_tags
