"""ComfyUI 高层客户端：委托 Transport / CapabilityDetector / ExecutionEvents 并维护资源缓存。

2026-12-27 Layer 1 重构：
- HTTP 传输、重试与结构化 400 校验错误下沉至 ComfyTransport (transport.py)
- /features、/extensions、/models 与懒惰 404 能力探测下沉至 CapabilityDetector (capabilities.py)
- 全协议 WebSocket（progress_state / executed / feature_flags / 二进制预览帧 / crystools）由 ExecutionEvents (events.py) 承载
- 全面支持单节点 /object_info/{node_class}、/api/jobs、/api/userdata、/api/workflow_templates、
  /api/node_replacements、/upload/mask、/view?preview=...&channel=...、rgthree 回退与 Civitai 哈希精确查询
- 保持所有既有公开方法与测试契约 100% 向后兼容
"""

from __future__ import annotations

import asyncio
import copy
import json
import mimetypes
import struct
import time
from pathlib import Path, PurePosixPath
from typing import Any, Iterable
from urllib.parse import quote

import httpx

from astrbot.api import logger
from ..resources.catalog import infer_family
from ..resources.lora_metadata import (
    MODEL_EXTS,
    civitai_item_metadata,
    extract_trigger_words,
    index_lora_manager_items,
    lora_key_variants,
    normalize_lora_metadata,
)
from ..resources.model_inventory import model_metadata, model_names, node_resource_snapshot
from .capabilities import CapabilityDetector
from .transport import (
    RETRYABLE_EXC,
    RETRY_ATTEMPTS,
    RETRY_BACKOFF,
    SUBMIT_RETRYABLE_EXC,
    ComfyTransport,
    ComfyTransportError,
    PromptValidationError,
    SubmitUncertainError,
)

# /models 使用注册分类名。旧版 ComfyUI 使用 unet 与 clip。
_LEGACY_MODEL_FOLDERS = {"unet": "diffusion_models", "clip": "text_encoders"}

LORA_MANAGER_NEGATIVE_RETRY_SECONDS = 60.0
CIVITAI_LORA_CACHE_SECONDS = 24 * 60 * 60
CACHE_SCHEMA_VERSION = 6

DEFAULT_SAMPLERS: tuple[str, ...] = (
    "euler",
    "euler_ancestral",
    "heun",
    "dpm_2",
    "dpm_2_ancestral",
    "lms",
    "dpm_fast",
    "dpm_adaptive",
    "dpmpp_2s_ancestral",
    "dpmpp_sde",
    "dpmpp_2m",
    "dpmpp_2m_sde",
    "dpmpp_3m_sde",
    "ddim",
    "uni_pc",
    "res_multistep",
    "er_sde",
)
DEFAULT_SCHEDULERS: tuple[str, ...] = (
    "normal",
    "karras",
    "exponential",
    "sgm_uniform",
    "simple",
    "ddim_uniform",
    "beta",
    "linear_quadratic",
    "kl_optimal",
)


def safe_output_path(output_dir: Path, filename: str) -> Path:
    """Return a path confined to output_dir, even if ComfyUI returns a path-like name."""
    name = PurePosixPath(str(filename).replace("\\", "/")).name
    if not name or name in (".", ".."):
        raise ValueError("ComfyUI 返回了无效输出文件名")
    root = output_dir.resolve()
    target = (root / name).resolve()
    if target.parent != root:
        raise ValueError("ComfyUI 输出文件名越界")
    return target


def image_media_type(content: bytes, filename: str = "") -> str:
    """根据文件魔数返回 data URL 使用的图片 MIME。"""
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    mime_type, _ = mimetypes.guess_type(filename)
    return mime_type if mime_type and mime_type.startswith("image/") else "application/octet-stream"


def image_dimensions(content: bytes) -> tuple[int, int] | None:
    """Read width/height from the image formats accepted by comfyui_edit."""
    if content.startswith(b"\x89PNG\r\n\x1a\n") and len(content) >= 24:
        width, height = struct.unpack_from(">II", content, 16)
        return (width, height) if width and height else None
    if content.startswith((b"GIF87a", b"GIF89a")) and len(content) >= 10:
        width, height = struct.unpack_from("<HH", content, 6)
        return (width, height) if width and height else None
    if content.startswith(b"\xff\xd8\xff"):
        sof_markers = {
            0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
            0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
        }
        offset = 2
        while offset + 4 <= len(content):
            if content[offset] != 0xFF:
                offset += 1
                continue
            while offset < len(content) and content[offset] == 0xFF:
                offset += 1
            if offset >= len(content):
                break
            marker = content[offset]
            offset += 1
            if marker in {0xD8, 0xD9, 0x01} or 0xD0 <= marker <= 0xD7:
                continue
            if offset + 2 > len(content):
                break
            segment_size = struct.unpack_from(">H", content, offset)[0]
            if segment_size < 2 or offset + segment_size > len(content):
                break
            if marker in sof_markers and segment_size >= 7:
                height, width = struct.unpack_from(">HH", content, offset + 3)
                return (width, height) if width and height else None
            offset += segment_size
    if len(content) >= 30 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        offset = 12
        while offset + 8 <= len(content):
            chunk_type = content[offset : offset + 4]
            chunk_size = struct.unpack_from("<I", content, offset + 4)[0]
            start = offset + 8
            end = start + chunk_size
            if end > len(content):
                break
            data = content[start:end]
            if chunk_type == b"VP8X" and len(data) >= 10:
                width = 1 + int.from_bytes(data[4:7], "little")
                height = 1 + int.from_bytes(data[7:10], "little")
                return (width, height) if width and height else None
            if chunk_type == b"VP8 " and len(data) >= 10 and data[3:6] == b"\x9d\x01\x2a":
                width = struct.unpack_from("<H", data, 6)[0] & 0x3FFF
                height = struct.unpack_from("<H", data, 8)[0] & 0x3FFF
                return (width, height) if width and height else None
            if chunk_type == b"VP8L" and len(data) >= 5 and data[0] == 0x2F:
                b1, b2, b3, b4 = data[1:5]
                width = 1 + ((b2 & 0x3F) << 8) + b1
                height = 1 + ((b4 & 0x0F) << 10) + (b3 << 2) + ((b2 & 0xC0) >> 6)
                return (width, height) if width and height else None
            offset = end + (chunk_size & 1)
    return None


def extract_combo_options(spec: Any) -> list[Any]:
    """从 /object_info 输入规格中提取枚举选项，同时兼容旧版 [[...], {...}] 与 V3 ['COMBO', {'options': [...]}]。"""
    if not isinstance(spec, (list, tuple)) or not spec:
        return []
    first = spec[0]
    if isinstance(first, list):
        return list(first)
    if first == "COMBO" and len(spec) >= 2 and isinstance(spec[1], dict):
        opts = spec[1].get("options")
        if isinstance(opts, list):
            return list(opts)
    return []


def extract_history_outputs(outputs: Any) -> dict[str, list[Any]]:
    """统一提取历史输出中的 images / gifs / videos / audio / text。"""
    result: dict[str, list[Any]] = {
        "images": [],
        "gifs": [],
        "videos": [],
        "audio": [],
        "text": [],
    }
    if not isinstance(outputs, dict):
        return result
    for node_id, node_out in outputs.items():
        if not isinstance(node_out, dict):
            continue
        for media_key in ("images", "gifs", "videos", "audio"):
            items = node_out.get(media_key)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and item.get("filename"):
                        result[media_key].append({"node_id": str(node_id), **item})
        texts = node_out.get("text")
        if isinstance(texts, list):
            for text_item in texts:
                if isinstance(text_item, str) and text_item.strip():
                    result["text"].append({"node_id": str(node_id), "text": text_item})
        elif isinstance(texts, str) and texts.strip():
            result["text"].append({"node_id": str(node_id), "text": texts})
    return result


def extract_history_timing(status: Any) -> dict[str, Any]:
    """从 ComfyUI history status.messages 中提取执行起止时间、耗时与缓存命中节点。"""
    out: dict[str, Any] = {
        "started_at": None,
        "finished_at": None,
        "duration_ms": None,
        "cached_nodes": [],
    }
    if not isinstance(status, dict):
        return out
    messages = status.get("messages")
    if not isinstance(messages, list):
        return out
    cached: list[str] = []
    for item in messages:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        event = str(item[0] or "")
        data = item[1] if isinstance(item[1], dict) else {}
        ts = data.get("timestamp")
        if event == "execution_start" and isinstance(ts, (int, float)):
            out["started_at"] = int(ts)
        elif event in {"execution_success", "execution_error", "execution_interrupted"} and isinstance(ts, (int, float)):
            out["finished_at"] = int(ts)
        elif event == "execution_cached" and isinstance(data.get("nodes"), list):
            for nid in data["nodes"]:
                s_nid = str(nid)
                if s_nid not in cached:
                    cached.append(s_nid)
    out["cached_nodes"] = cached
    if (
        isinstance(out["started_at"], int)
        and isinstance(out["finished_at"], int)
        and out["finished_at"] >= out["started_at"]
    ):
        out["duration_ms"] = out["finished_at"] - out["started_at"]
    return out


def execution_error_message(status: Any, fallback: str = "执行出错") -> str:
    """从 ComfyUI ExecutionStatus.messages 提取节点级错误或中断原因。"""
    if not isinstance(status, dict):
        return fallback

    plain_message = ""
    messages = status.get("messages")
    if isinstance(messages, list):
        for item in reversed(messages):
            event = ""
            data: dict = {}
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                event = str(item[0] or "")
                data = item[1] if isinstance(item[1], dict) else {}
            elif isinstance(item, dict):
                event = str(item.get("type") or item.get("event") or "")
                nested = item.get("data")
                data = nested if isinstance(nested, dict) else item
            elif isinstance(item, str) and item.strip() and not plain_message:
                plain_message = item.strip()
                continue

            node_id = str(data.get("node_id") or "").strip()
            node_type = str(data.get("node_type") or data.get("class_type") or "").strip()
            node = f"节点 {node_id}" if node_id else ""
            if node_type:
                node = f"{node} ({node_type})" if node else f"节点类型 {node_type}"

            if event == "execution_interrupted":
                return f"执行已中断（{node}）" if node else "执行已中断"
            if event == "execution_error" or data.get("exception_message"):
                detail = str(
                    data.get("exception_message")
                    or data.get("message")
                    or data.get("exception_type")
                    or fallback
                ).strip()
                detail = " ".join(detail.splitlines())[:800]
                error_type = str(data.get("exception_type") or "").strip()
                if error_type and error_type not in detail:
                    detail = f"{error_type}: {detail}"
                return f"{node}：{detail}" if node else detail

    legacy = str(status.get("message") or "").strip()
    return legacy or plain_message or fallback


