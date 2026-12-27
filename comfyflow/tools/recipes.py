"""Static recipe management tool (`comfyui_recipe`) + backward-compat `ComfyuiRecipeDrawTool`."""

from __future__ import annotations

import random
from typing import Any

from astrbot.api import FunctionTool

try:
    from astrbot.api.agents import AstrAgentContext, ContextWrapper
except ImportError:
    from astrbot.core.agent.run_context import ContextWrapper
    from astrbot.core.astr_agent_context import AstrAgentContext

from pydantic import ConfigDict, Field
from pydantic.dataclasses import dataclass

from ..storage.recipes import (
    RecipeStore,
    materialize_values,
    recipe_family,
    recipe_template,
)
from ..workflows.builder import WorkflowBuilder
from ..workflows.registry import ModelFamilyRegistry
from ..workflows.slots import parse_lora
from .common import _ASYNC_GENERATION_HINT, _completion_wakeup_guard, _lora_array_schema, _recipe_enum
from .draw import ComfyuiDrawTool
from .formatters import ErrorCode, err, ok_action, ok_item, ok_list


def _build_recipe_description(allow_delete: bool) -> str:
    delete_note = " Supports action='delete' when explicitly requested by the user." if allow_delete else ""
    return (
        "Manage named generation recipes (list, get, save"
        + (", delete" if allow_delete else "")
        + "). Recipes store reusable model_family, model, LoRAs, triggers, artist, size, and sampler defaults.\n"
        "When NOT to use: to generate an image using a recipe, call comfyui_draw(recipe='<name>', prompt=...) directly.\n"
        "Typical flow: call action='list' to browse recipes (with optional query/model_family), "
        "action='get' to inspect full parameters, or action='save' to persist a tested setup."
        + delete_note
    )


def _build_recipe_schema(allow_delete: bool, family_names: list[str] | None = None) -> dict[str, Any]:
    actions = ["list", "get", "save"] + (["delete"] if allow_delete else [])
    family_prop: dict[str, Any] = {
        "type": "string",
        "description": "Target model family (required for action='save'; optional filter for action='list').",
    }
    if family_names:
        family_prop["enum"] = list(family_names)
    return {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": actions,
                "description": (
                    "Operation: list=search/list saved recipes, get=read full recipe parameters, "
                    "save=save or update a recipe"
                    + (", delete=delete a saved recipe (only when user explicitly requests)" if allow_delete else "")
                    + "."
                ),
            },
            "name": {
                "type": "string",
                "description": "Recipe name (required for get/save/delete).",
            },
            "query": {
                "type": "string",
                "description": "Search keyword for action='list' (matches name, description, model, LoRAs).",
            },
            "description": {
                "type": "string",
                "description": "Purpose/style summary for action='save' (helps select the recipe later).",
            },
            "model_family": family_prop,
            "artist": {"type": "string", "description": "Default artist string for action='save'."},
            "quality": {"type": "string", "description": "Default quality tags for action='save'."},
            "trigger_words": {
                "type": "string",
                "description": "Verified LoRA trigger words to store with the recipe (comma-separated; never fabricate).",
            },
            "negative_prompt": {"type": "string", "description": "Default negative prompt for action='save'."},
            "model": {"type": "string", "description": "Base model filename for action='save'."},
            "lora": _lora_array_schema("LoRA object array [{name, strength}] for action='save'."),
            "steps": {"type": "integer", "minimum": 1, "maximum": 200, "description": "Sampling steps (integer, 1-200)."},
            "cfg": {"type": "number", "minimum": 0, "maximum": 50, "description": "CFG guidance scale."},
            "sampler_name": {"type": "string", "description": "ComfyUI sampler name."},
            "scheduler": {"type": "string", "description": "ComfyUI scheduler name."},
            "denoise": {"type": "number", "minimum": 0, "maximum": 1, "description": "Denoise strength (0-1)."},
            "width": {"type": "integer", "minimum": 64, "maximum": 8192, "description": "Canvas width in pixels (integer)."},
            "height": {"type": "integer", "minimum": 64, "maximum": 8192, "description": "Canvas height in pixels (integer)."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20, "description": "Page size for action='list' (1-20, default 10)."},
            "offset": {"type": "integer", "minimum": 0, "description": "Pagination offset for action='list' (default 0)."},
        },
        "required": ["action"],
    }


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(val)))
    except (TypeError, ValueError):
        return default


