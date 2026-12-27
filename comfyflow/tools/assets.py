"""Local ComfyUI asset discovery & deep inspection tool (`comfyui_assets`)."""

from __future__ import annotations

import asyncio
from typing import Any

from astrbot.api import FunctionTool

try:
    from astrbot.api.agents import AstrAgentContext, ContextWrapper
except ImportError:
    from astrbot.core.agent.run_context import ContextWrapper
    from astrbot.core.astr_agent_context import AstrAgentContext

from ..arguments import as_bool
from ..clients.comfyui import ComfyUIClient, extract_combo_options
from ..resources.catalog import (
    canonical_family,
    family_summary,
    metadata_for,
    model_argument,
    resource_family,
)
from ..resources.lora_metadata import (
    extract_training_tag_hints,
    infer_model_specs_from_safetensors,
    normalize_lora_metadata,
)
from ..resources.search_index import (
    search_embeddings,
    search_loras,
    search_models,
    search_nodes,
    search_workflows,
    suggest_candidates,
)
from .formatters import ErrorCode, err, ok_item, ok_list


_ASSETS_DESCRIPTION = (
    "Discover and inspect local ComfyUI assets: models, LoRAs (with trigger words and weights), "
    "CLIP/VAE, embeddings, model folders, ComfyUI node schemas, and saved workflows.\n"
    "When NOT to use: do not use for online Danbooru/Gelbooru/AnimaDex/Civitai queries "
    "(use comfyui_tags) or saved generation recipes (use comfyui_recipe).\n"
    "Typical flow: call with detail=false to search/filter (multi-token, bilingual aliases, "
    "LoRA triggers supported), then call with detail=true and exact name/class_type to inspect "
    "safetensors metadata, fast single-node /object_info/{class} schema, or workflow slots."
)


def _build_assets_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "kind": {
                "type": "string",
                "enum": [
                    "all",
                    "model",
                    "lora",
                    "clip",
                    "vae",
                    "embedding",
                    "folder",
                    "node",
                    "workflow",
                ],
                "description": (
                    "Asset domain to query: all=cross-category summary/search, model=checkpoints/UNets, "
                    "lora=LoRAs with triggers/weights, clip/vae/embedding=auxiliary models, "
                    "folder=list server /models folders or files in a folder, "
                    "node=ComfyUI node class search/schema, workflow=local & server workflows."
                ),
            },
            "query": {
                "type": "string",
                "description": (
                    "Search keywords (supports multi-token, bilingual terms like '赛璐璐', "
                    "CamelCase, or trigger words) or exact filename/node class/workflow name when detail=true."
                ),
            },
            "model_family": {
                "type": "string",
                "description": "Filter models/LoRAs/workflows by model family (e.g. anima, moss, qwen, sdxl, flux).",
            },
            "folder": {
                "type": "string",
                "description": "ComfyUI /models folder name (e.g. diffusion_models, checkpoints, loras, controlnet, upscale_models).",
            },
            "category": {
                "type": "string",
                "description": "Filter LoRAs by category (style/character/outfit/concept/...) or nodes by category substring.",
            },
            "node_role": {
                "type": "string",
                "enum": [
                    "loader",
                    "lora",
                    "sampler",
                    "conditioning",
                    "latent",
                    "image",
                    "save",
                    "control",
                    "upscale",
                    "mask",
                    "utility",
                ],
                "description": "Filter kind=node by inferred functional role.",
            },
            "has_triggers": {
                "type": "boolean",
                "description": "When kind=lora, filter to LoRAs with (true) or without (false) known trigger words.",
            },
            "detail": {
                "type": "boolean",
                "description": "If true, inspect full metadata/schema/slots for a single matched model, LoRA, node, or workflow.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 15,
                "description": "Maximum items per page (1-15, default 5).",
            },
            "offset": {
                "type": "integer",
                "minimum": 0,
                "description": "Pagination offset (0-based, default 0).",
            },
            "include_unknown": {
                "type": "boolean",
                "description": "Include uncategorized (unknown-family) models/LoRAs in results (default false).",
            },
            "refresh": {
                "type": "boolean",
                "description": "Force-refresh cached resource listings or node schema from ComfyUI (default false).",
            },
        },
        "required": ["kind"],
    }


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        num = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, num))


