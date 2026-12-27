"""Kuyo ComfyFlow — 局域网直连 ComfyUI API，提供图片生成与模型查询.

2026-08-11 v2.0.0 重构：
- 全部 HTTP 改 httpx.AsyncClient，不再阻塞事件循环
- 端点/端口/超时/缓存/默认模板等参数解耦到 _conf_schema.json，可自填 IP
- 工具改用 dataclass FunctionTool（v4.5.7+ 推荐模式）注册
- 内置 anima-v3 工作流模板（五段式提示词：画师串/质量/主提示词/lora触发词 + 反向）
- 模型/LoRA/CLIP 清单自动同步缓存，离线回退
- 工具支持可选模型、LoRA、KSampler 参数（steps/cfg/sampler_name/scheduler/denoise/seed）
- 会话任务查询、取消与输出补下载（comfyui_job）
"""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register
from astrbot.core.star.star_tools import StarTools

# 只重载当前插件的内部包，不清理其他插件的通用模块名。
_MODULE_PREFIX = f"{__package__}.comfyflow"
for _name in tuple(sys.modules):
    if _name == _MODULE_PREFIX or _name.startswith(_MODULE_PREFIX + "."):
        sys.modules.pop(_name, None)

from .comfyflow.resources.characters import CharacterTagLookup  # noqa: E402
from .comfyflow.resources.prompt_service import PromptService  # noqa: E402
from .comfyflow.resources.prompt_db import PromptKnowledgeBase  # noqa: E402
from .comfyflow.clients.animadex import AnimaDexClient  # noqa: E402
from .comfyflow.clients.comfyui import ComfyUIClient  # noqa: E402
from .comfyflow.clients.vision import VisionInterrogateClient  # noqa: E402
from .comfyflow.studio.config import refresh_config_options  # noqa: E402
from .comfyflow.generation.notices import COMPLETION_GUIDANCE  # noqa: E402
from .comfyflow.generation.queue import GenerationQueue  # noqa: E402
from .comfyflow.generation.receipts import clean_task_result  # noqa: E402
from .comfyflow.clients.external import CivitaiClient, DanbooruClient, GelbooruClient  # noqa: E402
from .comfyflow.tools.assets import ComfyuiAssetsTool  # noqa: E402
from .comfyflow.tools.draw import ComfyuiDrawTool  # noqa: E402
from .comfyflow.tools.edit import ComfyuiEditTool  # noqa: E402
from .comfyflow.tools.interrogate import ComfyuiPromptTool  # noqa: E402
from .comfyflow.tools.jobs import ComfyuiJobTool  # noqa: E402
from .comfyflow.tools.recipes import ComfyuiRecipeTool  # noqa: E402
from .comfyflow.tools.server import ComfyuiServerTool  # noqa: E402
from .comfyflow.tools.tags import ComfyuiTagsTool  # noqa: E402
from .comfyflow.workflows.builder import WorkflowBuilder  # noqa: E402
from .comfyflow.workflows.registry import EditWorkflowRegistry, ModelFamilyRegistry, WorkflowProfileStore  # noqa: E402
from .comfyflow.workflows.slots import detect_slots, merge_slots  # noqa: E402
from .comfyflow.storage.recipes import RecipeStore  # noqa: E402


from .comfyflow.storage.images import manage_cache  # noqa: E402

# 与 _conf_schema.json 一致的默认值（配置缺失时的兜底）
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8188
DEFAULT_TIMEOUT = 300
DEFAULT_CACHE_TTL = 600
DEFAULT_WORKFLOW = "anima-v3"


