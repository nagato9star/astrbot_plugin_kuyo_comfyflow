"""Standardized LLM tool response envelopes, error codes, budget trimming, and schema validation."""

from __future__ import annotations

import copy
import json
import re
from enum import Enum
from typing import Any


class ErrorCode(str, Enum):
    """Machine-readable error codes returned by Kuyo ComfyFlow LLM tools."""

    def __str__(self) -> str:
        return self.value

    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    MUTUALLY_EXCLUSIVE_ARGS = "MUTUALLY_EXCLUSIVE_ARGS"
    NOT_FOUND = "NOT_FOUND"
    AMBIGUOUS_MATCH = "AMBIGUOUS_MATCH"
    FAMILY_MISMATCH = "FAMILY_MISMATCH"
    SLOT_UNMAPPED = "SLOT_UNMAPPED"
    WORKFLOW_INVALID = "WORKFLOW_INVALID"
    SOURCE_IMAGE_MISSING = "SOURCE_IMAGE_MISSING"
    IMAGE_TOO_LARGE = "IMAGE_TOO_LARGE"
    COMFYUI_UNREACHABLE = "COMFYUI_UNREACHABLE"
    COMFYUI_TIMEOUT = "COMFYUI_TIMEOUT"
    SUBMIT_UNCERTAIN = "SUBMIT_UNCERTAIN"
    OOM_ERROR = "OOM_ERROR"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    WAKEUP_GUARD = "WAKEUP_GUARD"
    INTERNAL_ERROR = "INTERNAL_ERROR"


# Canonical field names that represent integer quantities across tools.
_EXPECTED_INTEGER_FIELDS = frozenset(
    {
        "limit",
        "offset",
        "page",
        "steps",
        "width",
        "height",
        "seed",
        "resolution",
        "sample_limit",
        "model_id",
        "model_version_id",
        "image_index",
        "tail",
        "max_items",
        "count",
    }
)

# Fields prioritized when shortening long text to fit a response budget.
_VERBOSE_STRING_FIELDS = frozenset(
    {
        "traceback",
        "description",
        "notes",
        "raw",
        "prompt",
        "negative",
        "negative_prompt",
        "details",
        "message",
        "summary",
        "usage_tips",
        "hint",
    }
)

_FORBIDDEN_SCHEMA_KEYWORDS = ("$ref", "oneOf", "allOf", "anyOf", "$defs", "definitions")
_TOOL_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")


