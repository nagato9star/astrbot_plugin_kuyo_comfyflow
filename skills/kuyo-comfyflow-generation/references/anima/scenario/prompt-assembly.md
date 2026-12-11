# Anima：提示词组装、美学导演与工具调用

适用场景：AstrBot 在日常聊天中通过 Kuyo ComfyFlow 的 `anima` 家族（如 `prompt_style=danbooru`）生成二次元角色、插画与成年向/NSFW 画面。

> **首先明确对上游原文档的两项覆盖**：
> `references/anima/chapters/` 保留了原作者（Mishir0）针对私人脚本环境的规则原文（含完整 SFW/NSFW 标签库）。在 Kuyo ComfyFlow 插件中，**以下两条规则以本文件为准，覆盖原章节旧禁令**：
> 1. **主动写光影与色调标签**：原章节曾要求“禁止光线/光影/色调标签（默认 LoRA 已内置）”，这**不适用于本插件通用工作流**。想出高级画面，**必须主动设计光源方向、轮廓光、冷暖对比与空气质感**（只保留二次元插画语境，不塞入 `photorealistic, 3d pores`）。
> 2. **取消默认强行直视镜头**：原章节要求“单人默认必加 `direct eye contact, facing viewer`”，这会导致大量图变成呆板证件照。除非需要正面诱惑、挑衅或互动，否则优先让视线服从动作与情绪（回眸、侧望、低头专注、仰视）。

---

## 1. 先区分用户需求：忠实执行 vs 美术导演扩写

- **用户给了具体画面设定**：忠实保留所有指定的角色、服装版本、姿势、动作、表情、体位、景别、画风与排除项，只补齐缺失的物理连贯细节（支撑关系、光线、环境纵深）。
- **禁止空洞画质词凑数（典型反面教材）**：
  - ❌ `femme soeur, 1girl, solo, beautiful face, detailed eyes, best quality, very aesthetic, highly detailed, sharp focus, soft lighting, elegant, refined, masterpiece`（除了触发词与 `1girl, solo` 全是空词，画面完全靠盲盒抽卡）。
  - ✅ 遇到简短想法或不确定如何组织二次元标签时，优先调用 `comfyui_reverse_prompt(mode="optimize", idea=..., model_family="anima", trigger_words=...)` 让提示词子代理结合二次元词库扩写，审阅确认符合用户意图与画风偏好后再提交。
- **用户只给了一句简短/开放创意**（如“画个夜里在天台吹风的少女”“来张好看的小刻”“整张涩一点的兔女郎”）：**禁止只写三五个标签或堆空洞质量词直接提交！** 先在内部（或通过提示词优化子代理）完成 6 维二次元导演构思，再组装提示词：
  1. **机位与景别**：避开默认正中 `upper body, straight-on`。按情绪主动选用 `cowboy shot`、`full body`、`wide shot`、`from below`（仰视气场/撩人）、`from above`（俯视压迫/脆弱）、`dutch angle`（动荡/张力）、`over shoulder`、`foreshortening`（前景透视伸手/伸足）、`body leaning forward`。
  2. **姿态与动态张力**：给身体重心、双手和发丝衣摆明确动态（如单手扶栏杆/撩发/提袜边/轻托酒杯，另一侧风吹长发 `wind-blown hair` 与裙摆飘动 `floating skirt`）。
  3. **视线与神态层次**：写具体眼神状态（`half-lidded eyes`、`sidelong glance`、`looking over shoulder`、`gentle smile`、`teasing smirk`、`flushed cheeks`），用情绪讲故事。
  4. **主次光源与冷暖对比**：写明主光源与反光面（例如 `golden hour, backlighting, warm rim light, lens flare` 配冷色暗部；或 `nighttime, neon cyan and magenta lighting, wet reflections`；或 `moonlight through window, chiaroscuro, warm candle glow`）。平光很难出好图。
  5. **空间层次与叙事道具**：营造“前景虚化遮挡 → 中景人物交互 → 远景纵深散景”（`shallow depth of field, bokeh`），搭配 1–3 个烘托剧情的环境小物（酒杯、雨伞、霓虹水洼、风中花瓣、散落衣物等）；除非用户明确要白底/设定图，否则不要偷懒写 `simple background` 或 `white background`。
  6. **构图画幅与资源策展**：按构图主动选 `size`（竖身姿/全身穿搭用 `portrait`，横景/双人互动用 `landscape`），并主动搭配贴合气氛的兼容 LoRA 或已核实的原生画师。

