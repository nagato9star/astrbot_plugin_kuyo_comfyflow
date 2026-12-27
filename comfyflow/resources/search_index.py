"""Unified pure-Python multi-token, bilingual-alias, pinyin & fuzzy search index.

Covers all 6 ComfyUI discovery domains:
1. Models (checkpoints / diffusion_models / clip / vae)
2. LoRAs (including trusted_trigger_words, training_tag_hints, categories, tags, notes)
3. Embeddings
4. Nodes (object_info / single-node schemas with inferred node_role & output_node)
5. Workflows (local & server summaries)
6. Execution history (ComfyUI /history & local generation history)

Zero mandatory dependencies; gracefully uses ``pypinyin`` if installed.
"""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Any, Iterable

try:  # Optional CJK pinyin matching; degrades gracefully when absent.
    from pypinyin import Style as _PY_STYLE
    from pypinyin import lazy_pinyin as _lazy_pinyin
except ImportError:  # pragma: no cover - optional dependency
    _PY_STYLE = None
    _lazy_pinyin = None

_EXT_RE = re.compile(r"\.(?:safetensors|ckpt|pt|pth|sft|bin|gguf|json|yaml|yml)$", re.IGNORECASE)
_SPLIT_RE = re.compile(r"[/\\_\-.:\s,|;()\[\]{}]+")
_CAMEL_A = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_B = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_NON_ALNUM_RE = re.compile(r"[^\w\u4e00-\u9fff]+")

# Curated bilingual anime & ComfyUI alias lexicon (term -> canonical expansion tokens).
BILINGUAL_ALIASES: dict[str, tuple[str, ...]] = {
    # Art / rendering styles
    "赛璐璐": ("cel", "flat", "anime", "celshading"),
    "平涂": ("flat", "cel", "anime", "flatcolor"),
    "水彩": ("watercolor", "aquarelle", "wash"),
    "厚涂": ("impasto", "painterly", "oil", "semi_realistic"),
    "油画": ("oil", "painting", "painterly"),
    "线稿": ("lineart", "sketch", "monochrome", "ink"),
    "素描": ("sketch", "pencil", "monochrome"),
    "像素": ("pixel", "pixelart", "retro"),
    "写实": ("realistic", "photo", "photorealistic", "real"),
    "摄影": ("photo", "photography", "realistic"),
    "二次元": ("anime", "2d", "illustration"),
    "动漫": ("anime", "2d", "manga"),
    "漫画": ("manga", "comic", "monochrome"),
    "手绘": ("handdrawn", "sketch", "watercolor"),
    "国风": ("chinese", "guofeng", "ink", "hanfu"),
    "古风": ("chinese", "ancient", "hanfu", "traditional"),
    "胶片": ("film", "analog", "vintage", "grain"),
    "赛博朋克": ("cyberpunk", "neon", "scifi"),
    # Visual / lighting / detail / quality helpers
    "光影": ("lighting", "light", "shadow", "dramatic"),
    "打光": ("lighting", "light", "rimlight"),
    "逆光": ("backlighting", "backlight", "rimlight"),
    "细节": ("detail", "detailer", "enhancer", "intricate"),
    "增强": ("enhancer", "detail", "boost", "slider"),
    "质感": ("texture", "material", "detail"),
    "氛围": ("atmosphere", "mood", "lighting"),
    "柔光": ("soft", "glow", "bloom"),
    "景深": ("dof", "bokeh", "blur"),
    # LoRA categories
    "画风": ("style", "styles"),
    "风格": ("style", "styles"),
    "角色": ("character", "characters"),
    "人物": ("character", "characters"),
    "服装": ("outfit", "clothing", "costume"),
    "穿搭": ("outfit", "clothing", "fashion"),
    "服饰": ("outfit", "clothing", "costume"),
    "姿势": ("pose", "poses", "action"),
    "动作": ("pose", "action", "dynamic"),
    "背景": ("background", "scenery", "scene"),
    "场景": ("scene", "background", "environment"),
    "特效": ("effect", "effects", "vfx"),
    "概念": ("concept", "concepts"),
    "物体": ("object", "prop"),
    "道具": ("object", "prop", "item"),
    "表情": ("expression", "face"),
    "加速": ("turbo", "lcm", "lightning", "dmd", "hyper", "speed", "fast"),
    "步数": ("steps", "turbo", "lcm", "lightning"),
    # ComfyUI node / model roles
    "采样器": ("sampler", "ksampler"),
    "采样": ("sampler", "ksampler"),
    "放大": ("upscale", "upscaler", "esrgan", "hires"),
    "超分": ("upscale", "upscaler", "superres"),
    "高清修复": ("hires", "upscale", "refine"),
    "重绘": ("inpaint", "denoise", "img2img"),
    "局部重绘": ("inpaint", "mask", "denoise"),
    "扩图": ("outpaint", "pad", "inpaint"),
    "底模": ("checkpoint", "unet", "diffusion", "model"),
    "主模型": ("checkpoint", "unet", "diffusion", "model"),
    "大模型": ("checkpoint", "unet", "model"),
    "文本编码器": ("clip", "text", "encoder", "t5", "qwen"),
    "编码器": ("clip", "encoder", "vae"),
    "控制网": ("controlnet", "control"),
    "蒙版": ("mask", "inpaint"),
    "遮罩": ("mask", "inpaint"),
    "潜空间": ("latent", "emptylatent"),
    "提示词": ("prompt", "text", "encode", "conditioning"),
    "保存": ("save", "output"),
    "预览": ("preview", "image"),
    "加载": ("load", "loader"),
    "读取": ("load", "loader"),
    "解码": ("decode", "vae"),
    "缩放": ("scale", "resize", "resolution"),
    "画幅": ("size", "resolution", "aspect", "ratio"),
    "尺寸": ("size", "resolution", "width", "height"),
    # English shorthand aliases
    "cel": ("flat", "anime", "celshading"),
    "flat": ("cel", "anime"),
    "ckpt": ("checkpoint", "model"),
    "cn": ("controlnet",),
    "ti": ("embedding", "textualinversion"),
    "cfg": ("guidance", "sampler"),
}


