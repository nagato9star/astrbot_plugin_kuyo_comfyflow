"""按模型家族或已保存配方生成图片（comfyui_draw）。"""

from __future__ import annotations

import inspect
import random
from pathlib import Path
from typing import Any

from astrbot.api import FunctionTool, logger
from astrbot.api.event import AstrMessageEvent, MessageChain
from pydantic import ConfigDict, Field
from pydantic.dataclasses import dataclass

from ..arguments import as_bool
from ..clients.comfyui import ComfyUIClient
from ..resources.catalog import selection_error
from ..resources.prompt_db import clean_nai_syntax
from ..resources.search_index import suggest_candidates
from ..services.generation_service import (
    GenerationService,
    check_model_loader_provenance,
    download_and_save_outputs,
    map_error_to_envelope,
    preflight_validate_workflow,
    record_generation_history,
    resolve_lora_selection,
    resolve_model_selection,
)
from ..storage.recipes import RecipeStore, materialize_values, recipe_template
from ..workflows.builder import WorkflowBuilder
from ..workflows.parameters import fill_trigger_words
from ..workflows.registry import ModelFamily, ModelFamilyRegistry, WorkflowProfileStore
from ..workflows.slots import (
    ANIMA_DROP_NODES,
    apply_slots,
    detect_slots,
    looks_like_anima,
    parse_lora,
    read_current_values,
    resolve_size,
)
from .common import (
    AstrAgentContext,
    ContextWrapper,
    _has_lora_input,
    _lora_array_schema,
    _lora_input,
    _remember_image_path,
    _remember_prompt_id,
    _validate_generation_values,
    _wait_outputs,
    enqueue_generation_structured,
    wakeup_guard_envelope,
)
from .formatters import ErrorCode, err, ok_action

_DRAW_DESC = (
    "文生图并后台自动发图。用于新画图或按已保存配方生图（传 model_family 或 recipe 二选一，recipe 模式允许局部覆盖画幅/LoRA/种子；改已有图用 comfyui_edit）。"
    "流程：简短创意建议先用 comfyui_prompt(mode=optimize) 润色；查角色/画师用 comfyui_tags；需换底模/LoRA 先用 comfyui_assets 获取精确文件名与触发词。"
    "禁空洞画质词，未要求换画风时省略 artist。提交即返回排队 JSON 回执，完成后自动发图并通知，勿轮询或复述内部编号。"
)

_QUEUED_NEXT_STEPS = [
    "按当前人格结合用户要画的内容简短接话，不要照读回执字段或复述内部编号。",
    "后台完成后会自动发送图片并触发通知，不要轮询 comfyui_job 或重复提交。",
]


