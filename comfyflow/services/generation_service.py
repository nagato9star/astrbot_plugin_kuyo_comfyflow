"""Shared generation & edit orchestration service (Layer 4).

Used by ``comfyflow.tools.draw``, ``comfyflow.tools.edit``, and ``comfyflow.studio.runs``
to avoid duplicating resource resolution, loader provenance checks, pre-flight workflow
validation, output downloading, history persistence, and error-envelope mapping.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path
from typing import Any

from astrbot.api import logger

from ..clients.comfyui import ComfyUIClient, extract_history_outputs
from ..clients.transport import (
    ComfyTransportError,
    PromptValidationError,
    SubmitUncertainError,
)
from ..resources.catalog import (
    canonical_family,
    exact_matches,
    filename_matches,
    filter_family,
    match_lora_resources,
    metadata_for,
    model_argument,
    resource_family,
    selection_error,
)
from ..resources.search_index import suggest_candidates
from ..storage.images import save_image
from ..storage.recipes import RecipeStore
from ..tools.formatters import ErrorCode, err
from ..workflows.slots import parse_lora
from ..workflows.validator import validate_workflow_graph

_UNET_LOADER_CLASSES = frozenset(
    {
        "UNETLoader",
        "DiffusionModelLoader",
        "UnetLoaderGGUF",
        "UNETLoaderMultiGPU",
        "NunchakuFluxDiTLoader",
        "NunchakuQwenImageDiTLoader",
    }
)
_CHECKPOINT_LOADER_CLASSES = frozenset(
    {
        "CheckpointLoaderSimple",
        "CheckpointLoader",
        "CheckpointLoaderSimpleShared",
        "CheckpointLoaderNF4",
    }
)


def _norm_path(value: str) -> str:
    return str(value or "").replace("\\", "/").strip()


def _lookup_model_source(model_sources: dict[str, str], model_name: str) -> str:
    if not isinstance(model_sources, dict) or not model_sources:
        return ""
    if model_name in model_sources:
        return str(model_sources[model_name] or "").casefold()
    norm = _norm_path(model_name).casefold()
    for key, folder in model_sources.items():
        if _norm_path(key).casefold() == norm:
            return str(folder or "").casefold()
    return ""


def check_model_loader_provenance(
    wf: dict[str, Any],
    slots: dict[str, Any],
    model_name: str,
    resources: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Catch UNETLoader vs CheckpointLoaderSimple folder mismatches before POST /prompt."""
    if not model_name or not isinstance(resources, dict):
        return None
    model_sources = resources.get("model_sources")
    if not isinstance(model_sources, dict) or not model_sources:
        return None
    source_folder = _lookup_model_source(model_sources, model_name)
    if source_folder not in {"diffusion_models", "unet", "checkpoints"}:
        return None
    model_slot = slots.get("model") if isinstance(slots, dict) else None
    node_id = str(model_slot.get("node") or "") if isinstance(model_slot, dict) else ""
    node = wf.get(node_id) if node_id and isinstance(wf, dict) else None
    if not isinstance(node, dict):
        return None
    class_type = str(node.get("class_type") or "")

    expected_folder = ""
    if class_type in _UNET_LOADER_CLASSES and source_folder == "checkpoints":
        expected_folder = "diffusion_models"
    elif class_type in _CHECKPOINT_LOADER_CLASSES and source_folder in {"diffusion_models", "unet"}:
        expected_folder = "checkpoints"
    else:
        return None

    same_folder_pool = [
        name
        for name, folder in model_sources.items()
        if str(folder or "").casefold() in (
            {"diffusion_models", "unet"} if expected_folder == "diffusion_models" else {"checkpoints"}
        )
    ]
    candidates = suggest_candidates(same_folder_pool, model_name, limit=5, kind="plain") or same_folder_pool[:5]
    return {
        "code": ErrorCode.WORKFLOW_INVALID,
        "message": (
            f"底模「{model_name}」位于 {source_folder} 目录，但当前工作流的底模节点 "
            f"{node_id}({class_type}) 仅支持 {expected_folder} 目录的模型。"
        ),
        "candidates": candidates,
        "recovery": [
            f"调用 comfyui_assets(kind='model', folder='{expected_folder}') 选择兼容该加载节点的底模。",
            "或切换到使用对应加载节点的 model_family。",
        ],
    }