def _norm_path(value: Any) -> str:
    return unicodedata.normalize("NFKC", str(value or "")).replace("\\", "/").strip()


def _path_stem(path: str) -> str:
    base = path.rsplit("/", 1)[-1]
    return _EXT_RE.sub("", base)


def _compact_key(text: str) -> str:
    cleaned = _EXT_RE.sub("", _norm_path(text).casefold())
    return _NON_ALNUM_RE.sub("", cleaned)


@lru_cache(maxsize=8192)
def _pinyin_tokens(text: str) -> tuple[str, ...]:
    if _lazy_pinyin is None or not text:
        return ()
    tokens: list[str] = []
    for match in _CJK_RUN_RE.finditer(text):
        run = match.group(0)
        try:
            syllables = [s.casefold() for s in _lazy_pinyin(run) if s]
            if syllables:
                tokens.extend(syllables)
                if len(syllables) > 1:
                    tokens.append("".join(syllables))
            if _PY_STYLE is not None:
                initials = [s.casefold() for s in _lazy_pinyin(run, style=_PY_STYLE.FIRST_LETTER) if s]
                if len(initials) >= 2:
                    tokens.append("".join(initials))
        except Exception:
            continue
    return tuple(dict.fromkeys(tokens))


@lru_cache(maxsize=8192)
def tokenize(text: str) -> tuple[str, ...]:
    """Normalize NFKC + split paths/delimiters/CamelCase + optional CJK pinyin."""
    raw = unicodedata.normalize("NFKC", str(text or "")).strip()
    if not raw:
        return ()
    tokens: list[str] = []
    for seg in _SPLIT_RE.split(raw):
        if not seg:
            continue
        seg_no_ext = _EXT_RE.sub("", seg) or seg
        lowered = seg_no_ext.casefold()
        if lowered:
            tokens.append(lowered)
        # Split CamelCase before casefolding (e.g. KSamplerAdvanced -> k, sampler, advanced, ksampler)
        camel = _CAMEL_B.sub(r"\1 \2", _CAMEL_A.sub(r"\1 \2", seg_no_ext))
        parts = [p.casefold() for p in camel.split() if p]
        if len(parts) > 1:
            tokens.extend(parts)
            # Pair a 1-letter prefix with the following word (e.g. K + Sampler -> ksampler)
            for idx in range(len(parts) - 1):
                if len(parts[idx]) == 1 and parts[idx].isalpha():
                    tokens.append(parts[idx] + parts[idx + 1])
        # Extract CJK runs & optional pinyin
        for run in _CJK_RUN_RE.findall(seg_no_ext):
            if run not in tokens:
                tokens.append(run)
            for py in _pinyin_tokens(run):
                tokens.append(py)
    return tuple(dict.fromkeys(t for t in tokens if t))


def expand_query_tokens(query: str) -> list[tuple[str, tuple[str, ...]]]:
    """Return query terms paired with their canonical + bilingual alias variants.

    Each returned item is ``(primary_token, (primary_token, *aliases))`` so multi-token
    AND matching can require every user concept to hit either directly or via alias.
    """
    raw = unicodedata.normalize("NFKC", str(query or "")).strip()
    if not raw:
        return []
    groups: list[tuple[str, tuple[str, ...]]] = []
    seen_primary: set[str] = set()
    for seg in _SPLIT_RE.split(raw):
        if not seg:
            continue
        seg_clean = _EXT_RE.sub("", seg) or seg
        lowered = seg_clean.casefold()
        # Check direct alias on whole segment first (handles CJK terms cleanly)
        if lowered in BILINGUAL_ALIASES:
            if lowered not in seen_primary:
                seen_primary.add(lowered)
                variants = (lowered, *BILINGUAL_ALIASES[lowered])
                groups.append((lowered, tuple(dict.fromkeys(variants))))
            continue
        # If segment contains mixed CJK with embedded aliases (e.g. "赛璐璐画风"), split known CJK aliases
        if _CJK_RUN_RE.search(seg_clean):
            matched_sub: list[str] = []
            remainder = lowered
            for alias_key in sorted(
                (k for k in BILINGUAL_ALIASES if _CJK_RUN_RE.search(k)),
                key=len,
                reverse=True,
            ):
                if alias_key in remainder:
                    matched_sub.append(alias_key)
                    remainder = remainder.replace(alias_key, " ")
            if matched_sub:
                for key in matched_sub:
                    if key not in seen_primary:
                        seen_primary.add(key)
                        groups.append((key, tuple(dict.fromkeys((key, *BILINGUAL_ALIASES[key])))))
                for leftover in tokenize(remainder):
                    if leftover not in seen_primary:
                        seen_primary.add(leftover)
                        aliases = BILINGUAL_ALIASES.get(leftover, ())
                        groups.append((leftover, tuple(dict.fromkeys((leftover, *aliases)))))
                continue
        # Default: treat segment (and CamelCase parts if multi-word) as query group
        camel = _CAMEL_B.sub(r"\1 \2", _CAMEL_A.sub(r"\1 \2", seg_clean))
        parts = [p.casefold() for p in camel.split() if p]
        if len(parts) > 1 and lowered != "".join(parts):
            iter_parts = parts
        else:
            iter_parts = [lowered]
        for tok in iter_parts:
            if not tok or tok in seen_primary:
                continue
            seen_primary.add(tok)
            aliases = BILINGUAL_ALIASES.get(tok, ())
            groups.append((tok, tuple(dict.fromkeys((tok, *aliases)))))
    return groups


