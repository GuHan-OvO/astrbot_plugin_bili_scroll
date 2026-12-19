---
name: BiliBot 控制中心
description: AstrBot 插件「我会自己刷B站」的 WebUI 设计系统——液态玻璃控制台 + 独立的扩展工作区
colors:
  canvas: "#f5f5f7"
  canvas-deep: "#ececf0"
  surface: "#ffffff"
  surface-muted: "#f8f8fb"
  surface-sunken: "#eeeef2"
  ink: "#1d1d1f"
  ink-strong: "#000000"
  ink-secondary: "#5f5f64"
  ink-tertiary: "#66666c"
  ink-kicker: "#535358"
  ink-subtitle: "#4d4d52"
  accent: "#0076a8"
  accent-ink: "#006f9d"
  accent-hover: "#007daf"
  accent-press: "#005d85"
  brand-bilibili: "#fb7299"
  semantic-green: "#1f8a3d"
  semantic-green-ink: "#166b2c"
  semantic-orange: "#b35c00"
  semantic-orange-ink: "#9a4f00"
  semantic-red: "#c9302c"
  semantic-red-ink: "#c02e2a"
  semantic-violet: "#5f4dd6"
  semantic-pink: "#c3244f"
  semantic-pink-ink: "#c0244e"
  semantic-cyan: "#00708f"
  flow-blue: "#3d8bfd"
  flow-mint: "#34d399"
  flow-cool-blue: "#4f8cff"
  flow-cool-cyan: "#5ac8fa"
  flow-warm-amber: "#ff9f43"
  flow-warm-coral: "#ff6b6b"
  flow-mono-blue: "#548cf5"
  flow-mono-sky: "#6c9ef8"
  ring-glow-fallback: "#0071e3"
  embed-shadow-hover: "rgba(16, 24, 40, 0.42)"
  embed-shadow-hover-soft: "rgba(16, 24, 40, 0.4)"
typography:
  display:
    fontFamily: "-apple-system, BlinkMacSystemFont, Segoe UI Variable Text, Segoe UI, sans-serif"
    fontSize: "34px"
    fontWeight: 600
    lineHeight: 1.1
    letterSpacing: "-0.028em"
  display-fluid:
    fontSize: "clamp(26px, 3vw, 34px)"
    fontWeight: 600
    lineHeight: 1.1
    letterSpacing: "-0.028em"
  metric-lg:
    fontSize: "40px"
    fontWeight: 600
    lineHeight: 1
    letterSpacing: "-0.035em"
  metric:
    fontSize: "28px"
    fontWeight: 600
    lineHeight: 1.1
    letterSpacing: "-0.032em"
  metric-sm:
    fontSize: "26px"
    fontWeight: 600
    lineHeight: 1.1
    letterSpacing: "-0.03em"
  title:
    fontFamily: "-apple-system, BlinkMacSystemFont, Segoe UI Variable Text, Segoe UI, sans-serif"
    fontSize: "24px"
    fontWeight: 600
    lineHeight: 1.22
    letterSpacing: "-0.02em"
  heading:
    fontFamily: "-apple-system, BlinkMacSystemFont, Segoe UI Variable Text, Segoe UI, sans-serif"
    fontSize: "19px"
    fontWeight: 600
    lineHeight: 1.3
  section:
    fontSize: "16px"
    fontWeight: 600
    lineHeight: 1.35
    letterSpacing: "-0.012em"
  body:
    fontFamily: "-apple-system, BlinkMacSystemFont, Segoe UI Variable Text, Segoe UI, sans-serif"
    fontSize: "14px"
    fontWeight: 400
    lineHeight: 1.6
  body-sm:
    fontSize: "13px"
    fontWeight: 400
    lineHeight: 1.55
  caption:
    fontSize: "12px"
    fontWeight: 400
    lineHeight: 1.5
  label:
    fontFamily: "SF Mono, Cascadia Mono, ui-monospace, Consolas, monospace"
    fontSize: "11px"
    fontWeight: 500
    lineHeight: 1.4
    letterSpacing: "0.08em"
  icon-lg:
    fontSize: "22px"
    fontWeight: 400
    lineHeight: 1
  icon-md:
    fontSize: "18px"
    fontWeight: 400
    lineHeight: 1
  icon-sm:
    fontSize: "15px"
    fontWeight: 400
    lineHeight: 1
  figure-tick:
    fontFamily: "SF Mono, Cascadia Mono, ui-monospace, Consolas, monospace"
    fontSize: "8.5px"
    fontWeight: 400
    lineHeight: 1
  ring-clock:
    fontSize: "clamp(18px, 3.4vw, 24px)"
    fontWeight: 600
    lineHeight: 1.15
  embed-title:
    fontSize: "clamp(24px, 3vw, 32px)"
    fontWeight: 600
    lineHeight: 1.12
    letterSpacing: "-0.026em"
  creator-hero:
    fontSize: "clamp(28px, 3.6vw, 42px)"
    fontWeight: 600
    lineHeight: 1.08
  creator-figure:
    fontSize: "clamp(30px, 5vw, 46px)"
    fontWeight: 600
    lineHeight: 1
  panel-title:
    fontSize: "19px"
    fontWeight: 600
    lineHeight: 1.3
  icon-glyph:
    fontSize: "18px"
    fontWeight: 400
    lineHeight: 1
