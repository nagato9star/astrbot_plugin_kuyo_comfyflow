# 反推特种构图配方库与角色替换

> 这里只放 `reverse-engineer.md` 装不下的两类东西：换角色时会变的东西、容易退化的特殊构图。
> 每条标证据等级：**【代码】**= 本包脚本会这么判、**【实测】**= 返图量过、**【外部】**= 来自外部目录或他人经验，本包未实测。

---

## 一、换角色与文本本地化

### 1. 角色识别度
写法用 Danbooru tag 格式 `<name> (<ip>)`，两个词之间不要漏括号——`lint.py` 的 `NAME_START` 只认「单词名」或「单词名 (ip)」，`hatsune miku,` 这种双词无括号写法不会被识别成角色名。

- 【外部】高识别度：《蔚蓝档案》主力学生（`hoshino`、`shiroko`、`hina`、`yuuka`、`noa`、`mika`、`aru`、`mutsuki`、`kayoko`、`momoi`、`midori`、`neru`、`aris`、`kazusa`、`rio`、`koyuki`、`wakamo`）。
- 【外部】中高识别度：《明日方舟》经典干员（`amiya`、`texas`、`lappland`、`exusiai`、`skadi`、`surtr`、`kal'tsit`、`ch'en`、`w`、`mostima`、`suzuran`、`specter`、`blaze`、`nian`、`dusk`、`ling`、`bagpipe`、`reed`）。
- 【外部】这份分级来自 [MOSS-Image Character Catalog](https://huggingface.co/spaces/hide1/MOSS-Image-Character-Catalog) 的收录情况，**不是本包的返图实测**。近期新角色的训练样本少，脸型和发色容易漂；发现还原不上去，就退回高识别度 IP，或者不写名字、改用具象描写（发色 + 瞳色 + 标志配饰）。
- 【实测】带名字的 character 会被放大 1.8–3.6 倍，并把整套角色先验（光环 / 画风 / 服装）一起拽进来。所以「必须长得像」和「位置尺寸对」经常互相打架——先确定要哪一头。

### 2. 清理与替换
1. 【代码】版权大词（`blue archive`、`arknights`）只写在 `character` 项的 caption 里。写进 `summary.caption` 或 `object` 框会被关 5 判为版权词污染，同时把全局画风带跑。
2. 【实测】光环只属于《蔚蓝档案》角色与《明日方舟》萨科塔（`exusiai`、`mostima`）；其余角色不写光环，也不写 `no halo` 这类否定句。
3. 【实测】参考图里的画师签名、平台水印（小红书角标）、人体辅助红线，反推时直接不写进任何框。
4. 【实测】换角色时一并替换招牌、衣领标、游戏 UI、海报卡司、涂鸦文字；不涉 IP 的功能文案（`REC`、`TIME`、`GET WELL SOON!`、`LOOK RIGHT`）保持原样。
5. 【实测】多角色同框且用户未指定具体人选时，避开双胞胎或发色与标志配饰高度雷同的组合（如 `momoi` + `midori` 易串脸串光环）；同发色但头饰与光环差异鲜明（如 `mika` + `koharu`）实测不会串。
6. 【实测】海报/平面设计类参考图除画师署名与平台水印外，四角微文案、条形码、徽章、星标等配角排版元素不擅自省略——它们决定版面密度与四角平衡；不同字号或不同位置的文字块须各自独立拆成 `text` 框，合并进同一框会导致大字被挤变形或丢字母。

---

## 二、七类特殊构图

### 配方 1：反重力 / 水平悬空（防「站地弯腰」退化）
【实测，单样本返图对照】只写 `floating horizontally`，模型会顺着重力先验把人画成站在地上弯腰。两条锁死：

1. **净空带**：角色 `bbox` 底边与地面 `bbox` 顶边之间留 ≥8% 画高的纯空隙——这是可量的，别靠形容词。
2. **解剖四事实**：躯干水平俯卧（`torso lies horizontal and prone, belly facing downward`）、小腿与鞋在身后 90° 弯曲悬空（`lower legs and shoes float horizontally in mid-air well above the ground`）、双臂垂直下垂（`both arms dangling straight down vertically perpendicular to her torso`）、受力点被拉成形（衬衫背面被拉成尖顶 `pulled taut upward into a sharp pointed conical tent peak`）。

### 配方 2：UI / 录像机 / 猫眼取景框套壳
【实测】适用手游育成界面、3D RPG 对话框、夜视 `REC` 录像机、门镜鱼眼走廊。`summary` 写清扫描线、暗角或界面高光质感；主画面按「道具/场景 → 角色」分层。HUD 文字拆框规则见 `reverse-engineer.md` §十（每处文字单独一个 `text` 框，合并会掉字），本文件不重复。

### 配方 3：多槽位群像矩阵
【实测】适用洗衣房 2×4 烘干机群像、双格对比、仰拍五人围圈、港风霓虹街。先跑 `align_bboxes.py grid` 逐格读边界，每个槽位独立成框；排序按「远景小框 → 前景大框」，避免近景被远景盖住。背景墙体字与招牌的层级处理见 `reverse-engineer.md` §3.1 第 5 步。

### 配方 4：实景照片 / 像素道具混二次元
【实测，单样本】适用实景走廊叠罗汉壁咚、电车吊环手办实拍、雪地像素道具雪天使。`summary` 里声明混合媒介（`mixed-media illustration pairing anime characters over a real photograph`），并把真实环境的光色、接触面投影、反光落到二次元人物身上——贴纸浮空感的来源不是画风差异，是投影和反光没跟上。

### 配方 5：水中仰浮 & 极限低机位广角
- 【实测】**水中仰浮**（睡莲 / 花海 / 泳池）：写 `overhead` 或 `looking straight down` 之后，**必须紧跟一句只有这个角度才看得见的画面事实**（头顶、双肩、被压缩的肢体都行），否则模型会退化成平视站姿。配 `horizon line above the top edge` 与焦散光斑、水波高光锚点。（`reverse-engineer.md` §十 也是这条：视角词本身不锁机位，证据句才锁；【代码】若跑 MOSS `lint.py`，字面 `directly overhead` / `looking straight down` 会触发关 3 拦截，改写 `steep sixty-degree high-angle looking down` 配证据句即可过关。）
- 【代码】**极限低机位广角**（高架桥倒立街舞 / 仰拍围圈）：`from below` 与 `foreshortening` / `wide angle distortion` 同写会被关 3 判互斥——不是玄学，脚本会拦。改用 `low-angle shot from ground level looking up`，再给具体近大远小落点（鞋底贴右上前景、支撑手压实地面）。

### 配方 6：倒挂 / 下腰 / 跨物非常规姿势（防镜像、拧脖子与光环飘位）
【实测，多组返图对照】倒挂树枝、轮式下腰桥等反重力/倒置动作没有唯一默认朝向，单写姿势名词（`draped upside-down`、`wheel-pose backbend`）容易出现正侧混拼、左右镜像、颈部强拧与光环错位。四条一并写清：

1. **视角、左右肢体与双手全清点**：明写观察角度（`strictly in side profile` 或 `from a three-quarter side angle`），把头手落点（左/右）、腿脚落点（左/右）、胸腹朝向（朝天/朝地）与支撑物斜向分别交代清楚；单手抓握、悬吊或坠落时必须同时交代另一只闲置手的落点（如屈肘贴胸前），只写单手会导致模型吞掉另一只手。
2. **视线不与解剖冲突**：大角度侧面或倒立姿势里不写 `smiling toward the camera` 这类强制看镜头指令——模型会为了凑正脸把脖子强拧 90°–180°。改为顺解剖自然下垂，并补重力线索（如 `head hanging naturally between her arms with hair falling straight down to the rock`）。
3. **倒立态头顶配件锚点反转**：直立先验会把光环画在人体或头部的「画面上方」；人一旦倒挂或下腰，上方变成腰腹底下。倒立姿势写光环时，显式锚到倒置头顶的外侧下方（`halo floating below the crown of her inverted head`）。
4. **多人平行动作逐个独立写死**：两人做同一动作（如双人下腰）时，第二人不用 `matching pose` 一笔带过，仍完整写出左右手脚落点，防止其中一人被模型镜像画反。


- **手部五指清点的景别边界**：① **近镜头/贴玻璃/大透视特写手部**必须写全五指张开（`all five distinct fingers spread wide open — thumb, index, middle, ring, and pinky clearly visible`）并说明掌心朝向，防吞手指；② **中远景小手（画面像素占比极小）**严禁逐根点名五指（强行硬塞会把小手撑爆成怪爪），改写 `natural relaxed hand` 与柔和侧视轮廓。

### 配方 7：强透视错位、跨格连续物体与共享道具（防脱节、镜像与重绘）
【实测，多组返图对照】

1. **跨分格线连续物体用单个跨格 `object` 框**：水柱、破次元肢体等穿过分格接缝的元素，用一条跨越上下/左右两格的独立 `object` bbox，并在 caption 写明起点与终点，实测可严丝合缝穿过分格线。
2. **强透视借位要锁「2D 画面重叠点 + 框搭边 + 左右站位」**：前景与远景借位（大嘴吞滑梯、火山烟柱点烟）时，两个目标的 bbox 在接触处要有实际搭边/重叠，caption 显式写清「左右站位」与「2D 平面上的接触点」（如 `tip touches the distant peak in 2D visual overlap`）；只写意境动词（`pretending to light off`）会导致远近脱节或左右镜像。
3. **双人共享或借位道具不在两个 `character` 框里重复写**：两人共用同一件道具（如保龄球错位合照）时，如果在两个角色框里各写一遍 `holding two red bowling balls`，模型会在两个框里各画一套（两球变四球）。拆成独立 `object` 框放在交界处，或只写进前景持物角色框，另一角色只写身位关系。

### 配方 8：实拍摄影级胶片光影与氛围还原（防退回锐利赛璐璐）
> **实测教训**：将写实摄影光影（柔焦光斑、逆光木屋、双色温暗房画室、暗黑扶梯天窗光）转为二次元角色时，若只写 `anime illustration + sparkles / volumetric beam`，模型会退回干净锐利的平涂赛璐璐，光斑变碎玻璃贴片、暗部发死、空间变空旷大厅。
- **柔焦光斑禁用锐利词**：绝不写 `sparkles / glints / flecks`；改用 `heavy Pro-Mist diffusion filter` + `soft-edged rounded out-of-focus dappled light spots with subtle red-cyan chromatic fringes` + `soft halation`，并将整体曝光压低 2 档（`sits two stops under in deep hazy shadow`）。
- **自然漫射斜光防舞台光柱**：宽广柔和的天窗/窗光改写 `broad soft misty wash of skylight with one delicate diagonal flare streak (no rigid striped spotlight beams)`，暗部用 `lifted smoky shadows` 还原胶片微灰黑电平；避开 `overexposed / blown out`（改用 `searing bright` / `glowing brightly in warm cream light` + `falls 3–4 stops into shadow`）。
- **朝向光源的侧颜锁死**：原图人物望向亮窗或光束时，必须显式锁定 `strict three-quarter / right side profile gazing toward the light (not looking at the camera)`，防止模型默认扭头看镜头破坏电影感。
- **狭小空间与角落微道具**：逼仄暗房/画室类场景必须写 `tight, cramped tent-like studio corner closely enclosed by ...` 防止自动扩成宽敞大厅；墙面小画纸、雕花柱、次要画架、玻璃罩小摆件等高密度氛围道具须拆独立 `object` 框补全。
- **景深分级明确落位**：按原图光学景深明确三选一——① 极浅大光圈前后景奶油虚化（`ultra-shallow f/1.4 depth of field`, `heavily out-of-focus foreground`）；② 贴地/贴水极低机位前景倒影虚化（`ground/puddle-level camera`, `smoothly out-of-focus wet foreground reflection`）；③ 28mm 广角中深景深通透（显式声明远景栏杆/路灯/建筑 `remain clearly defined without heavy background blur`）。
- **胶片颗粒前置与具体树叶叶型**：需要明显胶片颗粒时，将 `ISO 1600/3200 analog film grain` 提到 `summary` 开头覆盖全幅天空与暗部（写在句尾易被光滑渲染吞掉）；光斑如需铺满全幅须明确写 `scatter evenly across the entire frame from sky to foreground`；树叶拱门写具体叶型（如 `small lobed green maple leaves`），切忌笼统写 `broad leaves`（会被画成巨型热带芭蕉叶）。
- **换装/中远景/头顶遮挡下的角色特征保底**：角色脱掉原版制服换上强特征服饰（如全身雨衣、和服）且处于中远景或撑伞时，严禁只靠角色名和 `subtle halo`，必须显式写死其**核心头饰/发型锚点**（如猫耳耳机、发卡、双马尾）和**亮色发光光环**（有伞时明写 `held slightly higher so her glowing halo shines clearly beneath/through the canopy`）。
- **阴雨天胶片影调避坑**：复刻日系阴雨胶片切忌写 `bright pale`（会直接把画面洗白成惨白矢量图）；用 `muted slate-teal overcast` + `Fuji-Superia damp teal-green grading` 锁住湿润深沉的胶片中暗调，同时把不对称背景结构（如左矮网长椅 vs 右高防护网）分侧写清。

- **打破中心对称：锁死偏心消失点与左右非对称背景**：复刻街道、天桥、楼梯、高架桥下或慢门车轨时，仅偏移人物 bbox 远远不够，模型仍会把背景自动拉成死板的对称居中 V 字通道。必须显式写清**消失点落位**（如 `vanishing point at right third x=75%`）、**大斜角穿画方向**（如 `cutting sharply diagonally from upper-left to mid-right`）及**左右两侧截然不同的开合结构**（如 `left opens to rainy street & grey apartments, right enclosed by concrete pier & fence`）。

- **贴身伞具/前景墙体遮挡锁（防穿模与前后景错位）**：透明伞等贴身道具**不要拆成与 `character` 重叠的独立 `object` 框**（两框重叠会让模型混淆 Z-order，把头发、猫耳、光环穿模画在伞盖外面），应收进 `character` 描述并显式锁死遮挡层级（如 `translucent canopy arches cleanly over the top and back of her head while her face emerges unobstructed beneath the front rim, NO hair or ears clipping through the canopy; halo floats cleanly above the umbrella`）；同时在 `summary` 写清前景墙体/栏杆与人物的物理遮挡（如右侧楼梯实墙贴身切过手臂外缘、水平天桥护栏在腰肩后方把高架平台与下方斜切马路隔开）。
- **俯拍楼梯纯背影锁 & 棚顶下方机位锁**：写 `walking down away from the camera` 同时写 `holding a smartphone` 时，模型会为了展示手机和脸把人强行转回正面变成上楼，必须显式写死 `seen purely from behind (100 percent full back view, face completely hidden, back of head and backpack facing camera)`；车站/走廊棚顶必须在 `summary` 明确 `shot from underneath the shadowed corrugated roof canopy (camera strictly beneath the roof trusses)`，防止俯拍词把机位抬到屋顶上方变成无人机航拍。

- **骑行/载具纯背影双锁（防迎面翻正）**：画骑自行车/摩托背影时，只写角色 `seen purely from behind` 仍会被载具先验翻回正面（画出车头车筐迎面骑来），必须**同步锁死载具背面解剖**（`rear tire, rear fender, back of the saddle directly facing the camera; handlebars pointing away; NO front basket and NO face visible`）。
- **无字卡通壁画与强斜光保饱和**：写 `manga mural` 会诱发大量乱码日语大字，须改写 `wordless retro Japanese cartoon-character mural, every painted surface left blank of lettering`（把墙写成空白，比罗列 `NO text` 有效）；强斜光楔形光带避开 `blazing`，改用 `rich saturated warm golden sunlight (retaining full color saturation without washing out to white)`。

- **二次元角色「自动美颜补光先验」反制（高反差暗调必加）**：复刻重暗调/剪影/高反差胶片摄影时，即便 `summary` 写了 `deep shadow`，模型在画二次元角色框时仍会自动给角色打一层均匀正面补光，把整图洗成明快糖水插画。必须**双管齐下**：① `summary` 开头直接锁死欠曝档位与暗部占比（`Severely underexposed (-2.5 EV) high-contrast dark analog 35mm-film photograph, 70 percent crushed in deep dark shadows, NO bright anime fill-light, NO flat pastel lighting`）；② **`character` 框内必须显式剥夺角色正面补光**（如剪影写 `true pitch-black backlit silhouette, NO front fill-light, facial details and clothes swallowed in near-black shadow, ONLY a razor-thin warm rim edge`；半明半暗写 `NO front fill-light, back and half of face swallowed in deep shadow while ONLY the sunlit cheek/newspaper/sleeve catches harsh directional sunlight`）。

- **太阳雨高速快门星点雨珠 & 水雾抬升暗部（防硫磺绿偏色、也防压成冷灰纸片剪影）**：复刻逆光太阳雨切忌叠写 `olive + golden`（会发绿），也切忌用 `-2 EV + neutral charcoal + solid pitch-black` 过度矫枉（会把暖金杏色天空洗成阴天冷灰、把人物压成死黑二维剪纸）。正确写法是 `warm apricot-gold and dusty ochre-taupe rain mist` + 留出大面积暖金天空纵深 + `lifted hazy backlit dark-charcoal figure veiled in rain spray (NOT a flat pure-black paper cutout)`，并用 `1/1000s fast-shutter frozen into tens of thousands of dense sparkling pinpoint rain droplets and glowing spray` 锁住高速快门星点雨珠。

- **极端广角前景鞋面朝向锁 & 五点球面透视压小人物**：① 坐姿向镜头伸腿的 12mm 超广角场景，若不锁鞋面朝向会被大透视先验强制翻成「两只鞋底平贴镜头」并扯断小腿连接，必须显式写清双腿自然连接胯部与脚踝交叉关系，且写死 `TOPS, LACES, and SIDE PROFILES of her sneakers point diagonally forward, the toe boxes aimed away down the lane`；② 五点球面鱼眼建筑必须把中心人物压小到 `25 percent of image height`，并让外楼梯以 **45° 强烈对角弧线斜劈全幅（左上到右下）**、左下露出深渊感暗影街道，否则会退回普通 24mm 弧形阳台；③ 贴地 8mm 鱼眼狂奔必须显式区分**凸面（CONVEX dome，路面右下急坠）**与凹面（防画成碗状），且明确**抬脚鞋底（6倍大，写清鞋头朝上左、鞋跟连脚踝防左右脚拧反）与落地支撑脚（极小、细长腿拉远）的悬殊倍率差**。

- **纯 2D 扁平赛璐璐建筑插画防 3D 写实反光**：复刻青绿撞色/纯平涂建筑插画时，必须显式写死 `strict 2D flat graphic cel-shaded illustration with razor-fine black ink outlines and solid flat ungraded color fills (ZERO 3D metallic reflections, ZERO photorealistic gradients)`，否则模型会把铁轨和水泥墙渲染成 3D 光滑写实材质。
- **狭小容器「脸正立、腿倒折」与悬浮矩形色块留边锁**：① 酒杯/箱子内蜷缩绝不写 `curled upside-down`（会把人脸一起翻成倒立），必须拆分写死 `HEAD AND FACE RIGHT-SIDE-UP peering horizontally from the lower bowl while bent legs fold upward above her head`；② 海报居中悬浮色块必须显式写 `FLOATING rectangle leaving wide dark margins on ALL FOUR SIDES (top, bottom, left, right — NOT touching canvas edges)`，防被拉成顶天立地竖条。

- **极限大张力「Z 轴双框穿透」法则（实测爱丽丝巨炮完胜居中摆拍）**：仅靠堆砌形容词和角色居中看镜头绝不可能出顶级张力。真正拉爆张力的结构是：**① 拆一个占画面 45–50% 的前景贴脸 `object` 框（炮口/刺刀尖/炸飞石柱，距镜头 15cm 失焦+色散，是人物头的 6 倍大）**；**② 把 `character` 框压小推远到对角三分点（不看镜头摆拍，全身投入发力/俯冲/抵抗后坐力）**；**③ 物理环境正在被这一瞬间的能量撕裂崩塌（崩裂水泥沟、炸飞鸟居木梁、音爆气浪锥）**，叠加 `-2.5 EV` 重压暗部。

### 配方 9：高命中正样本黄金范式库（实测一次性封神模板）

> 九条正样本，按「一次就成」的实际结构分四组。每条标实测来源，括号里是退化的写法。

**A. 尺度与落地感**

1. **实拍美食混媒体「手办级全身」**【实测】拉远留出真实桌面/台面立足点；角色写 `palm-sized miniature full-body` + `seen from a steep high-angle overhead camera perspective` + 单手轻扶碗沿 + 脚下同向接触阴影（不然就是半身平视贴纸）。文字只留主标题 + 一行短句 + 极简菜名，堆小字必乱码。
2. **超现实建筑/书本迷宫防「平行队列化」**【实测】写 `endless labyrinth` 会塌成密不透风、整齐平行的书海，地面走廊被吃掉。改成有限数量 + 折角交错 + 可走走廊：`tight maze of 6 giant vertical open sketchbooks standing at staggered zig-zag angles separated by wide walkable crimson floor corridors`，并给硬壳封面一类对比色块。背景里要暗影巨物就别只写在 `summary` 末尾（会被吞成普通灰影），拆独立 `object` 框，写成 `flat smoky translucent side-profile ink silhouette, facing away into the distance, its outline dissolving at the edges` —— 侧影 + 半透 + 边缘消散，同时解决了「不像正脸怪兽」这件事。

**B. 介质与光学**

3. **打破第四面墙「透明介质贴镜头」**【实测】30cm 极近景把镜头当玻璃/屏幕/水面，用独立大 `object` 框专门写介质（肥皂泡拉丝、哈气水雾擦痕、荧光笔涂鸦、夜雨珠折射、泳池气泡焦散），配极简高饱和纯净底 + 微红指腹贴玻璃的接触细节。
4. **水洼倒置倒影 & 车窗反射**【实测】明确区分实景接触点与反射介质：倒置水洼底边只露真实双脚鞋袜，上方 85% 写 `rippled full-body reflection` + 同心涟漪 + 水面浮花；车窗倒影用独立 `object` 框写 `dusty glass pane clearly showing a soft translucent glass reflection of her tilted face`，配斜切暖光带与前景虚化座椅。

**C. 动态与解剖**

5. **纯血 8mm 鱼眼超大动态（飞踢/滑铲/高空俯冲）**【实测 3/3】别用糊烟乱墨遮人体，改清透高反差晴空/夕阳 + 强烈凸面弯曲的摩天楼衬出干净剪影；不用会吞机位的 `full body`，改 `from boots to head cleanly visible`；锁单一前景肢体（6:1 鞋底、5:1 擦火花滑铲巨鞋、5:1 五指张开前景探空手）+ 一条完整连贯的动力学曲线。
6. **21:9 极低仰拍手持长兵器**【实测】太刀不要拆独立 `object` 框（会刀柄悬空、手刀断层、刀尖变平头铁板），刀柄/护手/刀身合在 `character` 框内连贯写；后腿会与斜刺的刀身粘，用正向的短袖/紧袖上衣（**写 `NO bulky cloak` 反而召出披风**），显式写 `arms separated wide apart`（一手前握刀柄、一手远后拉握刀鞘），双腿与刀身之间留出清晰空隙。
7. **大动态多角色空战防「全员转头合照」**【实测】中景/前景队友写成 `we see only the back of her head and the nape` + `her body turned away toward the distant boss`——用「看见什么」代替「没看镜头」。主角锁 `head turned to her own right along the aim line`，并单手举轻武器（双臂端大枪会拧成麻花）。背景有巨龙这类非哺乳类巨兽时，狼耳/猫耳主角的毛发先验会把巨龙污染成毛茸茸大狼头，改无毛耳角色或明写 `reptilian scaled dragon`。纯白底高调单色魔法爆发要张力，可直接用 20° 荷兰角仰拍 + 前景掠镜失焦巨大发光锁链 + 龙口龙息雷电 + 双杖端旋转符文阵与超大十字星芒。

**D. 一致性与版式**

8. **多格高连贯性叙事漫画**【实测】`summary` 里钉死每格共享的空间锚点（统一墙面材质、固定位置灯具、中央道具台）；每格楼层号/关键数字（`01/02/03`、`67` 蜡烛）各自独立 `text` 框；多角色发色与剪影零撞脸；夸张颜艺写眼瞳形状、排线阴影与口型解剖，不写情绪词。
9. **动态漫画跨镜一致性（防招牌/发型/摊位跳变）**【实测】单张文生图拼多镜头时，泛写 `food stall` 或 `bob-haired` 会让招牌每镜改字（炒粉→麻辣面条→串串摊）、发型在短发与长马尾之间横跳、围裙忽隐忽现。三件事：① 角色卡把可变项写成不可变事实——`hair cut square at the jaw, ending exactly at the chin line` + `always the same black waist apron tied at the back`；② 每镜复用同一张场景锚点卡（锁死唯一摊招文字）；③ 优先用 2×2 / 3×2 同页多格一次生成再切，或以首张定妆图垫图。

> **否定句的边界**：上面第 6、7 条故意把「不要写 X」写出来，因为**写 X 会招来 X**（`casebook.md` G27：否定句管得住措辞、管不住物理；G90、G59 同向）。要排除一样东西只有两条路——改结构（换词、换朝向、换位置、换数量），或写进 NAI 的 `-1.5::tag::` 权重。MOSS 侧只有第一条。

### 配方 10：高密度 Y2K / 平面拼贴海报（纯文生 Layout 像素级反推）

- **证据等级**：实测通过（1184×1264 Y2K 气象拼贴海报 22 轮实测收敛）。
- **核心病灶**：
  1. 凭整图缩略图估框必丢微小装饰（半弧内侧小三角、顺时针 90° 旋转空心 `01` 竖列、边框绿胶囊条）；
  2. 盲目堆框过拆（130 框）会把原子图形撕裂（红箭头失头变红棍、蝶翼拆框后腰部多长一对小翼、外框被撑宽吞掉页脚字）；
  3. 缺少「大框套小框」水彩分层与统一结构油墨色，画面易流于平庸贴纸堆砌。
- **黄金做法**：
  1. 先按目标 16 倍数分辨率给原图叠 64px/128px 像素网格精确读框；
  2. 框数控在 **95 框以内**（80–95 是甜点区，110 是硬上限），保持原子视觉单元不拆分（人物+蝶翼同框、完整对话框同框、单支箭头同框），口径与 `lint.py` 关 14 一致；
  3. 显式写入嵌套内框（外栏浓水彩 vs 居中内窗通透水彩蓝天云朵）与四层媒介反差（1px 统一结构蓝墨线框 × 纯平哑光矢量红星 × 湿画水彩底 × 细腻手绘人物），详见 `references/graphic-design.md`。

---

### 反推通用升级协议：意图三分流 + 内容/画风解耦 + 冲突排雷

1. **三类反推意图分流**：
   - **复现整图**：保留主体、媒介与遮挡/空间关系，先跑 `python3 scripts/design_scan.py REF.png` 拿到 5 档明度（L0–L4）、空间色带与对比度热力锚点再动笔；
   - **只借画风换主体（含换蔚蓝档案角色保留原画风）**：执行**内容骨架 vs 画风指纹解耦**；
   - **只借构图换主体**：只提取画幅、占比、裁切、遮挡、负空间与文字区位，剔除原题材物件。
2. **内容泄漏检查（防换人串衣串景）**：
   - 写完画风描写后，假想删掉所有人物、服装、地点、道具名词，剩下的句子是否还能独立定义一套完整画法？把「红围巾」这类原主体词踢回内容骨架，只保留「用一小块高饱和暖红集中视线」这类可迁移的画风语法。
3. **1 主画风 + 最多 2 辅技法，与 6 组互斥画风冲突排雷表**（写稿后必查，冲突则删弱保强）：
   - 扁平矢量 vs 厚重油画堆叠
   - 无描边 vs 粗黑闭合轮廓
   - 硬边赛璐璐分层 vs 连续湿画水彩晕染
   - 极简低细节 vs 全图高密写实纹理
   - 哑光纸面 vs 强烈塑料镜面反光
   - 松散手绘边缘 vs 机械统一几何线宽

---

### 配方 11：四类高阶特种题材实测封板（4/4 一次验收通过）

1. **文创周边规格总览展板（Mockup Spec Sheet）**：
   - 机位写 `presented straight-on against a matte dark-charcoal studio presentation board, camera level`（避开 `overhead` 触发立体畸变）；
   - 6 件套（书签/票根/亚克力卡套/画框卡/徽章/金属铁盒）全部复用同一核心母题描述（非 `character` 框内不写作品版权大词）；
   - **微字避坑**：展板下方极小规格标注若需 100% 精确拼写，须每件独立拆 `text` 框，避免单条超长 `text` 框挤糊微小字。
2. **有意的错误美学（Lo-Fi / 失控胶片）**：
   - 倾斜机位禁单独写 `Dutch angle`，必须写死 `camera rolled about 18 degrees clockwise so every building edge, neon sign, and road line leans sharply diagonally`；
   - 慢门拖影 + 后帘闪光凝冻：明确区分「人物面部与手部被闪光凝冻锐利」与「背景霓虹/车尾灯拉出慢门水平拖影」，胶片漏光用独立边缘 `object` 框锁定赤红/琥珀烧灼光斑。
3. **21:9 超宽巨物 × 极小主体（10%–12% 画高）**：
   - 人物 bbox 高度严控在画高 12%–15%，配长距离（`shot from 45 meters away`）与 90% 重复建筑模数（如连续粗野主义拱桥）当天然尺子，彻底锁住小人比例不被放大。
4. **双人肢体接触互锁（牵手奔跑 / 亲密接触）**：
   - 优先选用**外貌与光环高反差**双人组合（避开双胞胎防串脸）；
   - 两人物框头顶拉出明显高低与左右落差并留出天空空气隙，四条手臂各自写死肩→手路径，并在两框交界中心加 1 个独立 `object` 接触点框锁死紧握双手。

---

### 配方 12：非常规倒置/蜷坐人体解剖反推铁律（6/6 纪实抓拍实测封板）

1. **倒置/大斜角人物参考图——动笔前必做物理 180° 旋转辨正反**：
   - 凡遇到头在画面下方、或俯拍斜躺的人物参考图，**严禁靠肉眼倒着盲猜仰卧还是俯卧**！必须先用 `PIL.Image.rotate(180)` 倒转查看真实解剖（核对衣领正反面：水手服方形背领 vs 胸前领结、膝盖折向、鞋底朝向），确认是 **PRONE（俯卧胸朝下、背朝镜头）** 还是 **SUPINE（仰卧胸朝上）** 再写提示词。
   - **左右镜像校验**：倒置构图（头在画面下方）时，**俯卧背视**下画面右侧=角色**右臂**、上方伸直腿=角色**左腿**；**仰卧正视**下画面右侧=角色**左臂**、上方腿=角色**左腿**。左右写反会逼迫模型把腰拧转 180° 或在同侧生出双臂。
   - **禁词**：倒置躺姿绝不写全大写 `UPSIDE-DOWN`，否则极易触发“头在下、膝盖压锁骨的翻跟头折叠”先验；改写为 `framed from an overhead 180-degree inverted angle, natural continuous spine from head to legs`，并逐段写死「头→背/胸躯干轴线→裙摆→双腿分离走向（如上方左腿伸向左上、下方右腿屈膝后小腿向**左下**伸出完整露鞋）」。
2. **非常规抱膝蜷坐 / 长裙遮腿——必锁“双膝位置 + 裙摆着陆面”**：
   - 不可只写 `seated curled`，必须显式写清 `BOTH KNEES drawn up tightly in front of her chest, the long skirt draping continuously over them and her feet tucked out of sight beneath the hem`，并交代长裙下摆如何从肩部连续垂盖过双膝并稳稳平落在台面上（`drapes continuously down over tucked knees and shins so the lower hem rests squarely flat on the ledge`），彻底杜绝下半身截断或漏脚。
3. **非文字道具防串印**：
   - 画面中同时存在印刷文字（如麻袋/包装）与深色橡胶/玻璃道具（如轮胎/酒瓶）时，给无字道具显式加 `plain unbranded`，防止文字串印到胎壁或瓶身上。

---

### 配方 13：极限软功、多人互锁与跨题材 Cosplay 实战补丁

1. **臂腿同色平行防融合（菱形倒立 / 折身抓膝）**：当手臂与小腿端点重合时，必须用短裤完整露出膝盖与赤脚，并明确写死「外侧双臂与内侧小腿之间留出清晰的背景墙面三角形空隙」，避免模型将臂腿焊成一对肢体。
2. **强动作先验解绑（如倒立双脚射箭）**：遇到“射手必用手握弓”这类超强先验，必须把双手的任务写满、别的不留给它（`both hands gripping nothing but the dark handstand block on the floor`），再叠物理接触三角（`left toes physically pinching the arrow nock AND pulling ONE SINGLE taut bowstring into a sharp V-angle`），防止手去抓弓或弓弦顶点悬空。
3. **双人/多人交叠必做胯部归属溯源**：交叠姿态（如双人芭蕾、五人金字塔）必须显式写出每位角色各自胯部的画面坐标，确保每条腿都从本人胯部连续长出，并显式分开底部重叠的双脚。
4. **日文片假名/非拉丁小标控字数**：海报角落小号片假名 Logo 尽量控制在 4–6 个假名以内（过长如 9 假名易多写重复假名）；动漫角色 Cosplay 全盔特摄时，采用“掀面罩/半开头盔”同时保留原版战甲辨识度与角色五官、发色及光环。
