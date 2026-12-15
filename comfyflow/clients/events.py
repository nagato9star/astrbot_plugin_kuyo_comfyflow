"""One reconnecting ComfyUI event connection; history remains the result authority."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections import OrderedDict


_TERMINAL_EVENTS = {
    "execution_success",
    "execution_error",
    "execution_interrupted",
}


class ExecutionEvents:
    def __init__(self, base_url: str, request_timeout: float) -> None:
        self.url = (
            base_url.replace("http://", "ws://", 1).replace("https://", "wss://", 1)
            + "/ws"
        )
        self.client_id = uuid.uuid4().hex
        self.request_timeout = request_timeout
        self.signals: dict[str, asyncio.Event] = {}
        self.states: OrderedDict[str, dict] = OrderedDict()
        self.connected = False
        self.task = asyncio.create_task(self._listen())

    def wake(self, pid: str) -> None:
        signal = self.signals.get(pid)
        if signal is not None:
            signal.set()

    def wake_all(self) -> None:
        for signal in list(self.signals.values()):
            signal.set()

    def handle(self, message: dict) -> None:
        kind, data = message.get("type"), message.get("data")
        if not isinstance(data, dict):
            return
        if kind == "status":
            remaining = (
                (data.get("status") or {}).get("exec_info") or {}
            ).get("queue_remaining")
            if remaining == 0:
                self.wake_all()
            return
        pid_raw = data.get("prompt_id")
        if not pid_raw:
            if kind == "executing" and data.get("node") is None:
                self.wake_all()
            return
        pid = str(pid_raw)
        if kind not in {
            "execution_start",
            "progress",
            "executing",
            "execution_success",
            "execution_error",
            "execution_interrupted",
        }:
            return
        previous = self.states.get(pid)
        # 避免 ComfyUI 报错/中断后紧跟的 executing(node=None) 覆盖掉终态错误信息
        if not (
            previous is not None
            and previous.get("event") in _TERMINAL_EVENTS
            and kind not in _TERMINAL_EVENTS
        ):
            self.states[pid] = {"event": kind, **data}
            self.states.move_to_end(pid)
            while len(self.states) > 128:
                self.states.popitem(last=False)
        if kind in _TERMINAL_EVENTS or (kind == "executing" and data.get("node") is None):
            self.wake(pid)

    async def _listen(self) -> None:
        try:
            import aiohttp
        except ImportError:
            return  # A missing optional transport leaves HTTP polling usable.
        delay = 1
        async with aiohttp.ClientSession(trust_env=True) as session:
            while True:
                try:
                    async with asyncio.timeout(min(self.request_timeout, 5)):
                        socket = await session.ws_connect(
                            self.url, params={"clientId": self.client_id}, heartbeat=20
                        )
                    async with socket:
                        self.connected = True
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
        signal = self.signals.setdefault(pid, asyncio.Event())
        # Events which arrived before waiting must still wake the first history check.
        state = self.states.get(pid, {})
        if state.get("event") in {
            "execution_success",
            "execution_error",
            "execution_interrupted",
        } or (state.get("event") == "executing" and state.get("node") is None):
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
        self.signals.pop(pid, None)

    async def close(self) -> None:
        self.connected = False
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        self.signals.clear()
