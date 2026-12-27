"""ComfyUI server stats, workflow pre-flight validation & admin operations (`comfyui_server`)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from astrbot.api import FunctionTool

try:
    from astrbot.api.agents import AstrAgentContext, ContextWrapper
except ImportError:
    from astrbot.core.agent.run_context import ContextWrapper
    from astrbot.core.astr_agent_context import AstrAgentContext

from ..arguments import as_bool
from ..clients.comfyui import ComfyUIClient
from ..workflows.validator import validate_workflow_graph
from .formatters import ErrorCode, err, ok_action, ok_item, ok_list


_ALLOWED_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"})


def _build_server_description(allow_unsafe: bool) -> str:
    safe_part = (
        "Inspect ComfyUI server GPU/VRAM/RAM/version/capabilities (action='stats') "
        "and run fast pre-flight workflow JSON validation against live node schemas "
        "(action='validate_workflow').\n"
    )
    unsafe_part = (
        "Admin-enabled actions: action='free_memory' (unload models/clear VRAM with before/after delta), "
        "action='upload_file' (upload local image to ComfyUI input/kuyo_comfyflow), "
        "action='logs' (tail recent server logs for crash diagnosis), "
        "action='clear_queue' (clear all pending backend jobs).\n"
        if allow_unsafe
        else "Admin actions (free_memory/upload_file/logs/clear_queue) are disabled by allow_llm_unsafe_tools=false.\n"
    )
    return (
        safe_part
        + unsafe_part
        + "Typical flow: check action='stats' before high-res runs or on OOM; run action='validate_workflow' "
        "on custom workflow JSON strings before submission."
    )


def _build_server_schema(allow_unsafe: bool) -> dict[str, Any]:
    actions = ["stats", "validate_workflow"]
    if allow_unsafe:
        actions.extend(["free_memory", "upload_file", "logs", "clear_queue"])
    props: dict[str, Any] = {
        "action": {
            "type": "string",
            "enum": actions,
            "description": (
                "Server operation: stats=GPU VRAM/RAM/capabilities/queue depth, "
                "validate_workflow=pre-flight validate workflow JSON against live ComfyUI node schemas"
                + (
                    ", free_memory=unload models & free VRAM, upload_file=upload local image to ComfyUI, "
                    "logs=tail recent server logs, clear_queue=clear pending backend queue"
                    if allow_unsafe
                    else ""
                )
                + "."
            ),
        },
        "workflow": {
            "type": "string",
            "description": (
                "Workflow JSON string (for action='validate_workflow'). "
                "Local file paths are only accepted when allow_llm_unsafe_tools=true."
            ),
        },
    }
    if allow_unsafe:
        props["unload_models"] = {
            "type": "boolean",
            "description": "For action='free_memory': unload loaded models from VRAM (default true).",
        }
        props["free_memory"] = {
            "type": "boolean",
            "description": "For action='free_memory': clear execution cache memory (default true).",
        }
        props["path"] = {
            "type": "string",
            "description": "For action='upload_file': local image file path to upload to ComfyUI.",
        }
        props["subfolder"] = {
            "type": "string",
            "description": "For action='upload_file': target ComfyUI input subfolder (default 'kuyo_comfyflow').",
        }
        props["tail"] = {
            "type": "integer",
            "minimum": 1,
            "maximum": 200,
            "description": "For action='logs': number of recent server log lines to fetch (1-200, default 50).",
        }
    return {
        "type": "object",
        "properties": props,
        "required": ["action"],
    }


def _gb(value: Any) -> float | None:
    try:
        return round(float(value) / (1024 ** 3), 2)
    except (TypeError, ValueError):
        return None


def _mb(value: Any) -> float | None:
    try:
        return round(float(value) / (1024 ** 2), 1)
    except (TypeError, ValueError):
        return None


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(val)))
    except (TypeError, ValueError):
        return default


class ComfyuiServerTool(FunctionTool[AstrAgentContext]):
    """ComfyUI server diagnostics, fast workflow validation & admin operations (`comfyui_server`)."""

    def __init__(
        self,
        client: ComfyUIClient | None = None,
        config: dict[str, Any] | None = None,
        *,
        allow_unsafe: bool = False,
        output_dir: Path | str | None = None,
        **kwargs: Any,
    ) -> None:
        self.client = client
        self.config = config or {}
        self.allow_unsafe = bool(allow_unsafe)
        raw_out = output_dir
        if raw_out is None and isinstance(self.config, dict) and self.config.get("output_dir"):
            raw_out = self.config.get("output_dir")
        if raw_out is None and kwargs.get("image_cache") is not None:
            raw_out = getattr(kwargs["image_cache"], "root", None) or getattr(kwargs["image_cache"], "output_dir", None)
        self.output_dir: Path | None = Path(raw_out) if raw_out is not None else None

        self.name = "comfyui_server"
        self.description = _build_server_description(self.allow_unsafe)
        self.parameters = _build_server_schema(self.allow_unsafe)
        self.handler = None
        self.handler_module_path = None
        self.active = True
        self.is_background_task = False
        self.execution_timeout = None

    async def _action_stats(self) -> str:
        assert self.client is not None
        stats_task = self.client.get_system_stats()
        depth_task = (
            self.client.get_queue_depth()
            if hasattr(self.client, "get_queue_depth")
            else asyncio.sleep(0, result=None)
        )
        cap_task = (
            self.client.probe_capabilities()
            if hasattr(self.client, "probe_capabilities")
            else asyncio.sleep(0, result=None)
        )
        stats, depth, cap = await asyncio.gather(
            stats_task, depth_task, cap_task, return_exceptions=True
        )
        if not isinstance(stats, dict):
            return err(
                ErrorCode.COMFYUI_UNREACHABLE,
                "无法获取 ComfyUI 系统状态，请检查服务是否在线。",
            )

        sysinfo = stats.get("system") if isinstance(stats.get("system"), dict) else {}
        devices_out = []
        for dev in stats.get("devices") or []:
            if not isinstance(dev, dict):
                continue
            d_entry = {
                "name": dev.get("name") or "?",
                "type": dev.get("type") or "",
                "vram_total_gb": _gb(dev.get("vram_total")),
                "vram_free_gb": _gb(dev.get("vram_free")),
                "torch_vram_free_gb": _gb(dev.get("torch_vram_free")),
            }
            devices_out.append({k: v for k, v in d_entry.items() if v not in (None, "")})

        argv = sysinfo.get("argv") if isinstance(sysinfo.get("argv"), list) else []
        flags = [str(a) for a in argv if isinstance(a, str) and a.startswith("--")][:16]

        crystools = (
            self.client.get_crystools_stats()
            if hasattr(self.client, "get_crystools_stats")
            else None
        )
        payload: dict[str, Any] = {
            "comfyui_version": sysinfo.get("comfyui_version"),
            "pytorch_version": sysinfo.get("pytorch_version"),
            "python_version": sysinfo.get("python_version"),
            "os": sysinfo.get("os"),
            "ram_total_gb": _gb(sysinfo.get("ram_total")),
            "ram_free_gb": _gb(sysinfo.get("ram_free")),
            "argv_flags": flags or None,
            "devices": devices_out,
            "queue_remaining": depth if isinstance(depth, int) else None,
            "crystools": crystools,
            "capabilities": cap if isinstance(cap, dict) else None,
        }
        return ok_item(
            "server_stats",
            {k: v for k, v in payload.items() if v is not None},
            budget=4500,
        )

    def _parse_workflow_input(self, raw: str) -> tuple[dict[str, Any] | None, str | None, ErrorCode | None]:
        raw = (raw or "").strip()
        if not raw:
            return None, "workflow 不能为空。", ErrorCode.INVALID_ARGUMENT
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as inline_err:
            if not self.allow_unsafe:
                return (
                    None,
                    f"workflow JSON 解析失败（{inline_err}）；未开启 allow_llm_unsafe_tools 时不允许读取本地文件路径。",
                    ErrorCode.PERMISSION_DENIED if ("/" in raw or "\\" in raw or raw.endswith(".json")) else ErrorCode.INVALID_ARGUMENT,
                )
            try:
                p = Path(raw).expanduser()
                if not p.is_file():
                    return None, f"workflow 路径无效且非合法 JSON：{inline_err}", ErrorCode.INVALID_ARGUMENT
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as e:
                return None, f"读取工作流文件失败：{e}", ErrorCode.INVALID_ARGUMENT
        if not isinstance(data, dict):
            return None, "workflow JSON 必须是对象（node_id -> node）。", ErrorCode.INVALID_ARGUMENT
        return data, None, None

    async def _action_validate_workflow(self, raw: str) -> str:
        assert self.client is not None
        wf, parse_err, parse_code = await asyncio.to_thread(self._parse_workflow_input, raw)
        if parse_err or wf is None:
            return err(parse_code or ErrorCode.INVALID_ARGUMENT, parse_err or "工作流解析失败。")

        replacements: dict[str, Any] = {}
        if hasattr(self.client, "get_node_replacements"):
            try:
                replacements = await self.client.get_node_replacements()
            except Exception:
                replacements = {}

        known_classes = (
            list((getattr(self.client, "_object_info", None) or {}).keys()) or None
        )
        result = await validate_workflow_graph(
            wf,
            self.client.get_nodes_info,
            node_replacements=replacements or None,
            known_classes=known_classes,
        )
        return ok_item(
            "workflow_validation",
            result,
            hint=(
                "全部节点与连线校验通过，可安全提交。"
                if result.get("valid")
                else "请按 errors 中的 node_id、input 与 valid_sample 修正后再提交。"
            ),
            budget=4500,
        )

    async def _action_free_memory(self, kwargs: dict[str, Any]) -> str:
        assert self.client is not None
        unload = as_bool(kwargs.get("unload_models", True), default=True)
        free_cache = as_bool(kwargs.get("free_memory", True), default=True)
        if hasattr(self.client, "free_memory_detailed"):
            res = await self.client.free_memory_detailed(
                unload_models=unload, free_memory=free_cache
            )
            if not res.get("ok"):
                return err(ErrorCode.COMFYUI_UNREACHABLE, "释放显存失败：无法连接 ComfyUI。")
            return ok_action(
                "memory_freed",
                data={
                    "unload_models": unload,
                    "free_memory": free_cache,
                    "vram_free_before_gb": _gb(res.get("vram_free_before")),
                    "vram_free_after_gb": _gb(res.get("vram_free_after")),
                    "freed_vram_mb": _mb(res.get("freed_vram_bytes")),
                },
            )
        ok = await self.client.free_memory(unload_models=unload, free_cache=free_cache)
        return (
            ok_action("memory_freed", data={"unload_models": unload, "free_memory": free_cache})
            if ok
            else err(ErrorCode.COMFYUI_UNREACHABLE, "释放显存失败：无法连接 ComfyUI。")
        )

    async def _action_upload_file(self, kwargs: dict[str, Any]) -> str:
        assert self.client is not None
        raw_path = str(kwargs.get("path") or "").strip()
        if not raw_path:
            return err(ErrorCode.INVALID_ARGUMENT, "action='upload_file' 必须提供 path。")

        max_bytes = 25 * 1024 * 1024
        if hasattr(self.client, "capabilities"):
            if not self.client.capabilities.probed:
                await self.client.probe_capabilities()
            max_bytes = self.client.capabilities.max_upload_size

        # 强制使用 common.resolve_allowed_upload_path 执行路径白名单 + 上限校验（永不绕过白名单）
        from .common import resolve_allowed_upload_path

        resolved, path_code, path_err = resolve_allowed_upload_path(
            raw_path,
            self.config,
            output_dir=self.output_dir,
            allow_arbitrary=False,
            max_bytes=max_bytes,
        )
        if path_err or resolved is None:
            return err(path_code or ErrorCode.PERMISSION_DENIED, path_err or "文件路径无效。")

        if resolved.suffix.casefold() not in _ALLOWED_IMAGE_EXTS:
            return err(
                ErrorCode.INVALID_ARGUMENT,
                f"不支持的图片扩展名 {resolved.suffix}；仅支持 {', '.join(sorted(_ALLOWED_IMAGE_EXTS))}。",
            )

        try:
            size = resolved.stat().st_size
            if size > max_bytes:
                return err(
                    ErrorCode.IMAGE_TOO_LARGE,
                    f"图片大小 {_mb(size)} MiB 超过服务端上限 {_mb(max_bytes)} MiB。",
                )
            content = await asyncio.to_thread(resolved.read_bytes)
        except OSError as e:
            return err(ErrorCode.INTERNAL_ERROR, f"读取文件失败：{e}")

        subfolder = str(kwargs.get("subfolder") or "kuyo_comfyflow").strip().strip("/")
        ref, upload_err = await self.client.upload_image(
            resolved.name, content, subfolder=subfolder
        )
        if upload_err or not ref:
            return err(ErrorCode.COMFYUI_UNREACHABLE, upload_err or "上传失败。")
        return ok_action(
            "uploaded",
            data={"name": resolved.name, "subfolder": subfolder, "type": "input", "ref": ref},
        )

    async def _action_logs(self, kwargs: dict[str, Any]) -> str:
        assert self.client is not None
        tail = _clamp_int(kwargs.get("tail"), 50, 1, 200)
        entries = await self.client.get_server_logs(tail=tail)
        if not entries:
            return ok_list(
                "server_logs",
                [],
                total=0,
                hint="服务端未返回日志（可能版本不支持 /internal/logs/raw 或日志为空）。",
            )
        lines = [
            {"t": e.get("t"), "m": str(e.get("m") or "").rstrip()[:300]}
            for e in entries
        ]
        return ok_list("server_logs", lines, total=len(lines), budget=4500)

    async def _action_clear_queue(self) -> str:
        assert self.client is not None
        ok = await self.client.clear_queue()
        return (
            ok_action("queue_cleared")
            if ok
            else err(ErrorCode.COMFYUI_UNREACHABLE, "清空队列失败：无法连接 ComfyUI。")
        )

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> str:
        action = str(kwargs.get("action") or "stats").strip().lower()
        if action not in {"stats", "validate_workflow", "free_memory", "upload_file", "logs", "clear_queue"}:
            return err(
                ErrorCode.INVALID_ARGUMENT,
                f"不支持的 action='{action}'。",
                recovery=["action 支持 stats / validate_workflow" + (" / free_memory / upload_file / logs / clear_queue" if self.allow_unsafe else "") + "。"],
            )
        if action in {"free_memory", "upload_file", "logs", "clear_queue"} and not self.allow_unsafe:
            return err(
                ErrorCode.PERMISSION_DENIED,
                f"action='{action}' 需要管理员在插件配置中开启 allow_llm_unsafe_tools。",
            )
        if self.client is None:
            return err(ErrorCode.COMFYUI_UNREACHABLE, "ComfyUI 客户端未初始化。")

        if action == "stats":
            return await self._action_stats()
        if action == "validate_workflow":
            return await self._action_validate_workflow(str(kwargs.get("workflow") or ""))
        if action == "free_memory":
            return await self._action_free_memory(kwargs)
        if action == "upload_file":
            return await self._action_upload_file(kwargs)
        if action == "logs":
            return await self._action_logs(kwargs)
        return await self._action_clear_queue()
