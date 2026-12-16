"""使用 AstrBot 主 Agent 处理已交付图片的后台完成事件。"""

from __future__ import annotations

import asyncio
import time
from dataclasses import fields

from astrbot.api import logger

from .notices import completion_event_text
from .receipts import hide_task_ids


def _agent_service_types():
    """AstrBot 4.30+ 原生 AgentService 公开类型；旧版 SDK 不存在时返回 None。"""
    try:
        from astrbot.api.agents import PlainInput, TurnStatus
        return PlainInput, TurnStatus
    except ImportError:
        try:
            from astrbot.core.agent.input import PlainInput
            from astrbot.core.agent.runtime import TurnStatus
            return PlainInput, TurnStatus
        except ImportError:
            return None


def has_agent_service(context) -> bool:
    """判断当前 AstrBot 是否支持 4.30+ 原生 context.agent.run_turn()。"""
    agent = getattr(context, "agent", None)
    return (
        agent is not None
        and callable(getattr(agent, "run_turn", None))
        and _agent_service_types() is not None
    )


async def wake_via_agent_service(
    context,
    *,
    job: dict,
    summary: str,
    backend_ids: list[str],
    source_event=None,
    timeout: float = 60.0,
) -> tuple[bool, str | None]:
    """通过 AstrBot 4.30+ 原生 AgentService.run_turn() 唤醒主 Agent。

    完整继承会话历史（ConversationV3）、人设、记忆、知识库与分段/TTS 投递管线，
    且不修改 tools/system_prompt 以保持主对话 Prompt Cache 前缀命中。
    返回 (是否已由 AgentService 接管处理, 失败/降级原因)。
    """
    types = _agent_service_types()
    agent = getattr(context, "agent", None)
    if types is None or agent is None or not callable(getattr(agent, "run_turn", None)):
        return False, None
    PlainInput, TurnStatus = types

    manager = context.conversation_manager
    cid = job.get("cid")
    if cid and await manager.get_curr_conversation_id(job["umo"]) != cid:
        logger.info(
            f"[ComfyUIDirect] 任务 {job['id']} 原生唤醒跳过：原对话已切换或不存在。"
        )
        return True, None
    if cid and await manager.get_conversation(job["umo"], cid) is None:
        logger.info(
            f"[ComfyUIDirect] 任务 {job['id']} 原生唤醒跳过：原对话已删除。"
        )
        return True, None

    clean_ids = list(dict.fromkeys(x for x in backend_ids if x))
    clean_summary = hide_task_ids(summary, clean_ids)
    # 持久化进 ConversationV3 的用户消息仅包含简洁任务事实；
    # 一次性行为指引由 on_llm_request hook 以 TextPart.mark_as_temp() 附加，避免污染历史。
    event_text = completion_event_text(clean_summary)

    valid_source = None
    if (
        source_event is not None
        and getattr(source_event, "unified_msg_origin", None) == job["umo"]
    ):
        valid_source = source_event

    metadata = {
        "comfyui_completion_task_id": job["id"],
        "comfyui_backend_ids": clean_ids,
        "comfyui_selected_provider": job.get("selected_provider") or "",
    }
    started = time.monotonic()
    logger.info(
        f"[ComfyUIDirect] 任务 {job['id']} 通过 AgentService.run_turn 唤醒主 Agent："
        f"会话={job['umo']} 对话={cid or '(current)'} 图片={job.get('images_sent', 0)} 张。"
    )
    try:
        run = await agent.run_turn(
            umo=job["umo"],
            input_message=[PlainInput(text=event_text)],
            send_to_user=True,
            source_event=valid_source,
            conversation_id=cid or None,
            metadata=metadata,
        )
    except Exception as error:
        detail = str(error) or type(error).__name__
        logger.warning(
            f"[ComfyUIDirect] 任务 {job['id']} AgentService.run_turn 提交失败，回退兼容路径: {detail}"
        )
        return False, detail

    try:
        result = await asyncio.wait_for(run.result(), timeout)
    except TimeoutError:
        logger.warning(
            f"[ComfyUIDirect] 任务 {job['id']} AgentService.run_turn 超时（{timeout:g}s），取消并改发兜底文案。"
        )
        try:
            await run.cancel()
        except Exception:
            pass
        return False, "TimeoutError"
    except asyncio.CancelledError:
        raise
    except Exception as error:
        detail = str(error) or type(error).__name__
        logger.warning(
            f"[ComfyUIDirect] 任务 {job['id']} AgentService.run_turn 执行异常，改发兜底文案: {detail}"
        )
        return False, detail

    elapsed = time.monotonic() - started
    status = getattr(result, "status", None)
    if status == TurnStatus.COMPLETED:
        reason = getattr(result, "reason", None)
        logger.info(
            f"[ComfyUIDirect] 任务 {job['id']} AgentService 唤醒完成："
            f"耗时={elapsed:.2f}s reason={reason or 'completed'}。"
        )
        return True, None
    if status == TurnStatus.FAILED:
        err_obj = getattr(result, "error", None)
        detail = getattr(err_obj, "message", None) or "Agent turn failed"
        logger.warning(
            f"[ComfyUIDirect] 任务 {job['id']} AgentService 唤醒执行失败（框架已向用户回报）：{detail}"
        )
        return True, detail
    detail = getattr(result, "reason", None) or str(status or "cancelled")
    logger.info(
        f"[ComfyUIDirect] 任务 {job['id']} AgentService 唤醒结束（状态={status}）：{detail}"
    )
    return True, detail


def native_api():
    """旧版 SDK 缺少主 Agent 构建接口时保留单次通知路径。"""
    try:
        from astrbot.core.astr_main_agent import MainAgentBuildConfig, build_main_agent
    except ImportError:
        return None
    return MainAgentBuildConfig, build_main_agent


