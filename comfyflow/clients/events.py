"""ComfyUI WebSocket 实时事件流客户端（全协议支持）。

支持：
- feature_flags 客户端能力握手（supports_preview_metadata）
- 全量 JSON 文本事件：status, feature_flags, execution_start, execution_cached,
  executing, progress, progress_state（多节点进度聚合）, executed（零延迟输出捕获）,
  execution_success（耗时计算）, execution_error（自动故障分类+traceback）,
  execution_interrupted, crystools.monitor（被动 GPU 遥测）
- 二进制预览帧：PREVIEW_IMAGE (1), TEXT (3), PREVIEW_IMAGE_WITH_METADATA (4)
- 有界 LRU 预览缓存（最多 16 个任务，单帧上限 2 MiB）
- History 始终保留为最终结果的权威来源
"""

from __future__ import annotations

import asyncio
import copy
import json
import struct
import time
import uuid
from collections import OrderedDict
from typing import Any, Callable

_TERMINAL_EVENTS = {
    "execution_success",
    "execution_error",
    "execution_interrupted",
}

BINARY_PREVIEW_IMAGE = 1
BINARY_UNENCODED_PREVIEW_IMAGE = 2
BINARY_TEXT = 3
BINARY_PREVIEW_IMAGE_WITH_METADATA = 4

_MAX_TRACKED_PROMPTS = 128
_MAX_PREVIEW_ITEMS = 16
_MAX_PREVIEW_BYTES = 2 * 1024 * 1024  # 2 MiB


def classify_execution_error(data: dict[str, Any]) -> tuple[str, bool]:
    """根据 ComfyUI execution_error 载荷自动分类故障类型与是否可重试。"""
    explicit_kind = str(data.get("failure_kind") or "").strip()
    if explicit_kind:
        retryable = bool(data.get("retryable", explicit_kind == "OOM_ERROR"))
        return explicit_kind, retryable

    exc_type = str(data.get("exception_type") or "").casefold()
    exc_msg = str(data.get("exception_message") or data.get("message") or "").casefold()
    combined = f"{exc_type} {exc_msg}"

    if any(
        needle in combined
        for needle in (
            "outofmemoryerror",
            "out of memory",
            "cuda out of memory",
            "mps backend out of memory",
            "not enough memory",
            "allocation on device",
        )
    ):
        return "OOM_ERROR", True

    if any(
        needle in combined
        for needle in (
            "filenotfounderror",
            "no such file",
            "does not exist",
            "value not in list",
            "not in list",
            "cannot find",
        )
    ):
        return "MISSING_FILE", False

    if any(
        needle in combined
        for needle in (
            "size of tensor",
            "shape mismatch",
            "invalid shape",
            "mat1 and mat2",
            "dimension",
            "expected channels",
        )
    ):
        return "SHAPE_MISMATCH", False

    if any(
        needle in combined
        for needle in (
            "expected scalar type",
            "dtype",
            "not implemented for 'half'",
            "bfloat16",
        )
    ):
        return "DTYPE_MISMATCH", False

    return "EXECUTION_ERROR", False


def _now_ms() -> int:
    return int(time.time() * 1000)


