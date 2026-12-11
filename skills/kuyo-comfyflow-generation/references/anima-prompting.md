# Anima 提示词写法与审美增强参考

适用：生图家族 `anima`（如 `prompt_style=danbooru` 的工作流）。家族配置、具体工作流槽位以及 [提示词组装与美学导演指南](anima/scenario/prompt-assembly.md) 优先；深层 SFW/NSFW 标签库见 [资料目录](anima/index.md)。

## 核心审美原则（避免干瘪标签与大头证件照）

- **Anima 专长是动漫插画、角色设计、二次元光影表现与叙事构图**。不要用 `photorealistic, 3d render, skin pores` 把它往三次元照片方向拉。
- **不要只给 3–5 个词交差**：虽然 Anima 训练过 tag dropout（不必强凑固定 48 个词），但对于简短需求，提示词必须同时交代清楚 **构图机位、动作重心与视线、服装材质状态、空间纵深（前景/中景/远景）以及明确的主次光影与色彩氛围**。
- **优先使用明确、可控的构图与光线词**：
  - **机位打破呆板**：除明确要求正面头像外，按画面需要选用 `cowboy shot`, `full body`, `wide shot`, `from below`, `from above`, `dutch angle`, `over shoulder`, `foreshortening`, `body leaning forward`, `looking back`。
  - **光影与氛围拉满质感**：在 Kuyo ComfyFlow 通用工作流中，**鼓励写入光影与氛围词**（如 `backlighting, rim light, dappled sunlight, dramatic shadows, warm indoor lighting, neon glow, volumetric lighting, lens flare, shallow depth of field, bokeh, wind-blown hair`），无需受早年私人脚本教程的“禁光令”束缚。

## 语法与排序

- 优先采用简洁英文小写的 Danbooru 风格标签（`score_*`、`@画师` 与特定 LoRA trigger 保持原样）。
- 推荐语义顺序（靠前权重更高）：
  `人数/安全元信息 → 角色与作品 → @画师（若不用独立 artist 槽位） → 发色瞳色外貌锚点 → 服饰/材质/穿戴状态 → 核心动作/交互/体位 → 表情与视线 → 景别与机位 → 场景前景与环境 → 光影色调与光学质感 → 末尾自然语言关系补充`
- **质量与版本区分**：
  - Base / 经典混合流工作流通常已内置 `masterpiece, best quality, score_9...` 质量节点，无需在正文盲目重复堆砌；
  - 若使用官方 Aesthetic 微调底模，注意很多实测建议省略 `score_*`，改用 `very aesthetic, highres` 或自然描述光影质感。
- **多人互动与复杂关系（关键）**：
  - 只堆两个角色名必然导致特征错乱。必须在每个角色名后紧跟简短外观短语（如 `character_a with pink hair and red eyes, character_b with black hair and blue eyes`）；
  - 涉及谁压着谁、谁抓着谁、多层构图遮挡或特定 NSFW 动作归属时，**务必在所有 tag 末尾追加 1–2 句简洁英文自然语言短句**写清主谓宾和空间位置。
- **文字提示**：Anima 对长文本渲染能力有限；如需画短标语或招牌，保持极简原文并用引号括起，避免承诺大段清晰排版。

## 示例对比

- **反面（呆板、无导演感）**：`1girl, silver hair, school uniform, cafe, looking at viewer`
- **正面（有构图、光影、交互与空气感）**：
  `1girl, solo, silver hair, wind-blown hair, twin braids, amber eyes, unbuttoned blazer, white dress shirt, plaid skirt, sitting by rain-streaked cafe window, chin resting on hand, stirring iced coffee, sidelong glance, gentle thoughtful expression, cowboy shot, slightly from above, foreground blurred porcelain cup, warm tungsten interior lamp contrasting with cool blue rainy street bokeh outside, rim light on hair, shallow depth of field, late afternoon light filtering through raindrops on the window glass`

## 风格、画师与工作流说明

- 画师标签以 `@` 开头，先通过 `comfyui_lookup(type="artist")` 核对规范词；找不到时不编造，改为具体笔触/媒介词或查询兼容的 Style LoRA。
- 原生 `@画师` 与 LoRA 触发词严格区分：选用任何 LoRA（含工作流内预设 LoRA）时，均需从查询结果或用户说明中取回准确 `trigger_words` 并保留原格式。
- 两段采样模板的第二段可能接加速 LoRA（如 Turbo）和独立低 CFG，不要默认两段共用同一风格分支或手动乱改固定加速节点。
- 更多参考：[官方 Anima 模型卡](https://huggingface.co/circlestone-labs/Anima)。
