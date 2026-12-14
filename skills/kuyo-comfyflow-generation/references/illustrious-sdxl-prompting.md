# Illustrious / NoobAI / Pony / SDXL 二次元提示词与美学指南

适用：基于 CLIP 文本编码器的 Danbooru 标签系模型家族（`illustrious`、`noobai`、`pony`、`sdxl`）。

## 核心语法与 Anima 的关键差异

- **画师标签不加 `@` 前缀**：Illustrious / NoobAI / SDXL 原生识别 `artist:xxx` 或直接写画师名（如 `ciloranko`, `ask (askzy)`），**不要像 Anima 那样写 `@ciloranko`**（`@` 在 CLIP 中容易变成噪音 token）。
- **善用前 75 token 高权重区**：CLIP 按 75 token 分块，最核心的构图主体、角色身份、视角与主色调必须放在最前面；避免把无意义的冗长质量词堆在开头挤占主体注意力。
- **质量词按底模分支取舍**：
  - **Illustrious / NoobAI**：若工作流未预设 `quality` 槽位，可轻量前置 `masterpiece, best quality, newest, absurdres`；若工作流已预设质量节点，正文**禁止重复堆叠**。
  - **Pony 系**：保留 `score_9, score_8_up, score_7_up` 原样下划线写法，切勿把 `score_9` 拆成 `score 9`。
- **适度使用 CLIP 权重**：允许在关键特征被忽略时小幅使用 `(tag:1.15)` 或 `(tag:0.85)`，但严禁滥用超过 `1.3` 的强权重（易过曝、色彩炸裂或画面僵硬），也严禁输出 NovelAI 的 `{{...}}` / `1.2::...::` 语法。

## 六维美学排布顺序

推荐顺序：
`[质量/年代（若工作流未预设）] → [人数与角色身份] → [固有外貌锚点：发色/瞳色/饰品] → [服装材质与穿戴状态] → [核心动作/手姿/视线表情] → [景别与机位] → [前景/中景/远景空间层次] → [主光源方向与 2–3 色配色脚本]`

- **打破大头证件照**：优先使用 `cowboy shot`, `full body`, `from below`, `from above`, `dutch angle`, `looking back`, `over shoulder`, `dynamic pose`, `foreshortening`。
- **清晰光影配方**：使用具体方向性光影而非笼统词，例如：
  - 日落通透逆光：`golden hour, backlighting, warm rim light, lens flare, floating dust, cool blue shadows`
  - 室内窗光氛围：`soft window light, dappled sunlight, volumetric light, warm wooden interior, shallow depth of field`
  - 雨夜赛博冷暖对比：`night, rain, wet street reflections, neon cyan and magenta glow, umbrella, bokeh`
- **干净负向词**：保持克制，工作流已有负向槽位时仅补充场景增量排除词（如纯二次元防写实追加 `3d, realistic, photo`）。

## 示例对比

- **干瘪标签（避免）**：`1girl, black hair, school uniform, classroom, looking at viewer`
- **高审美导演版**：
  `1girl, solo, long black hair, wind-blown hair, amber eyes, white summer sailor shirt, dark pleated skirt, leaning on classroom windowsill, chin resting on palm, sidelong glance, soft wistful smile, cowboy shot, slightly from side, fluttering white curtains in foreground, warm late afternoon sunlight streaming through windows, long diagonal shadows across wooden desks, golden rim light on hair, floating dust motes, shallow depth of field, cel shading, clean lineart`
