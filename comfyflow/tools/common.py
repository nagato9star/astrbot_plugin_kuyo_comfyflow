"""工具共用的参数解析、AstrBot 跨版本类型导出、安全路径校验与会话状态。"""

from __future__ import annotations

import inspect
import math
from pathlib import Path
from typing import Any

from astrbot.api.message_components import Image, Reply

try:  # AstrBot 4.30+ 公开 Agent API
    from astrbot.api.agents import AstrAgentContext, ContextWrapper
except ImportError:  # AstrBot 4.16-4.29 兼容回退
    from astrbot.core.agent.run_context import ContextWrapper
    from astrbot.core.astr_agent_context import AstrAgentContext

from ..clients.comfyui import ComfyUIClient, execution_error_message
from ..generation.receipts import mark_task_reply
from ..resources.catalog import exact_matches
from ..storage.recipes import RecipeStore
from .formatters import ErrorCode, err

MAX_LLM_LIST_ITEMS = 30
MAX_LLM_DETAIL_ITEMS = 8

_ASYNC_GENERATION_HINT = (
    "提交后立即返回排队确认，可以继续聊天；完成后自动发送图片并通知。"
    "按当前人格结合用户要画的内容简短接话，不照读排队回执；无需播报内部编号、轮询或重复提交。"
)


def _number(
    value: Any,
    label: str,
    *,
    integer: bool = False,
    minimum: float | None = None,
    maximum: float | None = None,
) -> int | float:
    """Validate a generation number and return a plain finite int/float."""
    if isinstance(value, bool):
        raise ValueError(f"{label} 必须是数字")
    try:
        number = float(value)
    except (TypeError, ValueError) as e:
        raise ValueError(f"{label} 必须是数字") from e
    if not math.isfinite(number):
        raise ValueError(f"{label} 不能是 NaN 或无穷大")
    if integer and not number.is_integer():
        raise ValueError(f"{label} 必须是整数")
    if minimum is not None and number < minimum:
        raise ValueError(f"{label} 不能小于 {minimum:g}")
    if maximum is not None and number > maximum:
        raise ValueError(f"{label} 不能大于 {maximum:g}")
    return int(number) if integer else number


def _validate_generation_values(values: dict[str, Any]) -> dict[str, Any]:
    """Normalize numeric generation values before workflow mutation."""
    result = dict(values)
    limits = {
        "seed": (True, 0, 2**63 - 1),
        "steps": (True, 1, 1000),
        "cfg": (False, 0, 100),
        "denoise": (False, 0, 1),
        "width": (True, 64, 8192),
        "height": (True, 64, 8192),
        "megapixels": (False, 0.1, 64),
    }
    for key, (integer, minimum, maximum) in limits.items():
        value = result.get(key)
        if value in (None, ""):
            continue
        result[key] = _number(
            value,
            key,
            integer=integer,
            minimum=minimum,
            maximum=maximum,
        )
    return result


def _edit_canvas_dimensions(width: int, height: int, resolution: int) -> tuple[int, int]:
    """Fit the reference image into a square resolution bound, preserving its ratio."""
    if resolution == 0:
        return width, height
    scale = resolution / max(width, height)
    scaled_width = max(8, int(round(width * scale / 8) * 8))
    scaled_height = max(8, int(round(height * scale / 8) * 8))
    return scaled_width, scaled_height


def _custom_edit_canvas_dimensions(
    source_dimensions: tuple[int, int] | None,
    width: int | None,
    height: int | None,
) -> tuple[int, int]:
    """Apply an explicit canvas size; infer one missing side from the reference ratio."""
    if width is None and height is None:
        raise ValueError("请至少指定 width 或 height")
    if width is None or height is None:
        if source_dimensions is None:
            raise ValueError("无法读取来源图片宽高，不能按参考图比例补齐画布尺寸")
        source_width, source_height = source_dimensions
        if width is None:
            width = int(round(height * source_width / source_height / 8) * 8)
        if height is None:
            height = int(round(width * source_height / source_width / 8) * 8)
    width, height = max(8, int(round(width / 8) * 8)), max(8, int(round(height / 8) * 8))
    if not (64 <= width <= 8192 and 64 <= height <= 8192):
        raise ValueError("推算后的画布宽高需在 64 到 8192 之间，请同时指定 width 和 height")
    return width, height