def _as_bool(value: Any, default: bool = False) -> bool:
    """Parse config booleans without treating the string ``"false"`` as true."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on", "y"}


def parse_default_lora(raw: Any) -> str:
    """把配置的 default_lora（template_list 数组 / 旧字符串）转成工具可用的 JSON 数组字符串。

    返回 "" 表示未配置（用模板原值）；否则形如 [{"name": "...", "strength": 0.8}, ...]。
    """
    if isinstance(raw, list):
        entries = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            try:
                strength = float(item.get("strength") or 0.8)
            except (TypeError, ValueError):
                strength = 0.8
            entries.append({"name": name, "strength": strength})
        if not entries:
            return ""
        return json.dumps(entries, ensure_ascii=False)
    txt = str(raw or "").strip()
    if not txt:
        return ""
    try:
        parsed = json.loads(txt)
        if isinstance(parsed, list):
            return txt  # 旧 JSON 数组原样使用
    except ValueError:
        pass
    # 裸文件名（旧下拉遗留）包装成单条
    return json.dumps([{"name": txt, "strength": 0.8}], ensure_ascii=False)


@register(
    "astrbot_plugin_kuyo_comfyflow",
    "长门九曜",
    "局域网直连ComfyUI API，按模型家族路由工作流并支持快捷配方",
    "2.16.0",
)
class ComfyUIDirectPlugin(Star):
    """通过局域网直连ComfyUI API生成图片和查询模型。"""

    def __init__(self, context: Context, config: AstrBotConfig | dict | None = None) -> None:
        super().__init__(context, config)
        cfg = config or {}
        try:
            host = str(cfg.get("comfyui_host") or DEFAULT_HOST).strip() or DEFAULT_HOST
            port = int(cfg.get("comfyui_port") or DEFAULT_PORT)
            timeout = float(cfg.get("comfyui_timeout") or DEFAULT_TIMEOUT)
            ttl = int(cfg.get("model_cache_ttl") or DEFAULT_CACHE_TTL)
            default_workflow = (
                str(cfg.get("default_workflow") or DEFAULT_WORKFLOW).strip()
                or DEFAULT_WORKFLOW
            )
            # danbooru_base_url 支持逗号分隔多镜像（顺序回退，如官方站+自建镜像）
            danbooru_urls = tuple(
                u.strip()
                for u in str(cfg.get("danbooru_base_url") or "").split(",")
                if u.strip()
            ) or ("https://danbooru.donmai.us",)
            gelbooru_url = str(cfg.get("gelbooru_base_url") or "").strip() or "https://gelbooru.com"
            civitai_key = str(cfg.get("civitai_api_key") or "").strip()
            # 生成默认值：LLM 不传时使用（"" / 0 = 不覆盖，用模板原值）
            defaults: dict = {
                "artist": str(cfg.get("default_artist") or "").strip(),
                "quality": str(cfg.get("default_quality") or "").strip(),
                "trigger_words": str(cfg.get("default_trigger_words") or "").strip(),
                "negative_prompt": str(cfg.get("default_negative_prompt") or "").strip(),
                "model": str(cfg.get("default_model") or "").strip(),
                "lora": parse_default_lora(cfg.get("default_lora")),
                "sampler_name": str(cfg.get("default_sampler_name") or "").strip(),
                "scheduler": str(cfg.get("default_scheduler") or "").strip(),
                "steps": int(cfg.get("default_steps") or 0),
                "cfg": float(cfg.get("default_cfg") or 0),
                "denoise": float(cfg.get("default_denoise") or 0),
                "width": int(cfg.get("default_width") or 0),
                "height": int(cfg.get("default_height") or 0),
            }
        except (TypeError, ValueError) as e:
            logger.error(f"[ComfyUIDirect] 配置解析失败，使用默认值: {e}")
            host, port = DEFAULT_HOST, DEFAULT_PORT
            timeout, ttl = DEFAULT_TIMEOUT, DEFAULT_CACHE_TTL
            default_workflow = DEFAULT_WORKFLOW
            danbooru_urls = ("https://danbooru.donmai.us",)
            gelbooru_url = "https://gelbooru.com"
            civitai_key = ""
            defaults = {}

        data_dir = StarTools.get_data_dir("astrbot_plugin_kuyo_comfyflow")
        self._output_dir = data_dir / "output"
        self._output_dir.mkdir(parents=True, exist_ok=True)
        self._cache_auto_clean = _as_bool(cfg.get("image_cache_auto_clean", True))
        self._cache_days = self._cache_limit(cfg.get("image_cache_days", 7), 7)
        self._cache_max_mb = self._cache_limit(cfg.get("image_cache_max_mb", 1024), 1024)
        self._cache_task = None
        allow_llm_unsafe_tools = _as_bool(cfg.get("allow_llm_unsafe_tools", False))
        lora_manager_enabled = _as_bool(cfg.get("lora_manager_enabled", True))
        default_recipe_name = str(cfg.get("default_recipe") or "默认").strip() or "默认"
        node_slots_cfg = cfg.get("node_slots") if isinstance(cfg.get("node_slots"), dict) else {}
        self._node_slots_cfg = node_slots_cfg
        self._model_families_cfg = cfg.get("model_families") or []
        self._families = ModelFamilyRegistry(
            self._model_families_cfg,
            default_workflow,
            edit_raw=cfg.get("edit_families") or [],
        )
        self._edit_workflows = EditWorkflowRegistry(
            raw=cfg.get("edit_workflows") or [],
            legacy_edit_raw=cfg.get("edit_families") or [],
            legacy_families_raw=self._model_families_cfg,
        )

        self._client = ComfyUIClient(
            host=host,
            port=port,
            timeout=timeout,
            cache_file=data_dir / "comfyui_models.json",
            cache_ttl=ttl,
            lora_manager_enabled=lora_manager_enabled,
            request_timeout=float(cfg.get("comfyui_request_timeout") or 15),
            events_enabled=bool(cfg.get("comfyui_events_enabled", True)),
        )
        self._client.resource_family_rules = cfg.get("resource_family_rules") or []
        self._civitai = CivitaiClient(api_key=civitai_key)
        # 注入 civitai 客户端到 ComfyUIClient，用于本地无触发词时在线回退
        self._client.civitai_client = self._civitai
        self._vision = VisionInterrogateClient(
            self.context,
            provider_id=str(cfg.get("interrogate_provider_id") or "").strip(),
            fallback_provider_ids=cfg.get("interrogate_fallback_provider_ids") or [],
            thinking_effort=str(cfg.get("interrogate_thinking_effort") or "low").strip(),
            system_prompt_override=str(cfg.get("interrogate_system_prompt") or "").strip(),
            api_base=str(cfg.get("interrogate_api_base") or "").strip(),
            api_key=str(cfg.get("interrogate_api_key") or "").strip(),
            api_model=str(cfg.get("interrogate_api_model") or "").strip(),
            image_detail=str(cfg.get("interrogate_image_detail") or "high").strip(),
            timeout=float(cfg.get("interrogate_timeout") or 45.0),
        )
        opt_provider = str(cfg.get("prompt_optimize_provider_id") or "").strip()
        opt_api_base = str(cfg.get("prompt_optimize_api_base") or "").strip()
        opt_api_key = str(cfg.get("prompt_optimize_api_key") or "").strip()
        opt_api_model = str(cfg.get("prompt_optimize_api_model") or "").strip()
        self._optimizer_system_prompt = str(cfg.get("prompt_optimize_system_prompt") or "").strip()
        self._optimize_use_rag = _as_bool(cfg.get("prompt_optimize_use_rag", True), default=True)
        self._optimizer_client = (
            VisionInterrogateClient(
                self.context,
                provider_id=opt_provider,
                fallback_provider_ids=cfg.get("interrogate_fallback_provider_ids") or [],
                thinking_effort=str(cfg.get("interrogate_thinking_effort") or "low").strip(),
                system_prompt_override=self._optimizer_system_prompt,
                api_base=opt_api_base,
                api_key=opt_api_key,
                api_model=opt_api_model,
                timeout=float(cfg.get("interrogate_timeout") or 45.0),
            )
            if (opt_provider or (opt_api_base and opt_api_key and opt_api_model))
            else None
        )
        self._prompt_kb = PromptKnowledgeBase(
            data_dir,
            custom_db_path=str(cfg.get("prompt_studio_db_path") or "").strip(),
        )
        self._builder = WorkflowBuilder(
            plugin_dir=Path(__file__).resolve().parent,
            default_workflow=self._families.first().workflow,
            custom_dir=data_dir / "workflows",
        )
        self._store = RecipeStore(data_dir, preferred_default=default_recipe_name)
        self._profiles = WorkflowProfileStore(
            data_dir,
            configured=cfg.get("workflow_node_mappings") or [],
        )
        self._initialize_family_data(
            node_slots_cfg,
            defaults,
        )
        refresh_config_options(config, self._builder, self._store)

        shared: dict = {}
        self._generation_queue = GenerationQueue(
            self.context, self._client, self._store, self._output_dir, data_dir, shared,
            max_pending=self._cache_limit(cfg.get("generation_queue_limit", 32), 32),
            concurrency=self._cache_limit(cfg.get("generation_queue_concurrency", 1), 1),
            notify_llm=_as_bool(cfg.get("generation_notify_llm", True)),
            llm_timeout=self._cache_limit(cfg.get("generation_notify_timeout", 60), 60),
        )
        shared["generation_queue"] = self._generation_queue
        self._danbooru = DanbooruClient(base_urls=danbooru_urls)
        self._gelbooru = GelbooruClient(base_url=gelbooru_url)
        self._animadex = AnimaDexClient(
            mcp_url=str(cfg.get("animadex_mcp_url") or "http://127.0.0.1:11451/mcp"),
            timeout=float(cfg.get("animadex_timeout") or 8.0),
            gallery_url=str(cfg.get("character_reference_url", "https://animadex.net") or ""),
        )

        self._character_lookup = CharacterTagLookup(
            data_dir, danbooru=self._danbooru,
            enabled=bool(cfg.get("character_names_enabled", True)),
            names_file=str(cfg.get("character_names_file") or ""),
            aliases=cfg.get("character_aliases") or [],
            reference_url=str(cfg.get("character_reference_url", "https://animadex.net")),
            timeout=float(cfg.get("character_lookup_timeout") or 6.0),
            cache_hours=float(cfg.get("character_cache_hours") or 168.0),
        )

        self._draw_tool = ComfyuiDrawTool(
            client=self._client,
            builder=self._builder,
            store=self._store,
            recipe_store=self._store,
            output_dir=self._output_dir,
            shared=shared,
            families=self._families,
            workflow_registry=self._families,
            profiles=self._profiles,
            queue=self._generation_queue,
            config=cfg,
            auto_trigger_words=bool(cfg.get("auto_lora_trigger_words", False)),
        )
        self._draw_tool.refresh_schema()
        self._edit_tool = ComfyuiEditTool(
            client=self._client,
            builder=self._builder,
            store=self._store,
            recipe_store=self._store,
            output_dir=self._output_dir,
            shared=shared,
            families=self._families,
            workflow_registry=self._families,
            edit_workflows=self._edit_workflows,
            profiles=self._profiles,
            queue=self._generation_queue,
            config=cfg,
        )
        self._edit_tool.refresh_schema()
        if not self._edit_workflows.names():
            self._edit_tool.active = False

        prompt_service = PromptService(
            vision=self._vision,
            optimizer=self._optimizer_client,
            kb=self._prompt_kb,
            use_rag=self._optimize_use_rag,
            auto_sync_db=self._optimize_use_rag,
            system_prompt=self._optimizer_system_prompt,
            families=self._families,
            builder=self._builder,
            profiles=self._profiles,
            comfy_client=self._client,
            character_lookup=self._character_lookup,
            recipe_store=self._store,
        )
        self._prompt_tool = ComfyuiPromptTool(
            prompt_service=prompt_service,
            output_dir=self._output_dir,
            shared=shared,
        )
        self._prompt_tool.refresh_schema()
        # Keep backward-compatible attribute alias for internal callers/tests.
        self._reverse_prompt_tool = self._prompt_tool

        self._assets_tool = ComfyuiAssetsTool(
            client=self._client,
            config=cfg,
            workflow_builder=self._builder,
            workflow_registry=self._families,
            profiles=self._profiles,
        )
        self._tags_tool = ComfyuiTagsTool(
            external_client={
                "civitai": self._civitai,
                "danbooru": self._danbooru,
                "gelbooru": self._gelbooru,
            },
            config=cfg,
            character_service=self._character_lookup,
            animadex_client=self._animadex,
            prompt_kb=self._prompt_kb,
        )
        self._recipe_tool = ComfyuiRecipeTool(
            recipe_store=self._store,
            config=cfg,
            allow_delete=allow_llm_unsafe_tools,
            families=self._families,
        )
        if hasattr(self._recipe_tool, "refresh_schema"):
            self._recipe_tool.refresh_schema()
        self._job_tool = ComfyuiJobTool(
            client=self._client,
            config=cfg,
            queue=self._generation_queue,
            image_cache=self._output_dir,
            shared=shared,
            output_dir=self._output_dir,
        )
        self._server_tool = ComfyuiServerTool(
            client=self._client,
            config=cfg,
            allow_unsafe=allow_llm_unsafe_tools,
            output_dir=self._output_dir,
        )

        # Clean 8-tool surface (static schemas; recipes never mutate tool enums).
        tools = [
            self._draw_tool,
            self._edit_tool,
            self._prompt_tool,
            self._assets_tool,
            self._tags_tool,
            self._recipe_tool,
            self._job_tool,
            self._server_tool,
        ]
        # AstrBot 4.30+: set handler_module_path BEFORE registering tools.
        for t in tools:
            t.handler_module_path = self.__class__.__module__
        self.context.add_llm_tools(*tools)

        try:
            from .comfyflow.studio.api import register_web_apis

            register_web_apis(
                self.context,
                self._client,
                self._builder,
                self._store,
                self._output_dir,
                shared,
                self._draw_tool,
                None,
                self._edit_tool,
                self._families,
                self._profiles,
                config_defaults=defaults,
                plugin_config=config,
                auto_trigger_words=bool(cfg.get("auto_lora_trigger_words", False)),
                edit_workflows=self._edit_workflows,
                prompt_service=prompt_service,
                reverse_prompt_tool=self._prompt_tool,
                recipe_tool=self._recipe_tool,
            )
        except Exception as e:
            logger.error(f"[ComfyUIDirect] WebUI 接口注册失败: {e}")

        self._capability_task: asyncio.Task | None = None
        try:
            self._client.start_events()
            self._client.start_warmup()
            if hasattr(self._client, "probe_capabilities"):
                try:
                    asyncio.get_running_loop()
                    self._capability_task = asyncio.create_task(self._client.probe_capabilities())
                except RuntimeError:
                    pass
            if self._optimize_use_rag and not self._prompt_kb.exists():
                self._prompt_kb.start_background_sync()
        except Exception as e:
            logger.warning(f"[ComfyUIDirect] 启动预热失败: {e}")

        logger.info(
            f"[ComfyUIDirect] 已加载 | ComfyUI: {self._client.base_url} "
            f"| 模型家族: {self._families.catalog()} | 数据目录: {data_dir}"
        )

    def _initialize_family_data(
        self,
        node_slots_cfg: dict,
        defaults: dict,
    ) -> None:
        """初始化共享工作流档案，并为旧配方补上可确定的家族标签。"""
        for row in self._store.list():
            recipe = self._store.get(str(row.get("id") or ""))
            if not recipe:
                continue
            self._profiles.import_legacy_recipe(recipe)
            family = self._families.resolve_recipe(recipe)
            if family is not None:
                self._store.attach_legacy_family(str(recipe.get("id") or ""), family.name)

        loaded: dict[str, dict] = {}
        for family_row in self._families.list():
            workflow = family_row["workflow"]
            try:
                wf = self._builder.load_template(workflow)
            except FileNotFoundError:
                logger.info(
                    f"[ComfyUIDirect] 模型家族「{family_row['name']}」的工作流尚未导入: {workflow}"
                )
                continue
            except Exception as e:
                logger.warning(f"[ComfyUIDirect] 读取模型家族工作流失败 {workflow}: {e}")
                continue
            loaded[workflow] = wf
            configured = node_slots_cfg if workflow == self._builder.default_workflow else None
            self._profiles.ensure(workflow, wf, configured)
            self._heal_profile_slots(workflow, wf)

        recipe_defaults = dict(defaults)
        raw_lora = defaults.get("lora")
        if raw_lora:
            try:
                parsed = json.loads(raw_lora) if isinstance(raw_lora, str) else raw_lora
                if isinstance(parsed, list):
                    recipe_defaults["loras"] = parsed
            except ValueError:
                pass

        first_family = self._families.first()
        wf = loaded.get(first_family.workflow)
        has_legacy_slots = any(str(value or "").strip() for value in node_slots_cfg.values())
        has_legacy_defaults = has_legacy_slots or any(
            value not in (None, "", 0, 0.0, [], {})
            for value in recipe_defaults.values()
        )
        if wf is not None and has_legacy_defaults:
            # One-time migration for explicit old settings. Importing a workflow
            # alone must not create or alter a static recipe.
            self._store.bootstrap(
                workflow_name=first_family.workflow,
                wf=wf,
                config_slots=node_slots_cfg,
                config_defaults=recipe_defaults,
                family=first_family.name,
            )

    def _heal_profile_slots(self, workflow: str, wf: dict) -> None:
        """旧档案缺少新识别出的槽位时补齐一次；手动映射保持逐槽位优先。"""
        saved = self._profiles.get(workflow)
        if not saved:
            return
        saved_slots = saved.get("slots") or {}
        try:
            merged = merge_slots(detect_slots(wf), saved_slots)
        except Exception:
            return
        new_roles = sorted(role for role in merged if role not in saved_slots)
        if not new_roles:
            return
        try:
            self._profiles.save(workflow, merged, saved.get("drop_nodes") or [])
            logger.info(
                f"[ComfyUIDirect] 工作流「{workflow}」档案补齐新识别槽位: {new_roles}"
            )
        except (OSError, ValueError) as e:
            logger.warning(f"[ComfyUIDirect] 补齐工作流档案失败 {workflow}: {e}")

    @staticmethod
    def _cache_limit(value: Any, default: int) -> int:
        try:
            return max(0, int(value))
        except (ValueError, TypeError, OverflowError):
            return default

    async def initialize(self) -> None:
        await self._generation_queue.start()
        if (
            self._capability_task is None
            and hasattr(self._client, "probe_capabilities")
            and not getattr(self._client, "_closed", False)
        ):
            self._capability_task = asyncio.create_task(self._client.probe_capabilities())
        if self._cache_auto_clean and self._cache_task is None:
            self._cache_task = asyncio.create_task(self._cache_cleanup_loop())

    @filter.on_decorating_result(priority=100)
    async def generation_reply_cleanup(self, event: AstrMessageEvent) -> None:
        """日常 ComfyUI 工具回复不播报内部任务编号。"""
        clean_task_result(event)

    @filter.on_waiting_llm_request()
    async def generation_turn_begin(self, event: AstrMessageEvent) -> None:
        meta = event.get_extra("agent_metadata") if hasattr(event, "get_extra") else None
        if isinstance(meta, dict) and meta.get("comfyui_completion_task_id"):
            task_id = str(meta["comfyui_completion_task_id"])
            event.set_extra("comfyui_task_reply", True)
            event.set_extra("comfyui_backend_ids", list(meta.get("comfyui_backend_ids") or []))
            sel_provider = meta.get("comfyui_selected_provider")
            if isinstance(sel_provider, str) and sel_provider and not event.get_extra("selected_provider"):
                event.set_extra("selected_provider", sel_provider)
            # 补挂原触发消息的 group 对象，避免开启 group_name_display 时报 group object is None 或缺失群名
            msg_obj = getattr(event, "message_obj", None)
            current_group = getattr(msg_obj, "group", None)
            if msg_obj is not None and (
                current_group is None or not getattr(current_group, "group_name", "")
            ):
                group = self._generation_queue.source_group(task_id)
                if group is not None:
                    msg_obj.group = group
            return
        self._generation_queue.begin_turn(event)

    @filter.on_llm_request()
    async def generation_completion_guidance(self, event: AstrMessageEvent, req: Any) -> None:
        """为 AstrBot 4.30+ 原生完成唤醒附带临时接话指引（_no_save=True），不改动 tools 与 system_prompt 以保留 Prompt Cache。"""
        meta = event.get_extra("agent_metadata") if hasattr(event, "get_extra") else None
        if not (isinstance(meta, dict) and meta.get("comfyui_completion_task_id")):
            return
        if event.get_extra("_comfyui_guidance_attached"):
            return
        event.set_extra("_comfyui_guidance_attached", True)
        parts = getattr(req, "extra_user_content_parts", None)
        if not isinstance(parts, list):
            return
        try:
            from astrbot.core.agent.message import TextPart
        except ImportError:
            return
        part = TextPart(text=COMPLETION_GUIDANCE)
        if hasattr(part, "mark_as_temp"):
            part.mark_as_temp()
        parts.append(part)

    @filter.after_message_sent()
    async def generation_turn_end(self, event: AstrMessageEvent) -> None:
        self._generation_queue.end_turn(event)

    async def _manage_image_cache(self, action: str) -> dict:
        protected_paths = {
            path
            for job in self._generation_queue.jobs.values()
            if job.get("delivery_state") in {"pending", "sending", "unknown"}
            for path in job.get("paths", [])
        }
        if action in {"expired", "status"}:
            import time as _time

            shared = self._generation_queue.shared
            # 仅保护近期活跃会话的最后一张图，防止废弃群聊历史图永久绕过磁盘容量/天数清理
            max_protect_age = max(1, min(self._cache_days or 7, 3)) * 86400
            now = _time.time()
            for raw_path in (shared.get("last_image_paths") or {}).values():
                if not raw_path:
                    continue
                try:
                    if now - Path(raw_path).stat().st_mtime <= max_protect_age:
                        protected_paths.add(raw_path)
                except OSError:
                    continue
            protected_paths.update(
                result["path"]
                for result in shared.get("web_result_cache", {}).values()
                if result.get("path")
            )
        return await asyncio.to_thread(
            manage_cache, self._output_dir, action=action,
            days=self._cache_days, max_mb=self._cache_max_mb,
            protected_paths=protected_paths,
        )

    async def _cache_cleanup_loop(self) -> None:
        while True:
            try:
                result = await self._manage_image_cache("expired")
                if result["removed"] or result["errors"]:
                    logger.info(f"[ComfyUIDirect] 图片缓存清理: {result}")
            except Exception as e:
                logger.warning(f"[ComfyUIDirect] 图片缓存清理失败: {e}")
            await asyncio.sleep(3600)

    @filter.command("comfyui_cache")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cache_command(self, event: AstrMessageEvent, action: str = "status"):
        """图片缓存：status 查看，expired 按配置清理，clear 清空（保留最近 5 分钟文件）。"""
        action = action.strip().lower()
        if action not in {"status", "clear", "expired"}:
            yield event.plain_result("用法：/comfyui_cache [status|expired|clear]")
            return
        try:
            result = await self._manage_image_cache(action)
        except OSError as e:
            yield event.plain_result(f"缓存操作失败：{e}")
            return
        yield event.plain_result(
            f"图片缓存：{result['files']} 个，{result['bytes'] / 1048576:.1f} MiB。"
            f"已清理 {result['removed']} 个，释放 {result['freed'] / 1048576:.1f} MiB；"
            f"近期文件保留 {result['protected']} 个，失败 {result['errors']} 个。\n"
            f"目录：{self._output_dir}"
        )

    async def terminate(self) -> None:
        """插件重载/卸载时关闭异步连接。"""
        await self._generation_queue.close()
        for task in (self._cache_task, getattr(self, "_capability_task", None)):
            if task is not None and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        await self._client.close()
        await self._character_lookup.close()
        await self._danbooru.close()
        await self._gelbooru.close()
        await self._civitai.close()
        await self._animadex.close()
        await self._vision.close()
        if self._optimizer_client is not None:
            await self._optimizer_client.close()
        await self._prompt_kb.close()
        logger.info("[ComfyUIDirect] 已卸载，连接已关闭")
