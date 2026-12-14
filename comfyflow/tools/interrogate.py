"""提示词子代理工具：融合「提示词优化扩写（二次元 RAG 词库 + 家族知识）」与「图片反推（元数据直读 + 云端 VLM）」。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from astrbot.api import FunctionTool
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.astr_agent_context import AstrAgentContext
from pydantic import ConfigDict, Field
from pydantic.dataclasses import dataclass

from ..clients.vision import VisionInterrogateClient
from ..resources.interrogate import format_reverse_prompt_result, reverse_prompt
from ..resources.prompt_db import PromptKnowledgeBase
from ..resources.prompt_optimizer import format_optimize_prompt_result, optimize_prompt
from ..workflows.registry import ModelFamilyRegistry
from .common import _as_bool, _resolve_source_images

MAX_SOURCE_BYTES = 25 * 1024 * 1024


@dataclass(config=ConfigDict(arbitrary_types_allowed=True))
class ComfyuiReversePromptTool(FunctionTool[AstrAgentContext]):
    """融合提示词优化子代理（文生图扩写润色）与图片提示词反推（元数据直读 + 云端 VLM）。"""

    name: str = "comfyui_reverse_prompt"
    description: str = (
        "提示词副代理：兼顾「提示词优化」(mode=optimize 或填 idea)、「图片反推」(mode=reverse) 与「成图视觉审图复盘」(mode=critique)。"
        "优化模式调用云端副代理+本地二次元词库，返回结构化提示词供你审阅后再传给 comfyui_draw；"
        "反推模式优先直读 PNG 元数据，未命中或 read_metadata=false 时走云端 VLM；"
        "复盘模式直接由 VLM 诊断构图、光影、画风与瑕疵并给出改图/重绘建议。"
    )
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["auto", "optimize", "reverse", "critique"],
                    "description": "optimize=优化文字想法；reverse=反推图片提示词；critique=视觉审图诊断瑕疵；auto=填 idea 走优化，否则反推",
                },
                "idea": {
                    "type": "string",
                    "description": "优化模式必填：原始画面想法或草稿（可附角色外观）",
                },
                "model_family": {
                    "type": "string",
                    "description": "目标生图家族，自动匹配家族语法与审美规则",
                },
                "style": {
                    "type": "string",
                    "enum": ["auto", "danbooru", "natural"],
                    "description": "输出风格，默认 auto 跟随家族",
                },
                "language": {
                    "type": "string",
                    "enum": ["auto", "en", "zh"],
                    "description": "自然语言语种（qwen 默认中文）",
                },
                "trigger_words": {
                    "type": "string",
                    "description": "优化模式：已选 LoRA 触发词",
                },
                "loras": {
                    "type": "array",
                    "description": "优化模式（可选）：拟挂载的 LoRA 列表或文件名，用于注入触发词与用法备注",
                    "items": {"type": "string"},
                },
                "recipe": {
                    "type": "string",
                    "description": "优化模式（可选）：准备配合 comfyui_recipe_draw 使用的已保存配方名，自动注入配方底模/LoRA/画师底味上下文",
                },
                "artist_hint": {
                    "type": "string",
                    "description": "优化模式：仅用户明确要换画师时填；省略保留默认底味",
                },
                "aspect_hint": {
                    "type": "string",
                    "description": "优化模式：画幅/景别倾向（如 竖图全身、16:9）",
                },
                "use_rag": {
                    "type": "boolean",
                    "description": "优化模式：是否启用二次元词库 RAG，默认 true",
                },
                "focus": {
                    "type": "string",
                    "description": "聚焦要求（优化写额外约束；反推可写「检查构图、光影与瑕疵」）",
                },
                "read_metadata": {
                    "type": "boolean",
                    "description": "反推模式：是否优先读内嵌元数据（默认 true）；视觉复盘传 false",
                },
                "image_path": {
                    "type": "string",
                    "description": "反推模式：本地图片路径（附图时省略）",
                },
                "image_index": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "反推模式：多张附图时选第几张（从 1 开始）",
                },
            },
        }
    )
    vision: VisionInterrogateClient | None = None
    optimizer_client: VisionInterrogateClient | None = None
    prompt_kb: PromptKnowledgeBase | None = None
    use_rag: bool = True
    auto_sync_db: bool = False
    optimizer_system_prompt: str = ""
    output_dir: Path | None = None
    shared: dict = Field(default_factory=dict)
    families: ModelFamilyRegistry | None = None
    builder: Any = None
    profiles: Any = None
    comfy_client: Any = None
    character_lookup: Any = None
    recipe_store: Any = None

    def refresh_schema(self) -> None:
        family_prop = self.parameters["properties"]["model_family"]
        names = self.families.names() if self.families is not None else []
        if names:
            family_prop["enum"] = names
        else:
            family_prop.pop("enum", None)

    async def _call_optimize(self, kwargs: dict[str, Any]) -> str:
        idea = str(kwargs.get("idea") or kwargs.get("prompt") or "").strip()
        if not idea:
            return "优化失败：mode=optimize 时必须填写 idea（要优化的画面想法或草稿）。"
        style = str(kwargs.get("style") or "auto").strip().lower()
        if style not in {"auto", "danbooru", "natural"}:
            return "优化失败：style 仅支持 auto、danbooru 或 natural。"
        language = str(kwargs.get("language") or "auto").strip().lower()
        if language not in {"auto", "en", "zh"}:
            language = "auto"
        model_family = str(kwargs.get("model_family") or "").strip()
        trigger_words = str(kwargs.get("trigger_words") or "").strip()
        artist_hint = str(kwargs.get("artist_hint") or "").strip()
        aspect_hint = str(kwargs.get("aspect_hint") or "").strip()
        focus = str(kwargs.get("focus") or "").strip()
        use_rag = _as_bool(kwargs.get("use_rag", self.use_rag), default=self.use_rag)

        client = self.optimizer_client if (self.optimizer_client and self.optimizer_client.is_configured()) else self.vision
        try:
            result = await optimize_prompt(
                idea=idea,
                model_family=model_family,
                style=style,
                language=language,
                trigger_words=trigger_words,
                artist_hint=artist_hint,
                aspect_hint=aspect_hint,
                focus=focus,
                loras=kwargs.get("loras"),
                recipe=str(kwargs.get("recipe") or "").strip(),
                recipe_store=self.recipe_store,
                use_rag=use_rag,
                auto_sync_kb=self.auto_sync_db,
                families=self.families,
                builder=self.builder,
                profiles=self.profiles,
                comfy_client=self.comfy_client,
                character_lookup=self.character_lookup,
                client=client,
                kb=self.prompt_kb,
                system_prompt_override=self.optimizer_system_prompt,
            )
        except ValueError as exc:
            return f"优化失败：{exc}"
        except Exception as exc:
            return f"优化失败：{exc}"
        return format_optimize_prompt_result(result)

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> str:
        mode = str(kwargs.get("mode") or "auto").strip().lower()
        if mode not in {"auto", "optimize", "reverse", "critique"}:
            return "调用失败：mode 仅支持 auto、optimize、reverse 或 critique。"

        has_idea = bool(str(kwargs.get("idea") or kwargs.get("prompt") or "").strip())
        if mode == "optimize" or (mode == "auto" and has_idea):
            return await self._call_optimize(kwargs)

        paths, source_error = await _resolve_source_images(
            context,
            kwargs,
            output_dir=self.output_dir,
            shared=self.shared,
            max_inputs=1,
        )
        if source_error or not paths:
            return f"反推失败：{source_error or '没有可用的来源图片。'}"

        source_path = paths[0]
        try:
            if source_path.stat().st_size > MAX_SOURCE_BYTES:
                return "反推失败：单张来源图片不能超过 25 MiB。"
            image_bytes = await asyncio.to_thread(source_path.read_bytes)
        except OSError as exc:
            return f"反推失败：读取来源图片失败（{exc}）。"

        style = str(kwargs.get("style") or "auto").strip().lower()
        if mode == "critique":
            style = "critique"
            read_metadata = False
        else:
            if style not in {"auto", "danbooru", "natural", "critique"}:
                return "反推失败：style 仅支持 auto、danbooru、natural 或 critique。"
            read_metadata = _as_bool(kwargs.get("read_metadata", True), default=True)
        model_family = str(kwargs.get("model_family") or "").strip()
        focus = str(kwargs.get("focus") or "").strip()

        try:
            result = await reverse_prompt(
                image_path=source_path,
                image_bytes=image_bytes,
                style=style,
                model_family=model_family,
                focus=focus,
                read_metadata=read_metadata,
                families=self.families,
                vision=self.vision,
            )
        except ValueError as exc:
            return f"反推失败：{exc}"
        except Exception as exc:
            return f"反推失败：{exc}"

        return format_reverse_prompt_result(result)
