"""提示词优化子代理：结合本地二次元 RAG 词库与模型家族规则，将简短想法扩展为高审美提示词。"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from ..clients.vision import VisionInterrogateClient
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
    use_rag: bool = True,
    families: Any = None,
    client: VisionInterrogateClient | None = None,
    kb: PromptKnowledgeBase | None = None,
    system_prompt_override: str = "",
    temperature: float = 0.7,
) -> dict[str, Any]:
    """调用云端提示词子代理 + 本地二次元词库 RAG，返回结构化优化提示词。"""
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

    rag_refs: dict[str, list[dict[str, Any]]] = {"lexicon": [], "tags": []}
    if use_rag and kb is not None and kb.exists():
        rag_refs = await asyncio.to_thread(kb.rag_lookup, scene_idea)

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
    user_parts.append(f"Scene Request:\n{scene_idea}")
    if rag_block:
        user_parts.append(rag_block)

    system_prompt = _system_prompt_for_engine(
        engine,
        override=system_prompt_override or getattr(client, "system_prompt_override", ""),
    )
    user_prompt = "\n".join(user_parts)

    raw_text, backend = await client.complete_text(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        json_mode=True,
        temperature=temperature,
        max_tokens=900,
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
    if lex_count or tag_count:
        lines.append(f"本地二次元词库命中：词典 {lex_count} 条，Danbooru 标签 {tag_count} 条")
    lines.append(
        "请先审阅以上优化结果是否符合用户原意、角色特征与画风偏好；确认无误或微调后，再传入 comfyui_draw / comfyui_recipe_draw 生图。"
    )
    return "\n".join(lines)
