"""Real AstrBot v4.30+ SDK integration test for AgentService.run_turn() completion wakeup.

Verifies:
1. Context & persona inheritance from prior ConversationV3 turns.
2. Byte-for-byte identical `tools` and `system_prompt` across normal & wakeup turns
   (preserving Prompt Cache prefix hit rate).
3. Temporary guidance (`TextPart.mark_as_temp()`) is visible on the wakeup turn and
   stripped from persisted ConversationV3 history on subsequent turns.
4. Runtime reentry guard blocks duplicate draw/edit calls without mutating tool schemas.
5. Group metadata restoration, zero session-lock deadlock, and internal ID cleanup.
"""

from __future__ import annotations

import asyncio
import copy
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

PLUGIN = Path(__file__).resolve().parents[1]
if str(PLUGIN) not in sys.path:
    sys.path.insert(0, str(PLUGIN))

from astrbot.api.agents import PlainInput, TurnStatus  # noqa: E402
from astrbot.api.message_components import Image, Plain  # noqa: E402
from astrbot.core.agent.config_store import AgentConfigStore  # noqa: E402
from astrbot.core.astr_agent_runtime import AstrAgentRuntime, session as native_session  # noqa: E402
from astrbot.core.astr_agent_runtime.subagents.service import SubAgentService  # noqa: E402
from astrbot.core.astr_agent_runtime.subagents.store import SubAgentStore  # noqa: E402
from astrbot.core.config.default import DEFAULT_CONFIG  # noqa: E402
from astrbot.core.conversation_mgr import ConversationManager  # noqa: E402
from astrbot.core.db.sqlite import SQLiteDatabase  # noqa: E402
from astrbot.core.platform.astr_message_event import AstrMessageEvent  # noqa: E402
from astrbot.core.platform.astrbot_message import AstrBotMessage, Group, MessageMember  # noqa: E402
from astrbot.core.platform.message_type import MessageType  # noqa: E402
from astrbot.core.platform.platform_metadata import PlatformMetadata  # noqa: E402
from astrbot.core.provider.entities import LLMResponse  # noqa: E402
from astrbot.core.provider.func_tool_manager import FunctionToolManager  # noqa: E402
from astrbot.core.provider.provider import Provider  # noqa: E402
from astrbot.core.star.context import Context  # noqa: E402
from astrbot.core.star.star import StarMetadata, star_map  # noqa: E402
from astrbot.core.star.star_handler import (  # noqa: E402
    EventType,
    StarHandlerMetadata,
    star_handlers_registry,
)

from comfyflow.clients.comfyui import ComfyUIClient  # noqa: E402
from comfyflow.generation.notices import COMPLETION_GUIDANCE  # noqa: E402
from comfyflow.generation.queue import GenerationQueue  # noqa: E402
from comfyflow.generation.receipts import clean_task_result  # noqa: E402
from comfyflow.tools.draw import ComfyuiDrawTool  # noqa: E402


class RecordingProvider(Provider):
    def __init__(self) -> None:
        super().__init__(
            {
                "id": "test-prov",
                "type": "openai_chat_completion",
                "model": "mock-gpt",
                "api_base": "https://api.example.com/v1",
            },
            {},
        )
        self.calls: list[dict] = []
        self.replies: list[str] = []

    def meta(self):
        return SimpleNamespace(id="test-prov", type="openai_chat_completion", model="mock-gpt")

    def get_model(self) -> str:
        return "mock-gpt"

    def get_current_key(self) -> str:
        return "mock-key"

    def set_key(self, key: str) -> None:
        pass

    async def get_models(self) -> list[str]:
        return ["mock-gpt"]

    async def text_chat(
        self,
        prompt=None,
        session_id=None,
        image_urls=None,
        func_tool=None,
        contexts=None,
        system_prompt=None,
        tool_calls_result=None,
        model=None,
        extra_user_content_parts=None,
        **kwargs,
    ):
        tool_sig = (
            [(t.name, t.description, t.parameters) for t in func_tool.tools]
            if func_tool is not None
            else None
        )
        self.calls.append(
            {
                "prompt": prompt,
                "system_prompt": system_prompt,
                "tools": tool_sig,
                "contexts": [
                    m.model_dump() if hasattr(m, "model_dump") else copy.deepcopy(m)
                    for m in (contexts or [])
                ],
                "extra_user_content_parts": copy.deepcopy(extra_user_content_parts or []),
            }
        )
        reply_text = self.replies.pop(0) if self.replies else "好的，我知道了。"
        return LLMResponse(role="assistant", completion_text=reply_text)


