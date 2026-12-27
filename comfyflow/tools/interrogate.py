"""提示词副代理工具（comfyui_prompt）：提示词优化、图片反推与成图视觉审图复盘。"""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from typing import Any

from astrbot.api import FunctionTool
from pydantic import ConfigDict, Field
from pydantic.dataclasses import dataclass

from ..clients.vision import VisionInterrogateClient
from ..resources.prompt_db import PromptKnowledgeBase
from ..resources.prompt_service import PromptService
from ..workflows.registry import ModelFamilyRegistry
from .common import AstrAgentContext, ContextWrapper, _resolve_source_images
from .formatters import ErrorCode, err, ok_item

MAX_SOURCE_BYTES = 25 * 1024 * 1024

_PROMPT_DESC = (
    "提示词副代理：mode=optimize 扩写润色简短创意（融合目标家族语法与二次元词库 RAG，返回结构化 prompt 供审阅后再调用 comfyui_draw）；"
    "mode=reverse 反推图片提示词（优先零成本直读 PNG/WebP/JPEG 元数据，未命中时走云端 VLM）；"
    "mode=critique 视觉审图诊断构图/光影/画风瑕疵并给出改图或重绘建议；"
    "mode=auto 填 idea 走优化，否则反推。不直接生图。"
)


async def _download_server_preview(
    client: Any,
    filename: str,
    *,
    subfolder: str = "",
    image_type: str = "output",
) -> bytes | None:
    """Download a compact WebP preview from ComfyUI /view for VLM critique/reverse."""
    if client is None or not hasattr(client, "download_image"):
        return None
    try:
        params = inspect.signature(client.download_image).parameters
        if "preview" in params:
            data = await client.download_image(
                filename,
                subfolder=subfolder,
                preview="webp;75",
                image_type=image_type,
            )
            if data:
                return data
    except (TypeError, ValueError):
        pass
    return await client.download_image(filename, subfolder=subfolder, image_type=image_type)


def _optimize_payload(result: dict[str, Any]) -> dict[str, Any]:
    rag = result.get("rag_refs") or {}
    injected = result.get("injected") or {}
    payload: dict[str, Any] = {
        "engine": result.get("engine") or "anima",
        "backend": result.get("backend") or "llm",
        "positive": result.get("positive") or "",
    }
    for key, out_key in (
        ("trigger", "trigger_words"),
        ("artist", "artist"),
        ("negative", "negative"),
        ("size", "size"),
    ):
        if result.get(key):
            payload[out_key] = result[key]
    suggested = result.get("suggested_loras") or []
    if suggested:
        payload["suggested_loras"] = [
            {
                k: v
                for k, v in item.items()
                if k in {"name", "strength", "triggers"} and v not in (None, "", [])
            }
            for item in suggested[:3]
            if isinstance(item, dict) and item.get("name")
        ]
    ctx: dict[str, Any] = {}
    for key in ("guide", "recipe", "workflow", "base_model", "loras", "characters", "rag_status"):
        if injected.get(key):
            ctx[key] = injected[key]
    lex_n = len(rag.get("lexicon") or [])
    tag_n = len(rag.get("tags") or [])
    if lex_n or tag_n:
        ctx["rag_hits"] = {"lexicon": lex_n, "tags": tag_n}
    if ctx:
        payload["context_injected"] = ctx
    return payload


def _reverse_payload(result: dict[str, Any], *, mode: str) -> dict[str, Any]:
    source = result.get("source") or "vlm"
    payload: dict[str, Any] = {
        "mode": mode,
        "source": source,
        "prompt": str(result.get("prompt") or "").strip(),
    }
    if source == "metadata":
        if result.get("format"):
            payload["format"] = result["format"]
        if result.get("negative_prompt"):
            payload["negative_prompt"] = result["negative_prompt"]
        params = result.get("params") or {}
        if isinstance(params, dict) and params:
            compact_params = {
                k: v
                for k, v in params.items()
                if v not in (None, "", [])
                and k in {
                    "model", "Model", "loras", "steps", "Steps", "cfg", "CFG scale",
                    "sampler_name", "Sampler", "scheduler", "seed", "Seed", "Size",
                }
            }
            if compact_params:
                payload["params"] = compact_params
    else:
        payload["style"] = result.get("style") or "auto"
        payload["backend"] = result.get("backend") or "vlm"
    return payload


