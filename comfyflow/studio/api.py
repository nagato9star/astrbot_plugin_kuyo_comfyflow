"""Workflow Studio API: independent workflow routing/profiles and static recipes."""

from __future__ import annotations

import asyncio
import base64
import binascii
import copy
import json
from pathlib import Path
from typing import Any

from astrbot.api import logger

from ..clients.comfyui import (
    ComfyUIClient,
    DEFAULT_SAMPLERS,
    DEFAULT_SCHEDULERS,
)
from ..clients.vision import VisionInterrogateClient
from ..resources.prompt_db import PromptKnowledgeBase
from ..resources.prompt_service import PromptService
from ..arguments import as_bool
from ..tools.common import _resolve_allowed_image_paths
from ..workflows.registry import EditWorkflowRegistry, ModelFamilyRegistry, WorkflowProfileStore
from .config import refresh_config_options
from .runs import StudioRuns
from ..storage.recipes import RecipeStore
from ..workflows.slots import (
    SLOT_BASIC,
    SLOT_HELP,
    SLOT_ROLES,
    detect_slots,
    is_ui_workflow,
    list_nodes,
    looks_like_anima,
    node_options_for_slot,
    normalize_workflow,
    read_current_values,
    source_image_slots,
    ANIMA_DROP_NODES,
)
from ..workflows.builder import WorkflowBuilder
from ..workflows.graph import validate_api_workflow, validate_ui_snapshot
from ..workflows.validator import validate_workflow_graph

PLUGIN_NAME = "astrbot_plugin_kuyo_comfyflow"

SAMPLER_NAMES = list(DEFAULT_SAMPLERS)
SCHEDULERS = list(DEFAULT_SCHEDULERS)


def _json(data: dict, status: int = 200):
    try:
        from astrbot.api.web import json_response

        return json_response(data, status_code=status)
    except Exception:
        from quart import jsonify

        resp = jsonify(data)
        resp.status_code = status
        return resp


async def _body() -> dict:
    try:
        from astrbot.api.web import request as web_request

        payload = await web_request.json(default={})
        return payload if isinstance(payload, dict) else {}
    except Exception:
        from quart import request

        return await request.get_json(force=True, silent=True) or {}


def _query(key: str, default: str = "") -> str:
    try:
        from astrbot.api.web import request as web_request

        val = web_request.query.get(key, default)
        return str(val if val is not None else default)
    except Exception:
        from quart import request

        return str(request.args.get(key) or default)


def _mapped_node_id(spec: Any) -> str:
    """Return the first selected node for scalar or multi-node workflow slots."""
    if isinstance(spec, list):
        spec = spec[0] if spec else None
    if isinstance(spec, dict):
        return str(spec.get("node") or "")
    return str(spec or "")


