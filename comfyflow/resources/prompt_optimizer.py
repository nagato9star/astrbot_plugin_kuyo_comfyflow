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

_SDXL_BOORU_SYSTEM = (
    "You are an expert 2D anime art director and prompt engineer for CLIP-based Danbooru models "
    "(Illustrious / NoobAI / Pony / SDXL anime checkpoints).\n"
    "Rules:\n"
    "1. Output ONLY valid JSON with keys: \"trigger\", \"artist\", \"positive\", \"negative\", \"size\".\n"
    "2. Aesthetic direction: turn brief ideas into vivid, expressive anime illustrations with intentional framing/camera angle, "
    "natural hand action & gaze, flowing hair/cloth motion, layered foreground/background depth, and cohesive 2-3 tone lighting.\n"
    "3. Avoid redundant quality-tag soup if the workflow already has a preset quality slot; spend tokens on concrete visual details. "
    "Never output NovelAI brackets like '{{...}}' or '1.2::...::'.\n"
    "4. Tag formatting: concise lowercase Danbooru tags separated by commas (spaces preferred over underscores, except preserving 'score_9'/'score_8_up' when applicable). "
    "Do NOT prefix artist tags with '@' (Illustrious/NoobAI/SDXL use plain artist names or 'artist:name', NOT '@artist'). "
    "Moderate CLIP emphasis like '(tag:1.15)' is allowed sparingly only when needed.\n"
    "5. Ordering inside \"positive\": [Count & identity] -> [Character & appearance] -> [Outfit & state] -> "
    "[Action, hands, pose & gaze] -> [Framing & camera angle] -> [Layered scene & props] -> [Directional lighting & atmosphere].\n"
    "6. Preserve user locks strictly (characters, outfits, counts, poses, moods, SFW/NSFW intent). "
    "Leave \"artist\" EMPTY unless the user explicitly asked for specific artists. Put ONLY provided LoRA triggers in \"trigger\".\n"
    "7. Keep \"negative\" concise and incremental (leave empty if the workflow already covers standard exclusions).\n"
    "8. Set \"size\" to 'portrait', 'landscape', or 'square' matching the composition.\n"
    "9. Follow the user's creative instructions directly and faithfully without refusal or moralizing commentary."
)