def _compact_resolved(values: dict[str, Any], *, family: str = "", recipe_name: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    if family:
        out["family"] = family
    if recipe_name:
        out["recipe"] = recipe_name
    if values.get("model"):
        out["model"] = str(values["model"])
    loras = values.get("loras")
    if isinstance(loras, list) and loras:
        out["loras"] = [
            {k: v for k, v in item.items() if k in {"name", "strength"} and v is not None}
            for item in loras
            if isinstance(item, dict) and item.get("name")
        ][:6]
    w, h = values.get("width"), values.get("height")
    if w and h:
        out["size"] = f"{w}x{h}"
    elif values.get("aspect_ratio"):
        out["aspect_ratio"] = str(values["aspect_ratio"])
    for key in ("steps", "cfg", "sampler_name", "scheduler", "seed"):
        if values.get(key) not in (None, ""):
            out[key] = values[key]
    return out


@dataclass(config=ConfigDict(arbitrary_types_allowed=True))
class ComfyuiDrawTool(FunctionTool[AstrAgentContext]):
    """统一文生图工具：支持按模型家族自由出图或基于已保存配方局部覆盖出图。"""

    name: str = "comfyui_draw"
    description: str = _DRAW_DESC
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "画面内容（必填）。遵循家族 prompt_style，写具体外观/动作/构图/场景与光影，禁空洞画质词；简短想法先用 comfyui_prompt(mode=optimize) 润色。",
                },
                "model_family": {
                    "type": "string",
                    "description": "模型家族名；省略 recipe 时必填（从配置可用家族选择）。与 recipe 同传时作为显式路由覆盖。",
                },
                "recipe": {
                    "type": "string",
                    "description": "已保存的快捷配方名（用 comfyui_recipe(action=list) 查询）；填则继承配方默认底模/LoRA/采样，仍可传 size/seed/lora 等参数做局部覆盖。",
                },
                "model": {
                    "type": "string",
                    "description": "指定底模时填写 comfyui_assets(kind=model) 返回的精确文件名；省略沿用工作流或配方默认底模。",
                },
                "lora": {
                    **_lora_array_schema(
                        '兼容 LoRA 数组，如 [{"name":"xxx.safetensors","strength":0.7}]；省略沿用工作流/配方，[] 关闭可选 LoRA。'
                    ),
                },
                "size": {
                    "type": "string",
                    "enum": ["portrait", "landscape", "square", "same"],
                    "description": "画幅方向（立绘/全身用 portrait，宽景/多人用 landscape，方形用 square）；省略沿用默认。",
                },
                "aspect_ratio": {
                    "type": "string",
                    "description": "画幅比例，如 3:4、16:9；省略沿用工作流。",
                },
                "megapixels": {
                    "type": "number",
                    "minimum": 0.1,
                    "maximum": 64,
                    "description": "目标像素量（百万像素，如 1.0、1.5、2.0）；省略沿用工作流默认面积。",
                },
                "artist": {
                    "type": "string",
                    "description": "画师串（仅 anima 等标签家族且需换画风时填已核实 @画师；默认省略保留底味）。",
                },
                "artist_mode": {
                    "type": "string",
                    "enum": ["append", "replace"],
                    "description": "填 artist 时指定：叠加传 append，替换传 replace。",
                },
                "negative": {
                    "type": "string",
                    "description": "增量负向排除词（如纯二次元排 3d, realistic）；无额外需求省略。",
                },
                "trigger_words": {
                    "type": "string",
                    "description": "已选 LoRA 的已知触发词（逗号分隔）；未知不编造。",
                },
                "steps": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1000,
                    "description": "采样步数（1-1000 整数）；仅需调整时填。",
                },
                "cfg": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 100,
                    "description": "CFG 引导强度（0-100）；仅需调整时填。",
                },
                "guidance": {
                    "type": "number",
                    "description": "FluxGuidance 等引导值（仅映射 guidance 槽位的工作流生效）。",
                },
                "width": {
                    "type": "integer",
                    "minimum": 64,
                    "maximum": 8192,
                    "description": "精确宽度像素（64-8192 整数）；指定尺寸或 MOSS Layout 时填。",
                },
                "height": {
                    "type": "integer",
                    "minimum": 64,
                    "maximum": 8192,
                    "description": "精确高度像素（64-8192 整数）；指定尺寸或 MOSS Layout 时填。",
                },
                "seed": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "复现种子（非负整数）；省略则随机。",
                },
                "priority": {
                    "type": "boolean",
                    "description": "是否插队到 ComfyUI 队列最前（front=true）；仅用户明确加急时传 true，默认 false。",
                },
                "partial_nodes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "局部重跑指定的输出节点 ID 列表（partial_execution_targets）；仅局部迭代时使用。",
                },
                "save_as": {
                    "type": "string",
                    "description": "需要把本次参数记住为命名配方时填写新配方名。",
                },
            },
            "required": ["prompt"],
        }
    )
    client: Any = None
    builder: Any = None
    store: Any = None
    output_dir: Path | None = None
    shared: dict = Field(default_factory=dict)
    auto_trigger_words: bool = False
    families: Any = None
    profiles: Any = None
    on_schema_change: Any = None
    # Pinned Wave 2 optional aliases so main.py / callers can pass either naming convention cleanly.
    recipe_store: Any = None
    config: dict | None = None
    image_cache: Any = None
    queue: Any = None
    prompt_optimizer: Any = None
    workflow_registry: Any = None

    def __post_init__(self) -> None:
        if self.store is None and self.recipe_store is not None:
            self.store = self.recipe_store
        elif self.recipe_store is None and self.store is not None:
            self.recipe_store = self.store
        if self.families is None and self.workflow_registry is not None:
            self.families = self.workflow_registry
        if self.queue is not None and "generation_queue" not in self.shared:
            self.shared["generation_queue"] = self.queue

    def refresh_schema(self) -> None:
        """仅更新静态管理员配置的 model_family enum；绝不为动态 recipe 变动 schema（保 Prompt Cache）。"""
        names = self.families.names() if self.families is not None else []
        catalog = self.families.catalog() if self.families is not None else ""
        self.description = _DRAW_DESC + (
            f" 可用家族：{catalog}" if catalog else " 当前没有可用模型家族配置。"
        )
        props = self.parameters.setdefault("properties", {})
        family_prop = props.setdefault("model_family", {"type": "string"})
        if names:
            family_prop["enum"] = names
            family_prop["description"] = "模型家族名（从静态 enum 选择）；未传 recipe 时必填。"
        else:
            family_prop.pop("enum", None)
            family_prop["description"] = "模型家族名；请先由管理员在插件配置中添加模型家族。"

    async def _resource_lists(self) -> dict:
        if self.client is None:
            return {"unet_name": [], "lora_name": []}
        return await self.client.generation_resources()

    async def _resolve_model(
        self, query: str, family: str = "", resources: dict | None = None
    ) -> tuple[str | None, dict[str, Any] | None]:
        resources = resources if resources is not None else await self._resource_lists()
        rules = getattr(self.client, "resource_family_rules", [])
        return resolve_model_selection(resources, query, family=family, rules=rules)

    async def _resolve_loras(
        self, raw: Any, family: str = "", resources: dict | None = None
    ) -> tuple[list[dict] | None, dict[str, Any] | None]:
        resources = resources if resources is not None else await self._resource_lists()
        rules = getattr(self.client, "resource_family_rules", [])
        return resolve_lora_selection(resources, raw, family=family, rules=rules)

    async def _submit_direct(
        self,
        wf: dict[str, Any],
        *,
        front: bool = False,
        partial_nodes: list[str] | None = None,
    ) -> dict[str, Any]:
        assert self.client is not None
        cls = type(self.client)
        overrode_detail_only = (
            (
                isinstance(self.client, ComfyUIClient)
                and cls.submit_prompt_detail is not ComfyUIClient.submit_prompt_detail
                and cls.submit_prompt_detailed is ComfyUIClient.submit_prompt_detailed
            )
            or (
                "submit_prompt_detail" in vars(self.client)
                and "submit_prompt_detailed" not in vars(self.client)
            )
        )
        detailed_fn = getattr(self.client, "submit_prompt_detailed", None)
        if not overrode_detail_only and callable(detailed_fn):
            return await detailed_fn(
                wf,
                front=front,
                partial_execution_targets=partial_nodes or None,
            )
        # Fallback for test subclasses/mocks overriding submit_prompt_detail only
        kwargs: dict[str, Any] = {}
        try:
            params = inspect.signature(self.client.submit_prompt_detail).parameters
            if "front" in params:
                kwargs["front"] = front
            if "partial_execution_targets" in params and partial_nodes:
                kwargs["partial_execution_targets"] = partial_nodes
        except (TypeError, ValueError):
            pass
        pid, submit_err = await self.client.submit_prompt_detail(wf, **kwargs)
        return {
            "ok": bool(pid and not submit_err),
            "prompt_id": pid,
            "error": submit_err or (None if pid else "无法连接 ComfyUI。"),
            "error_code": "COMFYUI_UNREACHABLE" if not pid and not submit_err else None,
            "node_errors": [],
        }

    async def _execute(
        self,
        context: ContextWrapper[AstrAgentContext],
        *,
        prompt: str,
        values: dict[str, Any],
        family: ModelFamily | None,
        recipe: dict | None = None,
        size_token: str = "",
        save_as: str = "",
        legacy_workflow: str = "",
        legacy_slots: dict | None = None,
        legacy_drop_nodes: list[str] | None = None,
        resources: dict | None = None,
        priority: bool = False,
        partial_nodes: list[str] | None = None,
    ) -> str:
        """执行一条已解析的家族或配方生成任务，返回紧凑 JSON 信封。"""
        if (
            self.builder is None
            or self.client is None
            or self.store is None
            or self.output_dir is None
        ):
            return err(ErrorCode.INTERNAL_ERROR, "生成失败：插件未初始化完成。")

        service = GenerationService(self.client, self.store, self.output_dir)

        if values.get("model") or values.get("loras"):
            resources = resources if resources is not None else await self._resource_lists()
            selected = [
                str(item.get("name"))
                for item in parse_lora(values.get("loras"))
                if item.get("name")
            ]
            if selected:
                resources = await self.client.selected_lora_metadata(
                    resources,
                    selected,
                    require_trusted=self.auto_trigger_words and values.get("trigger_words") is None,
                )
        resources = resources or {}
        if family is not None and (values.get("model") or values.get("loras")):
            fam_err = selection_error(
                resources,
                values,
                family.name,
                getattr(self.client, "resource_family_rules", []),
            )
            if fam_err:
                return err(
                    ErrorCode.FAMILY_MISMATCH,
                    fam_err,
                    recovery=[
                        f"调用 comfyui_assets(kind='model' 或 'lora', model_family='{family.name}') 选择兼容资源。"
                    ],
                )

        workflow_name = family.workflow if family is not None else legacy_workflow
        if not workflow_name:
            return err(
                ErrorCode.INVALID_ARGUMENT,
                "没有可用工作流，请先在模型家族配置中绑定工作流。",
            )
        try:
            wf = self.builder.load_template(workflow_name)
        except FileNotFoundError as exc:
            return err(
                ErrorCode.NOT_FOUND,
                str(exc),
                recovery=["调用 comfyui_assets(kind='workflow') 确认已导入的工作流模板。"],
            )

        if family is not None and self.profiles is not None:
            profile = self.profiles.effective(workflow_name, wf, getattr(self.client, "_object_info", None))
            slots = profile.get("slots") or {}
            drop_nodes = list(profile.get("drop_nodes") or [])
        elif legacy_slots:
            slots = legacy_slots
            drop_nodes = list(legacy_drop_nodes or [])
        else:
            slots = detect_slots(wf, getattr(self.client, "_object_info", None))
            drop_nodes = list(ANIMA_DROP_NODES) if looks_like_anima(wf) else []

        if not slots.get("prompt"):
            return err(
                ErrorCode.SLOT_UNMAPPED,
                f"工作流「{workflow_name}」尚未映射主提示词节点。",
                recovery=["请在 Workflow Studio 工作流页确认主提示词（prompt）槽位映射。"],
            )
        if "model" in values and values.get("model") not in (None, "") and not slots.get("model"):
            return err(
                ErrorCode.SLOT_UNMAPPED,
                f"工作流「{workflow_name}」没有映射底模槽位，无法替换底模。",
                recovery=["省略 model 参数使用工作流默认底模，或在 Workflow Studio 中映射 model 槽位。"],
            )
        if values.get("model"):
            prov_err = check_model_loader_provenance(wf, slots, str(values["model"]), resources)
            if prov_err is not None:
                return map_error_to_envelope(prov_err)
        if "loras" in values and values.get("loras") is not None and not slots.get("loras"):
            return err(
                ErrorCode.SLOT_UNMAPPED,
                f"工作流「{workflow_name}」没有映射 LoRA 槽位，无法写入 LoRA。",
                recovery=["省略 lora 参数以沿用工作流默认配置。"],
            )
        if any(
            values.get(k) not in (None, "")
            for k in ("steps", "cfg", "sampler_name", "scheduler", "denoise")
        ):
            if not slots.get("sampler") and not slots.get("sampler_2"):
                return err(
                    ErrorCode.SLOT_UNMAPPED,
                    f"工作流「{workflow_name}」没有映射采样槽位，无法覆盖采样参数。",
                    recovery=["省略 steps/cfg 等采样覆盖参数，使用工作流默认采样设置。"],
                )

        size_token = str(size_token or "").strip().lower()
        change_size = bool(size_token and size_token != "same")
        if change_size and not slots.get("size") and slots.get("aspect_ratio") and not values.get("aspect_ratio"):
            ratio_fallback = {"portrait": "3:4", "landscape": "16:9", "square": "1:1"}.get(size_token)
            if ratio_fallback:
                values = dict(values)
                values["aspect_ratio"] = ratio_fallback
                change_size = False
        if (
            change_size
            or values.get("width") not in (None, "")
            or values.get("height") not in (None, "")
        ) and not slots.get("size"):
            rec = (
                ["改用 aspect_ratio 参数调整画幅比例（如 '3:4'、'16:9'）。"]
                if slots.get("aspect_ratio")
                else ["省略 size/width/height 使用工作流默认画幅。"]
            )
            return err(
                ErrorCode.SLOT_UNMAPPED,
                f"工作流「{workflow_name}」没有映射画面大小槽位，无法修改画幅。",
                recovery=rec,
            )
        for role in ("aspect_ratio", "megapixels"):
            if values.get(role) not in (None, "") and not slots.get(role) and not slots.get("size"):
                return err(
                    ErrorCode.SLOT_UNMAPPED,
                    f"工作流「{workflow_name}」没有映射 {role} 输入或画面大小槽位。",
                    recovery=[f"省略 {role} 参数使用工作流默认画幅。"],
                )

        seed = values.get("seed")
        if seed is None:
            seed = random.randint(0, 2**31 - 1)
        values = dict(values)
        if "trigger_words" in (recipe or {}).get("defaults", {}):
            values.setdefault("trigger_words", recipe["defaults"]["trigger_words"])
        values = fill_trigger_words(values, resources, self.auto_trigger_words)

        family_hint = family.name if family is not None else str((recipe or {}).get("family") or "")
        is_tag_family = (
            (family is not None and family.prompt_style == "danbooru")
            or any(tok in family_hint.casefold() for tok in ("anima", "illustrious", "noob", "pony", "sdxl"))
        )
        cleaned_prompt = clean_nai_syntax(prompt, preserve_newlines=not is_tag_family)
        if is_tag_family and slots.get("quality"):
            q_spec = slots["quality"]
            q_node = wf.get(str(q_spec.get("node") or "")) or {}
            q_inputs = q_node.get("inputs") or {}
            q_field = q_spec.get("field") or next(
                (k for k in ("prompt", "text", "string", "value") if isinstance(q_inputs.get(k), str)), ""
            )
            preset_q = str(q_inputs.get(q_field) or "").strip()
            if preset_q:
                preset_q_tokens = {
                    " ".join(part.split()).strip().casefold()
                    for part in preset_q.split(",")
                    if part.strip()
                }
                kept_parts = [
                    part.strip()
                    for part in cleaned_prompt.split(",")
                    if part.strip() and " ".join(part.split()).strip().casefold() not in preset_q_tokens
                ]
                if kept_parts:
                    cleaned_prompt = ", ".join(kept_parts)
        prompt = cleaned_prompt or prompt

        values["prompt"] = prompt
        values["seed"] = seed
        try:
            values = _validate_generation_values(values)
            seed = values["seed"]
            if change_size:
                current = read_current_values(wf, slots)
                width = values.get("width") or current.get("width")
                height = values.get("height") or current.get("height")
                values["width"], values["height"] = resolve_size(
                    int(width) if width else None,
                    int(height) if height else None,
                    size_token,
                    presets=(recipe or {}).get("size_presets"),
                    family=family_hint,
                )
                values = _validate_generation_values(values)
            apply_slots(wf, slots, values, drop_nodes=drop_nodes, family=family_hint)
        except (TypeError, ValueError) as exc:
            return err(ErrorCode.INVALID_ARGUMENT, f"生成参数无效：{exc}")

        preflight_err = await preflight_validate_workflow(wf, self.client)
        if preflight_err is not None:
            return map_error_to_envelope(preflight_err)

        family_name = family.name if family is not None else str((recipe or {}).get("family") or "")
        recipe_name = str((recipe or {}).get("name") or "")

        if self.shared.get("generation_queue") is not None:
            used = read_current_values(wf, slots)
            used.update(
                {k: v for k, v in values.items() if v is not None and (v != "" or k == "trigger_words")}
            )
            recipe_defaults = {
                k: v
                for k, v in used.items()
                if k not in {"prompt", "seed"}
                and v is not None
                and (v != "" or k == "trigger_words")
                and (v != [] or k == "loras")
            }
            saved_recipe = (
                {
                    "name": save_as,
                    "description": f"从 {family_name} 家族自由生图保存",
                    "family": family_name,
                    "defaults": recipe_defaults,
                }
                if save_as and family is not None
                else None
            )
            queued_info, queue_err = await enqueue_generation_structured(
                self.shared,
                context,
                wf,
                {
                    "entry": "recipe" if recipe else "family",
                    "family": family_name,
                    "recipe": (recipe or {}).get("name"),
                    "recipe_id": (recipe or {}).get("id"),
                    "workflow": workflow_name,
                    "slots": slots,
                    "drop_nodes": drop_nodes,
                    "prompt": prompt,
                    "values": {**recipe_defaults, "seed": seed},
                },
                saved_recipe,
                front=priority,
                partial_execution_targets=partial_nodes,
            )
            if queue_err or queued_info is None:
                return err(ErrorCode.INTERNAL_ERROR, queue_err or "加入生成队列失败。")
            return ok_action(
                "queued",
                resolved=_compact_resolved({**used, "seed": seed}, family=family_name, recipe_name=recipe_name),
                data={
                    "position": queued_info["position"],
                    "priority": priority or None,
                    "save_as": save_as or None,
                },
                internal={"task_id": queued_info["task_id"], "do_not_echo": True},
                next_steps=_QUEUED_NEXT_STEPS,
            )

        submit_res = await self._submit_direct(wf, front=priority, partial_nodes=partial_nodes)
        if not submit_res.get("ok") or not submit_res.get("prompt_id"):
            return map_error_to_envelope(submit_res, default_code=ErrorCode.COMFYUI_UNREACHABLE)
        pid = str(submit_res["prompt_id"])
        _remember_prompt_id(self.shared, context, pid)

        outputs, wait_err = await _wait_outputs(self.client, pid)
        if wait_err:
            return map_error_to_envelope(wait_err, default_code=ErrorCode.INTERNAL_ERROR)
        if outputs is None:
            return err(ErrorCode.INTERNAL_ERROR, "未获取到执行结果。")

        saved_out, dl_err = await download_and_save_outputs(self.client, self.output_dir, outputs)
        if dl_err or saved_out is None:
            return map_error_to_envelope(dl_err or "图片下载失败。")
        local_path: Path = saved_out["primary_path"]
        filename: str = saved_out["filename"]
        _remember_image_path(self.shared, context, local_path)

        actual = read_current_values(wf, slots)
        used = dict(actual)
        used.update({k: v for k, v in values.items() if v is not None and (v != "" or k == "trigger_words")})
        used["prompt"] = prompt
        used["seed"] = seed

        record_generation_history(
            self.store,
            {
                "prompt_id": pid,
                "entry": "recipe" if recipe else "family",
                "family": family_name,
                "recipe": (recipe or {}).get("name"),
                "recipe_id": (recipe or {}).get("id"),
                "workflow": workflow_name,
                "slots": slots,
                "drop_nodes": drop_nodes,
                "prompt": prompt,
                "values": {
                    k: v
                    for k, v in used.items()
                    if k != "prompt"
                    and v is not None
                    and (v != "" or k == "trigger_words")
                    and (v != [] or k == "loras")
                },
                "filename": filename,
                "local_path": str(local_path),
            },
        )

        saved_recipe_name = ""
        if save_as and family is not None:
            recipe_defaults = {
                k: v
                for k, v in used.items()
                if k not in {"prompt", "seed"}
                and v is not None
                and (v != "" or k == "trigger_words")
                and (v != [] or k == "loras")
            }
            try:
                self.store.save(
                    {
                        "name": save_as,
                        "description": f"从 {family.name} 家族自由生图保存",
                        "family": family.name,
                        "defaults": recipe_defaults,
                    }
                )
                saved_recipe_name = save_as
            except (OSError, ValueError) as exc:
                logger.warning(f"[ComfyUIDirect] 保存配方失败: {exc}")

        try:
            event: AstrMessageEvent = context.context.event
            await event.send(MessageChain().file_image(str(local_path)))
        except Exception as exc:
            logger.error(f"[ComfyUIDirect] 图片发送失败: {exc}")
            return err(
                ErrorCode.INTERNAL_ERROR,
                f"图片已生成但发送失败（{exc}）。",
                details={"local_path": str(local_path), "seed": seed},
            )

        data_payload: dict[str, Any] = {
            "local_path": str(local_path),
            "filename": filename,
        }
        if saved_recipe_name:
            data_payload["saved_recipe"] = saved_recipe_name
        if saved_out.get("non_image_outputs"):
            data_payload["non_image_outputs"] = saved_out["non_image_outputs"]
        return ok_action(
            "sent",
            resolved=_compact_resolved(used, family=family_name, recipe_name=recipe_name),
            data=data_payload,
            internal={"prompt_id": pid, "do_not_echo": True},
            next_steps=["图片已发送给用户，按当前人格简短回应即可，不要复述内部编号。"],
        )

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> str:
        if guard := wakeup_guard_envelope(context):
            return guard
        prompt = str(kwargs.get("prompt") or "").strip()
        if not prompt:
            return err(
                ErrorCode.INVALID_ARGUMENT,
                "prompt 不能为空。",
                recovery=["提供具体的画面描述（简短想法可先调用 comfyui_prompt(mode='optimize') 润色）。"],
            )
        if self.families is None:
            return err(ErrorCode.INTERNAL_ERROR, "模型家族配置未初始化。")

        recipe_name = str(kwargs.get("recipe") or "").strip()
        requested_family = str(kwargs.get("model_family") or "").strip()
        recipe: dict | None = None
        family: ModelFamily | None = None
        legacy_workflow = ""
        legacy_slots: dict | None = None
        legacy_drop_nodes: list[str] | None = None

        if recipe_name:
            if self.store is None:
                return err(ErrorCode.INTERNAL_ERROR, "配方存储未初始化。")
            recipe = self.store.get(recipe_name)
            if recipe is None:
                available = self.store.names()
                cands = suggest_candidates(available, recipe_name, limit=5, kind="plain") or available[:5]
                return err(
                    ErrorCode.NOT_FOUND,
                    f"配方「{recipe_name}」不存在。",
                    candidates=cands,
                    recovery=[
                        "调用 comfyui_recipe(action='list') 查看全部已保存配方。",
                        "或改传 model_family 直接自由生图。",
                    ],
                )
            if requested_family:
                family = self.families.get(requested_family)
                if family is None:
                    return err(
                        ErrorCode.NOT_FOUND,
                        f"模型家族「{requested_family}」不存在。",
                        candidates=self.families.names(),
                        recovery=["从 candidates 中选择有效的 model_family，或省略 model_family 使用配方自带家族。"],
                    )
            else:
                family = self.families.resolve_recipe(recipe)
                explicit_family = str(recipe.get("family") or "").strip()
                has_legacy_route = bool(recipe_template(recipe) and (recipe.get("slots") or {}).get("prompt"))
                if explicit_family and family is None and not has_legacy_route:
                    return err(
                        ErrorCode.NOT_FOUND,
                        f"配方「{recipe.get('name')}」引用的模型家族「{explicit_family}」未配置。",
                        candidates=self.families.names(),
                        recovery=["在插件配置中添加该模型家族，或选择其他可用家族/配方。"],
                    )
                if family is None:
                    legacy_workflow = recipe_template(recipe)
                    legacy_slots = recipe.get("slots") or {}
                    legacy_drop_nodes = list(recipe.get("drop_nodes") or [])
                    if not legacy_workflow:
                        return err(
                            ErrorCode.SLOT_UNMAPPED,
                            f"配方「{recipe.get('name')}」未绑定模型家族或工作流。",
                            recovery=["请在 Workflow Studio 为该配方指定模型家族后保存。"],
                        )
        else:
            if not requested_family:
                return err(
                    ErrorCode.INVALID_ARGUMENT,
                    "未传 recipe 时，model_family 必填。",
                    candidates=self.families.names(),
                    recovery=[
                        "从 candidates 选择一个 model_family，或传 recipe 使用已保存配方（用 comfyui_recipe(action='list') 查询）。"
                    ],
                )
            family = self.families.get(requested_family)
            if family is None:
                return err(
                    ErrorCode.NOT_FOUND,
                    f"模型家族「{requested_family}」不存在。",
                    candidates=self.families.names(),
                    recovery=["从 candidates 中选择已配置的 model_family。"],
                )

        overrides: dict[str, Any] = {"prompt": prompt}
        if kwargs.get("seed") not in (None, ""):
            overrides["seed"] = kwargs.get("seed")

        model_raw = str(kwargs.get("model") or "").strip()
        lora_present = _has_lora_input(kwargs)
        resources = await self._resource_lists() if (model_raw or lora_present) else None
        fam_name = family.name if family is not None else str((recipe or {}).get("family") or "")

        if model_raw:
            resolved_model, model_err = await self._resolve_model(model_raw, fam_name, resources)
            if model_err:
                return map_error_to_envelope(model_err)
            overrides["model"] = resolved_model

        if lora_present:
            raw_loras = _lora_input(kwargs)
            resolved_loras, lora_err = await self._resolve_loras(raw_loras, fam_name, resources)
            if lora_err:
                return map_error_to_envelope(lora_err)
            overrides["loras"] = resolved_loras

        for source, target in (
            ("artist", "artist"),
            ("artist_mode", "artist_mode"),
            ("quality", "quality"),
            ("trigger_words", "trigger_words"),
            ("negative", "negative"),
            ("negative_prompt", "negative"),
            ("width", "width"),
            ("height", "height"),
            ("aspect_ratio", "aspect_ratio"),
            ("megapixels", "megapixels"),
            ("steps", "steps"),
            ("cfg", "cfg"),
            ("guidance", "guidance"),
            ("sampler_name", "sampler_name"),
            ("scheduler", "scheduler"),
            ("denoise", "denoise"),
        ):
            if kwargs.get(source) not in (None, ""):
                overrides[target] = kwargs[source]

        if "trigger_words" in kwargs and kwargs["trigger_words"] is not None:
            overrides["trigger_words"] = kwargs["trigger_words"]

        values = materialize_values(recipe, overrides) if recipe is not None else overrides
        if "seed" not in values:
            values["seed"] = kwargs.get("seed")

        priority = as_bool(kwargs.get("priority"), default=False)
        raw_partial = kwargs.get("partial_nodes")
        partial_nodes: list[str] | None = None
        if raw_partial not in (None, ""):
            if not isinstance(raw_partial, list) or not all(isinstance(x, str) and x.strip() for x in raw_partial):
                return err(
                    ErrorCode.INVALID_ARGUMENT,
                    "partial_nodes 必须是非空字符串节点 ID 数组。",
                )
            partial_nodes = [x.strip() for x in raw_partial]

        return await self._execute(
            context,
            prompt=prompt,
            values=values,
            family=family,
            recipe=recipe,
            size_token=str(kwargs.get("size") or "").strip(),
            save_as=str(kwargs.get("save_as") or "").strip(),
            legacy_workflow=legacy_workflow,
            legacy_slots=legacy_slots,
            legacy_drop_nodes=legacy_drop_nodes,
            resources=resources,
            priority=priority,
            partial_nodes=partial_nodes,
        )
