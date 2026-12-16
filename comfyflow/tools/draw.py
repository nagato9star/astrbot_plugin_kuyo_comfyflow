"""按模型家族和工作流参数生成图片。"""

from __future__ import annotations

import asyncio
import random
from pathlib import Path
from typing import Any
from astrbot.api import FunctionTool
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.event import MessageChain
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.astr_agent_context import AstrAgentContext
from pydantic import ConfigDict
from pydantic import Field
from pydantic.dataclasses import dataclass
from ..workflows.parameters import fill_trigger_words
from ..generation.receipts import task_reference
from ..clients.comfyui import ComfyUIClient
from ..storage.images import save_image
from ..workflows.registry import ModelFamily
from ..workflows.registry import ModelFamilyRegistry
from ..workflows.registry import WorkflowProfileStore
from ..storage.recipes import RecipeStore
from ..workflows.slots import ANIMA_DROP_NODES
from ..workflows.slots import apply_slots
from ..workflows.slots import detect_slots
from ..workflows.slots import looks_like_anima
from ..workflows.slots import parse_lora
from ..workflows.slots import read_current_values
from ..workflows.slots import resolve_size
from ..resources.catalog import exact_matches
from ..resources.catalog import filename_matches
from ..resources.catalog import filter_family
from ..resources.catalog import metadata_for
from ..resources.catalog import model_argument
from ..resources.catalog import selection_error
from ..resources.prompt_db import clean_nai_syntax
from ..workflows.builder import WorkflowBuilder
from .common import _ASYNC_GENERATION_HINT, _completion_wakeup_guard, _enqueue_generation, _has_lora_input, _lora_array_schema, _remember_image_path, _remember_prompt_id, _validate_generation_values, _wait_outputs
from .reference import _match_lora_resources


_DRAW_DESC = (
    "文生图并发送（改图用 comfyui_edit，复用配方用 comfyui_recipe_draw）。"
    "简短创意推荐先调用 comfyui_reverse_prompt(mode=optimize, idea=..., model_family=...) 润色审阅后再填入；"
    "严禁堆砌 beautiful face/detailed eyes/best quality/masterpiece 等空词凑数，prompt 须写具体外观、动作视线、景别机位、场景层次与光影。"
    "未要求换画风时省略 artist 保留默认底味；用 LoRA 时带上已知触发词（trigger_words）。"
    + _ASYNC_GENERATION_HINT
)