@dataclass(config=ConfigDict(arbitrary_types_allowed=True))
class ComfyuiPromptTool(FunctionTool[AstrAgentContext]):
    """融合提示词优化子代理（文生图扩写润色）、图片反推与视觉审图复盘。"""

    name: str = "comfyui_prompt"
    description: str = _PROMPT_DESC
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["auto", "optimize", "reverse", "critique"],
                    "description": "optimize=扩写优化创意；reverse=反推图片提示词；critique=视觉审图诊断瑕疵；auto=填 idea 走优化，否则反推。",
                },
                "idea": {
                    "type": "string",
                    "description": "优化模式必填：原始画面想法或草稿（可附已核实角色外观与约束）。",
                },
                "model_family": {
                    "type": "string",
                    "description": "目标生图家族，自动匹配家族提示词语法与审美规则。",
                },
                "style": {
                    "type": "string",
                    "enum": ["auto", "danbooru", "natural"],
                    "description": "输出提示词风格（auto=跟随家族，danbooru=标签串，natural=自然语言）。",
                },
                "language": {
                    "type": "string",
                    "enum": ["auto", "en", "zh"],
                    "description": "自然语言语种（auto 跟随家族，qwen 默认中文）。",
                },
                "trigger_words": {
                    "type": "string",
                    "description": "优化模式：已选 LoRA 触发词（逗号分隔）。",
                },
                "loras": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "优化模式（可选）：拟挂载的 LoRA 文件名数组，用于注入触发词与用法建议。",
                },
                "recipe": {
                    "type": "string",
                    "description": "优化模式（可选）：准备配合 comfyui_draw(recipe=...) 使用的已保存配方名，自动注入配方底味上下文。",
                },
                "artist_hint": {
                    "type": "string",
                    "description": "优化模式：仅用户明确要换画师时填；省略保留默认底味。",
                },
                "aspect_hint": {
                    "type": "string",
                    "description": "优化模式：画幅/景别倾向（如 竖图全身、16:9）。",
                },
                "use_rag": {
                    "type": "boolean",
                    "description": "优化模式：是否启用二次元词库 RAG，默认 true。",
                },
                "focus": {
                    "type": "string",
                    "description": "聚焦要求（优化写额外约束；审图可写「检查构图、光影、手部与画风一致性」）。",
                },
                "read_metadata": {
                    "type": "boolean",
                    "description": "反推模式：是否优先零成本直读内嵌元数据（默认 true）；视觉复盘传 false。",
                },
                "image_path": {
                    "type": "string",
                    "description": "反推/审图模式：本地图片路径（当前消息附图或复盘上次成图时省略）。",
                },
                "image_index": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "反推/审图模式：多张附图时选第几张（从 1 开始的整数）。",
                },
                "filename": {
                    "type": "string",
                    "description": "可选：ComfyUI 服务端 output 图片文件名（自动以 preview=webp;75 轻量拉取用于视觉审图/反推）。",
                },
                "subfolder": {
                    "type": "string",
                    "description": "配合 filename 使用的 ComfyUI 服务端图片子目录（默认空）。",
                },
            },
        }
    )
    vision: Any = None
    optimizer_client: Any = None
    prompt_kb: Any = None
    use_rag: bool = True
    auto_sync_db: bool = False
    optimizer_system_prompt: str = ""
    output_dir: Path | None = None
    shared: dict = Field(default_factory=dict)
    families: Any = None
    builder: Any = None
    profiles: Any = None
    comfy_client: Any = None
    character_lookup: Any = None
    recipe_store: Any = None

    prompt_service: Any = None

    def __post_init__(self) -> None:
        if self.prompt_service is None:
            self.prompt_service = PromptService(
                vision=self.vision,
                optimizer=self.optimizer_client,
                kb=self.prompt_kb,
                use_rag=self.use_rag,
                auto_sync_db=self.auto_sync_db,
                system_prompt=self.optimizer_system_prompt,
                families=self.families,
                builder=self.builder,
                profiles=self.profiles,
                comfy_client=self.comfy_client,
                character_lookup=self.character_lookup,
                recipe_store=self.recipe_store,
            )

    def refresh_schema(self) -> None:
        family_prop = self.parameters["properties"]["model_family"]
        families = self.prompt_service.families if self.prompt_service else self.families
        names = families.names() if families is not None else []
        if names:
            family_prop["enum"] = names
        else:
            family_prop.pop("enum", None)

    async def _call_optimize(self, kwargs: dict[str, Any]) -> str:
        assert self.prompt_service is not None
        try:
            result = await self.prompt_service.optimize(kwargs)
        except ValueError as exc:
            return err(ErrorCode.INVALID_ARGUMENT, str(exc))
        except Exception as exc:
            return err(
                ErrorCode.INTERNAL_ERROR,
                f"提示词优化失败：{exc}",
                recovery=["可直接自行按目标家族语法编写 prompt 并调用 comfyui_draw。"],
            )
        return ok_item(
            "prompt_optimize",
            _optimize_payload(result),
            hint="请先审阅 positive/trigger_words/artist 是否符合用户原意与画风偏好；确认或微调后再传入 comfyui_draw。",
        )

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> str:
        mode = str(kwargs.get("mode") or "auto").strip().lower()
        if mode not in {"auto", "optimize", "reverse", "critique"}:
            return err(
                ErrorCode.INVALID_ARGUMENT,
                "mode 仅支持 auto、optimize、reverse 或 critique。",
                candidates=["auto", "optimize", "reverse", "critique"],
            )

        has_idea = bool(str(kwargs.get("idea") or kwargs.get("prompt") or "").strip())
        if mode == "optimize" or (mode == "auto" and has_idea):
            return await self._call_optimize(kwargs)

        effective_mode = "critique" if mode == "critique" else "reverse"
        server_filename = str(kwargs.get("filename") or "").strip()
        source_path: Path | str
        image_bytes: bytes

        if server_filename:
            comfy_client = self.comfy_client or (self.prompt_service.comfy_client if self.prompt_service else None)
            downloaded = await _download_server_preview(
                comfy_client,
                server_filename,
                subfolder=str(kwargs.get("subfolder") or "").strip(),
            )
            if not downloaded:
                return err(
                    ErrorCode.SOURCE_IMAGE_MISSING,
                    f"无法从 ComfyUI 服务端下载图片「{server_filename}」。",
                    recovery=["确认文件名正确（可用 comfyui_job(action='history') 查看），或改传本地 image_path。"],
                )
            source_path = server_filename
            image_bytes = downloaded
        else:
            paths, source_error = await _resolve_source_images(
                context,
                kwargs,
                output_dir=self.output_dir,
                shared=self.shared,
                max_inputs=1,
            )
            if source_error or not paths:
                return err(
                    ErrorCode.SOURCE_IMAGE_MISSING,
                    source_error or "没有可用的来源图片。",
                    recovery=["请附上图片、引用含图消息，或在生图后直接调用 mode='critique' 复盘上次成图。"],
                )
            source_path = paths[0]
            try:
                if source_path.stat().st_size > MAX_SOURCE_BYTES:
                    return err(ErrorCode.IMAGE_TOO_LARGE, "单张来源图片不能超过 25 MiB。")
                image_bytes = await asyncio.to_thread(source_path.read_bytes)
            except OSError as exc:
                return err(ErrorCode.SOURCE_IMAGE_MISSING, f"读取来源图片失败（{exc}）。")

        assert self.prompt_service is not None
        try:
            result = await self.prompt_service.reverse(kwargs, source_path, image_bytes)
        except Exception as exc:
            return err(ErrorCode.INTERNAL_ERROR, f"图片分析失败：{exc}")

        hint = (
            "结合以上视觉诊断决定用 comfyui_edit 局部修正，或调整 prompt 后用 comfyui_draw 重绘。"
            if effective_mode == "critique"
            else "若需核对画面中的角色/画师规范词或本地 LoRA，可继续调用 comfyui_tags / comfyui_assets。"
        )
        return ok_item(f"prompt_{effective_mode}", _reverse_payload(result, mode=effective_mode), hint=hint)


# Backward-compatibility class alias
ComfyuiReversePromptTool = ComfyuiPromptTool
