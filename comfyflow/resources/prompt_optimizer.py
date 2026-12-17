"""提示词优化子代理：结合本地二次元 RAG 词库与模型家族规则，将简短想法扩展为高审美提示词。"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

from ..clients.vision import VisionInterrogateClient
from .prompt_context import build_character_context, build_workflow_and_lora_context, suggest_character_loras
from .prompt_engines import resolve_optimizer_engine, system_prompt_for_engine
from .prompt_guides import build_prompt_guide
from .prompt_db import PromptKnowledgeBase, clean_nai_syntax

_EMPTY_BUZZWORDS = {
    "masterpiece", "best quality", "very aesthetic", "aesthetic", "highly detailed",
    "ultra detailed", "extremely detailed", "beautiful face", "detailed eyes",
    "detailed face", "sharp focus", "highres", "high resolution", "8k", "4k",
    "absurdres", "newest", "amazing quality", "great quality",
}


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

    explicit_override = str(system_prompt_override or "").strip()
    guide_text, guide_intents, craft_segments = "", (), ()
    if not explicit_override:
        guide_text, guide_intents, craft_segments = build_prompt_guide(
            engine, references_dir, idea=scene_idea, focus=focus, aspect_hint=aspect_hint,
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

    workflow_task = asyncio.to_thread(
        build_workflow_and_lora_context,
        model_family=model_family,
        families=families,
        builder=builder,
        profiles=profiles,
        comfy_client=comfy_client,
        requested_loras=loras,
        recipe_data=recipe_data,
    )
    (wf_context, wf_meta), (char_context, char_tags), (rag_refs, rag_status) = await asyncio.gather(
        workflow_task,
        build_character_context(scene_idea, character_lookup),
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
    system_prompt = explicit_override or system_prompt_for_engine(engine)
    if guide_text:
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
    suggested_loras = suggest_character_loras(
        char_tags=char_tags,
        model_family=model_family,
        comfy_client=comfy_client,
        already_active=active_lora_names,
    )

    injected = {
        "guide": bool(guide_text),
        "guide_segments": list(guide_intents),
        "craft_segments": list(craft_segments),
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