class ExecutionEvents:
    def __init__(
        self,
        base_url: str,
        request_timeout: float,
        *,
        supports_preview_metadata: bool = True,
        on_reconnect: Callable[[], Any] | None = None,
    ) -> None:
        self.url = (
            base_url.replace("http://", "ws://", 1).replace("https://", "wss://", 1)
            + "/ws"
        )
        self.client_id = uuid.uuid4().hex
        self.request_timeout = request_timeout
        self.supports_preview_metadata = bool(supports_preview_metadata)
        self._on_reconnect = on_reconnect
        self.signals: dict[str, asyncio.Event] = {}
        self.states: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self.snapshots: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._previews: OrderedDict[str, tuple[bytes, dict[str, Any]]] = OrderedDict()
        self._crystools_stats: dict[str, Any] | None = None
        self.negotiated_features: dict[str, Any] = {}
        self.queue_remaining: int | None = None
        self.sid: str | None = None
        self._active_prompt_id: str | None = None
        self.connected = False
        self.last_event_at: float = 0.0
        self.task = asyncio.create_task(self._listen())

    def _ensure_fields(self) -> None:
        """兼容通过 ExecutionEvents.__new__(ExecutionEvents) 构造的离线单测。"""
        if not hasattr(self, "signals"):
            self.signals = {}
        if not hasattr(self, "states"):
            self.states = OrderedDict()
        if not hasattr(self, "snapshots"):
            self.snapshots = OrderedDict()
        if not hasattr(self, "_previews"):
            self._previews = OrderedDict()
        if not hasattr(self, "_crystools_stats"):
            self._crystools_stats = None
        if not hasattr(self, "negotiated_features"):
            self.negotiated_features = {}
        if not hasattr(self, "queue_remaining"):
            self.queue_remaining = None
        if not hasattr(self, "sid"):
            self.sid = None
        if not hasattr(self, "_active_prompt_id"):
            self._active_prompt_id = None
        if not hasattr(self, "connected"):
            self.connected = False
        if not hasattr(self, "last_event_at"):
            self.last_event_at = 0.0

    @property
    def is_connected(self) -> bool:
        return bool(getattr(self, "connected", False))

    def wake(self, pid: str) -> None:
        self._ensure_fields()
        signal = self.signals.get(pid)
        if signal is not None:
            signal.set()

    def wake_all(self) -> None:
        self._ensure_fields()
        for signal in list(self.signals.values()):
            signal.set()

    def _get_or_create_snapshot(self, pid: str) -> dict[str, Any]:
        self._ensure_fields()
        snap = self.snapshots.get(pid)
        if snap is None:
            snap = {
                "state": "pending",
                "node": None,
                "display_node": None,
                "node_type": None,
                "step": None,
                "max": None,
                "percent": None,
                "nodes_progress": {},
                "cached_nodes": [],
                "started_at": None,
                "finished_at": None,
                "duration_ms": None,
                "error": None,
                "failure_kind": None,
                "retryable": None,
                "outputs": {},
                "node_texts": {},
                "has_preview": pid in self._previews,
                "updated_at": time.monotonic(),
            }
            self.snapshots[pid] = snap
        self.snapshots.move_to_end(pid)
        while len(self.snapshots) > _MAX_TRACKED_PROMPTS:
            self.snapshots.popitem(last=False)
        return snap

    @staticmethod
    def _compute_aggregate_percent(nodes_progress: dict[str, dict[str, Any]]) -> float | None:
        if not nodes_progress:
            return None
        total = 0.0
        count = 0
        for item in nodes_progress.values():
            if not isinstance(item, dict):
                continue
            state = str(item.get("state") or "").casefold()
            val = item.get("value")
            mx = item.get("max")
            if state == "finished":
                total += 1.0
                count += 1
            elif isinstance(val, (int, float)) and isinstance(mx, (int, float)) and mx > 0:
                total += max(0.0, min(1.0, float(val) / float(mx)))
                count += 1
            elif state in {"pending", "running", "executing"}:
                count += 1
        if count <= 0:
            return None
        return round((total / count) * 100.0, 1)

    def _store_preview(self, pid: str, img_bytes: bytes, meta: dict[str, Any]) -> None:
        self._ensure_fields()
        if not pid or not img_bytes or len(img_bytes) > _MAX_PREVIEW_BYTES:
            return
        self._previews[pid] = (img_bytes, dict(meta))
        self._previews.move_to_end(pid)
        while len(self._previews) > _MAX_PREVIEW_ITEMS:
            self._previews.popitem(last=False)
        snap = self.snapshots.get(pid)
        if snap is not None:
            snap["has_preview"] = True
            snap["updated_at"] = time.monotonic()

    def handle_binary(self, payload: bytes) -> None:
        """解析 ComfyUI WebSocket 二进制帧（PREVIEW_IMAGE / TEXT / PREVIEW_IMAGE_WITH_METADATA）。"""
        self._ensure_fields()
        if not payload or len(payload) < 8:
            return
        self.last_event_at = time.monotonic()
        try:
            event_type, second_word = struct.unpack_from(">II", payload, 0)
        except struct.error:
            return

        if event_type == BINARY_PREVIEW_IMAGE:
            img_bytes = payload[8:]
            if not img_bytes:
                return
            fmt = "image/jpeg" if second_word == 1 else "image/png"
            pid = self._active_prompt_id or ""
            if pid:
                self._store_preview(pid, img_bytes, {"image_type": fmt, "binary_type": event_type})
            return

        if event_type == BINARY_TEXT:
            node_len = second_word
            if 8 + node_len > len(payload):
                return
            try:
                node_id = payload[8 : 8 + node_len].decode("utf-8", errors="replace")
                text_val = payload[8 + node_len :].decode("utf-8", errors="replace")
            except Exception:
                return
            pid = self._active_prompt_id or ""
            if pid and node_id:
                snap = self._get_or_create_snapshot(pid)
                snap["node_texts"][node_id] = text_val[:2000]
                snap["updated_at"] = time.monotonic()
            return

        if event_type == BINARY_PREVIEW_IMAGE_WITH_METADATA:
            meta_len = second_word
            if meta_len <= 0 or 8 + meta_len > len(payload):
                return
            try:
                meta = json.loads(payload[8 : 8 + meta_len].decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return
            if not isinstance(meta, dict):
                return
            img_bytes = payload[8 + meta_len :]
            pid = str(meta.get("prompt_id") or self._active_prompt_id or "").strip()
            if pid and img_bytes:
                self._store_preview(pid, img_bytes, meta)

    def handle(self, message: dict) -> None:
        """处理 ComfyUI WebSocket JSON 文本消息。"""
        self._ensure_fields()
        if not isinstance(message, dict):
            return
        kind, data = message.get("type"), message.get("data")
        if not isinstance(data, dict):
            return
        self.last_event_at = time.monotonic()

        if kind == "status":
            remaining = (
                (data.get("status") or {}).get("exec_info") or {}
            ).get("queue_remaining")
            if isinstance(remaining, int):
                self.queue_remaining = remaining
            if data.get("sid"):
                self.sid = str(data["sid"])
            if remaining == 0:
                self.wake_all()
            return

        if kind == "feature_flags":
            self.negotiated_features = dict(data)
            return

        if kind == "crystools.monitor":
            self._crystools_stats = {"updated_at": time.time(), **data}
            return

        pid_raw = data.get("prompt_id")
        if not pid_raw:
            if kind == "executing" and data.get("node") is None:
                self._active_prompt_id = None
                self.wake_all()
            return

        pid = str(pid_raw)
        if kind not in {
            "execution_start",
            "execution_cached",
            "executing",
            "progress",
            "progress_state",
            "executed",
            "execution_success",
            "execution_error",
            "execution_interrupted",
        }:
            return

        previous = self.states.get(pid)
        is_terminal_prev = previous is not None and previous.get("event") in _TERMINAL_EVENTS
        # 避免 ComfyUI 报错/中断后紧跟的 executing(node=None) 覆盖掉终态错误信息
        if not (is_terminal_prev and kind not in _TERMINAL_EVENTS):
            self.states[pid] = {"event": kind, **data}
            self.states.move_to_end(pid)
            while len(self.states) > _MAX_TRACKED_PROMPTS:
                self.states.popitem(last=False)

        snap = self._get_or_create_snapshot(pid)
        snap["updated_at"] = time.monotonic()
        terminal_snap = snap.get("state") in {"success", "error", "interrupted"}

        if kind == "execution_start":
            self._active_prompt_id = pid
            if not terminal_snap:
                snap["state"] = "running"
            ts = data.get("timestamp")
            snap["started_at"] = int(ts) if isinstance(ts, (int, float)) else _now_ms()

        elif kind == "execution_cached":
            nodes = data.get("nodes")
            if isinstance(nodes, list):
                existing = list(snap.get("cached_nodes") or [])
                for nid in nodes:
                    s_nid = str(nid)
                    if s_nid not in existing:
                        existing.append(s_nid)
                snap["cached_nodes"] = existing

        elif kind == "executing":
            node = data.get("node")
            display_node = data.get("display_node")
            if node is None:
                if self._active_prompt_id == pid:
                    self._active_prompt_id = None
                if not terminal_snap:
                    snap["state"] = "finished"
                    snap["node"] = None
                    snap["display_node"] = None
            else:
                self._active_prompt_id = pid
                if not terminal_snap:
                    snap["state"] = "running"
                    snap["node"] = str(node)
                    snap["display_node"] = str(display_node) if display_node is not None else str(node)

        elif kind == "progress":
            node = data.get("node")
            val = data.get("value")
            mx = data.get("max")
            if not terminal_snap:
                snap["state"] = "running"
                if node is not None:
                    snap["node"] = str(node)
                if isinstance(val, (int, float)):
                    snap["step"] = int(val)
                if isinstance(mx, (int, float)):
                    snap["max"] = int(mx)
                if isinstance(val, (int, float)) and isinstance(mx, (int, float)) and mx > 0:
                    snap["percent"] = round(max(0.0, min(1.0, float(val) / float(mx))) * 100.0, 1)
                    if node is not None:
                        snap["nodes_progress"][str(node)] = {
                            "node_id": str(node),
                            "display_node_id": str(data.get("display_node") or node),
                            "state": "running",
                            "value": int(val),
                            "max": int(mx),
                        }

        elif kind == "progress_state":
            raw_nodes = data.get("nodes")
            if isinstance(raw_nodes, dict) and not terminal_snap:
                nodes_map: dict[str, dict[str, Any]] = {}
                active_node: dict[str, Any] | None = None
                for nid, info in raw_nodes.items():
                    if not isinstance(info, dict):
                        continue
                    entry = {
                        "node_id": str(info.get("node_id") or nid),
                        "display_node_id": str(info.get("display_node_id") or info.get("node_id") or nid),
                        "parent_node_id": info.get("parent_node_id"),
                        "real_node_id": info.get("real_node_id"),
                        "state": str(info.get("state") or ""),
                        "value": info.get("value"),
                        "max": info.get("max"),
                    }
                    nodes_map[str(nid)] = entry
                    if entry["state"] in {"running", "executing"}:
                        active_node = entry
                snap["nodes_progress"] = nodes_map
                snap["state"] = "running"
                if active_node is not None:
                    snap["node"] = active_node["node_id"]
                    snap["display_node"] = active_node["display_node_id"]
                    if isinstance(active_node.get("value"), (int, float)):
                        snap["step"] = int(active_node["value"])
                    if isinstance(active_node.get("max"), (int, float)):
                        snap["max"] = int(active_node["max"])
                agg = self._compute_aggregate_percent(nodes_map)
                if agg is not None:
                    snap["percent"] = agg

        elif kind == "executed":
            node = str(data.get("node") or "")
            output = data.get("output")
            if node and isinstance(output, dict):
                snap["outputs"][node] = copy.deepcopy(output)

        elif kind == "execution_success":
            if self._active_prompt_id == pid:
                self._active_prompt_id = None
            snap["state"] = "success"
            snap["percent"] = 100.0
            ts = data.get("timestamp")
            finished = int(ts) if isinstance(ts, (int, float)) else _now_ms()
            snap["finished_at"] = finished
            if isinstance(snap.get("started_at"), int) and finished >= snap["started_at"]:
                snap["duration_ms"] = finished - snap["started_at"]

        elif kind == "execution_error":
            if self._active_prompt_id == pid:
                self._active_prompt_id = None
            failure_kind, retryable = classify_execution_error(data)
            snap["state"] = "error"
            snap["node"] = str(data.get("node_id") or snap.get("node") or "") or None
            snap["node_type"] = str(data.get("node_type") or "") or None
            snap["failure_kind"] = failure_kind
            snap["retryable"] = retryable
            snap["error"] = {
                "node_id": data.get("node_id"),
                "node_type": data.get("node_type"),
                "exception_type": data.get("exception_type"),
                "exception_message": data.get("exception_message"),
                "traceback": list(data.get("traceback") or []),
                "current_inputs": data.get("current_inputs"),
                "current_outputs": data.get("current_outputs"),
                "executed": list(data.get("executed") or []),
                "failure_kind": failure_kind,
                "retryable": retryable,
            }
            ts = data.get("timestamp")
            finished = int(ts) if isinstance(ts, (int, float)) else _now_ms()
            snap["finished_at"] = finished
            if isinstance(snap.get("started_at"), int) and finished >= snap["started_at"]:
                snap["duration_ms"] = finished - snap["started_at"]

        elif kind == "execution_interrupted":
            if self._active_prompt_id == pid:
                self._active_prompt_id = None
            snap["state"] = "interrupted"
            snap["node"] = str(data.get("node_id") or snap.get("node") or "") or None
            snap["node_type"] = str(data.get("node_type") or "") or None
            snap["failure_kind"] = "INTERRUPTED"
            snap["retryable"] = False
            ts = data.get("timestamp")
            finished = int(ts) if isinstance(ts, (int, float)) else _now_ms()
            snap["finished_at"] = finished
            if isinstance(snap.get("started_at"), int) and finished >= snap["started_at"]:
                snap["duration_ms"] = finished - snap["started_at"]

        if kind in _TERMINAL_EVENTS or (kind == "executing" and data.get("node") is None):
            self.wake(pid)

    def get_snapshot(self, prompt_id: str) -> dict[str, Any]:
        """返回某 prompt_id 的标准化执行进度快照；未知任务返回空 dict。"""
        self._ensure_fields()
        snap = self.snapshots.get(str(prompt_id))
        if snap is None:
            return {}
        out = copy.deepcopy(snap)
        out["has_preview"] = str(prompt_id) in self._previews
        return out

    def get_preview(self, prompt_id: str) -> tuple[bytes, dict[str, Any]] | None:
        """返回某 prompt_id 最新缓存的实时预览帧 (bytes, meta)。"""
        self._ensure_fields()
        item = self._previews.get(str(prompt_id))
        if item is None:
            return None
        return item[0], dict(item[1])

    def get_crystools_stats(self) -> dict[str, Any] | None:
        """返回最近被动捕获的 Crystools GPU/CPU 遥测快照。"""
        self._ensure_fields()
        return copy.deepcopy(self._crystools_stats) if self._crystools_stats else None

    async def _listen(self) -> None:
        try:
            import aiohttp
        except ImportError:
            return  # A missing optional transport leaves HTTP polling usable.
        delay = 1
        first_connect = True
        async with aiohttp.ClientSession(trust_env=True) as session:
            while True:
                try:
                    async with asyncio.timeout(min(self.request_timeout, 5)):
                        socket = await session.ws_connect(
                            self.url, params={"clientId": self.client_id}, heartbeat=20
                        )
                    async with socket:
                        self.connected = True
                        if self.supports_preview_metadata:
                            try:
                                await socket.send_json(
                                    {
                                        "type": "feature_flags",
                                        "data": {"supports_preview_metadata": True},
                                    }
                                )
                            except Exception:
                                pass
                        if not first_connect and callable(self._on_reconnect):
                            try:
                                res = self._on_reconnect()
                                if asyncio.iscoroutine(res):
                                    asyncio.create_task(res)
                            except Exception:
                                pass
                        first_connect = False
                        # 断线重连后立即唤醒等待中的任务核对历史，避免漏掉断线期间的完成事件
                        self.wake_all()
                        connected_at = time.monotonic()
                        try:
                            async for message in socket:
                                if message.type == aiohttp.WSMsgType.TEXT:
                                    try:
                                        self.handle(json.loads(message.data))
                                    except (ValueError, TypeError, AttributeError):
                                        continue
                                elif message.type == aiohttp.WSMsgType.BINARY:
                                    try:
                                        self.handle_binary(bytes(message.data))
                                    except Exception:
                                        continue
                                elif message.type in {
                                    aiohttp.WSMsgType.ERROR,
                                    aiohttp.WSMsgType.CLOSED,
                                }:
                                    break
                        finally:
                            self.connected = False
                            # 仅在稳定连接超过 5 秒后重置退避，避免服务端秒断触发 1s 重连风暴
                            if time.monotonic() - connected_at >= 5.0:
                                delay = 1
                except (aiohttp.ClientError, OSError, TimeoutError):
                    pass
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    async def wait(self, pid: str, seconds: float) -> None:
        self._ensure_fields()
        signal = self.signals.setdefault(pid, asyncio.Event())
        # Events which arrived before waiting must still wake the first history check.
        state = self.states.get(pid, {})
        if state.get("event") in _TERMINAL_EVENTS or (
            state.get("event") == "executing" and state.get("node") is None
        ):
            await asyncio.sleep(min(seconds, 0.2))
            return
        try:
            async with asyncio.timeout(seconds):
                await signal.wait()
        except TimeoutError:
            pass
        finally:
            signal.clear()

    def forget(self, pid: str) -> None:
        self._ensure_fields()
        self.signals.pop(pid, None)

    async def close(self) -> None:
        self._ensure_fields()
        self.connected = False
        task = getattr(self, "task", None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.signals.clear()