def _format_node_detail(class_type: str, info: dict[str, Any]) -> dict[str, Any]:
    """Build a compact, LLM-friendly schema summary for a single ComfyUI node class."""
    inputs_raw = info.get("input") or {}

    def _summarize_section(section: dict[str, Any] | None) -> dict[str, Any]:
        if not isinstance(section, dict):
            return {}
        out: dict[str, Any] = {}
        for field_name, spec in section.items():
            entry: dict[str, Any] = {}
            combo = extract_combo_options(spec)
            if combo:
                entry["type"] = "COMBO"
                entry["options_count"] = len(combo)
                entry["options_sample"] = combo[:20]
            elif isinstance(spec, (list, tuple)) and spec:
                entry["type"] = str(spec[0])
            else:
                entry["type"] = str(spec)
            opts = spec[1] if isinstance(spec, (list, tuple)) and len(spec) >= 2 and isinstance(spec[1], dict) else {}
            for k in ("default", "min", "max", "step", "multiline", "forceInput", "advanced"):
                if k in opts and opts[k] is not None:
                    entry[k] = opts[k]
            if opts.get("tooltip"):
                entry["tooltip"] = str(opts["tooltip"])[:160]
            out[str(field_name)] = entry
        return out

    return {
        "class_type": class_type,
        "display_name": info.get("display_name") or class_type,
        "category": info.get("category") or "",
        "description": str(info.get("description") or "")[:300],
        "output_node": bool(info.get("output_node", False)),
        "deprecated": bool(info.get("deprecated", False)),
        "experimental": bool(info.get("experimental", False)),
        "search_aliases": list(info.get("search_aliases") or [])[:8],
        "required_inputs": _summarize_section(inputs_raw.get("required")),
        "optional_inputs": _summarize_section(inputs_raw.get("optional")),
        "outputs": [
            {
                "type": out_type,
                "name": (info.get("output_name") or [None] * 64)[idx]
                if idx < len(info.get("output_name") or [])
                else out_type,
                "is_list": bool((info.get("output_is_list") or [False] * 64)[idx])
                if idx < len(info.get("output_is_list") or [])
                else False,
                **(
                    {"tooltip": str((info.get("output_tooltips") or [])[idx])[:120]}
                    if idx < len(info.get("output_tooltips") or [])
                    and (info.get("output_tooltips") or [])[idx]
                    else {}
                ),
            }
            for idx, out_type in enumerate(info.get("output") or [])
        ],
    }


def _extract_weight_hint(usage_tips: Any) -> Any:
    if isinstance(usage_tips, dict):
        for k in ("strength", "recommended_weight", "strength_range"):
            if usage_tips.get(k) not in (None, ""):
                return usage_tips[k]
    return None