rounded:
  hairline: "2px"
  md-fallback: "10px"
  xs: "7px"
  sm: "11px"
  md: "16px"
  lg: "22px"
  xl: "28px"
  "2xl": "36px"
  pill: "999px"
spacing:
  "1": "4px"
  "2": "8px"
  "3": "12px"
  "4": "16px"
  "5": "20px"
  "6": "24px"
  "7": "32px"
  "8": "40px"
  "9": "56px"
  "10": "72px"
components:
  button-primary:
    backgroundColor: "{colors.accent}"
    textColor: "#ffffff"
    rounded: "{rounded.pill}"
    height: "36px"
    padding: "0 16px"
  button-primary-hover:
    backgroundColor: "{colors.accent-hover}"
  card:
    backgroundColor: "{colors.surface}"
    rounded: "{rounded.lg}"
    padding: "{spacing.6}"
  status-pill:
    backgroundColor: "{colors.surface-sunken}"
    textColor: "{colors.ink-secondary}"
    rounded: "{rounded.pill}"
    height: "24px"
    padding: "0 10px"
---

# Design System: BiliBot 控制中心

## Overview

**Creative North Star: "深夜机房的玻璃仪表盘"**

这套界面服务的是一个会**自己出去刷 B 站、自己评价、自己互动**的机器人。使用者的核心焦虑不是「好不好看」，而是「它到底有没有在乱来」。所以视觉语言的任务是：把一台正在自主运行的机器，呈现成一块**既透明又有边界**的仪表盘——你能看见它在做什么，也能看见边界在哪。

材质上是液态玻璃（liquid glass）：半透明面板压在缓慢流动的三色光斑上，配合内缘高光线与极淡内阴影，让「面板」有厚度但不封闭。这种材质承担一个实际职责——**让页面有「背后还有东西在运转」的暗示**，而不是纯装饰。所有玻璃配方都按「压真实内容」标定（浅色 blur 16px + 0.58 白填充，深色不填白、靠压亮度），不是照抄 iOS 的数字。

色彩上克制到近乎单色：中性灰阶承担 90% 的面积，唯一的产品主色（青蓝 #0076a8）只出现在激活态、主按钮与关键数字上；B 站粉只做品牌标识，**不承担任何交互强调**（白字压粉底对比不足）。语义色（绿/橙/红/紫/粉/青）只用于状态标签，全部降过饱和，且每色都配一档压深的 `×-ink` 专供文字使用。