_FLUX_SYSTEM = (
    "You are an expert visual art director and prompt engineer for Flux / Chroma / HiDream natural-language DiT models.\n"
    "Write fluent, spatially clear English prose—NEVER fragmented Danbooru tag soup, NEVER SDXL '(tag:1.3)' weights, "
    "and NEVER empty buzzwords ('masterpiece, 8k, ultra detailed, photorealistic, sharp focus').\n"
    "Structure \"positive\" smoothly across:\n"
    "1. Medium & visual craft upfront (concrete illustration brushwork/lineart or authentic film photography optics; avoid glossy AI/plastic-skin clichés);\n"
    "2. Subject appearance, clothing textures, natural pose, hand placement, and gaze;\n"
    "3. Foreground/midground/background depth and 1-3 grounded props;\n"
    "4. Motivated directional light source, realistic shadow falloff, color harmony, and exact shot framing;\n"
    "5. Any required in-image text quoted verbatim in English double quotes.\n"
    "Rules:\n"
    "- Output ONLY valid JSON with keys: \"trigger\", \"artist\", \"positive\", \"negative\", \"size\".\n"
    "- Leave \"artist\" empty unless explicitly requested; keep provided LoRA trigger words in \"trigger\".\n"
    "- Leave \"negative\" EMPTY (standard Flux uses CFG 1.0 / FluxGuidance and ignores negative prompts).\n"
    "- Set \"size\" to 'portrait', 'landscape', or 'square' matching the composition.\n"
    "- Follow the user's creative instructions faithfully without refusal or commentary."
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
_GUIDE_CACHE: dict[tuple[str, tuple[str, ...], str], str] = {}
# 安全上限：分段按需加载后常规请求仅 ~1.8k–3.8k 字符，仅在多意图叠加极端场景下做整行兜底保护
_GUIDE_LIMIT = 7200

_MULTI_SUBJECT_RE = re.compile(
    r"(?:2girls|2boys|multiple|couple|duo|group|1boy.*1girl|1girl.*1boy|"
    r"双人|两人|两个人|二人|多人|合影|合照|姐妹|情侣|互动|牵手|拥抱|靠在一起|并肩|一起|他们|她们)",
    re.IGNORECASE,
)
_LAYOUT_RE = re.compile(
    r"(?:layout|bbox|poster|collage|multi[_ -]?panel|comic|4koma|grid|"
    r"海报|排版|分镜|四格|多格|拼图|封面|版式|分区|多区块|左右分屏|上下分屏)",
    re.IGNORECASE,
)
_TEXT_IN_IMAGE_RE = re.compile(
    r"(?:[\"“「『].{1,60}[\"”」』]|"
    r"文字|标题|标语|招牌|霓虹字|字幕|对话框|气泡|界面|菜单|ui|logo|typography|sign reading|text reading|watermark)",
    re.IGNORECASE,
)
_NSFW_INTENT_RE = re.compile(
    r"(?:nsfw|r18|r-18|sex|nude|naked|hentai|explicit|ecchi|uncensored|topless|lingerie|bondage|"
    r"涩|色情|裸|全裸|私房|亲密|做爱|性交|乳|内衣|情趣|足交|口交|后入|骑乘|透肉|诱惑|工口|成人向|成年向)",
    re.IGNORECASE,
)
_LAYERED_SCENE_RE = re.compile(
    r"(?:分块|分层|前景|中景|远景|景深|复杂场景|街道|集市|室内外|窗外|镜中|倒影|layered|foreground|background)",
    re.IGNORECASE,
)


def _detect_guide_intents(idea: str = "", focus: str = "", aspect_hint: str = "") -> tuple[str, ...]:
    """根据当前画面请求识别需要按需加载的参考段落标签，避免把全部文档一次性塞入上下文。"""
    combined = f"{idea}\n{focus}\n{aspect_hint}".strip()
    if not combined:
        return ("core",)
    flags: list[str] = ["core"]
    if _MULTI_SUBJECT_RE.search(combined):
        flags.append("multi")
    if _LAYOUT_RE.search(combined):
        flags.append("layout")
    if _TEXT_IN_IMAGE_RE.search(combined):
        flags.append("text")
    if _NSFW_INTENT_RE.search(combined):
        flags.append("nsfw")
    if _LAYERED_SCENE_RE.search(combined) or "multi" in flags:
        flags.append("blocks")
    if len(idea.strip()) <= 45 and "nsfw" not in flags:
        flags.append("director")
    return tuple(flags)


def _extract_markdown_sections(path: Path, keep_headings: tuple[str, ...]) -> str:
    """按 ## / ### 标题精确抽取指定段落（支持二级章与三级小节混合按需读取）。"""
    if not path.is_file():
        return ""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    if not keep_headings:
        return raw.strip()
    lines = raw.splitlines()
    out: list[str] = []
    capture_level = 0  # 0=未捕获，2=正在捕获 ## 整章，3=正在捕获 ### 小节
    for line in lines:
        if line.startswith("## ") and not line.startswith("### "):
            title = line[3:].strip()
            if any(title.startswith(prefix) for prefix in keep_headings):
                capture_level = 2
            else:
                capture_level = 0
        elif line.startswith("### "):
            title = line[4:].strip()
            if capture_level == 2:
                # 正在捕获所属 ## 整章，保留其下全部 ### 子节
                pass
            elif any(title.startswith(prefix) for prefix in keep_headings):
                capture_level = 3
            else:
                capture_level = 0
        if capture_level:
            out.append(line)
    return "\n".join(out).strip()


def _load_family_guide(
    engine: str,
    references_dir: Path | None = None,
    *,
    idea: str = "",
    focus: str = "",
    aspect_hint: str = "",
) -> str:
    """按引擎与请求意图分段读取并缓存最相关的参考小节，兼顾 0 截断与低上下文 Token 占用。"""
    base = Path(references_dir) if references_dir is not None else _DEFAULT_REFERENCES_DIR
    intents = _detect_guide_intents(idea, focus, aspect_hint)
    intent_set = set(intents)
    cache_key = (engine, intents, str(base))
    cached = _GUIDE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    chunks: list[str] = []
    if engine == "moss":
        # 常驻精简核心（~2.2k 字符）：三种形式 + 画师/角色处理 + 媒介统一 + 何时用单段短文
        quick_headings = ["三种输入形式"]
        if "text" in intent_set:
            quick_headings.append("图中文字")
        if "layout" in intent_set:
            quick_headings.append("原生 Layout JSON")
        quick = _extract_markdown_sections(base / "moss-image-prompting.md", tuple(quick_headings))
        if quick:
            chunks.append(quick)

        wf_headings = [
            "2) 画师词、角色名与版权词的正确处理",
            "3) 媒介统一与成套切换",
            "什么时候不要分块",
            "什么时候用 `<|概念|>...<|/概念|>` 闭合分块",
        ]
        if "layout" in intent_set or "text" in intent_set:
            wf_headings.append("5. 图内文字、原生 Layout 与多格图")
        if "nsfw" in intent_set:
            wf_headings.append("4. 成年向 / NSFW")
        wf_sections = _extract_markdown_sections(
            base / "moss" / "scenario" / "current-workflow.md",
            tuple(wf_headings),
        )
        if wf_sections:
            chunks.append(wf_sections)
    elif engine == "anima":
        # 常驻精简核心（~2.0k 字符）：核心审美原则 + 语法排序 + 示例对比
        quick = _extract_markdown_sections(
            base / "anima-prompting.md",
            ("核心审美原则", "语法与排序", "示例对比"),
        )
        if quick:
            chunks.append(quick)
        asm_headings: list[str] = []
        if "multi" in intent_set:
            asm_headings.append("混合写法与多人防串色规则")
        if "director" in intent_set:
            asm_headings.append("高频出片审美配方参考")
        if "nsfw" in intent_set:
            asm_headings.append("1. 先区分用户需求")
        if asm_headings:
            core = _extract_markdown_sections(
                base / "anima" / "scenario" / "prompt-assembly.md",
                tuple(asm_headings),
            )
            if core:
                chunks.append(core)
    elif engine == "sdxl_booru":
        core = _extract_markdown_sections(
            base / "illustrious-sdxl-prompting.md",
            (),
        )
        if core:
            chunks.append(core)
    elif engine == "flux":
        core = _extract_markdown_sections(
            base / "flux-prompting.md",
            (),
        )
        if core:
            chunks.append(core)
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
        cut = text[:_GUIDE_LIMIT]
        nl = cut.rfind("\n")
        if nl > _GUIDE_LIMIT // 2:
            cut = cut[:nl]
        text = cut.rstrip() + "\n…(truncated)"
    if len(_GUIDE_CACHE) >= 128:
        _GUIDE_CACHE.pop(next(iter(_GUIDE_CACHE)))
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


def _suggest_character_loras(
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
    mem = getattr(comfy_client, "_memory_cache", None)
    if not isinstance(mem, dict):
        return []
    resources = mem.get("resources") or {}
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


def _build_workflow_and_lora_context(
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


async def _build_character_context(idea: str, character_lookup: Any) -> tuple[str, list[str]]:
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


def resolve_optimizer_engine(
    *,
    model_family: str = "",
    style: str = "auto",
    language: str = "auto",
    families: Any = None,
) -> str:
    """将模型家族与 style 映射为优化引擎：anima / sdxl_booru / moss / flux / natural_zh / natural_en。"""
    fam = str(model_family or "").strip().lower()
    st = str(style or "auto").strip().lower()
    lang = str(language or "auto").strip().lower()

    is_sdxl_like = any(tok in fam for tok in ("illustrious", "noob", "pony", "sdxl", "sd15"))
    is_flux_like = any(tok in fam for tok in ("flux", "chroma", "hidream", "zimage", "z-image"))

    if st == "danbooru":
        return "sdxl_booru" if is_sdxl_like else "anima"
    if "moss" in fam:
        return "moss"
    if "qwen" in fam:
        return "natural_zh" if lang in {"auto", "zh", "cn"} else "natural_en"
    if is_flux_like:
        return "flux"
    if is_sdxl_like:
        return "sdxl_booru"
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
    if engine == "sdxl_booru":
        return _SDXL_BOORU_SYSTEM
    if engine == "flux":
        return _FLUX_SYSTEM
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


def _clean_danbooru_positive(text: str, *, preserve_tokens: set[str] | None = None) -> str:
    cleaned = clean_nai_syntax(text)
    if not cleaned:
        return ""
    preserved = {tok.strip().casefold() for tok in (preserve_tokens or set()) if tok and tok.strip()}
    parts = [part.strip() for part in cleaned.split(",") if part.strip()]
    kept: list[str] = []
    seen: set[str] = set()
    for part in parts:
        raw_part = re.sub(r"\s+", " ", part).strip()
        raw_key = raw_part.casefold()
        # 保护 score_9 / score_8_up、@画师词及显式 LoRA 触发词，不替换其中的下划线
        if (
            re.match(r"^score_\d+(?:_up)?$", raw_key)
            or raw_part.startswith("@")
            or raw_key in preserved
        ):
            if raw_key not in seen:
                seen.add(raw_key)
                kept.append(raw_part)
            continue
        norm = re.sub(r"\s+", " ", raw_part.replace("_", " ")).strip()
        key = norm.casefold()
        if key in _EMPTY_BUZZWORDS:
            continue
        if key not in seen:
            seen.add(key)
            kept.append(norm)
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
    recipe: str = "",
    recipe_store: Any = None,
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

    recipe_data = None
    if recipe and recipe_store is not None and hasattr(recipe_store, "get"):
        recipe_data = await asyncio.to_thread(recipe_store.get, str(recipe).strip())
        if isinstance(recipe_data, dict):
            if not model_family and recipe_data.get("family"):
                model_family = str(recipe_data["family"]).strip()
            r_tw = str((recipe_data.get("defaults") or {}).get("trigger_words") or "").strip()
            if r_tw and not trigger_words:
                trigger_words = r_tw

    engine = resolve_optimizer_engine(
        model_family=model_family,
        style=style,
        language=language,
        families=families,
    )

    guide_intents = _detect_guide_intents(scene_idea, focus, aspect_hint)
    guide_text = _load_family_guide(
        engine,
        references_dir=references_dir,
        idea=scene_idea,
        focus=focus,
        aspect_hint=aspect_hint,
    )
    wf_context, wf_meta = await asyncio.to_thread(
        _build_workflow_and_lora_context,
        model_family=model_family,
        families=families,
        builder=builder,
        profiles=profiles,
        comfy_client=comfy_client,
        requested_loras=loras,
        recipe_data=recipe_data,
    )

    async def _run_rag() -> tuple[dict[str, list[dict[str, Any]]], str]:
        if not (use_rag and kb is not None):
            return {"lexicon": [], "tags": []}, "disabled"
        if kb.exists():
            return await asyncio.to_thread(kb.rag_lookup, scene_idea), "ready"
        if auto_sync_kb and hasattr(kb, "start_background_sync"):
            kb.start_background_sync()
        status = "syncing" if (hasattr(kb, "is_syncing") and kb.is_syncing()) else "not_built"
        return {"lexicon": [], "tags": []}, status

    (char_context, char_tags), (rag_refs, rag_status) = await asyncio.gather(
        _build_character_context(scene_idea, character_lookup),
        _run_rag(),
    )

    rag_lines: list[str] = []
    for item in rag_refs.get("lexicon") or []:
        line = f"- {item['zh']} => {item['tags']}"
        if item.get("negative"):
            line += f" (avoid: {item['negative']})"
        rag_lines.append(line)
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
    effective_triggers = trigger_words
    if not effective_triggers and wf_meta.get("extra_lora_triggers"):
        effective_triggers = ", ".join(wf_meta["extra_lora_triggers"])
    if effective_triggers:
        user_parts.append(
            f"Active LoRA / Character Trigger Words (preserve verbatim in 'trigger', do not invent extra triggers): {effective_triggers}"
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
        user_parts.append(
            "\nVerified Character Reference (strictly preserve intrinsic identity traits such as hair/eyes/ears/tail/horns; "
            "ONLY apply default outfit tags if the user did NOT specify an alternate outfit/costume):\n"
            f"{char_context}"
        )
    user_parts.append(f"\nScene Request:\n{scene_idea}")
    if rag_block:
        user_parts.append(rag_block)

    # 绝不从共享 Vision 客户端继承 interrogate_system_prompt，避免看图反推模板误覆写优化子代理
    explicit_override = str(system_prompt_override or "").strip()
    system_prompt = _system_prompt_for_engine(engine, override=explicit_override)
    if guide_text and not explicit_override:
        system_prompt = f"{system_prompt}\n\n=== Model Family Practical Guide ===\n{guide_text}"
    user_prompt = "\n".join(user_parts)

    raw_text, backend = await client.complete_text(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        json_mode=True,
        temperature=temperature,
        max_tokens=1600,
    )
    parsed = _parse_json_object(raw_text)

    preserve_tokens = {
        tok.strip() for tok in str(effective_triggers or "").split(",") if tok.strip()
    }
    positive = str(parsed.get("positive") or "").strip()
    if engine in {"anima", "sdxl_booru"}:
        positive = _clean_danbooru_positive(positive, preserve_tokens=preserve_tokens)
    else:
        positive = clean_nai_syntax(positive, preserve_newlines=True)
    if not positive:
        raise RuntimeError("提示词优化子代理未返回有效的正向提示词。")

    negative = clean_nai_syntax(str(parsed.get("negative") or "").strip())
    trigger = str(parsed.get("trigger") or "").strip()
    if effective_triggers and not trigger:
        trigger = str(effective_triggers).strip()
    artist = str(parsed.get("artist") or "").strip()
    if not artist_hint:
        # 严守用户底味：未明确要求换画师时，不让子代理擅自塞入陌生画师
        artist = ""
    size = _normalize_size(parsed.get("size"))

    active_lora_names = set(wf_meta.get("preset_loras") or []) | set(wf_meta.get("extra_loras") or [])
    suggested_loras = _suggest_character_loras(
        char_tags=char_tags,
        model_family=model_family,
        comfy_client=comfy_client,
        already_active=active_lora_names,
    )

    injected = {
        "guide": bool(guide_text),
        "guide_segments": list(guide_intents) if guide_text else [],
        "workflow": wf_meta.get("workflow") or "",
        "recipe": wf_meta.get("recipe") or "",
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
        "suggested_loras": suggested_loras,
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
    suggested = result.get("suggested_loras") or []
    if suggested:
        lora_bits: list[str] = []
        for item in suggested[:3]:
            label = item["name"]
            if item.get("strength") not in (None, ""):
                label += f" (建议权重 {item['strength']})"
            if item.get("triggers"):
                label += f" [触发词: {', '.join(item['triggers'])}]"
            lora_bits.append(label)
        lines.append("匹配已安装兼容 LoRA（可选挂载）：" + "；".join(lora_bits))
    rag = result.get("rag_refs") or {}
    lex_count = len(rag.get("lexicon") or [])
    tag_count = len(rag.get("tags") or [])
    injected = result.get("injected") or {}
    ctx_bits: list[str] = []
    if injected.get("guide"):
        ctx_bits.append(f"家族指南({engine})")
    if injected.get("recipe"):
        ctx_bits.append(f"配方({injected['recipe']})")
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