class StudioApi:
    def __init__(
        self,
        client: ComfyUIClient,
        builder: WorkflowBuilder,
        store: RecipeStore,
        output_dir: Path,
        shared: dict,
        draw_tool: Any = None,
        recipe_draw_tool: Any = None,
        edit_tool: Any = None,
        families: ModelFamilyRegistry | None = None,
        profiles: WorkflowProfileStore | None = None,
        config_defaults: dict | None = None,
        plugin_config: Any = None,
        auto_trigger_words: bool = False,
        edit_workflows: EditWorkflowRegistry | None = None,
        vision_client: VisionInterrogateClient | None = None,
        optimizer_client: VisionInterrogateClient | None = None,
        prompt_kb: PromptKnowledgeBase | None = None,
        optimize_use_rag: bool = True,
        optimizer_system_prompt: str = "",
        character_lookup: Any = None,
        reverse_prompt_tool: Any = None,
        recipe_tool: Any = None,
        prompt_service: PromptService | None = None,
    ) -> None:
        self.client = client
        self.builder = builder
        self.store = store
        self.output_dir = output_dir
        self.shared = shared
        self.draw_tool = draw_tool
        self.recipe_draw_tool = recipe_draw_tool
        self.edit_tool = edit_tool
        self.reverse_prompt_tool = reverse_prompt_tool
        self.recipe_tool = recipe_tool
        self.families = families
        self.edit_workflows = edit_workflows
        self.prompt_service = prompt_service or PromptService(
            vision=vision_client, optimizer=optimizer_client, kb=prompt_kb,
            use_rag=optimize_use_rag, auto_sync_db=optimize_use_rag,
            system_prompt=optimizer_system_prompt, families=families,
            builder=builder, profiles=profiles, comfy_client=client,
            character_lookup=character_lookup, recipe_store=store,
        )
        self.prompt_kb = self.prompt_service.kb
        self.profiles = profiles
        self.runs = StudioRuns(
            client=client, store=store, builder=builder, output_dir=output_dir, shared=shared,
            families=families, profiles=profiles, config_defaults=config_defaults or {},
            auto_trigger_words=auto_trigger_words,
        )
        # AstrBotConfig（或测试用的 dict）：供「设为默认配方」直接写配置
        self.plugin_config = plugin_config if isinstance(plugin_config, dict) else {}

    def _refresh_draw_schema(self) -> None:
        """Refresh static config-driven schemas (model_family / edit_workflow only).

        Dynamic user data such as saved recipes must NEVER mutate LLM tool schemas,
        preserving provider Prompt Cache prefixes mid-conversation.
        """
        refresh_config_options(self.plugin_config, self.builder, self.store)
        for tool in (
            self.draw_tool,
            self.reverse_prompt_tool,
            self.recipe_tool,
        ):
            if tool is not None and hasattr(tool, "refresh_schema"):
                tool.refresh_schema()
        if self.edit_tool is not None:
            self.edit_tool.refresh_schema()
            self.edit_tool.active = bool(
                self.edit_workflows.names()
                if self.edit_workflows is not None
                else (self.families and self.families.editable_names())
            )

    def _refresh_recipe_options(self) -> None:
        """Update config UI dropdowns for recipes without mutating LLM tool schemas."""
        refresh_config_options(self.plugin_config, self.builder, self.store)

    async def status(self) -> Any:
        force = _query("refresh") == "1"

        async def _load_prompt_db():
            return (
                await asyncio.to_thread(self.prompt_kb.stats)
                if self.prompt_kb is not None
                else None
            )

        stats_task = asyncio.create_task(self.client.get_system_stats())
        kb_task = asyncio.create_task(_load_prompt_db())
        system_stats = None
        try:
            system_stats = await asyncio.wait_for(stats_task, timeout=5.0)
        except Exception:
            system_stats = None
        connected = isinstance(system_stats, dict) and bool(system_stats)
        if not connected and hasattr(self.client, "ping"):
            try:
                connected = bool(await self.client.ping(timeout=5.0))
            except Exception:
                connected = False

        resources, from_cache = {}, False
        sampler_names = list(DEFAULT_SAMPLERS)
        schedulers = list(DEFAULT_SCHEDULERS)
        if connected:
            try:
                resources, from_cache = await self.client.list_resources(force_refresh=force)
            except Exception as e:
                logger.warning(f"[ComfyUIDirect] 状态接口取资源失败: {e}")
            if hasattr(self.client, "get_sampler_and_scheduler_options"):
                try:
                    opts = await self.client.get_sampler_and_scheduler_options()
                    if isinstance(opts, dict):
                        if opts.get("samplers"):
                            sampler_names = list(opts["samplers"])
                        if opts.get("schedulers"):
                            schedulers = list(opts["schedulers"])
                except Exception as e:
                    debug_fn = getattr(logger, "debug", None)
                    if callable(debug_fn):
                        debug_fn(f"[ComfyUIDirect] 动态读取采样器列表失败，回退默认: {e}")
        prompt_db = await kb_task
        return _json(
            {
                "ok": True,
                "connected": connected,
                "base_url": self.client.base_url,
                "from_cache": from_cache,
                "resources": resources,
                "system_stats": system_stats,
                "prompt_db": prompt_db,
                "sampler_names": sampler_names,
                "schedulers": schedulers,
                "default_workflow": self.builder.default_workflow,
                "model_families": self.families.list() if self.families else [],
                "edit_workflows": self.edit_workflows.list() if self.edit_workflows else [],
                "slot_roles": [
                    {
                        "id": r,
                        "label": lab,
                        "help": SLOT_HELP.get(r, ""),
                        "basic": r in SLOT_BASIC,
                    }
                    for r, lab in SLOT_ROLES
                ],
            }
        )

    async def list_workflows(self) -> Any:
        return _json({"ok": True, "templates": self.builder.list_templates()})

    def _workflow_payload(self, name: str, wf: dict) -> dict:
        detected = detect_slots(wf, getattr(self.client, "_object_info", None))
        profile = (
            self.profiles.effective(name, wf)
            if self.profiles is not None
            else {"slots": detected, "drop_nodes": []}
        )
        selected = profile.get("slots", detected)
        wf_nodes = list_nodes(wf)
        return {
            "ok": True,
            "name": name,
            "source": self.builder.source_of(self.builder.resolve_workflow_path(name)) or "custom",
            "workflow": wf,
            "ui_workflow": self.builder.load_ui_template(name, wf),
            "nodes": wf_nodes,
            "detected_slots": detected,
            "profile_slots": selected,
            "profile_source": profile.get("source", "detected"),
            "drop_nodes": profile.get("drop_nodes") or [],
            "slot_options": {
                role: node_options_for_slot(wf, role, _mapped_node_id(selected.get(role)), nodes=wf_nodes)
                for role, _ in SLOT_ROLES
            },
        }

    async def get_workflow(self) -> Any:
        name = _query("name").strip()
        if not name:
            return _json({"ok": False, "error": "缺少 name 参数"})
        try:
            wf = self.builder.load_template(name)
        except (OSError, ValueError) as e:
            return _json({"ok": False, "error": str(e)})
        return _json(self._workflow_payload(name, wf))

    async def get_node_definitions(self) -> Any:
        definitions = await self.client.get_object_info()
        if not isinstance(definitions, dict) or not definitions:
            return _json({"ok": False, "error": "无法从远端 ComfyUI 获取节点定义"}, 503)
        return _json({"ok": True, "definitions": definitions})

    async def import_workflow(self) -> Any:
        body = await _body()
        name = str(body.get("name") or "").strip()
        raw = body.get("workflow")
        if not name:
            return _json({"ok": False, "error": "需要 name"})
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except json.JSONDecodeError as e:
                return _json({"ok": False, "error": f"JSON 解析失败: {e}"})
        if not isinstance(raw, dict):
            return _json({"ok": False, "error": "需要 workflow JSON"})
        object_info = None
        if is_ui_workflow(raw):
            object_info = await self.client.get_object_info()
            if not object_info:
                return _json(
                    {
                        "ok": False,
                        "error": "这是 ComfyUI 前端格式。请先连上 ComfyUI，或改用 Save (API Format)。",
                    }
                )
        try:
            wf = normalize_workflow(raw, object_info)
        except ValueError as e:
            return _json({"ok": False, "error": str(e)})
        try:
            self.builder.save_template(name, wf, ui=raw if is_ui_workflow(raw) else None)
        except (OSError, ValueError) as e:
            return _json({"ok": False, "error": str(e)})
        payload = self._workflow_payload(name, wf)
        if self.profiles is not None:
            self.profiles.ensure(name, wf)
        return _json(payload)

    async def save_graph(self) -> Any:
        body = await _body()
        name = str(body.get("name") or "").strip()
        try:
            wf = validate_api_workflow(body.get("workflow"))
            ui = validate_ui_snapshot(body.get("ui_workflow"), wf)
            self.builder.save_template(name, wf, ui=ui)
        except (OSError, ValueError) as e:
            return _json({"ok": False, "error": str(e)}, 400)
        if self.profiles is not None:
            self.profiles.ensure(name, wf)
        self._refresh_draw_schema()
        return _json(self._workflow_payload(name, wf))

    async def run_graph(self) -> Any:
        try:
            return _json(await self.runs.run_graph(await _body()))
        except ValueError as exc:
            return _json({"ok": False, "error": str(exc)}, 400)

    async def import_from_history(self) -> Any:
        body = await _body()
        prompt_id = str(body.get("prompt_id") or "").strip()
        name = str(body.get("name") or "").strip()
        rows = await self.client.list_history(24)
        entry = next((r for r in rows if r.get("prompt_id") == prompt_id), None) if prompt_id else (rows[0] if rows else None)
        if not entry or not entry.get("workflow"):
            return _json({"ok": False, "error": "ComfyUI 历史里没有可导入的工作流"})
        name = name or f"history-{str(entry['prompt_id'])[:8]}"
        try:
            raw_workflow = entry["workflow"]
            object_info = await self.client.get_object_info() if is_ui_workflow(raw_workflow) else None
            if is_ui_workflow(raw_workflow) and not object_info:
                return _json({"ok": False, "error": "无法从远端获取节点定义以解析历史工作流"}, 503)
            wf = normalize_workflow(raw_workflow, object_info)
            self.builder.save_template(name, wf, ui=raw_workflow if is_ui_workflow(raw_workflow) else None)
        except (OSError, ValueError) as e:
            return _json({"ok": False, "error": str(e)})
        if self.profiles is not None:
            self.profiles.ensure(name, wf)
        return _json(self._workflow_payload(name, wf))

    async def comfy_history(self) -> Any:
        rows = await self.client.list_history(12)
        slim = [
            {
                "prompt_id": r.get("prompt_id"),
                "number": r.get("number"),
                "status": r.get("status"),
                "has_workflow": r.get("has_workflow"),
            }
            for r in rows
        ]
        return _json({"ok": True, "items": slim})

    async def delete_workflow(self) -> Any:
        body = await _body()
        name = str(body.get("name") or "").strip()
        if not name:
            return _json({"ok": False, "error": "缺少 name"})
        try:
            path = self.builder.resolve_workflow_path(name)
        except (OSError, ValueError) as e:
            return _json({"ok": False, "error": str(e)})
        # 旧文件名和注册别名可能指向同一文件，按实际路径保护引用。
        def references(rows: dict[str, list[str]], prefix: str = "") -> list[str]:
            matches = []
            for workflow, labels in rows.items():
                try:
                    if self.builder.resolve_workflow_path(workflow) == path:
                        matches.extend(f"{prefix}{label}" for label in labels)
                except (OSError, ValueError):
                    continue
            return matches

        refs = references(self.store.used_templates())
        if self.families is not None:
            refs.extend(references(self.families.workflow_references(), "模型家族:"))
        if self.edit_workflows is not None:
            refs.extend(references(self.edit_workflows.workflow_references(), "编辑路由:"))
        if refs:
            return _json(
                {
                    "ok": False,
                    "error": f"模板 {name} 仍被配置引用：{'、'.join(refs)}。请先解除或改绑这些引用。",
                    "used_by": refs,
                }
            )
        try:
            self.builder.delete_template(name)
        except (OSError, ValueError) as e:
            return _json({"ok": False, "error": str(e)})
        if self.profiles is not None:
            self.profiles.delete(name)
        refresh_config_options(self.plugin_config, self.builder, self.store)
        return _json({"ok": True, "name": name})

    async def detect(self) -> Any:
        body = await _body()
        name = str(body.get("name") or _query("name")).strip()
        if not name:
            return _json({"ok": False, "error": "缺少 name"})
        try:
            wf = self.builder.load_template(name)
        except FileNotFoundError as e:
            return _json({"ok": False, "error": str(e)})
        detected = detect_slots(wf, getattr(self.client, "_object_info", None))
        return _json(
            {
                "ok": True,
                "slots": detected,
                "values": read_current_values(wf, detected),
                "anima": looks_like_anima(wf),
                "slot_options": {
                    role: node_options_for_slot(wf, role, _mapped_node_id(detected.get(role)))
                    for role, _ in SLOT_ROLES
                },
            }
        )

    async def save_workflow_profile(self) -> Any:
        body = await _body()
        name = str(body.get("workflow") or body.get("name") or "").strip()
        if not name:
            return _json({"ok": False, "error": "缺少 workflow"})
        if self.profiles is None:
            return _json({"ok": False, "error": "工作流档案未初始化"})
        try:
            wf = self.builder.load_template(name)
        except FileNotFoundError as e:
            return _json({"ok": False, "error": str(e)})
        slots = body.get("slots")
        if not isinstance(slots, dict):
            return _json({"ok": False, "error": "slots 必须是对象"})
        try:
            if "source_images" in slots or "source_image" in slots:
                source_image_slots(wf, self.profiles._normalize_slots(slots))
            saved = self.profiles.save(
                name,
                slots,
                body.get("drop_nodes")
                or (ANIMA_DROP_NODES if looks_like_anima(wf) else []),
            )
        except ValueError as e:
            return _json({"ok": False, "error": str(e)})
        return _json({"ok": True, "profile": saved})

    async def save_workflow_binding(self) -> Any:
        body = await _body()
        mode = str(body.get("mode") or "").strip().lower()
        family_name = str(body.get("family") or "").strip()
        edit_route_name = str(body.get("edit_route") or "").strip()
        workflow = str(body.get("workflow") or "").strip()
        if mode not in {"generate", "edit"}:
            return _json({"ok": False, "error": "mode 仅支持 generate / edit"})
        independent_edit = mode == "edit" and self.edit_workflows is not None and "edit_route" in body
        family = self.families.get(family_name) if self.families is not None else None
        if mode == "generate" and family is None:
            return _json({"ok": False, "error": f"模型家族不存在: {family_name}"})
        if mode == "edit" and not independent_edit and family is None:
            return _json({"ok": False, "error": f"模型家族不存在: {family_name}"})
        if mode == "generate" and not workflow:
            return _json({"ok": False, "error": "生图工作流不能为空"})
        if independent_edit and not edit_route_name:
            return _json({"ok": False, "error": "编辑路由名不能为空"})
        workflow_data = None
        if workflow:
            try:
                workflow_data = self.builder.load_template(workflow)
            except (FileNotFoundError, ValueError) as e:
                return _json({"ok": False, "error": str(e)})

        warnings: list[str] = []
        if workflow_data is not None:
            profile = (
                self.profiles.effective(workflow, workflow_data)
                if self.profiles is not None else {"slots": detect_slots(workflow_data)}
            )
            slots = profile.get("slots") or {}
            prompt_node = str((slots.get("prompt") or {}).get("node") or "")
            if prompt_node not in workflow_data:
                warnings.append("主提示词节点尚未有效映射")
            if mode == "edit":
                image_node = _mapped_node_id(slots.get("source_images") or slots.get("source_image"))
                if (workflow_data.get(image_node) or {}).get("class_type") != "LoadImage":
                    warnings.append("编辑来源图片尚未映射到 LoadImage")

        if independent_edit:
            old_edit_workflows = copy.deepcopy(self.plugin_config.get("edit_workflows") or [])
            editing = copy.deepcopy(old_edit_workflows)
            row = next(
                (r for r in editing if isinstance(r, dict)
                 and str(r.get("name") or "").casefold() == edit_route_name.casefold()),
                None,
            )
            if row is None:
                row = {"__template_key": "edit_workflow", "name": edit_route_name}
                editing.append(row)
            row["workflow"] = workflow
            if "description" in body:
                row["description"] = str(body.get("description") or "").strip()
            self.plugin_config["edit_workflows"] = editing
            save = getattr(self.plugin_config, "save_config", None)
            try:
                if callable(save):
                    save()
            except (OSError, ValueError) as e:
                self.plugin_config["edit_workflows"] = old_edit_workflows
                return _json({"ok": False, "error": f"保存编辑路由失败: {e}"})

            self.edit_workflows.reconfigure(
                editing,
                self.plugin_config.get("edit_families") or [],
                self.plugin_config.get("model_families") or [],
            )
            self._refresh_draw_schema()
            return _json({
                "ok": True,
                "edit_workflows": self.edit_workflows.list(),
                "warnings": warnings,
            })

        old_gen = copy.deepcopy(self.plugin_config.get("model_families") or [])
        old_edit = copy.deepcopy(self.plugin_config.get("edit_families") or [])
        generation = copy.deepcopy(old_gen)
        editing = copy.deepcopy(old_edit)
        if mode == "generate":
            row = next(
                (r for r in generation if isinstance(r, dict)
                 and str(r.get("name") or r.get("family") or "").casefold() == family.name.casefold()),
                None,
            )
            if row is None:
                return _json({"ok": False, "error": "配置中找不到该生图家族，请在插件配置页添加"})
            row["workflow"] = workflow
        else:
            row = next(
                (r for r in editing if isinstance(r, dict)
                 and str(r.get("model_family") or r.get("family") or r.get("name") or "").casefold() == family.name.casefold()),
                None,
            )
            if row is None:
                editing.append({
                    "__template_key": "edit_family",
                    "model_family": family.name,
                    "workflow": workflow,
                })
            else:
                row["workflow"] = workflow

        self.plugin_config["model_families"] = generation
        self.plugin_config["edit_families"] = editing
        save = getattr(self.plugin_config, "save_config", None)
        try:
            if callable(save):
                save()
        except (OSError, ValueError) as e:
            self.plugin_config["model_families"] = old_gen
            self.plugin_config["edit_families"] = old_edit
            return _json({"ok": False, "error": f"保存家族绑定失败: {e}"})

        self.families.reconfigure(generation, self.builder.default_workflow, editing)
        self.builder.default_workflow = self.families.first().workflow
        if self.edit_workflows is not None:
            self.edit_workflows.reconfigure(
                self.plugin_config.get("edit_workflows") or [],
                editing,
                generation,
            )
        self._refresh_draw_schema()
        return _json({
            "ok": True,
            "model_families": self.families.list(),
            "edit_workflows": self.edit_workflows.list() if self.edit_workflows else [],
            "warnings": warnings,
        })

    async def list_recipes(self) -> Any:
        return _json(
            {
                "ok": True,
                "recipes": self.store.list(),
                "default_recipe": self._configured_default_recipe(),
            }
        )

    def _configured_default_recipe(self) -> str:
        return str(self.plugin_config.get("default_recipe") or "").strip()

    async def set_default_recipe(self) -> Any:
        body = await _body()
        name = str(body.get("name") or "").strip()
        if not name:
            return _json({"ok": False, "error": "缺少 name"})
        if self.store.get(name) is None:
            return _json({"ok": False, "error": f"配方不存在: {name}"})
        self.plugin_config["default_recipe"] = name
        save = getattr(self.plugin_config, "save_config", None)
        if callable(save):
            save()
        # 运行中的 store 立即生效，不等插件重载
        self.store.preferred_default = name
        self._refresh_recipe_options()
        return _json({"ok": True, "default_recipe": name})

    async def get_recipe(self) -> Any:
        name = _query("name").strip()
        recipe = self.store.get(name) if name else self.store.default()
        if recipe is None:
            return _json({"ok": False, "error": "配方不存在"})
        family = self.families.resolve_recipe(recipe) if self.families else None
        payload = dict(recipe)
        if family is not None:
            payload["family"] = family.name
        return _json(
            {
                "ok": True,
                "recipe": payload,
                "resolved_family": family.public() if family is not None else None,
            }
        )

    async def save_recipe(self) -> Any:
        body = await _body()
        family_name = str(body.get("family") or body.get("model_family") or "").strip()
        family = self.families.get(family_name) if self.families is not None else None
        if family is None:
            available = "、".join(self.families.names()) if self.families else "无"
            return _json(
                {
                    "ok": False,
                    "error": f"请选择已配置的模型家族。当前可用：{available}",
                }
            )
        body["family"] = family.name
        try:
            saved = self.store.save(body)
        except ValueError as e:
            return _json({"ok": False, "error": str(e)})
        self._refresh_recipe_options()
        return _json({"ok": True, "recipe": saved})

    async def delete_recipe(self) -> Any:
        body = await _body()
        name = str(body.get("name") or "").strip()
        rid = str(body.get("id") or "").strip()
        removed = self.store.delete(rid or name)
        if not removed:
            return _json({"ok": False, "error": "配方不存在"})
        self._refresh_recipe_options()
        return _json({"ok": True, "name": name, "removed": removed})

    async def generate(self) -> Any:
        try:
            return _json(await self.runs.generate(await _body()))
        except ValueError as exc:
            return _json({"ok": False, "error": str(exc)}, 400)

    async def generate_poll(self) -> Any:
        preview = _query("preview").strip().lower() in {"1", "true", "yes"}
        return _json(await self.runs.poll(_query("pid").strip(), preview=preview))

    async def server_capabilities(self) -> Any:
        force = _query("refresh") == "1"
        caps_coro = (
            self.client.probe_capabilities(force=force)
            if hasattr(self.client, "probe_capabilities")
            else asyncio.sleep(0, result={})
        )
        stats_coro = self.client.get_system_stats()
        depth_coro = (
            self.client.get_queue_depth()
            if hasattr(self.client, "get_queue_depth")
            else asyncio.sleep(0, result=None)
        )
        capabilities, system_stats, queue_depth = await asyncio.gather(
            caps_coro, stats_coro, depth_coro, return_exceptions=True
        )
        crystools = (
            self.client.get_crystools_stats()
            if hasattr(self.client, "get_crystools_stats")
            else None
        )
        return _json(
            {
                "ok": True,
                "capabilities": capabilities if isinstance(capabilities, dict) else {},
                "system_stats": system_stats if isinstance(system_stats, dict) else None,
                "crystools": crystools,
                "queue_depth": queue_depth if isinstance(queue_depth, int) else None,
            }
        )

    async def server_workflows(self) -> Any:
        directory = _query("dir") or "workflows/"
        userdata_coro = (
            self.client.list_server_workflows(directory=directory)
            if hasattr(self.client, "list_server_workflows")
            else asyncio.sleep(0, result=[])
        )
        templates_coro = (
            self.client.get_workflow_templates()
            if hasattr(self.client, "get_workflow_templates")
            else asyncio.sleep(0, result={})
        )
        userdata_workflows, templates = await asyncio.gather(
            userdata_coro, templates_coro, return_exceptions=True
        )
        return _json(
            {
                "ok": True,
                "userdata_workflows": userdata_workflows if isinstance(userdata_workflows, list) else [],
                "templates": templates if isinstance(templates, dict) else {},
            }
        )

    async def import_server_workflow(self) -> Any:
        body = await _body()
        raw_path = str(body.get("path") or "").strip()
        if not raw_path:
            return _json({"ok": False, "error": "缺少服务端工作流路径 path"}, 400)
        if not hasattr(self.client, "get_server_workflow"):
            return _json({"ok": False, "error": "当前客户端不支持服务端工作流读取"}, 501)
        raw = await self.client.get_server_workflow(raw_path)
        if not isinstance(raw, dict) or not raw:
            return _json({"ok": False, "error": f"无法从 ComfyUI 读取工作流: {raw_path}"}, 404)
        name = str(body.get("name") or "").strip()
        if not name:
            stem = raw_path.replace("\\", "/").rsplit("/", 1)[-1]
            if stem.lower().endswith(".json"):
                stem = stem[:-5]
            name = "".join(ch if (ch.isalnum() or ch in "_-") else "-" for ch in stem).strip("-")[:64] or "server-workflow"
        object_info = None
        if is_ui_workflow(raw):
            object_info = await self.client.get_object_info()
            if not object_info:
                return _json({"ok": False, "error": "无法获取节点定义以转换 UI 工作流"}, 503)
        try:
            wf = normalize_workflow(raw, object_info)
            self.builder.save_template(name, wf, ui=raw if is_ui_workflow(raw) else None)
        except (OSError, ValueError) as exc:
            return _json({"ok": False, "error": str(exc)}, 400)
        if self.profiles is not None:
            self.profiles.ensure(name, wf)
        refresh_config_options(self.plugin_config, self.builder, self.store)
        return _json(self._workflow_payload(name, wf))

    async def validate_workflow(self) -> Any:
        body = await _body()
        raw = body.get("workflow")
        name = str(body.get("name") or "").strip()
        if raw is None and name:
            try:
                raw = self.builder.load_template(name)
            except (OSError, ValueError) as exc:
                return _json({"ok": False, "error": str(exc)}, 404)
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except json.JSONDecodeError as exc:
                return _json({"ok": False, "error": f"JSON 解析失败: {exc}"}, 400)
        if not isinstance(raw, dict) or not raw:
            return _json({"ok": False, "error": "请提供有效的 workflow 对象或已保存工作流 name"}, 400)

        async def _provider(classes: list[str]) -> dict[str, dict]:
            if hasattr(self.client, "get_nodes_info"):
                return await self.client.get_nodes_info(classes)
            obj = await self.client.get_object_info()
            return {cls: obj[cls] for cls in classes if isinstance(obj, dict) and cls in obj}

        replacements = None
        if hasattr(self.client, "get_node_replacements"):
            try:
                replacements = await self.client.get_node_replacements()
            except Exception:
                replacements = None
        result = await validate_workflow_graph(
            raw,
            _provider,
            node_replacements=replacements if isinstance(replacements, dict) else None,
        )
        return _json({"ok": True, **result})

    async def interrupt(self) -> Any:
        body = await _body()
        pid = str(body.get("prompt_id") or "").strip()
        if not pid:
            return _json({"ok": False, "error": "缺少 prompt_id"}, status=400)
        if not self.runs.is_pending(pid):
            return _json({"ok": False, "error": "该任务不属于当前 WebUI 试跑或已经结束"}, status=404)
        ok = await self.client.interrupt(prompt_id=pid)
        return _json({"ok": ok, "prompt_id": pid})

    async def list_history(self) -> Any:
        items = await asyncio.to_thread(self.store.list_history, 20)
        return _json({"ok": True, "items": items})

    async def recipe_from_history(self) -> Any:
        body = await _body()
        pid = str(body.get("prompt_id") or "").strip()
        name = str(body.get("name") or "").strip()
        if not pid or not name:
            return _json({"ok": False, "error": "需要 prompt_id 与 name"})
        try:
            saved = await asyncio.to_thread(
                self.store.recipe_from_history, pid, name, str(body.get("description") or "")
            )
        except ValueError as e:
            return _json({"ok": False, "error": str(e)})
        self._refresh_recipe_options()
        return _json({"ok": True, "recipe": saved})

    async def interrogate(self) -> Any:
        data = await _body()
        raw_image = str(data.get("image_data") or "").strip()
        raw_path = str(data.get("image_path") or "").strip()
        if not raw_image and not raw_path:
            return _json({"ok": False, "error": "请提供 image_data 或 image_path"}, 400)

        image_path: Path | str = ""
        image_bytes: bytes
        if raw_image:
            payload = raw_image.split(",", 1)[1] if raw_image.startswith("data:") and "," in raw_image else raw_image
            try:
                image_bytes = await asyncio.to_thread(base64.b64decode, payload, None, True)
            except (ValueError, binascii.Error):
                return _json({"ok": False, "error": "image_data 不是合法的 base64 图片数据"}, 400)
            if not image_bytes:
                return _json({"ok": False, "error": "image_data 不能为空"}, 400)
        else:
            paths, path_err = _resolve_allowed_image_paths([raw_path], self.output_dir, max_inputs=1)
            if path_err or not paths:
                return _json({"ok": False, "error": path_err or "无法读取 image_path"}, 400)
            image_path = paths[0]
            try:
                image_bytes = await asyncio.to_thread(paths[0].read_bytes)
            except OSError as exc:
                return _json({"ok": False, "error": f"读取图片失败: {exc}"}, 400)

        if len(image_bytes) > 25 * 1024 * 1024:
            return _json({"ok": False, "error": "图片不能超过 25 MiB"}, 400)

        try:
            result = await self.prompt_service.reverse(data, image_path, image_bytes)
            return _json({"ok": True, **result})
        except ValueError as exc:
            return _json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:
            logger.error(f"[ComfyUIDirect] Studio 提示词反推失败: {exc}")
            return _json({"ok": False, "error": str(exc)}, 502)

    async def optimize_prompt_api(self) -> Any:
        data = await _body()
        try:
            result = await self.prompt_service.optimize(data)
            return _json({"ok": True, **result})
        except ValueError as exc:
            return _json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:
            logger.error(f"[ComfyUIDirect] Studio 提示词优化失败: {exc}")
            return _json({"ok": False, "error": str(exc)}, 502)

    async def prompt_db_stats(self) -> Any:
        if self.prompt_kb is None:
            return _json({"ok": True, "ready": False, "artists": 0, "tags": 0, "lexicon": 0})
        stats = await asyncio.to_thread(self.prompt_kb.stats)
        return _json({"ok": True, **stats})

    async def prompt_db_search(self) -> Any:
        if self.prompt_kb is None:
            return _json({"ok": True, "lexicon": [], "tags": [], "artists": []})
        query = _query("q")
        scope = _query("scope") or "all"
        try:
            limit = int(_query("limit") or 20)
        except ValueError:
            limit = 20
        res = await asyncio.to_thread(self.prompt_kb.search, query, scope, limit)
        return _json({"ok": True, **res})

    async def prompt_db_sync(self) -> Any:
        if self.prompt_kb is None:
            return _json({"ok": False, "error": "本地词库未初始化"}, 400)
        data = await _body()
        force = as_bool(data.get("force", False))
        try:
            stats = await asyncio.to_thread(self.prompt_kb.sync_all, force)
            return _json({"ok": True, "stats": stats})
        except Exception as exc:
            logger.error(f"[ComfyUIDirect] 同步提示词词库失败: {exc}")
            return _json({"ok": False, "error": str(exc)}, 502)