async def wake_completion(context, event, request, provider_id: str):
    """返回是否支持原生唤醒及其响应，执行失败交由队列统一兜底。"""
    api = native_api()
    if api is None:
        return False, None

    from astrbot.api.provider import LLMResponse
    from astrbot.core.agent.tool import FunctionTool, ToolSet
    from astrbot.core.astr_agent_hooks import MainAgentHooks
    from astrbot.core.db.po import Conversation
    from astrbot.core.pipeline.context import call_event_hook
    from astrbot.core.star.star_handler import EventType

    from .hooks import finish_completion
    from .reply import prepare_completion_result, send_completion_reply

    class SendCompletionText(FunctionTool):
        async def call(self, run_context, messages: list):
            if event.get_extra("comfyui_completion_text_handled"):
                return "本次完成通知已经处理，无需再次发送。"
            if any(item.get("type") != "plain" for item in messages):
                return "图片已经由后台交付，本次通知仅支持文本。"
            text = "\n".join(item["text"] for item in messages).strip()
            if not text:
                return "请提供要发送的通知文本。"
            event.set_extra("comfyui_completion_text_handled", True)
            await send_completion_reply(
                context, event, LLMResponse(role="assistant", completion_text=text), from_llm=False
            )
            return "完成通知已处理，不要重复发送或再次生成图片。"

    began = False

    class CompletionHooks(MainAgentHooks):
        async def on_agent_begin(self, run_context):
            nonlocal began
            if began:
                return
            began = True
            await super().on_agent_begin(run_context)
            if event.is_stopped():
                runner.request_stop()

        async def on_agent_done(self, run_context, response):
            prepare_completion_result(event, response)
            await finish_completion(event, response, run_context=run_context)
            event.set_extra("comfyui_native_completion", True)

    config_type, build = api
    config = event.config
    settings = config.get("provider_settings") or {}
    runner_config = (config.get("agent_runner") or {}).get("config") or {}
    misc = runner_config.get("misc") or {}
    persona = runner_config.get("persona") or {}
    model = runner_config.get("model") or {}
    options = {
        "tool_call_timeout": misc.get("tool_call_timeout", 120),
        "streaming_response": False,
        "computer_use_runtime": "none",
        "add_cron_tools": False,
        "provider_settings": settings,
        "llm_safety_mode": persona.get("safety_mode", True),
        "safety_mode_strategy": persona.get("safety_mode_strategy", "system_prompt"),
        "timezone": config.get("timezone"),
        "fallback_provider_ids": model.get("fallback_provider_ids", []),
        "request_max_retries": model.get("request_max_retries", 5),
    }
    # 不同 SDK 版本的构建配置字段不同，只传当前版本支持的字段。
    supported = {field.name for field in fields(config_type)}
    build_config = config_type(**{key: value for key, value in options.items() if key in supported})
    if request.conversation is None:
        # 临时对话只供核心解析本会话人格，不创建或切换持久化对话。
        request.conversation = Conversation(
            platform_id=event.get_platform_id(), user_id=event.unified_msg_origin,
            cid="", history="[]", persona_id=None,
        )
    request.system_prompt = ""
    provider = context.get_provider_by_id(provider_id)
    if provider is None:
        raise RuntimeError(f"完成通知模型不可用：{provider_id}")
    result = await build(
        event=event, plugin_context=context, config=build_config,
        provider=provider, req=request, apply_reset=False,
    )
    if result is None:
        raise RuntimeError("无法构建完成通知主 Agent。")
    reset = result.reset_coro
    try:
        event.set_extra("provider_request", result.provider_request)
        if await call_event_hook(event, EventType.OnLLMRequestEvent, result.provider_request):
            return True, None
        # 仅允许向原会话发送一次文本，完成回调不开放生图、发图或缓存管理工具。
        result.provider_request.func_tool = ToolSet([SendCompletionText(
            name="send_message_to_user",
            description="向当前会话发送本次图片任务的完成通知文本。图片已交付，无需重复发送。",
            parameters={"type": "object", "properties": {"messages": {
                "type": "array", "items": {"type": "object", "properties": {
                    "type": {"type": "string", "enum": ["plain"]},
                    "text": {"type": "string"},
                }, "required": ["type", "text"]},
            }}, "required": ["messages"]},
        )])
        await reset
        reset = None
        runner = result.agent_runner
        selected = event.get_extra("selected_provider")
        if isinstance(selected, str) and selected and selected != provider_id:
            selected_provider = context.get_provider_by_id(selected)
            if selected_provider is None:
                raise RuntimeError(f"完成通知模型不可用：{selected}")
            runner.provider = selected_provider
        runner.agent_hooks = CompletionHooks()
        # 部分 SDK 直到 Provider 返回才检查停止信号，先让开始 hook 完成拦截。
        await runner.agent_hooks.on_agent_begin(runner.run_context)
        if event.is_stopped():
            return True, None
        async for _ in runner.step_until_done(3):
            if event.is_stopped():
                runner.request_stop()
        response = runner.get_final_llm_resp()
        if event.send_error:
            raise event.send_error
        state = getattr(runner, "state", getattr(runner, "_state", None))
        if getattr(state, "name", "") == "ERROR" or response is None or response.role != "assistant":
            raise RuntimeError("完成通知主 Agent 执行失败。")
        result_chain = event.get_result()
        if (not event.get_extra("comfyui_completion_text_handled") and not event.is_stopped()
                and result_chain is not None and not result_chain.get_plain_text().strip()):
            raise RuntimeError("完成通知主 Agent 未返回通知文本。")
        return True, response
    finally:
        if reset is not None:
            reset.close()
