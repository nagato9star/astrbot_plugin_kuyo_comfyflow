"""按模型家族与画面意图组装润色参考，缓存中不保留用户原文。"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

_DEFAULT_REFERENCES_DIR = (
    Path(__file__).resolve().parents[2] / "skills" / "kuyo-comfyflow-generation" / "references"
)
_GUIDE_LIMIT = 7200

_MULTI_SUBJECT_RE = re.compile(
    r"(?:[2-9](?:girls|boys)|two (?:people|girls|boys|characters)|couple|duo|group|multiple|1boy.*1girl|1girl.*1boy|"
    r"[三四五]人|对峙|双人|两人|两个人|二人|多人|合影|合照|姐妹|情侣|互动|牵手|拥抱|靠在一起|并肩|一起|他们|她们)",
    re.IGNORECASE,
)
_LAYOUT_RE = re.compile(
    r"(?:layout|bbox|poster|collage|multi[_ -]?panel|comic|4koma|grid|"
    r"海报|排版|分镜|四格|多格|拼图|封面|版式|分区|多区块|左右分屏|上下分屏)",
    re.IGNORECASE,
)
_TEXT_IN_IMAGE_RE = re.compile(
    r"(?:[\"“「『].{1,60}[\"”」』]|"
    r"文字|标题|标语|招牌|霓虹字|字幕|对话框|气泡|界面|菜单|(?<![a-z])ui(?![a-z])|logo|typography|sign reading|text reading|watermark)",
    re.IGNORECASE,
)
_NSFW_INTENT_RE = re.compile(
    r"(?:nsfw|r18|r-18|sex|nude|naked|hentai|explicit|ecchi|uncensored|topless|lingerie|bondage|"
    r"涩|色情|裸|全裸|私房|亲密|做爱|性交|乳|内衣|情趣|足交|口交|后入|骑乘|透肉|诱惑|工口|成人向|成年向)",
    re.IGNORECASE,
)
_LAYERED_SCENE_RE = re.compile(
    r"(?:分块|分层|前景|中景|远景|景深|复杂场景|街道|集市|室内外|窗外|镜中|倒影|layered|foreground|background)",
    re.IGNORECASE,
)


def _detect_guide_intents(idea: str = "", focus: str = "", aspect_hint: str = "") -> tuple[str, ...]:
    """根据当前画面请求识别需要按需加载的参考段落标签，避免把全部文档一次性塞入上下文。"""
    combined = f"{idea}\n{focus}\n{aspect_hint}".strip()
    if not combined:
        return ("core",)
    flags: list[str] = ["core"]
    if _MULTI_SUBJECT_RE.search(combined):
        flags.append("multi")
    if _LAYOUT_RE.search(combined):
        flags.append("layout")
    if _TEXT_IN_IMAGE_RE.search(combined):
        flags.append("text")
    if _NSFW_INTENT_RE.search(combined):
        flags.append("nsfw")
    if _LAYERED_SCENE_RE.search(combined) or "multi" in flags:
        flags.append("blocks")
    if len(idea.strip()) <= 45 and "nsfw" not in flags:
        flags.append("director")
    return tuple(flags)


def _extract_markdown_sections(path: Path, keep_headings: tuple[str, ...]) -> str:
    """按 ## / ### 标题精确抽取指定段落（支持二级章与三级小节混合按需读取）。"""
    if not path.is_file():
        return ""
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""
    if not keep_headings:
        return raw.strip()
    lines = raw.splitlines()
    out: list[str] = []
    capture_level = 0  # 0=未捕获，2=正在捕获 ## 整章，3=正在捕获 ### 小节
    for line in lines:
        if line.startswith("## ") and not line.startswith("### "):
            title = line[3:].strip()
            if any(title.startswith(prefix) for prefix in keep_headings):
                capture_level = 2
            else:
                capture_level = 0
        elif line.startswith("### "):
            title = line[4:].strip()
            if capture_level == 2:
                # 正在捕获所属 ## 整章，保留其下全部 ### 子节
                pass
            elif any(title.startswith(prefix) for prefix in keep_headings):
                capture_level = 3
            else:
                capture_level = 0
        if capture_level:
            out.append(line)
    return "\n".join(out).strip()