def register_web_apis(
    context,
    client: ComfyUIClient,
    builder: WorkflowBuilder,
    store: RecipeStore | None = None,
    output_dir: Path | None = None,
    shared: dict | None = None,
    draw_tool: Any = None,
    recipe_draw_tool: Any = None,
    edit_tool: Any = None,
    families: ModelFamilyRegistry | None = None,
    profiles: WorkflowProfileStore | None = None,
    config_defaults: dict | None = None,
    plugin_config: Any = None,
    auto_trigger_words: bool = False,
    edit_workflows: EditWorkflowRegistry | None = None,
    prompt_service: PromptService | None = None,
    reverse_prompt_tool: Any = None,
    recipe_tool: Any = None,
) -> None:
    if store is None or output_dir is None:
        logger.error("[ComfyUIDirect] WebUI 缺少 recipe store，跳过注册")
        return
    api = StudioApi(
        client,
        builder,
        store,
        output_dir,
        shared if shared is not None else {},
        draw_tool,
        recipe_draw_tool,
        edit_tool,
        families,
        profiles,
        config_defaults=config_defaults,
        plugin_config=plugin_config,
        auto_trigger_words=auto_trigger_words,
        edit_workflows=edit_workflows,
        prompt_service=prompt_service,
        reverse_prompt_tool=reverse_prompt_tool,
        recipe_tool=recipe_tool,
    )
    routes = [
        ("/status", api.status, ["GET"], "ComfyUI 状态"),
        ("/server/capabilities", api.server_capabilities, ["GET"], "服务端能力与遥测"),
        ("/server/workflows", api.server_workflows, ["GET"], "列出服务端工作流与模板"),
        ("/server/workflows/import", api.import_server_workflow, ["POST"], "导入服务端工作流"),
        ("/workflows", api.list_workflows, ["GET"], "列出工作流"),
        ("/workflows/validate", api.validate_workflow, ["POST"], "预检验证工作流"),
        ("/workflow", api.get_workflow, ["GET"], "获取工作流"),
        ("/workflow/nodes", api.get_node_definitions, ["GET"], "获取远端节点定义"),
        ("/workflow/import", api.import_workflow, ["POST"], "导入工作流"),
        ("/workflow/save", api.save_graph, ["POST"], "保存节点画布"),
        ("/workflow/run", api.run_graph, ["POST"], "运行节点画布"),
        ("/workflow/import-history", api.import_from_history, ["POST"], "从 ComfyUI 历史导入"),
        ("/workflow/delete", api.delete_workflow, ["POST"], "删除工作流"),
        ("/workflow/detect", api.detect, ["POST"], "检测槽位"),
        ("/workflow/profile", api.save_workflow_profile, ["POST"], "保存工作流槽位档案"),
        ("/workflow/bind", api.save_workflow_binding, ["POST"], "绑定生图家族或编辑路由"),
        ("/comfy-history", api.comfy_history, ["GET"], "ComfyUI 历史"),
        ("/recipes", api.list_recipes, ["GET"], "列出配方"),
        ("/recipe", api.get_recipe, ["GET"], "获取配方"),
        ("/recipe/save", api.save_recipe, ["POST"], "保存配方"),
        ("/recipe/delete", api.delete_recipe, ["POST"], "删除配方"),
        ("/recipe/default", api.set_default_recipe, ["POST"], "设为默认配方"),
        ("/recipe/from-history", api.recipe_from_history, ["POST"], "历史存成配方"),
        ("/generate", api.generate, ["POST"], "按配方试跑"),
        ("/generate", api.generate_poll, ["GET"], "轮询试跑结果"),
        ("/generate/interrupt", api.interrupt, ["POST"], "中断试跑"),
        ("/interrogate", api.interrogate, ["POST"], "反推图片提示词"),
        ("/prompt/optimize", api.optimize_prompt_api, ["POST"], "优化扩展提示词"),
        ("/prompt/db/stats", api.prompt_db_stats, ["GET"], "提示词词库统计"),
        ("/prompt/db/search", api.prompt_db_search, ["GET"], "搜索提示词词库"),
        ("/prompt/db/sync", api.prompt_db_sync, ["POST"], "同步提示词词库"),
        ("/history", api.list_history, ["GET"], "插件生成历史"),
    ]
    for path, handler, methods, desc in routes:
        context.register_web_api(f"/{PLUGIN_NAME}{path}", handler, methods, desc)
