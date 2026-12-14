# Flux / Chroma / HiDream 自然语言提示词与美学指南

适用：基于 T5 / LLM 编码器的自然语言 DiT 模型家族（`flux`、`chroma`、`hidream`、`zimage`）。

## 核心写作铁则

1. **纯流畅英文自然语言成段**：不要写碎片化的 Danbooru 逗号标签串，不要使用 `(tag:1.3)` 权重括号，也不要堆砌 `masterpiece, 8k, ultra detailed, best quality, photorealistic, sharp focus` 这类空词（在 Flux 中反而容易诱发“AI 塑料光滑感”和过度锐化）。
2. **负向提示词留空**：标准 Flux.1 Dev / Schnell 使用 `CFG = 1.0` 配合 `FluxGuidance`（通常 `2.5–3.5`），**负向提示词基本不起作用**；想排除某元素时，应在正向描述里正面写清替代状态（例如用“clean studio backdrop”替代负向写“no clutter”）。
3. **反塑料感与真实光学质感**：
   - 摄影写实题材：指定真实胶片或镜头语言（`shot on 35mm film`, `natural window light`, `subtle film grain`, `candid documentary framing`, `soft shadow roll-off`, `imperfect natural fabric weave`），避免 `hyperrealistic, unreal engine, octane render, glossy skin`。
   - 二次元 / 插画题材：开篇明确画风媒介与笔触（`2D cel-shaded anime illustration with crisp ink linework and luminous watercolor wash`），避免混入摄影镜头光圈与真实皮肤毛孔词。
4. **精准图内文字**：需要呈现的文字直接用英文双引号原样包裹（如 `a hand-painted wooden sign reading "OPEN LATE"`），注明字体风格、材质与位置。
5. **16 像素对齐画布**：Flux / DiT 潜空间推荐 16 倍数宽高（约 1.0–1.5 MP，如 `896x1152`、`1152x896`、`1024x1024`、`1344x768`）。

## 五段式自然语言结构

1. **媒介与影调定调**：画面是什么媒介/艺术流派、整体色彩情绪。
2. **主体与服装材质**：人物外貌、发丝动态、衣料纹理与褶皱贴合。
3. **动态姿势与视线焦点**：手在做什么、身体重心、眼神望向何处。
4. **景别机位与前中远景**：明确镜头视角与 1–3 件自然融入环境的前景/背景小物。
5. **动机光源与氛围**：光源方向、冷暖对比、材质反光与空气透视。

## 示例对比

- **干瘪直译（避免）**：`A girl drinking coffee in a cafe, masterpiece, 8k, ultra detailed, soft lighting.`
- **高审美导演版（插画向）**：
  `A luminous 2D anime illustration with fine ink linework and soft painterly shading, framed as a three-quarter medium shot from across a wooden cafe table. A young woman with shoulder-length chestnut hair tucked behind one ear and warm hazel eyes wears an oversized cream knit cardigan over a dark collared dress. She wraps both hands around a ceramic mug with faint steam rising, glancing sideways toward the rain-streaked glass window with a quiet, unhurried smile. Blurred coffee saucers sit in the soft foreground while shelves of books glow dimly behind her. Cool overcast blue daylight from the rainy street contrasts against a warm amber pendant lamp overhead, catching delicate highlights along her hair strands and knitted wool texture.`
