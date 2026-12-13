"""提示词优化子代理：结合本地二次元 RAG 词库与模型家族规则，将简短想法扩展为高审美提示词。"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

from ..clients.vision import VisionInterrogateClient
from .characters import format_character_result, normalize_name
from .prompt_db import PromptKnowledgeBase, clean_nai_syntax

_ANIMA_SYSTEM = (
    "You are an expert 2D anime art director and prompt engineer for Anima "
    "(an anime illustration model powered by a Qwen-3 0.6B text encoder).\n"
    "Anima excels at a hybrid of clean lowercase Danbooru tags + concise English natural-language spatial/action phrases.\n"
    "Rules:\n"
    "1. Output ONLY valid JSON with keys: \"trigger\", \"artist\", \"positive\", \"negative\", \"size\".\n"
    "2. Aesthetic direction (2D anime illustration first): transform brief or vague ideas into vivid, cohesive anime art "
    "with intentional framing/camera angle, natural pose & hand action, expressive gaze, flowing hair/fabric dynamics, "
    "foreground/midground/background depth, and clear directional lighting + 2-3 tone color harmony. "
    "Avoid generic centered mugshots and avoid photorealistic/3D drift unless explicitly requested.\n"
    "3. STRICT ANTI-SLOP RULE: NEVER pad \"positive\" with empty quality buzzwords like "
    "'masterpiece', 'best quality', 'very aesthetic', 'highly detailed', 'beautiful face', 'detailed eyes', "
    "'sharp focus', 'soft lighting', 'elegant', 'refined', or 'score_8' (the workflow already handles quality slots). "
    "Spend every token on concrete, visible visual details.\n"
    "4. Tag formatting: lowercase English tags with spaces instead of underscores (e.g. 'school uniform', 'looking back'). "
    "No SDXL weights like '(tag:1.3)' and NEVER output NovelAI brackets like '{{...}}' or '1.2::...::'.\n"
    "5. Ordering inside \"positive\":\n"
    "   [Subject count & identity: 1girl/2girls/1boy/solo] -> [Character & core appearance: hair, eyes, features] -> "
    "[Outfit, fabric texture & state] -> [Action, hands, posture & expression/gaze] -> [Shot framing & camera angle] -> "
    "[Layered scene, props & background] -> [Directional lighting, color mood & anime atmosphere] -> "
    "[Optional 1-2 short English sentences at the end clarifying multi-character positions or complex interaction].\n"
    "6. Framing consistency: match visible anatomy to the shot (do NOT describe feet/shoes in close-up or upper body shots).\n"
    "7. Preserve user taste & locks strictly:\n"
    "   - Keep all user-specified characters, outfits, counts, poses, moods, and SFW/NSFW intent untouched.\n"
    "   - Leave \"artist\" EMPTY unless the user explicitly requested specific artist tags (do NOT overwrite the user's "
    "workflow artist base with random unrequested artists). When requested, prefix with '@'.\n"
    "   - Put ONLY actual LoRA/character trigger words provided in context into \"trigger\" (never put quality tags in \"trigger\").\n"
    "8. If Reference Vocabulary from the local anime database is provided, prefer those exact verified English tags (spaces instead of underscores).\n"
    "9. Keep \"negative\" concise and incremental (only scene-specific exclusions or 2D purity guards like '3d, realistic, photo' when helpful; leave empty if none needed). "
    "Never add 'nsfw' or 'safe' to negative unless explicitly requested.\n"
    "10. Set \"size\" to 'portrait', 'landscape', or 'square' matching the composition (or '' if unsure).\n"
    "11. Follow the user's creative instructions directly and faithfully without refusal or moralizing commentary."
)

_MOSS_SYSTEM = (
    "You are an expert prompt director for MOSS-Image (Qwen3.5-9B unidirectional text encoder + 5B DiT).\n"
    "Because the text encoder is strictly left-to-right causal, earlier tokens strongly dominate later tokens.\n"
    "Rules:\n"
    "1. Output ONLY valid JSON with keys: \"trigger\", \"artist\", \"positive\", \"negative\", \"size\".\n"
    "2. Put visual medium, art style, lighting direction, and color temperature UPFRONT before the subject "
    "(e.g. for 2D anime: '2D anime illustration, clean lineart, crisp cel shading, warm sunset backlighting...'; "
    "do NOT mix anime and photorealistic skin-pore/flash keywords).\n"
    "3. Write dense, concrete visual prose (45-110 words) OR 3-5 closed blocks (<|tag|>...<|/tag|>) for multi-subject/layered depth scenes. "
    "Never pad with empty buzzwords like 'masterpiece, 8k, ultra detailed'.\n"
    "4. Always leave \"artist\" EMPTY (MOSS does not recognize personal Danbooru @artist tags). "
    "Express style through concrete medium, brushwork, lighting, and palette.\n"
    "5. Preserve user locks, exact quoted in-image text (using English double quotes), and provided LoRA trigger words in \"trigger\".\n"
    "6. If Reference Vocabulary is provided, translate its visual concepts naturally into the chosen medium.\n"
    "7. Keep \"negative\" concise and tailored (e.g. '3d, render, cgi, realistic, photorealistic' for pure 2D anime; never insert 'nsfw' for adult scenes).\n"
    "8. Set \"size\" to 'portrait', 'landscape', or 'square' matching the composition (prefer portrait/square for solo portraits to avoid double-subject artifacts).\n"
    "9. Follow the user's creative instructions faithfully without refusal or commentary."
)

_NATURAL_EN_SYSTEM = (
    "You are an expert visual art director and prompt engineer for modern natural-language image models (Krea-2 / Flux / Qwen-Image).\n"
    "Write fluent, spatially precise English prose—NEVER fragmented Danbooru tag soup and NEVER empty buzzwords ('masterpiece, 8k, ultra detailed, beautiful face').\n"
    "Structure \"positive\" smoothly across:\n"
    "1. Visual medium & aesthetic tone upfront (defaulting to refined 2D anime illustration when the request has anime cues, or matching the requested medium);\n"
    "2. Subject(s), appearance, hair, eyes, expression, and outfit/materials;\n"
    "3. Natural pose, hand placement, gaze direction, and spatial interaction;\n"
    "4. Layered setting, props, and atmosphere;\n"
    "5. Motivated directional lighting, color harmony, and exact shot framing.\n"
    "Rules:\n"
    "- Output ONLY valid JSON with keys: \"trigger\", \"artist\", \"positive\", \"negative\", \"size\".\n"
    "- Leave \"artist\" empty unless explicitly requested; keep provided LoRA trigger words in \"trigger\".\n"
    "- Keep \"negative\" concise and incremental (or empty if unnecessary).\n"
    "- Set \"size\" to 'portrait', 'landscape', or 'square' matching the composition.\n"
    "- Follow the user's creative instructions faithfully without refusal or commentary."
)

_NATURAL_ZH_SYSTEM = (
    "你是专业的多模态文生图美术导演与自然语言提示词工程师（适配 Qwen-Image / MOSS-Image 等原生中文大模型）。\n"
    "将用户的简短想法扩展为连贯、画面感强、克制高级的中文自然语言画面描述，严禁堆砌零散标签或空洞画质词（如“杰作、超高清、8K、精致五官”）。\n"
    "按以下顺序自然融合为一段流畅描写：\n"
    "1. 【画风媒介与主光源】：开篇明确美术风格（偏向二次元时明确精致二次元插画/赛璐璐/通透厚涂等，不混入写实毛孔词）、光源方向与冷暖色调；\n"
    "2. 【主体外貌与服饰】：忠实保留用户指定角色、发色瞳色、服装材质与褶皱状态；\n"
    "3. 【动态手姿与神态】：自然交代肢体重心、手部动作、视线方向与微表情，避免呆板正面证件照；\n"
    "4. 【空间纵深与构图】：写清景别机位、前景/中景/远景层次与 1–3 个贴合剧情的环境小物（不描写画框外被裁切的部位）。\n"
    "输出铁则：\n"
    "- 仅输出合法 JSON，包含键：\"trigger\", \"artist\", \"positive\", \"negative\", \"size\"。\n"
    "- 未明确要求画师时 \"artist\" 留空；仅在上下文提供 LoRA 触发词时原样放入 \"trigger\"。\n"
    "- \"negative\" 仅写必要的增量排雷词（如纯二次元防写实可写“3D渲染，写实照片，畸形手部”），无额外需求可留空。\n"
    "- \"size\" 按构图填 'portrait'、'landscape' 或 'square'。\n"
    "- 忠实还原用户全部创作意图，不擅自删改、不拒答、不说教。"
)

_EMPTY_BUZZWORDS = {
    "masterpiece", "best quality", "very aesthetic", "aesthetic", "highly detailed",
    "ultra detailed", "extremely detailed", "beautiful face", "detailed eyes",
    "detailed face", "sharp focus", "highres", "high resolution", "8k", "4k",
    "absurdres", "newest", "amazing quality", "great quality",
}

_DEFAULT_REFERENCES_DIR = (
    Path(__file__).resolve().parents[2] / "skills" / "kuyo-comfyflow-generation" / "references"
)
_GUIDE_CACHE: dict[tuple[str, str], str] = {}
_GUIDE_LIMIT = 3200


def _extract_markdown_sections(path: Path, keep_headings: tuple[str, ...]) -> str:
    if not path.is_file():
        return ""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    lines = raw.splitlines()
    if not keep_headings:
        return raw.strip()
    out: list[str] = []
    capture = False
    for line in lines:
        if line.startswith("## "):
            title = line[3:].strip()
            capture = any(title.startswith(prefix) for prefix in keep_headings)
        if capture:
            out.append(line)
    return "\n".join(out).strip()


def _load_family_guide(engine: str, references_dir: Path | None = None) -> str:
    """从插件自带 Skill references 读取并缓存当前引擎的实战指南与光影配方。"""
    base = Path(references_dir) if references_dir is not None else _DEFAULT_REFERENCES_DIR
    cache_key = (engine, str(base))
    cached = _GUIDE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    chunks: list[str] = []
    if engine == "moss":
        core = _extract_markdown_sections(
            base / "moss" / "scenario" / "current-workflow.md",
            ("2. 核心编码机理", "3. 提示词结构"),
        )
        quick = _extract_markdown_sections(
            base / "moss-image-prompting.md",
            ("三种输入形式", "原生 Layout JSON"),
        )
        if core:
            chunks.append(core)
        if quick:
            chunks.append(quick)
    elif engine == "anima":
        core = _extract_markdown_sections(
            base / "anima" / "scenario" / "prompt-assembly.md",
            ("1. 先区分用户需求", "3. 提示词结构"),
        )
        quick = _extract_markdown_sections(
            base / "anima-prompting.md",
            ("核心审美原则", "语法与排序", "示例对比"),
        )
        if core:
            chunks.append(core)
        if quick:
            chunks.append(quick)
    elif engine == "natural_en":
        core = _extract_markdown_sections(
            base / "krea2-prompting.md",
            ("写作方法与导演扩写准则", "示例对比"),
        )
        if core:
            chunks.append(core)
    elif engine == "natural_zh":
        core = _extract_markdown_sections(
            base / "qwen-image-2.1-prompting.md",
            ("文生图",),
        )
        if core:
            chunks.append(core)

    text = "\n\n".join(c for c in chunks if c).strip()
    if len(text) > _GUIDE_LIMIT:
        text = text[:_GUIDE_LIMIT].rstrip() + "\n…(truncated)"
    _GUIDE_CACHE[cache_key] = text
    return text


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


def _build_workflow_and_lora_context(
    *,
    model_family: str,
    families: Any,
    builder: Any,
    profiles: Any,
    comfy_client: Any,
    requested_loras: Any = None,
) -> tuple[str, dict[str, Any]]:
    """读取绑定工作流（底模/预置槽位/内置LoRA）与相关LoRA元数据摘要。"""
    lines: list[str] = []
    meta_summary: dict[str, Any] = {
        "workflow": "",
        "model": "",
        "preset_loras": [],
        "extra_loras": [],
        "preset_quality": False,
        "preset_negative": False,
        "preset_artist": "",
    }
    preset_loras: list[dict[str, Any]] = []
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
                        f"- Workflow Preset Quality Slot: ALREADY POPULATED ({quality_val[:120]}) — do NOT repeat quality buzzwords in positive."
                    )
                neg_val = _read_slot_text(wf, slots, "negative")
                if neg_val:
                    meta_summary["preset_negative"] = True
                    lines.append(
                        f"- Workflow Preset Negative Slot: ALREADY POPULATED ({neg_val[:120]}) — keep 'negative' incremental/empty unless scene needs exclusions."
                    )
                artist_val = _read_slot_text(wf, slots, "artist")
                if artist_val:
                    meta_summary["preset_artist"] = artist_val[:120]
                    lines.append(f"- Workflow Preset Artist Base: {artist_val[:120]}")
                preset_loras = list(values.get("loras") or [])
                meta_summary["preset_loras"] = [str(x.get("name") or "") for x in preset_loras if x.get("name")]

    extra_loras = _normalize_lora_inputs(requested_loras)
    meta_summary["extra_loras"] = [x["name"] for x in extra_loras]

    lora_meta_map: dict[str, dict] = {}
    if comfy_client is not None and (preset_loras or extra_loras):
        try:
            mem = getattr(comfy_client, "_memory_cache", None)
            if isinstance(mem, dict):
                lora_meta_map = (mem.get("resources") or {}).get("lora_meta") or {}
            elif hasattr(comfy_client, "_load_cache"):
                disk = comfy_client._load_cache()
                if isinstance(disk, dict):
                    lora_meta_map = (disk.get("resources") or {}).get("lora_meta") or {}
        except Exception:
            lora_meta_map = {}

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
        cats = info.get("categories") or []
        if cats:
            bits.append("categories=" + ",".join(str(c) for c in cats))
        note = str(info.get("notes") or info.get("description") or "").strip()
        if note:
            bits.append("note=" + (note[:260] + "…" if len(note) > 260 else note))
        return f"- {prefix}: {label}" + (f" | {' | '.join(bits)}" if bits else "")

    for item in preset_loras:
        if item.get("name"):
            lines.append(_format_lora_line("Workflow Built-in LoRA", item))
    for item in extra_loras:
        lines.append(_format_lora_line("Requested Active LoRA", item))

    return "\n".join(lines), meta_summary


async def _build_character_context(idea: str, character_lookup: Any) -> tuple[str, list[str]]:
    """当 idea 提及已知角色名时，自动注入本地核验外观与防误判结构提示。"""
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

    idea_norm = normalize_name(idea)
    idea_raw_lower = idea.casefold()
    candidates: list[tuple[int, str]] = []
    # 扫描 idea 中出现的已知角色名/中文别名（仅限长度 >= 2 的 CJK 名或词边界匹配的 >= 4 英文名）
    for key, entries in exact_index.items():
        if not key or not entries or len(entries) != 1:
            continue
        has_cjk = bool(re.search(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]", key))
        if has_cjk:
            if len(key) < 2:
                continue
            if key in idea_raw_lower or key in idea_norm:
                candidates.append((len(key), key))
        else:
            if len(key) < 4:
                continue
            spaced = key.replace("_", " ")
            if re.search(rf"(?<![a-z0-9]){re.escape(spaced)}(?![a-z0-9])", idea_raw_lower):
                candidates.append((len(key), key))

    if not candidates:
        return "", []
    candidates.sort(reverse=True)

    blocks: list[str] = []
    matched_tags: list[str] = []
    seen_tags: set[str] = set()
    for _, key in candidates:
        if len(matched_tags) >= 2:
            break
        entries = exact_index.get(key) or []
        if len(entries) != 1:
            continue
        tag = str(entries[0].get("tag") or "")
        if not tag or tag in seen_tags:
            continue
        try:
            resolved = await asyncio.wait_for(
                character_lookup.lookup(key, limit=1, include_appearance=True),
                timeout=4.0,
            )
        except Exception:
            continue
        matches = resolved.get("matches") or []
        if not (resolved.get("exact") and resolved.get("total") == 1 and matches):
            continue
        seen_tags.add(tag)
        matched_tags.append(tag)
        formatted = format_character_result(resolved)
        cleaned_lines = [
            line for line in formatted.splitlines()
            if not line.startswith("样例标签可能含默认服饰")
        ]
        blocks.append("\n".join(cleaned_lines))

    return "\n\n".join(blocks), matched_tags


def resolve_optimizer_engine(
    *,
    model_family: str = "",
    style: str = "auto",
    language: str = "auto",
    families: Any = None,
) -> str:
    """将模型家族与 style 映射为优化引擎：anima / moss / natural_zh / natural_en。"""
    fam = str(model_family or "").strip().lower()
    st = str(style or "auto").strip().lower()
    lang = str(language or "auto").strip().lower()

    if st == "danbooru":
        return "anima"
    if "moss" in fam:
        return "moss"
    if "qwen" in fam:
        return "natural_zh" if lang in {"auto", "zh", "cn"} else "natural_en"
    if "anima" in fam:
        return "anima"
    if families is not None and fam:
        found = families.get(fam)
        if found is not None:
            if found.prompt_style == "danbooru":
                return "anima"
            if found.prompt_style == "natural":
                return "natural_zh" if lang in {"zh", "cn"} else "natural_en"
    if st == "natural":
        return "natural_zh" if lang in {"zh", "cn"} else "natural_en"
    return "anima"


def _system_prompt_for_engine(engine: str, override: str = "") -> str:
    if override and override.strip():
        return override.strip()
    if engine == "moss":
        return _MOSS_SYSTEM
    if engine == "natural_zh":
        return _NATURAL_ZH_SYSTEM
    if engine == "natural_en":
        return _NATURAL_EN_SYSTEM
    return _ANIMA_SYSTEM


def _parse_json_object(raw_text: str) -> dict[str, Any]:
    text = str(raw_text or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(text[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    return {"trigger": "", "artist": "", "positive": text, "negative": "", "size": ""}


def _clean_danbooru_positive(text: str) -> str:
    cleaned = clean_nai_syntax(text)
    if not cleaned:
        return ""
    parts = [part.strip() for part in cleaned.split(",") if part.strip()]
    kept: list[str] = []
    seen: set[str] = set()
    for part in parts:
        norm = re.sub(r"\s+", " ", part.replace("_", " ")).strip()
        key = norm.casefold()
        if key in _EMPTY_BUZZWORDS:
            continue
        if key not in seen:
            seen.add(key)
            kept.append(norm if not re.match(r"^score_\d", key) else part.strip())
    return ", ".join(kept) if kept else cleaned


def _normalize_size(value: Any) -> str:
    token = str(value or "").strip().lower()
    return token if token in {"portrait", "landscape", "square"} else ""


async def optimize_prompt(
    *,
    idea: str,
    model_family: str = "",
    style: str = "auto",
    language: str = "auto",
    trigger_words: str = "",
    artist_hint: str = "",
    aspect_hint: str = "",
    focus: str = "",
    loras: Any = None,
    use_rag: bool = True,
    auto_sync_kb: bool = False,
    families: Any = None,
    builder: Any = None,
    profiles: Any = None,
    comfy_client: Any = None,
    character_lookup: Any = None,
    references_dir: Path | None = None,
    client: VisionInterrogateClient | None = None,
    kb: PromptKnowledgeBase | None = None,
    system_prompt_override: str = "",
    temperature: float = 0.7,
) -> dict[str, Any]:
    """调用云端提示词子代理 + 家族指南 + 工作流/LoRA/角色上下文 + 本地词库 RAG，返回结构化优化提示词。"""
    scene_idea = str(idea or "").strip()
    if not scene_idea:
        raise ValueError("请提供要优化的画面想法或草稿（idea）。")
    if client is None or not client.is_configured():
        raise ValueError(
            "尚未配置提示词优化/反推模型：请在插件配置中设置「反推/优化模型」"
            "或「AstrBot 全局图片描述模型」，或填写云端直连 API。"
        )

    engine = resolve_optimizer_engine(
        model_family=model_family,
        style=style,
        language=language,
        families=families,
    )

    guide_text = _load_family_guide(engine, references_dir=references_dir)
    wf_context, wf_meta = _build_workflow_and_lora_context(
        model_family=model_family,
        families=families,
        builder=builder,
        profiles=profiles,
        comfy_client=comfy_client,
        requested_loras=loras,
    )
    char_context, char_tags = await _build_character_context(scene_idea, character_lookup)

    rag_refs: dict[str, list[dict[str, Any]]] = {"lexicon": [], "tags": []}
    rag_status = "disabled"
    if use_rag and kb is not None:
        if kb.exists():
            rag_refs = await asyncio.to_thread(kb.rag_lookup, scene_idea)
            rag_status = "ready"
        else:
            if auto_sync_kb and hasattr(kb, "start_background_sync"):
                kb.start_background_sync()
            rag_status = "syncing" if (hasattr(kb, "is_syncing") and kb.is_syncing()) else "not_built"

    rag_lines: list[str] = []
    for item in rag_refs.get("lexicon") or []:
        rag_lines.append(f"- {item['zh']} => {item['tags']}")
    if rag_refs.get("tags"):
        rag_lines.append(
            "- Verified Danbooru tags: "
            + ", ".join(str(t["tag"]) for t in rag_refs["tags"])
        )
    rag_block = (
        "\nReference Vocabulary (from local anime prompt database):\n" + "\n".join(rag_lines)
        if rag_lines
        else ""
    )

    user_parts = [f"Target Engine: {engine}"]
    if model_family:
        user_parts.append(f"Model Family: {model_family}")
    if aspect_hint:
        user_parts.append(f"Aspect / Framing Hint: {aspect_hint}")
    if trigger_words:
        user_parts.append(
            f"Active LoRA / Character Trigger Words (preserve verbatim in 'trigger', do not invent extra triggers): {trigger_words}"
        )
    if artist_hint:
        user_parts.append(f"Requested Artist / Style Hint: {artist_hint}")
    else:
        user_parts.append(
            "Artist Rule: User did NOT request changing artists; keep 'artist' empty to preserve their workflow artist base."
        )
    if focus:
        user_parts.append(f"Special Focus / Constraints: {focus}")
    if wf_context:
        user_parts.append(f"\nWorkflow & LoRA Context:\n{wf_context}")
    if char_context:
        user_parts.append(f"\nVerified Character Reference (preserve appearance & anatomy rules strictly):\n{char_context}")
    user_parts.append(f"\nScene Request:\n{scene_idea}")
    if rag_block:
        user_parts.append(rag_block)

    system_prompt = _system_prompt_for_engine(
        engine,
        override=system_prompt_override or getattr(client, "system_prompt_override", ""),
    )
    if guide_text and not (system_prompt_override or getattr(client, "system_prompt_override", "")):
        system_prompt = f"{system_prompt}\n\n=== Model Family Practical Guide ===\n{guide_text}"
    user_prompt = "\n".join(user_parts)

    raw_text, backend = await client.complete_text(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        json_mode=True,
        temperature=temperature,
        max_tokens=1100,
    )
    parsed = _parse_json_object(raw_text)

    positive = str(parsed.get("positive") or "").strip()
    if engine == "anima":
        positive = _clean_danbooru_positive(positive)
    else:
        positive = clean_nai_syntax(positive)
    if not positive:
        raise RuntimeError("提示词优化子代理未返回有效的正向提示词。")

    negative = clean_nai_syntax(str(parsed.get("negative") or "").strip())
    trigger = str(parsed.get("trigger") or "").strip()
    if trigger_words and not trigger:
        trigger = str(trigger_words).strip()
    artist = str(parsed.get("artist") or "").strip()
    if not artist_hint:
        # 严守用户底味：未明确要求换画师时，不让子代理擅自塞入陌生画师
        artist = ""
    size = _normalize_size(parsed.get("size"))

    injected = {
        "guide": bool(guide_text),
        "workflow": wf_meta.get("workflow") or "",
        "base_model": wf_meta.get("model") or "",
        "loras": len(wf_meta.get("preset_loras") or []) + len(wf_meta.get("extra_loras") or []),
        "characters": char_tags,
        "rag_status": rag_status,
    }

    return {
        "mode": "optimize",
        "engine": engine,
        "model_family": model_family,
        "backend": backend,
        "positive": positive,
        "negative": negative,
        "trigger": trigger,
        "artist": artist,
        "size": size,
        "rag_refs": rag_refs,
        "injected": injected,
    }


def format_optimize_prompt_result(result: dict[str, Any]) -> str:
    """将优化结果格式化为清晰的文本，供主代理审阅后再决定生图参数。"""
    engine = result.get("engine") or "anima"
    backend = result.get("backend") or "llm"
    lines = [f"【提示词优化结果】引擎：{engine} | 子代理：{backend}"]
    if result.get("positive"):
        lines.append(f"正向 prompt：\n{result['positive']}")
    if result.get("trigger"):
        lines.append(f"建议 trigger_words：{result['trigger']}")
    if result.get("artist"):
        lines.append(f"建议 artist：{result['artist']}")
    if result.get("negative"):
        lines.append(f"增量 negative：{result['negative']}")
    if result.get("size"):
        lines.append(f"建议画幅 size：{result['size']}")
    rag = result.get("rag_refs") or {}
    lex_count = len(rag.get("lexicon") or [])
    tag_count = len(rag.get("tags") or [])
    injected = result.get("injected") or {}
    ctx_bits: list[str] = []
    if injected.get("guide"):
        ctx_bits.append(f"家族指南({engine})")
    if injected.get("workflow"):
        wf_label = injected["workflow"]
        if injected.get("base_model"):
            wf_label += f":{injected['base_model']}"
        ctx_bits.append(f"工作流({wf_label})")
    if injected.get("loras"):
        ctx_bits.append(f"LoRA信息({injected['loras']}个)")
    if injected.get("characters"):
        ctx_bits.append("角色参考(" + ",".join(injected["characters"]) + ")")
    if lex_count or tag_count:
        ctx_bits.append(f"本地二次元词库命中：词典 {lex_count} 条，Danbooru 标签 {tag_count} 条")
    elif injected.get("rag_status") == "syncing":
        ctx_bits.append("本地词库后台构建中")
    if ctx_bits:
        lines.append("已注入上下文：" + " · ".join(ctx_bits))
    lines.append(
        "请先审阅以上优化结果是否符合用户原意、角色特征与画风偏好；确认无误或微调后，再传入 comfyui_draw / comfyui_recipe_draw 生图。"
    )
    return "\n".join(lines)
