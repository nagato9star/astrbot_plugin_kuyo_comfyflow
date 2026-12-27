"""Durable plugin jobs, independent ComfyUI execution and conversation delivery."""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.event import MessageChain

from ..clients.comfyui import ComfyUIClient, execution_error_message
from ..storage.images import save_image
from .receipts import INTERNAL_ID_NOTICE, hide_task_ids, task_reference
from .notices import completion_prompt, completion_summary, fallback_notice

if TYPE_CHECKING:
    from astrbot.api.provider import LLMResponse
    from .reply import CompletionEvent

ACTIVE = {"queued", "submitting", "running", "downloading"}
TERMINAL = {"completed", "failed", "cancelled", "uncertain"}
_WS_ACTIVE_STATES = {"running", "executing", "progress", "started", "execution_start", "progress_state"}
_WS_IDLE_RECONCILE_SECONDS = 45.0


def _classify_failure_kind(error_text: str, snapshot: dict | None = None) -> str | None:
    if isinstance(snapshot, dict) and snapshot.get("failure_kind"):
        return str(snapshot["failure_kind"])
    text = str(error_text or "").casefold()
    if not text:
        return None
    if any(tok in text for tok in ("out of memory", "outofmemoryerror", "cuda error: out of memory", "mps backend out of memory", "oom")):
        return "OOM_ERROR"
    if any(tok in text for tok in ("filenotfounderror", "no such file", "not found", "missing")):
        return "MISSING_FILE"
    if any(tok in text for tok in ("size mismatch", "shape mismatch", "must match the size of tensor", "dimension")):
        return "SHAPE_MISMATCH"
    return "EXECUTION_ERROR"


def _extract_history_timing(
    entry: dict | None,
    *,
    submitted_at: float | None = None,
    snapshot: dict | None = None,
) -> tuple[int | None, int | None]:
    """Extract (queue_wait_ms, duration_ms) from ComfyUI history messages or WS snapshot."""
    start_ms: float | None = None
    end_ms: float | None = None
    create_ms: float | None = None
    if isinstance(entry, dict):
        prompt = entry.get("prompt")
        if isinstance(prompt, list) and len(prompt) >= 4 and isinstance(prompt[3], dict):
            raw_create = prompt[3].get("create_time")
            if isinstance(raw_create, (int, float)) and raw_create > 0:
                create_ms = float(raw_create) if raw_create > 1e11 else float(raw_create) * 1000.0
        status = entry.get("status")
        messages = status.get("messages") if isinstance(status, dict) else None
        if isinstance(messages, list):
            for item in messages:
                if isinstance(item, (list, tuple)) and len(item) >= 2 and isinstance(item[1], dict):
                    kind, data = str(item[0] or ""), item[1]
                elif isinstance(item, dict):
                    kind = str(item.get("type") or item.get("event") or "")
                    data = item.get("data") if isinstance(item.get("data"), dict) else item
                else:
                    continue
                ts = data.get("timestamp")
                if not isinstance(ts, (int, float)) or ts <= 0:
                    continue
                ts_ms = float(ts) if ts > 1e11 else float(ts) * 1000.0
                if kind == "execution_start" and start_ms is None:
                    start_ms = ts_ms
                elif kind in {"execution_success", "execution_error", "execution_interrupted"}:
                    end_ms = ts_ms

    duration_ms: int | None = None
    if start_ms is not None and end_ms is not None and end_ms >= start_ms:
        duration_ms = int(round(end_ms - start_ms))
    elif isinstance(snapshot, dict) and isinstance(snapshot.get("duration_ms"), (int, float)):
        duration_ms = max(0, int(round(float(snapshot["duration_ms"]))))

    queue_wait_ms: int | None = None
    if start_ms is not None:
        if create_ms is not None and start_ms >= create_ms:
            queue_wait_ms = int(round(start_ms - create_ms))
        elif submitted_at is not None:
            sub_ms = submitted_at * 1000.0
            if start_ms >= sub_ms and (start_ms - sub_ms) < 86_400_000:
                queue_wait_ms = int(round(start_ms - sub_ms))
    return queue_wait_ms, duration_ms
LABELS = {
    "queued": "排队中",
    "submitting": "提交中",
    "running": "生成中",
    "downloading": "回收图片中",
    "completed": "已完成",
    "failed": "失败",
    "cancelled": "已取消",
    "uncertain": "提交结果待确认",
}


async def _resolve_persona_compat(
    persona_manager: Any,
    *,
    umo: str,
    conversation_persona_id: str | None,
    platform_name: str,
    provider_settings: dict,
) -> Any:
    """兼容 AstrBot 4.16-4.29（4 参数 / 4 元组）与 4.30+（2 参数 / 3 元组）。"""
    fn = persona_manager.resolve_selected_persona
    try:
        params = inspect.signature(fn).parameters
        accepts_varkw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        params = {}
        accepts_varkw = True

    kwargs: dict[str, Any] = {"umo": umo, "platform_name": platform_name}
    if accepts_varkw or "conversation_persona_id" in params:
        kwargs["conversation_persona_id"] = conversation_persona_id
    if accepts_varkw or "provider_settings" in params:
        kwargs["provider_settings"] = provider_settings
    result = await fn(**kwargs)
    if isinstance(result, tuple) and len(result) >= 2:
        return result[1]
    return result


