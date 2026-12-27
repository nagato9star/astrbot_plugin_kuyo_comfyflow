"""ComfyUI 服务端能力探测与懒惰 404 缓存层。

职责：
1. 连接/重连时并发探测轻量能力端点：
   - GET /features：supports_preview_metadata、max_upload_size 等服务端特性标志
   - GET /extensions：零 404 成本识别已装生态扩展（LoRA Manager、rgthree、Crystools、ComfyUI-Manager）
   - GET /models：动态发现服务端注册的模型目录
2. 对较新或可选端点提供带冷却 TTL 的懒惰 404 缓存，避免重复轰炸不支持的路由。
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .transport import ComfyTransport

DEFAULT_MAX_UPLOAD_SIZE = 100 * 1024 * 1024  # 100 MiB (ComfyUI 默认上限)
DEFAULT_MODEL_FOLDERS: tuple[str, ...] = (
    "diffusion_models",
    "checkpoints",
    "loras",
    "text_encoders",
    "vae",
    "controlnet",
    "upscale_models",
    "clip_vision",
    "embeddings",
)

# 懒惰能力键与对应端点映射（用于文档化与状态摘要）
LAZY_ENDPOINT_MAP: dict[str, str] = {
    "jobs": "/api/jobs",
    "userdata": "/api/userdata",
    "userdata_v2": "/api/v2/userdata",
    "experiment_models": "/api/experiment/models",
    "node_replacements": "/api/node_replacements",
    "workflow_templates": "/api/workflow_templates",
    "lm_loras": "/api/lm/loras/list",
    "lm_checkpoints": "/api/lm/checkpoints/list",
    "lm_embeddings": "/api/lm/embeddings/list",
    "lm_recipes": "/api/lm/recipes/list",
    "rgthree_loras": "/rgthree/api/loras/info",
    "internal_logs": "/internal/logs/raw",
}

_EXTENSION_SIGNATURES: dict[str, tuple[str, ...]] = {
    "lora_manager": ("lora-manager", "lora_manager", "loramanager"),
    "rgthree": ("rgthree",),
    "crystools": ("crystools",),
    "comfyui_manager": ("comfyui-manager", "comfyui_manager"),
}


class CapabilityDetector:
    """ComfyUI 服务端能力探测器与懒惰 404 缓存。"""

    def __init__(
        self,
        transport: ComfyTransport,
        *,
        probe_ttl: float = 300.0,
        negative_ttl: float = 120.0,
    ) -> None:
        self.transport = transport
        self.probe_ttl = max(10.0, float(probe_ttl))
        self.negative_ttl = max(10.0, float(negative_ttl))
        self._probe_lock = asyncio.Lock()

        self.probed: bool = False
        self.probed_at: float = 0.0
        self.features: dict[str, Any] = {
            "supports_preview_metadata": False,
            "max_upload_size": DEFAULT_MAX_UPLOAD_SIZE,
        }
        self.extensions: list[str] = []
        self.detected_extensions: dict[str, bool] = {
            name: False for name in _EXTENSION_SIGNATURES
        }
        self.model_folders: list[str] = []
        # cap_key -> (available, recorded_monotonic_time)
        self._endpoint_caps: dict[str, tuple[bool, float]] = {}

    @property
    def supports_preview_metadata(self) -> bool:
        return bool(self.features.get("supports_preview_metadata", False))

    @property
    def max_upload_size(self) -> int:
        raw = self.features.get("max_upload_size")
        try:
            size = int(raw)
            if size > 0:
                return size
        except (TypeError, ValueError):
            pass
        return DEFAULT_MAX_UPLOAD_SIZE

    def has_extension(self, name: str) -> bool:
        return bool(self.detected_extensions.get(name, False))

    def reset(self) -> None:
        """在连接重建/重连后清空探测时间戳与负缓存，允许重新发现新能力。"""
        self.probed = False
        self.probed_at = 0.0
        self._endpoint_caps.clear()

    def is_available(self, cap: str) -> bool | None:
        """返回端点能力的缓存状态；None 表示未知或负缓存已过冷却期。"""
        record = self._endpoint_caps.get(cap)
        if record is None:
            return None
        available, ts = record
        if available:
            return True
        if time.monotonic() - ts >= self.negative_ttl:
            return None
        return False

    def can_try(self, cap: str) -> bool:
        """判断当前是否应尝试请求某可选端点（仅在负缓存冷却期内返回 False）。"""
        return self.is_available(cap) is not False

    def mark(self, cap: str, available: bool) -> None:
        """记录某可选端点的探测结果（支持/404 不可用）。"""
        self._endpoint_caps[cap] = (bool(available), time.monotonic())

    def mark_from_status(self, cap: str, status_code: int) -> None:
        """根据 HTTP 状态码更新能力缓存（2xx 标记可用，404/405/501 标记不可用）。"""
        if 200 <= status_code < 300:
            self.mark(cap, True)
        elif status_code in {404, 405, 501}:
            self.mark(cap, False)

    @staticmethod
    def _detect_extensions(ext_urls: list[str]) -> dict[str, bool]:
        lowered = [str(u).casefold() for u in ext_urls if isinstance(u, str)]
        detected: dict[str, bool] = {}
        for name, signatures in _EXTENSION_SIGNATURES.items():
            detected[name] = any(
                sig in url for url in lowered for sig in signatures
            )
        return detected

    async def probe(self, *, force: bool = False) -> dict[str, Any]:
        """并发探测 /features、/extensions、/models 并更新能力快照。"""
        now = time.monotonic()
        if not force and self.probed and (now - self.probed_at) < self.probe_ttl:
            return self.summary()

        async with self._probe_lock:
            now = time.monotonic()
            if not force and self.probed and (now - self.probed_at) < self.probe_ttl:
                return self.summary()

            feat_res, ext_res, models_res = await asyncio.gather(
                self.transport.get_features(),
                self.transport.get_extensions(),
                self.transport.get_models(),
                return_exceptions=True,
            )

            # 1) /features
            if not isinstance(feat_res, Exception):
                feat_data, feat_status = feat_res
                if isinstance(feat_data, dict):
                    merged = {
                        "supports_preview_metadata": False,
                        "max_upload_size": DEFAULT_MAX_UPLOAD_SIZE,
                        **feat_data,
                    }
                    self.features = merged
                elif feat_status in {404, 405}:
                    self.features = {
                        "supports_preview_metadata": False,
                        "max_upload_size": DEFAULT_MAX_UPLOAD_SIZE,
                    }

            # 2) /extensions
            if not isinstance(ext_res, Exception):
                ext_data, _ = ext_res
                if isinstance(ext_data, list):
                    self.extensions = [str(x) for x in ext_data if isinstance(x, str)]
                    self.detected_extensions = self._detect_extensions(self.extensions)
                    # 利用已发现的扩展零成本预热部分负缓存：仅当明确拿到了非空扩展列表
                    # 且未包含某插件时，不在首轮盲目否定（因部分纯后端扩展不注册 WEB_DIRECTORY），
                    # 但检测为 True 时可作为明确正向信号供上层优先启用。

            # 3) /models
            if not isinstance(models_res, Exception):
                folders_data, _ = models_res
                if isinstance(folders_data, list):
                    cleaned = [
                        str(f).strip()
                        for f in folders_data
                        if isinstance(f, str) and str(f).strip()
                    ]
                    if cleaned:
                        self.model_folders = cleaned

            self.probed = True
            self.probed_at = time.monotonic()
            return self.summary()

    def get_model_folders(self) -> list[str]:
        """返回已探测到的模型目录列表；未探测或服务端不支持时回退默认目录列表。"""
        return list(self.model_folders) if self.model_folders else list(DEFAULT_MODEL_FOLDERS)

    def summary(self) -> dict[str, Any]:
        """返回结构化能力摘要，供 comfyui_server(action='stats') 与诊断使用。"""
        now = time.monotonic()
        endpoints: dict[str, bool | str] = {}
        for key in LAZY_ENDPOINT_MAP:
            rec = self._endpoint_caps.get(key)
            if rec is None:
                endpoints[key] = "unknown"
            else:
                avail, ts = rec
                if avail:
                    endpoints[key] = True
                elif (now - ts) >= self.negative_ttl:
                    endpoints[key] = "unknown"
                else:
                    endpoints[key] = False
        return {
            "probed": self.probed,
            "supports_preview_metadata": self.supports_preview_metadata,
            "max_upload_size": self.max_upload_size,
            "features": dict(self.features),
            "extensions": dict(self.detected_extensions),
            "extension_count": len(self.extensions),
            "model_folders": self.get_model_folders(),
            "endpoints": endpoints,
        }