def _civitai_version_to_metadata(version: dict[str, Any]) -> dict[str, Any]:
    """将 Civitai /api/v1/model-versions/by-hash/{hash} 响应转为统一元数据格式。"""
    model = version.get("model")
    model = model if isinstance(model, dict) else {}
    return {
        "_source": "civitai_hash",
        "model_name": model.get("name") or version.get("name") or "",
        "base_model": version.get("baseModel") or "",
        "modelDescription": model.get("description") or version.get("description") or "",
        "tags": model.get("tags") or [],
        "civitai": {
            "type": model.get("type") or "",
            "baseModel": version.get("baseModel") or "",
            "trainedWords": version.get("trainedWords") or [],
            "description": version.get("description") or "",
            "model": model,
        },
    }


def _normalize_rgthree_lora_info(data: dict[str, Any]) -> dict[str, Any]:
    """解析 rgthree /rgthree/api/loras/info 响应，提取触发词、推荐权重与说明。"""
    if not isinstance(data, dict):
        return {}
    raw = data.get("data") if isinstance(data.get("data"), dict) else data
    if not isinstance(raw, dict):
        return {}
    triggers: list[str] = []
    for key in ("trainedWords", "trained_words", "trigger_words"):
        val = raw.get(key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, dict) and item.get("word"):
                    triggers.append(str(item["word"]).strip())
                elif isinstance(item, str) and item.strip():
                    triggers.append(item.strip())
        elif isinstance(val, str) and val.strip():
            triggers.extend(t.strip() for t in val.split(",") if t.strip())
    usage_tips: dict[str, Any] = {}
    for wkey in ("strengthMin", "strengthMax", "strength", "recommended_weight"):
        if raw.get(wkey) is not None:
            usage_tips[wkey] = raw[wkey]
    out: dict[str, Any] = {"_source": "rgthree"}
    if triggers:
        out["trainedWords"] = list(dict.fromkeys(triggers))
    if raw.get("baseModel") or raw.get("base_model"):
        out["base_model"] = raw.get("baseModel") or raw.get("base_model")
    if raw.get("name") or raw.get("modelName"):
        out["model_name"] = raw.get("name") or raw.get("modelName")
    if raw.get("description") or raw.get("userNote"):
        out["description"] = raw.get("description") or raw.get("userNote")
    if raw.get("userNote"):
        out["notes"] = raw.get("userNote")
    if usage_tips:
        out["usage_tips"] = usage_tips
    return out