def _family_candidates(
    resources: dict[str, Any],
    kind: str,
    query: str,
    family: str,
    rules: Any = None,
) -> list[str]:
    names = resources.get("lora_name" if kind == "lora" else "unet_name") or []
    meta = metadata_for(resources, kind)
    if not family:
        return list(names)
    exact = exact_matches(names, query)
    if exact:
        return [
            name
            for name in exact
            if not selection_error(
                resources,
                {"loras": [{"name": name}]} if kind == "lora" else {"model": name},
                family,
                rules,
            )
        ]
    return filter_family(names, meta, family, rules, kind)


def resolve_model_selection(
    resources: dict[str, Any],
    query: str,
    *,
    family: str = "",
    rules: Any = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Resolve a user/LLM model argument with structured recovery candidates on failure."""
    all_names = resources.get("unet_name") or []
    # Check explicit cross-family exact filename first to give FAMILY_MISMATCH instead of NOT_FOUND
    if family:
        exact_all = exact_matches(all_names, query)
        if len(exact_all) == 1:
            fam_err = selection_error(resources, {"model": exact_all[0]}, family, rules)
            if fam_err:
                pool = filter_family(all_names, metadata_for(resources, "model"), family, rules, "model")
                cands = [model_argument(n, all_names) for n in suggest_candidates(pool, query, limit=5, kind="plain") or pool[:5]]
                return None, {
                    "code": ErrorCode.FAMILY_MISMATCH,
                    "message": fam_err,
                    "candidates": cands,
                    "recovery": [
                        f"调用 comfyui_assets(kind='model', model_family='{family}', query='{query}') 选择兼容底模。",
                        "或切换 comfyui_draw 的 model_family 为该底模所属家族。",
                    ],
                }

    names = _family_candidates(resources, "model", query, family, rules)
    hits = [name for name, _, _ in filename_matches(names, query, include_near=False)]
    if len(hits) == 1:
        return hits[0], None
    if not hits:
        cands = [
            model_argument(name, names)
            for name in suggest_candidates(
                names,
                query,
                limit=5,
                model_family=family or None,
                kind="model",
                metadata=metadata_for(resources, "model"),
                rules=rules,
            )
        ]
        scope_label = f"家族 {family} 中" if family else ""
        return None, {
            "code": ErrorCode.NOT_FOUND,
            "message": f"{scope_label}未找到可用底模「{query}」。",
            "candidates": cands,
            "recovery": [
                f"调用 comfyui_assets(kind='model', model_family='{family}', query='{query}') 查询精确文件名。"
                if family
                else f"调用 comfyui_assets(kind='model', query='{query}') 查询精确文件名。"
            ],
        }
    options = [model_argument(name, names) for name in hits[:6]]
    return None, {
        "code": ErrorCode.AMBIGUOUS_MATCH,
        "message": f"底模名称「{query}」匹配到多个文件，请选择具体文件名。",
        "candidates": options,
        "recovery": ["从 candidates 中挑选完整文件名重新传入 model 参数。"],
    }


def _recommended_lora_strength(info: dict[str, Any]) -> float | None:
    if not isinstance(info, dict):
        return None
    tips = info.get("usage_tips")
    if isinstance(tips, str):
        try:
            tips = json.loads(tips)
        except ValueError:
            tips = None
    raw = (
        tips.get("strength")
        if isinstance(tips, dict) and tips.get("strength") not in (None, "")
        else info.get("recommended_weight")
    )
    if raw in (None, ""):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def resolve_lora_selection(
    resources: dict[str, Any],
    raw_loras: Any,
    *,
    family: str = "",
    rules: Any = None,
) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    """Parse, validate, and enrich LoRA arguments with structured candidate recovery."""
    all_names = resources.get("lora_name") or []
    metadata = resources.get("lora_meta") or {}
    try:
        parsed = parse_lora(raw_loras)
    except ValueError as exc:
        if not isinstance(raw_loras, str):
            return None, {
                "code": ErrorCode.INVALID_ARGUMENT,
                "message": f"LoRA 参数无效：{exc}",
                "recovery": ['使用数组格式，如 [{"name":"xxx.safetensors","strength":0.7}]。'],
            }
        parsed = [{"name": part.strip()} for part in raw_loras.split(",") if part.strip()]
    if not parsed:
        return [], None

    resolved: list[dict[str, Any]] = []
    for item in parsed:
        query = str(item.get("name") or "").strip()
        if not query:
            continue
        # Detect confirmed cross-family exact match first
        if family:
            exact_all = exact_matches(all_names, query)
            if len(exact_all) == 1:
                fam_err = selection_error(resources, {"loras": [{"name": exact_all[0]}]}, family, rules)
                if fam_err:
                    pool = filter_family(all_names, metadata, family, rules, "lora")
                    cands = suggest_candidates(
                        pool, query, limit=5, model_family=family, kind="lora", metadata=metadata, rules=rules
                    )
                    return None, {
                        "code": ErrorCode.FAMILY_MISMATCH,
                        "message": fam_err,
                        "candidates": cands,
                        "recovery": [
                            f"调用 comfyui_assets(kind='lora', model_family='{family}', query='{query}') 查找兼容 LoRA。",
                            "或切换 comfyui_draw 的 model_family。",
                        ],
                    }

        names = _family_candidates(resources, "lora", query, family, rules)
        hits = exact_matches(names, query) or match_lora_resources(
            names, metadata, query, family=family, rules=rules
        )
        if len(hits) == 1:
            chosen = hits[0]
            entry = {**item, "name": chosen}
            if entry.get("strength") is None:
                rec = _recommended_lora_strength(metadata.get(chosen) or {})
                if rec is not None:
                    entry["strength"] = rec
            resolved.append(entry)
            continue
        if not hits:
            cands = suggest_candidates(
                names,
                query,
                limit=5,
                model_family=family or None,
                kind="lora",
                metadata=metadata,
                rules=rules,
            )
            scope_label = f"家族 {family} 中" if family else ""
            return None, {
                "code": ErrorCode.NOT_FOUND,
                "message": f"{scope_label}未找到可用 LoRA「{query}」。",
                "candidates": cands,
                "recovery": [
                    f"调用 comfyui_assets(kind='lora', model_family='{family}', query='{query}') 查询兼容 LoRA。"
                    if family
                    else f"调用 comfyui_assets(kind='lora', query='{query}') 查询本地 LoRA。",
                    "若是新导入的未归类文件，可加 include_unknown=true 核实后传完整文件名。",
                ],
            }
        return None, {
            "code": ErrorCode.AMBIGUOUS_MATCH,
            "message": f"LoRA 名称「{query}」有歧义，请填写含目录的完整文件名。",
            "candidates": hits[:6],
            "recovery": ["从 candidates 中选择精确文件名重新传入 lora 参数。"],
        }
    return resolved, None


async def preflight_validate_workflow(
    workflow: dict[str, Any],
    client: Any,
) -> dict[str, Any] | None:
    """Fast optional pre-flight graph validation using targeted ``/object_info/{class}``.

    Gracefully skips (returns ``None``) if ``client`` is a lightweight mock without
    ``get_nodes_info`` or if the ComfyUI server is temporarily unreachable.
    """
    get_nodes_info = getattr(client, "get_nodes_info", None)
    if not callable(get_nodes_info):
        return None
    try:
        node_replacements: dict[str, Any] | None = None
        get_repl = getattr(client, "get_node_replacements", None)
        if callable(get_repl):
            try:
                maybe_repl = get_repl()
                if inspect.isawaitable(maybe_repl):
                    node_replacements = await maybe_repl
                elif isinstance(maybe_repl, dict):
                    node_replacements = maybe_repl
            except Exception:
                node_replacements = None

        fetched_any = False

        async def _provider(classes: list[str]) -> dict[str, dict]:
            nonlocal fetched_any
            res = await get_nodes_info(classes)
            if isinstance(res, dict) and res:
                fetched_any = True
                return res
            return {}

        result = await validate_workflow_graph(
            workflow,
            _provider,
            node_replacements=node_replacements,
        )
        # Do not block submission when server returned no node schemas at all (offline/mock)
        if not fetched_any and result.get("checked_classes", 0) == 0:
            return None
        if result.get("valid"):
            return None
        errors = result.get("errors") or []
        first_err = errors[0] if errors else {}
        candidates = list(first_err.get("valid_sample") or [])[:5]
        return {
            "code": ErrorCode.WORKFLOW_INVALID,
            "message": f"工作流预检未通过（共 {len(errors)} 处错误）：{first_err.get('reason') or '请检查节点参数'}",
            "candidates": candidates,
            "recovery": [
                "根据 details.errors 修正对应节点参数或替换模型/LoRA 文件名。",
                "可调用 comfyui_assets(kind='node', query='<class_type>', detail=true) 查看节点合法输入。",
            ],
            "details": {
                "errors": errors[:10],
                "warnings": (result.get("warnings") or [])[:5],
            },
        }
    except Exception as exc:
        debug_fn = getattr(logger, "debug", None)
        if callable(debug_fn):
            debug_fn(f"[ComfyUIDirect] 预检跳过: {exc}")
        return None


def _is_oom_text(text: str) -> bool:
    lowered = str(text or "").casefold()
    return any(
        marker in lowered
        for marker in (
            "outofmemoryerror",
            "out of memory",
            "cuda oom",
            "oom_error",
            "mps backend out of memory",
            "allocation on device",
        )
    )


def map_error_to_envelope(
    exc_or_error: Any,
    *,
    default_code: ErrorCode = ErrorCode.INTERNAL_ERROR,
    candidates: list[Any] | None = None,
    recovery: list[str] | None = None,
    details: dict[str, Any] | None = None,
) -> str:
    """Convert transport exceptions, submit_prompt_detailed dicts, or error strings into ``formatters.err``."""
    if isinstance(exc_or_error, SubmitUncertainError):
        return err(
            ErrorCode.SUBMIT_UNCERTAIN,
            str(exc_or_error) or "提交请求响应超时，任务可能已在 ComfyUI 排队。",
            recovery=[
                "严禁自动重复提交！先调用 comfyui_job(action='queue') 确认服务端是否已接收该任务。"
            ],
            details=details,
        )
    if isinstance(exc_or_error, PromptValidationError):
        return err(
            ErrorCode.WORKFLOW_INVALID,
            str(exc_or_error),
            candidates=candidates,
            recovery=recovery
            or [
                "检查 details.node_errors 中的出错节点与参数值。",
                "调用 comfyui_assets 核对模型/LoRA/节点定义，或用 comfyui_server(action='validate_workflow') 预检。",
            ],
            details={"node_errors": exc_or_error.node_errors, **(details or {})},
        )
    if isinstance(exc_or_error, ComfyTransportError):
        msg = str(exc_or_error)
        code = ErrorCode.COMFYUI_TIMEOUT if "timeout" in msg.casefold() or "超时" in msg else ErrorCode.COMFYUI_UNREACHABLE
        return err(
            code,
            msg,
            recovery=recovery
            or ["检查 ComfyUI 服务是否在线，可用 comfyui_server(action='stats') 测试连通性。"],
            details=details,
        )
    if isinstance(exc_or_error, TimeoutError):
        return err(
            ErrorCode.COMFYUI_TIMEOUT,
            str(exc_or_error) or "请求 ComfyUI 超时。",
            recovery=recovery or ["先用 comfyui_job(action='status') 或 action='queue' 确认任务状态。"],
            details=details,
        )
    if isinstance(exc_or_error, dict):
        raw_val = exc_or_error.get("error_code") or exc_or_error.get("code")
        raw_code = raw_val.value if isinstance(raw_val, ErrorCode) else str(raw_val or "")
        msg = str(exc_or_error.get("error") or exc_or_error.get("message") or "执行失败")
        node_errors = exc_or_error.get("node_errors")
        merged_details = dict(details or {})
        if isinstance(exc_or_error.get("details"), dict):
            merged_details.update(exc_or_error["details"])
        if node_errors:
            merged_details["node_errors"] = node_errors
        cands = candidates if candidates is not None else exc_or_error.get("candidates")
        recs = recovery if recovery is not None else exc_or_error.get("recovery")

        if raw_code == "SUBMIT_UNCERTAIN" or "可能" in msg and "超时" in msg:
            return err(
                ErrorCode.SUBMIT_UNCERTAIN,
                msg,
                recovery=recs or ["严禁重复提交！先调用 comfyui_job(action='queue') 确认服务端队列。"],
                details=merged_details or None,
            )
        if _is_oom_text(msg) or raw_code == "OOM_ERROR":
            return err(
                ErrorCode.OOM_ERROR,
                msg,
                recovery=recs
                or [
                    "若已开启管理员权限，可先调用 comfyui_server(action='free_memory') 释放显存。",
                    "或降低分辨率/megapixels 后重试一次。",
                ],
                details=merged_details or None,
            )
        try:
            resolved_code: str | ErrorCode = ErrorCode(raw_code) if raw_code else default_code
        except ValueError:
            resolved_code = default_code
        return err(
            resolved_code,
            msg,
            candidates=cands,
            recovery=recs,
            details=merged_details or None,
        )

    msg = str(exc_or_error or "执行失败")
    if _is_oom_text(msg):
        return err(
            ErrorCode.OOM_ERROR,
            msg,
            recovery=recovery
            or [
                "若已开启管理员权限，可先调用 comfyui_server(action='free_memory') 释放显存。",
                "或降低分辨率/megapixels 后重试。",
            ],
            details=details,
        )
    if "等待超时" in msg or "timeout" in msg.casefold():
        return err(
            ErrorCode.COMFYUI_TIMEOUT,
            msg,
            recovery=recovery or ["任务可能仍在后台执行，调用 comfyui_job(action='status') 确认，无需重复提交。"],
            details=details,
        )
    if "无法连接" in msg:
        return err(
            ErrorCode.COMFYUI_UNREACHABLE,
            msg,
            recovery=recovery or ["确认 ComfyUI 服务地址与连通性，可调用 comfyui_server(action='stats')。"],
            details=details,
        )
    return err(
        default_code,
        msg,
        candidates=candidates,
        recovery=recovery,
        details=details,
    )


async def download_and_save_outputs(
    client: ComfyUIClient,
    output_dir: Path,
    outputs: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Download primary output image to ``output_dir`` and preserve non-image output metadata."""
    extracted = extract_history_outputs(outputs or {})
    images = extracted.get("images") or []
    non_image = {
        k: extracted.get(k) or []
        for k in ("gifs", "videos", "audio", "text")
        if extracted.get(k)
    }
    if not images:
        return None, {
            "code": ErrorCode.INTERNAL_ERROR,
            "message": "工作流已完成，但没有图片输出。",
            "details": {"non_image_outputs": non_image} if non_image else None,
        }
    img = next((item for item in images if item.get("type") == "output"), images[-1])
    filename = str(img.get("filename") or "")
    if not filename:
        return None, {
            "code": ErrorCode.INTERNAL_ERROR,
            "message": "生成完成，但输出图片缺少有效文件名。",
        }
    content = await client.download_image(
        filename,
        subfolder=str(img.get("subfolder") or ""),
        image_type=str(img.get("type") or "output"),
    )
    if not content:
        return None, {
            "code": ErrorCode.COMFYUI_UNREACHABLE,
            "message": f"图片已生成但下载失败（{filename}）。",
            "recovery": ["调用 comfyui_job(action='fetch') 补下载该任务的输出图片。"],
        }
    try:
        local_path = await asyncio.to_thread(save_image, output_dir, filename, content)
    except (OSError, ValueError) as exc:
        return None, {
            "code": ErrorCode.INTERNAL_ERROR,
            "message": f"图片已生成但本地保存失败（{exc}）。",
        }
    return (
        {
            "primary_path": local_path,
            "filename": filename,
            "images": images,
            "non_image_outputs": non_image,
        },
        None,
    )


def record_generation_history(store: RecipeStore | None, record: dict[str, Any]) -> None:
    """Persist a generation/edit history entry safely."""
    if store is None or not hasattr(store, "save_history"):
        return
    try:
        store.save_history(record)
    except Exception as exc:
        logger.warning(f"[ComfyUIDirect] 写入生成历史失败: {exc}")


class GenerationService:
    """OOP facade uniting resource resolution, pre-flight validation, and output saving."""

    def __init__(
        self,
        client: ComfyUIClient | None,
        store: RecipeStore | None = None,
        output_dir: Path | None = None,
    ) -> None:
        self.client = client
        self.store = store
        self.output_dir = output_dir

    def check_provenance(
        self, wf: dict[str, Any], slots: dict[str, Any], model_name: str, resources: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        return check_model_loader_provenance(wf, slots, model_name, resources)

    def resolve_model(
        self, resources: dict[str, Any], query: str, *, family: str = ""
    ) -> tuple[str | None, dict[str, Any] | None]:
        rules = getattr(self.client, "resource_family_rules", []) if self.client is not None else []
        return resolve_model_selection(resources, query, family=family, rules=rules)

    def resolve_loras(
        self, resources: dict[str, Any], raw_loras: Any, *, family: str = ""
    ) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
        rules = getattr(self.client, "resource_family_rules", []) if self.client is not None else []
        return resolve_lora_selection(resources, raw_loras, family=family, rules=rules)

    async def preflight_validate(self, workflow: dict[str, Any]) -> dict[str, Any] | None:
        if self.client is None:
            return None
        return await preflight_validate_workflow(workflow, self.client)

    async def download_outputs(self, outputs: dict[str, Any] | None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        if self.client is None or self.output_dir is None:
            return None, {"code": ErrorCode.INTERNAL_ERROR, "message": "插件输出目录或客户端未初始化。"}
        return await download_and_save_outputs(self.client, self.output_dir, outputs)

    def save_history(self, record: dict[str, Any]) -> None:
        record_generation_history(self.store, record)