---

## 2. 工具选择与槽位分工

| 用户要做什么 | 入口与主动策略 |
|---|---|
| 自由选风格、换构图、配 LoRA/画师 | `comfyui_draw`，填实时 `model_family`、策划后的 `prompt`，按需配 `lora`/`artist`/`size` |
| 复用真正契合当前题材的保存方案 | 先 `comfyui_lookup(type="recipe")` 看用途；合适时用 `comfyui_recipe_draw` 并仍传完整高审美 `prompt`。**不要因为懒得选参数就永远硬套默认配方** |
| 修改现有图片或局部调整 | 使用已配置的 `comfyui_edit` 路由 |
| 查角色外观、画师名或兼容 LoRA | `comfyui_lookup`（角色名传用户原文，不自译；已知资源不用重复查） |
| 查进度、取消或取回图片 | `comfyui_job`（内部 task ID 不发到聊天里） |

### 字段落点

| 内容 | 插件处理与写法 |
|---|---|
| 主体、外貌、服装材质、动作互动、构图机位、场景纵深与光影氛围 | `prompt` |
| 已核实原生画师标签（如 `@artist`） | 工作流有画师槽位时填 `artist`（否则插件会自动并入正向末尾）；未知画师先查 `comfyui_lookup(type="artist")`，**绝不编造画师词** |
| 质量词 | 多数 Anima 工作流已内置 `quality`；仅在需要补充美学控制或确认模板未置入时通过 `quality` 或 `prompt` 开头微调（区分 Base 与 Aesthetic 权重是否适合 `score_*`） |
| 排除项 | 用 `negative`；例如阻止意外文字、模糊或 3D 写实混入（追加模式无法靠传空撤回模板固有负向） |
| 已选 LoRA 的已知触发词 | 填 `trigger_words` 原样写入（多人分块场景需绑在特定角色上时，直接写进对应角色片段）。内置于工作流的 LoRA 若未自动补词也应带上 |
| 可选风格 / 角色 / 细节 LoRA | `lora` 对象数组 `[{"name": "...", "strength": 0.7}]`，`lora=[]` 可关闭映射中的可选 LoRA；保留工作流固定加速 LoRA |

- **`comfyui_recipe_draw` 注意**：只暴露 `prompt`、`recipe`、`size`、`seed`。需要换底模、增减 LoRA 或换画师时切回 `comfyui_draw`，不要给配方工具编造字段。

---

## 3. 提示词结构与高审美组合参考

Anima 对词序敏感，**靠前权重更高**。推荐按以下骨架组织（单人插画通常 **18–32 个精选词条** + 必要的自然语言短句，宁精勿乱；简单头像可精简但仍须保留光影与镜头语言）：

```text
[人数与身份] → [角色与外貌] → [服饰材质与状态] → [动作/交互/手姿] → [表情与视线] → [景别/机位/构图] → [场景空间层次与道具] → [光影/色彩/光学质感] → [末尾英文自然语言短句（补充多人归属、空间关系或情绪叙事）]
```

### 高频出片审美配方参考（仅为结构示范，禁止机械复用固定光影套路，须按当前题材与情绪定制；简洁头像/白底立绘保持克制）

