"""ComfyUI 纯异步 HTTP 传输层（Layer 1）。

职责：
- 封装 httpx.AsyncClient（trust_env=True、可配置请求头如 comfy-user）
- 统一连接级瞬时异常重试（ZeroTier 抖动防护）
- POST /prompt 严格禁止 ReadTimeout 重试并抛出 SubmitUncertainError
- 完整解析 HTTP 400 node_errors 结构（不截断为 3 条）
- 覆盖 ComfyUI 全量核心与现代 HTTP 路由
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
from typing import Any
from urllib.parse import quote

import httpx

from astrbot.api import logger

# ZeroTier 虚拟局域网偶尔抽风（瞬时丢包/路径切换），这类连接级异常可安全重试：
# - ConnectError/ConnectTimeout：TCP 连接未建立，请求肯定没发出去，重试无副作用
# - ReadTimeout/RemoteProtocolError：GET 幂等可重试；但 POST /prompt 绝不对 ReadTimeout 重试
RETRYABLE_EXC: tuple[type[Exception], ...] = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ReadTimeout,
    httpx.RemoteProtocolError,
)
SUBMIT_RETRYABLE_EXC: tuple[type[Exception], ...] = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
)
RETRY_ATTEMPTS = 3
RETRY_BACKOFF = 0.8


class ComfyTransportError(RuntimeError):
    """ComfyUI 传输层通用异常。"""


class SubmitUncertainError(ComfyTransportError):
    """POST /prompt 发生 ReadTimeout，服务端可能已接收任务，严禁自动重试。"""


class PromptValidationError(ComfyTransportError):
    """POST /prompt 返回 HTTP 400/非 200 校验错误，携带完整结构化 node_errors。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 400,
        error: dict[str, Any] | None = None,
        node_errors: list[dict[str, Any]] | None = None,
        raw_body: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error = error or {}
        self.node_errors = node_errors or []
        self.raw_body = raw_body or {}


