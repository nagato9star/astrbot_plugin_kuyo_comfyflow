"""区分用户可读的任务消息与仅用于管理的内部编号。"""

import re


_TASK_ID = re.compile(r"(?<![A-Za-z0-9_])C\d{6,}(?![A-Za-z0-9_])", re.IGNORECASE)
_EMPTY_PARENS_ID = re.compile(
    r"[（(]\s*(?:(?:任务|队列)?(?:编号|ID)|prompt_id|task_id)?\s*[:：#=]?\s*[）)]",
    re.IGNORECASE,
)
_DANGLING_LABEL_ID = re.compile(
    r"(?:任务|队列)?(?:编号|ID)\s*[:：#]\s*(?=[，。；\n]|$)",
    re.IGNORECASE,
)
_DANGLING_KV_ID = re.compile(r"(?:prompt_id|task_id)\s*=\s*(?=[，。；\n]|$)")
_SPACE_BEFORE_PUNCT = re.compile(r"[ \t]+([，。；])")
INTERNAL_ID_NOTICE = "编号仅为内部标记，不用向用户声明或复述。"


def _summary(value: str, limit: int) -> str:
    value = " ".join(value.split())
    return value if len(value) <= limit else value[:limit] + "…"


def _format_resolved_params(values: dict) -> str:
    """提炼关键生图元数据，便于模型在多轮对话中回答种子/尺寸/模型或复现微调。"""
    if not isinstance(values, dict) or not values:
        return ""
    bits: list[str] = []
    if values.get("model"):
        bits.append(f"model={_summary(str(values['model']), 48)}")
    loras = values.get("loras")
    if isinstance(loras, list) and loras:
        shown: list[str] = []
        for item in loras[:3]:
            if isinstance(item, dict) and item.get("name"):
                nm = str(item["name"]).replace("\\", "/").rsplit("/", 1)[-1]
                st = item.get("strength")
                shown.append(f"{nm}:{st}" if st is not None else nm)
        if shown:
            suffix = f" 等{len(loras)}个" if len(loras) > 3 else ""
            bits.append("lora=" + ",".join(shown) + suffix)
    w, h = values.get("width"), values.get("height")
    if w and h:
        bits.append(f"size={w}x{h}")
    if values.get("seed") not in (None, ""):
        bits.append(f"seed={values['seed']}")
    return " | ".join(bits)


def task_reference(job: dict, *, include_notice: bool = True) -> str:
    """为模型提供任务关联信息，不包含本地缓存路径。"""
    parts = [INTERNAL_ID_NOTICE] if include_notice else []
    if job.get("id"):
        parts.append(f"task_id={job['id']}")
    if job.get("prompt_id"):
        parts.append(f"prompt_id={job['prompt_id']}")
    if job.get("source_request"):
        parts.append("原请求：" + _summary(job["source_request"], 160))
    history = job.get("history") or {}
    for key, label in (("entry", "操作"), ("family", "模型家族"), ("recipe", "配方"),
                       ("workflow", "工作流")):
        if history.get(key):
            parts.append(f"{label}：{history[key]}")
    resolved_line = _format_resolved_params(history.get("values") or {})
    if resolved_line:
        parts.append("实际参数：" + resolved_line)
    if history.get("prompt") and history["prompt"] != job.get("source_request"):
        parts.append("生成指令：" + _summary(history["prompt"], 240))
    return "\n".join(parts)


def hide_task_ids(text: str, identifiers=()) -> str:
    """只清除插件任务号及已知后端编号，保留种子、数量和节点编号。"""
    text = text.replace(INTERNAL_ID_NOTICE, "")
    text = _TASK_ID.sub("", text)
    if identifiers:
        seen: set[str] = set()
        for identifier in identifiers:
            if not identifier or identifier in seen or identifier not in text:
                continue
            seen.add(identifier)
            text = re.sub(
                r"(?<![A-Za-z0-9_])" + re.escape(identifier) + r"(?![A-Za-z0-9_])",
                "",
                text,
            )
    text = _EMPTY_PARENS_ID.sub("", text)
    text = _DANGLING_LABEL_ID.sub("", text)
    text = _DANGLING_KV_ID.sub("", text)
    text = _SPACE_BEFORE_PUNCT.sub(r"\1", text)
    return text.strip()


def mark_task_reply(context, shared: dict, *, identifiers=()) -> None:
    """给本次工具调用所属事件标记编号策略，不改变其他会话的回复。"""
    event = getattr(getattr(context, "context", None), "event", None)
    if event is None or not hasattr(event, "set_extra"):
        return
    event.set_extra("comfyui_task_reply", True)
    queue = shared.get("generation_queue")
    raw_ids = list(identifiers)
    if queue is not None:
        raw_ids.extend(
            job.get("prompt_id", "")
            for job in queue.jobs.values()
            if job["umo"] == event.unified_msg_origin and job.get("prompt_id")
        )
    last_pid = (shared.get("last_prompt_ids") or {}).get(event.unified_msg_origin, "")
    if last_pid:
        raw_ids.append(last_pid)
    event.set_extra("comfyui_backend_ids", list(dict.fromkeys(x for x in raw_ids if x)))


def clean_task_result(event) -> None:
    """在进入其他发送前插件之前，清除任务回复中无须播报的编号。"""
    if not event.get_extra("comfyui_task_reply"):
        return
    from astrbot.api.message_components import Plain

    result = event.get_result()
    if result is None:
        return
    identifiers = event.get_extra("comfyui_backend_ids") or []
    reasoning = event.get_extra("_llm_reasoning_content")
    if reasoning:
        event.set_extra("_llm_reasoning_content", hide_task_ids(reasoning, identifiers))
    for component in result.chain:
        if isinstance(component, Plain):
            component.text = hide_task_ids(component.text, identifiers)
    result.chain[:] = [component for component in result.chain
                       if not isinstance(component, Plain) or component.text.strip()]
