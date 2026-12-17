"""工具和 HTTP 接口共用的输入转换。"""

from typing import Any


def as_bool(value: Any, default: bool = False) -> bool:
    """兼容模型把 JSON 布尔值作为字符串发送。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "y"}:
        return True
    if text in {"0", "false", "no", "off", "n", ""}:
        return False
    return default
