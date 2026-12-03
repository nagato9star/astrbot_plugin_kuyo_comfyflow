"""角色和画师规范名匹配。"""

from unicodedata import normalize


def reference_name_key(value: str) -> str:
    """统一空格、下划线、大小写与括号写法，保留限定词。"""
    text = normalize("NFKC", str(value)).strip().casefold().lstrip("@")
    return "_".join(text.replace("\\(", "(").replace("\\)", ")").replace("_", " ").split())


def exact_reference(rows: list[dict], query: str, name: str, aliases: str) -> dict | None:
    """优先规范名，其次唯一别名；歧义时交回调用方。"""
    key = reference_name_key(query)
    if not key:
        return None
    records = [row for row in rows if isinstance(row, dict) and row.get(name)]
    canonical = [row for row in records if reference_name_key(row.get(name) or "") == key]
    if canonical:
        return canonical[0] if len(canonical) == 1 else None
    matched = [
        row for row in records
        if any(reference_name_key(alias) == key for alias in (row.get(aliases) or []))
    ]
    return matched[0] if len(matched) == 1 else None