def parse_node_errors(body: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """完整解析 ComfyUI POST /prompt 的 {"error": ..., "node_errors": ...} 响应体。"""
    if not isinstance(body, dict):
        return {}, []
    raw_err = body.get("error")
    top_error: dict[str, Any] = dict(raw_err) if isinstance(raw_err, dict) else (
        {"message": str(raw_err)} if raw_err else {}
    )
    raw_nodes = body.get("node_errors")
    parsed_nodes: list[dict[str, Any]] = []
    if isinstance(raw_nodes, dict):
        for nid, detail in raw_nodes.items():
            if not isinstance(detail, dict):
                continue
            item_errors: list[dict[str, Any]] = []
            for err in detail.get("errors") or []:
                if not isinstance(err, dict):
                    continue
                extra_info = err.get("extra_info")
                extra_dict = dict(extra_info) if isinstance(extra_info, dict) else {}
                item_errors.append(
                    {
                        "type": str(err.get("type") or ""),
                        "message": str(err.get("message") or ""),
                        "details": str(err.get("details") or ""),
                        "input_name": str(extra_dict.get("input_name") or ""),
                        "input_value": extra_dict.get("input_value"),
                        "extra_info": extra_dict,
                    }
                )
            parsed_nodes.append(
                {
                    "node_id": str(nid),
                    "class_type": str(detail.get("class_type") or ""),
                    "dependent_outputs": list(detail.get("dependent_outputs") or []),
                    "errors": item_errors,
                }
            )
    return top_error, parsed_nodes


def format_prompt_validation_error(
    status_code: int,
    top_error: dict[str, Any],
    node_errors: list[dict[str, Any]],
) -> str:
    """将结构化校验错误格式化为人类与 LLM 易读的错误摘要。"""
    msg = str(top_error.get("message") or f"ComfyUI 返回 HTTP {status_code}")
    parts: list[str] = []
    hints: list[str] = []
    for node in node_errors:
        nid = node.get("node_id") or "?"
        cls = node.get("class_type") or "?"
        for err in node.get("errors") or []:
            param = err.get("input_name") or err.get("details") or "?"
            bad = err.get("input_value")
            seg = f"节点{nid}({cls}) 参数「{param}」"
            if bad is not None:
                seg += f" 值「{str(bad)[:80]}」"
            seg += f": {err.get('message') or '?'}"
            parts.append(seg)
            if err.get("input_name") in (
                "unet_name",
                "ckpt_name",
                "lora_name",
                "vae_name",
                "clip_name",
            ):
                hints.append(
                    "用 comfyui_assets 查询模型或 LoRA，并检查当前工作流的加载节点是否支持该文件"
                )
    if parts:
        msg += "（" + "；".join(parts) + "）"
    if hints:
        msg += "。提示：" + "；".join(sorted(set(hints)))
    return msg


class ComfyTransport:
    """ComfyUI 异步 HTTP 传输封装。"""

    def __init__(
        self,
        base_url: str,
        *,
        request_timeout: float = 15.0,
        headers: dict[str, str] | None = None,
        comfy_user: str | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.request_timeout = max(0.1, float(request_timeout))
        merged_headers = dict(headers or {})
        if comfy_user and str(comfy_user).strip():
            merged_headers.setdefault("comfy-user", str(comfy_user).strip())
        self._headers = merged_headers
        self._client: httpx.AsyncClient | None = None
        self._closed = False

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=httpx.Timeout(
                    self.request_timeout,
                    connect=min(5.0, self.request_timeout),
                ),
                headers=self._headers or None,
                trust_env=True,
            )
        return self._client

    async def close(self) -> None:
        self._closed = True
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        data: Any = None,
        files: Any = None,
        timeout: float | httpx.Timeout | None = None,
        attempts: int = RETRY_ATTEMPTS,
        retry_exc: tuple[type[Exception], ...] = RETRYABLE_EXC,
        log_errors: bool = True,
        allow_not_found: bool = False,
        allow_status: set[int] | None = None,
        label: str = "",
    ) -> httpx.Response | None:
        """带退避重试的通用 HTTP 请求；仅对连接级/瞬时网络异常重试。"""
        last_exc: Exception | None = None
        attempt = 0
        allowed = set(allow_status or set())
        if allow_not_found:
            allowed.add(404)
        for attempt in range(1, max(1, attempts) + 1):
            if self._closed:
                return None
            try:
                resp = await self.client.request(
                    method,
                    path,
                    params=params,
                    json=json_body,
                    data=data,
                    files=files,
                    timeout=self.request_timeout if timeout is None else timeout,
                )
                if resp.status_code not in allowed:
                    resp.raise_for_status()
                return resp
            except retry_exc as e:
                last_exc = e
                if attempt < attempts:
                    await asyncio.sleep(RETRY_BACKOFF * 2 ** (attempt - 1))
                    continue
            except httpx.HTTPError as e:
                last_exc = e
                break
        if log_errors:
            where = f" {label}" if label else ""
            logger.error(
                f"[ComfyUIDirect] {method} {self.base_url}{path}{where} 失败 "
                f"({attempt} 次尝试): {last_exc}"
            )
        return None

    async def get_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
        attempts: int = RETRY_ATTEMPTS,
        allow_not_found: bool = False,
        allow_status: set[int] | None = None,
        log_errors: bool = True,
        label: str = "",
    ) -> tuple[Any, int]:
        """发送 GET 并解析 JSON，返回 (parsed_json_or_none, status_code)。网络失败返回 (None, 0)。"""
        resp = await self.request(
            "GET",
            path,
            params=params,
            timeout=timeout,
            attempts=attempts,
            allow_not_found=allow_not_found,
            allow_status=allow_status,
            log_errors=log_errors,
            label=label,
        )
        if resp is None:
            return None, 0
        if resp.status_code < 200 or resp.status_code >= 300:
            return None, resp.status_code
        try:
            return resp.json(), resp.status_code
        except ValueError as e:
            if log_errors:
                logger.warning(f"[ComfyUIDirect] GET {self.base_url}{path} 响应非 JSON: {e}")
            return None, resp.status_code

    # ------------------------------------------------------------------
    # Execution & Queue
    # ------------------------------------------------------------------

    async def post_prompt(
        self,
        payload: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """POST /prompt：仅在连接未建立时重试 1 次；ReadTimeout 抛 SubmitUncertainError；
        非 200 抛 PromptValidationError（含完整结构化 node_errors）。
        """
        if self._closed:
            raise ComfyTransportError("插件连接已关闭，请重新加载后确认任务状态。")
        submit_timeout = httpx.Timeout(
            max(self.request_timeout, 30.0) if timeout is None else timeout,
            connect=min(5.0, self.request_timeout),
        )
        last_err: Exception | None = None
        resp: httpx.Response | None = None
        for i in range(2):
            try:
                resp = await self.client.post("/prompt", json=payload, timeout=submit_timeout)
                last_err = None
                break
            except SUBMIT_RETRYABLE_EXC as e:
                last_err = e
                if i == 0:
                    logger.warning(
                        f"[ComfyUIDirect] POST /prompt 连接失败（ZeroTier 抽风?），重试: {e}"
                    )
                    await asyncio.sleep(1.2)
                    continue
            except httpx.ReadTimeout as e:
                logger.error(
                    f"[ComfyUIDirect] POST /prompt 响应超时，任务可能已提交，请查队列确认: {e}"
                )
                raise SubmitUncertainError(
                    "提交请求超时，任务可能已在 ComfyUI 排队，请先确认队列避免重复生成。"
                ) from e
            except httpx.HTTPError as e:
                last_err = e
                break

        if last_err is not None or resp is None:
            logger.error(f"[ComfyUIDirect] POST {self.base_url}/prompt 失败: {last_err}")
            raise ComfyTransportError(f"无法连接 ComfyUI（{self.base_url}）：{last_err}")

        if resp.status_code != 200:
            raw_body: dict[str, Any] = {}
            try:
                parsed = resp.json()
                if isinstance(parsed, dict):
                    raw_body = parsed
            except ValueError:
                pass
            top_error, node_errors = parse_node_errors(raw_body)
            msg = format_prompt_validation_error(resp.status_code, top_error, node_errors)
            logger.error(f"[ComfyUIDirect] 提交失败: {msg}")
            raise PromptValidationError(
                msg,
                status_code=resp.status_code,
                error=top_error,
                node_errors=node_errors,
                raw_body=raw_body,
            )

        try:
            data = resp.json()
        except ValueError as e:
            raise ComfyTransportError("ComfyUI 响应格式异常") from e
        if not isinstance(data, dict) or not data.get("prompt_id"):
            logger.error("[ComfyUIDirect] 未获取到 prompt_id")
            raise ComfyTransportError("ComfyUI 未返回 prompt_id")
        return data

    async def get_prompt_queue_depth(self) -> int | None:
        """GET /prompt -> 轻量级队列深度查询 (<5ms)。"""
        data, status = await self.get_json("/prompt", attempts=2, log_errors=False, label="队列深度")
        if status != 200 or not isinstance(data, dict):
            return None
        exec_info = data.get("exec_info")
        if not isinstance(exec_info, dict):
            return None
        raw = exec_info.get("queue_remaining")
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    async def get_queue(self) -> dict[str, Any] | None:
        data, _ = await self.get_json("/queue", label="队列状态")
        return data if isinstance(data, dict) else None

    async def post_queue(
        self,
        *,
        delete: list[str] | None = None,
        clear: bool = False,
    ) -> bool:
        body: dict[str, Any] = {}
        if clear:
            body["clear"] = True
        if delete:
            body["delete"] = list(delete)
        if not body:
            return True
        try:
            resp = await self.client.post("/queue", json=body)
            return resp.status_code == 200
        except httpx.HTTPError as e:
            logger.error(f"[ComfyUIDirect] POST /queue 失败: {e}")
            return False

    async def post_interrupt(
        self,
        prompt_id: str | None = None,
        *,
        verify_running: bool = False,
    ) -> bool:
        """POST /interrupt：带 prompt_id 定向中断；verify_running=True 时先校验运行态防误杀旧版服务端任务。"""
        if verify_running and prompt_id:
            queue = await self.get_queue()
            if isinstance(queue, dict):
                running = {
                    str(item[1])
                    for item in (queue.get("queue_running") or [])
                    if isinstance(item, (list, tuple)) and len(item) > 1
                }
                if prompt_id not in running:
                    return False
        try:
            resp = await self.client.post(
                "/interrupt",
                json={"prompt_id": prompt_id} if prompt_id else {},
            )
            return resp.status_code == 200
        except httpx.HTTPError as e:
            logger.error(f"[ComfyUIDirect] 中断请求失败: {e}")
            return False

    async def post_free(
        self,
        *,
        unload_models: bool = True,
        free_memory: bool = True,
    ) -> bool:
        body: dict[str, Any] = {}
        if unload_models:
            body["unload_models"] = True
        if free_memory:
            body["free_memory"] = True
        try:
            resp = await self.client.post("/free", json=body)
            return resp.status_code == 200
        except httpx.HTTPError as e:
            logger.error(f"[ComfyUIDirect] 释放显存失败: {e}")
            return False

    # ------------------------------------------------------------------
    # History & Jobs API
    # ------------------------------------------------------------------

    async def get_history(
        self,
        prompt_id: str | None = None,
        *,
        max_items: int | None = None,
        offset: int | None = None,
        allow_status: set[int] | None = None,
    ) -> tuple[dict[str, Any] | None, int]:
        if prompt_id:
            data, status = await self.get_json(
                f"/history/{quote(str(prompt_id), safe='')}",
                allow_status=allow_status,
                label=f"历史 {prompt_id}",
            )
            return (data if isinstance(data, dict) else None), status
        params: dict[str, Any] = {}
        if max_items is not None:
            params["max_items"] = max(1, int(max_items))
        if offset is not None and int(offset) > 0:
            params["offset"] = int(offset)
        data, status = await self.get_json(
            "/history",
            params=params or None,
            allow_status=allow_status,
            label="历史记录",
        )
        return (data if isinstance(data, dict) else None), status

    async def post_history(
        self,
        *,
        delete: list[str] | None = None,
        clear: bool = False,
    ) -> bool:
        body: dict[str, Any] = {}
        if clear:
            body["clear"] = True
        if delete:
            body["delete"] = list(delete)
        if not body:
            return True
        try:
            resp = await self.client.post("/history", json=body)
            return resp.status_code == 200
        except httpx.HTTPError as e:
            logger.error(f"[ComfyUIDirect] POST /history 失败: {e}")
            return False

    async def get_jobs(
        self,
        *,
        status: str | None = None,
        workflow_id: str | None = None,
        output_type: str | None = None,
        sort_by: str | None = None,
        sort_order: str | None = None,
        limit: int = 50,
        offset: int = 0,
        ids: list[str] | None = None,
    ) -> tuple[dict[str, Any] | list[Any] | None, int]:
        params: dict[str, Any] = {
            "limit": max(1, min(1000, int(limit))),
            "offset": max(0, int(offset)),
        }
        if status:
            params["status"] = status
        if workflow_id:
            params["workflow_id"] = workflow_id
        if output_type:
            params["output_type"] = output_type
        if sort_by:
            params["sort_by"] = sort_by
        if sort_order:
            params["sort_order"] = sort_order
        if ids:
            params["ids"] = ",".join(str(x) for x in ids)
        return await self.get_json(
            "/api/jobs",
            params=params,
            attempts=1,
            allow_not_found=True,
            allow_status={404, 405, 501},
            log_errors=False,
            label="Jobs列表",
        )

    async def get_job(self, job_id: str) -> tuple[dict[str, Any] | None, int]:
        data, code = await self.get_json(
            f"/api/jobs/{quote(str(job_id), safe='')}",
            attempts=1,
            allow_not_found=True,
            allow_status={404, 405, 501},
            log_errors=False,
            label=f"Job {job_id}",
        )
        return (data if isinstance(data, dict) else None), code

    async def cancel_job(self, job_id: str) -> tuple[bool, int]:
        resp = await self.request(
            "POST",
            f"/api/jobs/{quote(str(job_id), safe='')}/cancel",
            attempts=1,
            allow_not_found=True,
            allow_status={404, 405, 501},
            log_errors=False,
            label=f"取消Job {job_id}",
        )
        if resp is None:
            return False, 0
        return (200 <= resp.status_code < 300), resp.status_code

    # ------------------------------------------------------------------
    # Discovery, Introspection & Capabilities
    # ------------------------------------------------------------------

    async def get_system_stats(self, *, timeout: float | None = None) -> dict[str, Any] | None:
        data, _ = await self.get_json("/system_stats", timeout=timeout, label="系统状态")
        return data if isinstance(data, dict) else None

    async def get_features(self) -> tuple[dict[str, Any] | None, int]:
        data, code = await self.get_json(
            "/features",
            attempts=1,
            allow_not_found=True,
            allow_status={404, 405},
            log_errors=False,
            label="服务端特性",
        )
        return (data if isinstance(data, dict) else None), code

    async def get_extensions(self) -> tuple[list[str] | None, int]:
        data, code = await self.get_json(
            "/extensions",
            attempts=1,
            allow_not_found=True,
            allow_status={404, 405},
            log_errors=False,
            label="扩展列表",
        )
        return (data if isinstance(data, list) else None), code

    async def get_embeddings(self) -> list[str] | None:
        data, code = await self.get_json(
            "/embeddings",
            attempts=1,
            log_errors=False,
            label="Embeddings",
        )
        return data if code == 200 and isinstance(data, list) else None

    async def get_models(self) -> tuple[list[str] | None, int]:
        data, code = await self.get_json(
            "/models",
            attempts=1,
            allow_not_found=True,
            allow_status={404, 405},
            log_errors=False,
            label="模型目录列表",
        )
        return (data if isinstance(data, list) else None), code

    async def get_models_folder(self, folder: str) -> tuple[list[Any] | None, int]:
        data, code = await self.get_json(
            f"/models/{quote(folder, safe='')}",
            allow_not_found=True,
            label=f"列模型 {folder}",
        )
        return (data if isinstance(data, list) else None), code

    async def get_experiment_models(
        self, folder: str | None = None
    ) -> tuple[list[Any] | None, int]:
        path = (
            f"/api/experiment/models/{quote(folder, safe='')}"
            if folder
            else "/api/experiment/models"
        )
        data, code = await self.get_json(
            path,
            attempts=1,
            allow_not_found=True,
            allow_status={404, 405, 501},
            log_errors=False,
            label=f"实验模型列表 {folder or 'root'}",
        )
        return (data if isinstance(data, list) else None), code

    async def get_view_metadata(
        self, folder: str, filename: str
    ) -> tuple[dict[str, Any] | None, int]:
        data, code = await self.get_json(
            f"/view_metadata/{quote(folder, safe='')}",
            params={"filename": filename},
            attempts=1,
            allow_not_found=True,
            log_errors=False,
            label=f"模型元数据 {folder}/{filename}",
        )
        return (data if isinstance(data, dict) else None), code

    async def get_object_info(
        self,
        node_class: str | None = None,
        *,
        timeout: float | None = None,
        attempts: int = 1,
    ) -> tuple[dict[str, Any] | None, int]:
        if node_class:
            data, code = await self.get_json(
                f"/object_info/{quote(node_class, safe='')}",
                timeout=timeout,
                attempts=attempts,
                allow_not_found=True,
                log_errors=False,
                label=f"节点定义 {node_class}",
            )
            return (data if isinstance(data, dict) else None), code
        data, code = await self.get_json(
            "/object_info",
            timeout=max(self.request_timeout, 45.0) if timeout is None else timeout,
            attempts=attempts,
            label="节点定义",
        )
        return (data if isinstance(data, dict) else None), code

    # ------------------------------------------------------------------
    # Media Upload / View / Mask
    # ------------------------------------------------------------------

    async def upload_image(
        self,
        data: bytes,
        filename: str,
        *,
        subfolder: str = "",
        image_type: str = "input",
        overwrite: bool = True,
    ) -> tuple[dict[str, str] | None, str | None]:
        """POST /upload/image，返回 ({name, subfolder, type, ref}, err)。"""
        mime_type, _ = mimetypes.guess_type(filename)
        if not mime_type or not mime_type.startswith("image/"):
            return None, "只允许上传图片文件（png/jpg/jpeg/webp/gif 等）"
        upload_timeout = httpx.Timeout(
            max(self.request_timeout, 30.0),
            connect=min(5.0, self.request_timeout),
        )
        form_data: dict[str, str] = {"overwrite": "true" if overwrite else "false"}
        if subfolder:
            form_data["subfolder"] = subfolder
        if image_type and image_type != "input":
            form_data["type"] = image_type
        try:
            resp = await self.client.post(
                "/upload/image",
                files={"image": (filename, data, mime_type)},
                data=form_data,
                timeout=upload_timeout,
            )
        except httpx.HTTPError as e:
            logger.error(f"[ComfyUIDirect] 上传图片失败: {e}")
            return None, f"上传失败：{e}"
        if resp.status_code != 200:
            return None, f"ComfyUI 返回 HTTP {resp.status_code}"
        try:
            body = resp.json()
        except ValueError:
            return None, "ComfyUI 响应格式异常"
        if not isinstance(body, dict):
            return None, "ComfyUI 响应格式异常"
        name = str(body.get("name") or "").strip()
        sub = str(body.get("subfolder") or "").strip().strip("/")
        kind = str(body.get("type") or image_type or "input").strip()
        if not name:
            # 兼容旧测试仅返回 subfolder 的畸形响应
            fallback = str(body.get("subfolder") or "").strip()
            if not fallback:
                return None, "ComfyUI 未返回文件名"
            return {"name": fallback, "subfolder": "", "type": kind, "ref": fallback}, None
        ref = f"{sub}/{name}" if sub else name
        return {"name": name, "subfolder": sub, "type": kind, "ref": ref}, None

    async def upload_mask(
        self,
        mask_data: bytes,
        filename: str,
        original_ref: dict[str, Any],
        *,
        subfolder: str = "",
        image_type: str = "input",
        overwrite: bool = True,
    ) -> tuple[dict[str, str] | None, str | None]:
        """POST /upload/mask：上传 RGBA 蒙版并与服务端原图合并 alpha 通道。"""
        upload_timeout = httpx.Timeout(
            max(self.request_timeout, 30.0),
            connect=min(5.0, self.request_timeout),
        )
        form_data: dict[str, str] = {
            "original_ref": json.dumps(original_ref, ensure_ascii=False),
            "overwrite": "true" if overwrite else "false",
            "type": image_type or "input",
        }
        if subfolder:
            form_data["subfolder"] = subfolder
        try:
            resp = await self.client.post(
                "/upload/mask",
                files={"image": (filename, mask_data, "image/png")},
                data=form_data,
                timeout=upload_timeout,
            )
        except httpx.HTTPError as e:
            logger.error(f"[ComfyUIDirect] 上传蒙版失败: {e}")
            return None, f"上传蒙版失败：{e}"
        if resp.status_code != 200:
            return None, f"ComfyUI 返回 HTTP {resp.status_code}"
        try:
            body = resp.json()
        except ValueError:
            return None, "ComfyUI 响应格式异常"
        if not isinstance(body, dict) or not body.get("name"):
            return None, "ComfyUI 未返回蒙版文件名"
        name = str(body["name"]).strip()
        sub = str(body.get("subfolder") or "").strip().strip("/")
        kind = str(body.get("type") or image_type or "input").strip()
        ref = f"{sub}/{name}" if sub else name
        return {"name": name, "subfolder": sub, "type": kind, "ref": ref}, None

    async def view_file(
        self,
        filename: str,
        *,
        subfolder: str = "",
        image_type: str = "output",
        preview: str | None = None,
        channel: str | None = None,
        rand: str | None = None,
    ) -> bytes | None:
        """GET /view：下载原图、缩略图预览（webp;75/jpeg;80）或单通道（rgb/a）。"""
        params: dict[str, str] = {"filename": filename, "type": image_type}
        if subfolder:
            params["subfolder"] = subfolder
        if preview:
            params["preview"] = preview
        if channel:
            params["channel"] = channel
        if rand:
            params["rand"] = rand
        resp = await self.request(
            "GET",
            "/view",
            params=params,
            timeout=max(self.request_timeout, 30.0),
            label=f"下载 {filename}",
        )
        return resp.content if resp is not None else None

    # ------------------------------------------------------------------
    # Userdata, Workflow Templates, Node Replacements & Internal Logs
    # ------------------------------------------------------------------

    async def list_userdata(
        self,
        directory: str = "workflows/",
        *,
        recurse: bool = True,
        full_info: bool = True,
        use_v2: bool = True,
    ) -> tuple[list[Any] | None, int]:
        path = "/api/v2/userdata" if use_v2 else "/api/userdata"
        params = {
            "dir": directory,
            "recurse": "true" if recurse else "false",
            "full_info": "true" if full_info else "false",
        }
        data, code = await self.get_json(
            path,
            params=params,
            attempts=1,
            allow_not_found=True,
            allow_status={404, 405, 501},
            log_errors=False,
            label=f"列出userdata {directory}",
        )
        return (data if isinstance(data, list) else None), code

    async def get_userdata(self, file_path: str) -> tuple[bytes | None, int]:
        encoded = quote(file_path.lstrip("/"), safe="")
        resp = await self.request(
            "GET",
            f"/api/userdata/{encoded}",
            attempts=1,
            allow_not_found=True,
            allow_status={404, 405, 501},
            log_errors=False,
            label=f"读取userdata {file_path}",
        )
        if resp is None:
            return None, 0
        if 200 <= resp.status_code < 300:
            return resp.content, resp.status_code
        return None, resp.status_code

    async def get_workflow_templates(self) -> tuple[dict[str, Any] | None, int]:
        data, code = await self.get_json(
            "/api/workflow_templates",
            attempts=1,
            allow_not_found=True,
            allow_status={404, 405, 501},
            log_errors=False,
            label="工作流模板",
        )
        return (data if isinstance(data, dict) else None), code

    async def get_node_replacements(self) -> tuple[dict[str, Any] | None, int]:
        data, code = await self.get_json(
            "/api/node_replacements",
            attempts=1,
            allow_not_found=True,
            allow_status={404, 405, 501},
            log_errors=False,
            label="节点替换表",
        )
        return (data if isinstance(data, dict) else None), code

    async def get_internal_logs_raw(self) -> tuple[dict[str, Any] | None, int]:
        data, code = await self.get_json(
            "/internal/logs/raw",
            attempts=1,
            allow_not_found=True,
            allow_status={403, 404, 405, 501},
            log_errors=False,
            label="服务端日志",
        )
        return (data if isinstance(data, dict) else None), code