class ComfyuiRecipeTool(FunctionTool[AstrAgentContext]):
    """Save, list, inspect, and optionally delete named generation recipes (`comfyui_recipe`)."""

    def __init__(
        self,
        recipe_store: RecipeStore | None = None,
        config: dict[str, Any] | None = None,
        *,
        allow_delete: bool = False,
        **kwargs: Any,
    ) -> None:
        self.store = recipe_store if recipe_store is not None else kwargs.get("store")
        self.config = config or {}
        self.allow_delete = bool(allow_delete)
        self.builder = kwargs.get("builder")
        self.default_workflow = str(kwargs.get("default_workflow") or "")
        self.families: ModelFamilyRegistry | None = kwargs.get("families")
        # 保留回调属性兼容旧调用方，但严禁动态修改工具 schema enum（保护 Prompt Cache）
        self.on_schema_change = kwargs.get("on_schema_change") or kwargs.get("on_recipes_changed")

        family_names = self.families.names() if self.families is not None else []
        self.name = "comfyui_recipe"
        self.description = _build_recipe_description(self.allow_delete)
        self.parameters = _build_recipe_schema(self.allow_delete, family_names=family_names or None)
        self.handler = None
        self.handler_module_path = None
        self.active = True
        self.is_background_task = False
        self.execution_timeout = None

    def refresh_schema(self) -> None:
        """Static-only schema sync (admin-config families & allow_delete; NEVER injects dynamic recipe enums)."""
        family_names = self.families.names() if self.families is not None else []
        self.description = _build_recipe_description(self.allow_delete)
        self.parameters = _build_recipe_schema(self.allow_delete, family_names=family_names or None)

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> str:
        action = str(kwargs.get("action") or "list").strip().lower()
        if action == "load":
            action = "get"  # backward-compatible runtime alias
        if action not in {"list", "get", "save", "delete"}:
            return err(
                ErrorCode.INVALID_ARGUMENT,
                f"不支持的 action='{action}'。",
                recovery=["action 支持 list / get / save" + (" / delete" if self.allow_delete else "") + "。"],
            )

        if self.store is None:
            return err(ErrorCode.INTERNAL_ERROR, "配方存储尚未初始化。")

        if action == "list":
            query = str(kwargs.get("query") or "").strip()
            family = str(kwargs.get("model_family") or "").strip() or None
            limit = _clamp_int(kwargs.get("limit"), 10, 1, 20)
            offset = _clamp_int(kwargs.get("offset"), 0, 0, 10000)
            if hasattr(self.store, "search_recipes"):
                res = self.store.search_recipes(
                    query=query,
                    model_family=family,
                    limit=limit,
                    offset=offset,
                )
                return ok_list(
                    "recipe",
                    res["items"],
                    total=res["total"],
                    offset=res["offset"],
                    scope={"query": query or None, "model_family": family},
                    hint="选中配方后直接调用 comfyui_draw(recipe='<配方名>', prompt='...')；也可加参数临时覆盖。",
                )
            rows = self.store.list()
            return ok_list("recipe", rows[offset : offset + limit], total=len(rows), offset=offset)

        name = str(kwargs.get("name") or "").strip()
        if not name:
            return err(ErrorCode.INVALID_ARGUMENT, f"action='{action}' 时 name 不能为空。")

        if action == "delete":
            if not self.allow_delete:
                return err(
                    ErrorCode.PERMISSION_DENIED,
                    "当前配置禁止 AI 删除配方，请在 Workflow Studio 中手动删除或开启 allow_llm_unsafe_tools。",
                )
            if self.store.delete(name):
                return ok_action("deleted", data={"name": name})
            available = _recipe_enum(self.store)
            return err(
                ErrorCode.NOT_FOUND,
                f"配方「{name}」不存在。",
                candidates=available[:10] or None,
                recovery=["用 comfyui_recipe(action='list') 查看全部已保存配方。"],
            )

        if action == "get":
            recipe = self.store.get(name)
            if recipe is None:
                available = _recipe_enum(self.store)
                return err(
                    ErrorCode.NOT_FOUND,
                    f"配方「{name}」不存在。",
                    candidates=available[:10] or None,
                    recovery=["用 comfyui_recipe(action='list') 查看可用配方名。"],
                )
            defaults = recipe.get("defaults") or {}
            raw_info = {
                "name": recipe.get("name") or name,
                "description": recipe.get("description") or "",
                "model_family": recipe.get("family") or recipe_family(recipe),
                "model": defaults.get("model") or "",
                "lora": defaults.get("loras") or [],
                "width": defaults.get("width"),
                "height": defaults.get("height"),
                "steps": defaults.get("steps"),
                "cfg": defaults.get("cfg"),
                "sampler_name": defaults.get("sampler_name") or "",
                "scheduler": defaults.get("scheduler") or "",
                "denoise": defaults.get("denoise"),
                "seed": defaults.get("seed"),
                "trigger_words": defaults.get("trigger_words") or "",
                "artist": defaults.get("artist") or "",
                "quality": defaults.get("quality") or "",
                "negative_prompt": defaults.get("negative") or "",
            }
            compact = {
                k: v
                for k, v in raw_info.items()
                if k in {"name", "model_family"} or v not in ("", None, [])
            }
            return ok_item(
                "recipe",
                compact,
                hint="直接调用 comfyui_draw(recipe='<name>', prompt='...') 使用此配方。",
            )

        # save
        family_name = str(kwargs.get("model_family") or "").strip()
        if not family_name:
            return err(ErrorCode.INVALID_ARGUMENT, "保存配方时 model_family 不能为空。")
        resolved_family = family_name
        if self.families is not None:
            family = self.families.get(family_name)
            if family is None:
                return err(
                    ErrorCode.NOT_FOUND,
                    f"模型家族「{family_name}」不存在。",
                    candidates=self.families.names(),
                    recovery=["请从可用 model_family 中选择一个再保存。"],
                )
            resolved_family = family.name

        lora_val = kwargs.get("lora")
        if lora_val:
            try:
                parsed_loras = parse_lora(lora_val)
            except ValueError as e:
                return err(ErrorCode.INVALID_ARGUMENT, f"LoRA 参数无效：{e}")
        else:
            parsed_loras = []

        defaults: dict[str, Any] = {}
        for key in ("artist", "quality", "model", "sampler_name", "scheduler", "trigger_words"):
            v = kwargs.get(key)
            if v is not None and v != "":
                defaults[key] = v
        neg_val = kwargs.get("negative_prompt") or kwargs.get("negative")
        if neg_val:
            defaults["negative"] = neg_val
        if lora_val not in (None, ""):
            defaults["loras"] = parsed_loras
        for key in ("steps", "width", "height"):
            v = kwargs.get(key)
            if v is not None:
                try:
                    defaults[key] = int(v)
                except (TypeError, ValueError):
                    return err(ErrorCode.INVALID_ARGUMENT, f"{key} 必须是整数。")
        for key in ("cfg", "denoise"):
            v = kwargs.get(key)
            if v is not None:
                try:
                    defaults[key] = float(v)
                except (TypeError, ValueError):
                    return err(ErrorCode.INVALID_ARGUMENT, f"{key} 必须是数字。")

        try:
            self.store.save(
                {
                    "name": name,
                    "description": str(kwargs.get("description") or kwargs.get("prompt") or "")[:160],
                    "family": resolved_family,
                    "defaults": defaults,
                }
            )
        except (ValueError, OSError) as e:
            return err(ErrorCode.INTERNAL_ERROR, f"保存配方失败：{e}")

        return ok_action(
            "saved",
            data={"name": name, "model_family": resolved_family, "defaults": defaults},
            next_steps=[f"后续可直接调用 comfyui_draw(recipe='{name}', prompt='...') 出图。"],
        )