**Key Characteristics:**
- 液态玻璃面板 + 三色环境光斑，材质承担「背后在运转」的暗示
- 中性灰阶占 90%，单一青蓝主色 ≤5% 面积
- 四套主题并存：宿主浅色 / 宿主深色 / 扩展深色("工作室") / 扩展浅色
- 语义色必配 `×-ink` 文字档，主色值只做背景与图形
- 页头不用 kicker 装饰，只留 h1 + 副标题

## Colors

一套「中性灰阶 + 单主色 + 降饱和语义色」的克制调色板，四套主题各自完整成立。

### Primary
- **青蓝 (Workspace Teal)** (#0076a8): 唯一产品主色。用于主按钮填充、当前激活态、进度条、关键数字高亮。全屏视觉面积控制在 ≤5%。
- **青蓝墨 (Workspace Teal Ink)** (#006f9d): 同一色相压深一档，**专供文字**压在 `--accent-soft` 的淡青底上（4.12 → 4.55:1）。

### Neutral
- **画布 (Canvas)** (#f5f5f7): 页面最底层。刻意用纯中性近白，不带蓝紫。
- **卡片面 (Surface)** (#ffffff): 核心容器。与画布只差 1.09:1 亮度——**层级不靠底色差，靠 `--shadow-1` + 10% 描边**。
- **陷落面 (Surface Sunken)** (#eeeef2): 分段控件轨道、只读区、账号 hero 底。
- **正文墨 (Ink)** (#1d1d1f) / **次要墨** (#5f5f64) / **辅助墨** (#66666c): 三级文字。辅助墨在 #ffffff 上 5.7:1。
- **页头专用墨** (#535358 kicker / #4d4d52 副标题): 页头没有卡片托底，直接压在流动光斑上，所以用单独反解出来的一档更深墨色（最坏光斑上 4.57 / 5.14:1）。

### Ambient（环境光斑三基色）
- **默认「蓝粉绿」** (#3d8bfd / B 站粉 #fb7299 / #34d399)、**「冷调」** (#4f8cff / #5ac8fa / #34d399)、**「暖调」** (#fb7299 / #ff9f43 / #ff6b6b)、**「单色」** (#548cf5 / #6c9ef8)：上面除品牌粉外新增的 8 个令牌只做**三个流动色斑的基色**，由「外观」页切换后写入 `--flow-c1..c3-rgb`，再与各主题的 alpha（0.12–0.26）组合成 12–26% 的极淡光斑。它们不用于任何文字、边框或图标，因此不参与对比度与语义色规则——记进令牌是为了承认它们确实是产品里可选的背景配色，而不是漏网的随手值。

### Semantic
- **绿** (#1f8a3d / ink #166b2c)、**橙** (#b35c00 / ink #9a4f00)、**红** (#c9302c / ink #c02e2a)、**紫** (#5f4dd6)、**粉** (#c3244f / ink #c0244e)、**青** (#00708f)：只用于状态标签、事件状态、能力依赖。每色配 `-soft`（8–16% 透明度）做底。

### Named Rules
**The Ink Rule.** 语义色文字压在自己那层 `-soft` 底上时**必须**用 `×-ink`，不能用主色值。主色值只做背景、圆点、边框——那些不需要文字对比度。

**The One Accent Rule.** 全屏只有一个产品主色。品牌粉只做标识，语义色只做状态，任何一块区域都不允许出现两个高饱和色抢焦点。

**The Ambient-Only Rule.** Ambient 组里的 8 个基色只允许出现在流动光斑与它的色板预览里，且必须经过主题 alpha 降到 30% 以下。它们不是第二套语义色——不得拿来做文字、描边、图标或状态。

## Typography

**Display / Body 字体：** `-apple-system, BlinkMacSystemFont, "Segoe UI Variable Text", "Segoe UI", sans-serif` —— 系统原生无衬线，跟随 Windows/macOS 各自的 UI 字体，不额外加载网络字体（插件页在局域网/离线也可能打开）。
**Label-Mono 字体：** `"SF Mono", "Cascadia Mono", ui-monospace, Consolas, monospace` —— 只用于数字、版本号、英文标号。

### Hierarchy
- **Display** (600, 34px, 1.1, -0.028em): 页面 h1。窄屏走 `display-fluid`（`clamp(26px, 3vw, 34px)`）。
- **Title** (600, 24px, 1.22): 卡片级大标题、账号名。
- **Heading** (600, 19px, 1.3): 区块标题、健康条主标题、模态标题。
- **Section** (600, 16px, 1.35, -0.012em): 卡片内分组标题、空态/错误态标题。
- **Body** (400, 14px, 1.6): 正文。次级 `body-sm` 13px（表单控件、列表行、说明段），再细一档 `caption` 12px（脚注、元信息、错误行内提示）。12/13px 在两套内嵌视图里承担与外壳 12/13px 相同的层级，不是随手值。
- **Label** (500, 11px, 1.4, 0.08em): 表头、极小的分组标签。**这是全站功能文字的下限**。
- **Metric** (600, 28px, 1.1, -0.032em): 指标卡里的大数字。**Metric-sm** (600, 26px, 1.1, -0.03em) 是健康条右侧的活跃度百分比，容器更窄所以小一档。**Metric-lg** (600, 40px, 1, -0.035em) 只给「今日活动度」这一处 hero 数字，≤860 宽降到 34px（回落到 Display 档）。三档都带 `font-variant-numeric: tabular-nums`，滚动计数时不会抖宽。
- **Icon 档位的字号**（`icon-lg` 22px / `icon-md` 18px / `icon-sm` 15px）: 只在**字形即图标**的按钮里出现——关闭按钮的 `×`、删除行的 `−`、`echo` 视觉里的箭头 `→`。这类字形是图形而非文案，所以按图标档位取 15/18/22px（与 `--icon-sm/md/lg` 同值），不受正文阶梯约束。
- **Figure-tick** (400, 8.5px, mono): **全站唯一的例外字号**，只给 24h 事件环 SVG 里的 `00 / 06 / 12 / 18` 四个钟点刻度。它画在 360×360 的 viewBox 里、环宽 400px 时实际约 9.4px，属于刻度盘几何的一部分（与 1px 刻度线同级），不是可读文案；环中心始终有一条可读的时间文案（未选中时是「当前时间」，选中后是事件时段）承载同一信息，所以这条不违反 11px 下限。
- **Fluid 角色**（`ring-clock` `clamp(18px,3.4vw,24px)`、`embed-title` `clamp(24px,3vw,32px)`、`creator-hero` `clamp(28px,3.6vw,42px)`、`creator-figure` `clamp(30px,5vw,46px)`）: 四处随视口伸缩的标题。前两者是嵌进 #content 的内页标题（宿主缩放时容器宽度跟着走），后两者是扩展工作区的 hero 与页号——它们放大是为了在宽屏上撑住大留白，缩小是为了 390 宽不折行，两端都不落在固定阶梯上，所以单独记成 fluid 角色而不是硬塞进 24/32/34/40。

### 内嵌视图片段的遗留半步值

「看过的视频」「自检」两个视图是从独立页面搬进 Shadow DOM 的，样式基本原样保留，曾带一套**与外壳错开半步**的局部刻度。其中两处与外壳同用途不同值的漂移已在本轮修正（17px→18px / 19px），剩余半步值仍按遗留处理：

- ~~`panel-title` 17px~~ **已修**：`.drawer-head h2` 抽屉标题原为 17px，与外壳同类标题（`.modal h2`、`.autonomy-drawer > header h2`、`.creator-modal h2`，一律 `heading` 19px）不一致，现统一为 `var(--fs-heading)`，实测 shadow 内计算值 19px。
- ~~`icon-glyph` 17px~~ **已修**：内嵌抽屉与工作室弹层的关闭字形 `×` 原为 17px，而外壳 `.modal-close` / `.mode-picker-close` 取 18px（`icon-md`）——同用途两个值属实现漂移，现三处统一 18px，实测计算值 18px。
- 其余：`11.5px`（`.meta`）、`12.5px` / `13.5px`（`.title`，窄屏降到 12.5）、`15px`（`.card-head h2`），收敛方向是 11px / 13px / 16px(section)。

### Named Rules
**The 11px Floor Rule.** 任何**承载信息**的文字不得小于 11px。历史上扩展页曾有大面积 8–10px 标签，在 1450 宽下已难辨认；现在全站实测 <11px 文本仅剩事件环的 4 个钟点刻度（8.5px，见 `figure-tick`），其余为 0。

**The Glyph-Not-Text Rule.** 关闭 `×`、删除 `−` 这类「字形当图标」的元素按图标档位（15/18/22px）取值，不进正文阶梯；一旦某处用这些字号承载了真实文案，就回到 11px 下限。

## Layout

内容区最大宽 1180px，水平内边距 `clamp(18px, 3vw, 40px)`，垂直 32px。侧栏 900px 以下切为抽屉（带 scrim），另有 78px 图标栏（rail）模式。

间距用 4px 步进的 10 档标尺（4/8/12/16/20/24/32/40/56/72）。层级关系固定为：**页面外边距 ≥ 区块间距(32px) ≥ 卡片内边距(24px) ≥ 紧凑分组(8–12px)**。

断点：1180 / 900 / 860 / 720 / 680 / 640 / 560 px。窄屏（≤640）下筛选控件收进「筛选（N）」折叠面板、数字步进器提到 44×44。

### Named Rules
**The 4px Step Rule.** 所有间距落在 4px 的整数倍上。历史上曾把 20px 写进「8px 基准栅格」的说明里，导致规则自相矛盾；现在按 4px 步进描述。

## Elevation & Depth

深度由三层组成：**极淡投影 + 10% / 12% 中性描边 + 半透明玻璃填充**。浅色主题里「面 vs 底」的亮度差天然只能做到 1.09–1.13:1，所以层级几乎全部由描边与投影承担，不能指望底色差。

**Shadow Vocabulary:**
- `--shadow-1` (`0 1px 2px rgba(16,24,40,.06), 0 1px 1px rgba(16,24,40,.03)`): 静态卡片、指标卡。
- `--shadow-2` (`0 12px 30px -14px rgba(16,24,40,.22), 0 2px 6px rgba(16,24,40,.05)`): 悬停抬升、浮层、下拉。
- `--shadow-3` (`0 28px 64px -24px rgba(16,24,40,.3), 0 8px 20px -12px rgba(16,24,40,.16)`): 抽屉、模态、保存条。
- **内嵌视图的悬停投影**（`embed-shadow-hover` `0 22px 48px -26px rgba(16,24,40,.42)` 卡片 / `embed-shadow-hover-soft` `0 10px 22px -16px rgba(16,24,40,.4)` 按钮）: 这两个是「看过的视频」卡片抬起与按钮悬停**实际生效**的投影。`history.js` 自己的 `<style>` 里写的是 `var(--shadow-2)` / `var(--shadow-1)`，但 `app.js` 的 `EMBED_MOTION_CSS` 通过 `adoptedStyleSheets` 注入，按规范排在 shadow root 自身的 `styleSheets` **之后**，同特异性下由它胜出——所以渲染出来的是注入串里的字面值，令牌被这层覆盖了。色相与 `--shadow-*` 同族（`16,24,40`），偏移更深，语言上仍属同一套中性投影，因此登记为 Elevation 的一部分并给了令牌名；但它是**令牌化的漏点，且带覆盖语义**，理想形态是把注入串换成宿主导出的 `var(--shadow-hover)` 一类令牌，让两处不再打架。

深色与扩展主题各自有独立的一套（深色用纯黑半透明、扩展浅色用冷蓝黑半透明）。

### Named Rules
**The No-Glow Rule.** 不允许零偏移的彩色光晕（`0 0 Npx <彩色>`）做装饰。它是最典型的「AI 味」签名，且深色下会把玻璃高光系统糊掉。需要强调时用中性投影或主色描边。

**The Tonal-Not-Luminance Rule.** 浅色主题不要靠「把卡片刷得更白」来拉层级——亮度差做不出来。用描边 + 投影。

## Shapes

同心圆角阶梯，尺寸越大圆角越大：`7px` (小徽章/输入内元素) → `11px` (按钮/输入框) → `16px` (紧凑卡片) → `22px` (标准卡片) → `28px` (大面板/健康条) → `36px` (扩展 hero) → `999px` (胶囊，仅限 ≤40px 高的控件)。

另有两档补在两端：

- **`hairline` 2px**: 只给高度 2–3px 的细条——输入框聚焦的下划线、二维码扫描线、rail 模式分组名退化出的短横。这些元素比 7px 还矮，任何更大的圆角都会退化成胶囊或裁掉两端。
- **`md-fallback` 10px**: 只作为 `.taste-preview` / `.onboarding-step` 两处 `var(--r-md, 10px)` 的**回退值**——`--r-md` 在宿主里始终存在（16px），字面 10px 只在令牌缺失时兜底，正常渲染不会出现。所以它记在令牌里，但**不是可用档位**：新组件不要取 10px，也不会因为它在阶梯上就把它当设计选择。

描边统一 1px 中性色（`--line` 10% / `--line-strong` 18%）。**没有**彩色外框、也没有「左侧 3px 色条」这种贴在圆角上的**静态**装饰——状态改由整圈极淡状态色描边或卡内状态胶囊表达。

一处例外，按现状记录：`.monitor-row` / `.event-row` 悬停或选中时，行内左侧浮出一条 `3px` 宽、`2px` 圆角的主色短条（高度 0 → 62% 展开）。它是**动效反馈**而非静态标记——默认高度为 0、不占视觉重量，也没贴在行边框上。它与 `The No Side-Tab Rule` 的边界见该规则说明。

### Named Rules
**The Concentric Radius Rule.** 嵌套容器的圆角必须近似同心：`R_outer ≈ R_inner + padding`。大卡片绝不用肥大胶囊圆角（>24px 只给外框级容器）。

**The No Side-Tab Rule.** 不用「左侧 3px 彩色竖条」当**常驻状态标记**。它贴在圆角上边缘会脏，且是检测器点名的 AI 味签名。唯一例外是上面记录的行内悬停/选中反馈条：高度从 0 展开、不常驻，属于动效而非状态色块——如果哪天它改成默认可见，就回到这条规则上来。

## Components

**Buttons** — 胶囊形、36px 高、`0 16px` 内边距，两种：`soft`（`--surface-sunken` 底 + 次级墨）与 `primary`（主色填充 + `--text-on-accent` 文字）。悬停换 `--accent-hover` 并加重投影；按下缩到 0.972；`focus-visible` 有主色光环；禁用降到 45% 不透明度。

**Status pills / 状态胶囊** — 胶囊形、24px 高、`0 10px` 内边距，`-soft` 底 + `×-ink` 文字 + 26% 主色描边。这是全站唯一的「语义色压 tint」表达方式。

**Cards** — `--surface` 底、22px 圆角、`--shadow-1`、24px 内边距、1px `--line` 描边。`.card + .card` 之间 16px 间距。

**Metric cards** — 指标卡：左上图标 + 标签，中间大数字（`metric` 28px，可滚动计数），底部一句口径说明。**不再带配额进度条**（配额只在「今日配额用量」一处呈现）。脚注用 `text-wrap: pretty` 防孤字。

**Inputs** — 11px 圆角、`--surface` 底、`--line-input` 描边、`9px 12px` 内边距；聚焦换主色描边 + 3px 主色光环。数字输入带 `+/−` 步进器（窄屏 44×44）。

**Navigation** — 侧栏分组导航，当前页有主色指示条与 `aria-current="page"`。rail 模式下图标条宽 78px，导航名用 sr-only 保留在无障碍树里。

**Save dock** — 全站保存模型的核心：跨页累积脏值，底部浮出保存条（含「保存」「放弃」与脏项计数），保存条出现时内容区补 76px 底部留白。侧栏对应页显示脏值徽标，逐行可撤销，`beforeunload` 兜底。

**Signature: 24h 事件环** — 自主作息的日程用圆形事件环表达，SVG 段落带 `role="button" tabindex aria-pressed`，Enter/Space 可用，中心随选中态切换。环外圈是 24 根小时刻度（每 3 小时加粗）与 4 个钟点数字（`figure-tick` 8.5px mono）；中心时钟文案用 `ring-clock`（`clamp(18px, 3.4vw, 24px)`）。环形自身背后（`z-index:-1`、`inset:16%`）压着一层 `radial-gradient` 光晕，颜色由当前事件类型的渐变首色驱动（`--ring-a`）。该渐变里写的回退值 `#0071e3` 记作 `ring-glow-fallback`——它是**代码里的冗余默认**：`app.js` 每次渲染都显式写入 `--ring-a`，所以那 16% 不透明度、28px 模糊的装饰光斑在运行时不使用该字面值。它既不是品牌色也不是可用的设计选择，只是把代码里真实存在的字面量登记在案。

**Signature: 扩展工作区（Creator）** — 一个自洽的双主题世界（深色 `#070a12` / 浅色 `#eef1f7`，主色 `#6f8dff` / `#4150c9`），15 阶段生产线、host link、grant 能力清单。切主题时真的换世界，不是只翻图标。hero 标题 `clamp(28px,3.6vw,42px)`、页号 `clamp(30px,5vw,46px)`，与宿主页头不同阶梯——这里的大留白需要更大字号撑住。

## Do's and Don'ts

### Do:
- **Do** 用 `×-ink` 承载所有压在 `-soft` 底上的语义色文字（对比度 ≥4.5:1 是硬线）
- **Do** 把功能文字保持在 11px 以上；装饰性标号也统一到 11px，唯一例外是事件环的 4 个钟点刻度（`figure-tick` 8.5px）
- **Do** 把「字形当图标」的元素（`×`、`−`、`→`）按 15/18/22px 的图标档位取值，别拿它们当正文档位
- **Do** 用 `--shadow-1/2/3` + 中性描边建立层级，尤其在浅色主题
- **Do** 把同一份数据只呈现一次（配额只在「今日配额用量」出现，指标卡只回答「今天发生了多少」）
- **Do** 给真实副作用动作（自检页的真实互动）配常驻副作用说明 + 二次确认
- **Do** 用 hash 路由（`#/overview`、`#/ext/<id>/<page>`），让刷新、后退、深链都成立
- **Do** 让错误提示常驻可关、用字段中文名而不是配置 KEY
- **Do** 在 rail 模式用 sr-only 保住导航名称

### Don't:
- **Don't** 用零偏移彩色光晕、荧光渐变底、彩色卡片描边
- **Don't** 让大面积卡片用 >24px 的胶囊圆角
- **Don't** 用「左侧 3px 彩色竖条」标状态
- **Don't** 把 Ambient 组的 8 个光斑基色用作文本、描边或状态色
- **Don't** 在页头堆 kicker 装饰（与 h1 同义的英文小标题）
- **Don't** 把装饰性 Emoji 当图标用（业务语气依赖表情的产品需单独确认）
- **Don't** 让随轨道旋转的装饰文字压在别的元素上
- **Don't** 用 `display:none` 隐藏仍需要被读屏读到的标签
- **Don't** 把 B 站品牌粉当交互强调色（白字对比不足）