def _dump_compact(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


def _strip_empty_optional(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


def _collect_string_paths(
    obj: Any, path: tuple[Any, ...] = ()
) -> list[tuple[int, int, tuple[Any, ...], str]]:
    """Collect (priority, -length, path, value) for all shrinkable strings."""
    found: list[tuple[int, int, tuple[Any, ...], str]] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in {"ok", "code", "kind", "state", "task_id", "prompt_id"}:
                continue
            if isinstance(value, str) and len(value) > 48:
                priority = 0 if key in _VERBOSE_STRING_FIELDS else 1
                found.append((priority, -len(value), (*path, key), value))
            elif isinstance(value, (dict, list)):
                found.extend(_collect_string_paths(value, (*path, key)))
    elif isinstance(obj, list):
        for idx, value in enumerate(obj):
            if isinstance(value, str) and len(value) > 48:
                found.append((1, -len(value), (*path, idx), value))
            elif isinstance(value, (dict, list)):
                found.extend(_collect_string_paths(value, (*path, idx)))
    return found


def _set_at_path(root: Any, path: tuple[Any, ...], new_value: Any) -> None:
    cur = root
    for step in path[:-1]:
        cur = cur[step]
    cur[path[-1]] = new_value


def _shrink_strings_to_budget(data: dict[str, Any], budget: int) -> str:
    """Iteratively shorten the longest string fields without corrupting JSON."""
    serialized = _dump_compact(data)
    if len(serialized) <= budget:
        return serialized

    data["truncated"] = True
    for _ in range(24):
        serialized = _dump_compact(data)
        overflow = len(serialized) - budget
        if overflow <= 0:
            return serialized

        candidates = _collect_string_paths(data)
        if not candidates:
            break
        candidates.sort()
        _, _, target_path, text = candidates[0]
        # Account for potential JSON escaping overhead (1.2x) plus ellipsis.
        min_keep = 32
        if len(text) <= min_keep:
            # Try next shrinkable string if the highest-priority one is already short.
            fallback = next((c for c in candidates if len(c[3]) > min_keep), None)
            if fallback is None:
                break
            _, _, target_path, text = fallback
        cut = max(overflow, len(text) // 3)
        keep = max(min_keep, len(text) - cut - 2)
        if keep >= len(text):
            break
        _set_at_path(data, target_path, text[:keep].rstrip() + "…")

    return _dump_compact(data)


def render_envelope(payload: dict[str, Any], *, budget: int = 3000) -> str:
    """Serialize payload as compact JSON while respecting a character budget.

    Never slices mid-JSON:
    - For list envelopes (`items` is a list), trims tail items cleanly and updates
      `shown`, `next_offset`, and `truncated=True`.
    - For detail/action/error envelopes (or if a list envelope still exceeds budget),
      cleanly truncates long text fields and sets `truncated=True`.
    """
    budget = max(256, int(budget))
    serialized = _dump_compact(payload)
    if len(serialized) <= budget:
        return serialized

    data = copy.deepcopy(payload)

    # 1) List envelope: binary-search the largest prefix of `items` that fits.
    if isinstance(data.get("items"), list) and data["items"]:
        orig_items = data["items"]
        base_offset = int(data.get("offset") or 0)
        total = int(
            data["total"]
            if data.get("total") is not None
            else (base_offset + len(orig_items))
        )

        def _fit_count(count: int) -> tuple[dict[str, Any], str]:
            trial = copy.deepcopy(data)
            trial["items"] = orig_items[:count]
            trial["shown"] = count
            trial["truncated"] = True
            next_off = base_offset + count
            if next_off < total:
                trial["next_offset"] = next_off
            else:
                trial.pop("next_offset", None)
            return trial, _dump_compact(trial)

        lo, hi = 0, len(orig_items)
        best_trial: dict[str, Any] | None = None
        best_text: str | None = None
        while lo <= hi:
            mid = (lo + hi) // 2
            trial, text = _fit_count(mid)
            if len(text) <= budget:
                best_trial, best_text = trial, text
                lo = mid + 1
            else:
                hi = mid - 1

        if best_trial is not None and best_text is not None:
            # If 0 items fit because the first single item is huge, keep 1 item and shrink its strings.
            if best_trial["shown"] == 0 and orig_items:
                one_trial, _ = _fit_count(1)
                shrunk = _shrink_strings_to_budget(one_trial, budget)
                if len(shrunk) <= budget:
                    return shrunk
            return best_text

        data, _ = _fit_count(1)

    # 2) Error envelope with large `candidates`: trim tail candidates first.
    err_obj = data.get("error")
    if isinstance(err_obj, dict) and isinstance(err_obj.get("candidates"), list):
        cands = err_obj["candidates"]
        while len(cands) > 1 and len(_dump_compact(data)) > budget:
            cands.pop()
            data["truncated"] = True
        if len(_dump_compact(data)) <= budget:
            return _dump_compact(data)

    # 3) Detail / action / remaining overflow: shorten long string fields cleanly.
    return _shrink_strings_to_budget(data, budget)


def ok_list(
    kind: str,
    items: list[Any],
    *,
    total: int | None = None,
    offset: int = 0,
    scope: dict[str, Any] | None = None,
    hidden_unknown: dict[str, Any] | None = None,
    hint: str | None = None,
    extra: dict[str, Any] | None = None,
    budget: int = 3000,
) -> str:
    """Build a compact paginated list response envelope."""
    safe_offset = max(0, int(offset or 0))
    shown = len(items)
    resolved_total = shown if total is None else max(int(total), safe_offset + shown)
    payload: dict[str, Any] = {
        "ok": True,
        "kind": str(kind),
        "total": resolved_total,
        "offset": safe_offset,
        "shown": shown,
        "items": list(items),
    }
    if safe_offset + shown < resolved_total:
        payload["next_offset"] = safe_offset + shown
    if scope:
        payload["scope"] = _strip_empty_optional(scope)
    if hidden_unknown:
        payload["hidden_unknown"] = _strip_empty_optional(hidden_unknown)
    if hint:
        payload["hint"] = str(hint)
    if extra:
        for key, value in extra.items():
            if value is not None and key not in {"ok", "kind", "items"}:
                payload[key] = value
    return render_envelope(payload, budget=budget)


def ok_item(
    kind: str,
    item: dict[str, Any],
    *,
    hint: str | None = None,
    extra: dict[str, Any] | None = None,
    budget: int = 6000,
) -> str:
    """Build a compact single-item detail response envelope."""
    payload: dict[str, Any] = {
        "ok": True,
        "kind": str(kind),
        "item": item,
    }
    if hint:
        payload["hint"] = str(hint)
    if extra:
        for key, value in extra.items():
            if value is not None and key not in {"ok", "kind", "item"}:
                payload[key] = value
    return render_envelope(payload, budget=budget)


def ok_action(
    state: str,
    *,
    resolved: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    internal: dict[str, Any] | None = None,
    next_steps: list[str] | None = None,
    budget: int = 3000,
) -> str:
    """Build a compact state-transition / action response envelope."""
    payload: dict[str, Any] = {
        "ok": True,
        "state": str(state),
    }
    if resolved:
        payload["resolved"] = _strip_empty_optional(resolved)
    if data:
        payload["data"] = _strip_empty_optional(data)
    if internal:
        payload["internal"] = _strip_empty_optional(internal)
    if next_steps:
        cleaned_steps = [str(step).strip() for step in next_steps if str(step).strip()]
        if cleaned_steps:
            payload["next_steps"] = cleaned_steps
    return render_envelope(payload, budget=budget)


def err(
    code: str | ErrorCode,
    message: str,
    *,
    candidates: list[Any] | None = None,
    recovery: list[str] | None = None,
    details: dict[str, Any] | None = None,
    budget: int = 3000,
) -> str:
    """Build a structured, actionable error envelope."""
    code_str = code.value if isinstance(code, ErrorCode) else str(code)
    error_obj: dict[str, Any] = {
        "code": code_str,
        "message": str(message),
    }
    if candidates:
        error_obj["candidates"] = list(candidates)
    if recovery:
        cleaned_recovery = [str(step).strip() for step in recovery if str(step).strip()]
        if cleaned_recovery:
            error_obj["recovery"] = cleaned_recovery
    if details:
        error_obj["details"] = _strip_empty_optional(details)
    return render_envelope({"ok": False, "error": error_obj}, budget=budget)


def _walk_schema(
    schema: Any,
    path: str,
    errors: list[str],
    *,
    prop_name: str = "",
    require_description: bool = False,
) -> None:
    if not isinstance(schema, dict):
        errors.append(f"{path}: schema must be a JSON object")
        return

    for forbidden in _FORBIDDEN_SCHEMA_KEYWORDS:
        if forbidden in schema:
            errors.append(f"{path}: unsupported cross-provider keyword '{forbidden}'")

    if require_description:
        desc = schema.get("description")
        if not isinstance(desc, str) or not desc.strip():
            errors.append(f"{path}: missing non-empty description")

    schema_type = schema.get("type")
    if isinstance(schema_type, list):
        errors.append(f"{path}: union type list {schema_type!r} is not portable across providers")

    if prop_name in _EXPECTED_INTEGER_FIELDS and schema_type == "number":
        errors.append(f"{path}: integer field '{prop_name}' should use type 'integer', not 'number'")

    if "enum" in schema:
        enum_vals = schema["enum"]
        if not isinstance(enum_vals, list) or not enum_vals:
            errors.append(f"{path}: enum must be a non-empty list")
        else:
            if any(not isinstance(v, str) for v in enum_vals):
                errors.append(f"{path}: all enum values must be strings for provider compatibility")
            if len(set(enum_vals)) != len(enum_vals):
                errors.append(f"{path}: enum contains duplicate values")

    if schema_type == "array":
        items = schema.get("items")
        if not isinstance(items, dict) or not items:
            errors.append(f"{path}: array schema must define an 'items' object")
        else:
            _walk_schema(items, f"{path}.items", errors, require_description=False)

    if schema_type == "object" or "properties" in schema:
        props = schema.get("properties")
        if props is not None:
            if not isinstance(props, dict):
                errors.append(f"{path}: 'properties' must be an object")
            else:
                for key, subschema in props.items():
                    _walk_schema(
                        subschema,
                        f"{path}.properties.{key}",
                        errors,
                        prop_name=key,
                        require_description=True,
                    )
                req = schema.get("required")
                if req is not None:
                    if not isinstance(req, list) or any(not isinstance(r, str) for r in req):
                        errors.append(f"{path}: 'required' must be a list of strings")
                    else:
                        for req_key in req:
                            if req_key not in props:
                                errors.append(f"{path}: required property '{req_key}' not in properties")


def validate_tool_schema(
    name: str, description: str, parameters: dict[str, Any]
) -> list[str]:
    """Validate an LLM tool definition for AstrBot Draft 2020-12 & multi-provider portability.

    Returns a list of validation error strings (empty list means valid).
    """
    errors: list[str] = []
    if not isinstance(name, str) or not _TOOL_NAME_RE.fullmatch(name):
        errors.append(f"name: invalid tool name {name!r}")
    if not isinstance(description, str) or not description.strip():
        errors.append("description: tool description must be non-empty for two-stage routing")
    if not isinstance(parameters, dict):
        errors.append("parameters: must be a JSON Schema object")
        return errors
    if parameters.get("type") != "object":
        errors.append("parameters.type: top-level tool schema must have type 'object'")
    if "properties" not in parameters or not isinstance(parameters.get("properties"), dict):
        errors.append("parameters.properties: top-level tool schema must define a properties dict")

    _walk_schema(parameters, "parameters", errors, require_description=False)

    # Also run jsonschema Draft 2020-12 meta-schema validation when available.
    try:
        from jsonschema import Draft202012Validator

        Draft202012Validator.check_schema(parameters)
    except ImportError:
        pass
    except Exception as exc:
        errors.append(f"parameters: Draft202012 schema error: {exc}")

    return errors