class ComfyuiAssetsTool(FunctionTool[AstrAgentContext]):
    """Local ComfyUI resource search & deep inspection tool (`comfyui_assets`)."""

    def __init__(
        self,
        client: ComfyUIClient | None = None,
        config: dict[str, Any] | None = None,
        *,
        workflow_builder: Any = None,
        workflow_registry: Any = None,
        **kwargs: Any,
    ) -> None:
        self.name = "comfyui_assets"
        self.description = _ASSETS_DESCRIPTION
        self.parameters = _build_assets_schema()
        self.handler = None
        self.handler_module_path = None
        self.active = True
        self.is_background_task = False
        self.execution_timeout = None

        self.client = client
        self.config = config or {}
        self.workflow_builder = workflow_builder or kwargs.get("builder")
        self.workflow_registry = workflow_registry or kwargs.get("profiles")
        self.families = kwargs.get("families")

    def _rules(self) -> list[dict[str, Any]]:
        rules = getattr(self.client, "resource_family_rules", None)
        if rules:
            return list(rules)
        cfg_rules = self.config.get("resource_family_rules")
        return list(cfg_rules) if isinstance(cfg_rules, list) else []

    async def _handle_folder(
        self, query: str, folder: str, *, detail: bool, limit: int, offset: int, refresh: bool
    ) -> str:
        if self.client is None:
            return err(ErrorCode.COMFYUI_UNREACHABLE, "ComfyUI 客户端未初始化。")
        if not folder:
            folders = await self.client.discover_model_folders(force=refresh)
            if query:
                q = query.casefold()
                folders = [f for f in folders if q in f.casefold()]
            page = folders[offset : offset + limit]
            return ok_list(
                "folder",
                [{"folder": f} for f in page],
                total=len(folders),
                offset=offset,
                hint="传入 folder=<目录名> 查看具体模型文件。",
            )
        names = await self.client.list_models_folder(folder)
        if names is None:
            known = await self.client.discover_model_folders()
            cands = suggest_candidates(known, folder, limit=5, kind="plain")
            return err(
                ErrorCode.NOT_FOUND,
                f"无法读取目录「{folder}」或 ComfyUI 不可达。",
                candidates=cands,
                recovery=["先调用 comfyui_assets(kind='folder') 查看服务端全部可用目录。"],
            )
        exp_map: dict[str, dict[str, Any]] = {}
        if detail and hasattr(self.client, "list_experiment_models"):
            exp_rows = await self.client.list_experiment_models(folder)
            if isinstance(exp_rows, list):
                for row in exp_rows:
                    if isinstance(row, dict) and row.get("name"):
                        exp_map[str(row["name"]).replace("\\", "/")] = row
        filtered = [n for n in names if not query or query.casefold() in n.casefold()]
        page = filtered[offset : offset + limit]
        items = []
        for n in page:
            entry: dict[str, Any] = {"name": n, "folder": folder}
            exp = exp_map.get(n.replace("\\", "/"))
            if exp:
                if exp.get("sizeBytes") is not None:
                    entry["size_mb"] = round(float(exp["sizeBytes"]) / (1024 * 1024), 1)
                if exp.get("timeModified") is not None:
                    entry["modified"] = exp["timeModified"]
            items.append(entry)
        return ok_list(
            "folder_files",
            items,
            total=len(filtered),
            offset=offset,
            scope={"folder": folder, "query": query or None},
        )

    async def _handle_node(
        self,
        query: str,
        *,
        category: str,
        node_role: str,
        detail: bool,
        limit: int,
        offset: int,
        refresh: bool,
    ) -> str:
        if self.client is None:
            return err(ErrorCode.COMFYUI_UNREACHABLE, "ComfyUI 客户端未初始化。")
        if detail:
            if not query:
                return err(
                    ErrorCode.INVALID_ARGUMENT,
                    "kind='node' 且 detail=true 时必须提供 query（精确节点类名，如 KSampler）。",
                )
            info = await self.client.get_node_info(query, refresh=refresh)
            if info is None:
                obj = getattr(self.client, "_object_info", None) or {}
                cands = suggest_candidates(obj, query, limit=5, kind="node") if obj else []
                return err(
                    ErrorCode.NOT_FOUND,
                    f"服务端未找到节点类「{query}」。",
                    candidates=cands,
                    recovery=["用 comfyui_assets(kind='node', query='<关键词>', detail=false) 模糊搜索节点类名。"],
                )
            return ok_item("node", _format_node_detail(query, info))

        # detail=false：优先走内存 _object_info；未热身且给定 query 时可先试精确单节点查询
        obj = getattr(self.client, "_object_info", None)
        if not obj and refresh:
            obj = await self.client.get_object_info(force_refresh=True)
        if not obj:
            if query:
                exact = await self.client.get_node_info(query)
                if exact is not None:
                    return ok_list(
                        "node",
                        [
                            {
                                "class_type": query,
                                "display_name": exact.get("display_name") or query,
                                "category": exact.get("category") or "",
                                "output_node": bool(exact.get("output_node", False)),
                                "match": "exact",
                            }
                        ],
                        total=1,
                        offset=0,
                        hint="传 detail=true 获取完整输入参数类型、范围与枚举值。",
                    )
            return err(
                ErrorCode.COMFYUI_UNREACHABLE,
                "节点全量目录尚未预热完成；请传精确类名 + detail=true 秒级直查 /object_info/{class}，或传 refresh=true 触发加载。",
                recovery=[
                    "已知节点类名时调用 comfyui_assets(kind='node', query='<class_type>', detail=true)。",
                    "需要模糊搜索全量节点时传 refresh=true。",
                ],
            )
        res = search_nodes(
            obj,
            query,
            category=category or None,
            node_role=node_role or None,
            limit=limit,
            offset=offset,
        )
        return ok_list(
            "node",
            res["items"],
            total=res["total"],
            offset=res["offset"],
            scope={"query": query or None, "category": category or None, "node_role": node_role or None},
            hint="传 detail=true 与精确 class_type 可查看必填/可选参数、取值范围与下拉选项。",
        )

    async def _handle_workflow(
        self, query: str, model_family: str, *, detail: bool, limit: int, offset: int
    ) -> str:
        if detail:
            if not query:
                return err(
                    ErrorCode.INVALID_ARGUMENT,
                    "kind='workflow' 且 detail=true 时必须提供 query（工作流名）。",
                )
            if self.workflow_builder is not None and hasattr(self.workflow_builder, "describe_workflow"):
                desc = self.workflow_builder.describe_workflow(
                    query,
                    object_info=getattr(self.client, "_object_info", None) if self.client else None,
                    profile=(
                        self.workflow_registry.get(query)
                        if self.workflow_registry is not None and hasattr(self.workflow_registry, "get")
                        else None
                    ),
                )
                if desc is not None:
                    return ok_item("workflow", desc)
            if self.client is not None and hasattr(self.client, "get_server_workflow"):
                srv = await self.client.get_server_workflow(query)
                if srv is not None:
                    return ok_item(
                        "workflow",
                        {
                            "name": query,
                            "source": "server_userdata",
                            "node_count": len(srv) if isinstance(srv, dict) else 0,
                            "top_keys": list(srv.keys())[:16],
                        },
                    )
            local_names = (
                [w["name"] for w in self.workflow_builder.list_workflow_summaries()]
                if self.workflow_builder is not None and hasattr(self.workflow_builder, "list_workflow_summaries")
                else []
            )
            return err(
                ErrorCode.NOT_FOUND,
                f"未找到工作流「{query}」。",
                candidates=suggest_candidates(local_names, query, limit=5, kind="plain"),
                recovery=["先调用 comfyui_assets(kind='workflow') 列出全部可用工作流。"],
            )

        rows: list[dict[str, Any]] = []
        if self.workflow_builder is not None and hasattr(self.workflow_builder, "list_workflow_summaries"):
            rows.extend(self.workflow_builder.list_workflow_summaries(profiles=self.workflow_registry))
        if self.client is not None and hasattr(self.client, "list_server_workflows"):
            try:
                srv_wfs = await self.client.list_server_workflows()
            except Exception:
                srv_wfs = []
            for sw in srv_wfs:
                rows.append(
                    {
                        "name": sw.get("path") or sw.get("name") or "",
                        "title": sw.get("name") or "",
                        "source": "server_userdata",
                        "size": sw.get("size"),
                        "modified": sw.get("modified"),
                    }
                )
        res = search_workflows(
            rows, query, model_family=model_family or None, limit=limit, offset=offset
        )
        return ok_list(
            "workflow",
            res["items"],
            total=res["total"],
            offset=res["offset"],
            scope={"query": query or None, "model_family": model_family or None},
            hint="传 detail=true 与工作流名可查看节点槽位映射与当前默认参数。",
        )

    async def _inspect_model_or_lora_detail(
        self,
        kind: str,
        filename: str,
        resources: dict[str, Any],
    ) -> str:
        assert self.client is not None
        rules = self._rules()
        meta_map = metadata_for(resources, kind)
        cached_info = meta_map.get(filename) or {}
        source_folder = (resources.get("model_sources") or {}).get(filename)
        if kind == "lora":
            folder = "loras"
        else:
            folder = source_folder or "diffusion_models"

        # 并发收集 LoRA Manager / rgthree / safetensors 头部 / experiment 大小信息
        lm_task = (
            self.client.get_lora_manager_metadata(filename)
            if kind == "lora"
            else asyncio.sleep(0, result=None)
        )
        sf_task = self.client.get_safetensors_metadata(folder, filename)
        exp_task = (
            self.client.list_experiment_models(folder)
            if hasattr(self.client, "list_experiment_models")
            else asyncio.sleep(0, result=None)
        )
        lm_meta, sf_meta, exp_rows = await asyncio.gather(
            lm_task, sf_task, exp_task, return_exceptions=True
        )
        lm_meta = lm_meta if isinstance(lm_meta, dict) else None
        sf_meta = sf_meta if isinstance(sf_meta, dict) else None
        exp_rows = exp_rows if isinstance(exp_rows, list) else None

        if kind == "lora" and lm_meta is None and hasattr(self.client, "get_rgthree_lora_info"):
            try:
                lm_meta = await self.client.get_rgthree_lora_info(filename)
            except Exception:
                lm_meta = None

        if kind == "model" and sf_meta is None and folder == "diffusion_models":
            sf_meta = await self.client.get_safetensors_metadata("checkpoints", filename)
            if sf_meta is not None:
                folder = "checkpoints"

        sf_specs = infer_model_specs_from_safetensors(sf_meta) if sf_meta else {}
        norm = normalize_lora_metadata(lm_meta or sf_meta, fallback=cached_info)
        if sf_meta and lm_meta:
            norm = normalize_lora_metadata(lm_meta, fallback=normalize_lora_metadata(sf_meta, fallback=cached_info))

        trusted_triggers = list(
            norm.get("trusted_trigger_words")
            or cached_info.get("trusted_trigger_words")
            or ([] if norm.get("source") in {"tag_frequency", "dataset"} else (norm.get("trigger_words") or []))
        )
        tag_hints = extract_training_tag_hints(sf_meta) if sf_meta else list(norm.get("training_tag_hints") or [])
        tag_hints = [t for t in tag_hints if t not in trusted_triggers]

        found_family, family_evidence = resource_family(filename, norm or cached_info, rules, kind)

        size_mb = None
        modified = None
        if exp_rows:
            norm_path = filename.replace("\\", "/")
            for row in exp_rows:
                if isinstance(row, dict) and str(row.get("name") or "").replace("\\", "/") == norm_path:
                    if row.get("sizeBytes") is not None:
                        size_mb = round(float(row["sizeBytes"]) / (1024 * 1024), 1)
                    modified = row.get("timeModified")
                    break

        model_hash = norm.get("model_hash") or sf_specs.get("model_hash") or ""
        item: dict[str, Any] = {
            "name": filename,
            "kind": kind,
            "source_folder": folder,
            "model_family": found_family or sf_specs.get("model_family") or "unknown",
            "family_evidence": family_evidence,
            "base_model": norm.get("base_model") or sf_specs.get("base_model") or "",
            "model_name": norm.get("model_name") or sf_specs.get("title") or "",
            "categories": norm.get("categories") or [],
            "tags": (norm.get("tags") or [])[:24],
            "trusted_trigger_words": trusted_triggers[:32],
            "training_tag_hints": tag_hints[:20],
            "usage_tips": norm.get("usage_tips"),
            "recommended_weight": _extract_weight_hint(norm.get("usage_tips")),
            "description": norm.get("description") or sf_specs.get("description") or "",
            "notes": norm.get("notes") or "",
            "model_hash": model_hash,
            "prediction_type": sf_specs.get("prediction_type") or norm.get("prediction_type") or "",
            "native_resolution": sf_specs.get("native_resolution") or norm.get("native_resolution") or "",
            "network_dim": norm.get("network_dim"),
            "network_alpha": norm.get("network_alpha"),
            "size_mb": size_mb,
            "modified": modified,
        }
        item = {k: v for k, v in item.items() if v not in (None, "", [], {})}
        hint = (
            f"可用 comfyui_tags(type='civitai_by_hash', hash='{model_hash}') 精确核实 Civitai 官方触发词。"
            if model_hash and not trusted_triggers
            else None
        )
        return ok_item(kind, item, hint=hint)

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> str:
        kind = str(kwargs.get("kind") or "").strip().lower()
        valid_kinds = {"all", "model", "lora", "clip", "vae", "embedding", "folder", "node", "workflow"}
        if kind not in valid_kinds:
            return err(
                ErrorCode.INVALID_ARGUMENT,
                f"不支持的 kind='{kind}'。",
                recovery=[f"kind 必须为：{', '.join(sorted(valid_kinds))}。"],
            )

        query = str(kwargs.get("query") or "").strip()
        model_family = str(kwargs.get("model_family") or "").strip()
        folder = str(kwargs.get("folder") or "").strip()
        category = str(kwargs.get("category") or "").strip()
        node_role = str(kwargs.get("node_role") or "").strip()
        has_triggers = kwargs.get("has_triggers")
        if has_triggers is not None:
            has_triggers = as_bool(has_triggers)
        detail = as_bool(kwargs.get("detail", False))
        include_unknown = as_bool(kwargs.get("include_unknown", False))
        refresh = as_bool(kwargs.get("refresh", False))
        limit = _clamp_int(kwargs.get("limit"), 5, 1, 15)
        offset = _clamp_int(kwargs.get("offset"), 0, 0, 10000)

        if kind == "folder":
            return await self._handle_folder(
                query, folder, detail=detail, limit=limit, offset=offset, refresh=refresh
            )
        if kind == "node":
            return await self._handle_node(
                query,
                category=category,
                node_role=node_role,
                detail=detail,
                limit=limit,
                offset=offset,
                refresh=refresh,
            )
        if kind == "workflow":
            return await self._handle_workflow(
                query, model_family, detail=detail, limit=limit, offset=offset
            )

        if self.client is None:
            return err(ErrorCode.COMFYUI_UNREACHABLE, "ComfyUI 客户端未初始化。")

        if kind == "lora" or (kind == "all" and not refresh):
            resources = await self.client.catalog_resources(force_refresh=refresh)
        elif kind == "embedding" or refresh:
            resources, _ = await self.client.list_resources(force_refresh=refresh)
        else:
            resources = await self.client.generation_resources(prefer_folders=True)

        rules = self._rules()
        model_sources = resources.get("model_sources") or {}
        base_model_meta = metadata_for(resources, "model")
        model_meta_with_sources = {
            **base_model_meta,
            **{
                name: {**(base_model_meta.get(name) or {}), "source_folder": src}
                for name, src in model_sources.items()
            },
        }

        if kind == "all":
            if not query and not model_family:
                summary = {
                    "model_count": len(resources.get("unet_name") or []),
                    "lora_count": len(resources.get("lora_name") or []),
                    "clip_count": len(resources.get("clip_name") or []),
                    "vae_count": len(resources.get("vae_name") or []),
                    "embedding_count": len(resources.get("embeddings") or []),
                    "model_families": family_summary(
                        resources.get("unet_name") or [],
                        metadata_for(resources, "model"),
                        rules,
                        "model",
                    ),
                    "lora_families": family_summary(
                        resources.get("lora_name") or [],
                        metadata_for(resources, "lora"),
                        rules,
                        "lora",
                    ),
                }
                return ok_item(
                    "assets_summary",
                    summary,
                    hint="指定 kind='model'/'lora'/'node'/'workflow' 与 model_family 或 query 进行检索。",
                )
            m_res = search_models(
                resources.get("unet_name") or [],
                query,
                model_family=model_family or None,
                folder=folder or None,
                include_unknown=include_unknown,
                rules=rules,
                metadata=model_meta_with_sources,
                limit=limit,
                offset=0,
            )
            l_res = search_loras(
                resources.get("lora_name") or [],
                query,
                model_family=model_family or None,
                category=category or None,
                has_triggers=has_triggers,
                include_unknown=include_unknown,
                rules=rules,
                metadata=metadata_for(resources, "lora"),
                limit=limit,
                offset=0,
            )
            combined = [
                {"kind": "model", **it, **({"source_folder": model_sources[it["name"]]} if it.get("name") in model_sources else {})}
                for it in m_res["items"]
            ] + [
                {"kind": "lora", **it}
                for it in l_res["items"]
            ]
            if not model_family:
                for sub_kind, field in (("clip", "clip_name"), ("vae", "vae_name"), ("embedding", "embeddings")):
                    e_res = search_embeddings(resources.get(field) or [], query, limit=3, offset=0)
                    for it in e_res["items"]:
                        combined.append({"kind": sub_kind, **it})
            page = combined[offset : offset + limit]
            return ok_list(
                "all",
                page,
                total=len(combined),
                offset=offset,
                scope={"query": query or None, "model_family": model_family or None},
            )

        if kind == "model":
            all_models = resources.get("unet_name") or []
            if detail and query:
                res = search_models(
                    all_models,
                    query,
                    model_family=model_family or None,
                    folder=folder or None,
                    include_unknown=True,
                    rules=rules,
                    metadata=model_meta_with_sources,
                    limit=5,
                    offset=0,
                )
                if not res["items"]:
                    return err(
                        ErrorCode.NOT_FOUND,
                        f"未找到底模「{query}」。",
                        candidates=suggest_candidates(all_models, query, limit=5, model_family=model_family or None, kind="model", metadata=model_meta_with_sources, rules=rules),
                    )
                return await self._inspect_model_or_lora_detail("model", res["items"][0]["name"], resources)

            res = search_models(
                all_models,
                query,
                model_family=model_family or None,
                folder=folder or None,
                include_unknown=include_unknown,
                rules=rules,
                metadata=model_meta_with_sources,
                limit=limit,
                offset=offset,
            )
            compact_items = []
            for it in res["items"]:
                name = it["name"]
                entry: dict[str, Any] = {
                    "name": name,
                    "arg": model_argument(name, all_models),
                    "family": it.get("family") or "unknown",
                    "match": it.get("match"),
                }
                if name in model_sources:
                    entry["source_folder"] = model_sources[name]
                compact_items.append(entry)
            return ok_list(
                "model",
                compact_items,
                total=res["total"],
                offset=res["offset"],
                scope={"query": query or None, "model_family": canonical_family(model_family) or None, "folder": folder or None},
                hidden_unknown=res.get("hidden_unknown") if (res.get("hidden_unknown") or {}).get("count") else None,
                hint="source_folder 区分 diffusion_models(UNETLoader) 与 checkpoints(CheckpointLoaderSimple)；传 detail=true 查看 safetensors 规格。",
            )

        if kind == "lora":
            all_loras = resources.get("lora_name") or []
            if detail and query:
                res = search_loras(
                    all_loras,
                    query,
                    model_family=model_family or None,
                    category=category or None,
                    has_triggers=has_triggers,
                    include_unknown=True,
                    rules=rules,
                    metadata=metadata_for(resources, "lora"),
                    limit=5,
                    offset=0,
                )
                if not res["items"]:
                    return err(
                        ErrorCode.NOT_FOUND,
                        f"未找到 LoRA「{query}」。",
                        candidates=suggest_candidates(all_loras, query, limit=5, model_family=model_family or None, kind="lora", metadata=metadata_for(resources, "lora"), rules=rules),
                    )
                return await self._inspect_model_or_lora_detail("lora", res["items"][0]["name"], resources)

            res = search_loras(
                all_loras,
                query,
                model_family=model_family or None,
                category=category or None,
                has_triggers=has_triggers,
                include_unknown=include_unknown,
                rules=rules,
                metadata=metadata_for(resources, "lora"),
                limit=limit,
                offset=offset,
            )
            # 对当前页命中的 LoRA 补齐本地元数据，确保触发词与建议权重立即可见
            page_names = [it["name"] for it in res["items"]]
            if page_names:
                resources = await self.client.selected_lora_metadata(
                    resources, page_names, require_trusted=True, allow_online=False
                )
            lora_meta = metadata_for(resources, "lora")
            compact_items = []
            for it in res["items"]:
                name = it["name"]
                info = lora_meta.get(name) or {}
                trusted = info.get("trusted_trigger_words")
                if trusted is None:
                    trusted = [] if info.get("source") in {"tag_frequency", "dataset"} else (info.get("trigger_words") or [])
                entry = {
                    "name": name,
                    "family": it.get("family") or "unknown",
                    "match": it.get("match"),
                    "cat": (info.get("categories") or [])[:4],
                    "weight": _extract_weight_hint(info.get("usage_tips")),
                    "triggers": list(trusted)[:8],
                }
                if info.get("description"):
                    entry["desc"] = " ".join(str(info["description"]).split())[:100]
                compact_items.append({k: v for k, v in entry.items() if v not in (None, "", [])})
            return ok_list(
                "lora",
                compact_items,
                total=res["total"],
                offset=res["offset"],
                scope={
                    "query": query or None,
                    "model_family": canonical_family(model_family) or None,
                    "category": category or None,
                },
                hidden_unknown=res.get("hidden_unknown") if (res.get("hidden_unknown") or {}).get("count") else None,
                hint="传 detail=true + 精确 LoRA 名可查看完整 safetensors 元数据、hash 与训练标签参考。",
            )

        # clip / vae / embedding
        field_map = {"clip": "clip_name", "vae": "vae_name", "embedding": "embeddings"}
        res = search_embeddings(resources.get(field_map[kind]) or [], query, limit=limit, offset=offset)
        return ok_list(
            kind,
            res["items"],
            total=res["total"],
            offset=res["offset"],
            scope={"query": query or None},
        )