def _event_scope(context: ContextWrapper[AstrAgentContext]) -> str:
    """Return a conversation scope for per-session task state."""
    event = getattr(getattr(context, "context", None), "event", None)
    if event is None:
        return "global"
    umo = getattr(event, "unified_msg_origin", None)
    if umo:
        return str(umo)
    get_session_id = getattr(event, "get_session_id", None)
    if callable(get_session_id):
        try:
            value = get_session_id()
            if value:
                return str(value)
        except Exception:
            pass
    try:
        sender = event.get_sender_id()
        if sender:
            return f"sender:{sender}"
    except Exception:
        pass
    return "global"


def _remember_prompt_id(
    shared: dict, context: ContextWrapper[AstrAgentContext], prompt_id: str
) -> None:
    """Keep the most recent task per conversation (bounded LRU), not one global task."""
    by_scope = shared.setdefault("last_prompt_ids", {})
    scope = _event_scope(context)
    by_scope.pop(scope, None)
    by_scope[scope] = str(prompt_id)
    if len(by_scope) > 256:
        for old_scope in list(by_scope)[:-256]:
            by_scope.pop(old_scope, None)
    mark_task_reply(context, shared)


def _last_prompt_id(shared: dict, context: ContextWrapper[AstrAgentContext]) -> str:
    by_scope = shared.get("last_prompt_ids") or {}
    return str(by_scope.get(_event_scope(context)) or "")


def _remember_image_path(shared: dict, context: ContextWrapper[AstrAgentContext], path: Path) -> None:
    by_scope = shared.setdefault("last_image_paths", {})
    scope = _event_scope(context)
    by_scope.pop(scope, None)
    by_scope[scope] = str(path)
    if len(by_scope) > 256:
        for old_scope in list(by_scope)[:-256]:
            by_scope.pop(old_scope, None)


def _extract_event(event_or_context: Any) -> Any:
    if event_or_context is None:
        return None
    if hasattr(event_or_context, "get_extra"):
        return event_or_context
    return getattr(getattr(event_or_context, "context", None), "event", None)


def is_wakeup_guarded(event_or_context: Any) -> bool:
    """Return True during a background completion wakeup turn where redraw/re-edit must be blocked."""
    event = _extract_event(event_or_context)
    if event is None or not hasattr(event, "get_extra"):
        return False
    meta = event.get_extra("agent_metadata")
    return bool(
        (isinstance(meta, dict) and meta.get("comfyui_completion_task_id"))
        or event.get_extra("comfyui_completion_task_id")
    )


def wakeup_guard_envelope(event_or_context: Any) -> str | None:
    """Return a structured WAKEUP_GUARD error envelope during completion wakeup turns."""
    if not is_wakeup_guarded(event_or_context):
        return None
    return err(
        ErrorCode.WAKEUP_GUARD,
        "图片已由后台交付，本次完成唤醒仅用于向用户自然接话，无需重复生图、改图或轮询。",
        recovery=["直接按当前人格向用户自然回复，不要再调用生图或任务工具。"],
    )


def _completion_wakeup_guard(context: ContextWrapper[AstrAgentContext] | None) -> str | None:
    """Backward-compatible wrapper returning WAKEUP_GUARD envelope when active."""
    return wakeup_guard_envelope(context)


def format_client_error(exc: Any, *, default_code: ErrorCode = ErrorCode.INTERNAL_ERROR) -> str:
    """Convert a ComfyUI client/transport exception or error dict into a standardized JSON envelope."""
    from ..services.generation_service import map_error_to_envelope

    return map_error_to_envelope(exc, default_code=default_code)


async def _enqueue_generation(
    shared: dict,
    context,
    workflow: dict,
    history: dict,
    saved_recipe: dict | None = None,
) -> str | None:
    queue = shared.get("generation_queue")
    if queue is None:
        return None
    try:
        receipt = await queue.enqueue(
            workflow,
            context.context.event,
            history=history,
            saved_recipe=saved_recipe,
        )
        mark_task_reply(context, shared)
        return receipt
    except (OSError, ValueError) as error:
        return f"加入队列失败：{error}"