async def run() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        db = SQLiteDatabase(str(root / "astrbot.db"))
        await db.initialize()
        try:
            await _run_with_db(root, db)
        finally:
            await db.engine.dispose()


async def _run_with_db(root: Path, db: SQLiteDatabase) -> None:

        conv_mgr = ConversationManager(db)
        tool_mgr = FunctionToolManager()
        draw_tool = ComfyuiDrawTool()
        tool_mgr.func_list.append(draw_tool)

        provider = RecordingProvider()
        provider.replies = [
            "好呀，我帮你画一张戴眼镜的长门有希，稍等一下～",
            "戴眼镜的长门有希画好了（C000001 / pid-live-430），快看看喜不喜欢！",
            "刚才画的是戴眼镜的长门有希，种子是 778899。",
        ]

        sent_messages: list[tuple[str, list[tuple[str, str]]]] = []
        platform_meta = PlatformMetadata("onebot", "test-onebot", "onebot")
        platform_meta.support_proactive_message = True

        class DummyPlatform:
            def meta(self):
                return platform_meta

            async def send_by_session(self, session, chain):
                items = []
                for comp in chain.chain:
                    if isinstance(comp, Image):
                        items.append(("image", await comp.convert_to_file_path()))
                    elif isinstance(comp, Plain):
                        items.append(("text", comp.text))
                sent_messages.append((str(session), items))

        plat = DummyPlatform()
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["provider_settings"]["streaming_response"] = False
        config["provider_settings"]["datetime_system_prompt"] = False
        config["provider_settings"]["group_name_display"] = True
        config["agent"]["config"]["subagents"]["enabled"] = False
        config["platform_settings"]["segmented_reply"]["enable"] = False

        runtimes = {}
        persona_mgr = MagicMock()
        persona_mgr.resolve_selected_persona = AsyncMock(
            return_value=(
                "yuki-persona",
                {"name": "yuki-persona", "prompt": "你是活泼可爱的助手小九。"},
                False,
            )
        )

        context = Context(
            asyncio.Queue(),
            config,
            db,
            SimpleNamespace(llm_tools=tool_mgr),
            MagicMock(),
            conv_mgr,
            SimpleNamespace(platform_insts=[plat]),
            MagicMock(),
            persona_mgr,
            MagicMock(),
            MagicMock(),
            agent_runtimes=runtimes,
        )
        context.get_config = lambda **kw: config
        context.persona_manager = persona_mgr
        context.get_platform_inst = lambda pid: plat if pid == "onebot" else None
        context.get_provider_by_id = lambda pid: provider if pid == "test-prov" else None
        context.get_using_provider_async = AsyncMock(return_value=provider)
        context.get_using_tts_provider_async = AsyncMock(return_value=None)
        context._star_manager = SimpleNamespace(context=context)
        context.astrbot_config_mgr = SimpleNamespace(
            _create_message_config=lambda _: (copy.deepcopy(config), frozenset())
        )

        async def ctx_send_message(umo, chain):
            await plat.send_by_session(umo, chain)
            return True

        context.send_message = ctx_send_message
        runtimes["astrbot"] = AstrAgentRuntime(
            context,
            agent_configs=AgentConfigStore(db),
            subagents=SubAgentService(SubAgentStore(db), runtimes),
        )

        class FakeClient(ComfyUIClient):
            def __init__(self):
                super().__init__("127.0.0.1", 8188, timeout=10.0, events_enabled=False)

            async def submit_prompt_detail(self, wf, ui_workflow=None):
                return "pid-live-430", None

            async def get_history_entry(self, pid):
                return {
                    "status": {"status_str": "success", "completed": True},
                    "outputs": {"9": {"images": [{"filename": "yuki.png", "type": "output"}]}},
                }

            async def download_image(self, filename, subfolder="", preview=None, image_type="output"):
                return b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

        class DummyStore:
            def save_history(self, item):
                pass

        queue = GenerationQueue(
            context,
            FakeClient(),
            DummyStore(),
            root / "out",
            root / "data",
            {},
            concurrency=1,
            notify_llm=True,
            llm_timeout=10.0,
        )

        mod_path = "test_comfyflow_430_sdk"
        star_map[mod_path] = StarMetadata(
            name="astrbot_plugin_kuyo_comfyflow",
            author="test",
            desc="test",
            version="2.14.2",
            module_path=mod_path,
        )
        star_map[mod_path].activated = True

        async def hook_waiting(event):
            meta = event.get_extra("agent_metadata")
            if isinstance(meta, dict) and meta.get("comfyui_completion_task_id"):
                task_id = str(meta["comfyui_completion_task_id"])
                event.set_extra("comfyui_task_reply", True)
                event.set_extra("comfyui_backend_ids", list(meta.get("comfyui_backend_ids") or []))
                sel_p = meta.get("comfyui_selected_provider")
                if sel_p and not event.get_extra("selected_provider"):
                    event.set_extra("selected_provider", sel_p)
                cur_grp = getattr(event.message_obj, "group", None)
                if cur_grp is None or not getattr(cur_grp, "group_name", ""):
                    grp = queue.source_group(task_id)
                    if grp is not None:
                        event.message_obj.group = grp
                return
            queue.begin_turn(event)

        async def hook_llm_request(event, req):
            meta = event.get_extra("agent_metadata")
            if isinstance(meta, dict) and meta.get("comfyui_completion_task_id"):
                if not event.get_extra("_comfyui_guidance_attached"):
                    event.set_extra("_comfyui_guidance_attached", True)
                    from astrbot.core.agent.message import TextPart

                    req.extra_user_content_parts.append(
                        TextPart(text=COMPLETION_GUIDANCE).mark_as_temp()
                    )
                    assert getattr(getattr(event.message_obj, "group", None), "group_name", None) == "SOS团活动室"
                    guard_res = await draw_tool.call(
                        SimpleNamespace(context=SimpleNamespace(event=event)),
                        prompt="dup",
                        model_family="anima",
                    )
                    assert "无需重复生图" in guard_res, f"reentry guard failed: {guard_res}"

        async def hook_decorating(event):
            clean_task_result(event)

        orig_handlers = list(star_handlers_registry._handlers)
        orig_metric = native_session.Metric.upload
        native_session.Metric.upload = AsyncMock()
        star_handlers_registry._handlers = [
            StarHandlerMetadata(
                event_type=EventType.OnWaitingLLMRequestEvent,
                handler_full_name="w",
                handler_name="w",
                handler_module_path=mod_path,
                handler=hook_waiting,
                event_filters=[],
            ),
            StarHandlerMetadata(
                event_type=EventType.OnLLMRequestEvent,
                handler_full_name="r",
                handler_name="r",
                handler_module_path=mod_path,
                handler=hook_llm_request,
                event_filters=[],
            ),
            StarHandlerMetadata(
                event_type=EventType.OnDecoratingResultEvent,
                handler_full_name="d",
                handler_name="d",
                handler_module_path=mod_path,
                handler=hook_decorating,
                event_filters=[],
            ),
        ]

        try:
            umo = "onebot:GroupMessage:88888"
            cid = await conv_mgr.new_conversation(umo, "onebot")
            msg = AstrBotMessage()
            msg.type = MessageType.GROUP_MESSAGE
            msg.session_id = "88888"
            msg.group_id = "88888"
            msg.group = Group(group_id="88888", group_name="SOS团活动室")
            msg.message_id = "msg-1"
            msg.self_id = "bot-1"
            msg.sender = MessageMember("u-1", "阿虚")
            msg.message_str = "帮我画一张戴眼镜的长门有希"
            msg.message = [Plain("帮我画一张戴眼镜的长门有希")]
            source_event = AstrMessageEvent(msg.message_str, msg, platform_meta, "88888")
            source_event.unified_msg_origin = umo

            # Turn 1: baseline chat turn
            run1 = await context.agent.run_turn(
                umo=umo,
                input_message=[PlainInput(text="帮我画一张戴眼镜的长门有希")],
                send_to_user=True,
                source_event=source_event,
                conversation_id=cid,
            )
            res1 = await asyncio.wait_for(run1.result(), 5)
            assert res1.status == TurnStatus.COMPLETED

            # Turn 2: queued generation finishes and wakes MainAgentSession natively
            await queue.enqueue(
                {},
                source_event,
                history={
                    "entry": "family",
                    "family": "anima",
                    "prompt": "nagato yuki with glasses",
                    "values": {"seed": 778899, "width": 832, "height": 1216},
                },
            )
            for _ in range(200):
                if queue.jobs["C000001"].get("delivery_state") == "sent" and not queue.delivering:
                    break
                await asyncio.sleep(0.05)
            assert queue.jobs["C000001"]["delivery_state"] == "sent", queue.jobs["C000001"]

            # Turn 3: follow-up turn checking persisted ConversationV3 history
            run3 = await context.agent.run_turn(
                umo=umo,
                input_message=[PlainInput(text="刚才的种子是多少？")],
                send_to_user=True,
                source_event=source_event,
                conversation_id=cid,
            )
            res3 = await asyncio.wait_for(run3.result(), 5)
            assert res3.status == TurnStatus.COMPLETED

            assert len(provider.calls) == 3, f"expected 3 provider calls, got {len(provider.calls)}"
            c1, c2, c3 = provider.calls

            # 1) Byte-for-byte identical tools & system message (Prompt Cache preserved!)
            assert c2["tools"] == c1["tools"], "tools changed -> Prompt Cache busted!"
            assert c2["system_prompt"] == c1["system_prompt"], "system_prompt changed -> Prompt Cache busted!"
            assert c3["tools"] == c1["tools"] and c3["system_prompt"] == c1["system_prompt"]
            sys1 = c1["contexts"][0] if c1["contexts"] and c1["contexts"][0].get("role") == "system" else {"content": c1["system_prompt"]}
            sys2 = c2["contexts"][0] if c2["contexts"] and c2["contexts"][0].get("role") == "system" else {"content": c2["system_prompt"]}
            sys3 = c3["contexts"][0] if c3["contexts"] and c3["contexts"][0].get("role") == "system" else {"content": c3["system_prompt"]}
            assert sys2 == sys1 and sys3 == sys1, f"system message changed -> Prompt Cache busted!\n{sys1}\nvs\n{sys2}"
            assert "你是活泼可爱的助手小九" in json.dumps(sys2, ensure_ascii=False), sys2

            # 2) Turn 2 inherited full Turn 1 conversation history (exact prefix match!)
            assert c2["contexts"][: len(c1["contexts"])] == c1["contexts"], "Turn 2 prefix diverged from Turn 1!"
            c2_ctx_json = json.dumps(c2["contexts"], ensure_ascii=False)
            assert "帮我画一张戴眼镜的长门有希" in c2_ctx_json, c2_ctx_json
            assert "稍等一下" in c2_ctx_json, c2_ctx_json

            # 3) Turn 2 saw temporary COMPLETION_GUIDANCE
            c2_extra_texts = [getattr(p, "text", "") for p in c2["extra_user_content_parts"]]
            c2_all_turn_text = json.dumps(c2["contexts"], ensure_ascii=False) + "\n" + "\n".join(c2_extra_texts) + "\n" + str(c2["prompt"] or "")
            assert COMPLETION_GUIDANCE in c2_all_turn_text, f"guidance missing in Turn 2: {c2_all_turn_text}"

            # 4) Turn 3 sees clean persisted fact (seed=778899) and ZERO temporary guidance!
            c3_ctx_json = json.dumps(c3["contexts"], ensure_ascii=False)
            assert "seed=778899" in c3_ctx_json, c3_ctx_json
            assert COMPLETION_GUIDANCE not in c3_ctx_json, c3_ctx_json

            # 5) Delivered reply has internal IDs stripped and image sent once
            delivered_texts = [txt for _, items in sent_messages for kind, txt in items if kind == "text"]
            assert any("戴眼镜的长门有希画好了" in t for t in delivered_texts), delivered_texts
            assert all("C000001" not in t and "pid-live-430" not in t for t in delivered_texts), delivered_texts
            delivered_imgs = [p for _, items in sent_messages for kind, p in items if kind == "image"]
            assert len(delivered_imgs) == 1

            print("REAL ASTRBOT 4.30 SDK END-TO-END WAKEUP & CACHE TEST PASSED")
        finally:
            star_handlers_registry._handlers = orig_handlers
            native_session.Metric.upload = orig_metric
            await queue.close()
            await context.agent.close()


if __name__ == "__main__":
    asyncio.run(run())
