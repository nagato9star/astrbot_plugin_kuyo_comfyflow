# 这份手册讲什么

> 这文件是写给人看的，不是给 agent 的指令文件。包内刻意不使用 `AGENT.md` / `AGENTS.md` / `CLAUDE.md` 这类会被 harness 自动加载、进而影响对话风格的文件名——这套规则只在该技能被检索到时才生效，不该在你打开这个仓库时就接管语气。

一句话：**把「想画什么」变成一份能直接编译的提示词，并且能在出图后判断它错在哪一句。**

---

## 三十秒版

1. 读 `references/entry.md`，按「00 三问 → 01–08 八槽 → 09/10 两道闸」填完 → 得到一份 `draft.json`
2. `python scripts/preview.py draft.json --out layout.png` → 看人物有没有压中线
3. `python scripts/lint.py draft.json` → 十四道关，退出码 1 就是有 FAIL
4. 编译出图
5. 出图不对：`probe.py` 量数值 → `references/symptoms.md` 找症状 → 只改那一句

普通场景默认写**纯 caption**（`{"caption": "..."}`）；整份长度按 `references/word-budget.md` 三档（紧 450–550 / 标准 600–800 / 宽 850–1100），**单个 character 块** 200–320 词。不要一上来就 Layout。

---

## 这套东西押在哪几条上

| 信条 | 意思 |
|---|---|
| 关系 > 形容词 | 写「她比身后的墙亮一档」而不是「她站在柔和的光里」 |
| 数量 > 程度 | 写「暗部占一半」而不是「画面很暗」 |
| 画面事实 > 意图 | 写「鞋底平放在地上」而不是「她蹲着」 |
| 一图一主张 | 每件道具都要是那件事的证据 |
| 先写故事再挑瞬间 | 故事定了，图里该有什么自己会浮出来 |
| 规则是诊断工具 | 每条规则都有适用边界，边界写在它自己的段落里 |

**不写**：质量词、画师串、器材名、`full body`、厘米数、给设计文档看的元话语。

> 其中「质量词」这条是 **MOSS 专属**，不是普适真理。10958 条 NAI 图包里 v4.5 有 81.5% 都写 `best quality`——NAI 吃这套，MOSS 不吃。换个模型写稿时先确认它认不认，别把这条当全局铁律（见 `references/real-corpus.md`「三、3.1」）。

---

## 已知会犯的错（都记在案）

- 无端把人物画大 —— 先量，别猜（`probe.py` + `lint.py` 关 8）
- 用数值断言「画面里有没有某物」 —— **不许**，数值只能答「在哪 / 多大 / 多亮」（G53）
- 把规则当模板套 —— 每条规则都有适用边界
- 看到「没有」两个字就以为能压住模型 —— 否定句经常变成点名（G90/G96 补）

---

## 打包内容

