"""来源图片解析、可选蒙版上传与工作流编辑生成（comfyui_edit）。"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import random
from pathlib import Path
from typing import Any

from astrbot.api import FunctionTool, logger
from astrbot.api.event import AstrMessageEvent, MessageChain
from pydantic import ConfigDict, Field
from pydantic.dataclasses import dataclass

from ..arguments import as_bool
from ..clients.comfyui import ComfyUIClient, image_dimensions, image_media_type
from ..services.generation_service import (
    download_and_save_outputs,
    map_error_to_envelope,
    preflight_validate_workflow,
    record_generation_history,
)
from ..storage.recipes import RecipeStore
from ..workflows.builder import WorkflowBuilder
from ..workflows.registry import EditWorkflowRegistry, ModelFamilyRegistry, WorkflowProfileStore
from ..workflows.slots import apply_slots, detect_slots, source_image_slots
from .common import (
    AstrAgentContext,
    ContextWrapper,
    _custom_edit_canvas_dimensions,
    _edit_canvas_dimensions,
    _message_images,
    _number,
    _remember_image_path,
    _remember_prompt_id,
    _resolve_allowed_image_paths,
    _resolve_source_images,
    _wait_outputs,
    enqueue_generation_structured,
    wakeup_guard_envelope,
)
from .formatters import ErrorCode, err, ok_action

_EDIT_SUBFOLDER = "kuyo_comfyflow"

_EDIT_DESC = (
    "基于已有图片执行编辑/换装/局部重绘并自动发图（新画图用 comfyui_draw）。"
    "自动按顺序使用当前或引用消息中的附图，无附图时复用本会话上次生成图；附图多于工作流输入口时用 image_index/image_indices 选择；局部重绘可附 mask_path/mask_index。"
    "局部改动默认保持原图宽高；按比例缩放填 resolution，新画布填 width/height（两者互斥）。"
    "提交即返回排队 JSON 回执，完成后自动发图并通知，勿轮询或复述内部编号。"
)

_QUEUED_NEXT_STEPS = [
    "按当前人格结合编辑要求简短接话，不要照读回执或复述内部编号。",
    "后台完成后会自动发送编辑结果并触发通知，不要轮询或重复提交。",
]


async def _upload_with_subfolder(
    client: Any,
    filename: str,
    content: bytes,
    *,
    subfolder: str = _EDIT_SUBFOLDER,
) -> tuple[str | None, str | None]:
    """Call ``client.upload_image`` with subfolder isolation while keeping legacy/mock compat."""
    try:
        params = inspect.signature(client.upload_image).parameters
        if "subfolder" in params:
            return await client.upload_image(filename, content, subfolder=subfolder)
    except (TypeError, ValueError):
        pass
    return await client.upload_image(filename, content)


def _ref_to_original_dict(ref: str, *, default_subfolder: str = _EDIT_SUBFOLDER) -> dict[str, Any]:
    norm = str(ref or "").replace("\\", "/").strip()
    if "/" in norm:
        sub, name = norm.rsplit("/", 1)
    else:
        sub, name = default_subfolder, norm
    return {"filename": name, "subfolder": sub, "type": "input"}


@dataclass(config=ConfigDict(arbitrary_types_allowed=True))
class ComfyuiEditTool(FunctionTool[AstrAgentContext]):
    """Upload attached/cached images (+ optional mask) and run an independent edit workflow."""

    name: str = "comfyui_edit"
    description: str = _EDIT_DESC
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "edit_workflow": {
                    "type": "string",
                    "description": "独立的编辑工作流路由名（与生图模型家族无关）；只有一个路由时可省略。",
                },
                "prompt": {
                    "type": "string",
                    "description": "对来源图片的修改要求（必填）。写清改动内容、新元素与原图光源/色调/材质的融合方式，以及必须保持不变的主体身份与构图。",
                },
                "resolution": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 8192,
                    "description": "按来源图比例缩放的最长边像素数（0 表示保持原始宽高）；与 width/height 互斥。",
                },
                "custom_size": {
                    "type": "boolean",
                    "description": "新画布或抠出素材时开启；工作流已映射 custom_size 开关时生效，填 width/height 会自动开启。",
                },
                "width": {
                    "type": "integer",
                    "minimum": 64,
                    "maximum": 8192,
                    "description": "自定义画布宽度（64-8192 整数，需有 size 槽位）；仅填一边时按参考图比例算另一边，与 resolution 互斥。",
                },
                "height": {
                    "type": "integer",
                    "minimum": 64,
                    "maximum": 8192,
                    "description": "自定义画布高度（64-8192 整数，需有 size 槽位）；仅填一边时按参考图比例算另一边，与 resolution 互斥。",
                },
                "image_path": {
                    "type": "string",
                    "description": "可选单张本地图路径（支持本插件输出目录或 AstrBot data/temp）；当前消息已附图时省略。",
                },
                "image_index": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "单图编辑或只选一张图时，选择消息中第几张图（从 1 开始）。",
                },
                "image_indices": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 1},
                    "description": "多图编辑按输入顺序选择消息图片的 1-based 序号数组，如 [1,2]；省略按顺序取附件。",
                },
                "image_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "多图编辑使用本插件回执路径或 AstrBot data/temp 路径数组，数量不超过工作流输入口。",
                },
                "mask_path": {
                    "type": "string",
                    "description": "可选局部重绘蒙版图片路径（RGBA/PNG，与主来源图合成 alpha 上传 /upload/mask）；与 mask_index 互斥。",
                },
                "mask_index": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "可选：选择消息中第几张附图作为重绘蒙版（从 1 开始）；与 mask_path 互斥。",
                },
                "negative": {
                    "type": "string",
                    "description": "可选增量负向排除词（仅工作流映射 negative 槽位时生效）。",
                },
                "denoise": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 1,
                    "description": "可选重绘/编辑幅度（0.05-1.0；仅工作流映射采样器时生效）。",
                },
                "seed": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "可选复现种子（非负整数）；省略随机。",
                },
                "priority": {
                    "type": "boolean",
                    "description": "是否插队到 ComfyUI 队列最前（front=true）；默认 false。",
                },
            },
            "required": ["prompt"],
        }
    )
    client: Any = None
    builder: Any = None
    store: Any = None
    output_dir: Path | None = None
    shared: dict = Field(default_factory=dict)
    families: Any = None
    edit_workflows: Any = None
    profiles: Any = None
    # Pinned Wave 2 optional aliases
    recipe_store: Any = None
    config: dict | None = None
    image_cache: Any = None
    queue: Any = None
    workflow_registry: Any = None

    def __post_init__(self) -> None:
        if self.store is None and self.recipe_store is not None:
            self.store = self.recipe_store
        elif self.recipe_store is None and self.store is not None:
            self.recipe_store = self.store
        if self.families is None and self.workflow_registry is not None:
            self.families = self.workflow_registry
        if self.queue is not None and "generation_queue" not in self.shared:
            self.shared["generation_queue"] = self.queue

    def refresh_schema(self) -> None:
        names = (
            self.edit_workflows.names()
            if self.edit_workflows is not None
            else (self.families.editable_names() if self.families else [])
        )
        prop = self.parameters["properties"]["edit_workflow"]
        if names:
            prop["enum"] = names
            self.parameters["required"] = ["prompt"] + (["edit_workflow"] if len(names) > 1 else [])
            descriptions = []
            if self.edit_workflows is not None:
                descriptions = [
                    f"{row['name']}：{row['description']}"
                    for row in self.edit_workflows.list()
                    if row.get("workflow") and row.get("description")
                ]
            suffix = " 路由说明：" + "；".join(descriptions) if descriptions else ""
            self.description = _EDIT_DESC + " 可用编辑路由：" + "、".join(names) + "。" + suffix
        else:
            prop.pop("enum", None)
            self.parameters["required"] = ["prompt"]
            self.description = _EDIT_DESC + " 当前尚未配置编辑工作流。"

    async def _source_paths(
        self,
        context: ContextWrapper[AstrAgentContext],
        kwargs: dict,
        *,
        max_inputs: int,
    ) -> tuple[list[Path] | None, str | None]:
        return await _resolve_source_images(
            context,
            kwargs,
            output_dir=self.output_dir,
            shared=self.shared,
            max_inputs=max_inputs,
        )

    async def _resolve_mask_path(
        self,
        context: ContextWrapper[AstrAgentContext],
        kwargs: dict[str, Any],
    ) -> tuple[Path | None, str | None]:
        mask_path_raw = str(kwargs.get("mask_path") or "").strip()
        mask_index_raw = kwargs.get("mask_index")
        if mask_path_raw and mask_index_raw not in (None, ""):
            return None, "mask_path 与 mask_index 只能选一个。"
        if mask_path_raw:
            paths, error = _resolve_allowed_image_paths([mask_path_raw], self.output_dir, max_inputs=1)
            if error or not paths:
                return None, error or "无法读取蒙版图片路径。"
            return paths[0], None
        if mask_index_raw not in (None, ""):
            try:
                idx = int(_number(mask_index_raw, "mask_index", integer=True, minimum=1))
            except ValueError as exc:
                return None, str(exc)
            images = _message_images(context)
            if not images or idx > len(images):
                return None, f"mask_index={idx} 超出范围（当前消息共 {len(images)} 张附图）。"
            try:
                return Path(await images[idx - 1].convert_to_file_path()).resolve(strict=True), None
            except Exception as exc:
                return None, f"无法读取第 {idx} 张蒙版附图（{exc}）。"
        return None, None

    async def _submit_direct(self, wf: dict[str, Any], *, front: bool = False) -> dict[str, Any]:
        assert self.client is not None
        cls = type(self.client)
        overrode_detail_only = (
            (
                isinstance(self.client, ComfyUIClient)
                and cls.submit_prompt_detail is not ComfyUIClient.submit_prompt_detail
                and cls.submit_prompt_detailed is ComfyUIClient.submit_prompt_detailed
            )
            or (
                "submit_prompt_detail" in vars(self.client)
                and "submit_prompt_detailed" not in vars(self.client)
            )
        )
        detailed_fn = getattr(self.client, "submit_prompt_detailed", None)
        if not overrode_detail_only and callable(detailed_fn):
            return await detailed_fn(wf, front=front)
        kwargs: dict[str, Any] = {}
        try:
            params = inspect.signature(self.client.submit_prompt_detail).parameters
            if "front" in params:
                kwargs["front"] = front
        except (TypeError, ValueError):
            pass
        pid, submit_err = await self.client.submit_prompt_detail(wf, **kwargs)
        return {
            "ok": bool(pid and not submit_err),
            "prompt_id": pid,
            "error": submit_err or (None if pid else "无法连接 ComfyUI。"),
            "error_code": "COMFYUI_UNREACHABLE" if not pid and not submit_err else None,
            "node_errors": [],
        }

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> str:
        if guard := wakeup_guard_envelope(context):
            return guard
        prompt = str(kwargs.get("prompt") or "").strip()
        if not prompt:
            return err(ErrorCode.INVALID_ARGUMENT, "编辑失败：prompt 不能为空。")
        if not all((self.client, self.builder, self.store, self.output_dir)):
            return err(ErrorCode.INTERNAL_ERROR, "编辑失败：插件未初始化完成。")

        workflows = self.edit_workflows
        if workflows is None:
            legacy = [
                {"name": row.get("name"), "workflow": row.get("edit_workflow")}
                for row in (self.families.list() if self.families else [])
                if row.get("edit_workflow")
            ]
            workflows = EditWorkflowRegistry(raw=legacy)

        route_name = str(kwargs.get("edit_workflow") or kwargs.get("model_family") or "").strip()
        if not route_name:
            available = workflows.names()
            if len(available) == 1:
                route_name = available[0]
            elif len(available) > 1:
                return err(
                    ErrorCode.INVALID_ARGUMENT,
                    "请从可用 edit_workflow 中选择一个编辑路由。",
                    candidates=available,
                )
        edit_route = workflows.get(route_name)
        if edit_route is None or not edit_route.workflow:
            available = workflows.names()
            return err(
                ErrorCode.NOT_FOUND,
                f"编辑路由「{route_name or '(未指定)'}」不可用。",
                candidates=available,
                recovery=(
                    ["从 candidates 中选择一个有效的 edit_workflow。"]
                    if available
                    else ["请在插件配置或 Workflow Studio 中绑定编辑工作流。"]
                ),
            )
        try:
            wf = self.builder.load_template(edit_route.workflow)
        except (FileNotFoundError, ValueError) as exc:
            return err(ErrorCode.NOT_FOUND, f"加载编辑工作流失败：{exc}")

        profile = (
            self.profiles.effective(edit_route.workflow, wf)
            if self.profiles
            else {"slots": detect_slots(wf), "drop_nodes": []}
        )
        slots = profile.get("slots") or {}
        try:
            source_specs = source_image_slots(wf, slots)
        except ValueError as exc:
            return err(ErrorCode.SLOT_UNMAPPED, f"编辑工作流槽位映射无效：{exc}")
        if not source_specs:
            return err(
                ErrorCode.SLOT_UNMAPPED,
                f"工作流「{edit_route.workflow}」缺少有效的来源图片 LoadImage 槽位映射。",
            )
        if not slots.get("prompt"):
            return err(
                ErrorCode.SLOT_UNMAPPED,
                f"工作流「{edit_route.workflow}」缺少提示词槽位映射。",
            )

        size_node = wf.get(str((slots.get("size") or {}).get("node") or ""))
        size_inputs = (size_node or {}).get("inputs") or {}
        size_has_dimensions = (
            isinstance(size_node, dict) and "width" in size_inputs and "height" in size_inputs
        )

        resolution = kwargs.get("resolution")
        resolution_provided = resolution not in (None, "")
        if resolution_provided:
            try:
                resolution = _number(resolution, "resolution", integer=True, minimum=0, maximum=8192)
            except ValueError as exc:
                return err(ErrorCode.INVALID_ARGUMENT, str(exc))

        width, height = kwargs.get("width"), kwargs.get("height")
        width_provided = width not in (None, "")
        height_provided = height not in (None, "")
        width = width if width_provided else None
        height = height if height_provided else None
        if width_provided:
            try:
                width = _number(width, "width", integer=True, minimum=64, maximum=8192)
            except ValueError as exc:
                return err(ErrorCode.INVALID_ARGUMENT, str(exc))
        if height_provided:
            try:
                height = _number(height, "height", integer=True, minimum=64, maximum=8192)
            except ValueError as exc:
                return err(ErrorCode.INVALID_ARGUMENT, str(exc))

        dimensions_provided = width_provided or height_provided
        if resolution_provided and dimensions_provided:
            return err(
                ErrorCode.MUTUALLY_EXCLUSIVE_ARGS,
                "resolution 与 width/height 互斥，请只传一种画布设置方式。",
                recovery=["按原图比例缩放只传 resolution；指定新画布尺寸只传 width/height。"],
            )
        if resolution_provided and not slots.get("resolution") and not size_has_dimensions:
            return err(
                ErrorCode.SLOT_UNMAPPED,
                "此工作流尚未映射 resolution 输入或画面大小节点。",
                recovery=["省略 resolution 沿用默认输出尺寸。"],
            )
        if dimensions_provided and not size_has_dimensions:
            return err(
                ErrorCode.SLOT_UNMAPPED,
                "此工作流尚未映射画面大小节点，无法写入 width/height。",
                recovery=["改用 resolution 或省略尺寸参数。"],
            )
        custom_size = kwargs.get("custom_size")
        if custom_size is not None:
            if not isinstance(custom_size, bool):
                return err(ErrorCode.INVALID_ARGUMENT, "custom_size 必须是布尔值。")
            if custom_size and not slots.get("custom_size"):
                return err(
                    ErrorCode.SLOT_UNMAPPED,
                    "此工作流尚未映射 custom_size 开关；如需指定画布尺寸请传 width/height。",
                )
        if dimensions_provided and custom_size is False:
            return err(
                ErrorCode.MUTUALLY_EXCLUSIVE_ARGS,
                "填写 width/height 时请开启 custom_size 或省略该开关。",
            )

        mask_path, mask_err = await self._resolve_mask_path(context, kwargs)
        if mask_err:
            return err(ErrorCode.INVALID_ARGUMENT, mask_err)

        source_paths, source_error = await self._source_paths(
            context, kwargs, max_inputs=len(source_specs)
        )
        if source_error or not source_paths:
            return err(
                ErrorCode.SOURCE_IMAGE_MISSING,
                source_error or "没有可用的来源图片。",
                recovery=["请让用户附带图片、引用含图消息，或先生成一张图后再编辑。"],
            )

        max_upload = 25 * 1024 * 1024
        caps = getattr(self.client, "capabilities", None)
        if caps is not None and isinstance(getattr(caps, "max_upload_size", None), int):
            max_upload = max(1024 * 1024, caps.max_upload_size)

        contents: list[bytes] = []
        for source_path in source_paths:
            try:
                if source_path.stat().st_size > max_upload:
                    return err(
                        ErrorCode.IMAGE_TOO_LARGE,
                        f"单张来源图片超过限制（上限 {max_upload // (1024 * 1024)} MiB）。",
                    )
                contents.append(await asyncio.to_thread(source_path.read_bytes))
            except OSError as exc:
                return err(ErrorCode.SOURCE_IMAGE_MISSING, f"读取来源图片失败（{exc}）。")

        suffixes = {
            "image/png": ".png",
            "image/jpeg": ".jpg",
            "image/webp": ".webp",
            "image/gif": ".gif",
        }
        uploads: list[str] = []
        for content in contents:
            suffix = suffixes.get(image_media_type(content))
            if not suffix:
                return err(
                    ErrorCode.INVALID_ARGUMENT,
                    "来源文件需为 PNG、JPEG、WebP 或 GIF 图片。",
                )
            uploads.append(f"astrbot_edit_{hashlib.sha256(content).hexdigest()}{suffix}")

        effective_resolution = resolution if resolution_provided else 0
        canvas_dimensions = None
        needs_canvas = (
            dimensions_provided
            or (resolution_provided and (custom_size is True or not slots.get("resolution")))
            or not (slots.get("resolution") or slots.get("custom_size"))
        )
        if size_has_dimensions and needs_canvas:
            source_dimensions = image_dimensions(contents[0])
            if dimensions_provided:
                try:
                    canvas_dimensions = _custom_edit_canvas_dimensions(source_dimensions, width, height)
                except ValueError as exc:
                    return err(ErrorCode.INVALID_ARGUMENT, str(exc))
            else:
                if source_dimensions is None:
                    return err(
                        ErrorCode.INVALID_ARGUMENT,
                        "无法读取来源图片宽高，不能按参考图比例设置画布。",
                    )
                canvas_dimensions = _edit_canvas_dimensions(*source_dimensions, int(effective_resolution))

        effective_custom_size = custom_size
        if (
            effective_custom_size is None
            and slots.get("custom_size")
            and (dimensions_provided or (resolution_provided and not slots.get("resolution")))
        ):
            effective_custom_size = True

        seed_raw = kwargs.get("seed")
        if seed_raw not in (None, ""):
            try:
                seed: int | None = int(_number(seed_raw, "seed", integer=True, minimum=0))
            except ValueError as exc:
                return err(ErrorCode.INVALID_ARGUMENT, str(exc))
        else:
            seed = random.randint(0, 2**31 - 1) if (slots.get("sampler") or slots.get("sampler_2")) else None

        apply_values: dict[str, Any] = {"prompt": prompt, "seed": seed}
        if slots.get("negative") and kwargs.get("negative") not in (None, ""):
            apply_values["negative"] = str(kwargs["negative"])
        if slots.get("sampler") or slots.get("sampler_2"):
            for opt_key in ("denoise", "steps", "cfg"):
                if kwargs.get(opt_key) not in (None, ""):
                    apply_values[opt_key] = kwargs[opt_key]
        if slots.get("source_images"):
            apply_values["source_images"] = uploads
        else:
            apply_values["source_image"] = uploads[0]
        if slots.get("resolution") and resolution_provided:
            apply_values["resolution"] = effective_resolution
        if canvas_dimensions is not None:
            apply_values["width"], apply_values["height"] = canvas_dimensions
        if slots.get("custom_size"):
            apply_values["custom_size"] = (
                effective_custom_size if effective_custom_size is not None else False
            )

        try:
            apply_slots(wf, slots, apply_values, drop_nodes=profile.get("drop_nodes") or [])
        except (TypeError, ValueError) as exc:
            return err(ErrorCode.SLOT_UNMAPPED, f"工作流节点映射无效（{exc}）。")

        upload_results = await asyncio.gather(
            *(
                _upload_with_subfolder(self.client, filename, content)
                for filename, content in zip(uploads, contents)
            )
        )
        for index, (upload_name, upload_error) in enumerate(upload_results):
            if upload_error or not upload_name:
                return err(
                    ErrorCode.COMFYUI_UNREACHABLE,
                    f"上传第 {index + 1} 张来源图片失败（{upload_error or 'ComfyUI 未返回文件名'}）。",
                    recovery=["检查 ComfyUI 服务连通性后重试。"],
                )
            uploads[index] = upload_name

        # Optional mask upload merged onto the primary source image via /upload/mask
        if mask_path is not None:
            upload_mask_fn = getattr(self.client, "upload_mask", None)
            if not callable(upload_mask_fn):
                return err(
                    ErrorCode.INTERNAL_ERROR,
                    "当前 ComfyUI 客户端不支持 /upload/mask 蒙版上传。",
                )
            try:
                if mask_path.stat().st_size > max_upload:
                    return err(ErrorCode.IMAGE_TOO_LARGE, "蒙版图片超过大小限制。")
                mask_bytes = await asyncio.to_thread(mask_path.read_bytes)
            except OSError as exc:
                return err(ErrorCode.SOURCE_IMAGE_MISSING, f"读取蒙版图片失败（{exc}）。")
            mask_name = f"astrbot_mask_{hashlib.sha256(mask_bytes).hexdigest()}.png"
            masked_ref, mask_upload_err = await upload_mask_fn(
                mask_name,
                mask_bytes,
                _ref_to_original_dict(uploads[0]),
                subfolder=_EDIT_SUBFOLDER,
            )
            if mask_upload_err or not masked_ref:
                return err(
                    ErrorCode.COMFYUI_UNREACHABLE,
                    f"上传蒙版失败（{mask_upload_err or 'ComfyUI 未返回文件名'}）。",
                )
            uploads[0] = masked_ref

        if slots.get("source_images"):
            apply_slots(wf, slots, {"source_images": uploads})
        else:
            apply_slots(wf, slots, {"source_image": uploads[0]})

        preflight_err = await preflight_validate_workflow(wf, self.client)
        if preflight_err is not None:
            return map_error_to_envelope(preflight_err)

        priority = as_bool(kwargs.get("priority"), default=False)
        resolved_summary: dict[str, Any] = {
            "edit_workflow": edit_route.name,
            "sources": len(uploads),
            "mask_applied": mask_path is not None or None,
        }
        if canvas_dimensions is not None:
            resolved_summary["size"] = f"{canvas_dimensions[0]}x{canvas_dimensions[1]}"
        if seed is not None:
            resolved_summary["seed"] = seed

        queued_info, queue_err = await enqueue_generation_structured(
            self.shared,
            context,
            wf,
            {
                "entry": "edit",
                "family": edit_route.name,
                "edit_route": edit_route.name,
                "workflow": edit_route.workflow,
                "prompt": prompt,
                "source_path": str(source_paths[0]),
                "source_paths": [str(path) for path in source_paths],
                "values": apply_values,
            },
            front=priority,
        )
        if queue_err:
            return err(ErrorCode.INTERNAL_ERROR, queue_err)
        if queued_info is not None:
            return ok_action(
                "queued",
                resolved=resolved_summary,
                data={"position": queued_info["position"], "priority": priority or None},
                internal={"task_id": queued_info["task_id"], "do_not_echo": True},
                next_steps=_QUEUED_NEXT_STEPS,
            )

        submit_res = await self._submit_direct(wf, front=priority)
        if not submit_res.get("ok") or not submit_res.get("prompt_id"):
            return map_error_to_envelope(submit_res, default_code=ErrorCode.COMFYUI_UNREACHABLE)
        pid = str(submit_res["prompt_id"])
        _remember_prompt_id(self.shared, context, pid)

        outputs, wait_error = await _wait_outputs(self.client, pid)
        if wait_error:
            return map_error_to_envelope(wait_error, default_code=ErrorCode.INTERNAL_ERROR)
        saved_out, dl_err = await download_and_save_outputs(self.client, self.output_dir, outputs)
        if dl_err or saved_out is None:
            return map_error_to_envelope(dl_err or "编辑完成但下载失败。")
        local_path: Path = saved_out["primary_path"]
        filename: str = saved_out["filename"]
        _remember_image_path(self.shared, context, local_path)

        record_generation_history(
            self.store,
            {
                "prompt_id": pid,
                "entry": "edit",
                "family": edit_route.name,
                "edit_route": edit_route.name,
                "workflow": edit_route.workflow,
                "prompt": prompt,
                "source_path": str(source_paths[0]),
                "source_paths": [str(path) for path in source_paths],
                "filename": filename,
                "local_path": str(local_path),
            },
        )
        try:
            event: AstrMessageEvent = context.context.event
            await event.send(MessageChain().file_image(str(local_path)))
        except Exception as exc:
            logger.error(f"[ComfyUIDirect] 编辑图片发送失败: {exc}")
            return err(
                ErrorCode.INTERNAL_ERROR,
                f"图片已编辑但发送失败（{exc}）。",
                details={"local_path": str(local_path)},
            )
        return ok_action(
            "sent",
            resolved=resolved_summary,
            data={
                "local_path": str(local_path),
                "filename": filename,
                "slots_filled": f"{len(uploads)}/{len(source_specs)}" if len(source_specs) > 1 else None,
            },
            internal={"prompt_id": pid, "do_not_echo": True},
            next_steps=["编辑结果已发送给用户，按当前人格简短回应即可，不要复述内部编号。"],
        )