def _fuzzy_token_score(q_tok: str, doc_tokens: Iterable[str]) -> float:
    """Return best fuzzy similarity >= 0.78 for tokens of length >= 4."""
    if len(q_tok) < 4:
        return 0.0
    best = 0.0
    q_len = len(q_tok)
    for d_tok in doc_tokens:
        d_len = len(d_tok)
        if d_len < 4 or abs(d_len - q_len) > max(3, q_len // 2):
            continue
        matcher = SequenceMatcher(None, q_tok, d_tok)
        if matcher.real_quick_ratio() < 0.78:
            continue
        if matcher.quick_ratio() < 0.78:
            continue
        ratio = matcher.ratio()
        if ratio > best:
            best = ratio
    return best if best >= 0.78 else 0.0


def _score_document(
    *,
    query: str,
    query_groups: list[tuple[str, tuple[str, ...]]],
    exact_names: tuple[str, ...],
    exact_fields: tuple[str, ...],
    weighted_fields: tuple[tuple[float, tuple[str, ...], str], ...],
    include_near: bool = True,
) -> tuple[float, str]:
    """Score a single document against a parsed query.

    Returns ``(score, match_kind)`` where ``score == 0.0`` means no match.
    Match kinds & score bands:
    - exact (100.0): exact full path / basename / stem / name
    - exact_field (90.0): exact trigger word / class_type / display_name
    - prefix (70.0..85.0): prefix or exact path-segment token match on primary name
    - token (45.0..69.0): multi-token AND weighted field match
    - partial (35.0..44.0): soft-OR partial multi-token match
    - near (20.0..34.0): fuzzy token fallback (>= 0.78 on tokens >= 4 chars)
    """
    raw_q = _norm_path(query).casefold()
    compact_q = _compact_key(query)
    if not raw_q or not query_groups:
        return 1.0, "list"

    # 1. Exact path / basename / stem / name match (100)
    for candidate in exact_names:
        if not candidate:
            continue
        c_norm = _norm_path(candidate).casefold()
        if c_norm == raw_q or c_norm.rsplit("/", 1)[-1] == raw_q:
            return 100.0, "exact"
        if compact_q and _compact_key(candidate) == compact_q:
            return 100.0, "exact"

    # 2. Exact trigger word / class_type / display_name match (90)
    for field_val in exact_fields:
        if not field_val:
            continue
        f_norm = unicodedata.normalize("NFKC", str(field_val)).strip().casefold()
        if f_norm == raw_q or (compact_q and _compact_key(f_norm) == compact_q):
            return 90.0, "exact_field"

    # 3. Direct substring / prefix on primary name (70..85)
    primary_tokens = weighted_fields[0][1] if weighted_fields else ()
    primary_raw = weighted_fields[0][2] if weighted_fields else ""
    if primary_raw:
        if primary_raw.startswith(raw_q) or primary_raw.rsplit("/", 1)[-1].startswith(raw_q):
            return 84.0, "prefix"
        if len(query_groups) == 1:
            q0 = query_groups[0][0]
            if q0 in primary_tokens:
                return 80.0, "prefix"
            if any(t.startswith(q0) for t in primary_tokens):
                return 74.0, "prefix"
            if raw_q in primary_raw or (compact_q and len(compact_q) >= 2 and compact_q in _compact_key(primary_raw)):
                return 71.0, "prefix"

    # 4. Multi-token AND / soft-OR weighted field scoring
    matched_groups = 0
    weighted_sum = 0.0
    max_possible = 0.0
    all_doc_tokens: list[str] = []
    for _, toks, _ in weighted_fields:
        all_doc_tokens.extend(toks)
    doc_token_set = set(all_doc_tokens)

    for primary_tok, variants in query_groups:
        best_group_weight = 0.0
        for weight, f_tokens, f_raw in weighted_fields:
            f_set = set(f_tokens)
            for idx, variant in enumerate(variants):
                alias_factor = 1.0 if idx == 0 else 0.92
                if variant in f_set:
                    best_group_weight = max(best_group_weight, weight * alias_factor)
                    break
                if len(variant) >= 2 and any(t.startswith(variant) for t in f_tokens):
                    best_group_weight = max(best_group_weight, weight * 0.85 * alias_factor)
                elif len(variant) >= 2 and variant in f_raw:
                    best_group_weight = max(best_group_weight, weight * 0.72 * alias_factor)
        max_possible += 3.0
        if best_group_weight > 0.0:
            matched_groups += 1
            weighted_sum += best_group_weight

    n_groups = len(query_groups)
    if matched_groups == n_groups and n_groups > 0:
        ratio = min(1.0, weighted_sum / max(1.0, max_possible))
        # Bonus when all tokens hit primary name specifically
        if primary_tokens and all(
            any(v in primary_tokens or any(t.startswith(v) for t in primary_tokens) for v in variants)
            for _, variants in query_groups
        ):
            return 70.0 + round(ratio * 12.0, 2), "prefix"
        return 45.0 + round(ratio * 24.0, 2), "token"

    if matched_groups > 0 and n_groups > 1:
        coverage = matched_groups / n_groups
        if coverage >= 0.5:
            ratio = min(1.0, weighted_sum / max(1.0, max_possible))
            return 35.0 + round((coverage * 0.6 + ratio * 0.4) * 9.0, 2), "partial"

    # 5. Fuzzy fallback on tokens >= 4 chars
    if include_near:
        fuzzy_hits = 0
        fuzzy_total = 0.0
        for primary_tok, variants in query_groups:
            sim = max((_fuzzy_token_score(v, doc_token_set) for v in variants), default=0.0)
            if sim >= 0.78:
                fuzzy_hits += 1
                fuzzy_total += sim
            elif len(primary_tok) >= 5 and primary_raw:
                base_key = _compact_key(primary_raw.rsplit("/", 1)[-1])
                q_key = _compact_key(primary_tok)
                if base_key and q_key:
                    m = SequenceMatcher(None, q_key, base_key)
                    if m.quick_ratio() >= 0.78 and m.ratio() >= 0.78:
                        fuzzy_hits += 1
                        fuzzy_total += m.ratio()
        if fuzzy_hits == n_groups and n_groups > 0:
            avg_sim = fuzzy_total / n_groups
            return 20.0 + round((avg_sim - 0.78) / 0.22 * 14.0, 2), "near"

    return 0.0, ""


def _paginate(
    scored_items: list[dict[str, Any]],
    *,
    limit: int,
    offset: int,
    hidden_unknown: list[str] | None = None,
) -> dict[str, Any]:
    safe_limit = max(1, min(100, int(limit or 5)))
    safe_offset = max(0, int(offset or 0))
    total = len(scored_items)
    page = scored_items[safe_offset : safe_offset + safe_limit]
    next_offset = safe_offset + safe_limit if safe_offset + safe_limit < total else None
    hidden = hidden_unknown or []
    return {
        "total": total,
        "shown": len(page),
        "offset": safe_offset,
        "next_offset": next_offset,
        "items": page,
        "hidden_unknown": {
            "count": len(hidden),
            "sample": hidden[:5],
        },
    }


def _extract_recommended_weight(info: dict[str, Any]) -> float | None:
    tips = info.get("usage_tips")
    if isinstance(tips, dict) and tips.get("strength") not in (None, ""):
        try:
            return float(tips["strength"])
        except (TypeError, ValueError):
            pass
    rec = info.get("recommended_weight") or info.get("weight")
    if rec not in (None, ""):
        try:
            return float(rec)
        except (TypeError, ValueError):
            pass
    return None


def infer_node_role(class_type: str, info: dict[str, Any] | None = None) -> str:
    """Infer a high-level ComfyUI node role for facet filtering & discovery."""
    info = info if isinstance(info, dict) else {}
    ct = str(class_type or "").casefold()
    cat = str(info.get("category") or "").casefold()
    outputs = {str(o).upper() for o in (info.get("output") or []) if isinstance(o, str)}

    if info.get("output_node") is True or any(k in ct for k in ("saveimage", "previewimage", "saveanimated", "videocombine")):
        return "save"
    if "lora" in ct or "lora" in cat:
        return "lora"
    if "controlnet" in ct or "controlnet" in cat or "CONTROL_NET" in outputs:
        return "control"
    if "upscale" in ct or "upscale" in cat or "UPSCALE_MODEL" in outputs:
        return "upscale"
    if "sampler" in ct or "sampling" in cat or "guider" in ct or "scheduler" in ct:
        return "sampler"
    if "mask" in ct or "mask" in cat or outputs == {"MASK"}:
        return "mask"
    if "conditioning" in cat or "encode" in ct or "prompt" in ct or "guidance" in ct or "CONDITIONING" in outputs:
        return "conditioning"
    if "latent" in ct or "latent" in cat or outputs == {"LATENT"}:
        return "latent"
    if "loader" in ct or "loaders" in cat or any(t in outputs for t in ("MODEL", "CLIP", "VAE")):
        return "loader"
    if "image" in ct or "image" in cat or "IMAGE" in outputs:
        return "image"
    return "utility"


def _normalize_model_record(
    raw: Any,
    *,
    kind: str,
    metadata: dict[str, dict] | None = None,
    rules: Any = None,
) -> dict[str, Any]:
    from .catalog import canonical_family, resource_family

    if isinstance(raw, str):
        name = raw
        info = dict((metadata or {}).get(name) or {})
        rec: dict[str, Any] = {"name": name}
    elif isinstance(raw, dict):
        name = str(raw.get("name") or raw.get("filename") or raw.get("path") or "").strip()
        info = {**((metadata or {}).get(name) or {}), **raw}
        rec = dict(raw)
        rec["name"] = name
    else:
        return {"name": ""}

    if not name:
        return {"name": ""}

    norm_path = _norm_path(name)
    folder = str(
        info.get("folder")
        or info.get("source_folder")
        or (norm_path.rsplit("/", 1)[0] if "/" in norm_path else "")
    ).strip()

    explicit_family = str(info.get("family") or info.get("model_family") or "").strip()
    if explicit_family:
        fam = canonical_family(explicit_family)
        fam_src = str(info.get("family_source") or info.get("family_src") or "元数据")
    else:
        fam, fam_src = resource_family(name, info, rules, kind)

    trusted = info.get("trusted_trigger_words")
    raw_triggers = list(info.get("trigger_words") or info.get("triggers") or [])
    if trusted is None:
        if info.get("source") in {"tag_frequency", "dataset"}:
            trusted_list: list[str] = []
        else:
            trusted_list = list(raw_triggers)
    else:
        trusted_list = list(trusted)
    hints_list = list(info.get("training_tag_hints") or [])
    if info.get("source") in {"tag_frequency", "dataset"}:
        for w in raw_triggers:
            if w not in hints_list and w not in trusted_list:
                hints_list.append(w)

    rec.update(
        {
            "name": name,
            "folder": folder,
            "family": fam or "unknown",
            "family_src": fam_src,
            "base_model": str(info.get("base_model") or info.get("baseModel") or "").strip(),
            "model_name": str(info.get("model_name") or info.get("title") or "").strip(),
            "categories": [str(c) for c in (info.get("categories") or []) if c],
            "tags": [str(t) for t in (info.get("tags") or []) if t],
            "trusted_trigger_words": [str(t) for t in trusted_list if t],
            "training_tag_hints": [str(t) for t in hints_list if t],
            "description": str(info.get("description") or "").strip(),
            "notes": str(info.get("notes") or "").strip(),
            "weight": _extract_recommended_weight(info),
        }
    )
    return rec


def search_models(
    items: Iterable[Any],
    query: str = "",
    *,
    model_family: str | None = None,
    folder: str | None = None,
    include_unknown: bool = False,
    rules: Any = None,
    metadata: dict[str, dict] | None = None,
    limit: int = 5,
    offset: int = 0,
) -> dict[str, Any]:
    """Search checkpoints / diffusion_models / CLIP / VAE with family & folder facets."""
    from .catalog import canonical_family

    target_family = canonical_family(model_family or "")
    target_folder = _norm_path(folder or "").casefold().strip("/")
    query_str = str(query or "").strip()
    query_groups = expand_query_tokens(query_str)

    records = [
        rec
        for raw in items
        if (rec := _normalize_model_record(raw, kind="model", metadata=metadata, rules=rules))["name"]
    ]
    # Deduplicate by normalized path preserving first occurrence
    seen_paths: set[str] = set()
    unique_records: list[dict[str, Any]] = []
    for rec in records:
        key = _norm_path(rec["name"]).casefold()
        if key not in seen_paths:
            seen_paths.add(key)
            unique_records.append(rec)

    scored: list[tuple[float, int, int, str, dict[str, Any]]] = []
    hidden_unknown: list[str] = []

    for rec in unique_records:
        name = rec["name"]
        rec_folder = _norm_path(rec.get("folder") or "").casefold().strip("/")
        if target_folder:
            norm_name = _norm_path(name).casefold()
            if rec_folder != target_folder and not norm_name.startswith(target_folder + "/") and target_folder not in rec_folder.split("/"):
                continue

        rec_fam = rec["family"]
        is_unknown = rec_fam in {"", "unknown"}

        # Score first so we can track hidden_unknown accurately
        exact_names = (name, _path_stem(_norm_path(name)))
        exact_fields = tuple(x for x in (rec["model_name"],) if x)
        weighted_fields = (
            (3.0, tokenize(name), _norm_path(name).casefold()),
            (2.5, tokenize(rec["model_name"]), rec["model_name"].casefold()),
            (2.0, tokenize(" ".join((rec["base_model"], rec["folder"], *rec["tags"]))), " ".join((rec["base_model"], rec["folder"], *rec["tags"])).casefold()),
            (1.0, tokenize(rec["description"]), rec["description"].casefold()),
        )
        score, match_kind = _score_document(
            query=query_str,
            query_groups=query_groups,
            exact_names=exact_names,
            exact_fields=exact_fields,
            weighted_fields=weighted_fields,
            include_near=True,
        )
        if score <= 0.0:
            continue

        # Family facet gating (exact filename/stem match stays visible even if unknown)
        if target_family == "unknown":
            if not is_unknown:
                continue
        elif target_family:
            if is_unknown:
                if not include_unknown and match_kind != "exact":
                    if match_kind != "near":
                        hidden_unknown.append(name)
                    continue
            elif rec_fam != target_family:
                continue
        else:
            if is_unknown and not include_unknown and match_kind != "exact":
                if query_str and match_kind != "near":
                    hidden_unknown.append(name)
                continue

        fam_bonus = 0 if (target_family and rec_fam == target_family) else 1
        stem_len = len(_path_stem(_norm_path(name)))
        item_out = {
            "name": name,
            "family": rec_fam,
            "family_src": rec["family_src"],
            "folder": rec["folder"],
            "base_model": rec["base_model"],
            "match": match_kind,
            "score": round(score, 2),
        }
        if rec["description"]:
            item_out["desc"] = rec["description"][:140]
        if rec.get("size_bytes") is not None:
            item_out["size_bytes"] = rec["size_bytes"]
        scored.append((-score, fam_bonus, stem_len, name.casefold(), item_out))

    scored.sort(key=lambda row: (row[0], row[1], row[2], row[3]))
    return _paginate([row[4] for row in scored], limit=limit, offset=offset, hidden_unknown=hidden_unknown)


def search_loras(
    items: Iterable[Any],
    query: str = "",
    *,
    model_family: str | None = None,
    category: str | None = None,
    has_triggers: bool | None = None,
    include_unknown: bool = False,
    rules: Any = None,
    metadata: dict[str, dict] | None = None,
    limit: int = 5,
    offset: int = 0,
) -> dict[str, Any]:
    """Search LoRAs across filename, triggers, training hints, categories, tags, description & notes."""
    from .catalog import canonical_family
    from .lora_metadata import LORA_CATEGORY_ALIASES

    target_family = canonical_family(model_family or "")
    target_cat_raw = str(category or "").strip().casefold()
    target_cat = ""
    if target_cat_raw:
        target_cat = target_cat_raw
        for cat_key, aliases in LORA_CATEGORY_ALIASES.items():
            if target_cat_raw == cat_key or any(target_cat_raw == a.casefold() for a in aliases):
                target_cat = cat_key
                break

    query_str = str(query or "").strip()
    query_groups = expand_query_tokens(query_str)

    records = [
        rec
        for raw in items
        if (rec := _normalize_model_record(raw, kind="lora", metadata=metadata, rules=rules))["name"]
    ]
    seen_paths: set[str] = set()
    unique_records: list[dict[str, Any]] = []
    for rec in records:
        key = _norm_path(rec["name"]).casefold()
        if key not in seen_paths:
            seen_paths.add(key)
            unique_records.append(rec)

    scored: list[tuple[float, int, int, int, str, dict[str, Any]]] = []
    hidden_unknown: list[str] = []

    for rec in unique_records:
        name = rec["name"]
        rec_cats = [c.casefold() for c in rec["categories"]]
        if target_cat and target_cat not in rec_cats:
            continue

        trusted = rec["trusted_trigger_words"]
        hints = rec["training_tag_hints"]
        if has_triggers is True and not trusted:
            continue
        if has_triggers is False and trusted:
            continue

        rec_fam = rec["family"]
        is_unknown = rec_fam in {"", "unknown"}

        triggers_blob = " ".join(trusted)
        hints_blob = " ".join(hints)
        cat_tags_blob = " ".join((*rec["categories"], *rec["tags"], rec["base_model"], rec["folder"]))
        desc_notes_blob = " ".join(x for x in (rec["description"], rec["notes"]) if x)

        exact_names = (name, _path_stem(_norm_path(name)))
        exact_fields = tuple(x for x in (rec["model_name"], *trusted) if x)
        weighted_fields = (
            (3.0, tokenize(name), _norm_path(name).casefold()),
            (2.5, tokenize(" ".join(x for x in (rec["model_name"], triggers_blob) if x)), " ".join(x for x in (rec["model_name"], triggers_blob) if x).casefold()),
            (2.0, tokenize(" ".join((cat_tags_blob, hints_blob))), " ".join((cat_tags_blob, hints_blob)).casefold()),
            (1.0, tokenize(desc_notes_blob), desc_notes_blob.casefold()),
        )

        score, match_kind = _score_document(
            query=query_str,
            query_groups=query_groups,
            exact_names=exact_names,
            exact_fields=exact_fields,
            weighted_fields=weighted_fields,
            include_near=True,
        )
        if score <= 0.0:
            continue

        if target_family == "unknown":
            if not is_unknown:
                continue
        elif target_family:
            if is_unknown:
                if not include_unknown and match_kind != "exact":
                    if match_kind != "near":
                        hidden_unknown.append(name)
                    continue
            elif rec_fam != target_family:
                continue
        else:
            if is_unknown and not include_unknown and match_kind != "exact":
                if query_str and match_kind != "near":
                    hidden_unknown.append(name)
                continue

        fam_bonus = 0 if (target_family and rec_fam == target_family) else 1
        trigger_bonus = 0 if trusted else 1
        stem_len = len(_path_stem(_norm_path(name)))
        item_out: dict[str, Any] = {
            "name": name,
            "family": rec_fam,
            "family_src": rec["family_src"],
            "folder": rec["folder"],
            "match": match_kind,
            "score": round(score, 2),
        }
        if rec["base_model"]:
            item_out["base_model"] = rec["base_model"]
        if rec["model_name"]:
            item_out["model_name"] = rec["model_name"]
        if rec["categories"]:
            item_out["cat"] = rec["categories"][:6]
        if rec["weight"] is not None:
            item_out["weight"] = rec["weight"]
        if trusted:
            item_out["triggers"] = trusted[:12]
        if hints:
            item_out["tag_hints"] = hints[:8]
        if rec["description"]:
            item_out["desc"] = rec["description"][:140]
        scored.append((-score, fam_bonus, trigger_bonus, stem_len, name.casefold(), item_out))

    scored.sort(key=lambda row: (row[0], row[1], row[2], row[3], row[4]))
    return _paginate([row[5] for row in scored], limit=limit, offset=offset, hidden_unknown=hidden_unknown)


def search_embeddings(
    items: Iterable[Any],
    query: str = "",
    *,
    limit: int = 10,
    offset: int = 0,
) -> dict[str, Any]:
    """Search textual inversion embeddings."""
    query_str = str(query or "").strip()
    query_groups = expand_query_tokens(query_str)

    seen: set[str] = set()
    scored: list[tuple[float, int, str, dict[str, Any]]] = []
    for raw in items:
        if isinstance(raw, str):
            name = raw.strip()
            desc = ""
        elif isinstance(raw, dict):
            name = str(raw.get("name") or raw.get("filename") or "").strip()
            desc = str(raw.get("description") or "").strip()
        else:
            continue
        if not name:
            continue
        key = _norm_path(name).casefold()
        if key in seen:
            continue
        seen.add(key)

        stem = _path_stem(_norm_path(name))
        usage = f"embedding:{stem}"
        score, match_kind = _score_document(
            query=query_str,
            query_groups=query_groups,
            exact_names=(name, stem),
            exact_fields=(usage,),
            weighted_fields=(
                (3.0, tokenize(name), _norm_path(name).casefold()),
                (1.5, tokenize(desc), desc.casefold()),
            ),
            include_near=True,
        )
        if score <= 0.0:
            continue
        out: dict[str, Any] = {
            "name": name,
            "token": usage,
            "match": match_kind,
            "score": round(score, 2),
        }
        if desc:
            out["desc"] = desc[:120]
        scored.append((-score, len(stem), name.casefold(), out))

    scored.sort(key=lambda row: (row[0], row[1], row[2]))
    return _paginate([row[3] for row in scored], limit=limit, offset=offset)


def search_nodes(
    object_info_or_nodes: dict[str, dict] | Iterable[dict[str, Any]],
    query: str = "",
    *,
    category: str | None = None,
    node_role: str | None = None,
    output_node: bool | None = None,
    include_deprecated: bool = False,
    limit: int = 5,
    offset: int = 0,
) -> dict[str, Any]:
    """Search ComfyUI node schemas (object_info dict or list of node dicts)."""
    query_str = str(query or "").strip()
    query_groups = expand_query_tokens(query_str)
    target_cat = str(category or "").strip().casefold()
    target_role = str(node_role or "").strip().casefold()

    entries: list[tuple[str, dict[str, Any]]] = []
    if isinstance(object_info_or_nodes, dict):
        for ct, info in object_info_or_nodes.items():
            if isinstance(info, dict):
                entries.append((str(ct), info))
    else:
        for item in object_info_or_nodes:
            if not isinstance(item, dict):
                continue
            ct = str(item.get("class_type") or item.get("name") or "").strip()
            if ct:
                entries.append((ct, item))

    scored: list[tuple[float, int, int, str, dict[str, Any]]] = []
    for ct, info in entries:
        is_deprecated = bool(info.get("deprecated"))
        if is_deprecated and not include_deprecated:
            continue
        is_output = bool(info.get("output_node"))
        if output_node is not None and is_output != output_node:
            continue

        cat = str(info.get("category") or "").strip()
        if target_cat and target_cat not in cat.casefold():
            continue

        role = str(info.get("node_role") or infer_node_role(ct, info)).casefold()
        if target_role and role != target_role:
            continue

        display_name = str(info.get("display_name") or "").strip()
        description = str(info.get("description") or "").strip()
        aliases = [str(a) for a in (info.get("search_aliases") or []) if a]
        outputs = [str(o) for o in (info.get("output") or []) if isinstance(o, str)]
        inputs_obj = info.get("input") if isinstance(info.get("input"), dict) else {}
        req_keys = list((inputs_obj.get("required") or {}).keys()) if isinstance(inputs_obj.get("required"), dict) else []
        opt_keys = list((inputs_obj.get("optional") or {}).keys()) if isinstance(inputs_obj.get("optional"), dict) else []
        types_blob = " ".join((*outputs, *req_keys, *opt_keys, role))
        alias_blob = " ".join((*aliases, display_name, cat))

        score, match_kind = _score_document(
            query=query_str,
            query_groups=query_groups,
            exact_names=(ct,),
            exact_fields=tuple(x for x in (ct, display_name, *aliases) if x),
            weighted_fields=(
                (3.0, tokenize(ct), ct.casefold()),
                (2.5, tokenize(alias_blob), alias_blob.casefold()),
                (2.0, tokenize(types_blob), types_blob.casefold()),
                (1.0, tokenize(description), description.casefold()),
            ),
            include_near=True,
        )
        if score <= 0.0:
            continue

        out: dict[str, Any] = {
            "class_type": ct,
            "display_name": display_name or ct,
            "category": cat,
            "node_role": role,
            "output_node": is_output,
            "outputs": outputs[:8],
            "required_inputs": req_keys[:12],
            "match": match_kind,
            "score": round(score, 2),
        }
        if description:
            out["desc"] = description[:140]
        if is_deprecated:
            out["deprecated"] = True
        if info.get("experimental"):
            out["experimental"] = True
        scored.append((-score, 1 if is_deprecated else 0, len(ct), ct.casefold(), out))

    scored.sort(key=lambda row: (row[0], row[1], row[2], row[3]))
    return _paginate([row[4] for row in scored], limit=limit, offset=offset)


def search_workflows(
    workflows: Iterable[dict[str, Any]],
    query: str = "",
    *,
    model_family: str | None = None,
    limit: int = 10,
    offset: int = 0,
) -> dict[str, Any]:
    """Search workflow summaries (local templates and/or ComfyUI /userdata workflows)."""
    from .catalog import canonical_family

    target_family = canonical_family(model_family or "")
    query_str = str(query or "").strip()
    query_groups = expand_query_tokens(query_str)

    scored: list[tuple[float, int, str, dict[str, Any]]] = []
    for wf in workflows:
        if not isinstance(wf, dict):
            continue
        name = str(wf.get("name") or wf.get("path") or "").strip()
        if not name:
            continue
        wf_fam = canonical_family(str(wf.get("family") or wf.get("model_family") or ""))
        if target_family and wf_fam != target_family:
            continue

        title = str(wf.get("title") or "").strip()
        desc = str(wf.get("description") or "").strip()
        slots_keys = list((wf.get("slots") or {}).keys()) if isinstance(wf.get("slots"), dict) else []
        defaults = wf.get("defaults") if isinstance(wf.get("defaults"), dict) else {}
        model_str = str(defaults.get("model") or wf.get("model") or "")
        meta_blob = " ".join(x for x in (title, wf_fam, model_str, *slots_keys) if x)

        score, match_kind = _score_document(
            query=query_str,
            query_groups=query_groups,
            exact_names=(name, _path_stem(_norm_path(name))),
            exact_fields=tuple(x for x in (title, wf_fam) if x),
            weighted_fields=(
                (3.0, tokenize(name), _norm_path(name).casefold()),
                (2.2, tokenize(meta_blob), meta_blob.casefold()),
                (1.2, tokenize(desc), desc.casefold()),
            ),
            include_near=True,
        )
        if score <= 0.0:
            continue

        out = {
            **wf,
            "name": name,
            "match": match_kind,
            "score": round(score, 2),
        }
        scored.append((-score, len(name), name.casefold(), out))

    scored.sort(key=lambda row: (row[0], row[1], row[2]))
    return _paginate([row[3] for row in scored], limit=limit, offset=offset)


def search_history(
    entries: Iterable[dict[str, Any]],
    query: str = "",
    *,
    status: str | None = None,
    model_family: str | None = None,
    limit: int = 10,
    offset: int = 0,
) -> dict[str, Any]:
    """Search ComfyUI / local execution history entries."""
    from .catalog import canonical_family

    target_status = str(status or "").strip().casefold()
    target_family = canonical_family(model_family or "")
    query_str = str(query or "").strip()
    query_groups = expand_query_tokens(query_str)

    scored: list[tuple[float, float, str, dict[str, Any]]] = []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        pid = str(entry.get("prompt_id") or entry.get("id") or "").strip()
        st = str(entry.get("status") or entry.get("state") or "").strip().casefold()
        if target_status and st != target_status:
            continue
        fam = canonical_family(str(entry.get("family") or entry.get("model_family") or ""))
        if target_family and fam != target_family:
            continue

        prompt_text = str(entry.get("prompt") or "")
        values = entry.get("values") if isinstance(entry.get("values"), dict) else {}
        model_name = str(values.get("model") or entry.get("model") or "")
        recipe_name = str(entry.get("recipe") or "")
        wf_name = str(entry.get("workflow") or "")
        images = entry.get("images") or ([entry["filename"]] if entry.get("filename") else [])
        images_blob = " ".join(str(x) for x in images if x)
        meta_blob = " ".join(x for x in (fam, recipe_name, wf_name, model_name, images_blob) if x)

        score, match_kind = _score_document(
            query=query_str,
            query_groups=query_groups,
            exact_names=tuple(x for x in (pid,) if x),
            exact_fields=tuple(x for x in (recipe_name, wf_name, *(str(x) for x in images if x)) if x),
            weighted_fields=(
                (3.0, tokenize(pid), pid.casefold()),
                (2.5, tokenize(meta_blob), meta_blob.casefold()),
                (1.8, tokenize(prompt_text), prompt_text.casefold()),
            ),
            include_near=True,
        )
        if score <= 0.0:
            continue

        # Sort newest first when scores tie (using number / saved_at / original order)
        recency = float(entry.get("number") or entry.get("saved_at") or entry.get("create_time") or -idx)
        out = {
            **entry,
            "match": match_kind,
            "score": round(score, 2),
        }
        scored.append((-score, -recency, pid.casefold(), out))

    scored.sort(key=lambda row: (row[0], row[1], row[2]))
    return _paginate([row[3] for row in scored], limit=limit, offset=offset)


def suggest_candidates(
    items: Iterable[Any],
    query: str,
    *,
    limit: int = 5,
    model_family: str | None = None,
    kind: str = "model",
    metadata: dict[str, dict] | None = None,
    rules: Any = None,
) -> list[str]:
    """Fast top-N candidate names for structured error recovery (NOT_FOUND / AMBIGUOUS / MISMATCH)."""
    q = str(query or "").strip()
    if not q:
        return []
    safe_limit = max(1, min(20, int(limit or 5)))
    if kind == "lora":
        res = search_loras(
            items,
            q,
            model_family=model_family,
            include_unknown=True,
            rules=rules,
            metadata=metadata,
            limit=safe_limit,
        )
        return [row["name"] for row in res["items"]]
    if kind == "node":
        if isinstance(items, dict):
            res = search_nodes(items, q, include_deprecated=True, limit=safe_limit)
            return [row["class_type"] for row in res["items"]]
        # Fallback for Iterable[str] of node class names
        node_dict = {str(x): {"display_name": str(x)} for x in items if x}
        res = search_nodes(node_dict, q, include_deprecated=True, limit=safe_limit)
        return [row["class_type"] for row in res["items"]]
    if kind == "plain":
        # Plain string option list (e.g. ComfyUI combo enum values / workflow names / recipe names)
        q_groups = expand_query_tokens(q)
        scored: list[tuple[float, int, str, str]] = []
        seen: set[str] = set()
        for raw in items:
            s = str(raw or "").strip()
            if not s:
                continue
            key = s.casefold()
            if key in seen:
                continue
            seen.add(key)
            sc, _ = _score_document(
                query=q,
                query_groups=q_groups,
                exact_names=(s, _path_stem(_norm_path(s))),
                exact_fields=(s,),
                weighted_fields=((3.0, tokenize(s), _norm_path(s).casefold()),),
                include_near=True,
            )
            if sc > 0.0:
                scored.append((-sc, len(s), key, s))
        scored.sort(key=lambda row: (row[0], row[1], row[2]))
        return [row[3] for row in scored[:safe_limit]]

    res = search_models(
        items,
        q,
        model_family=model_family,
        include_unknown=True,
        rules=rules,
        metadata=metadata,
        limit=safe_limit,
    )
    return [row["name"] for row in res["items"]]


class SearchIndex:
    """Facade exposing all 6 domain searches + candidate suggestion with consistent config."""

    def __init__(self, *, rules: Any = None) -> None:
        self.rules = rules

    def search_models(
        self,
        items: Iterable[Any],
        query: str = "",
        *,
        model_family: str | None = None,
        folder: str | None = None,
        include_unknown: bool = False,
        metadata: dict[str, dict] | None = None,
        limit: int = 5,
        offset: int = 0,
    ) -> dict[str, Any]:
        return search_models(
            items,
            query,
            model_family=model_family,
            folder=folder,
            include_unknown=include_unknown,
            rules=self.rules,
            metadata=metadata,
            limit=limit,
            offset=offset,
        )

    def search_loras(
        self,
        items: Iterable[Any],
        query: str = "",
        *,
        model_family: str | None = None,
        category: str | None = None,
        has_triggers: bool | None = None,
        include_unknown: bool = False,
        metadata: dict[str, dict] | None = None,
        limit: int = 5,
        offset: int = 0,
    ) -> dict[str, Any]:
        return search_loras(
            items,
            query,
            model_family=model_family,
            category=category,
            has_triggers=has_triggers,
            include_unknown=include_unknown,
            rules=self.rules,
            metadata=metadata,
            limit=limit,
            offset=offset,
        )

    def search_embeddings(
        self,
        items: Iterable[Any],
        query: str = "",
        *,
        limit: int = 10,
        offset: int = 0,
    ) -> dict[str, Any]:
        return search_embeddings(items, query, limit=limit, offset=offset)

    def search_nodes(
        self,
        object_info_or_nodes: dict[str, dict] | Iterable[dict[str, Any]],
        query: str = "",
        *,
        category: str | None = None,
        node_role: str | None = None,
        output_node: bool | None = None,
        include_deprecated: bool = False,
        limit: int = 5,
        offset: int = 0,
    ) -> dict[str, Any]:
        return search_nodes(
            object_info_or_nodes,
            query,
            category=category,
            node_role=node_role,
            output_node=output_node,
            include_deprecated=include_deprecated,
            limit=limit,
            offset=offset,
        )

    def search_workflows(
        self,
        workflows: Iterable[dict[str, Any]],
        query: str = "",
        *,
        model_family: str | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> dict[str, Any]:
        return search_workflows(workflows, query, model_family=model_family, limit=limit, offset=offset)

    def search_history(
        self,
        entries: Iterable[dict[str, Any]],
        query: str = "",
        *,
        status: str | None = None,
        model_family: str | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> dict[str, Any]:
        return search_history(
            entries,
            query,
            status=status,
            model_family=model_family,
            limit=limit,
            offset=offset,
        )

    def suggest_candidates(
        self,
        items: Iterable[Any],
        query: str,
        *,
        limit: int = 5,
        model_family: str | None = None,
        kind: str = "model",
        metadata: dict[str, dict] | None = None,
    ) -> list[str]:
        return suggest_candidates(
            items,
            query,
            limit=limit,
            model_family=model_family,
            kind=kind,
            metadata=metadata,
            rules=self.rules,
        )