```
SKILL.md                  入口（七维决策 + 反默认 + 模型翻译 + 十四道自检）
references/eye.md         动笔之前那五分钟：找不对劲的地方 / 感受翻成物理量 / 只偷一件 / 什么时候停
references/entry.md       从零起草（推荐入口，八槽 + 三问 + 两闸）
references/aesthetic.md   审美内核正文（为什么不好看 + 七维哲学层）
references/aesthetic/     附录 A–I 九篇（明度/构图/色彩/材质/瞬间/配方/翻译/风格提取/批评），按需加载
references/style-heads.md 12 个风格主头 + 6 层质感
references/genres.md 题材卡（识别特征 / 视觉骨架 / 写法要点 / 失败模式；一张卡一个题材，标证据等级）
references/reverse-engineer.md 反推流程（从参考图回到提示词：四条纪律 / 看画五问 / 先跑三个数 / 分层且默认出 Layout / 色号不是色名 / 七维翻译 / 三处锚 / 返图差值→改哪句 / 完整记录）
references/reverse-patterns.md 换角色与特殊构图（角色识别度分级 / 清理替换 / 九类配方，逐条标证据等级）
references/graphic-design.md 平面设计与海报版式（空间主旨 / 字体层级 / 色彩角色 / 统一结构油墨 / 反公式化五骨）
references/word-budget.md 字数预算
references/composition.md 景别 / 视角 / 构图
references/symptoms.md    症状 → 改哪句
references/moss-rules.md  MOSS 实测规则正文 + 索引 G1–G106
references/layout.md      Layout 草稿的六个顶层字段与 bbox 规则
references/casebook.md    G1–G98 实测证据（G99–G106 的判据在 moss-rules 对应条目里）
references/gap-audit.md   缺口台账
references/lexicon.md     7526 条中英词表（差一个词叫什么）+ 三条翻译纪律
references/real-corpus.md 10958 条真提示词的实测分布（tag 密度 / 画师数 / 质量词 / 参数基线）
references/scene-anatomy.md 64 条 NAI 串的切片分析（参考用；入口在 lexicon.md §八，SKILL 不索引）
references/decoupling.md                [P1] 先验解绑协议
references/action-and-motion.md         [P2] 大动态与格斗库
references/multi-character.md           [P3] 双人战术对峙
references/medium-and-optics.md         [P4] 介质成像与物理光学
references/battle-damage-and-couture.md [P5] 战损物理与机能装束
references/mixed-lighting-and-split-tones.md [P6] 混合光与双色温分裂
references/cinematic-geometries.md      [P7] 21:9宽银幕与极端机位
references/storyboard-and-continuity.md [P8] 分镜叙事与多格漫画
references/scenery-and-scale.md         [P9] 无人空景与静物尺度
references/moss-pages.md                MOSS 分格页版面引擎（页面 JSON / 七条铁律 / 角色卡 base+variants / scene-roll；重活在 moss-manga 技能）
scripts/crop.py           切块看图（九宫格 + 指定局部，放大到可辨认尺寸）
scripts/look.py           第二双眼睛（图 + 二十问发给视觉更强的模型，换回可核对答案）
scripts/probe.py          单张实测
scripts/design_scan.py    反推前测（与 probe 同口径的数值 + 色带 / 12×6 热力锚点 / 五等分明度；目标尺寸与 align_bboxes 同源）
scripts/lint.py           十四道关自检
scripts/align_bboxes.py   Layout 框对齐（算 16 倍数分辨率 / 铺网格读框 / 16px 吸附 + 背景到前景排序 + 主色采样 + 叠框）
scripts/verify.py         参考图 vs 出图：逐项对照 + 六类判据 + 三联色差热图
scripts/preview.py        布局预览
scripts/compile_prompt.py 编译成官方格式
scripts/translate.py      多引擎通用转译器（MOSS / NAI v5 / Anima / Krea 2）
scripts/render_krea2_html.py Krea 2 独立渲染器
scripts/lexicon.py        词表查询（需先跑 fetch_lexicon.py）
scripts/corpus.py         真提示词查询（需先跑 fetch_lexicon.py --packs）
scripts/fetch_lexicon.py  一次性下载法典数据（可选，不入库）
```

完整说明见 `README.md`；这份手册本身是 `references/handbook.md`。

---

## 以后要改它的时候（维护纪律）

这份包已经到「用它干活、踩到新坑才续写一条」的状态。真要动，守四条：

1. **`SKILL.md` 只做路由和第一原则**，不塞正文。判断标准：一段话如果读者只在写某类图时才看，它属于 `references/`；只有「每次都要先看到」的才留在入口。入口已经 239 行，再长就没人读得完，长到没人读完的入口等于没有入口。
2. **加东西之前先问能不能删**。v7 净减了三处（八大支柱表、六拍骨架索引、scene-anatomy 的骨架地位），每一处当初加进去时都觉得是在补缺口。补缺口的冲动，多半是把「我不知道该画什么」误诊成「我缺一条规则」。
3. **关 13 永远是 WARN，不许升 FAIL**。它只会匹配关键词，匹配不出质感；一旦硬拦，为了过关就只能往每条提示词里塞它认识的短语——脚本亲手把 Agent 逼成八股生成器。
4. **新规则要带证据等级**。`casebook.md` 的 G 编号是 MOSS 实测，`real-corpus.md` 是 10958 条社区统计，`eye.md` 是经验观察——三者不能混着说。写新条目时标明它属于哪一类，别把某一个模型的玄学讲成普适真理（「零质量词」只在 MOSS 成立就是活例子）。

5. **根目录不放会被人自动加载的文件名**。`AGENT.md`、`AGENTS.md`、`CLAUDE.md`、`.cursorrules` 这类名字，几乎每个 agent 框架都会在「打开这个目录」时整份注入；这个包是给别人装进 skills 目录用的，混进一份指令文件，等于让用户每次开项目就被迫换一种语气说话。要写给人看的说明，就放 `references/` 里、用普通文件名。这一条是本包自己的前车之鉴（v10 曾把维护手册命名为 `AGENT.md`，v10.1 移到这里）。

踩到新坑时的正确动作：在 `references/casebook.md` 末尾续一条，格式照现有条目——`### G99 一句话结论（NNN 号实测，YYYY-MM-DD）` 标题，正文写「怎么写的 / 出了什么 / 数值判据（soft·strong·p99·dark）/ 判死还是成立 / 族谱归并」，编号接着往下走。不要为此新建一篇 reference，也不要动 `SKILL.md`。

---

## 和另外两个包的关系

`prompt-craft` 是 `moss-replica`（MOSS 实测规则）与 `aesthetic-core`（审美方法）的**合并入口**。
两个源包还在，规则有更新时在源包里改，再同步过来；新任务一律从 `prompt-craft` 进，不必分别加载。