- **黄金时刻 / 电影逆光人像（通透空气感）**：
  `cowboy shot, slightly from below, golden hour, warm backlighting, rim light, glowing hair strands, dappled sunlight, lens flare, floating dust motes, shallow depth of field, warm-cool color contrast`
- **雨夜霓虹 / 赛博都市氛围（湿润反光张力）**：
  `wide cowboy shot, dutch angle, rainy night, wet pavement, puddle reflections, neon cyan and magenta glow, backlit silhouette, rain droplets, atmospheric mist, cinematic composition, dramatic shadows`
- **私密室内 / 窗光柔影或擦边氛围（质感与纯欲感）**：
  `from above / low angle, leaning forward, sheer fabric, skindentation, soft morning sunlight through sheer curtains, venetian blinds shadows, rim light on skin, warm indoor lighting with deep shadows, intimate atmosphere, shallow depth of field`
- **古风 / 东方写意或戏剧构图**：
  `wide shot, framed by foreground maple leaves, wind-blown flowing robes, mist, moonlight, lantern glow, ink wash atmosphere / painterly texture, dynamic composition`

### 混合写法与多人防串色规则

1. **Tag 主干 + 自然语言补关系**：用 Danbooru 英文小写逗号标签控制外貌、服饰、镜头与光影；当出现**多人谁对谁做什么、复杂空间遮挡、特殊姿势或画面剧情张力**时，在所有 tag 末尾补 1–2 句简洁英文自然语言短句明确主谓宾（例如 `she is leaning casually over the wooden bar counter while tilting a cocktail glass toward the viewer, warm amber bar lights glowing softly behind her`）。
2. **多人场景必须为每个角色紧随外观短语**：只写两个角色名极易串发色、串瞳色。应写为：`2girls, <角色A> with <发色+瞳色+特征>, <角色B> with <发色+瞳色+特征>, <共享场景/互动/镜头>, <末尾自然语言写清左右位置与谁对谁做了什么>`。
3. **跨槽位逻辑自洽与碰撞检查**：
   - 同角色同一镜头下不堆叠物理互斥状态（如 `close-up` + `full body`、`spread toes` + `toe scrunch`、`pov` + `full body`、`blindfold` + `looking at viewer`）。
   - 如果用户刻意要求复古混搭或纯色背景，尊重用户意图，不擅自改成常规场景。
   - **所有风格/内容均保留完整支持（含成年向 / NSFW）**：需要体位、服装改造、反应强度或特殊题材的详细规范标签，按需查阅 [资料目录](../index.md) 中的完整章节（§5 决策树、§8 服装改造、§9 体位与互动、§10 表情与身体反应、§11 镜头聚焦、§12 场景风险、§14 特殊主题）。

---

## 4. 风格与 LoRA 主动选型纪律

- **守住用户二次元底味，不乱换陌生画师**：用户未要求换画风时，省略 `artist` 保留工作流/配方自带的画师底味；需要换风格或特定角色时，优先用 `comfyui_lookup(type="lora", model_family=...)` 检索用户本机已安装的兼容 LoRA（遵守推荐权重并带上 `trigger_words`）。
- **原生画师与 LoRA 分开**：仅在用户点名画师或明确要求切换画风时，使用经 `comfyui_lookup(type="artist")` 查证过的原生 `@画师` 标签（叠加用 `artist_mode="append"`，替换用 `"replace"`），绝不编造未验证画师，也不要把写实摄影词（`3d, photorealistic, skin pores`）硬塞进 Anima。
- **提交前 5 秒内部核对（不发给用户）**：人数与角色外观是否绑定清楚？构图有没有落入呆板正面大头？主光与暗部色温是否交代清楚？LoRA 兼容性、推荐权重和 `trigger_words` 是否就位？`size` / `aspect_ratio` 是否契合构图？
- **出图之后**：排队后用符合当前人设的简短语气自然接话即可；不照读参数单或内部任务编号；没实际读取成图前，不虚构画得好不好。