class GenerationQueue:
    def __init__(
        self,
        context,
        client,
        store,
        output_dir: Path,
        data_dir: Path,
        shared: dict,
        *,
        max_pending: int = 32,
        concurrency: int = 1,
        notify_llm: bool = True,
        llm_timeout: float = 60,
    ) -> None:
        self.context, self.client, self.store = context, client, store
        self.output_dir = output_dir
        self.path = data_dir / "generation_jobs.json"
        self.shared = shared
        self.max_pending = max(1, max_pending)
        self.concurrency = max(1, min(4, concurrency))
        self.notify_llm, self.llm_timeout = notify_llm, max(1, llm_timeout)
        self.jobs: dict[str, dict] = {}
        self.sequence = 0
        self.pending: asyncio.Queue[str] = asyncio.Queue()
        self.mutation_lock = asyncio.Lock()
        self.delivery_slots = asyncio.Semaphore(4)
        self.llm_reply_slots = asyncio.Semaphore(2)
        self.tasks: set[asyncio.Task] = set()
        self.workers: set[asyncio.Task] = set()
        self.delivering: set[str] = set()
        self.events: dict[str, Any] = {}
        self.turns: dict[int, asyncio.Event] = {}
        self.session_locks: dict[str, asyncio.Lock] = {}
        self.started = False
        self.closed = False
        self.on_schema_change = None
        if self.path.exists():
            # Refuse to overwrite corrupt state: accepted tasks must remain recoverable.
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or not isinstance(
                payload.get("jobs"), dict
            ):
                raise ValueError(
                    "生图任务文件格式无效，请保留并检查 generation_jobs.json"
                )
            self.sequence = int(payload["sequence"])
            self.jobs = payload["jobs"]

    def _spawn(self, coroutine, *, is_worker: bool = False) -> asyncio.Task:
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        if is_worker:
            self.workers.add(task)

        def finished(task):
            self.tasks.discard(task)
            if is_worker:
                self.workers.discard(task)
            if not task.cancelled() and task.exception():
                logger.error(f"[ComfyUIDirect] 队列后台异常: {task.exception()}")

        task.add_done_callback(finished)
        return task

    def _ensure_workers(self) -> None:
        if self.closed or not self.started:
            return
        alive = sum(1 for task in self.workers if not task.done())
        for _ in range(max(0, self.concurrency - alive)):
            self._spawn(self._worker(), is_worker=True)

    def begin_turn(self, event) -> None:
        key = id(event)
        if key not in self.turns:
            ready = self.turns[key] = asyncio.Event()
            task = asyncio.current_task()
            if task:

                def finished(_):
                    ready.set()
                    if self.turns.get(key) is ready:
                        self.turns.pop(key, None)

                task.add_done_callback(finished)

    def end_turn(self, event) -> None:
        ready = self.turns.pop(id(event), None)
        if ready:
            ready.set()

    def source_group(self, task_id: str) -> Any:
        """返回原触发消息的 group 对象，补足 AgentWakeupEvent 未拷贝 group 的缺口。"""
        original = self.events.get(task_id)
        if not original:
            return None
        msg_obj = getattr(original[0], "message_obj", None)
        return getattr(msg_obj, "group", None)

    async def _persist(self) -> None:
        # Called under mutation_lock. Serialize on the event loop into an immutable JSON
        # string before handing off disk I/O to a worker thread, avoiding cross-thread dict
        # iteration races ("dictionary changed size during iteration").
        payload = json.dumps(
            {"sequence": self.sequence, "jobs": self.jobs}, ensure_ascii=False, indent=2
        )
        task = asyncio.create_task(asyncio.to_thread(self._write_state, payload))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task  # Complete publication before unloading or another mutation.
            raise

    def _write_state(self, snapshot: dict | str) -> None:
        payload = (
            snapshot
            if isinstance(snapshot, str)
            else json.dumps(snapshot, ensure_ascii=False, indent=2)
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as file:
            file.write(payload)
            file.flush()
            os.fsync(file.fileno())
        for attempt in range(5):
            try:
                os.replace(temporary, self.path)
                return
            except PermissionError:
                # Windows 上杀软或并发读取可能短暂锁住目标文件，短退避重试
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))

    async def _update(self, job: dict, **changes) -> None:
        async with self.mutation_lock:
            if changes.get("state") in TERMINAL and "workflow" not in changes:
                changes["workflow"] = {}
            job.update(changes, updated_at=time.time())
            await self._persist()

    async def start(self) -> None:
        async with self.mutation_lock:
            if self.closed:
                return
            if self.started:
                self._ensure_workers()
                return
            active_ids: list[str] = []
            deliver_jobs: list[dict] = []
            for job in self.jobs.values():
                self.shared.setdefault("last_job_ids", {})[job["umo"]] = job["id"]
                if job.get("prompt_id"):
                    self.shared.setdefault("last_prompt_ids", {})[job["umo"]] = job[
                        "prompt_id"
                    ]
                if (
                    job.get("paths")
                    and job.get("images_sent")
                    and Path(job["paths"][0]).is_file()
                ):
                    self.shared.setdefault("last_image_paths", {})[job["umo"]] = job[
                        "paths"
                    ][0]
                if job["state"] == "submitting" and not job.get("prompt_id"):
                    job.update(
                        state="uncertain",
                        workflow={},
                        error="插件在提交期间退出，任务可能已被 ComfyUI 接收；请检查服务端队列，避免重复生成。",
                    )
                if job.get("delivery_state") == "sending":
                    job.update(
                        delivery_state="unknown",
                        delivery_error="发送期间插件退出，送达结果待确认；为避免重复发送，未自动重发。",
                    )
                if job["state"] in ACTIVE:
                    active_ids.append(job["id"])
                elif job.get("delivery_state", "pending") == "pending":
                    deliver_jobs.append(job)
            await self._persist()
            self.started = True
            for job_id in active_ids:
                self.pending.put_nowait(job_id)
            for job in deliver_jobs:
                self._schedule_delivery(job)
            self._ensure_workers()

    async def enqueue(
        self,
        workflow: dict,
        event,
        *,
        history: dict | None = None,
        saved_recipe: dict | None = None,
    ) -> str:
        if self.closed:
            return "加入队列失败：插件正在卸载。"
        await self.start()
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not umo:
            return "加入队列失败：无法确定原会话。"
        manager = self.context.conversation_manager
        cid = await manager.get_curr_conversation_id(umo)
        selected_provider = event.get_extra("selected_provider") if hasattr(event, "get_extra") else None
        async with self.mutation_lock:
            if self.closed:
                return "加入队列失败：插件正在卸载。"
            if (
                sum(
                    job["state"] in ACTIVE
                    or job.get("delivery_state") in {"pending", "sending"}
                    for job in self.jobs.values()
                )
                >= self.max_pending
            ):
                return f"加入队列失败：生成队列已满（{self.max_pending} 个任务），请稍后再试。"
            self.sequence += 1
            identifier = f"C{self.sequence:06d}"
            job = {
                "id": identifier,
                "state": "queued",
                "umo": umo,
                "cid": cid,
                "selected_provider": selected_provider if isinstance(selected_provider, str) else "",
                "workflow": copy.deepcopy(workflow),
                "history": copy.deepcopy(history or {}),
                "saved_recipe": copy.deepcopy(saved_recipe),
                "prompt_id": "",
                "created_at": time.time(),
                "updated_at": time.time(),
                "paths": [],
                "delivery_state": "pending",
                "images_sent": 0,
                "sender_id": str(event.get_sender_id())
                if hasattr(event, "get_sender_id")
                else "",
                "sender_name": event.get_sender_name()
                if hasattr(event, "get_sender_name")
                else "",
                "sender_role": getattr(event, "role", "member"),
                "self_id": event.get_self_id() if hasattr(event, "get_self_id") else "",
                "group_id": event.get_group_id()
                if hasattr(event, "get_group_id")
                else "",
                "message_timestamp": getattr(getattr(event, "message_obj", None), "timestamp", None),
                "source_request": str(getattr(event, "message_str", "") or ""),
                "message_id": str(
                    getattr(getattr(event, "message_obj", None), "message_id", "")
                ),
                "platform_name": str(event.get_platform_name())
                if hasattr(event, "get_platform_name")
                else umo.split(":", 1)[0],
            }
            retired = [
                key
                for key, item in self.jobs.items()
                if item["state"] in TERMINAL
                and item.get("delivery_state") in {"sent", "failed", "unknown"}
            ]
            for key in retired[:-199]:
                self.jobs.pop(key)
            self.jobs[identifier] = job
            try:
                await self._persist()
            except BaseException:
                self.jobs.pop(identifier, None)
                raise
            self.events[identifier] = (event, self.turns.get(id(event)))
            self.shared.setdefault("last_job_ids", {})[umo] = identifier
            self._ensure_workers()
            self.pending.put_nowait(identifier)
        return "已加入生成队列，完成后自动发送图片并通知。可以继续聊天，无需轮询。\n" + task_reference(job)

    def find(self, identifier: str, umo: str) -> dict | None:
        if not identifier:
            identifier = self.shared.get("last_job_ids", {}).get(umo, "")
            if not identifier:
                identifier = next(
                    (
                        key
                        for key, job in reversed(self.jobs.items())
                        if job["umo"] == umo
                    ),
                    "",
                )
        job = self.jobs.get(identifier.upper())
        if job is None:
            job = next(
                (
                    job
                    for job in self.jobs.values()
                    if job.get("prompt_id") == identifier
                ),
                None,
            )
        return job if job and job["umo"] == umo else None

    def _live_progress(self, prompt_id: str) -> dict[str, Any]:
        """Fetch normalized live WS execution progress for a prompt_id, never raising."""
        if not prompt_id or self.client is None:
            return {}
        raw: Any = None
        snap_fn = getattr(self.client, "get_execution_snapshot", None)
        if callable(snap_fn):
            try:
                raw = snap_fn(prompt_id)
            except Exception:
                raw = None
        if not isinstance(raw, dict) or not raw:
            prog_fn = getattr(self.client, "execution_progress", None)
            if callable(prog_fn):
                try:
                    raw = prog_fn(prompt_id)
                except Exception:
                    raw = None
        if not isinstance(raw, dict) or not raw:
            return {}

        step = raw.get("step") if raw.get("step") is not None else raw.get("value")
        maximum = raw.get("max")
        percent = raw.get("percent")
        if percent is None and isinstance(step, (int, float)) and isinstance(maximum, (int, float)) and maximum > 0:
            percent = max(0, min(100, int(round(float(step) / float(maximum) * 100))))

        out: dict[str, Any] = {}
        state = raw.get("state") or raw.get("event")
        if state:
            out["state"] = str(state)
        for key in (
            "node",
            "display_node",
            "node_type",
            "cached_nodes",
            "started_at",
            "finished_at",
            "duration_ms",
            "failure_kind",
            "retryable",
            "has_preview",
            "nodes_progress",
            "updated_at",
            "last_event_at",
        ):
            val = raw.get(key)
            if val not in (None, "", [], {}):
                out[key] = val
        if step is not None:
            out["step"] = step
        if maximum is not None:
            out["max"] = maximum
        if percent is not None:
            out["percent"] = percent
        return out

    @staticmethod
    def _format_progress_line(progress: dict[str, Any]) -> str:
        if not progress:
            return ""
        label = str(
            progress.get("node_type")
            or progress.get("display_node")
            or (f"节点 {progress['node']}" if progress.get("node") else "")
        ).strip()
        step = progress.get("step")
        maximum = progress.get("max")
        percent = progress.get("percent")
        parts: list[str] = []
        if label:
            parts.append(label)
        if step is not None and maximum is not None:
            parts.append(f"{step}/{maximum}")
        if percent is not None:
            parts.append(f"({percent}%)")
        if not parts:
            return ""
        return "进度：" + " ".join(parts)

    def _format_job_structured(self, job: dict) -> dict[str, Any]:
        pid = str(job.get("prompt_id") or "")
        live = self._live_progress(pid) if pid else {}
        history = job.get("history") or {}
        progress_payload: dict[str, Any] | None = None
        if live and job["state"] in ACTIVE:
            progress_payload = {
                k: live[k]
                for k in (
                    "state",
                    "node",
                    "display_node",
                    "node_type",
                    "step",
                    "max",
                    "percent",
                    "cached_nodes",
                    "has_preview",
                    "nodes_progress",
                )
                if k in live
            } or None

        queue_wait_ms = job.get("queue_wait_ms")
        if queue_wait_ms is None and live.get("started_at") and job.get("submitted_at"):
            raw_started = float(live["started_at"])
            started_ms = raw_started if raw_started > 1e11 else raw_started * 1000.0
            raw_sub = float(job["submitted_at"])
            sub_ms = raw_sub if raw_sub > 1e11 else raw_sub * 1000.0
            diff = int(round(started_ms - sub_ms))
            if 0 <= diff < 86_400_000:
                queue_wait_ms = diff
        duration_ms = job.get("duration_ms")
        if duration_ms is None and live.get("duration_ms") is not None:
            duration_ms = live["duration_ms"]
        failure_kind = job.get("failure_kind") or live.get("failure_kind")

        row: dict[str, Any] = {
            "task_id": job["id"],
            "prompt_id": pid,
            "state": job["state"],
            "state_label": LABELS.get(job["state"], job["state"]),
            "delivery_state": job.get("delivery_state", "pending"),
            "entry": history.get("entry") or "",
            "family": history.get("family") or "",
            "recipe": history.get("recipe") or "",
            "workflow": history.get("workflow") or "",
            "prompt": history.get("prompt") or "",
            "created_at": job.get("created_at"),
            "updated_at": job.get("updated_at"),
            "images_count": len(job.get("paths") or []),
            "images_sent": int(job.get("images_sent") or 0),
            "paths": list(job.get("paths") or []),
        }
        if progress_payload:
            row["progress"] = progress_payload
        if queue_wait_ms is not None:
            row["queue_wait_ms"] = queue_wait_ms
        if duration_ms is not None:
            row["duration_ms"] = duration_ms
        if failure_kind:
            row["failure_kind"] = failure_kind
        for key in ("error", "note", "delivery_error", "history_error"):
            if job.get(key):
                row[key] = job[key]
        return row

    def describe_job_structured(
        self, task_id: str | None = None, session_id: str | None = None
    ) -> dict[str, Any] | None:
        """Return structured job status enriched with live WS execution progress."""
        identifier = str(task_id or "").strip()
        umo = str(session_id or "").strip()
        if umo:
            job = self.find(identifier, umo)
        elif identifier:
            job = self.jobs.get(identifier.upper()) or next(
                (item for item in self.jobs.values() if item.get("prompt_id") == identifier),
                None,
            )
        else:
            job = next(reversed(self.jobs.values()), None) if self.jobs else None
        if job is None:
            return None
        return self._format_job_structured(job)

    def describe_queue_structured(self, session_id: str | None = None) -> dict[str, Any]:
        """Return structured active queue summary for a session (or globally)."""
        umo = str(session_id or "").strip()
        jobs = [
            job
            for job in self.jobs.values()
            if (not umo or job["umo"] == umo)
            and (
                job["state"] in ACTIVE
                or job.get("delivery_state") in {"pending", "sending"}
            )
        ]
        return {
            "session_id": umo,
            "active_count": len(jobs),
            "max_pending": self.max_pending,
            "concurrency": self.concurrency,
            "jobs": [self._format_job_structured(job) for job in jobs],
        }

    def describe(self, job: dict, *, include_ids: bool = True, include_notice: bool = True) -> str:
        result = f"任务：{LABELS.get(job['state'], job['state'])}"
        if job["state"] in ACTIVE and job.get("prompt_id"):
            progress_line = self._format_progress_line(self._live_progress(job["prompt_id"]))
            if progress_line:
                result += "\n" + progress_line
        if include_ids:
            result += "\n" + task_reference(job, include_notice=include_notice)
        if job.get("paths"):
            result += f"\n输出图片：{len(job['paths'])} 张"
        for key in ("error", "note", "delivery_error", "history_error"):
            if job.get(key):
                result += "\n" + job[key]
        if job["state"] in TERMINAL:
            result += "\n通知状态：" + job.get("delivery_state", "pending")
        return result if include_ids else hide_task_ids(result, [job.get("prompt_id", "")])

    async def action(self, action: str, identifier: str, umo: str, *, include_ids: bool = False) -> str:
        if action == "queue":
            jobs = [
                job
                for job in self.jobs.values()
                if job["umo"] == umo
                and (
                    job["state"] in ACTIVE
                    or job.get("delivery_state") in {"pending", "sending"}
                )
            ]
            return "本会话生成队列：\n" + (
                "\n".join(self.describe(job, include_ids=include_ids, include_notice=False) for job in jobs) or "暂无任务。"
            ) + ("\n" + INTERNAL_ID_NOTICE if include_ids and jobs else "")
        job = self.find(identifier, umo)
        if job is None:
            return "查询失败：当前会话没有该任务。"
        if action == "cancel":
            async with self.mutation_lock:
                if job["state"] == "queued":
                    job.update(
                        state="cancelled",
                        workflow={},
                        error="任务在提交前已取消。",
                        updated_at=time.time(),
                    )
                    await self._persist()
                elif job["state"] == "submitting":
                    return "任务正在提交，暂时无法确认取消；请稍后查询。"
                elif job["state"] == "downloading":
                    return "图片已生成，正在回收结果；无需中断 GPU 任务。"
                elif job["state"] not in ACTIVE:
                    return self.describe(job, include_ids=include_ids)
                else:
                    # Persist intent; worker interprets the backend interruption as cancellation.
                    job["cancel_requested"] = True
                    await self._persist()
            if job["state"] == "cancelled":
                self._schedule_delivery(job)
            else:
                cancel_fn = getattr(self.client, "cancel_job", None)
                client_cls = type(self.client)
                # Preserve legacy mock subclasses of ComfyUIClient that only override
                # get_queue/delete_queue_items/interrupt without implementing cancel_job.
                use_cancel_job = callable(cancel_fn) and (
                    getattr(client_cls, "cancel_job", None)
                    is not getattr(ComfyUIClient, "cancel_job", None)
                    or (
                        getattr(client_cls, "get_queue", None)
                        is getattr(ComfyUIClient, "get_queue", None)
                        and getattr(client_cls, "delete_queue_items", None)
                        is getattr(ComfyUIClient, "delete_queue_items", None)
                    )
                )
                if use_cancel_job:
                    try:
                        res = await cancel_fn(job["prompt_id"])
                    except Exception:
                        res = None
                    if isinstance(res, dict):
                        ok = bool(res.get("ok") or res.get("cancelled"))
                        removed_state = str(
                            res.get("method")
                            or res.get("removed_from")
                            or res.get("state")
                            or res.get("action")
                            or ""
                        ).casefold()
                        if not ok:
                            await self._update(job, cancel_requested=False)
                            if removed_state in {"not_active", "not_found", "finished", "completed", "missing"}:
                                return "任务已离开 ComfyUI 队列，后台正在确认结果；未发出中断请求。"
                            return str(
                                res.get("error") or "取消请求失败，任务仍在跟踪中。"
                            )
                        if removed_state in {
                            "queue_delete",
                            "api_jobs_cancel",
                            "pending",
                            "queue",
                            "queued",
                            "jobs",
                            "deleted",
                            "cancelled",
                        }:
                            await self._update(
                                job,
                                state="cancelled",
                                error="任务已从 ComfyUI 队列移除。",
                            )
                            if hasattr(self.client, "wake_prompt"):
                                self.client.wake_prompt(job["prompt_id"])
                            self._schedule_delivery(job)
                    elif res is True:
                        if hasattr(self.client, "wake_prompt"):
                            self.client.wake_prompt(job["prompt_id"])
                    else:
                        await self._update(job, cancel_requested=False)
                        return "取消请求失败，任务仍在跟踪中。"
                else:
                    queue = await self.client.get_queue()
                    if queue is None:
                        await self._update(job, cancel_requested=False)
                        return "取消请求失败：无法确认 ComfyUI 队列，任务仍在跟踪中。"
                    pending = [
                        str(item[1])
                        for item in queue.get("queue_pending", [])
                        if isinstance(item, (tuple, list)) and len(item) > 1
                    ]
                    running = [
                        str(item[1])
                        for item in queue.get("queue_running", [])
                        if isinstance(item, (tuple, list)) and len(item) > 1
                    ]
                    if job["prompt_id"] in pending:
                        if not await self.client.delete_queue_items([job["prompt_id"]]):
                            await self._update(job, cancel_requested=False)
                            return "移除排队任务失败，任务仍在跟踪中。"
                        await self._update(
                            job,
                            state="cancelled",
                            error="任务已从 ComfyUI 待执行队列移除。",
                        )
                        if hasattr(self.client, "wake_prompt"):
                            self.client.wake_prompt(job["prompt_id"])
                        self._schedule_delivery(job)
                    elif job["prompt_id"] in running:
                        if not await self.client.interrupt(prompt_id=job["prompt_id"]):
                            await self._update(job, cancel_requested=False)
                            return "取消请求失败，任务仍在跟踪中。"
                    else:
                        await self._update(job, cancel_requested=False)
                        return "任务已离开 ComfyUI 队列，后台正在确认结果；未发出中断请求。"
            return f"已请求取消任务 {job['id']}。" if include_ids else "已请求取消任务。"
        # Queue jobs never hold another LLM tool invocation open.
        return self.describe(job, include_ids=include_ids)

    async def _worker(self) -> None:
        while True:
            identifier = await self.pending.get()
            job = None
            try:
                job = self.jobs.get(identifier)
                if job is not None and job["state"] in ACTIVE:
                    await self._generate(job)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.error(f"[ComfyUIDirect] 任务 {identifier} 失败: {error}")
                if job is not None:
                    next_state = (
                        "uncertain"
                        if job["state"] == "submitting" and not job.get("prompt_id")
                        else "failed"
                    )
                    try:
                        await self._update(job, state=next_state, error=str(error))
                    except Exception as persist_error:
                        logger.error(
                            f"[ComfyUIDirect] 任务 {identifier} 失败状态落盘异常: {persist_error}"
                        )
                        job.update(
                            state=next_state,
                            workflow={},
                            error=str(error),
                            updated_at=time.time(),
                        )
            finally:
                self.pending.task_done()
            if job is not None and job["state"] in TERMINAL:
                self._schedule_delivery(job)

    async def _generate(self, job: dict) -> None:
        if not job.get("prompt_id"):
            async with self.mutation_lock:
                if job["state"] != "queued":
                    return
                job.update(state="submitting", updated_at=time.time())
                await self._persist()
            history_meta = job.get("history") or {}
            submit_kwargs: dict[str, Any] = {}
            if history_meta.get("front"):
                submit_kwargs["front"] = True
            partial_targets = history_meta.get("partial_execution_targets")
            if isinstance(partial_targets, list) and partial_targets:
                submit_kwargs["partial_execution_targets"] = [str(x) for x in partial_targets if x]
            if submit_kwargs:
                try:
                    params = inspect.signature(self.client.submit_prompt_detail).parameters
                    filtered = {
                        k: v for k, v in submit_kwargs.items()
                        if k in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                    }
                    pid, error = await self.client.submit_prompt_detail(job["workflow"], **filtered)
                except (TypeError, ValueError):
                    pid, error = await self.client.submit_prompt_detail(job["workflow"])
            else:
                pid, error = await self.client.submit_prompt_detail(job["workflow"])
            if not pid or error:
                await self._update(
                    job,
                    state="uncertain" if error and "可能" in error else "failed",
                    error=error or "ComfyUI 未返回任务编号。",
                )
                return
            await self._update(job, prompt_id=pid, state="running", submitted_at=time.time())
            self.shared.setdefault("last_prompt_ids", {})[job["umo"]] = pid
        pid = job["prompt_id"]
        if job["state"] != "downloading":
            missing_checks = 0
            wait_fn = self.client.wait_for_history
            supports_cancel = "cancel_check" in inspect.signature(wait_fn).parameters
            cancel_check = lambda: job.get("state") == "cancelled"
            while True:
                if supports_cancel:
                    entry, error = await wait_fn(
                        pid,
                        timeout=min(30, self.client.timeout),
                        cancel_check=cancel_check,
                    )
                else:
                    entry, error = await wait_fn(
                        pid, timeout=min(30, self.client.timeout)
                    )
                if job["state"] == "cancelled":
                    return
                if entry is None:
                    if error and not error.startswith("等待超时"):
                        raise RuntimeError(error)
                    events = getattr(self.client, "_events", None)
                    ws_connected = bool(
                        events is not None
                        and (
                            getattr(events, "is_connected", False)
                            or getattr(events, "connected", False)
                        )
                    )
                    live = self._live_progress(pid) if ws_connected else {}
                    # Prefer per-prompt updated_at/last_event_at so unrelated global events
                    # (such as crystools.monitor heartbeats) cannot mask a stalled prompt.
                    last_ev_ts = live.get("updated_at")
                    if last_ev_ts is None:
                        last_ev_ts = live.get("last_event_at")
                    ws_recently_active = bool(
                        ws_connected
                        and str(live.get("state") or "").casefold() in _WS_ACTIVE_STATES
                        and isinstance(last_ev_ts, (int, float))
                        and (time.monotonic() - float(last_ev_ts)) < _WS_IDLE_RECONCILE_SECONDS
                    )
                    if ws_recently_active:
                        # WS is connected and actively streaming progress for this prompt;
                        # skip redundant GET /queue polling while preserving stall recovery on idle/disconnect.
                        missing_checks = 0
                        continue
                    try:
                        backend_queue = await asyncio.wait_for(
                            self.client.get_queue(), self.client.request_timeout
                        )
                    except TimeoutError:
                        backend_queue = None
                    if isinstance(backend_queue, dict) and all(
                        key in backend_queue for key in ("queue_running", "queue_pending")
                    ):
                        backend_ids = {
                            str(item[1])
                            for key in ("queue_running", "queue_pending")
                            for item in backend_queue[key]
                            if isinstance(item, (list, tuple)) and len(item) > 1
                        }
                        missing_checks = 0 if pid in backend_ids else missing_checks + 1
                    else:
                        # 无法查询后端时不把网络故障当作任务已消失。
                        missing_checks = 0
                    if missing_checks >= 2:
                        # 队列快照之后再查历史，覆盖任务刚完成、历史稍晚可见的窗口。
                        if supports_cancel:
                            entry, error = await wait_fn(
                                pid,
                                timeout=min(2, self.client.timeout),
                                cancel_check=cancel_check,
                            )
                        else:
                            entry, error = await wait_fn(
                                pid, timeout=min(2, self.client.timeout)
                            )
                        if job["state"] == "cancelled":
                            return
                        if entry is None:
                            if error and not error.startswith("等待超时"):
                                raise RuntimeError(error)
                            raise RuntimeError(
                                "结果回收失败：连续两轮确认 ComfyUI 队列已无此任务，"
                                "复查后仍未取得历史结果。服务端可能已重启、任务被移除或历史被清理；"
                                "已保留原任务编号，可继续查询，未自动重新提交。"
                            )
                if entry is not None:
                    status = entry.get("status") or {}
                    live_snap = self._live_progress(pid)
                    queue_wait_ms, duration_ms = _extract_history_timing(
                        entry,
                        submitted_at=job.get("submitted_at"),
                        snapshot=live_snap,
                    )
                    timing_updates: dict[str, Any] = {}
                    if queue_wait_ms is not None:
                        timing_updates["queue_wait_ms"] = queue_wait_ms
                    if duration_ms is not None:
                        timing_updates["duration_ms"] = duration_ms
                    if status.get("status_str") == "error":
                        err_msg = execution_error_message(status, "详见 ComfyUI 日志")
                        err_updates: dict[str, Any] = {
                            **timing_updates,
                            "state": "cancelled" if job.get("cancel_requested") else "failed",
                            "error": err_msg,
                        }
                        if not job.get("cancel_requested"):
                            failure_kind = _classify_failure_kind(err_msg, live_snap)
                            if failure_kind:
                                err_updates["failure_kind"] = failure_kind
                        await self._update(job, **err_updates)
                        return
                    if status.get("completed") is False:
                        await asyncio.sleep(1)
                        continue
                    images = [
                        image
                        for output in entry.get("outputs", {}).values()
                        for image in output.get("images", [])
                    ]
                    finals = [
                        image for image in images if image.get("type") == "output"
                    ]
                    if not images:
                        await self._update(
                            job,
                            state="failed",
                            error="工作流完成，但没有输出图片。",
                            failure_kind="EMPTY_OUTPUT",
                            **timing_updates,
                        )
                        return
                    await self._update(
                        job,
                        state="downloading",
                        images=finals or images,
                        **timing_updates,
                    )
                    break
                # 后端仍在排队、执行或暂时不可达时，继续跟踪原任务。
                await asyncio.sleep(1)
        pending_images = list(job["images"][len(job["paths"]) :])
        if pending_images:
            sem = asyncio.Semaphore(4)

            async def _download_and_save(image: dict) -> str:
                filename = str(image.get("filename") or "")
                if not filename:
                    raise ValueError("输出图片缺少文件名。")
                content = None
                async with sem:
                    for attempt in range(3):
                        content = await self.client.download_image(
                            filename,
                            image.get("subfolder", ""),
                            image_type=image.get("type", "output"),
                        )
                        if content:
                            break
                        if attempt < 2:
                            await asyncio.sleep(attempt + 1)
                if not content:
                    raise RuntimeError(f"图片已生成但下载失败（{filename}）。")
                path = await asyncio.to_thread(
                    save_image, self.output_dir, filename, content
                )
                return str(path)

            # 先下载第一张作为连通性探针（单图直接完成；若服务不可达则快速失败不放大重试），
            # 多图批次的其余图片再并发下载落盘。
            first_path = await _download_and_save(pending_images[0])
            if len(pending_images) == 1:
                await self._update(job, paths=[*job["paths"], first_path])
            else:
                await self._update(job, paths=[*job["paths"], first_path])
                rest_paths = await asyncio.gather(
                    *(_download_and_save(image) for image in pending_images[1:])
                )
                await self._update(job, paths=[*job["paths"], *rest_paths])
        history = {
            **job["history"],
            "prompt_id": pid,
            "task_id": job["id"],
            "filename": job["images"][0]["filename"],
            "local_path": job["paths"][0],
            "local_paths": job["paths"],
        }
        if job.get("queue_wait_ms") is not None:
            history["queue_wait_ms"] = job["queue_wait_ms"]
        if job.get("duration_ms") is not None:
            history["duration_ms"] = job["duration_ms"]
        await asyncio.to_thread(self.store.save_history, history)
        if job.get("saved_recipe"):
            try:
                await asyncio.to_thread(self.store.save, job["saved_recipe"])
                if callable(self.on_schema_change):
                    self.on_schema_change()
                await self._update(
                    job, note=f"已保存快捷配方「{job['saved_recipe']['name']}」。"
                )
            except (OSError, ValueError) as error:
                await self._update(job, note=f"图片已完成，保存配方失败：{error}")
        await self._update(job, state="completed", workflow={})

    def _schedule_delivery(self, job: dict) -> None:
        if job["id"] not in self.delivering and job.get("delivery_state") == "pending":
            self.delivering.add(job["id"])
            self._spawn(self._deliver(job))

    @asynccontextmanager
    async def _session_guard(self, umo: str):
        try:
            from astrbot.core.utils.session_lock import session_lock_manager
        except ImportError:
            # Older SDKs can still serialize the plugin's own completion notices.
            async with self.session_locks.setdefault(umo, asyncio.Lock()):
                yield
        else:
            async with session_lock_manager.acquire_lock(umo):
                yield

    async def _send(self, job: dict, chain: MessageChain) -> None:
        found = await self.context.send_message(job["umo"], chain)
        if found is False:
            original = self.events.get(job["id"])
            if original is None:
                raise RuntimeError("无法找到原会话的平台。")
            await original[0].send(chain)

    async def _reply(
        self, job: dict, summary: str, event: CompletionEvent
    ) -> LLMResponse | None:
        from astrbot.api.provider import ProviderRequest
        from .hooks import begin_completion
        from .agent import native_api, wake_completion
        from astrbot.core.pipeline.context import call_event_hook
        from astrbot.core.star.star_handler import EventType

        if not self.notify_llm:
            logger.info(f"[ComfyUIDirect] 任务 {job['id']} 完成通知 LLM 跳过：配置关闭。")
            return None
        manager = self.context.conversation_manager
        cid = job.get("cid")
        if cid and await manager.get_curr_conversation_id(job["umo"]) != cid:
            # 原对话切换或删除后，不读取其他对话的历史。
            logger.info(f"[ComfyUIDirect] 任务 {job['id']} 完成通知 LLM 跳过：原对话已切换或不存在。")
            return None
        conversation = await manager.get_conversation(job["umo"], cid) if cid else None
        if cid and conversation is None:
            logger.info(f"[ComfyUIDirect] 任务 {job['id']} 完成通知 LLM 跳过：原对话已删除。")
            return None
        config = event.config
        settings = config.get("provider_settings") or {}
        persona_manager = self.context.persona_manager
        persona = await _resolve_persona_compat(
            persona_manager,
            umo=job["umo"],
            conversation_persona_id=conversation.persona_id if conversation else None,
            platform_name=job.get("platform_name", job["umo"].split(":", 1)[0]),
            provider_settings=settings,
        )
        system = (
            persona.get("prompt", "")
            if isinstance(persona, dict)
            else str(getattr(persona, "prompt", "") or "")
        )
        # 临时通知指令放在末尾事件消息，保留人格与历史消息的稳定前缀。
        prompt = completion_prompt(summary)
        request = ProviderRequest(
            prompt=prompt,
            session_id=job["umo"],
            # 无对话记录的群聊仍使用原请求与本会话人格，不借用后来创建的对话。
            contexts=json.loads(conversation.history) if conversation else [],
            system_prompt=system,
            conversation=conversation,
        )
        event.set_extra("provider_request", request)
        waiting = getattr(EventType, "OnWaitingLLMRequestEvent", None)
        if waiting is not None and await call_event_hook(event, waiting):
            logger.info(f"[ComfyUIDirect] 任务 {job['id']} 完成通知 LLM 跳过：等待请求 hook 拦截。")
            return None
        if native_api() is not None:
            provider_id = event.get_extra("selected_provider") or job.get("selected_provider")
            if not isinstance(provider_id, str) or not provider_id:
                provider_id = await self.context.get_current_chat_provider_id(job["umo"])
            logger.info(f"[ComfyUIDirect] 任务 {job['id']} 尝试主 Agent 完成唤醒：会话={job['umo']} 对话={cid} provider={provider_id}。")
            started = time.monotonic()
            native, response = await wake_completion(self.context, event, request, provider_id)
            if native:
                count = len(response.completion_text or "") if response else 0
                logger.info(f"[ComfyUIDirect] 任务 {job['id']} 主 Agent 完成唤醒结束：耗时={time.monotonic() - started:.2f}s 回复={count} 字符。")
                return response
        if await call_event_hook(event, EventType.OnLLMRequestEvent, request):
            logger.info(f"[ComfyUIDirect] 任务 {job['id']} 完成通知 LLM 跳过：请求 hook 拦截。")
            return None
        if await begin_completion(self.context, event, request):
            logger.info(f"[ComfyUIDirect] 任务 {job['id']} 完成通知 LLM 跳过：Agent 开始 hook 拦截。")
            return None
        options = {}
        if request.model:
            options["model"] = request.model
        if request.extra_user_content_parts:
            options["extra_user_content_parts"] = request.extra_user_content_parts
        provider_id = event.get_extra("selected_provider") or job.get("selected_provider")
        if not isinstance(provider_id, str) or not provider_id:
            provider_id = await self.context.get_current_chat_provider_id(job["umo"])
        logger.info(f"[ComfyUIDirect] 任务 {job['id']} 触发完成通知 LLM：prompt_id={job.get('prompt_id', '')} "
                    f"会话={job['umo']} 对话={cid} provider={provider_id} 图片={job.get('images_sent', 0)} 张。")
        started = time.monotonic()
        response = await self.context.llm_generate(
            chat_provider_id=provider_id,
            prompt=request.prompt,
            image_urls=request.image_urls,
            audio_urls=request.audio_urls,
            contexts=request.contexts,
            system_prompt=request.system_prompt,
            **options,
        )
        text = str(response.completion_text or "").strip()
        logger.info(f"[ComfyUIDirect] 任务 {job['id']} 完成通知 LLM 返回：耗时={time.monotonic() - started:.2f}s "
                    f"回复={len(text)} 字符。")
        if not text:
            raise RuntimeError("LLM 未返回通知文本。")
        return response

    async def _deliver(self, job: dict) -> None:
        event = None
        try:
            from .agent import has_agent_service, wake_via_agent_service

            original = self.events.get(job["id"])
            if original and original[1]:
                await original[1].wait()

            use_agent_service = self.notify_llm and has_agent_service(self.context)
            if use_agent_service:
                # 阶段 1：持会话锁先稳妥发送图片，随后立刻释放会话锁，
                # 避免 AstrBot 4.30 NativeAgentSession 内部再次获取 session_lock_manager 造成死锁。
                async with self._session_guard(job["umo"]), self.delivery_slots:
                    await self._update(job, delivery_state="sending")
                    for path in job["paths"][job["images_sent"] :]:
                        await self._send(job, MessageChain().file_image(path))
                        await self._update(job, images_sent=job["images_sent"] + 1)
                    if job["paths"]:
                        self.shared.setdefault("last_image_paths", {})[job["umo"]] = job[
                            "paths"
                        ][0]
                    logger.info(
                        f"[ComfyUIDirect] 任务 {job['id']} 图片发送结束："
                        f"{job['images_sent']}/{len(job['paths'])} 张，生成状态={job['state']}。"
                    )

                summary = completion_summary(job, LABELS[job["state"]])
                backend_ids = [
                    item.get("prompt_id", "")
                    for item in self.jobs.values()
                    if item["umo"] == job["umo"] and item.get("prompt_id")
                ]
                async with self.llm_reply_slots:
                    handled, agent_error = await wake_via_agent_service(
                        self.context,
                        job=job,
                        summary=summary,
                        backend_ids=backend_ids,
                        source_event=original[0] if original else None,
                        timeout=self.llm_timeout,
                    )
                if handled:
                    sent_updates: dict[str, Any] = {"delivery_state": "sent"}
                    if agent_error is not None:
                        sent_updates["llm_error"] = agent_error
                    await self._update(job, **sent_updates)
                    return

                # AgentService 提交失败或超时：重新持锁发简短兜底文案，确保用户收到完成反馈。
                from astrbot.api.provider import LLMResponse
                from .reply import CompletionEvent, send_completion_reply
                from .transport import capture_completion_sends

                async with self._session_guard(job["umo"]), self.delivery_slots:
                    event = CompletionEvent(
                        job,
                        summary,
                        self.context.get_config(umo=job["umo"]),
                        lambda chain: self._send(job, chain),
                        original=original[0] if original else None,
                    )
                    event.set_extra("comfyui_backend_ids", backend_ids)
                    fallback_resp = LLMResponse(
                        role="assistant",
                        completion_text=fallback_notice(job, LABELS[job["state"]]),
                    )
                    with capture_completion_sends(self.context, event):
                        text = await send_completion_reply(
                            self.context, event, fallback_resp, from_llm=False
                        )
                    sent_updates = {"delivery_state": "sent"}
                    if agent_error is not None:
                        sent_updates["llm_error"] = agent_error
                    if text and job.get("cid"):
                        clean_summary = hide_task_ids(summary, [job.get("prompt_id", "")])
                        sent_updates["history_pair"] = [
                            {
                                "role": "user",
                                "content": "[ComfyUI 后台任务事件]\n" + clean_summary,
                            },
                            {"role": "assistant", "content": text},
                        ]
                    await self._update(job, **sent_updates)
                    if job.get("history_pair"):
                        manager = self.context.conversation_manager
                        if await manager.get_curr_conversation_id(job["umo"]) == job["cid"]:
                            try:
                                await manager.add_message_pair(
                                    job["cid"], *job["history_pair"]
                                )
                            except Exception as error:
                                await self._update(job, history_error=str(error))
                                logger.warning(
                                    f"[ComfyUIDirect] 任务 {job['id']} 兜底通知已发送，历史写入失败: {error}"
                                )
                    return

            from astrbot.api.provider import LLMResponse
            from .reply import CompletionEvent, send_completion_reply
            from .transport import capture_completion_sends

            async with self._session_guard(job["umo"]), self.delivery_slots:
                await self._update(job, delivery_state="sending")
                for path in job["paths"][job["images_sent"] :]:
                    await self._send(job, MessageChain().file_image(path))
                    await self._update(job, images_sent=job["images_sent"] + 1)
                if job["paths"]:
                    self.shared.setdefault("last_image_paths", {})[job["umo"]] = job[
                        "paths"
                    ][0]
                logger.info(f"[ComfyUIDirect] 任务 {job['id']} 图片发送结束：{job['images_sent']}/{len(job['paths'])} 张，"
                            f"生成状态={job['state']}。")
                summary = completion_summary(job, LABELS[job["state"]])
                event = CompletionEvent(
                    job,
                    summary,
                    self.context.get_config(umo=job["umo"]),
                    lambda chain: self._send(job, chain),
                    original=original[0] if original else None,
                )
                event.set_extra("comfyui_backend_ids", [item.get("prompt_id", "")
                                                       for item in self.jobs.values() if item["umo"] == job["umo"]])
                llm_error: str | None = None
                with capture_completion_sends(self.context, event):
                    try:
                        async with self.llm_reply_slots:
                            response = await asyncio.wait_for(
                                self._reply(job, summary, event), self.llm_timeout
                            )
                    except Exception as error:
                        detail = str(error) or type(error).__name__
                        logger.warning(
                            f"[ComfyUIDirect] 任务 {job['id']} LLM 通知失败，使用任务结果: {detail}"
                        )
                        response = None
                        llm_error = detail
                    from_llm = response is not None or bool(event.get_extra("comfyui_completion_text_handled"))
                    if response is None and not event.is_stopped() and not event.get_extra("comfyui_completion_text_handled"):
                        response = LLMResponse(
                            role="assistant", completion_text=fallback_notice(job, LABELS[job["state"]])
                        )
                    if event.get_extra("comfyui_completion_text_handled"):
                        if event.send_error:
                            raise event.send_error
                        text = "\n".join(event.sent_texts)
                    else:
                        text = await send_completion_reply(
                            self.context, event, response, from_llm=from_llm
                        )
                outcome = "文本已发送" if text else "回复已被插件处理或清空"
                logger.info(f"[ComfyUIDirect] 任务 {job['id']} 完成通知处理结束：{outcome}，"
                            f"来源={'LLM' if from_llm else '任务结果'}，送达文本={len(text)} 字符。")
                sent_updates: dict[str, Any] = {"delivery_state": "sent"}
                if llm_error is not None:
                    sent_updates["llm_error"] = llm_error
                if text and job.get("cid"):
                    clean_summary = hide_task_ids(summary, [job.get("prompt_id", "")])
                    sent_updates["history_pair"] = [
                        {
                            "role": "user",
                            "content": "[ComfyUI 后台任务事件]\n" + clean_summary,
                        },
                        {"role": "assistant", "content": text},
                    ]
                await self._update(job, **sent_updates)
                if job.get("history_pair"):
                    manager = self.context.conversation_manager
                    if await manager.get_curr_conversation_id(job["umo"]) == job["cid"]:
                        try:
                            await manager.add_message_pair(
                                job["cid"], *job["history_pair"]
                            )
                        except Exception as error:
                            await self._update(job, history_error=str(error))
                            logger.warning(
                                f"[ComfyUIDirect] 任务 {job['id']} 通知已发送，历史写入失败: {error}"
                            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.error(f"[ComfyUIDirect] 任务 {job['id']} 通知失败: {error}")
            try:
                await self._update(job, delivery_state="failed", delivery_error=str(error))
            except Exception as persist_error:
                logger.error(
                    f"[ComfyUIDirect] 任务 {job['id']} 通知失败状态落盘异常: {persist_error}"
                )
                job.update(
                    delivery_state="failed",
                    delivery_error=str(error),
                    updated_at=time.time(),
                )
        finally:
            if event is not None:
                event.cleanup_temporary_local_files()
                self.end_turn(event)
            self.delivering.discard(job["id"])
            self.events.pop(job["id"], None)

    async def close(self) -> None:
        self.closed = True
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.workers.clear()
        self.events.clear()
        self.turns.clear()
        self.session_locks.clear()
