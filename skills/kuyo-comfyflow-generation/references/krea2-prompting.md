# Krea 2 提示词与美学导演写法

适用：生图家族 `krea2` 或使用 Krea 2 权重的工作流。此家族以完整、连贯的自然语言画面描写为主，不套用 Danbooru 机械逗号词序。

## 写作方法与导演扩写准则

- **忠实锁 vs 导演扩写**：
  - 用户已经给出具体外观、服装、机位、场景与氛围时，忠实保留全部约束并理顺语序；
  - 用户只给了一句简短需求（如“画一个红背景前的蓝发女孩”“来张复古街头少女”）时，**不要只扔出一句干瘪短句**。应在保留用户核心意象的前提下，主动策划构图机位、光影明暗对比、人物微动态、眼神焦点、服装材质与环境空气感（注意不要擅自强行添加用户没要的新角色或跑偏剧情）。
- **六维结构（自然语言成段或流畅多句）**：
  1. **媒介与整体影调**：明确画风或摄影感（如电影剧照、35mm 胶片、精致厚涂数字插画、复古印刷），统一质感词，不堆互相矛盾的风格。
  2. **构图与镜头机位**：指定景别与视角（`three-quarter cowboy shot`, `low-angle view`, `over-the-shoulder`, `shallow depth of field`），避免千篇一律的平视证件照大头。
  3. **主体与微动作**：保留用户的年龄、身份、发色、服饰细节，写清手部动作、姿态重心与微表情（如衣角被风撩起、指尖轻搭帽檐、眼神若有所思望向画外）。
  4. **主光与色彩脚本**：写清光源方向、阴影深浅与冷暖对比（如左侧冷青霓虹与右侧暖琥珀侧逆光、夕阳穿过百叶窗的斜影），而不是笼统写“good lighting”。
  5. **空间纵深与环境材质**：点出前景虚化/中景互动/背景氛围（雨后湿润反光地面、微尘光柱、织物褶皱与金属玻璃反光）。
  6. **图内文字**：确实需要文字时用英文双引号原样保留大小写与拼写；无要求时不硬塞无关招牌或水印。
- **克制重复**：把词力花在具体的光学、材质和动作描写上，不要堆叠同义空词（`masterpiece, 8k, ultra detailed`）。
- **画幅匹配**：主动根据构图选用 `size` / `aspect_ratio`（如全身或竖向情绪照用 `portrait` / `3:4`，电影横景用 `landscape` / `16:9`）。

## 示例对比

- **干瘪直译（避免）**：`A blue-haired girl in front of a red background, cinematic.`
- **导演扩写**：`A cinematic digital illustration in a moody retro anime aesthetic, three-quarter cowboy shot from a slightly low angle. A young woman with wind-tousled cobalt-blue hair and sharp amber eyes stands in front of a deep crimson studio backdrop, wearing an oversized charcoal wool coat slipped slightly off one shoulder over a crisp white shirt. She turns her torso sideways and looks back over her shoulder with a calm, unreadable half-smile, one hand tucked loosely into her pocket while stray hair strands catch the light. Dramatic warm tungsten rim lighting carves out her silhouette from the left against rich cool shadows across the backdrop, with soft shallow depth of field and subtle painterly brushwork.`

## 来源

- Krea 官方仓库：[Prompting guidelines](https://github.com/krea-ai/krea-2/blob/main/docs/prompting.md) 与 [prompt expansion guidance](https://github.com/krea-ai/krea-2/blob/main/docs/expansion.txt)。