@lru_cache(maxsize=128)
def _family_sections(engine: str, base: Path, intents: tuple[str, ...]) -> str:
    intent_set = set(intents)
    chunks: list[str] = []
    if engine == "moss":
        # 常驻精简核心（~2.2k 字符）：三种形式 + 画师/角色处理 + 媒介统一 + 何时用单段短文
        quick_headings = ["三种输入形式"]
        if "text" in intent_set:
            quick_headings.append("图中文字")
        if "layout" in intent_set:
            quick_headings.append("原生 Layout JSON")
        quick = _extract_markdown_sections(base / "moss-image-prompting.md", tuple(quick_headings))
        if quick:
            chunks.append(quick)

        wf_headings = [
            "2) 画师词、角色名与版权词的正确处理",
            "3) 媒介统一与成套切换",
            "什么时候不要分块",
            "什么时候用 `<|概念|>...<|/概念|>` 闭合分块",
        ]
        if "layout" in intent_set or "text" in intent_set:
            wf_headings.append("5. 图内文字、原生 Layout 与多格图")
        if "nsfw" in intent_set:
            wf_headings.append("4. 成年向 / NSFW")
        wf_sections = _extract_markdown_sections(
            base / "moss" / "scenario" / "current-workflow.md",
            tuple(wf_headings),
        )
        if wf_sections:
            chunks.append(wf_sections)
    elif engine == "anima":
        # 常驻精简核心（~2.0k 字符）：核心审美原则 + 语法排序 + 示例对比
        quick = _extract_markdown_sections(
            base / "anima-prompting.md",
            ("核心审美原则", "语法与排序", "示例对比"),
        )
        if quick:
            chunks.append(quick)
        asm_headings: list[str] = []
        if "multi" in intent_set:
            asm_headings.append("混合写法与多人防串色规则")
        if "director" in intent_set:
            asm_headings.append("高频出片审美配方参考")
        if "nsfw" in intent_set:
            asm_headings.append("1. 先区分用户需求")
        if asm_headings:
            core = _extract_markdown_sections(
                base / "anima" / "scenario" / "prompt-assembly.md",
                tuple(asm_headings),
            )
            if core:
                chunks.append(core)
    elif engine in _SIMPLE_GUIDES:
        filename, headings = _SIMPLE_GUIDES[engine]
        chunks.append(_extract_markdown_sections(base / filename, headings))

    text = "\n\n".join(filter(None, chunks))
    if len(text) <= _GUIDE_LIMIT:
        return text
    suffix = "\n…(truncated)"
    cut = text[:_GUIDE_LIMIT - len(suffix)]
    nl = cut.rfind("\n")
    return (cut[:nl] if nl > _GUIDE_LIMIT // 2 else cut).rstrip() + suffix


_SIMPLE_GUIDES = {
    "sdxl_booru": ("illustrious-sdxl-prompting.md", ()),
    "flux": ("flux-prompting.md", ()),
    "natural_en": ("krea2-prompting.md", ("写作方法与导演扩写准则", "示例对比")),
    "natural_zh": ("qwen-image-2.1-prompting.md", ("文生图",)),
}

# 优先处理分格、文字、人数等容易改变画面含义的约束。
_TOPICS = {
    "panels": r"分镜|四格|多格|漫画格|分屏|storyboard|multi[- _]?panel|4koma|comic strip",
    "type": _TEXT_IN_IMAGE_RE.pattern + r"|海报|封面|排版|poster",
    "scale": r"无人(?:风景|场景|街道|空镜)|空景|空镜|巨物|尺度感|no humans|empty landscape|colossal",
    "cast": _MULTI_SUBJECT_RE.pattern,
    "motion": r"打斗|格斗|挥剑|冲刺|奔跑|跳跃|腾空|战斗|大动态|sprint|running|jumping|duel|combat",
    "optics": r"倒影|反射|镜中|镜面|玻璃|雨窗|水下|焦散|reflection|mirror|underwater|caustics",
    "light": r"冷暖|双色温|霓虹|逆光|混合光|neon|backlit|backlight|split lighting",
    "camera": r"超宽|广角|俯拍|仰拍|低机位|强透视|21:9|4:1|ultrawide|wide[- _]angle|low[- _]angle|foreshortening",
    "material": r"材质|战损|盔甲|金属|丝绸|褶皱|armor|metallic|silk|fabric",
}


@lru_cache(maxsize=8)
def _craft_sections(base: Path) -> dict[str, str]:
    raw = _extract_markdown_sections(base / "prompt-craft" / "guide.md", ())
    sections = {}
    for section in raw.split("\n## ")[1:]:
        key, _, body = section.partition("\n")
        if body.strip():
            sections[key.strip()] = body.strip()
    return sections


def build_prompt_guide(
    engine: str,
    references_dir: Path | None = None,
    *,
    idea: str = "",
    focus: str = "",
    aspect_hint: str = "",
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """返回实际注入的正文、家族意图和工坊小节。家族语法优先，工坊小节只整段追加。"""
    base = Path(references_dir) if references_dir is not None else _DEFAULT_REFERENCES_DIR
    intents = _detect_guide_intents(idea, focus, aspect_hint)
    family = _family_sections(engine, base, intents)
    cards = _craft_sections(base)
    # 明确的润色关注点优先，避免在复合场景中被其他主题挤掉。
    topics = ["core"]
    for hints in (focus, f"{idea}\n{aspect_hint}"):
        for key, pattern in _TOPICS.items():
            if key not in topics and re.search(pattern, hints, re.IGNORECASE):
                topics.append(key)

    text = family
    used = []
    for key in topics:
        if key not in cards:
            continue
        prefix = "\n" if used else "\n\n=== Prompt Craft ===\n"
        candidate = text + prefix + cards[key]
        if len(candidate) <= _GUIDE_LIMIT:
            text = candidate
            used.append(key)
        if len(used) == 4:  # 核心加最多三个专题
            break
    return text.strip(), intents if family else (), tuple(used)
