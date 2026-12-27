"""Job status, queue, cancellation, history, fetch & preview tool (`comfyui_job`)."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Any

from astrbot.api import FunctionTool

try:
    from astrbot.api.agents import AstrAgentContext, ContextWrapper
except ImportError:
    from astrbot.core.agent.run_context import ContextWrapper
    from astrbot.core.astr_agent_context import AstrAgentContext

from ..clients.comfyui import ComfyUIClient, execution_error_message
from ..generation.queue import ACTIVE
from ..generation.receipts import hide_task_ids, mark_task_reply
from ..generation.recovery import recover_outputs
from ..resources.search_index import search_history
from .common import _event_scope, _last_prompt_id
from .formatters import ErrorCode, err, ok_action, ok_item, ok_list


_JOB_DESCRIPTION = (
    "Inspect generation job progress, view active queue, cancel a task, browse/search backend "
    "history, fetch completed outputs, or inspect a lightweight WebP preview.\n"
    "When NOT to use: do NOT poll action='status' in a loop — completed jobs notify and send "
    "images automatically. Only check status when the user asks.\n"
    "Typical flow: omit task_id/prompt_id to target the latest task in this session; "
    "use action='history' to locate past prompt_ids, then action='fetch' or action='preview'. "
    "Never echo internal task_id/prompt_id to the user."
)


def _build_job_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["status", "queue", "cancel", "history", "fetch", "preview"],
                "description": (
                    "Operation: status=live progress & state (default), queue=session & backend queue, "
                    "cancel=abort/dequeue task, history=search/list ComfyUI history, "
                    "fetch=download/recover output files locally, preview=lightweight WebP thumbnail for internal review."
                ),
            },
            "task_id": {
                "type": "string",
                "description": "Plugin task ID (optional; omit to target latest session task).",
            },
            "prompt_id": {
                "type": "string",
                "description": "ComfyUI backend prompt_id (optional; use for history/fetch/preview/cancel).",
            },
            "query": {
                "type": "string",
                "description": "Search keyword for action='history' (matches prompt snippet, status, outputs).",
            },
            "status": {
                "type": "string",
                "description": "Filter action='history' by status (e.g. success, error).",
            },
            "model_family": {
                "type": "string",
                "description": "Filter action='history' by model family.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 20,
                "description": "Page size for action='history' (1-20, default 8).",
            },
            "offset": {
                "type": "integer",
                "minimum": 0,
                "description": "Pagination offset for action='history' (default 0).",
            },
        },
        "required": ["action"],
    }


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(val)))
    except (TypeError, ValueError):
        return default


def _extract_prompt_snippet(workflow: Any) -> str:
    if not isinstance(workflow, dict):
        return ""
    texts: list[str] = []
    for node in workflow.values():
        if not isinstance(node, dict):
            continue
        cls = str(node.get("class_type") or "")
        inputs = node.get("inputs") or {}
        if not isinstance(inputs, dict):
            continue
        if "CLIPTextEncode" in cls or "Prompt" in cls:
            for key in ("text", "prompt", "positive"):
                val = inputs.get(key)
                if isinstance(val, str) and val.strip() and len(val.strip()) > 2:
                    texts.append(" ".join(val.split())[:120])
                    break
        if len(texts) >= 2:
            break
    return " | ".join(texts)[:160]


class ComfyuiJobTool(FunctionTool[AstrAgentContext]):
    """Generation job status, queue, cancel, history, fetch & preview tool (`comfyui_job`)."""

    def __init__(
        self,
        client: ComfyUIClient | None = None,
        config: dict[str, Any] | None = None,
        *,
        queue: Any = None,
        image_cache: Any = None,
        **kwargs: Any,
    ) -> None:
        self.name = "comfyui_job"
        self.description = _JOB_DESCRIPTION
        self.parameters = _build_job_schema()
        self.handler = None
        self.handler_module_path = None
        self.active = True
        self.is_background_task = False
        self.execution_timeout = None

        self.client = client
        self.config = config or {}
        self.shared: dict[str, Any] = kwargs.get("shared") if isinstance(kwargs.get("shared"), dict) else {}
        self._queue = queue
        self.image_cache = image_cache
        out_dir = kwargs.get("output_dir")
        if out_dir is None and image_cache is not None:
            out_dir = getattr(image_cache, "root", None) or getattr(image_cache, "output_dir", None)
        self.output_dir: Path | None = Path(out_dir) if out_dir is not None else None

    def _get_queue(self) -> Any:
        return self._queue if self._queue is not None else self.shared.get("generation_queue")

    async def _action_status(self, context: Any, identifier: str) -> str:
        queue = self._get_queue()
        scope = _event_scope(context)
        if queue is not None and hasattr(queue, "describe_job_structured"):
            info = queue.describe_job_structured(identifier or None, scope)
            if info is not None:
                return ok_item(
                    "job",
                    info,
                    extra={
                        "internal": {
                            "task_id": info.get("task_id"),
                            "prompt_id": info.get("prompt_id"),
                            "do_not_echo": True,
                        },
                        "next_steps": [
                            "Do NOT poll status in a loop; completion is pushed automatically."
                            if info.get("state") in ACTIVE
                            else "任务已结束，按当前人格自然告知结果，勿复述内部编号。"
                        ],
                    },
                )
            if not identifier:
                return err(
                    ErrorCode.NOT_FOUND,
                    "当前会话没有可查询的生成任务。",
                    recovery=["用 action='history' 查看 ComfyUI 后端历史记录。"],
                )

        if self.client is None:
            return err(ErrorCode.COMFYUI_UNREACHABLE, "ComfyUI 客户端未初始化。")
        pid = identifier or _last_prompt_id(self.shared, context)
        if not pid:
            return err(
                ErrorCode.NOT_FOUND,
                "没有可用的 prompt_id（请先发起生成或传入 prompt_id）。",
            )

        snap = self.client.get_execution_snapshot(pid) if hasattr(self.client, "get_execution_snapshot") else {}
        job = await self.client.get_job(pid) if hasattr(self.client, "get_job") else None
        if job is None:
            entry = await self.client.get_history_entry(pid)
            if entry is not None:
                st = entry.get("status") or {}
                job = {
                    "prompt_id": pid,
                    "status": st.get("status_str") or "completed",
                    "error": execution_error_message(st) if st.get("status_str") == "error" else None,
                    "outputs": entry.get("outputs") or {},
                }
        if job is None and not snap:
            return err(ErrorCode.NOT_FOUND, "未找到该任务（可能已过期或不存在）。")
        merged = {**(job or {"prompt_id": pid}), **({"progress": snap} if snap else {})}
        return ok_item(
            "job",
            merged,
            extra={
                "internal": {"prompt_id": pid, "do_not_echo": True},
                "next_steps": ["Do NOT poll; report status naturally without echoing internal IDs."],
            },
        )

    async def _action_queue(self, context: Any) -> str:
        queue = self._get_queue()
        scope = _event_scope(context)
        session_info = (
            queue.describe_queue_structured(scope)
            if queue is not None and hasattr(queue, "describe_queue_structured")
            else None
        )
        backend_depth = None
        backend_jobs: list[dict[str, Any]] = []
        if self.client is not None:
            depth_task = (
                self.client.get_queue_depth()
                if hasattr(self.client, "get_queue_depth")
                else asyncio.sleep(0, result=None)
            )
            jobs_task = (
                self.client.get_jobs(status="pending,in_progress", limit=10)
                if hasattr(self.client, "get_jobs")
                else asyncio.sleep(0, result=[])
            )
            depth_res, jobs_res = await asyncio.gather(depth_task, jobs_task, return_exceptions=True)
            if isinstance(depth_res, int):
                backend_depth = depth_res
            if isinstance(jobs_res, list):
                backend_jobs = jobs_res[:10]

        payload: dict[str, Any] = {
            "session_queue": session_info,
            "backend_queue_remaining": backend_depth,
            "backend_active_jobs": [
                {
                    "status": j.get("status"),
                    "number": j.get("number"),
                }
                for j in backend_jobs
            ],
        }
        return ok_item(
            "queue",
            {k: v for k, v in payload.items() if v is not None},
            extra={"internal": {"do_not_echo": True}},
        )

    async def _action_cancel(self, context: Any, identifier: str) -> str:
        queue = self._get_queue()
        scope = _event_scope(context)
        if queue is not None:
            msg = await queue.action("cancel", identifier, scope, include_ids=False)
            if "失败" in msg or "没有" in msg:
                return err(ErrorCode.NOT_FOUND, msg)
            return ok_action("cancelled", data={"message": msg}, internal={"do_not_echo": True})

        if self.client is None:
            return err(ErrorCode.COMFYUI_UNREACHABLE, "ComfyUI 客户端未初始化。")
        pid = identifier or _last_prompt_id(self.shared, context)
        if not pid:
            return err(ErrorCode.INVALID_ARGUMENT, "没有可取消的 prompt_id。")
        if hasattr(self.client, "cancel_job"):
            res = await self.client.cancel_job(pid)
            if res.get("ok"):
                return ok_action("cancelled", data={"method": res.get("method")}, internal={"prompt_id": pid, "do_not_echo": True})
            return err(ErrorCode.NOT_FOUND, f"取消失败（method={res.get('method')}）。")
        ok = await self.client.interrupt(prompt_id=pid)
        return (
            ok_action("cancelled", internal={"prompt_id": pid, "do_not_echo": True})
            if ok
            else err(ErrorCode.COMFYUI_UNREACHABLE, "取消失败：无法连接 ComfyUI。")
        )

    async def _action_history(self, kwargs: dict[str, Any]) -> str:
        if self.client is None:
            return err(ErrorCode.COMFYUI_UNREACHABLE, "ComfyUI 客户端未初始化。")
        query = str(kwargs.get("query") or "").strip()
        status_filter = str(kwargs.get("status") or "").strip() or None
        family_filter = str(kwargs.get("model_family") or "").strip() or None
        limit = _clamp_int(kwargs.get("limit"), 8, 1, 20)
        offset = _clamp_int(kwargs.get("offset"), 0, 0, 1000)

        fetch_count = max(limit + offset, 20) if (query or status_filter or family_filter) else limit
        rows = await self.client.list_history(fetch_count, offset=0 if (query or status_filter or family_filter) else offset)
        if not rows:
            return ok_list("history", [], total=0, offset=offset, hint="ComfyUI 后端暂无历史记录。")

        enriched = []
        for row in rows:
            enriched.append(
                {
                    "prompt_id": row.get("prompt_id"),
                    "number": row.get("number"),
                    "status": row.get("status") or "",
                    "prompt": _extract_prompt_snippet(row.get("workflow")),
                    "duration_ms": row.get("duration_ms"),
                    "cached_nodes": len(row.get("cached_nodes") or []),
                    "images": (row.get("images") or [])[:4],
                    "gifs": (row.get("gifs") or [])[:2],
                    "videos": (row.get("videos") or [])[:2],
                    "audio": (row.get("audio") or [])[:2],
                    "text": (row.get("text") or [])[:2],
                }
            )
        if query or status_filter or family_filter:
            res = search_history(
                enriched,
                query,
                status=status_filter,
                model_family=family_filter,
                limit=limit,
                offset=offset,
            )
            items = res["items"]
            total = res["total"]
        else:
            items = enriched[:limit]
            total = offset + len(items)
        cleaned = [{k: v for k, v in it.items() if v not in (None, "", [], 0)} for it in items]
        return ok_list(
            "history",
            cleaned,
            total=total,
            offset=offset,
            scope={"query": query or None, "status": status_filter},
            hint="传 action='fetch' 或 action='preview' 并附带 prompt_id 可取回输出图片。",
        )

    async def _action_fetch(self, context: Any, identifier: str, kwargs: dict[str, Any]) -> str:
        if self.output_dir is None:
            return err(ErrorCode.INTERNAL_ERROR, "插件输出目录未配置。")
        if self.client is None:
            return err(ErrorCode.COMFYUI_UNREACHABLE, "ComfyUI 客户端未初始化。")
        queue = self._get_queue()
        scope = _event_scope(context)
        job = queue.find(identifier, scope) if queue is not None else None
        if job is not None:
            if job["state"] in ACTIVE:
                return err(
                    ErrorCode.INVALID_ARGUMENT,
                    "任务仍在后台处理中，完成后会自动发送，无需提前取回。",
                )
            pid = job.get("prompt_id")
            images, paths = job.get("images") or [], job.get("paths") or []
        else:
            known_task = queue is not None and (
                identifier.upper() in queue.jobs
                or any(item.get("prompt_id") == identifier for item in queue.jobs.values())
            )
            if known_task or kwargs.get("task_id") or (queue is not None and not kwargs.get("prompt_id")):
                return err(ErrorCode.NOT_FOUND, "当前会话没有该任务。")
            pid = str(kwargs.get("prompt_id") or "").strip() or _last_prompt_id(self.shared, context)
            images, paths = [], []
        if not pid:
            return err(ErrorCode.NOT_FOUND, "任务尚未提交或没有可用的 prompt_id。")

        cache = self.shared.setdefault("fetched_outputs", {})
        previous = cache.get(pid)
        if previous:
            images, paths = previous["images"], previous["paths"]
        images, paths, error = await recover_outputs(
            self.client, self.output_dir, pid, images=images, paths=paths
        )
        cache[pid] = {"images": images, "paths": paths}
        if len(cache) > 128:
            for old_key in list(cache)[:-128]:
                cache.pop(old_key, None)
        if error:
            return err(ErrorCode.COMFYUI_UNREACHABLE, hide_task_ids(error, [pid]))
        if job is not None and paths != job.get("paths"):
            await queue._update(job, paths=paths)
        return ok_action(
            "fetched",
            data={"paths": paths, "count": len(paths)},
            internal={"prompt_id": pid, "do_not_echo": True},
        )

    async def _action_preview(self, context: Any, identifier: str) -> Any:
        if self.client is None:
            return err(ErrorCode.COMFYUI_UNREACHABLE, "ComfyUI 客户端未初始化。")
        queue = self._get_queue()
        scope = _event_scope(context)
        pid = ""
        if queue is not None:
            job = queue.find(identifier, scope)
            if job is not None:
                pid = str(job.get("prompt_id") or "")
        if not pid:
            pid = identifier or _last_prompt_id(self.shared, context)
        if not pid:
            return err(ErrorCode.NOT_FOUND, "没有可预览的任务 prompt_id。")

        img_bytes: bytes | None = None
        mime_type = "image/webp"
        source = "live_ws"

        # 1) 优先取实时 WS 二进制预览帧（任务运行中即可看图）
        if hasattr(self.client, "get_execution_preview"):
            live = self.client.get_execution_preview(pid)
            if live is not None:
                img_bytes, meta = live
                mime_type = str(meta.get("image_type") or "image/jpeg")

        # 2) 回退从历史记录下载 /view?preview=webp;75 轻量缩略图
        if img_bytes is None:
            source = "history_webp"
            entry = await self.client.get_history_entry(pid)
            if isinstance(entry, dict):
                outputs = entry.get("outputs") or {}
                first_img = None
                for node_out in outputs.values():
                    if isinstance(node_out, dict) and node_out.get("images"):
                        first_img = node_out["images"][0]
                        break
                if isinstance(first_img, dict) and first_img.get("filename"):
                    img_bytes = await self.client.download_image(
                        str(first_img["filename"]),
                        subfolder=str(first_img.get("subfolder") or ""),
                        preview="webp;75",
                        image_type=str(first_img.get("type") or "output"),
                    )
                    mime_type = "image/webp"

        if not img_bytes:
            return err(
                ErrorCode.NOT_FOUND,
                "当前尚无可用预览图（任务可能仍在排队或尚未产生输出）。",
            )

        guard_note = (
            f"已加载轻量预览图（source={source}, bytes={len(img_bytes)}）。"
            "仅供内部审图，图片已发送/无需调用 send_message_to_user 重复发送；勿向用户复述内部编号。"
        )
        try:
            import mcp.types as mcp_types

            b64 = base64.b64encode(img_bytes).decode("ascii")
            return mcp_types.CallToolResult(
                content=[
                    mcp_types.TextContent(type="text", text=guard_note),
                    mcp_types.ImageContent(type="image", data=b64, mimeType=mime_type),
                ]
            )
        except Exception:
            return ok_action(
                "preview_ready",
                data={"source": source, "bytes": len(img_bytes), "mime_type": mime_type, "note": guard_note},
                internal={"prompt_id": pid, "do_not_echo": True},
            )

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> Any:
        action = str(kwargs.get("action") or "status").strip().lower()
        identifier = str(kwargs.get("task_id") or kwargs.get("prompt_id") or "").strip()
        mark_task_reply(context, self.shared, identifiers=[identifier])

        if action == "status":
            return await self._action_status(context, identifier)
        if action == "queue":
            return await self._action_queue(context)
        if action == "cancel":
            return await self._action_cancel(context, identifier)
        if action == "history":
            return await self._action_history(kwargs)
        if action == "fetch":
            return await self._action_fetch(context, identifier, kwargs)
        if action == "preview":
            return await self._action_preview(context, identifier)
        return err(
            ErrorCode.INVALID_ARGUMENT,
            f"不支持的 action='{action}'。",
            recovery=["action 支持：status / queue / cancel / history / fetch / preview。"],
        )