@dataclass(config=ConfigDict(arbitrary_types_allowed=True))
class ComfyuiDrawTool(FunctionTool[AstrAgentContext]):
    """按配置的模型家族选择工作流，自由覆盖本次生成参数。"""

    name: str = "comfyui_draw"
    description: str = _DRAW_DESC
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "画面内容，必填。遵循家族 prompt_style；禁空洞画质词，简短想法先用 comfyui_reverse_prompt(mode=optimize) 润色",
                },
                "model_family": {
                    "type": "string",
                    "description": "模型家族，必填",
                },
                "model": {
                    "type": "string",
                    "description": "指定底模时填写 comfyui_lookup 返回的 model 值",
                },
                "lora": {
                    **_lora_array_schema("兼容 LoRA 数组，如 [{\"name\":\"xxx.safetensors\",\"strength\":0.7}]；省略沿用工作流，[] 关闭可选 LoRA"),
                },
                "size": {
                    "type": "string",
                    "enum": ["portrait", "landscape", "square", "same"],
                    "description": "画幅方向（全身/立绘用 portrait，宽景/多人用 landscape）",
                },
                "aspect_ratio": {
                    "type": "string",
                    "description": "画幅比例，如 3:4、16:9；省略沿用工作流",
                },
                "megapixels": {
                    "type": "number",
                    "description": "目标像素量（百万像素，如 1.0、1.5、2.0）；省略沿用工作流默认面积",
                },
                "artist": {
                    "type": "string",
                    "description": "画师串（仅 anima 等标签家族且需换画风时填已核实 @画师；默认省略保留底味）",
                },
                "artist_mode": {
                    "type": "string",
                    "enum": ["append", "replace"],
                    "description": "填 artist 时指定：叠加传 append，替换传 replace",
                },
                "negative": {
                    "type": "string",
                    "description": "增量负向排除词（如纯二次元排 3d, realistic）；无额外需求省略",
                },
                "trigger_words": {
                    "type": "string",
                    "description": "已选 LoRA 的已知触发词（逗号分隔）；未知不编造",
                },
                "steps": {
                    "type": "number",
                    "description": "采样步数；仅需调整时填",
                },
                "cfg": {
                    "type": "number",
                    "description": "CFG 引导强度；仅需调整时填",
                },
                "guidance": {
                    "type": "number",
                    "description": "FluxGuidance 等引导值（仅映射 guidance 槽位的工作流生效）",
                },
                "width": {
                    "type": "number",
                    "description": "精确宽度像素（指定尺寸或 MOSS Layout 时填）",
                },
                "height": {
                    "type": "number",
                    "description": "精确高度像素（指定尺寸或 MOSS Layout 时填）",
                },
                "seed": {
                    "type": "number",
                    "description": "复现种子；省略随机",
                },
                "save_as": {
                    "type": "string",
                    "description": "需要记住本次参数时填新配方名",
                },
            },
            "required": ["model_family", "prompt"],
        }
    )
    client: ComfyUIClient | None = None
    builder: WorkflowBuilder | None = None
    store: RecipeStore | None = None
    output_dir: Path | None = None
    shared: dict = Field(default_factory=dict)
    auto_trigger_words: bool = False
    families: ModelFamilyRegistry | None = None
    profiles: WorkflowProfileStore | None = None
    on_schema_change: Any = None

    def refresh_schema(self) -> None:
        names = self.families.names() if self.families is not None else []
        catalog = self.families.catalog() if self.families is not None else ""
        self.description = _DRAW_DESC + (f" 可用家族：{catalog}" if catalog else " 当前没有可用模型家族配置。")
        props = self.parameters.setdefault("properties", {})
        family_prop = props.setdefault("model_family", {"type": "string"})
        if names:
            family_prop["enum"] = names
            family_prop["description"] = "必填，从 enum 选择模型家族"
        else:
            family_prop.pop("enum", None)
            family_prop["description"] = "必填。请先由管理员在插件配置中添加模型家族"

    async def _resource_lists(self) -> dict:
        if self.client is None:
            return {"unet_name": [], "lora_name": []}
        return await self.client.generation_resources()


    def _family_candidates(self, resources, kind, query, family):
        names = resources.get("lora_name" if kind == "lora" else "unet_name") or []
        meta = metadata_for(resources, kind)
        rules = getattr(self.client, "resource_family_rules", [])
        if not family:
            return names
        # An exact filename remains usable when metadata is absent; never treat
        # an unclassified fuzzy match as a recommendation.
        exact = exact_matches(names, query)
        if exact:
            return [n for n in exact if not selection_error(
                resources, {"loras": [{"name": n}]} if kind == "lora" else {"model": n}, family, rules
            )]
        return filter_family(names, meta, family, rules, kind)

    async def _resolve_model(self, query: str, family: str = "", resources: dict | None = None) -> tuple[str | None, str | None]:
        resources = resources if resources is not None else await self._resource_lists()
        names = self._family_candidates(resources, "model", query, family)
        hits = [name for name, _, _ in filename_matches(names, query, include_near=False)]
        if len(hits) == 1:
            return hits[0], None
        if not hits:
            near = [
                model_argument(name, names)
                for name, _, _ in filename_matches(names, query, include_near=True)[:5]
            ]
            hint = f" 近似候选：{'、'.join(near)}。" if near else ""
            return None, f"家族 {family} 中未找到可用底模「{query}」。{hint}请用 comfyui_lookup(type=model, model_family=家族) 查询后填写返回的 model 值。"
        options = "、".join(model_argument(name, names) for name in hits[:6])
        return None, f"底模名称有歧义，请选择具体的 model 值：{options}。"


    async def _resolve_loras(self, raw: Any, family: str = "", resources: dict | None = None) -> tuple[list[dict] | None, str | None]:
        resources = resources if resources is not None else await self._resource_lists()
        metadata = resources.get("lora_meta") or {}
        try:
            parsed = parse_lora(raw)
        except ValueError as error:
            if not isinstance(raw, str):
                return None, f"LoRA 参数无效：{error}"
            parsed = [{"name": part.strip()} for part in str(raw).split(",") if part.strip()]
        if not parsed:
            return [], None
        resolved: list[dict] = []
        for item in parsed:
            query = str(item.get("name") or "").strip()
            if not query:
                continue
            names = self._family_candidates(resources, "lora", query, family)
            hits = exact_matches(names, query) or _match_lora_resources(names, metadata, query)
            if len(hits) == 1:
                resolved.append({**item, "name": hits[0]})
                continue
            if not hits:
                near = [name for name, _, _ in filename_matches(names, query, include_near=True)[:5]]
                hint = f" 近似候选：{'、'.join(near)}。" if near else ""
                return None, f"家族 {family} 中未找到可用 LoRA「{query}」。{hint}请按 model_family 查询；未知资源需核实后填写完整文件名。"
            return None, f"LoRA 名称有歧义：{'、'.join(hits[:6])}。请填写含目录的完整文件名。"
        return resolved, None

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
    ) -> str:
        """执行一条已解析的家族或旧配方生成任务。"""
        if (
            self.builder is None
            or self.client is None
            or self.store is None
            or self.output_dir is None
        ):
            return "生成失败：插件未初始化完成。"

        if values.get("model") or values.get("loras"):
            resources = resources if resources is not None else await self._resource_lists()
            selected = [str(item.get("name")) for item in parse_lora(values.get("loras")) if item.get("name")]
            if selected:
                resources = await self.client.selected_lora_metadata(resources, selected, require_trusted=self.auto_trigger_words and values.get("trigger_words") is None)
        resources = resources or {}
        if family is not None and (values.get("model") or values.get("loras")):
            error = selection_error(resources, values, family.name,
                                    getattr(self.client, "resource_family_rules", []))
            if error:
                return error

        workflow_name = family.workflow if family is not None else legacy_workflow
        if not workflow_name:
            return "生成失败：没有可用工作流。请先在模型家族配置中选择工作流。"
        try:
            wf = self.builder.load_template(workflow_name)
        except FileNotFoundError as e:
            return f"生成失败：{e}"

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
            return (
                f"工作流「{workflow_name}」还没指定主提示词节点。"
                "请在 Workflow Studio 工作流页确认这张工作流的槽位映射。"
            )
        if "model" in values and values.get("model") not in (None, "") and not slots.get("model"):
            return f"工作流「{workflow_name}」没有映射底模槽位，无法替换底模。"
        if "loras" in values and values.get("loras") is not None and not slots.get("loras"):
            return f"工作流「{workflow_name}」没有映射 LoRA 槽位，无法写入 LoRA。"
        if any(values.get(k) not in (None, "") for k in ("steps", "cfg", "sampler_name", "scheduler", "denoise")):
            if not slots.get("sampler") and not slots.get("sampler_2"):
                return f"工作流「{workflow_name}」没有映射采样槽位，无法写入采样参数。"
        size_token = str(size_token or "").strip().lower()
        change_size = bool(size_token and size_token != "same")
        if change_size and not slots.get("size") and slots.get("aspect_ratio") and not values.get("aspect_ratio"):
            # 工作流仅映射比例选择器时，将 portrait/landscape/square 平滑映射到对应比例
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
            extra = " 可改用 aspect_ratio 参数调整比例。" if slots.get("aspect_ratio") else ""
            return f"工作流「{workflow_name}」没有映射画面大小槽位，无法修改画幅。{extra}"
        for role in ("aspect_ratio", "megapixels"):
            if (
                values.get(role) not in (None, "")
                and not slots.get(role)
                and not slots.get("size")
            ):
                return f"工作流「{workflow_name}」没有映射 {role} 输入或画面大小槽位，无法修改画幅比例。"

        seed = values.get("seed")
        if seed is None:
            seed = random.randint(0, 2**31 - 1)
        values = dict(values)
        if "trigger_words" in (recipe or {}).get("defaults", {}):
            values.setdefault("trigger_words", recipe["defaults"]["trigger_words"])
        values = fill_trigger_words(values, resources, self.auto_trigger_words)
        # 直出路径轻量清洗：清理误入的 NovelAI 语法（保留 MOSS 换行与 Layout JSON），
        # 并在工作流已自带 quality 槽位时去重正文里重复堆叠的同款画质空词。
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
                kept_parts: list[str] = []
                for part in cleaned_prompt.split(","):
                    stripped = part.strip()
                    if not stripped:
                        continue
                    if " ".join(stripped.split()).casefold() in preset_q_tokens:
                        continue
                    kept_parts.append(stripped)
                if kept_parts:
                    cleaned_prompt = ", ".join(kept_parts)
        prompt = cleaned_prompt or prompt
        # 若 LoRA 未指定 strength，优先回落 LoRA Manager 的推荐权重
        if isinstance(values.get("loras"), list) and resources.get("lora_meta"):
            enriched_loras = []
            lora_meta = resources.get("lora_meta") or {}
            for item in values["loras"]:
                if isinstance(item, dict) and item.get("name") and item.get("strength") is None:
                    info = lora_meta.get(item["name"]) or {}
                    tips = info.get("usage_tips")
                    if isinstance(tips, str):
                        try:
                            import json as _json
                            tips = _json.loads(tips)
                        except ValueError:
                            tips = None
                    rec = (
                        tips.get("strength")
                        if isinstance(tips, dict) and tips.get("strength") not in (None, "")
                        else info.get("recommended_weight")
                    )
                    if rec not in (None, ""):
                        try:
                            item = {**item, "strength": float(rec)}
                        except (TypeError, ValueError):
                            pass
                enriched_loras.append(item)
            values["loras"] = enriched_loras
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
            apply_slots(
                wf,
                slots,
                values,
                drop_nodes=drop_nodes,
                family=family_hint,
            )
        except (TypeError, ValueError) as e:
            return f"生成失败：参数错误（{e}）"

        if self.shared.get("generation_queue") is not None:
            used = read_current_values(wf, slots)
            used.update({k: v for k, v in values.items() if v is not None and (v != "" or k == "trigger_words")})
            family_name = family.name if family is not None else str((recipe or {}).get("family") or "")
            recipe_defaults = {
                k: v for k, v in used.items()
                if k not in {"prompt", "seed"} and v is not None
                and (v != "" or k == "trigger_words") and (v != [] or k == "loras")
            }
            saved_recipe = {
                "name": save_as, "description": f"从 {family_name} 家族自由生图保存",
                "family": family_name, "defaults": recipe_defaults,
            } if save_as and family is not None else None
            return await _enqueue_generation(self.shared, context, wf, {
                "entry": "recipe" if recipe else "family", "family": family_name,
                "recipe": (recipe or {}).get("name"), "recipe_id": (recipe or {}).get("id"),
                "workflow": workflow_name, "slots": slots, "drop_nodes": drop_nodes,
                "prompt": prompt, "values": {**recipe_defaults, "seed": seed},
            }, saved_recipe)
        pid, submit_err = await self.client.submit_prompt_detail(wf)
        if submit_err:
            return f"生成失败：{submit_err}"
        if not pid:
            return "生成失败：无法连接 ComfyUI。"
        _remember_prompt_id(self.shared, context, pid)

        outputs, wait_err = await _wait_outputs(self.client, pid)
        if wait_err:
            return wait_err if wait_err.startswith(("等待超时", "等待中断")) else f"生成失败：{wait_err}"
        if outputs is None:
            return "生成失败：未获取到执行结果。"

        images: list[dict] = []
        for node_out in outputs.values():
            images.extend(node_out.get("images", []))
        if not images:
            return "生成完成，但没有输出图片。"
        img = next((item for item in images if item.get("type") == "output"), images[-1])
        filename = str(img.get("filename") or "")
        if not filename:
            return "生成完成，但没有有效图片。"
        content = await self.client.download_image(
            filename,
            subfolder=img.get("subfolder", ""),
            image_type=img.get("type", "output"),
        )
        if not content:
            return f"图片已生成但下载失败（{filename}）。"
        try:
            local_path = await asyncio.to_thread(save_image, self.output_dir, filename, content)
        except (OSError, ValueError) as e:
            return f"图片已生成但本地保存失败（{e}）。"
        _remember_image_path(self.shared, context, local_path)

        actual = read_current_values(wf, slots)
        used = dict(actual)
        used.update({k: v for k, v in values.items() if v is not None and (v != "" or k == "trigger_words")})
        used["prompt"] = prompt
        used["seed"] = seed
        family_name = family.name if family is not None else str((recipe or {}).get("family") or "")
        self.store.save_history(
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
                    and v is not None and (v != "" or k == "trigger_words")
                    and (v != [] or k == "loras")
                },
                "filename": filename,
                "local_path": str(local_path),
            }
        )

        saved_note = ""
        if save_as:
            if family is None:
                saved_note = " 当前是旧配方兼容路径，未另存新配方。"
            else:
                recipe_defaults = {
                    k: v
                    for k, v in used.items()
                    if k not in {"prompt", "seed"}
                    and v is not None and (v != "" or k == "trigger_words")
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
                    if callable(self.on_schema_change):
                        self.on_schema_change()
                    saved_note = f" 已保存快捷配方「{save_as}」。"
                except (OSError, ValueError) as e:
                    saved_note = f" 保存配方失败：{e}"

        try:
            event: AstrMessageEvent = context.context.event
            await event.send(MessageChain().file_image(str(local_path)))
        except Exception as e:
            logger.error(f"[ComfyUIDirect] 图片发送失败: {e}")
            return f"图片已生成但发送失败（{e}）。路径: {local_path}"

        return f"图片已发送。本地路径: {local_path}\nseed={seed}.{saved_note}\n" + task_reference({"prompt_id": pid})

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> str:
        if guard := _completion_wakeup_guard(context):
            return guard
        prompt = str(kwargs.get("prompt") or "").strip()
        if not prompt:
            return "生成失败：prompt 不能为空。"
        if self.families is None:
            return "生成失败：模型家族配置未初始化。"

        requested_family = str(kwargs.get("model_family") or "").strip()
        if not requested_family:
            available = "、".join(self.families.names()) or "无"
            return f"生成失败：model_family 必填。可用家族：{available}"
        family = self.families.get(requested_family)
        if family is None:
            available = "、".join(self.families.names()) or "无"
            return f"生成失败：模型家族「{requested_family}」不存在。可用家族：{available}"

        values: dict[str, Any] = {
            "prompt": prompt,
            "seed": kwargs.get("seed"),
        }
        model_raw = str(kwargs.get("model") or "").strip()
        resources = await self._resource_lists() if model_raw or _has_lora_input(kwargs) else None
        if model_raw:
            resolved_model, err = await self._resolve_model(model_raw, family.name, resources)
            if err:
                return err
            values["model"] = resolved_model
        lora_present = (
            kwargs.get("lora") not in (None, "")
            or kwargs.get("loras") not in (None, "")
        )
        if lora_present:
            raw_loras = (
                kwargs.get("lora")
                if kwargs.get("lora") not in (None, "")
                else kwargs.get("loras")
            )
            resolved_loras, err = await self._resolve_loras(raw_loras, family.name, resources)
            if err:
                return err
            values["loras"] = resolved_loras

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
                values[target] = kwargs[source]

        if "trigger_words" in kwargs and kwargs["trigger_words"] is not None:
            values["trigger_words"] = kwargs["trigger_words"]
        return await self._execute(
            context,
            prompt=prompt,
            values=values,
            family=family,
            size_token=str(kwargs.get("size") or "").strip(),
            save_as=str(kwargs.get("save_as") or "").strip(),
            resources=resources,
        )