class ComfyUIClient:
    """封装与 ComfyUI 的全部 HTTP / WebSocket 交互与资源缓存。"""

    def __init__(
        self,
        host: str,
        port: int,
        timeout: float = 300.0,
        cache_file: Path | None = None,
        cache_ttl: int = 600,
        lora_manager_enabled: bool = True,
        request_timeout: float = 15.0,
        events_enabled: bool = False,
        *,
        headers: dict[str, str] | None = None,
        comfy_user: str | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.base_url = f"http://{host}:{port}"
        self.timeout = timeout
        self.request_timeout = max(0.1, float(request_timeout))
        self.events_enabled = events_enabled
        self.cache_file = cache_file
        self.cache_ttl = cache_ttl
        self.lora_manager_enabled = bool(lora_manager_enabled)

        self.transport = ComfyTransport(
            self.base_url,
            request_timeout=self.request_timeout,
            headers=headers,
            comfy_user=comfy_user,
        )
        self.capabilities = CapabilityDetector(self.transport)

        self._lora_manager_available: bool | None = None
        self._lora_manager_checked_at = 0.0
        self._lora_manager_catalog_cache: dict[str, dict] | None = None
        self._lora_manager_catalog_at = 0.0
        self._lora_manager_catalog_lock = asyncio.Lock()
        self._lora_manager_checkpoints_cache: dict[str, dict] | None = None
        self._lora_manager_checkpoints_at = 0.0
        self._lora_manager_embeddings_cache: dict[str, dict] | None = None
        self._lora_manager_embeddings_at = 0.0

        # Civitai 只是最后的补全来源；按文件名或哈希缓存命中和未命中
        self._civitai_lora_cache: dict[str, tuple[float, dict | None]] = {}
        self._resource_lock = asyncio.Lock()

        # /object_info 缓存（全量与按类轻量缓存分离）
        self._object_info: dict | None = None
        self._object_info_at = 0.0
        self._object_info_slow_until = 0.0
        self._object_info_lock = asyncio.Lock()
        self._node_info_cache: dict[str, tuple[float, dict]] = {}

        self._memory_cache: dict | None = None
        self._cache_stamp = None
        self._metadata_task: asyncio.Task | None = None
        self._full_metadata_task: asyncio.Task | None = None
        self._warmup_task: asyncio.Task | None = None
        self._events = None
        self._closed_flag = False
        # 可选：civitai 客户端，用于本地 metadata 无触发词时在线回退
        self.civitai_client = None

    @property
    def _closed(self) -> bool:
        return self._closed_flag

    @_closed.setter
    def _closed(self, value: bool) -> None:
        self._closed_flag = bool(value)
        if hasattr(self, "transport") and self.transport is not None:
            self.transport._closed = bool(value)

    @property
    def _client(self) -> httpx.AsyncClient | None:
        return self.transport._client

    @_client.setter
    def _client(self, value: httpx.AsyncClient | None) -> None:
        self.transport._client = value

    @property
    def client(self) -> httpx.AsyncClient:
        return self.transport.client

    async def close(self) -> None:
        """关闭底层连接，插件卸载（terminate）时调用。"""
        self._closed = True
        tasks = [
            task
            for task in (
                getattr(self, "_metadata_task", None),
                getattr(self, "_full_metadata_task", None),
                getattr(self, "_warmup_task", None),
            )
            if task and not task.done()
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if getattr(self, "_events", None) is not None:
            await self._events.close()
        await self.transport.close()
        self._object_info = None
        self._node_info_cache.clear()
        self._lora_manager_catalog_cache = None
        self._lora_manager_checkpoints_cache = None
        self._lora_manager_embeddings_cache = None

    async def _request_with_retry(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
        timeout: float | None = None,
        attempts: int = RETRY_ATTEMPTS,
        retry_exc: tuple[type[Exception], ...] = RETRYABLE_EXC,
        log_errors: bool = True,
        allow_not_found: bool = False,
        label: str = "",
    ) -> httpx.Response | None:
        """向后兼容包装：委托给 ComfyTransport.request。"""
        return await self.transport.request(
            method,
            path,
            params=params,
            json_body=json_body,
            timeout=timeout,
            attempts=attempts,
            retry_exc=retry_exc,
            log_errors=log_errors,
            allow_not_found=allow_not_found,
            label=label,
        )

    async def _get(self, path: str, params: dict | None = None) -> Any:
        """GET（幂等，自动重试），失败返回 None。"""
        data, _ = await self.transport.get_json(path, params=params)
        return data

    # ------------------------------------------------------------------
    # Capabilities & Targeted Node Introspection (/object_info/{class})
    # ------------------------------------------------------------------

    async def probe_capabilities(self, *, force: bool = False) -> dict[str, Any]:
        """探测 /features、/extensions、/models 并返回能力摘要。"""
        return await self.capabilities.probe(force=force)

    async def discover_model_folders(self, *, force: bool = False) -> list[str]:
        """通过 GET /models 动态发现服务端注册的全部模型目录（404 自动回退默认列表）。"""
        await self.capabilities.probe(force=force)
        return self.capabilities.get_model_folders()

    async def get_node_info(
        self, node_class: str, *, refresh: bool = False
    ) -> dict[str, Any] | None:
        """按节点类名精准拉取 GET /object_info/{node_class}（<50ms，不触发全量 /object_info）。"""
        cls = str(node_class or "").strip()
        if not cls:
            return None
        ttl = max(int(self.cache_ttl or 600), 60)
        now = time.monotonic()

        if not refresh:
            cached = self._node_info_cache.get(cls)
            if cached is not None and (now - cached[0]) < ttl:
                return copy.deepcopy(cached[1])
            if (
                self._object_info is not None
                and cls in self._object_info
                and (now - self._object_info_at) < ttl
            ):
                info = self._object_info[cls]
                if isinstance(info, dict):
                    self._node_info_cache[cls] = (now, info)
                    return copy.deepcopy(info)

        data, status = await self.transport.get_object_info(cls, attempts=1)
        if status == 200 and isinstance(data, dict):
            info = data.get(cls)
            if isinstance(info, dict):
                self._node_info_cache[cls] = (time.monotonic(), info)
                return copy.deepcopy(info)
        return None

    async def get_nodes_info(
        self, node_classes: Iterable[str], *, refresh: bool = False
    ) -> dict[str, dict[str, Any]]:
        """并发拉取一组节点类的 /object_info/{node_class}（带 TTL 缓存，绝不阻塞全量拉取）。"""
        unique = list(dict.fromkeys(str(c).strip() for c in node_classes if str(c or "").strip()))
        if not unique:
            return {}
        sem = asyncio.Semaphore(8)
        results: dict[str, dict[str, Any]] = {}

        async def _fetch_one(cls: str) -> None:
            async with sem:
                info = await self.get_node_info(cls, refresh=refresh)
                if isinstance(info, dict):
                    results[cls] = info

        await asyncio.gather(*(_fetch_one(cls) for cls in unique))
        return results

    async def get_sampler_and_scheduler_options(self) -> dict[str, list[str]]:
        """从 /object_info/KSampler 动态获取采样器与调度器列表，失败回退安全默认值。"""
        info = await self.get_node_info("KSampler")
        samplers: list[str] = []
        schedulers: list[str] = []
        if isinstance(info, dict):
            required = (info.get("input") or {}).get("required") or {}
            samplers = [str(x) for x in extract_combo_options(required.get("sampler_name")) if str(x)]
            schedulers = [str(x) for x in extract_combo_options(required.get("scheduler")) if str(x)]
        return {
            "samplers": samplers or list(DEFAULT_SAMPLERS),
            "schedulers": schedulers or list(DEFAULT_SCHEDULERS),
        }

    async def get_object_info(self, force_refresh: bool = False) -> dict | None:
        async with self._object_info_lock:
            if (
                not force_refresh
                and self._object_info is not None
                and time.monotonic() - self._object_info_at < max(self.cache_ttl, 60)
            ):
                return self._object_info
            started = time.monotonic()
            # /object_info 在节点众多的 ComfyUI 上单次可能耗时 15-30s；单次宽容超时避免 3 次重试把服务端主线程彻底堵死
            data, _ = await self.transport.get_object_info(
                None,
                timeout=max(self.request_timeout, 45.0),
                attempts=1,
            )
            elapsed = time.monotonic() - started
            if isinstance(data, dict) and data:
                self._object_info = data
                self._object_info_at = time.monotonic()
                if elapsed >= 5.0:
                    self._object_info_slow_until = time.monotonic() + max(self.cache_ttl, 300)
                else:
                    self._object_info_slow_until = 0.0
                return self._object_info
            self._object_info_slow_until = time.monotonic() + 300.0
            return None if force_refresh else self._object_info

    async def ping(self, timeout: float = 5.0) -> bool:
        """轻量连通性探测（用于 WebUI 状态灯），ZeroTier 抽风时重试 2 次。"""
        for i in range(2):
            try:
                resp = await self.client.get("/system_stats", timeout=timeout)
                if resp.status_code == 200:
                    return True
            except RETRYABLE_EXC:
                if i == 0:
                    await asyncio.sleep(0.8)
                    continue
            except httpx.HTTPError:
                pass
            return False
        return False

    async def _get_object_info_cached(self) -> dict | None:
        """拉取 /object_info（进程内缓存），失败返回 None。"""
        return await self.get_object_info()

    def _meta_debug(self, msg: str) -> None:
        """调试日志统一走 logger.debug，不再同步写插件目录文件。"""
        debug_fn = getattr(logger, "debug", None)
        if callable(debug_fn):
            debug_fn(f"[ComfyUIDirect:meta] {msg}")

    # ------------------------------------------------------------------
    # Prompt Submission & Queue Control
    # ------------------------------------------------------------------

    def _build_prompt_body(
        self,
        workflow: dict,
        ui_workflow: dict | None = None,
        *,
        front: bool = False,
        number: float | None = None,
        partial_execution_targets: list[str] | None = None,
        prompt_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"prompt": workflow}
        events = self.start_events()
        if events is not None:
            body["client_id"] = events.client_id
        if front:
            body["front"] = True
        if number is not None:
            body["number"] = number
        if partial_execution_targets:
            body["partial_execution_targets"] = [str(nid) for nid in partial_execution_targets]
        if prompt_id and str(prompt_id).strip():
            body["prompt_id"] = str(prompt_id).strip()

        self._meta_debug("submit_called")
        try:
            try:
                from ..workflows.ui_conversion import build_extra_pnginfo
            except ImportError:
                from astrbot_plugin_kuyo_comfyflow.api_to_ui import build_extra_pnginfo

            if ui_workflow is not None:
                body["extra_data"] = {"extra_pnginfo": {"workflow": ui_workflow}}
                self._meta_debug("inject_original_ui")
            else:
                # 仅使用已就绪的内存 /object_info 注入可选 UI 快照；绝不在提交前现拉全量 /object_info
                objinfo = self._object_info
                if objinfo:
                    extra_pnginfo = build_extra_pnginfo(workflow, objinfo)
                    if extra_pnginfo:
                        body["extra_data"] = {"extra_pnginfo": extra_pnginfo}
                        self._meta_debug("inject_ok")
                    else:
                        self._meta_debug("build_returned_none")
                else:
                    self._meta_debug("objinfo_none")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[ComfyUIDirect] 元数据注入失败，按裸提交继续: {e}")
            self._meta_debug(f"inject_fail: {e!r}")
        return body

    async def submit_prompt_detailed(
        self,
        workflow: dict,
        ui_workflow: dict | None = None,
        *,
        front: bool = False,
        number: float | None = None,
        partial_execution_targets: list[str] | None = None,
        prompt_id: str | None = None,
    ) -> dict[str, Any]:
        """结构化提交工作流，返回 {ok, prompt_id, number, error, error_code, node_errors}。"""
        if self._closed:
            return {
                "ok": False,
                "prompt_id": None,
                "number": None,
                "error": "插件连接已关闭，请重新加载后确认任务状态。",
                "error_code": "COMFYUI_UNREACHABLE",
                "node_errors": [],
            }
        body = self._build_prompt_body(
            workflow,
            ui_workflow,
            front=front,
            number=number,
            partial_execution_targets=partial_execution_targets,
            prompt_id=prompt_id,
        )
        try:
            data = await self.transport.post_prompt(body)
            return {
                "ok": True,
                "prompt_id": str(data["prompt_id"]),
                "number": data.get("number"),
                "error": None,
                "error_code": None,
                "node_errors": [],
            }
        except SubmitUncertainError as e:
            return {
                "ok": False,
                "prompt_id": None,
                "number": None,
                "error": str(e),
                "error_code": "SUBMIT_UNCERTAIN",
                "node_errors": [],
            }
        except PromptValidationError as e:
            return {
                "ok": False,
                "prompt_id": None,
                "number": None,
                "error": str(e),
                "error_code": "WORKFLOW_INVALID",
                "node_errors": e.node_errors,
            }
        except ComfyTransportError as e:
            return {
                "ok": False,
                "prompt_id": None,
                "number": None,
                "error": str(e),
                "error_code": "COMFYUI_UNREACHABLE",
                "node_errors": [],
            }

    async def submit_prompt_detail(
        self,
        workflow: dict,
        ui_workflow: dict | None = None,
        *,
        front: bool = False,
        number: float | None = None,
        partial_execution_targets: list[str] | None = None,
        prompt_id: str | None = None,
    ) -> tuple[str | None, str | None]:
        """提交工作流，返回 (prompt_id, 错误信息)。成功时错误信息为 None。"""
        res = await self.submit_prompt_detailed(
            workflow,
            ui_workflow,
            front=front,
            number=number,
            partial_execution_targets=partial_execution_targets,
            prompt_id=prompt_id,
        )
        return res["prompt_id"], res["error"]

    async def submit_prompt(
        self,
        workflow: dict,
        ui_workflow: dict | None = None,
        *,
        front: bool = False,
        number: float | None = None,
        partial_execution_targets: list[str] | None = None,
        prompt_id: str | None = None,
    ) -> str | None:
        """提交工作流快捷入口，仅返回 prompt_id（失败返回 None）。"""
        pid, _ = await self.submit_prompt_detail(
            workflow,
            ui_workflow,
            front=front,
            number=number,
            partial_execution_targets=partial_execution_targets,
            prompt_id=prompt_id,
        )
        return pid

    async def get_queue_depth(self) -> int | None:
        """GET /prompt -> 轻量队列剩余数量。"""
        return await self.transport.get_prompt_queue_depth()

    async def get_queue(self) -> dict | None:
        """GET /queue → {"queue_running": [...], "queue_pending": [...]}。"""
        return await self.transport.get_queue()

    async def delete_queue_items(self, prompt_ids: list[str]) -> bool:
        """POST /queue {"delete": [...]}：从待执行队列移除任务（对运行中任务无效）。"""
        return await self.transport.post_queue(delete=prompt_ids)

    async def clear_queue(self) -> bool:
        """POST /queue {"clear": true}：清空全部待执行队列。"""
        return await self.transport.post_queue(clear=True)

    async def interrupt(
        self,
        prompt_id: str | None = None,
        *,
        verify_running: bool = False,
    ) -> bool:
        """POST /interrupt：带 prompt_id 时定向中断该任务（新版），否则全局中断。"""
        return await self.transport.post_interrupt(
            prompt_id=prompt_id,
            verify_running=verify_running,
        )

    # ------------------------------------------------------------------
    # History & Unified Jobs API (with automatic /queue + /history fallback)
    # ------------------------------------------------------------------

    async def poll_history(self, prompt_id: str) -> dict | None:
        """查询执行历史（outputs 部分）；未完成/不存在返回 None。"""
        history = await self._get(f"/history/{prompt_id}")
        if history and prompt_id in history:
            return history[prompt_id].get("outputs", {})
        return None

    async def get_history_entry(self, prompt_id: str) -> dict | None:
        """查询完整历史条目（含 status/message，用于识别执行失败）。"""
        history = await self._get(f"/history/{prompt_id}")
        if history and prompt_id in history:
            return history[prompt_id]
        return None

    async def clear_history(
        self,
        prompt_ids: list[str] | None = None,
        *,
        clear_all: bool = False,
    ) -> bool:
        """POST /history：删除指定 prompt_id 历史或清空全部历史。"""
        return await self.transport.post_history(delete=prompt_ids, clear=clear_all)

    async def list_history(
        self,
        max_items: int = 12,
        *,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """最近执行记录（支持 offset、耗时、缓存命中节点及非图片输出）。"""
        limit = max(1, int(max_items or 12))
        off = max(0, int(offset or 0))
        history, status = await self.transport.get_history(
            None,
            max_items=limit,
            offset=off if off > 0 else None,
            allow_status={400, 404, 422},
        )
        # 仅在旧版 ComfyUI 不支持 max_items/offset（400/404/422）时才回退无参数 /history，
        # 避免超时/网络抖动时再发起无上限全量历史拉取雪上加霜。
        if status in {400, 404, 422}:
            history, _ = await self.transport.get_history(None)
        if not isinstance(history, dict):
            return []

        rows: list[dict[str, Any]] = []
        for pid, entry in history.items():
            if not isinstance(entry, dict):
                continue
            prompt = entry.get("prompt")
            number = 0
            wf = None
            create_time = None
            if isinstance(prompt, list) and len(prompt) >= 3:
                try:
                    number = int(prompt[0])
                except (TypeError, ValueError):
                    number = 0
                if isinstance(prompt[2], dict):
                    wf = prompt[2]
                if len(prompt) >= 4 and isinstance(prompt[3], dict):
                    create_time = prompt[3].get("create_time")

            outputs = entry.get("outputs") or {}
            extracted = extract_history_outputs(outputs)
            images = [
                str(img.get("filename"))
                for img in extracted["images"]
                if img.get("filename")
            ]
            timing = extract_history_timing(entry.get("status"))
            rows.append(
                {
                    "prompt_id": pid,
                    "number": number,
                    "status": (entry.get("status") or {}).get("status_str") or "",
                    "workflow": wf,
                    "has_workflow": isinstance(wf, dict) and bool(wf),
                    "images": images,
                    "gifs": [str(x["filename"]) for x in extracted["gifs"]],
                    "videos": [str(x["filename"]) for x in extracted["videos"]],
                    "audio": [str(x["filename"]) for x in extracted["audio"]],
                    "text": [str(x["text"]) for x in extracted["text"]],
                    "create_time": create_time,
                    "started_at": timing["started_at"],
                    "finished_at": timing["finished_at"],
                    "duration_ms": timing["duration_ms"],
                    "cached_nodes": timing["cached_nodes"],
                    "meta": entry.get("meta") if isinstance(entry.get("meta"), dict) else {},
                }
            )
        rows.sort(key=lambda r: r.get("number") or 0, reverse=True)
        if status in {400, 404, 422} and off > 0:
            return rows[off : off + limit]
        return rows[:limit]

    async def get_jobs(
        self,
        *,
        status: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """优先调用 GET /api/jobs，404 时无缝回退 /queue + /history 合并视图。"""
        limit = max(1, int(limit or 20))
        offset = max(0, int(offset or 0))
        if self.capabilities.can_try("jobs"):
            data, code = await self.transport.get_jobs(
                status=status,
                limit=limit,
                offset=offset,
            )
            self.capabilities.mark_from_status("jobs", code)
            if code == 200:
                if isinstance(data, dict) and isinstance(data.get("jobs"), list):
                    return [j for j in data["jobs"] if isinstance(j, dict)]
                if isinstance(data, list):
                    return [j for j in data if isinstance(j, dict)]

        # 优雅回退：合并 /queue 与 /history
        wanted = {s.strip().casefold() for s in str(status or "").split(",") if s.strip()}
        queue, history_rows = await asyncio.gather(
            self.get_queue(),
            self.list_history(max_items=limit + offset),
        )
        jobs: list[dict[str, Any]] = []
        seen: set[str] = set()
        if isinstance(queue, dict):
            for qkey, jstatus in (("queue_running", "in_progress"), ("queue_pending", "pending")):
                if wanted and jstatus not in wanted:
                    continue
                for item in queue.get(qkey) or []:
                    if isinstance(item, (list, tuple)) and len(item) >= 2:
                        pid = str(item[1])
                        seen.add(pid)
                        jobs.append(
                            {
                                "id": pid,
                                "prompt_id": pid,
                                "number": item[0],
                                "status": jstatus,
                                "source": "queue_fallback",
                            }
                        )
        for row in history_rows:
            pid = str(row.get("prompt_id") or "")
            if not pid or pid in seen:
                continue
            raw_status = str(row.get("status") or "").casefold()
            mapped = "completed" if raw_status == "success" else ("failed" if raw_status == "error" else raw_status or "completed")
            if wanted and mapped not in wanted:
                continue
            jobs.append(
                {
                    "id": pid,
                    "prompt_id": pid,
                    "number": row.get("number"),
                    "status": mapped,
                    "duration_ms": row.get("duration_ms"),
                    "images": row.get("images") or [],
                    "outputs_count": len(row.get("images") or []) + len(row.get("gifs") or []) + len(row.get("videos") or []) + len(row.get("audio") or []),
                    "source": "history_fallback",
                }
            )
        return jobs[offset : offset + limit]

    async def get_job(self, job_id: str) -> dict[str, Any] | None:
        """优先调用 GET /api/jobs/{job_id}，404 时回退 /history/{id} + /queue。"""
        jid = str(job_id or "").strip()
        if not jid:
            return None
        if self.capabilities.can_try("jobs"):
            data, code = await self.transport.get_job(jid)
            if code in {404, 405, 501}:
                # 仅在 /api/jobs 未确认可用时标记不支持（避免单条不存在的 job_id 误判端点 404）
                if self.capabilities.is_available("jobs") is not True:
                    self.capabilities.mark("jobs", False)
            elif code == 200 and isinstance(data, dict):
                self.capabilities.mark("jobs", True)
                return data

        entry = await self.get_history_entry(jid)
        if isinstance(entry, dict):
            st = entry.get("status") or {}
            raw_status = str(st.get("status_str") or "").casefold()
            mapped = "completed" if raw_status == "success" else ("failed" if raw_status == "error" else raw_status or "completed")
            timing = extract_history_timing(st)
            return {
                "id": jid,
                "prompt_id": jid,
                "status": mapped,
                "outputs": entry.get("outputs") or {},
                "duration_ms": timing["duration_ms"],
                "cached_nodes": timing["cached_nodes"],
                "error": execution_error_message(st) if mapped == "failed" else None,
                "source": "history_fallback",
            }
        queue = await self.get_queue()
        if isinstance(queue, dict):
            for qkey, jstatus in (("queue_running", "in_progress"), ("queue_pending", "pending")):
                for item in queue.get(qkey) or []:
                    if isinstance(item, (list, tuple)) and len(item) >= 2 and str(item[1]) == jid:
                        return {
                            "id": jid,
                            "prompt_id": jid,
                            "number": item[0],
                            "status": jstatus,
                            "source": "queue_fallback",
                        }
        return None

    async def cancel_job(self, job_id: str) -> dict[str, Any]:
        """优先调用原子接口 POST /api/jobs/{id}/cancel，404 时安全回退 /queue delete 或定向 /interrupt。"""
        jid = str(job_id or "").strip()
        if not jid:
            return {"ok": False, "method": "none", "error": "job_id 不能为空"}

        if self.capabilities.can_try("jobs"):
            ok, code = await self.transport.cancel_job(jid)
            if code in {200, 202, 204}:
                self.capabilities.mark("jobs", True)
                return {"ok": True, "method": "api_jobs_cancel", "job_id": jid}
            if code in {404, 405, 501} and self.capabilities.is_available("jobs") is not True:
                self.capabilities.mark("jobs", False)

        queue = await self.get_queue()
        if isinstance(queue, dict):
            pending = {
                str(item[1])
                for item in (queue.get("queue_pending") or [])
                if isinstance(item, (list, tuple)) and len(item) > 1
            }
            if jid in pending:
                deleted = await self.delete_queue_items([jid])
                return {"ok": deleted, "method": "queue_delete", "job_id": jid}
            running = {
                str(item[1])
                for item in (queue.get("queue_running") or [])
                if isinstance(item, (list, tuple)) and len(item) > 1
            }
            if jid in running:
                interrupted = await self.interrupt(prompt_id=jid)
                return {"ok": interrupted, "method": "interrupt", "job_id": jid}
            return {"ok": False, "method": "not_active", "job_id": jid}

        # /queue 获取失败时的兜底定向中断
        interrupted = await self.interrupt(prompt_id=jid)
        return {"ok": interrupted, "method": "interrupt_fallback", "job_id": jid}

    # ------------------------------------------------------------------
    # System Stats, Memory & Server Workflows / Templates / Logs
    # ------------------------------------------------------------------

    async def get_system_stats(self) -> dict | None:
        """GET /system_stats → 系统/设备/显存信息。"""
        return await self.transport.get_system_stats()

    @staticmethod
    def _total_vram_free(stats: dict | None) -> int | None:
        if not isinstance(stats, dict):
            return None
        devices = stats.get("devices")
        if not isinstance(devices, list) or not devices:
            return None
        total = 0
        found = False
        for dev in devices:
            if isinstance(dev, dict) and isinstance(dev.get("vram_free"), (int, float)):
                total += int(dev["vram_free"])
                found = True
        return total if found else None

    async def free_memory(self, unload_models: bool = True, free_cache: bool = True) -> bool:
        """POST /free：卸载模型/清空执行器缓存，释放显存。"""
        return await self.transport.post_free(
            unload_models=unload_models,
            free_memory=free_cache,
        )

    async def free_memory_detailed(
        self,
        unload_models: bool = True,
        free_memory: bool = True,
    ) -> dict[str, Any]:
        """释放显存并对比前后 VRAM 变化，返回结构化诊断结果。"""
        before_stats = await self.get_system_stats()
        before_free = self._total_vram_free(before_stats)
        ok = await self.transport.post_free(
            unload_models=unload_models,
            free_memory=free_memory,
        )
        after_stats = await self.get_system_stats() if ok else None
        after_free = self._total_vram_free(after_stats)
        freed = (
            max(0, after_free - before_free)
            if isinstance(before_free, int) and isinstance(after_free, int)
            else None
        )
        return {
            "ok": ok,
            "unload_models": bool(unload_models),
            "free_memory": bool(free_memory),
            "vram_free_before": before_free,
            "vram_free_after": after_free,
            "freed_vram_bytes": freed,
        }

    async def list_server_workflows(
        self,
        directory: str = "workflows/",
        *,
        recurse: bool = True,
    ) -> list[dict[str, Any]]:
        """列出 ComfyUI WebUI 服务端保存的工作流（优先 /api/v2/userdata，自动回退 /api/userdata）。"""
        data: list[Any] | None = None
        if self.capabilities.can_try("userdata_v2"):
            data, code = await self.transport.list_userdata(
                directory, recurse=recurse, full_info=True, use_v2=True
            )
            self.capabilities.mark_from_status("userdata_v2", code)
        if data is None and self.capabilities.can_try("userdata"):
            data, code = await self.transport.list_userdata(
                directory, recurse=recurse, full_info=True, use_v2=False
            )
            self.capabilities.mark_from_status("userdata", code)
        if not isinstance(data, list):
            return []
        prefix = directory.strip("/")
        rows: list[dict[str, Any]] = []
        for item in data:
            if isinstance(item, str):
                rel = item
                full = f"{prefix}/{rel}" if prefix and not rel.startswith(prefix + "/") else rel
                rows.append({"path": full, "name": PurePosixPath(rel).name, "size": None, "modified": None})
            elif isinstance(item, dict) and item.get("path"):
                rel = str(item["path"])
                full = f"{prefix}/{rel}" if prefix and not rel.startswith(prefix + "/") else rel
                rows.append(
                    {
                        "path": full,
                        "name": PurePosixPath(rel).name,
                        "size": item.get("size"),
                        "modified": item.get("modified"),
                    }
                )
        return rows

    async def get_server_workflow(self, path: str) -> dict[str, Any] | None:
        """读取 ComfyUI 服务端 userdata 中的单个工作流 JSON。"""
        clean = str(path or "").strip()
        if not clean:
            return None
        raw, code = await self.transport.get_userdata(clean)
        if code != 200 or not raw:
            return None
        try:
            parsed = json.loads(raw.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else None
        except (ValueError, UnicodeDecodeError):
            return None

    async def get_workflow_templates(self) -> dict[str, list[str]]:
        """获取服务端内置及扩展注册的工作流模板目录（GET /api/workflow_templates）。"""
        if not self.capabilities.can_try("workflow_templates"):
            return {}
        data, code = await self.transport.get_workflow_templates()
        self.capabilities.mark_from_status("workflow_templates", code)
        if code == 200 and isinstance(data, dict):
            return {
                str(k): [str(x) for x in v]
                for k, v in data.items()
                if isinstance(v, list)
            }
        return {}

    async def get_node_replacements(self) -> dict[str, Any]:
        """获取服务端已废弃节点替换规则（GET /api/node_replacements）。"""
        if not self.capabilities.can_try("node_replacements"):
            return {}
        data, code = await self.transport.get_node_replacements()
        self.capabilities.mark_from_status("node_replacements", code)
        return dict(data) if code == 200 and isinstance(data, dict) else {}

    async def get_server_logs(self, tail: int = 80) -> list[dict[str, Any]]:
        """读取服务端最近日志行（GET /internal/logs/raw，404/403 静默降级返回空列表）。"""
        if not self.capabilities.can_try("internal_logs"):
            return []
        data, code = await self.transport.get_internal_logs_raw()
        self.capabilities.mark_from_status("internal_logs", code)
        if code != 200 or not isinstance(data, dict):
            return []
        entries = data.get("entries")
        if not isinstance(entries, list):
            return []
        limit = max(1, min(500, int(tail or 80)))
        return [e for e in entries[-limit:] if isinstance(e, dict)]

    # ------------------------------------------------------------------
    # Safetensors Metadata, rgthree & LoRA Manager
    # ------------------------------------------------------------------

    # /view_metadata 各资源类型的候选目录（safetensors 头部元数据）
    METADATA_FOLDERS: dict[str, list[str]] = {
        "unet_name": ["diffusion_models", "unet", "checkpoints"],
        "lora_name": ["loras"],
        "clip_name": ["text_encoders", "clip"],
        "vae_name": ["vae"],
    }

    async def get_safetensors_metadata(
        self, folder: str, filename: str
    ) -> dict[str, Any] | None:
        """读取单个模型文件的 safetensors 头部 __metadata__（兼容新版/旧版目录名）。"""
        key = folder.casefold()
        canonical = _LEGACY_MODEL_FOLDERS.get(key, key)
        legacy = next(
            (old for old, cur in _LEGACY_MODEL_FOLDERS.items() if cur == canonical),
            None,
        )
        candidates = (folder, canonical, legacy) if legacy else (folder, canonical)
        for cat in dict.fromkeys(c for c in candidates if c):
            data, code = await self.transport.get_view_metadata(cat, filename)
            if code == 200 and isinstance(data, dict):
                return data
        return None

    async def get_model_metadata(
        self, filename: str, folders: list[str] | None = None
    ) -> dict | None:
        """GET /view_metadata/{folder}?filename=：读 safetensors 头部 __metadata__。"""
        if folders is None:
            folders = list(
                dict.fromkeys(
                    f for names in self.METADATA_FOLDERS.values() for f in names
                )
            )
        for folder in folders:
            resp = await self._request_with_retry(
                "GET",
                f"/view_metadata/{folder}",
                params={"filename": filename},
                attempts=1,
                log_errors=False,
            )
            if resp is None:
                continue
            try:
                data = resp.json()
                if isinstance(data, dict):
                    return data
            except ValueError:
                continue
        return None

    async def get_rgthree_lora_info(self, filename: str) -> dict[str, Any] | None:
        """当 LoRA Manager 不可用时，尝试读取 rgthree /rgthree/api/loras/info 侧车元数据。"""
        if not self.capabilities.can_try("rgthree_loras"):
            return None
        data, code = await self.transport.get_json(
            "/rgthree/api/loras/info",
            params={"file": filename},
            attempts=1,
            allow_not_found=True,
            allow_status={404, 405, 501},
            log_errors=False,
            label=f"rgthree LoRA {filename}",
        )
        self.capabilities.mark_from_status("rgthree_loras", code)
        if code == 200 and isinstance(data, dict):
            parsed = _normalize_rgthree_lora_info(data)
            return parsed if len(parsed) > 1 else None
        return None

    # 兼容已有调用方通过客户端访问的两个解析入口。
    normalize_lora_metadata = staticmethod(normalize_lora_metadata)
    _extract_trigger_words = staticmethod(extract_trigger_words)

    def _lora_manager_probe_allowed(self) -> bool:
        if not self.lora_manager_enabled:
            return False
        if self._lora_manager_available is False:
            return (
                time.monotonic() - self._lora_manager_checked_at
                >= LORA_MANAGER_NEGATIVE_RETRY_SECONDS
            )
        return True

    def _set_lora_manager_available(self, available: bool) -> None:
        self._lora_manager_available = available
        self._lora_manager_checked_at = time.monotonic()
        self.capabilities.mark("lm_loras", available)

    async def _fetch_lm_paginated_catalog(
        self,
        endpoint: str,
        cap_key: str,
    ) -> dict[str, dict] | None:
        async def _fetch_page(page_num: int) -> tuple[list[dict] | None, int, int]:
            resp = await self._request_with_retry(
                "GET",
                endpoint,
                params={"page": page_num, "page_size": 100, "sort_by": "name"},
                attempts=1,
                allow_not_found=True,
                log_errors=False,
            )
            if resp is None:
                return None, 1, 0
            if resp.status_code != 200:
                return None, 1, resp.status_code
            try:
                data = resp.json()
            except ValueError:
                return None, 1, resp.status_code
            if isinstance(data, dict):
                page_items = [
                    x
                    for x in (data.get("items") or data.get("models") or [])
                    if isinstance(x, dict)
                ]
                try:
                    tp = max(1, min(100, int(data.get("total_pages") or 1)))
                except (TypeError, ValueError):
                    tp = 1
                return page_items, tp, 200
            if isinstance(data, list):
                return [x for x in data if isinstance(x, dict)], 1, 200
            return None, 1, resp.status_code

        first_items, total_pages, code = await _fetch_page(1)
        self.capabilities.mark_from_status(cap_key, code)
        if first_items is None:
            return None
        items: list[dict] = list(first_items)
        if total_pages > 1:
            sem = asyncio.Semaphore(4)

            async def _bounded(p: int) -> list[dict] | None:
                async with sem:
                    page_items, _, _ = await _fetch_page(p)
                    return page_items

            rest = await asyncio.gather(*(_bounded(p) for p in range(2, total_pages + 1)))
            for page_items in rest:
                if page_items:
                    items.extend(page_items)
        return index_lora_manager_items(items)

    async def get_lora_manager_catalog(self, *, force_refresh: bool = False) -> dict[str, dict]:
        """Fetch the LoRA Manager listing with TTL cache + singleflight lock + concurrent paging."""
        if not self._lora_manager_probe_allowed():
            return {}
        ttl = max(30, int(self.cache_ttl or 600))
        if (
            not force_refresh
            and self._lora_manager_catalog_cache is not None
            and (time.monotonic() - self._lora_manager_catalog_at) < ttl
        ):
            return self._lora_manager_catalog_cache

        async with self._lora_manager_catalog_lock:
            if (
                not force_refresh
                and self._lora_manager_catalog_cache is not None
                and (time.monotonic() - self._lora_manager_catalog_at) < ttl
            ):
                return self._lora_manager_catalog_cache
            if not self._lora_manager_probe_allowed():
                return {}

            indexed = await self._fetch_lm_paginated_catalog("/api/lm/loras/list", "lm_loras")
            if indexed is None:
                self._set_lora_manager_available(False)
                return {}
            self._set_lora_manager_available(True)
            self._lora_manager_catalog_cache = indexed
            self._lora_manager_catalog_at = time.monotonic()
            return indexed

    async def get_lora_manager_checkpoints(self, *, force_refresh: bool = False) -> dict[str, dict]:
        """可选读取 LoRA Manager 底模元数据目录（/api/lm/checkpoints/list）。"""
        if not self.lora_manager_enabled or not self.capabilities.can_try("lm_checkpoints"):
            return {}
        ttl = max(30, int(self.cache_ttl or 600))
        if (
            not force_refresh
            and self._lora_manager_checkpoints_cache is not None
            and (time.monotonic() - self._lora_manager_checkpoints_at) < ttl
        ):
            return self._lora_manager_checkpoints_cache
        indexed = await self._fetch_lm_paginated_catalog("/api/lm/checkpoints/list", "lm_checkpoints")
        if indexed is None:
            return {}
        self._lora_manager_checkpoints_cache = indexed
        self._lora_manager_checkpoints_at = time.monotonic()
        return indexed

    async def get_lora_manager_embeddings(self, *, force_refresh: bool = False) -> dict[str, dict]:
        """可选读取 LoRA Manager Embedding 元数据目录（/api/lm/embeddings/list）。"""
        if not self.lora_manager_enabled or not self.capabilities.can_try("lm_embeddings"):
            return {}
        ttl = max(30, int(self.cache_ttl or 600))
        if (
            not force_refresh
            and self._lora_manager_embeddings_cache is not None
            and (time.monotonic() - self._lora_manager_embeddings_at) < ttl
        ):
            return self._lora_manager_embeddings_cache
        indexed = await self._fetch_lm_paginated_catalog("/api/lm/embeddings/list", "lm_embeddings")
        if indexed is None:
            return {}
        self._lora_manager_embeddings_cache = indexed
        self._lora_manager_embeddings_at = time.monotonic()
        return indexed

    async def _fetch_lora_manager_metadata_by_path(self, file_path: str) -> dict | None:
        resp = await self._request_with_retry(
            "GET",
            "/api/lm/loras/metadata",
            params={"file_path": file_path},
            attempts=1,
            log_errors=False,
        )
        if resp is None:
            return None
        try:
            data = resp.json()
        except ValueError:
            return None
        if isinstance(data, dict):
            metadata = data.get("metadata")
            if isinstance(metadata, dict):
                self._set_lora_manager_available(True)
                return metadata
        return None

    async def get_lora_manager_metadata(self, filename: str) -> dict | None:
        """Fetch one LoRA Manager record for model-info fallback."""
        if not self._lora_manager_probe_allowed():
            return None
        direct_meta = await self._fetch_lora_manager_metadata_by_path(filename)
        if direct_meta and any(
            direct_meta.get(k) not in (None, "", [], {})
            for k in ("notes", "modelDescription", "description", "trainedWords", "usage_tips")
        ):
            return direct_meta

        catalog_entry: dict | None = None
        if self._lora_manager_available is not False:
            catalog = await self.get_lora_manager_catalog()
            for key in lora_key_variants(filename):
                if key in catalog:
                    catalog_entry = catalog[key]
                    break
        if catalog_entry:
            merged = dict(catalog_entry)
            server_path = str(catalog_entry.get("file_path") or "").strip()
            if server_path and server_path != filename:
                by_server_path = await self._fetch_lora_manager_metadata_by_path(server_path)
                if by_server_path:
                    for key, value in by_server_path.items():
                        if value not in (None, "", [], {}):
                            merged[key] = value
            if direct_meta:
                for key, value in direct_meta.items():
                    if value not in (None, "", [], {}):
                        merged[key] = value
            return merged

        if direct_meta is not None:
            return direct_meta

        # Older LoRA Manager versions expose the pieces separately.
        pieces: dict[str, Any] = {}
        for path, key, params in (
            ("/api/lm/loras/model-description", "modelDescription", {"file_path": filename}),
            ("/api/lm/loras/usage-tips-by-path", "usage_tips", {"relative_path": filename}),
            ("/api/lm/loras/get-trigger-words", "trainedWords", {"name": filename}),
        ):
            response = await self._request_with_retry(
                "GET", path, params=params, attempts=1, log_errors=False
            )
            if response is None:
                continue
            try:
                data = response.json()
            except ValueError:
                continue
            if isinstance(data, dict):
                value = data.get(key)
                if value not in (None, "", [], {}):
                    pieces[key] = value
        if pieces:
            self._set_lora_manager_available(True)
            return pieces
        return None

    # ------------------------------------------------------------------
    # LoRA 触发词：LoRA Manager → rgthree → safetensors 头部 → Civitai 哈希/名称回退
    # ------------------------------------------------------------------

    async def _fetch_lora_trigger_words(
        self,
        lora_names: list[str],
        lora_manager_catalog: dict[str, dict] | None = None,
        *,
        allow_online: bool = True,
    ) -> dict[str, dict]:
        """同步 LoRA 的触发词、分类、标签和用途信息。"""
        sem = asyncio.Semaphore(8)
        online_sem = asyncio.Semaphore(4)
        out: dict[str, dict] = {}
        lora_manager_catalog = lora_manager_catalog or {}

        async def one(name: str) -> None:
            async with sem:
                manager_meta = None
                for key in lora_key_variants(name):
                    manager_meta = lora_manager_catalog.get(key)
                    if manager_meta:
                        break
                if manager_meta is None and self._lora_manager_probe_allowed():
                    try:
                        manager_meta = await self.get_lora_manager_metadata(name)
                    except Exception as e:
                        logger.warning(f"[ComfyUIDirect] 读取 {name} LoRA Manager 信息失败: {e}")

                # LoRA Manager 不可用或未命中时，尝试零配置 rgthree 侧车回退
                if manager_meta is None and self.capabilities.can_try("rgthree_loras"):
                    try:
                        manager_meta = await self.get_rgthree_lora_info(name)
                    except Exception as e:
                        self._meta_debug(f"读取 {name} rgthree 信息失败: {e}")

                manager_info = self.normalize_lora_metadata(manager_meta)
                trusted_words = list(manager_info.get("trigger_words") or [])
                if manager_info.get("trigger_words"):
                    manager_info["trusted_trigger_words"] = trusted_words
                    out[name] = manager_info
                    return

                # 读取本地 safetensors 头部（触发词 + 架构 + 哈希）
                local_info: dict[str, Any] = {}
                model_hash = ""
                try:
                    meta = await self.get_model_metadata(name, folders=["loras"])
                    if isinstance(meta, dict):
                        model_hash = str(
                            meta.get("sshs_model_hash")
                            or meta.get("sshs_legacy_hash")
                            or ""
                        ).strip()
                    words, source = self._extract_trigger_words(meta)
                    if source not in {"tag_frequency", "dataset"}:
                        trusted_words = list(dict.fromkeys([*trusted_words, *words]))
                    if words:
                        local_info = {"trigger_words": words, "source": source}
                    base_model = self.normalize_lora_metadata(meta).get("base_model")
                    if base_model:
                        local_info["base_model"] = base_model
                    if model_hash:
                        local_info["model_hash"] = model_hash
                except Exception as e:
                    logger.warning(f"[ComfyUIDirect] 读取 {name} 本地触发词失败: {e}")

                info = self.normalize_lora_metadata(manager_meta, fallback=local_info)
                if model_hash:
                    info["model_hash"] = model_hash
                if info:
                    info["trusted_trigger_words"] = trusted_words
                    out[name] = info
                    if info.get("trigger_words"):
                        return

                # 本地没有 → Civitai 在线回退（优先按 safetensors 哈希精确查询，再回退文件名搜索）
                if allow_online and self.civitai_client:
                    try:
                        by_hash_fn = getattr(self.civitai_client, "get_civitai_version_by_hash", None)
                        if model_hash and callable(by_hash_fn):
                            hash_key = f"hash:{model_hash.casefold()}"
                            cached_h = self._civitai_lora_cache.get(hash_key)
                            selected_h: dict | None = None
                            if cached_h and time.monotonic() - cached_h[0] < CIVITAI_LORA_CACHE_SECONDS:
                                selected_h = cached_h[1]
                            else:
                                async with online_sem:
                                    ver = await by_hash_fn(model_hash)
                                if isinstance(ver, dict):
                                    selected_h = _civitai_version_to_metadata(ver)
                                self._civitai_lora_cache[hash_key] = (time.monotonic(), selected_h)
                            if selected_h:
                                merged_h = self.normalize_lora_metadata(selected_h, fallback=info)
                                declared = self.normalize_lora_metadata(selected_h).get("trigger_words", [])
                                merged_h["trusted_trigger_words"] = list(dict.fromkeys([*trusted_words, *declared]))
                                if model_hash:
                                    merged_h["model_hash"] = model_hash
                                out[name] = merged_h
                                return

                        stem = name
                        for ext in MODEL_EXTS:
                            if stem.casefold().endswith(ext):
                                stem = stem[: -len(ext)]
                                break
                        cache_key = stem.casefold().strip()
                        cached = self._civitai_lora_cache.get(cache_key)
                        if cached and time.monotonic() - cached[0] < CIVITAI_LORA_CACHE_SECONDS:
                            if cached[1]:
                                out[name] = self.normalize_lora_metadata(cached[1], fallback=info)
                                declared = self.normalize_lora_metadata(cached[1]).get("trigger_words", [])
                                out[name]["trusted_trigger_words"] = list(dict.fromkeys([*trusted_words, *declared]))
                            return
                        async with online_sem:
                            items = await self.civitai_client.search_models(
                                stem, types="LORA", limit=3
                            )
                        selected: dict | None = None
                        for item in items:
                            basename = name.replace("\\", "/").rsplit("/", 1)[-1].casefold()
                            versions = [
                                version
                                for version in item.get("modelVersions") or []
                                if any(
                                    str(f.get("name") or "").casefold() == basename
                                    for f in version.get("files") or []
                                )
                            ]
                            if not versions:
                                continue
                            item = {**item, "modelVersions": versions}
                            local_family = infer_family(info.get("base_model") or "")
                            online_family = infer_family(versions[0].get("baseModel") or "")
                            if local_family and online_family and local_family != online_family:
                                continue
                            civitai_info = self.normalize_lora_metadata(
                                civitai_item_metadata(item), fallback=info
                            )
                            if civitai_info:
                                selected = civitai_item_metadata(item)
                                out[name] = self.normalize_lora_metadata(selected, fallback=info)
                                declared = self.normalize_lora_metadata(selected).get("trigger_words", [])
                                out[name]["trusted_trigger_words"] = list(dict.fromkeys([*trusted_words, *declared]))
                                break
                        self._civitai_lora_cache[cache_key] = (time.monotonic(), selected)
                        if len(self._civitai_lora_cache) > 512:
                            for old_key in list(self._civitai_lora_cache)[:-512]:
                                self._civitai_lora_cache.pop(old_key, None)
                    except Exception as e:
                        logger.warning(f"[ComfyUIDirect] civitai 回退查询 {name} 失败: {e}")

        await asyncio.gather(*(one(n) for n in lora_names))
        return out

    # ------------------------------------------------------------------
    # Embeddings, Models, Uploads, Masks & View
    # ------------------------------------------------------------------

    async def get_embeddings(self) -> list[str] | None:
        """GET /embeddings → 嵌入模型名列表（去扩展名）。"""
        return await self.transport.get_embeddings()

    async def upload_image(
        self,
        filename: str,
        content: bytes,
        *,
        subfolder: str = "",
        image_type: str = "input",
        overwrite: bool = True,
    ) -> tuple[str | None, str | None]:
        """POST /upload/image：上传图片到 ComfyUI，返回 (引用文件名, 错误)。"""
        info, err = await self.transport.upload_image(
            content,
            filename,
            subfolder=subfolder,
            image_type=image_type,
            overwrite=overwrite,
        )
        if err or info is None:
            return None, err or "上传失败"
        return info["ref"], None

    async def upload_mask(
        self,
        filename: str,
        mask_content: bytes,
        original_ref: dict[str, Any],
        *,
        subfolder: str = "",
        image_type: str = "input",
        overwrite: bool = True,
    ) -> tuple[str | None, str | None]:
        """POST /upload/mask：上传 RGBA 蒙版并与原图合并 alpha，返回 (引用文件名, 错误)。"""
        info, err = await self.transport.upload_mask(
            mask_content,
            filename,
            original_ref,
            subfolder=subfolder,
            image_type=image_type,
            overwrite=overwrite,
        )
        if err or info is None:
            return None, err or "上传蒙版失败"
        return info["ref"], None

    async def list_models_folder(self, folder: str) -> list[str] | None:
        """按 ComfyUI 注册分类列文件。新版分类返回 404 时回退旧名。"""
        key = folder.casefold()
        canonical = _LEGACY_MODEL_FOLDERS.get(key, key)
        legacy = next(
            (old for old, current in _LEGACY_MODEL_FOLDERS.items() if current == canonical),
            None,
        )
        candidates = (canonical, legacy) if legacy else tuple(dict.fromkeys((folder, key)))
        data: list[Any] | None = None
        for category in candidates:
            fetched, code = await self.transport.get_models_folder(category)
            if code == 0:
                return None
            if code != 404:
                data = fetched
                break
        else:
            return None
        if not isinstance(data, list):
            return None
        out = []
        for it in data:
            name = it if isinstance(it, str) else (it or {}).get("name")
            if isinstance(name, str) and name.casefold().endswith(MODEL_EXTS):
                out.append(name)
        return out

    async def list_experiment_models(self, folder: str) -> list[dict[str, Any]] | None:
        """可选调用 GET /api/experiment/models/{folder} 获取文件大小/修改时间元数据。"""
        if not self.capabilities.can_try("experiment_models"):
            return None
        data, code = await self.transport.get_experiment_models(folder)
        self.capabilities.mark_from_status("experiment_models", code)
        if code != 200 or not isinstance(data, list):
            return None
        return [item for item in data if isinstance(item, dict) and item.get("name")]

    async def download_image(
        self,
        filename: str,
        subfolder: str = "",
        preview: str | None = None,
        image_type: str = "output",
        *,
        channel: str | None = None,
    ) -> bytes | None:
        """从 ComfyUI /view 下载图片（支持 preview='webp;75' 与 channel='a'|'rgb'）。"""
        return await self.transport.view_file(
            filename,
            subfolder=subfolder,
            image_type=image_type,
            preview=preview,
            channel=channel,
        )

    # ------------------------------------------------------------------
    # 模型/LoRA/CLIP 资源清单：自动同步 + 本地缓存（schema_version = 6）
    # ------------------------------------------------------------------

    def _migrate_cache_record(self, data: dict) -> dict:
        """平滑迁移旧版 lora_metadata_v3/v4/v5 磁盘缓存到统一 schema_version=6。"""
        if data.get("schema_version") == CACHE_SCHEMA_VERSION:
            return data
        migrated = dict(data)
        migrated["schema_version"] = CACHE_SCHEMA_VERSION
        full_ready = bool(
            migrated.get("lora_metadata_full")
            or migrated.get("lora_metadata_v4")
            or migrated.get("lora_metadata_v3")
        )
        catalog_ready = bool(
            migrated.get("lora_catalog_ready")
            or migrated.get("lora_metadata_v5")
            or full_ready
        )
        migrated["lora_metadata_full"] = full_ready
        migrated["lora_catalog_ready"] = catalog_ready
        # 保留 lora_metadata_v4 字段供存量测试兼容读取
        migrated["lora_metadata_v4"] = full_ready
        return migrated

    def _load_cache(self) -> dict | None:
        if not self.cache_file:
            return self._memory_cache
        if not self.cache_file.exists():
            return self._memory_cache
        try:
            stat = self.cache_file.stat()
            stamp = (stat.st_mtime_ns, stat.st_size)
            if stamp == self._cache_stamp and self._memory_cache is not None:
                return self._memory_cache
            data = json.loads(self.cache_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("resources"), dict):
                data = self._migrate_cache_record(data)
                self._memory_cache, self._cache_stamp = data, stamp
                return data
            return self._memory_cache
        except (OSError, json.JSONDecodeError) as e:
            logger.warning(f"[ComfyUIDirect] 读取模型缓存失败: {e}")
            return self._memory_cache

    def get_cached_resources(self) -> dict[str, Any]:
        """公开只读缓存访问器（供 prompt_context 等模块替代直接访问 _memory_cache）。"""
        cached = self._load_cache()
        if isinstance(cached, dict) and isinstance(cached.get("resources"), dict):
            return copy.deepcopy(cached["resources"])
        return {}

    def folder_only_catalog(self) -> bool:
        return (self._load_cache() or {}).get("from_node_catalog") is False

    def cached_model_metadata(self) -> dict:
        """按分类列模型时复用已有的归类信息，无需刷新节点清单。"""
        cached = self._load_cache() or {}
        return (cached.get("resources") or {}).get("model_meta") or {}

    def _save_cache(self, data: dict) -> None:
        data = self._migrate_cache_record(data)
        self._memory_cache = data
        if not self.cache_file:
            return
        try:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_file.with_name(self.cache_file.name + ".tmp")
            tmp.write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            tmp.replace(self.cache_file)
            stat = self.cache_file.stat()
            self._cache_stamp = (stat.st_mtime_ns, stat.st_size)
        except OSError as e:
            logger.warning(f"[ComfyUIDirect] 写入模型缓存失败: {e}")

    async def _fetch_resources(self) -> dict | None:
        """从 ComfyUI 拉取最新资源清单；任何失败（含空响应/超时）返回 None。"""
        try:
            obj = await self.get_object_info()
            if not obj:
                return None
            resources, _ = node_resource_snapshot(obj)
            try:
                embeddings = await self.get_embeddings()
                resources["embeddings"] = embeddings or []
            except Exception as e:
                logger.warning(f"[ComfyUIDirect] 获取 embeddings 失败，忽略: {e}")
                resources["embeddings"] = []
            try:
                lora_manager_catalog = await self.get_lora_manager_catalog()
                resources["lora_meta"] = await self._fetch_lora_trigger_words(
                    resources.get("lora_name", []),
                    lora_manager_catalog=lora_manager_catalog,
                )
            except Exception as e:
                logger.warning(f"[ComfyUIDirect] 同步 LoRA 触发词失败，忽略: {e}")
                resources["lora_meta"] = {}
            return resources
        except Exception as e:
            logger.error(f"[ComfyUIDirect] 资源同步失败: {e}")
            return None

    async def catalog_resources(self, force_refresh: bool = False) -> dict:
        """读取资源及 LoRA Manager 目录，免去逐个扫描权重元数据。"""
        resources = await self.generation_resources(force_refresh, prefer_folders=True)
        task = self._metadata_task
        if task is not None and not task.done():
            await asyncio.shield(task)
        cached = self._load_cache()
        return copy.deepcopy(cached["resources"]) if cached else resources

    async def list_resources(
        self, force_refresh: bool = False
    ) -> tuple[dict[str, list[str]], bool]:
        """返回 (资源清单, 是否来自缓存)。"""
        previous = self._load_cache()
        resources = await self.generation_resources(force_refresh)
        task = self._metadata_task
        if task is not None and not task.done():
            await asyncio.shield(task)
        cached = self._load_cache()
        if cached and (not cached.get("lora_metadata_full") or not cached.get("lora_catalog_ready")):
            if self._full_metadata_task is None or self._full_metadata_task.done():
                self._full_metadata_task = asyncio.create_task(self._enrich_catalog(full=True))
            await asyncio.shield(self._full_metadata_task)
        cached = self._load_cache()
        return copy.deepcopy(cached["resources"]) if cached else resources, bool(previous and not force_refresh)

    async def warm_up_cache(self) -> None:
        """插件加载时后台预热能力探测与资源清单（绝不阻塞生成）。"""
        for attempt in range(1, 4):
            await self.probe_capabilities()
            resources = await self.generation_resources(prefer_folders=True)
            if resources.get("unet_name") or resources.get("lora_name"):
                if not self._closed and self._object_info is None:
                    await self.get_object_info()
                return
            if attempt < 3:
                await asyncio.sleep(8)
        logger.warning("[ComfyUIDirect] 预热资源清单失败（3 次尝试后放弃，将按需同步）")

    # ------------------------------------------------------------------
    # WebSocket Events & Execution Waiting
    # ------------------------------------------------------------------

    def _on_events_reconnect(self) -> None:
        self.capabilities.reset()

    def start_events(self):
        if not getattr(self, "events_enabled", False) or getattr(self, "_closed", False):
            return None
        if self._events is None or (
            getattr(self._events, "task", None) is not None and self._events.task.done()
        ):
            from .events import ExecutionEvents

            supports_preview = (
                self.capabilities.supports_preview_metadata
                if self.capabilities.probed
                else True
            )
            self._events = ExecutionEvents(
                self.base_url,
                self.request_timeout,
                supports_preview_metadata=supports_preview,
                on_reconnect=self._on_events_reconnect,
            )
        return self._events

    def execution_progress(self, prompt_id: str) -> dict:
        events = getattr(self, "_events", None)
        return dict(events.states.get(prompt_id, {})) if events is not None else {}

    def get_execution_snapshot(self, prompt_id: str) -> dict[str, Any]:
        """返回某任务的标准化实时执行快照（含多节点 progress_state、耗时、错误分类、输出等）。"""
        events = getattr(self, "_events", None)
        if events is None:
            return {}
        if hasattr(events, "get_snapshot"):
            return events.get_snapshot(prompt_id)
        return dict(events.states.get(prompt_id, {}))

    def get_execution_preview(self, prompt_id: str) -> tuple[bytes, dict[str, Any]] | None:
        """返回某任务最新缓存的实时预览帧 (bytes, meta)。"""
        events = getattr(self, "_events", None)
        if events is None or not hasattr(events, "get_preview"):
            return None
        return events.get_preview(prompt_id)

    def get_crystools_stats(self) -> dict[str, Any] | None:
        """返回最近被动捕获的 Crystools GPU/CPU 遥测快照。"""
        events = getattr(self, "_events", None)
        if events is None or not hasattr(events, "get_crystools_stats"):
            return None
        return events.get_crystools_stats()

    def wake_prompt(self, prompt_id: str) -> None:
        events = getattr(self, "_events", None)
        if events is not None and hasattr(events, "wake"):
            events.wake(prompt_id)

    async def wait_for_history(
        self,
        prompt_id: str,
        timeout: float | None = None,
        *,
        cancel_check=None,
    ) -> tuple[dict | None, str | None]:
        budget = self.timeout if timeout is None else max(0.0, timeout)
        deadline = time.monotonic() + budget
        events = self.start_events()
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                if cancel_check is not None and cancel_check():
                    return None, f"等待已取消。prompt_id: {prompt_id}"
                if getattr(self, "_closed", False):
                    return None, f"等待中断，插件连接已关闭。任务可能仍在执行。prompt_id: {prompt_id}，可继续查询该任务。"
                state = self.execution_progress(prompt_id)
                if state.get("event") in {"execution_error", "execution_interrupted"}:
                    return {
                        "status": {"status_str": "error", "messages": [[state["event"], state]]},
                        "outputs": {},
                    }, None
                request_budget = min(self.request_timeout, remaining)
                request_timed_out = False
                try:
                    if events is None:
                        entry = await asyncio.wait_for(self.get_history_entry(prompt_id), request_budget)
                    else:
                        request = asyncio.create_task(
                            asyncio.wait_for(self.get_history_entry(prompt_id), request_budget)
                        )
                        signal = asyncio.create_task(events.wait(prompt_id, remaining))
                        try:
                            done, _ = await asyncio.wait(
                                {request, signal},
                                timeout=remaining,
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if cancel_check is not None and cancel_check():
                                return None, f"等待已取消。prompt_id: {prompt_id}"
                            state = self.execution_progress(prompt_id)
                            if state.get("event") in {"execution_error", "execution_interrupted"}:
                                return {
                                    "status": {"status_str": "error", "messages": [[state["event"], state]]},
                                    "outputs": {},
                                }, None
                            if not done:
                                break
                            entry = await asyncio.wait_for(
                                request, max(0.001, deadline - time.monotonic())
                            )
                        finally:
                            for task in (request, signal):
                                if not task.done():
                                    task.cancel()
                            await asyncio.gather(request, signal, return_exceptions=True)
                except TimeoutError:
                    entry = None
                    request_timed_out = True
                    state = self.execution_progress(prompt_id)
                if entry is not None:
                    return entry, None
                if cancel_check is not None and cancel_check():
                    return None, f"等待已取消。prompt_id: {prompt_id}"
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if request_timed_out or state.get("event") == "execution_success":
                    interval = min(0.2, remaining)
                elif events is not None and getattr(events, "connected", False):
                    interval = min(15.0, remaining)
                else:
                    interval = min(2.0, remaining)
                if events is not None:
                    await events.wait(prompt_id, interval)
                else:
                    await asyncio.sleep(interval)
        finally:
            if events is not None:
                events.forget(prompt_id)
        return None, f"等待超时（{budget:g}s），任务可能仍在排队或执行。prompt_id: {prompt_id}，可继续查询该任务。"

    # ------------------------------------------------------------------
    # Resource Snapshots (with separated diffusion_models / checkpoints provenance)
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_model_sources_from_object_info(obj: dict) -> tuple[dict[str, str], list[str], list[str]]:
        sources: dict[str, str] = {}
        diff_models: list[str] = []
        ckpts: list[str] = []
        unet_node = obj.get("UNETLoader")
        if isinstance(unet_node, dict):
            req = (unet_node.get("input") or {}).get("required") or {}
            for name in extract_combo_options(req.get("unet_name")):
                if isinstance(name, str) and name:
                    sources.setdefault(name, "diffusion_models")
                    if name not in diff_models:
                        diff_models.append(name)
        for ckpt_cls in ("CheckpointLoaderSimple", "CheckpointLoader"):
            node = obj.get(ckpt_cls)
            if isinstance(node, dict):
                req = (node.get("input") or {}).get("required") or {}
                for name in extract_combo_options(req.get("ckpt_name")):
                    if isinstance(name, str) and name:
                        sources.setdefault(name, "checkpoints")
                        if name not in ckpts:
                            ckpts.append(name)
        return sources, diff_models, ckpts

    async def _node_resource_snapshot(self, *, force_refresh: bool = False) -> tuple[dict, set[str]] | None:
        """从加载节点读取目录，包括自定义节点提供的资源。"""
        if (
            self._object_info_lock.locked()
            or time.monotonic() < getattr(self, "_object_info_slow_until", 0.0)
        ):
            return None
        cap = 15.0 if force_refresh else 5.0
        deadline = min(self.request_timeout, cap)
        try:
            async with asyncio.timeout(deadline):
                obj = await self.get_object_info(force_refresh=force_refresh)
        except TimeoutError:
            self._object_info_slow_until = time.monotonic() + 300.0
            obj = None
        if not obj:
            return None
        resources, available = node_resource_snapshot(obj)
        sources, diff_models, ckpts = self._extract_model_sources_from_object_info(obj)
        if sources:
            resources["model_sources"] = sources
            resources["diffusion_models"] = diff_models
            resources["checkpoints"] = ckpts
        return resources, available

    async def _folder_resource_snapshot(self) -> tuple[dict, set[str]] | None:
        """仅读模型分类接口，无需加载全量节点定义，同时保留 diffusion_models / checkpoints 来源区分。"""
        deadline = min(self.request_timeout, 5.0)
        folders = (
            ("diffusion_models", "unet_name"),
            ("checkpoints", "unet_name"),
            ("loras", "lora_name"),
            ("text_encoders", "clip_name"),
            ("vae", "vae_name"),
        )

        async def folder_files(folder: str):
            try:
                async with asyncio.timeout(deadline):
                    return await self.list_models_folder(folder)
            except TimeoutError:
                return None

        listings = await asyncio.gather(*(folder_files(folder) for folder, _ in folders))
        resources: dict[str, Any] = {
            "unet_name": [],
            "lora_name": [],
            "clip_name": [],
            "vae_name": [],
            "diffusion_models": [],
            "checkpoints": [],
            "model_sources": {},
        }
        available: set[str] = set()
        for (folder, field), names in zip(folders, listings):
            if names is not None:
                resources[field].extend(names)
                available.add(field)
                if folder in {"diffusion_models", "checkpoints"}:
                    resources[folder] = list(names)
                    for name in names:
                        resources["model_sources"].setdefault(name, folder)
        return (resources, available) if available else None

    async def generation_resources(
        self,
        force_refresh: bool = False,
        *,
        prefer_folders: bool = False,
    ) -> dict:
        """Fast catalog for generation; full LoRA enrichment never holds this lock."""
        async with self._resource_lock:
            cached = self._load_cache()
            previous = (cached or {}).get("resources", {})
            old_models = previous.get("unet_name") or []
            unique_models = model_names(old_models)
            has_model_aliases = len(old_models) != len(unique_models)
            fresh = (
                not force_refresh
                and not has_model_aliases
                and cached
                and self.cache_ttl > 0
                and time.time() - cached.get("fetched_at", 0) < self.cache_ttl
            )
            if not fresh:
                if force_refresh:
                    self._lora_manager_catalog_cache = None
                    self._lora_manager_catalog_at = 0.0
                    self._lora_manager_checkpoints_cache = None
                    self._lora_manager_embeddings_cache = None
                direct = prefer_folders and not cached
                if direct:
                    snapshot = await self._folder_resource_snapshot()
                    from_node_catalog = snapshot is None
                    if snapshot is None:
                        snapshot = await self._node_resource_snapshot(force_refresh=force_refresh)
                else:
                    snapshot = await self._node_resource_snapshot(force_refresh=force_refresh)
                    from_node_catalog = snapshot is not None
                    if snapshot is None:
                        snapshot = await self._folder_resource_snapshot()
                if snapshot is not None:
                    resources, available = snapshot
                    for field in ("unet_name", "lora_name", "clip_name", "vae_name"):
                        if field not in available and field in previous:
                            resources[field] = copy.deepcopy(previous[field])
                    if "unet_name" not in available:
                        for extra_key in ("model_sources", "diffusion_models", "checkpoints"):
                            if extra_key in previous and extra_key not in resources:
                                resources[extra_key] = copy.deepcopy(previous[extra_key])
                    resources["embeddings"] = previous.get("embeddings", [])
                    resources["unet_name"] = model_names(resources["unet_name"])
                    resources["model_meta"] = model_metadata(
                        previous.get("model_meta", {}), resources["unet_name"]
                    )
                    resources["lora_meta"] = {
                        name: info
                        for name, info in previous.get("lora_meta", {}).items()
                        if name in resources.get("lora_name", [])
                    }
                    same_loras = set(resources["lora_name"]) == set(previous.get("lora_name") or [])
                    refresh_loras = "lora_name" in available
                    retain_enrichment = same_loras and not (force_refresh and refresh_loras)
                    prev_full = bool((cached or {}).get("lora_metadata_full") or (cached or {}).get("lora_metadata_v4"))
                    prev_cat = bool((cached or {}).get("lora_catalog_ready"))
                    full_flag = bool(retain_enrichment and prev_full)
                    cat_flag = bool(retain_enrichment and not refresh_loras and prev_cat)
                    cached = {
                        **(cached or {}),
                        "schema_version": CACHE_SCHEMA_VERSION,
                        "fetched_at": time.time(),
                        "resources": resources,
                        "from_node_catalog": from_node_catalog,
                        "lora_metadata_full": full_flag,
                        "lora_catalog_ready": cat_flag,
                        "lora_metadata_v4": full_flag,
                    }
                    self._save_cache(cached)
                elif has_model_aliases:
                    cached = copy.deepcopy(cached)
                    cached["resources"]["unet_name"] = unique_models
                    cached["resources"]["model_meta"] = model_metadata(
                        previous.get("model_meta", {}), unique_models
                    )
                    self._save_cache(cached)
            resources = copy.deepcopy(
                (cached or {}).get(
                    "resources",
                    {
                        "unet_name": [],
                        "lora_name": [],
                        "clip_name": [],
                        "vae_name": [],
                        "lora_meta": {},
                    },
                )
            )
        self._start_metadata_refresh()
        return resources

    def _start_metadata_refresh(self) -> None:
        cached = self._memory_cache
        if (
            self._closed
            or not cached
            or (cached.get("lora_catalog_ready") and cached.get("schema_version") == CACHE_SCHEMA_VERSION)
        ):
            return
        if self._metadata_task is None or self._metadata_task.done():
            self._metadata_task = asyncio.create_task(self._enrich_catalog())

    async def _enrich_catalog(self, full: bool = False) -> None:
        cached = self._load_cache()
        if not cached:
            return
        names = list(cached["resources"].get("lora_name", []))
        try:
            catalog = await self.get_lora_manager_catalog()
            if full:
                metadata = await self._fetch_lora_trigger_words(names, lora_manager_catalog=catalog)
            else:
                metadata = {}
                for name in names:
                    raw = next((catalog[key] for key in lora_key_variants(name) if key in catalog), None)
                    if raw:
                        metadata[name] = raw

            # 可选：若 LoRA Manager 可用，顺带拉取底模元数据（不阻塞/失败静默）
            ckpt_catalog: dict[str, dict] = {}
            if self._lora_manager_available is True:
                ckpt_catalog = await self.get_lora_manager_checkpoints()

            embeddings = await self.get_embeddings()
            async with self._resource_lock:
                current = self._load_cache()
                if current and current.get("fetched_at") == cached.get("fetched_at"):
                    updated = copy.deepcopy(current)
                    merged = updated["resources"].setdefault("lora_meta", {})
                    for name, info in metadata.items():
                        if not full:
                            previous = merged.get(name, {})
                            trusted = self.normalize_lora_metadata(info).get("trigger_words") or []
                            info = self.normalize_lora_metadata(info, fallback=previous)
                            if trusted or "trusted_trigger_words" in previous:
                                info["trusted_trigger_words"] = list(
                                    dict.fromkeys(
                                        list(previous.get("trusted_trigger_words") or []) + trusted
                                    )
                                )
                        merged[name] = {**merged.get(name, {}), **info}
                    if ckpt_catalog:
                        model_meta = updated["resources"].setdefault("model_meta", {})
                        for mname in updated["resources"].get("unet_name", []):
                            raw_m = next(
                                (ckpt_catalog[k] for k in lora_key_variants(mname) if k in ckpt_catalog),
                                None,
                            )
                            if raw_m:
                                norm_m = self.normalize_lora_metadata(raw_m, fallback=model_meta.get(mname))
                                if norm_m:
                                    model_meta[mname] = {**model_meta.get(mname, {}), **norm_m}
                    if embeddings is not None:
                        updated["resources"]["embeddings"] = embeddings
                    full_flag = full or bool(updated.get("lora_metadata_full") or updated.get("lora_metadata_v4"))
                    updated["schema_version"] = CACHE_SCHEMA_VERSION
                    updated["lora_metadata_full"] = full_flag
                    updated["lora_metadata_v4"] = full_flag
                    updated["lora_catalog_ready"] = True
                    self._save_cache(updated)
        except Exception as e:
            logger.warning(f"[ComfyUIDirect] 后台资源补全失败: {e}")

    async def selected_lora_metadata(
        self,
        resources: dict,
        names: list[str],
        require_trusted: bool = False,
        *,
        allow_online: bool = True,
    ) -> dict:
        """Enrich only selected files for compatibility checks/known triggers."""
        if not allow_online:
            catalog = (await self.catalog_resources()).get("lora_meta") or {}
            available = resources.setdefault("lora_meta", {})
            for name in names:
                if name in catalog:
                    available[name] = {**catalog[name], **available.get(name, {})}
        missing = [
            name
            for name in names
            if not (resources.get("lora_meta") or {}).get(name)
            or (require_trusted and "trusted_trigger_words" not in resources["lora_meta"][name])
        ]
        if missing:
            lm_catalog = (
                self._lora_manager_catalog_cache
                if (
                    self.lora_manager_enabled
                    and self._lora_manager_catalog_cache is not None
                    and (time.monotonic() - self._lora_manager_catalog_at)
                    < max(30, int(self.cache_ttl or 600))
                )
                else None
            )
            metadata = await self._fetch_lora_trigger_words(
                missing,
                allow_online=allow_online,
                lora_manager_catalog=lm_catalog,
            )
            available = resources.setdefault("lora_meta", {})
            for name, info in metadata.items():
                available[name] = {**available.get(name, {}), **info}
            async with self._resource_lock:
                cached = self._load_cache()
                if cached:
                    updated = copy.deepcopy(cached)
                    known_names = updated["resources"].get("lora_name", [])
                    local = updated["resources"].setdefault("lora_meta", {})
                    for name, info in metadata.items():
                        if name in known_names:
                            local[name] = {**local.get(name, {}), **info}
                    self._save_cache(updated)
        return resources

    def start_warmup(self) -> None:
        if not self._closed and (self._warmup_task is None or self._warmup_task.done()):
            self._warmup_task = asyncio.create_task(self.warm_up_cache())