# ------------------------------------------------------------------
# Backward-compatibility class kept for legacy scripts/tests imports
# (NOT registered in main.py v2.16.0 — unified into comfyui_draw!)
# ------------------------------------------------------------------

_RECIPE_DRAW_DESC = (
    "用已保存配方快捷生图并发送（新版已合并至 comfyui_draw(recipe=...)）。"
    + _ASYNC_GENERATION_HINT
)


@dataclass(config=ConfigDict(arbitrary_types_allowed=True))
class ComfyuiRecipeDrawTool(FunctionTool[AstrAgentContext]):
    """向后兼容的配方生图类（不再向 LLM 独立注册）。"""

    name: str = "comfyui_recipe_draw"
    description: str = _RECIPE_DRAW_DESC
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "本次要画的内容，必填"},
                "recipe": {"type": "string", "description": "已保存的配方名，省略使用默认配方"},
                "size": {
                    "type": "string",
                    "enum": ["portrait", "landscape", "square", "same"],
                    "description": "可选临时画幅方向",
                },
                "seed": {"type": "integer", "minimum": 0, "description": "复现种子，省略随机"},
            },
            "required": ["prompt"],
        }
    )
    draw_tool: ComfyuiDrawTool | None = None
    store: RecipeStore | None = None
    families: ModelFamilyRegistry | None = None

    def refresh_schema(self) -> None:
        # 保持静态 schema，不再向 recipe 注入动态 enum
        pass

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> str:
        if guard := _completion_wakeup_guard(context):
            return guard
        prompt = str(kwargs.get("prompt") or "").strip()
        if not prompt:
            return "生成失败：prompt 不能为空。"
        if self.draw_tool is None or self.store is None or self.families is None:
            return "生成失败：插件未初始化完成。"

        recipe_name = str(kwargs.get("recipe") or "").strip()
        recipe = self.store.get(recipe_name) if recipe_name else self.store.default()
        if recipe is None:
            if recipe_name:
                available = "、".join(_recipe_enum(self.store))
                hint = f" 可用配方：{available}。" if available else ""
                return f"生成失败：配方「{recipe_name}」不存在。{hint}"
            return "生成失败：还没有可用配方，请先在 Workflow Studio 静态配方页保存一套。"

        family = self.families.resolve_recipe(recipe)
        explicit_family = str(recipe.get("family") or "").strip()
        has_legacy_route = bool(
            recipe_template(recipe) and (recipe.get("slots") or {}).get("prompt")
        )
        if explicit_family and family is None and not has_legacy_route:
            available = "、".join(self.families.names())
            return (
                f"生成失败：配方「{recipe.get('name')}」引用的模型家族「{explicit_family}」"
                f"未配置。当前可用：{available}"
            )
        legacy_workflow = ""
        legacy_slots: dict | None = None
        legacy_drop_nodes: list[str] | None = None
        if family is None:
            legacy_workflow = recipe_template(recipe)
            legacy_slots = recipe.get("slots") or {}
            legacy_drop_nodes = list(recipe.get("drop_nodes") or [])
            if not legacy_workflow:
                return f"生成失败：配方「{recipe.get('name')}」没有模型家族。"

        seed = kwargs.get("seed")
        if seed is None:
            seed = random.randint(0, 2**31 - 1)
        values = materialize_values(recipe, {"prompt": prompt, "seed": seed})
        return await self.draw_tool._execute(
            context,
            prompt=prompt,
            values=values,
            family=family,
            recipe=recipe,
            size_token=str(kwargs.get("size") or "").strip(),
            legacy_workflow=legacy_workflow,
            legacy_slots=legacy_slots,
            legacy_drop_nodes=legacy_drop_nodes,
        )