async def enqueue_generation_structured(
    shared: dict,
    context,
    workflow: dict,
    history: dict,
    saved_recipe: dict | None = None,
    *,
    front: bool = False,
    partial_execution_targets: list[str] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Enqueue into GenerationQueue and return structured receipt metadata (or None if no queue)."""
    queue = shared.get("generation_queue")
    if queue is None:
        return None, None
    enriched_history = dict(history or {})
    if front:
        enriched_history["front"] = True
    if partial_execution_targets:
        enriched_history["partial_execution_targets"] = list(partial_execution_targets)
    try:
        kwargs: dict[str, Any] = {
            "history": enriched_history,
            "saved_recipe": saved_recipe,
        }
        try:
            params = inspect.signature(queue.enqueue).parameters
            if "front" in params:
                kwargs["front"] = front
            if "partial_execution_targets" in params and partial_execution_targets:
                kwargs["partial_execution_targets"] = list(partial_execution_targets)
        except (TypeError, ValueError):
            pass
        receipt = await queue.enqueue(workflow, context.context.event, **kwargs)
        mark_task_reply(context, shared)
    except (OSError, ValueError) as error:
        return None, f"加入队列失败：{error}"

    if isinstance(receipt, str) and receipt.startswith("加入队列失败"):
        return None, receipt

    scope = _event_scope(context)
    job_id = str((shared.get("last_job_ids") or {}).get(scope) or "")
    jobs = getattr(queue, "jobs", None) or {}
    job = jobs.get(job_id) if job_id else None
    active_count = sum(
        1
        for item in jobs.values()
        if isinstance(item, dict) and item.get("state") in {"queued", "submitting", "running", "downloading"}
    )
    return (
        {
            "task_id": job_id or (job.get("id") if isinstance(job, dict) else ""),
            "position": max(1, active_count),
            "receipt": receipt,
        },
        None,
    )


def _message_images(context: ContextWrapper[AstrAgentContext]) -> list[Image]:
    event = getattr(getattr(context, "context", None), "event", None)
    message = getattr(getattr(event, "message_obj", None), "message", None) or []
    images: list[Image] = []
    for component in message:
        if isinstance(component, Image):
            images.append(component)
        elif isinstance(component, Reply):
            images.extend(item for item in (component.chain or []) if isinstance(item, Image))
    return images


def _allowed_image_roots(output_dir: Path | None) -> list[Path]:
    roots: list[Path] = []
    if output_dir is not None:
        roots.append(output_dir.resolve())
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_temp_path

        roots.append(Path(get_astrbot_temp_path()).resolve())
    except (ImportError, OSError, RuntimeError):
        pass
    return roots


def resolve_allowed_upload_path(
    path_str: str,
    config: Any = None,
    *,
    output_dir: Path | None = None,
    allow_arbitrary: bool = False,
    max_bytes: int = 25 * 1024 * 1024,
) -> tuple[Path | None, ErrorCode | None, str | None]:
    """Safely resolve a local file path for upload/edit tools with root allowlist & size cap."""
    raw = str(path_str or "").strip()
    if not raw:
        return None, ErrorCode.INVALID_ARGUMENT, "文件路径不能为空。"
    try:
        resolved = Path(raw).expanduser().resolve(strict=True)
    except (OSError, ValueError):
        return None, ErrorCode.SOURCE_IMAGE_MISSING, f"无法读取文件：{raw}"
    if not resolved.is_file():
        return None, ErrorCode.SOURCE_IMAGE_MISSING, f"文件不存在或不是普通文件：{raw}"

    if not allow_arbitrary:
        effective_output = output_dir
        if effective_output is None and isinstance(config, dict) and config.get("output_dir"):
            effective_output = Path(str(config["output_dir"]))
        roots = _allowed_image_roots(effective_output)
        if not roots:
            return (
                None,
                ErrorCode.PERMISSION_DENIED,
                "未配置允许读取的文件根目录，出于安全策略已拒绝读取本地文件。",
            )
        in_root = False
        for root in roots:
            try:
                resolved.relative_to(root)
                in_root = True
                break
            except ValueError:
                continue
        if not in_root:
            return (
                None,
                ErrorCode.PERMISSION_DENIED,
                "仅允许读取本插件输出目录或 AstrBot data/temp 中的文件；需读取任意路径时请由管理员开启 allow_llm_unsafe_tools。",
            )

    try:
        size = resolved.stat().st_size
    except OSError as exc:
        return None, ErrorCode.SOURCE_IMAGE_MISSING, f"无法读取文件大小：{exc}"
    if max_bytes > 0 and size > max_bytes:
        limit_mb = max_bytes / (1024 * 1024)
        return (
            None,
            ErrorCode.IMAGE_TOO_LARGE,
            f"文件过大（{size / (1024 * 1024):.1f} MiB），不能超过 {limit_mb:.0f} MiB。",
        )
    return resolved, None, None


def _resolve_allowed_image_paths(
    values: list[str],
    output_dir: Path | None,
    *,
    max_inputs: int = 1,
) -> tuple[list[Path] | None, str | None]:
    resolved: list[Path] = []
    roots = _allowed_image_roots(output_dir)
    for value in values:
        try:
            path = Path(value).expanduser().resolve(strict=True)
        except (OSError, ValueError):
            return None, "image_path/image_paths 无法读取；请确认路径有效。"
        allowed = False
        for root in roots:
            try:
                path.relative_to(root)
                allowed = True
                break
            except ValueError:
                continue
        if not allowed:
            return None, "image_path/image_paths 仅支持本插件输出目录或 AstrBot data/temp 中的文件。"
        if not path.is_file():
            return None, "来源图片文件不存在。"
        resolved.append(path)
    if len(resolved) > max_inputs:
        return None, f"工作流有 {max_inputs} 个参考图输入，image_paths 不能超过该数量。"
    return (resolved or None), (None if resolved else "没有提供有效的来源图片路径。")


async def _resolve_source_images(
    context: ContextWrapper[AstrAgentContext],
    kwargs: dict[str, Any],
    *,
    output_dir: Path | None,
    shared: dict,
    max_inputs: int = 1,
) -> tuple[list[Path] | None, str | None]:
    """解析来源图片（显式路径 / 当前与引用消息附图 / 会话上次生成图）。"""
    requested_many = kwargs.get("image_paths")
    requested_single = str(kwargs.get("image_path") or "").strip()
    if requested_many not in (None, "") and requested_single:
        return None, "image_path 与 image_paths 只能选一个。"
    if (requested_many not in (None, "") or requested_single) and (
        kwargs.get("image_indices") not in (None, "")
        or kwargs.get("image_index") not in (None, "")
    ):
        return None, "image_path/image_paths 与 image_index/image_indices 只能选一类输入。"

    raw_paths: list[str] = []
    if requested_many not in (None, ""):
        if not isinstance(requested_many, list) or not all(isinstance(x, str) for x in requested_many):
            return None, "image_paths 必须是本插件此前回执的本地路径数组。"
        raw_paths = [path.strip() for path in requested_many if path.strip()]
    elif requested_single:
        raw_paths = [requested_single]
    if requested_many is not None and not raw_paths:
        return None, "image_paths 不能为空，请提供明确图片路径。"

    if raw_paths:
        return _resolve_allowed_image_paths(raw_paths, output_dir, max_inputs=max_inputs)

    images = _message_images(context)
    if images:
        raw_indices = kwargs.get("image_indices")
        raw_index = kwargs.get("image_index")
        if raw_indices not in (None, "") and raw_index not in (None, ""):
            return None, "image_index 与 image_indices 只能选一个。"
        indices: list[int]
        if raw_indices not in (None, ""):
            if not isinstance(raw_indices, list) or not raw_indices:
                return None, "image_indices 必须是非空的 1-based 图片序号数组。"
            try:
                if any(isinstance(index, bool) for index in raw_indices):
                    raise ValueError("boolean index")
                indices = [int(_number(index, "image_indices", integer=True, minimum=1)) for index in raw_indices]
            except (TypeError, ValueError):
                return None, "image_indices 必须只包含整数。"
        elif raw_index not in (None, ""):
            try:
                if isinstance(raw_index, bool):
                    raise ValueError("boolean index")
                indices = [int(_number(raw_index, "image_index", integer=True, minimum=1))]
            except (TypeError, ValueError):
                return None, "image_index 必须是从 1 开始的整数。"
        else:
            if len(images) > max_inputs:
                hint = "image_index 或 image_indices" if max_inputs > 1 else "image_index"
                return None, f"当前消息有 {len(images)} 张图片，但当前仅支持 {max_inputs} 张输入；请用 {hint} 选择。"
            indices = list(range(1, len(images) + 1))

        if len(indices) > max_inputs:
            return None, f"image_indices 不能超过当前支持的 {max_inputs} 张输入。"
        if any(index < 1 or index > len(images) for index in indices):
            return None, f"image_indices 超出范围；当前消息有 {len(images)} 张图片。"

        paths: list[Path] = []
        for index in indices:
            try:
                paths.append(Path(await images[index - 1].convert_to_file_path()).resolve(strict=True))
            except Exception as e:  # noqa: BLE001 - media resolver may raise adapter errors
                return None, f"无法读取第 {index} 张消息图片（{e}）。"
        return paths, None

    if kwargs.get("image_index") is not None or kwargs.get("image_indices") is not None:
        return None, "当前消息及引用消息没有可读取图片，image_index/image_indices 无法选择；请使用 image_path。"
    last = str((shared.get("last_image_paths") or {}).get(_event_scope(context)) or "")
    if last and Path(last).is_file():
        return [Path(last)], None
    return None, "当前消息没有图片，且本会话没有可用的上次生成图片；请附图后重试。"


_RESOURCE_QUERY_PROPERTIES = {
    "model_family": {
        "type": "string",
        "description": "资源家族，如 anima/krea2/sdxl/flux/illustrious；unknown 查未识别项。按名称搜索时可省略，按 LoRA 用途挑选时请填写生图家族",
    },
    "limit": {"type": "integer", "minimum": 1, "maximum": 15, "description": "每页数量，默认 5，最多 15"},
    "offset": {"type": "integer", "minimum": 0, "description": "分页偏移，默认 0；使用返回的 next_offset"},
    "include_unknown": {"type": "boolean", "description": "同时显示家族未知项，默认 false；未知项需核实兼容性"},
}


def _recipe_enum(store: RecipeStore | None) -> list[str]:
    if store is None:
        return []
    try:
        return store.names()
    except Exception:
        return []


def _lora_array_schema(description: str) -> dict[str, Any]:
    """Expose structured LoRA arguments while the runtime keeps legacy parsing."""
    return {
        "type": "array",
        "description": description,
        "items": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "comfyui_assets 返回的实际文件名"},
                "strength": {"type": "number", "description": "查询结果给出的推荐权重；省略则使用工作流默认权重"},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    }


def _match_resource(names: list[str], query: str, limit: int = 8) -> list[str]:
    q = str(query or "").strip().casefold().replace("\\", "/")
    if not q:
        return []
    exact = exact_matches(names, q)
    if exact:
        return exact[:limit]
    return [n for n in names if q in n.casefold().replace("\\", "/")][:limit]


async def _wait_outputs(client: ComfyUIClient, prompt_id: str) -> tuple[dict | None, str | None]:
    entry, error = await client.wait_for_history(prompt_id)
    if error or entry is None:
        return None, error
    status = entry.get("status") or {}
    if status.get("status_str") == "error":
        return None, execution_error_message(status, "执行出错（详见 ComfyUI 日志）")
    return entry.get("outputs", {}), None


def _has_lora_input(kwargs: dict[str, Any]) -> bool:
    value = _lora_input(kwargs)
    return value is not None and value != ""


def _lora_input(kwargs: dict[str, Any]) -> Any:
    """Read canonical `lora` input and retain the older `loras` alias."""
    value = kwargs.get("lora")
    if value is not None and value != "":
        return value
    return kwargs.get("loras")
