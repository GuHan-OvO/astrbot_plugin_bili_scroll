# 更新日志

本分支从 **v1.8.0** 起独立演进：`metadata.yaml` 的 `repo` 指向本仓库、不跟随上游更新。
更早的版本历史属于上游项目，不在本仓库维护。

## v2.2.0-beta.3 — 2026-12-14

> 新界面还在打磨，这次没带 UI 改动，莫急。本版只有下面两个修复。

### 修复：ffmpeg 被降成低完整性级别时，视频全部下载失败

- Windows 上若 ffmpeg.exe 所在目录被打上 Low Mandatory Level（DSH 之类的沙箱把目录
  列进工作区时会这样），进程就以低完整性运行，写不进普通用户目录：视频能下、合并音视频
  必失败，报 `Error opening output files: Permission denied`。12-10 起连续四天 134 次
  下载失败都是这个原因，且只改目录权限看不出来。
- 现在取 ffmpeg/ffprobe 路径时自检完整性标签，发现 Low 就恢复 Medium 并记一行日志；
  同一路径 10 分钟内只查一次，失败静默、不打断下载。挂在 `_find_command` 这个唯一
  解析点上，下载/截帧/切片/转码七处调用一并覆盖。

### 修复：引用一条含链接的消息会再解析一次

- 会读引用正文的是 LLM 工具 `bili_parse_video`：它把用户自己说的话和被引用正文拼成
  一段送进解析，于是「引用 + 随口一句」就等于一次解析，重新下载、重复发卡。
- 现在区分来源：用户自己发的文字里有链接才解析；链接**只**出现在被引用的消息里时跳过，
  并留一行日志便于排查。显式要求（`/bili解析`、模型传了具体链接）照常解析。
  「上面那个」改为指向本会话最近分享过的视频，而不是引用内容。
- 引用判定改为**类型优先、类名兜底**：先看组件 `type`（`ComponentType.Reply`），
  再看类名，最后兼容 OneBot 原始的 dict 段。原先只看类名，组件改名或加包装层就会
  静默失效，退回「引用当正文」。覆盖 aiocqhttp（NapCat/LLOneBot/Lagrange/go-cqhttp）
  与官方 QQ 适配器；其他平台没有该组件，退回旧行为、不报错。

## v2.2.0-beta.2 — 2026-12-10

> 修复版：把几处「静默失效」的问题修掉，并给配置持久化补上向后兼容。

### 陪伴联动：通道终于真的发得出去

- 对端 7.3.6 把 `send(umo, text, *, user_id, operation_key)` 的 `user_id` 与 `operation_key`
  声明成必填 keyword-only，而这里一直只传两个位置参数——每次调用都 `TypeError`，
  被 `except` 吞成一条 warning，表现就是「她说的话没通过陪伴通道发出来」。
- 现在补上这两个参数，并用 `umo + 文本 + 分钟窗` 的 sha256 前 16 位做幂等键：
  同一分钟内重试不会重复发，跨分钟才允许再发。
- 遇到只接受两个参数的老门面（7.0.0）会自动退回旧写法，不需要手动切换。

### 配置持久化：只写偏离，旧客户端不再吞掉新键

- **兴趣画像**：保存时先读旧画像再合并本次提交的字段，不再整文件覆盖；
  不认识的顶层键原样保留——以前只回写已知字段，等于把画像当全量快照。
- **Web 配置保存**：遇到不认识的键改为跳过并在响应里回传 `skipped`，不再是整批失败
  （以前旧页面带着未知键提交，会整次保存失败，用户看到的是「点了没反应」）。
  非法已知键仍然整批拒绝，原子性不变。
- **首屏引导**：`dismiss` 改成合并写，以后加引导相关键不会被旧弹窗抹掉。

### 事件去重：两个键都按了跟库里不一致的东西算

- `legacy:` 兜底键原来用 `repr(event)`，里面含对象内存地址，每次调用都不同——
  于是 `events` 的唯一约束永不触发，同一条消息可以无限重复入库。改用
  「会话 + 消息文本 + 时间戳」的稳定组合。
- `content_hash` 原来按全文计算，而 `events.content` 只存前 1200 字，导致
  「前 1200 字相同、后面不同」的两条记录 hash 不同。现在 hash 与入库同口径。

### 工程侧

- 新增工具目录回归锁：默认恰 8 个具名工具、总声明数 ≤16、总开关关闭时为空，
  再往 `tool_specs` 里加工具会先让测试红一次。
- `patches/` 里两份改对端打包产物/白名单的补丁移入 `patches/retired/`：
  它们升级即失效，而且是「改别人文件」的做法，不再随仓库分发。
- 新增 `tests/conftest.py`、`pytest.ini`、`tests/README.md`：写明用哪个解释器、
  cwd 为什么必须是空目录、以及那 6 条既有失败不要当回归。
- 测试基线：干净 HEAD `1123 passed, 6 failed, 1 skipped` → 本版 `1139 passed, 6 failed, 1 skipped`，
  失败集合逐条相同，差值正好是新增的 16 个用例。

## v2.2.0-beta.1 — 2026-12-08

> 又是一次花了不少心血的更新。**下次更新可能会上一版新的 UI**，可以期待一下。

这版改动集中在：**看视频链路**、**记忆**、**评论与私信**、**失败路径**。

### 看视频：从「看几帧写段感想」改成「能追问细节的记录」

- **字幕带时间轴**：字幕不再截成开头 2000 字，保留每条字幕的起止时间并按段切开——
  画面给「看到什么」，字幕给「在说什么」，两条证据对齐之后描述才不用靠猜。
- **提示词缓存**：人设 + 观察规程 + 输出约定固定成静态前缀走 system 位，
  只有标题、段号、本段字幕进 user 位。实测 `cached_in` 能命中；此前静态内容排在
  每段都会变化的变量之后，任何网关都不会缓存，而且每段还要重复一遍约 330 字规程。
- **帧预算按档位定**：浅/深/不限三档分别 360/640/720px、每段 4~6 帧，
  JPEG 质量从 8 提到 3——分辨率提上去了、压缩率还停在 8 等于白提。
- **时间码烧进帧**：每帧左上角画 `mm:ss.cc`（绝对时间，已换算段起点）。
  秒数让模型「读」而不是「写」，这是防编造时间最便宜的物理约束。
- **按字幕挑帧**：先让模型读带时间轴的字幕，挑出「光看文字判断不了、必须看画面」
  的时刻，再只抽这些帧；挑不出来回退均匀抽。`FRAME_PICK_BY_SUBTITLE` 默认开。
- **免费信号**：先取平台自带的官方 AI 摘要、章节、弹幕聚合（按 30 秒分桶），
  拼成最多 1500 字的骨架，再决定要不要上视觉模型——这三样都不花钱。
  官方提纲只当骨架，画面与字幕为准。
- **时间线**：整条视频单独调一次，产出「mm:ss 一句具体内容」，只写字幕里真出现过的事。
  段分析里带这段格式要求实测两次都不产出，所以拆成独立调用。
- **采样说明进评价**：把「计划 X 帧、实际 Y 帧」写进评价提示词，
  没取到画面的那部分不许在评价里被写成「看过」。
- **段数少于 4 段直接拼接**，不再为了「整合」再调一次模型把它压成更短的版本。

### 记忆：刷过的东西她真的会记得

- **接上向量召回**：记忆插件的 `embedding_enabled` 与 rerank 之前一直空着，
  于是退化成词面匹配——「你最近看了什么」切出来的词跟「我今天在B站刷到一个视频」
  零重合，记录全被丢掉。现在接上 bge-m3 与 reranker，自时间线槽位也从 2 放到 4。
- **tags 放口语实词**：`tags` 是记忆插件里唯一参与词面打分的字段，
  把「B站」「刷视频」「看了」「视频」这类真会被说出口的词放进去
  （`metadata.query_anchors` 不进打分，放那儿没用）。
- **评论与私信也写记忆**：评论按「她自己的经历」记（不给陌生用户开私聊域），
  私信只有在主人身份能解析出来时才写进主人的私聊域。
- **记忆外发件箱**：记忆插件那次不在或超时，这条观看不再永久缺失——
  失败进落盘队列，五分钟补投一次，六种状态（待投/重试/已送达/已去重/放弃/无效），
  放弃时保留原文可查。记忆插件仍是权威，队列只补投、不改内容。
- **日记先摊素材再写**：从看视频记录、评论与私信、自发动态里摊出当日素材，
  每条带来源与可信程度（「她自己的动作」/「发出去了但没确认是否可见」/「别人说的」），
  再单独跑一次选材轮挑该写的几条，最后才写正文。素材不足 3 条就退回原来的
  结构化摘要，不拿半份素材硬凑。

### 评论与私信：不再卡住，也不再编

- **长视频检查转后台**：评论里要查长视频时先原地等 30 秒，没查完就转到后台继续，
  主循环照常跑；看完再生成回复并发送。此前同步等 240 秒，后面的评论、私信、日程
  全跟着排队，等到超时还是「查询超时」。同时只跑一个检查、最多再排 5 条，
  排满按超时处理；休眠时段看完的等醒来再回，所以这类回复可能比评论晚几十分钟。
- **发评论前校验引用**：正文里引号内的内容逐条与这次真的取过的材料比对，
  找不到出处的改写掉，不整条拒发——模型可以拿着正确字幕编出字幕里没有的台词，
  这是「假装看过」最隐蔽的残留形态。
- **登录态失败会告警**：刷新失败不再只写一行日志。按连续失败次数分档私聊管理员
  （1/2/5/10/20/50 次），同一档不重复刷屏，恢复时补一句「已恢复」。

### 失败路径不再静默

- **评论检查台账落盘**：后台检查的队列此前只在内存里，重启即丢，
  而丢了意味着那条评论再也不会回复、且没有任何痕迹。现在落盘，启动时把残留写进
  对照日志并标注 `interrupted_by_restart`——不自动补发（补发缺原始会话，
  写到错的地方比不回更糟），但查得到。
- **评价 JSON 加固**：格式要求从提示词末尾提到**最前面**（实测放末尾时模型会先写
  一段观感再「忘了」JSON，三条里两条 `invalid_json`）；格式纠正重试改成只发
  「schema + 分析摘要 + 上一次的回答」，去掉人设话术。
- **记忆评估窗口 3 天**：清算在过零点之后跑，原逻辑把「今天」之外的一律当积压、
  固定 7 分晋升——记忆库只增不减，而且这些记忆从未真正被判过一次。
- **刷视频节奏软闸**（默认关）：额度之内再让模型判断一次「这轮刷不刷」，
  说晚点就 30~240 分钟后再看。额度仍是硬上限，模型只能往下收。

### 移植上游

- **#54 拒收形状记忆**：AstrBot 把视频塞进 `image_url`、`video_url` 落进音频分支
  这几种拒收，判为「这个接口不吃视频」，本次运行内只试一次就改走截帧——
  不再每段重传整条视频。
- **#55** 「今年」下界按 UTC 算，跨时区机器不再拉到不同的一年起点。
- **#56** `/v1` 只给裸主机补：填 `https://x/api/v3` 不再变成 `/api/v3/v1`。
- **#47** 记忆评估窗口与收紧后的评分提示词。
- **#59** 评论区按需查视频转后台（见上）。

### 其它

- 视频缓存新增 `timeline`、`timeline_source`、`subtitle_chars`、`frame_stats`，
  看视频记录里能直接看出一条视频是「没有字幕」还是「模型没给时间线」。
- 统一 `_normalize_openai_base_url`，7 处调用点受益。

### 修复：重试点了没反应，页面永远显示失败

- **回写历史**：重试成功后把 `watch_log` 里那条失败记录更新为成功
  （分数、心情、感想、分析依据），页面不再停留在「评价失败」。
  此前重试只写视频记忆，历史记录无人更新——视频其实已经分析完，界面看不出来。
- **失败说明按实际断点陈述**：从 `diagnostic.media_errors` 提炼，例如
  「未取得可用内容（未取得可用字幕、视觉模型调用失败），可重试」，
  不再笼统写成「没有可用的字幕或画面」——配了视觉模型时也能看出是模型的问题还是素材的问题。
- **重试按钮分级**：画面侧是环境问题（未配视觉模型、模型报错、下载失败）时仍给按钮；
  只有拿不到内容且没有环境断点的才标「不可重试」。
- **视觉模型冷却**：判定不可用后 600 秒自动恢复。原先一次 400 会让整个进程当次运行
  都不再尝试看画面，额度恢复了也照样跳过。
- **失败额度**：「没内容」不再计入 `PROACTIVE_FAILED_WATCH_MAX`，避免连续刷到
  无声视频（雨声、手作特写）时把当天的自动看视频停掉。
- **按钮交互**：点击后按钮上滚动已用秒数，完成后提示耗时与新分数、是否已回写历史；
  不可重试的记录显示灰色标签与原因说明。

### 修复：模型没输出 JSON 就直接判失败

- `invalid_json` 时追加一次格式纠正请求：原提示词 + 模型上一次的回答 +
  「这次只输出 JSON，不要解释和代码块」再要一次。
  诊断显示这类失败的解析错误位置全为 0（响应开头就不是 `{`），
  属于格式遗忘而非能力不足。
- 历史详情页新增「失败详情」区块：断点列表、响应字数、JSON 错误位置、模型侧原因，
  可重试时直接给按钮。

### 改进：画面转述带上人设

- 转述改为 `system_prompt`（人设）+ `prompt`（图片与要求）分层调用，
  并加「先写画面里实际可见的细节（人物、动作、物品、场景、画面文字），再写风格与记忆点」
  的硬约束——转述不再是没有语气、也没有具体所指的白描。
- 人设截断到 800 字，控制每段 token 开销；读取失败则不带人设，不影响转述。
- **载体元素不参与评价**：水印、台标、平台标识、片头片尾、进度条、字幕条样式
  明确归为「载体」，转述时不描述、评价时不当理由——避免把下载源的水印当成视频内容议论。

### 修复：每日看视频上限被轮次上限顶掉

- `PROACTIVE_DAILY_LIMIT=0`（不限制）原先会被 `AUTONOMOUS_PROACTIVE_DAILY_MAX`
  覆盖成一个具体数字，表现为「设了不限仍每天停在上限」。这两个配置本来就是两个维度：
  前者是全天视频条数，后者是自主日程的**轮次**硬上限（后者的 hint 里也写着「不与全天视频数混用」）。
  现在彻底解耦——视频条数只认 `PROACTIVE_DAILY_LIMIT`，轮次上限只在日程侧生效。

### 修复：私信回复格式跑偏就整条不回

- 私信回复同样要求 JSON 结构（`decision` / `score_delta` 是必须字段），模型偶尔输出纯文本，
  原先直接丢弃，这条私信就永久不回。现在追加一次格式纠正重试，与评价链路同一套做法。
  仍然不做「猜一段文本当回复」的兜底——那会把思考过程当回复发出去。

### 改进：私信轮询降低触发频控

- 默认轮询间隔 60 秒 → 180 秒；被 `-509` 频控后需连续 3 轮成功才逐步缩短间隔。
  B站 私信接口限流很严，原设置一天会触发多次，每次暂停 10–20 分钟，期间收不到任何消息。

### 改进：视频下载失败更快、原因更准

- yt-dlp 加 `--retries 2 --fragment-retries 2`：原先 SSL 错误它自己重试 10 次，单次就要 56 秒。
- SSL/连接层硬失败直接判死，不再试完 8 种格式——换清晰度换的是同一条 CDN 流，必然复现。
- 失败日志按病因给分布（格式不支持 / SSL 中断 / 超时），不再用最后一条覆盖全部。

## v2.1.4 — 2026-11-30

自 2.1.2 以来的累积改动。beta 阶段的逐条细节见下方 `v2.1.3-beta.1` ~ `v2.1.3-beta.3` 各段。

### 新增

- **模型可以主动发动态**：工具 `bili_post_dynamic`（默认不注册，需开启 `BILI_DYNAMIC_TOOL_ENABLED`）。
  文案默认由插件按人设与近期活动生成；用户给出原文时可用可选参数 `text` 原样发布，
  跳过内部那次生成调用与「有没有动机」的判断。调用时跳过每日条数与最短间隔，
  仍受并发锁、`ENABLE_DYNAMIC` 与写操作权限约束。
- **写操作权限**：`BILI_WRITE_TOOL_PERMISSION`（`admin_only` 默认 / `follow_host` / `anyone`）。
  评论、点赞、投币、收藏、关注、拉黑、私信分享、发动态统一过这道校验；拿不到会话时按拒绝处理。
- **解析卡可自定义**：`BILI_SHARE_PARSE_CARD_TEMPLATE`，默认只留四行
  （标题 / UP主·时长 / 链接 / 视频提示）；占位符渲染后为空的行自动删掉。
- **评分说明可配置**：`CUSTOM_EVALUATION_RUBRIC` / `CUSTOM_EVALUATION_REVIEW`，
  **填了替换内置说明**而不是追加。
- **评价失败可重试**：历史页里评价失败的记录可以单条「重试」，重新分析并写回；
  同一 BV 不重复启动，最多并发 3 条。
- **LivingMemory 支持**：`BILI_LIVINGMEMORY_ENABLE` / `_API_BASE` / `_API_KEY`，
  通过它的外部记忆 API 写入观看记录（HTTP + 幂等键，默认关）。

### 改进

- 工具注册改注册表驱动，`ENABLE_LLM_TOOLS` 在**注册层**生效（关闭时不再注册任何工具）；
  注册后打一行日志，便于核对模型实际能看到哪些工具。
- 自检的「工具」行标出调用范围；分享解析 11 项配置首次进入基础设置页。

### 修复

- `bili_block_user` 一调用就 TypeError：`ToolExecResult` 是 `str | CallToolResult` 的联合别名，
  被当成类调用了 4 次。
- 关闭随机心情后，评价提示词仍注入固定的「平静如常」基调。
- 评价 JSON 示例固定 `"score":7.0`，且要求「解释为什么不在相邻档位」，形成评分锚点。
- 两个新配置项的 tag 不在分组规则里，被基础设置页静默丢弃。
- 模型主动发动态被「统一行为预算」挡下（`budget_exhausted`）。

### 行为变更

- 评价提示词不再要求「解释为什么不在相邻档位」，改为说明本次的实际体验与投入；
  `tests/test_video_behavior_upgrade.py` 里对应的契约断言同步调整。

## v2.1.3-beta.3 — 2026-11-26

### 修复：模型主动发动态被「统一行为预算」挡下

- 现象：让机器人发动态时它回「发不出去」，服务端日志是
  `[BiliBot] 📢 统一行为预算已满，跳过动态：budget_exhausted:behavior:post_dynamic:day:1/1`。
- 根因：动态发布除了「每日条数 / 最短间隔」，还要过 `behavior_budget` 这道独立闸门
  （按自动行为计数）。上一版只解开了前者，工具调用仍被后者判失败。
- 改法：`_queue_dynamic_post` 新增 `budget_exempt` 参数，`_run_dynamic_inner` 的 4 处发布调用
  统一传 `budget_exempt=ignore_limits`——工具主动调用时豁免预算，定时自动发布仍受约束，
  防刷屏能力不变。

## v2.1.3-beta.2 — 2026-11-26

### 新增：解析卡可自定义

- 新增 `BILI_SHARE_PARSE_CARD_TEMPLATE`：解析卡改为模板渲染，默认只留四行
  （标题 / UP主·时长 / 链接 / 视频提示）。占位符 `{title}` `{up}` `{uid}` `{partition}`
  `{duration}` `{link}` `{bvid}` `{intro}` `{video_hint}`；渲染后为空的行、含未知占位符的行
  整行删掉，所以「未知分区」「这个视频没有简介」这类空洞不会再出现。
- 分享解析相关的 11 项配置此前在基础设置页一项都看不到（`basicGroupFor` 对「分享解析」
  tag 返回 null 被过滤），现在新增「分享解析」分组统一收录。

### 改进：动态工具更好认、能指定文案

- 工具改名 `post_dynamic` → `bili_post_dynamic`，描述改为中文并写明「B站版的微博/朋友圈」
  与触发说法——原先纯英文的 `Publish one Bilibili dynamic` 让模型认不出这是什么。
- 新增可选参数 `text`：用户给出原文时由主模型直接传入并原样发布（跳过插件内部那次生成调用
  与「有没有动机」判断），不传则仍由插件按人设与近期活动自己写。超 2000 字按上限截断。

## v2.1.3-beta.1 — 2026-11-25

### 新增：模型可以主动发动态

- 新增工具 `post_dynamic`（默认不注册，需在基础设置页打开 `BILI_DYNAMIC_TOOL_ENABLED`）。
  文案仍由插件按人设与近期活动生成，模型不能指定内容；调用时**跳过每日条数与最短间隔**，
  只保留并发锁与 `ENABLE_DYNAMIC` 开关。
- `_run_dynamic` 改为返回 `(status, detail)`（posted / skipped_busy / skipped_limit /
  skipped_interval / skipped_no_motivation / failed / cancelled），`/bili动态` 据此给不同回执。

### 新增：写操作权限与工具注册统一开关

- 新增 `BILI_WRITE_TOOL_PERMISSION`（`admin_only` 默认 / `follow_host` / `anyone`）：
  评论、点赞、投币、收藏、关注、拉黑、私信分享、发动态统一过这道校验；拿不到会话时按拒绝处理。
- `create_tools()` 改成注册表驱动（`tool_specs`），所有工具开关集中一处；`ENABLE_LLM_TOOLS`
  改在注册层生效——关闭时不再注册任何工具（原先工具仍在列表里、模型调完才收到「已关闭」），
  并在注册后打一行日志。
- 自检的「工具」行现在标出调用范围（仅管理员 / 跟随AstrBot配置 / 不限制）。

### 修复

- `bili_block_user` 一调用就 TypeError：`ToolExecResult` 是 `str | CallToolResult` 的 union 别名，
  被当类调用了 4 次，改为直接返回字符串。

## v2.1.2 — 2026-11-24

### 修复：评分字段超长不再作废整条评价

- 问题：模型返回的 `score_reason` 超过 120 字符时，`parse_video_evaluation` 直接抛
  `score_reason_too_long`，整条评价连同已下载分析（下载、截帧、多段分析）一起作废，还计入
  `PROACTIVE_FAILED_WATCH_MAX` 的失败次数。2026-11-24 14:10 实测触发一条。
- 根因：提示词从未交代任何字数上限，校验器却按固定字数硬卡。
- 改法一：`_text()` 增加 `clip` 模式，自由文本字段（`score_reason` 120、`comment` 80、
  `review` 180、`partition` 30、`recommend_reason` 80、`preference value` 50、
  `evidence` 100、`search_keyword` 40）超长改为截断；枚举与类型校验仍然严格。
- 改法二：评分提示词补上各字段字数（评分理由 120 字以内、review 180、comment 80、
  recommend_reason 80），`VIDEO_EVALUATION_SCHEMA_PROMPT` 增加一行总表。
- 新增 3 条回归测试：超长截断且分数保留、信号字段截断、枚举与类型错误仍拒绝。

## v2.1.1 — 2026-11-23

### 修复：额度已满时不再谎报「已经在看视频」

- 修 issue #3：聊天里要求刷视频时，只要任务创建成功就向模型注入「你已在后台开始执行一次看视频流程」，
  而日额度、评价失败上限都在任务内部检查，超限只写日志后直接退出——模型于是回复「我去看了」，
  实际没有观看记录。
- 新增统一的受理门禁 `_proactive_gate_reason()`：开关 → cookie → 任务占用 → 评价失败上限 → 日额度，
  计数与额度由 `_proactive_quota_state()` 算一处，受理与执行读同一份。
- 门禁不通过时不创建任务，改注入「这次没有开始：<原因>。如实告诉对方…不要说你已经去看了」。
- 后台仍保留最终检查；若创建后被拦住，会往触发会话补一句「这次没看成：<原因>。」
  （聊天里只说状态，不带技术细节）。
- `/bili主动` 与 `bili_watch_videos` 工具同样先过门禁（后者原先连额度都不查）。
- 新增 `tests/test_proactive_gate.py`（14 条），并用 AST 锁住两处入口确实调用门禁。

## v2.1.0 — 2026-11-23

### 修复：视频下载

- 格式回退链把「音视频合并档」排到「单文件档」之前。B 站已全面 DASH 化，`best[ext=mp4]`
  这类「单文件同时含音视频」的格式基本 0 命中（实测普通稿件 `-F` 输出 12 个格式全部
  `video only`），原先每轮下载要先白跑 3 次必然失败的格式才能轮到合并档。
- 失败原因按信息量保留：写盘被拒/磁盘满 > 无视频流 > 超时 > 其他 > 格式不存在。
  原先 `last_err` 每轮覆盖，最后一条必然是单文件兜底的 `Requested format is not available`，
  会把真正的病因（例如 ffmpeg 无法写入下载目录）盖掉；写盘类现在还会在调用诊断里带上目标目录。

### 变更：聊天的失败提示只留一句话

- 分享解析失败文案固定为「原视频下载失败，先看解析卡和链接吧。」，不再附带技术原因。
- `/bili直播 测试`、`/bili清算`、`/bili周总结` 的异常原文改为「详细原因见日志」，并补齐
  `logger.exception`（原先 `/bili清算`、`/bili周总结` 的异常只发聊天，日志里没有记录）。
- 详细报错只写日志；诊断链路（`set_call_diagnostic` / `_media_diagnostics` / 自检页）保持不变。

### 新增：基础设置页的环境与配置面板

- 新增只读端点 `GET /astrbot_plugin_bili_scroll/environment`（复用 `_get_environment_status()`）。
- 基础设置页首屏显示外部命令（yt-dlp/ffmpeg/ffprobe）、B站 账号、主聊天模型、视频视觉模型、
  图片识别模型、联网搜索的就绪状态，并给出四步配置顺序与「去账号页 / 去模型页」直达按钮。
- 端点读取失败时卡片显示「环境状态读取失败」，不假装就绪。

### 修复：界面

- 启动屏改为在内容区垂直居中。原先靠 `padding-top: 18vh` 近似，视口一高整块就偏上。
- 侧栏「扩展功能」下的插件名改为「我会自己刷B站」：AstrBot 优先取页面 i18n 标题，
  故调整 `.astrbot-plugin/i18n/zh-CN.json` 的 `pages.bilibot.title` 与 `metadata.display_name`，
  补上 `pages.config`，并同步页面 `<title>`。

## v2.0.5 — 2026-11-08

### 新增：观看记忆写进记忆插件

- 新增 `core/mc_bridge.py`：看完一个视频后优先写进 memory_companion 的**自我时间线**
  （`record_persona_life`，`visibility=bot_self`），拿不到这个能力时回退陪伴插件的现实通道。
  自我时间线不依赖 umo，任何会话都能召回。
- `LINK_COMPANION_INJECT_WATCH` 不再要求 `LINK_COMPANION_ENABLE`：强联动管的是「借她的人格与通道说话」，
  把经历记下来是另一件事；捆在一起会让「只想记、不想强联动」的配置无法开启。开关默认仍关。

### 变更：侧栏分组

- 「看过的视频」并入「行为」组，「自检」并入「配置」组，取消空的「页面」组。

### 修复

- 基础设置页「联动插件配置」只显示两个总开关：补上 `LINK_COMPANION_INJECT_WATCH` 与
  `LINK_COMPANION_SCHEDULE`——这两个键落到末尾分支被丢掉，页面上一直看不见。

### 文档

- README 反馈联系方式由个人 QQ 改为 QQ 群。

## v2.0.4 — 2026-11-07

### 修复

- **主动看视频每轮崩溃**（`TypeError: 'NoneType' object is not iterable`）：`_get_pool_videos` 恒返回 `None`。
  v2.0.0 新增 `_apply_pool_weights` 时插在它的日志行与 `return all_videos` 之间，把 return 挤成了
  新方法末尾的不可达语句；现已补回 `return` 并删掉死代码。收藏夹 / 关注 / 搜索三条来源不受影响，
  但整轮会被这个异常中断，等于一起失效。
- 新增 `tests/test_pool_videos.py`：锁住「视频池恒返回 `list`」的返回值契约，并用 AST 断言
  「取数函数必须有带值 return」「`_apply_pool_weights` 末尾不得有不可达语句」，防止同类回归。

## v2.0.3 — 2026-11-07

### 新增：外观设置页

- 侧栏「配置 → 外观」：**圆角**四档（紧凑 18 / 标准 22 / 更大 26 / 超大 32，卡片实际半径）、
  **流动速度**四档（缓慢 / 标准 / 较快 / 静止，三个色斑周期仍互质）、
  **流动配色**四套（蓝粉绿 / 冷调 / 暖调 / 单色）、**低性能模式**开关，以及一键「恢复默认」。
- 偏好存浏览器 `localStorage`，点一下立刻生效，不需要保存配置、也不需要重载插件；
  它只影响本机显示，不跟随账号。
- **低性能模式**会彻底摘掉 `backdrop-filter`（只把 blur 设 0 仍会建合成层）、
  去掉颗粒、停掉全部环境动画，并把玻璃填充换成不透明面板。

### 变更：导航分组

- 「兴趣画像」从「配置」组挪到「行为」组，与「自主与作息」「回复与互动」放在一起。
## v2.0.2 — 2026-11-07

### 视觉：液态玻璃材质 + 流动背景

- 玻璃卡片换成 iOS 27 液态玻璃材质：材质令牌归位 `tokens.css`（浅色 / 深色 / 工作室三套），
  模糊与饱和按真实内容重新标定（浅色 16px / 1.2 / 0.58，深色 14px / 1.3 / 0.055）；
  卡片内嵌的子卡不再叠玻璃，消除「玻璃叠玻璃」发灰。
- 连续圆角 `corner-shape: superellipse(2.4)`，不支持的浏览器自动退回普通圆角。
- 圆角令牌整体加大一档（卡片 18→22px、大容器 24→28px），全站一次性生效。
- 环境背景改成**蓝 / 粉 / 绿 三色流动色斑**：三个色斑各自独立运动（13s / 17s / 23s 互质、
  方向不同），加一层慢速漂移纹理和静态颗粒；浅色主题用 normal 混合。三套主题各有强度，
  `prefers-reduced-motion: reduce` 下静止。

### 修复

- 遮罩淡入淡出的 `backdrop-filter` 关键帧函数个数与终态不一致，导致模糊插值退化成跳变。
- 工作室主题的 body 背景是不透明色，把 `z-index: -1` 的环境层整个盖住（此前那里一直没显示过背景）。
- 去掉 `.ambient-orb-*` 上的滚动视差：它会与新加的 transform 动画打架，还会推走颗粒纹理。

## v2.0.1 — 2026-11-06

### 新增：首屏配置引导

- 插件 WebUI 首次打开时弹引导，列出三件必须完成的事（扫码登录 / 填主人 UID 与昵称 / 打开主动看视频开关），
  每项带**实时完成状态**，配好的那项打勾变绿。
- 「不再弹出」写 `data/onboarding_state.json`；点「稍后」只关当前弹窗，下次仍会弹。
- 新增 `GET onboarding` / `POST onboarding` 两个接口；引导读取失败时静默跳过，不影响页面其他功能。

### 文档：README 扩写为「配置引导」

- 原「快速开始」四步扩成第一~五步，另加可选配置表、依赖清单、验证命令与常见问题。
- 补「不会配可以交给 AI Agent」，并写明 Agent 做不到的三件事：扫码登录、提供 UID/昵称、决定开关。

### 变更：插件简介与仓库描述统一

- `metadata.yaml` 的 `desc` 重写，与仓库 About 描述同一套措辞；`short_desc` 补上「兴趣画像」「联动陪伴插件」。

## v2.0.0 — 2026-11-06

这一版把「按自己的喜好挑视频」从隐式变成可配置：新增兴趣画像、候选排序，并接通陪伴插件的单向联动。
所有新开关默认关闭，不配置时行为与 v1.9.8 一致。

### 新增：兴趣画像（`core/taste_profile.py` + 「兴趣画像」页）

- 画像 = 多留意 / 少看或不看 / 探索种子三组条目，每条带 `type`、`weight`、`evidence`。
- **从人设总结**：调一次模型，依据 AstrBot 角色设定推断「她大概爱看什么」，每条必须给出依据。
  结果只作候选展示，**不落盘**。
- **勾选加入**：候选分三组可点选，按钮「全部增加 / 选择增加」；合并进现有画像是**追加**，
  同名跳过，不覆盖已写内容。
- 页面内置「影响挑视频」开关，改动即时写配置（`POST config` 单键），不用再去全部配置里找。
- 新增路由 `GET/POST taste/profile`、`POST taste/summarize`；配置 `TASTE_PROFILE_ENABLE`（默认关）。
- 画像只影响「生成搜索词」一处，不改候选来源与配额。

### 新增：候选排序（`core/taste_rank.py`）

- 四路候选合并前按命中度重排：口味分区 +0.35、画像题材 +0.25、负向信号 −0.5、疲劳 −0.3、
  探索位保底 0.15。**收藏夹投喂池不排序**（用户指定优先）。
- 只调顺序不过滤；分数相同时保持原相对顺序，避免每轮结果抖动。
- 开关 `PROACTIVE_TASTE_RANK_ENABLE`（默认关）。

### 新增：陪陪伴插件的单向联动（7.0.0+）

- 总开关 `LINK_COMPANION_ENABLE` + 单项 `PC_BRIDGE_ENABLE`：QQ 推荐先交给她的人设生成一句话、
  走她的通道发，并让她记住自己说过；任一步失败回退本插件直发。
- **修 bug**：`compose_with_persona` 此前只传 `prompt`，而 7.0.0 的 `generate` 要求 keyword-only
  的 `user_id`，必抛 TypeError 并被外层 `except` 吞成「联动没生效」——从上线起这条联动从未成功过。
- 新增 `LINK_COMPANION_SCHEDULE`：生成每日计划时读一次她的语境，把刷视频时段排进空档。
- 只兼容陪伴 7.0.0+；6.x 打开开关也不生效（版本校验挡住），不报错。

### 新增：视频池权重与探索来源

- `PROACTIVE_POOL_WEIGHTS`（如 `popular:3,rcmd:1`）按权重裁剪各池候选量；留空等权。
- 探索词优先用画像里的「探索种子」，为空时退回内置 12 条题材表。

### 变更：看前筛选开始使用画像

- yes/no 判断的提示词前插入「你偏好的方向」（画像 + 近期偏好摘要）。此前那段提示词写着
  「和你的口味可能相关」，却没有任何偏好数据，模型只能猜。

### 变更：随机心情不再影响选题

- 选视频提示词里删除「当前情绪」整段——那是 `random.choice` 五选一的随机数，进选题是纯噪声。
- 评分提示词保留，但明确「只影响措辞和语气，不参与打分」。

### 界面

- 新增「兴趣画像」页（侧边栏「配置」组）。
- 基础设置首组由「网络代理」换成「联动插件配置」；网络代理移入全部配置并独立成组。

### 测试

- 新增 `tests/test_taste_profile.py`（21 条）、`tests/test_taste_rank.py`（12 条）。
- 当前基线：691 passed, 2 skipped, 97 subtests passed。

## v1.9.8 — 2026-11-06

### 修复：模型输出没被当结构化数据处理（同一类根因的四处）

- **评分 JSON 容错**（`core/video_evaluation.py`）：解析前先从任意文本里取第一个配对完整的
  `{...}`。实测 3 次 `invalid_json` 都是 `json_error_position: 0`——模型在 JSON 前面加了一句
  「Thinking Process:」，整段 `json.loads` 必然失败、本来有效的评分整条丢掉。
- **搜索词过滤**（`core/proactive.py::_parse_proactive_search_queries`）：回落到按行切分时，
  会把模型的「Thinking Process:」「**Analyze the Request:**」当成 B站 搜索词（实测刷出过
  《Design Thinking Process》《Ansys ISO26262 培训》）。现在剥掉 markdown 修饰后再判定：
  以冒号结尾、以 `#`/`**`/```` 开头、或命中思考过程前缀的行一律丢弃。

### 修复：评价失败吃光每日额度（`core/proactive.py`）

- 每日看视频额度只统计「评价成功」的观看；失败另算，由新配置 `PROACTIVE_FAILED_WATCH_MAX`
  （默认 6）限制。此前模型一侧抖动时，一天 4 次失败就把额度吃满，之后整天不再重试
  （实测 10-28 起每天恰好 4 条、全是 `score=0`）。

### 修复：推荐被互动失败连带吞掉（`core/proactive.py`）

- `owner_recommend_ready` 在进入互动前算好，推荐块改为 `if not interaction_failed or owner_recommend_ready:`；
  投币/收藏/评论仍受 `not interaction_failed` 保护。此前点赞失败或 Cookie 校验失败会连
  「分享给主人」一起跳过（含 QQ 通道）。

### 修复：依赖「装了但找不到」+ 缺了静默降级（`core/utils.py`、`main.py`）

- `_find_command()` 现在也会查 **解释器同目录（venv 的 Scripts）** 和 **插件数据目录下的 `bin/`**。
  `requirements.txt` 一直声明了 `yt-dlp`，但 AstrBot 不激活 venv、PATH 里没有它——这解释了
  为什么「依赖明明装了，下载却一直 `yt-dlp not found`」。
- 新增启动自愈：缺 yt-dlp 时后台用当前解释器 `pip install yt-dlp` 一次，失败只告警。
  `main.py::initialize` 里起任务，`terminate` 时取消。

### 修复：子进程弹控制台窗口（`core/utils.py::_run_process`）

- Windows 上给 yt-dlp / ffmpeg 加 `CREATE_NO_WINDOW`，不再每跑一次弹一个黑框。

### 修复：带 emoji 的日志整行被吞（`core/safe_logger.py`）

- AstrBot 的 loguru sink 用 GBK 写盘，emoji 触发 `UnicodeEncodeError`，**整行日志丢失**。
  实测「📢 已在评论区@主人」「✉️ 已通过B站私信给主人分享」在日志里 0 命中，但 B站 侧确有记录，
  排查时会误判成「没发生」。新增 `core/safe_logger.py` 包装：写入前把不可编码字符替换成 `?`，
  31 个 core 模块与 `main.py` 改为从这里取 `logger`。

### 测试

- 新增 `tests/test_release_fixes.py`（19 条：JSON 容错、搜索词过滤、配额/推荐解耦契约、
  命令解析两个搜索目录、无窗子进程参数、补装只做一次、日志安全）。
- 全量：**656 passed, 2 skipped, 97 subtests passed**。

### 用户侧需要准备什么

- 不需要手动 `pip install`：缺 yt-dlp 会自动补一次。
- 仍需 `ffmpeg`/`ffprobe` 在 PATH 或常见目录（体积大、不自动下载）；缺失时日志会明确点名。

## v1.9.7 — 2026-11-03

### 修复：工具看视频必然撞 AstrBot 的 120 秒工具超时（上游 #60）

- AstrBot 的工具调用默认限时 **120 秒**（`astrbot/core/agent/run_context.py:19`、
  `core/config/agent_runner.py:33`、`core/pipeline/.../internal.py:84` 三处默认值一致，本实例
  没有覆盖），超时是把整条协程取消。`watch_video` 原本同步 await 整个下载 + 切片 + 多模态分析，
  长视频必然被杀：下载白做、视频记忆不写，模型只收到一句 timeout。
- `core/tools.py` 新增后台看视频任务：先同步等 30 秒，没看完就返回「还在看」并把任务留在后台跑完；
  同一个 BV 只跑一份（重复调用等已有任务）、最多同时挂 3 个；跑完后用 `context.send_message`
  在**原会话**回一句话（成功发「看完啦：…」，失败发「没看完」）。`watch_and_share_video_private`
  走同一套。`main.py` 的 `terminate()` 会取消这些任务，停用插件不会留着下载。

### 修复：下载超时固定 120 秒，长视频必然失败（上游 #58）

- `core/video.py` 新增 `_video_download_timeout()`：单个格式的等待时间 =
  `min(3600, max(120, 视频时长 / 2))`。观看、QQ 分享解析、评论视频检查三处都按视频时长传
  `duration`。
- 下载超时（`code == 124`）：短视频继续换格式重试；已经放宽过的长视频直接放弃，不再把同一个
  视频从头再下一遍。`_compress_video` 与切片时限也随片段长度放宽，长单段不再被 300 秒砍掉。

### 变更：日志与 `recall_today` 不再截断（上游 #52）

- 新增 `core/chat_text.py::split_for_chat`；`/bili日志` 改为按行分条发送（每条约 1500 字，
  **绝不切断行**），视频感想/评论、番剧感想/评论、`recall_today` 的 review/comment 去掉了
  `[:40]/[:60]/[:80]` 截断——此前问「今天看了什么」只能拿到半句。

### 修复：写操作失败原因终于进 `actions` 表

- `core/bilibili.py` 用 `contextvars` 给「当前动作」挂一个失败原因收集器；`_execute_proactive_action`
  在 handler 运行期间把它注入上下文，判定失败时把提示抛给运行时——于是 `actions.detail` 记的是
  「评论区已关闭 / Cookie 已失效 / 触发风控」，不再永远是 `handler_returned_unsuccessful`。
  工具层仍走显式 `error_sink`，两条路互不影响。

### 测试

- 新增 `tests/test_a_package.py`（17 条：超时伸缩、124 分支、看视频后台/去重/并发上限/跟进消息、
  分条发送、失败原因入账）；修了 `test_video_diagnostics.py`、`test_comment_context.py` 里
  `_download_video` 桩的签名（新增可选 `duration`）。
- 全量：**637 passed, 2 skipped, 94 subtests passed**。

## v1.9.6 — 2026-11-03

### 修复：B站 写操作只认数字 aid，传 BV 号必失败（issue #2）

- 现象：模型调 `bili_action(action=comment, target="<BV号>")`，工具只回
  「评论发送失败。」；真实原因 `invalid literal for int() with base 10: 'BV…'` 只留在
  `bilibot.sqlite3` 的 `actions` 表里。搜索结果是 BV 号、用户也会直接贴链接，而四个写工具
  都直接把入参 `int()`，必然踩中。
- 新增 `BilibiliAPIMixin._resolve_video_aid()`：统一接受数字 aid、`av` 号、BV 号、以及含
  BV/av 或用 `?aid=` 的完整链接；解析失败返回可读原因，不再让 `int()` 抛异常。
  `post_comment` / `like_video` / `coin_video` / `fav_video` 与聚合入口 `bili_action` 全部
  走它，写队列的 key 也改用 aid（同一视频的不同写法能正确去重）。
- 失败原因透传：`_send_comment` / `_like_video` / `_coin_video` / `_fav_video` 新增
  `error_sink` 参数，把 B站 `code` 映射成人话（Cookie 失效 / 风控 / 评论区关闭 / 敏感词），
  工具改回「评论发送失败：评论区已关闭」这类可行动信息，`ActionOutcome.reason` 作兜底。
  sink 是**每次调用私有**的字典：动作队列虽然串行，但调用方恢复执行时下一条动作可能已经
  跑过，用实例字段共享状态会有竞态。

### 修复：QQ ↔ B站 记忆互通失效（issue #1）

- 现象：主动刷完视频后在 QQ 问「刚才看了什么」，bot 不知道、甚至编造标题，日志里也没有
  「已向主人侧注入脱敏后的B站趣事摘要」——因为注入函数在 `safe_memories` 为空时直接 return。
- 根因：主动看视频/发动态写入的记忆 `user_id="self"`（人格自己），而注入按 QQ 绑定的B站 UID
  查询，`get_recent_memories` 里 `m["user_id"] != user_id` 把自我活动整批滤掉。
- 修法：`memory_api.get_recent_memories()` 加 `include_self`（默认 `False`，语义不变），
  注入点传 `True` 把人格自己的B站活动并入主人时间线。默认关闭保证「查某位用户的记忆」不会
  顺带带出别人的对话——这一点有用例守着。

### 测试

- 新增 `tests/test_write_tools.py`（13 条：标识解析 7 条 + 四个工具走 aid 与 B站 code 透传 6 条）。
- 新增 `tests/test_memory_cross_platform.py`（4 条：`include_self` 语义、默认隔离、跨用户不外泄、时间窗）。
- `tests/test_audit_fixes_main.py` 加 `OwnerInjectionMemoryTests`：验证注入点传 `include_self=True`
  且自我活动真的进了上下文块（去掉该参数即失败，已实测）。
- 全量：**620 passed, 2 skipped, 94 subtests passed**。

## v1.9.5 — 2026-11-01

### 仅版本号：配合平台重新提交

- 无代码改动。1.9.4 已在插件市场生效（`commit_sha 18b3f4d`，`support_platforms` 与
  `astrbot_version` 都已进入市场记录）。
- 本次只 bump 版本号，用于在 AstrBot Cloud 重新提交：市场构建把 commit 钉在提交那一刻，
  平台侧展示信息（分类）的变更也要靠这个版本号才能触发重新构建。
- 分类不在 `metadata.yaml`（官方字段表里没有 `category`），因此仓库侧无需对应改动。

## v1.9.4 — 2026-11-01

### 修复：临时上下文的注入方式（插件市场审核反馈）

- 主动触发不再把动态文本追加进 `req.system_prompt`：那里面含每轮都变的昵称，会让服务端
  前缀缓存失效，也破坏「系统提示词 = 稳定人格」的分层。
- 分享背景、当前活动、跨端摘要（`_inject_context_block_before_user`）改为
  `req.extra_user_content_parts` + `ContentPart.mark_as_temp()`：AstrBot 会把这类片段并进本轮
  user 内容，落盘前逐 part 过滤 `_no_save`（`astrbot/core/agent/message.py:350-355`），
  因此临时上下文只发给模型、不进会话历史。原实现把它拼进 `req.prompt`，会随本轮 user 消息
  被写进历史，每轮注入一次就在历史里叠加一份。
- 删掉「兜底改写 system_prompt」分支：AstrBot 缺少该机制时退回 `req.prompt` 前置，功能不丢，
  但绝不再动系统提示词。
- 新增 `core/request_context.py`（延迟导入 + `mark_as_temp` 保护）与
  `tests/test_request_context.py`（9 条用例，含真实 `mark_as_temp` 守护；在桩掉 astrbot 的
  测试会话里该条自动 skip）。

### 测试

- 602 passed, 2 skipped, 94 subtests passed。

## v1.9.3 — 2026-11-01

### 市场元数据补全（无代码改动）

- `metadata.yaml` 补 `repo`（此前为空）、`astrbot_version: ">=4.28.1"`、`support_platforms: [aiocqhttp]`。
- 市场页面此前这三项显示为 `-` / 空：仓库地址、AstrBot 版本要求、支持平台。
- `astrbot_version` 取 `>=4.28.1` 的依据：插件已在 4.28.1 实例上运行过（其主动看视频日志），
  并在 4.29.1 上全量测试通过；这是实测下界，不是 API 引入版本分析。
- `support_platforms` 只声明 `aiocqhttp`：评论/分享用 `Node`/`Nodes` 合并转发（OneBot 特性），
  `core/layered_runtime.py` 也按 `qq`/`aiocqhttp`/`onebot` 分支，两者都不可移植到 `qq_official`。
- 市场分类显示为「其他」，用户既定方案是「AI 增强」+「娱乐」两个都挂。

### 为什么单独发一版

市场构建把 commit 固定在提交那一刻：v1.9.2 的包来自 `ae0265d`，早于上述元数据改动，
所以不 bump 版本无法让新字段进入市场记录。本版仅变更元数据与版本号。

## v1.9.2 — 2026-10-31

### 修复：主动看视频在写长期记忆前崩溃（`NameError: log_entry`）

- 根因：v1.9.0 阶段「先落账再互动」的重构把观看记录改成内联字典直接传给
  `append_watch_entry()`，删掉了局部变量 `log_entry`，而后面构造长期记忆文本与
  视频分析缓存的两处仍在引用它。
- 长期记忆文本是**无条件**构造的，因此只要一个视频真的评了分，就会在
  `core/proactive.py` 抛 `NameError: name 'log_entry' is not defined`，
  该轮主动看视频任务异常退出。
- 崩溃点在观看记录补写之后、写长期记忆之前：`_save_self_memory_record("proactive_watch")`、
  `external_memory`、视频分析缓存与观看计数全部没写到；分析降级为纯元数据时还会丢掉
  `watched_bvids` 兜底，同一视频可能在后续轮次被重复下载分析。
- 修法：把记录字典接回 `log_entry` 再传入 `append_watch_entry()`。
- 新增 `tests/test_video_diagnostics.py::ProactiveWatchSuccessPathTests`，驱动
  「评分成功 → 写长期记忆」这条路径。原有持久化用例没桩 `_evaluate_video`，
  走的是「评价失败 → continue」，覆盖不到这一段。

### 测试

- 594 passed, 1 skipped, 94 subtests passed。

## v1.9.1 — 2026-10-30

### 修复：确认框不可见（点「重新生成今日计划」后整页虚化、点不动）

- 根因：`.modal-backdrop` 默认 `opacity: 0`，只有 `.is-visible` 才可见；`confirmModal`
  与模式选择器漏加该类，遮罩透明但仍拦截点击，页面只剩压暗状态。
- `#modal-root` 的观察器现在统一在遮罩出现时补 `is-visible`，以后新增弹层不会再漏。
- `confirmModal` 关闭补 `is-closing` 过渡；重新生成计划期间禁用按钮并给出进度提示，
  失败时显示原因（此前为未处理的 Promise rejection，页面零反馈）。
- 新增 `tests/test_frontend_contract.py`，守住弹层可见性与内嵌视图令牌继承契约。

### 修复：移动端导航与内嵌页刷新

- 移动端侧栏被遮罩覆盖（层级写反），打开后所有导航项点不到 → 遮罩降到侧栏之下。
- 侧栏折叠成图标栏后内容列左侧留 214px 空洞（相邻兄弟选择器被遮罩节点打断）→
  改通用兄弟选择器，并补回被覆盖的 margin 过渡。
- 内嵌页（看过的视频 / 自检）在顶栏刷新、保存或放弃草稿后停在「正在加载页面…」→
  与切页走同一条销毁 / 挂载路径。

### 无障碍与交互

- 弹窗与抽屉补焦点陷阱、关闭归还焦点、打开时锁定页面滚动；切页后焦点交给内容区。
- 两列布局改为自然高度，单区块占满整行；数值滚动只在首次进入页面时播放。
- 移动端控件可点目标抬到 44px。

### 视觉与动效

- 强调色由系统蓝改为 B 站青蓝（浅 #0076a8 / 深 #2ca4d8），新增品牌粉 `--brand` 仅作装饰。
- 次级文字对比度提到 WCAG AA；边框、输入框边界与阴影整体抬一档；指标卡彩色光斑减弱。
- 修复侧栏折叠 / 移动抽屉 / 顶栏收缩过渡被更高特异性规则覆盖（此前全部瞬变）。
- 行为评分卡入场类名拼写错误（`behavior-grid` → `behavior-matrix`）；
  补 `prefers-reduced-motion` 下被忽略的动画延迟复位。

### 内嵌视图

- 「看过的视频」：错误态可重试、错误与空态互斥、失败时隐藏分页、详情抽屉层级高于顶栏、
  数字筛选输入即生效、抽屉内 Tab 循环、切页取消在途请求。
- 「自检」：成功响应不再被吞（测私信 / 测提及会显示收件人、内容、oid、@映射）、
  冷却倒计时不再覆盖真跑结论、切页后停止冷却计时与轮询、修正 `null` 直出。
- 两页不再复制一套颜色令牌，改为继承控制中心（宿主换主题时跟随）。

### 测试

- 593 passed, 1 skipped, 94 subtests passed。

## v1.9.0 — 2026-10-30

### 模型选择改为读取 AstrBot 已启用的模型

- 新增 `GET model-options`：将 AstrBot 中已启用的对话 / 向量 / 重排序 / 语音合成 /
  语音识别模型整理为清单下发。7 个 `*_PROVIDER_ID` 与新增的 `EMBED_PROVIDER_ID`
  由手工填写改为下拉选择。
- **仅导出已启用的模型**：未启用的 provider 不会被 AstrBot 加载，选中后无法调用，
  因此不进入候选。`context.get_all_*()` 只返回已启用的提供商，故清单同时读取
  `provider_manager.providers_config`，以补齐「已启用但尚未加载」的条目。
- **密钥不外泄**：`provider_config` 中的 `key` / `embedding_api_key` / `rerank_api_key`
  为明文，本接口每条仅输出 `id / model / provider_type / enabled / loaded`
  （向量模型额外输出 `dim`），并由测试以递归扫描校验该约束。
- chat 条目自身不含 `provider_type`（类型记录在 `provider_sources` 中），需按
  `provider_source_id` 回填，否则按能力过滤将得到空列表。

### 新增「模型配置」页

- 侧边栏「配置」组新增入口，页内按对话 / 向量等能力分区，每项一个下拉。
- 该视图为 SPA 内页面而非独立目录：宿主侧栏对每个插件仅取 `pages[0]`，
  新建目录不会出现在侧边栏中。
- 当前值对应的模型已不存在时，保留为「⚠ xxx（已不存在）」选项，避免下拉静默回落
  至默认项而使已保存的配置被改写。
- 基础设置页中的模型项同样渲染为下拉；模型清单未就绪时回退为文本输入框，
  避免出现空白下拉。

### 向量模型可选用宿主提供商

- 新增配置项 `EMBED_PROVIDER_ID`：留空时仍使用原有的独立 Embedding 接口，行为不变。
- 选择宿主模型后，`_get_embedding` 优先调用 `EmbeddingProvider.get_embedding`，
  失败时回退至独立接口。
- 注意：更换向量模型会改变已存记忆的向量维度，旧向量无法比对，需重新向量化
  （已写入该配置项的 hint）。

### 配置分组收敛为单一来源

- 新增 `GET config/groups`。此前同一份 schema 由三套分组口径解释（`config.js` 45 组、
  `app.js` 18 组、`app.js` 11 组），任一处调整都会与其余两处产生偏差。现统一由后端下发
  8 个功能域（基础与账号 / 模型与能力 / 回复与互动 / 主动与日常 / 私信与分享 /
  人格与记忆 / 安全 / 其它）。
- 模型选择项在 schema 中的前缀并不统一（`LLM_PROVIDER_ID` 位于【人设】、
  `SCHEDULE_PLAN_PROVIDER_ID` 位于【自主安排】），仅按前缀分组会导致模型分组内容缺失，
  故这 8 个键显式归入模型组。

### 测试

- 新增 `tests/test_model_options.py`（9 条）与 `tests/test_config_groups.py`（10 条），
  覆盖启用状态过滤、类型回填、运行时合并、密钥零泄漏、单 provider 异常隔离、
  真实 schema 全键归位。

## v1.8.12 — 2026-10-27

### 自检页「最近异常」只报真异常

- **假警报口径**：`core/selftest.py` 原先把复核日志里所有 `state != visible` 的行都当「最近异常」，
  于是 90 秒那次写下的 `pending`（正常中间态）和接口层没查成的 `unverified` 都会常年挂在自检页上。
  现在 `verify_recent` 只列 `self_only` / `folded` / `invisible` / `deleted`，`unverified` 单列
  `verify_unverified`，自检页各占一行（「最近异常」/「未查成」）。
- **状态显示成中文**：`pages/bilibot/views/selftest.js` 原先把英文状态 token 原样拼进页面，
  现在映射为「仅自己可见 / 被折叠 / 前端不渲染 / 已删除 / 未查成」，未知状态原样显示。
- **日志措辞**：`_report` 把 `self_only` 与 `unverified` 混成同一句 warning，排查时分不清
  「有结论」和「没查成」；现在各附一句人话（前者「匿名查不到、登录查得到」，后者「不据此下结论」）。

### 楼中楼评论进入 LLM 语境

- `_get_hot_comments` 只取顶层评论、丢掉 `replies` 预览；现在按原顺序递归展平一楼 + 楼中楼，
  仍只打一次列表接口（每条截 100 字符、深度 ≤3），空文本与前后空白按 strip 后跳过。

### 配置说明对齐实现

- `COMMENT_VERIFY_ANONYMOUS` 的 hint 原先承诺「关掉就只做单视角」，但 `kind="reply"` 的楼中楼探测
  必须两段才判得出可见性、不受该开关影响。现在 hint 写明「关掉只影响主列表的对照」，代码处也留了注释。

### 测试

- 新增 3 条：`_report` 两种状态措辞不同 / 通过与待确认不打 warning、`_get_hot_comments` 含楼中楼预览；
  `test_selftest.py` 的异常口径用例扩到 7 种状态，并断言「最近异常」与「未查成」两个列表分开。

## v1.8.11 — 2026-10-27

### 楼中楼复核：补扫子列表 + 修正判定语义

这两处是一对缺陷：前者让正常可见的二级回复掉进兜底分支，后者的判定又是反的。只修一处仍会误报。

- **`find_reply` 不扫子列表**：原先只扫 `replies` / `top_replies` / `hots` / `top` 的**顶层**条目，
  而二级回复挂在各评论的 `replies` 下，正常可见的楼中楼永远命中不了，只能掉进 `kind="reply"`
  兜底分支。现在按原始顺序深度优先递归进 `replies`（父在前、子按列表顺序）；`replies` 为空、
  非列表、多层嵌套都能走，同一对象按 `id()` 去重，防重复扫描与自引用打转。命中的桶名带 `.sub`
  后缀（`replies.sub`、`top.upper.sub`），复核日志能直接看出是在楼中楼里找到的。
  `reply/reply` 的楼中楼查找（`_scan_list`）共用同一套递归实现。
- **兜底分支把公开回复判成「仅自己可见」**：原实现匿名 `reply/reply` 查到 `probe_item` 就判
  `state=self_only`——匿名都能查到，恰恰说明它对所有人可见。改成两段：
  1. 先匿名查：查到 → 按条目分类（折叠/不可见照旧），其余判 `visible`；
  2. 匿名查不到 → 登录视角再查：登录能看到 → `self_only`（条目自身标了折叠/不可见则保留更具体的状态）；
  3. 两段都查不到才判「没了」：只有**登录**视角的 `12022` 才算根评论没了 → `deleted`，
     其余一律留 `unverified`（不重新引入已废除的 `missing`）。
- **「查询失败」不再被当成「查不到」**（同一误判类的另外两个入口，一起堵）：
  1. 匿名楼中楼查询返回风控（`-403` / `-352` 等）/ 网络 / 结构异常 → 记 `unverified` + `error`，
     不再继续拿登录视角反推「仅自己可见」；
  2. 主列表匿名翻页失败原先被 `break` 吞掉、`code=0` 但 `data` 结构异常的响应也算「没查到」，
     两者都会走到「登录视角命中 → `self_only`」；现在 `scan_pages` 把错误冒泡、
     `_wbi_payload` 对结构异常直接报 `payload:data`，前者判 `unverified`，后者不再冒充命中。
- 新增 13 条回归测试；`test_回复用父评论当root找人` 里编码旧（错误）语义的 `self_only` 断言已改掉。

## v1.8.10 — 2026-10-27

### 修复自检发现的四处问题

- **复核丢 `type`**：`schedule_verify` 不传评论区类型，复核一律按视频（`type=1`）查。
  动态评论区（`type=17`）的评论与回复会查到错误的评论区，永远判 `unverified`。
  现在从发送处把 `oid_type` / `reply_type` 透传下去。
- **二级回复用错 root**：`kind="reply"` 的存在性探测拿「回复自己的 rpid」当 root，
  查的是它下面的子回复，永远找不到自己。现在 `_send_reply` 把被回复的父评论 rpid 传下来，
  按父评论的楼中楼找目标。
- **翻页无效**：`scan_pages` 翻页时仍带 `seek_rpid`，服务端每次都重新定位回同一页，
  `pagination offset` 形同虚设。现在翻页显式 `seek=False`；默认最多翻到第 2 页，
  异常路径请求数从 7 降到 5。
- **`WATCH_LOG_ACTIVE_CAP` 配置没被消费**：schema 有配置项，`append_watch_entry` 只读模块常量，
  用户改配置无效。现在配置优先。

### 顺带

- `check_visibility` 里永远不会走到的 `view="both"` 分支删掉（匿名命中会直接返回）。
- 新增 6 条回归测试：type 透传、翻页不带 seek、回复按父评论找自己、发送侧透传 type / 父评论、
  配置 cap 生效。

## v1.8.9 — 2026-10-27

### 归档写入幂等

- `_archive_entries` 按月追加时按 `(time, bvid)` 去重：异常重试或手工恢复同一份 watch_log 时，
  归档文件不会越攒越大。读取侧本来就去重，这里补的是冷数据本身的幂等。
- 去重键抽成 `_entry_key()`，归档与 `load_watch_entries()` 共用，避免两处规则漂移。

### 删掉废弃的 @register

- 本机内核 `Star.__init_subclass__` 已自动注册插件类（实测 `star_map` 有该类、`star_cls_type` 指向它），
  加载器随后又用 `metadata.yaml` 覆盖 name/author/desc/version/repo；所以 `@register` 既不生效、
  又让版本号出现两处（删前 `main.py` 是 1.8.7、`metadata.yaml` 是 1.8.8）。
- 删掉装饰器与 `register` 的 import；文件头 docstring 里残留的 `1.7.2` 一并清掉。
- 之后版本号只改 `metadata.yaml` 一处。
- 状态命令里的版本号也改成读 `metadata.yaml`（原先硬编码 `1.7.2`），以后只需改一处。

## v1.8.8 — 2026-10-27

### 评论复核改成 rpid 定点 + 双视角 + 两时点

- **根因**：原实现只在评论首页 20 条里找 rpid，热门视频 90 秒就能把新评论顶出首页，于是把
  「查不到」当成「没发出去」；而且只复核带 @ 的评论，普通评论被折叠/被吞没有任何信号。
- 改用 `x/v2/reply/wbi/main` + `seek_rpid` 定点定位（`mode=2` 仅按时间），命中范围扫
  `replies` / `top` / `top_replies` / `hots`。
- 90 秒只做「乐观确认」；查不到记 `pending`，10 分钟后用**匿名 + 登录双视角**判定：
  匿名查不到、登录查得到 = `self_only`（仅自己可见）。两视角都空才用 `reply/reply` 探测，
  登录视角也 12022 才判 `deleted`。
- 状态从 3 个扩到 7 个，`missing` 语义废除；接口层失败一律 `unverified`，不再冒充「被吞」。
- 所有成功发出的评论与回复都复核（不再只限带 @）。

### 修 WBI 签名：参数含 JSON 时必失败

- `sign_wbi_params` 缺两步标准处理：参数值里 `!'()*` 过滤、`urlencode` 后再拼串。
  参数含 JSON（如 `pagination_str`）时签名与服务端不一致，`wbi/main` 实测返回 `-403`。
- 修正后同一请求返回 `code=0`；搜索接口回归验证 `code=0`。

### watch_log 改按月归档

- 写入侧不再硬截断 200 条：主文件保留最近 500 条（`WATCH_LOG_ACTIVE_CAP`），溢出的按月写
  `data/watch_log_archive/YYYY-MM.json`；读取侧 `load_watch_entries()` 合并归档 + 主文件。
- 归档失败时**不裁剪**主文件，不丢记录。
- 修掉 `_save_json(WATCH_LOG_FILE, watch_log[-200:])` 这个会砍掉主文件多余条目的回写方式。
- 卡片墙、历史详情、自检计数改读全量。

### 新增收藏夹投喂池

- 配置 `PROACTIVE_FAV_FOLDERS`：支持 media_id 或带 `fid=` 的收藏夹链接。
- 新来源 `fav` 在配额顺序里排第一；失效视频（`attr != 0`）自动跳过。

## v1.8.7 — 2026-10-25

### 私信失败的真因：DEDE_USER_ID 没填

- **现象**：点「测私信」失败，界面提示「Cookie 失效 / 对方关闭私信 / 风控」——全指向错方向。
- **真因**：`_send_bili_private_payload` 要求 `msg[sender_uid]`（发送者 UID，取自 `DEDE_USER_ID`）
  必须是数字；本机这项为空，函数在发请求**之前**就 `return False`。
- **修法**：`DEDE_USER_ID` 不合法时，从 nav 接口自动识别自己的 UID（只缓存到实例，不回写配置）。
  实测本机 Cookie 有效，但 Bot 账号与主人账号不是同一个号。
- 「测私信」加前置检查：Cookie 不可用或缺 `BILI_JCT` 时直接给准确原因，不再落到笼统的「发送失败」。
- 失败提示补上「检查 DEDE_USER_ID」这条线索。

### 已知限制

若 Bot 账号与主人是**同一个号**，B站 会拒发（sender == receiver 被主动拦下），需要两个号才能测私信。
## v1.8.6 — 2026-10-25

### 自检页加「测私信」「测提及」

- **测私信**：给主人（`OWNER_MID`）发一条测试私信，验证 Cookie 与私信接口是否通。
- **测提及**：在**最近看过的一个视频**下发一条带真 @ 的评论。映射走
  `core/mention.py::build_mention_map(OWNER_BILI_NAME, OWNER_MID)`——只往正文拼 `@昵称`
  是纯文本，B站 不会推送，所以结果区会显示 `@映射` 是否为空。
- 路由 `POST trial/test`，body `{"kind": "private" | "mention"}`。
- 两个按钮共用 **30 秒冷却**（都是真实写操作）；未知 `kind` 直接报错，不猜。
- 结果区：私信显示收件人与内容；提及显示视频 / oid / @映射 / 评论正文。失败给具体原因
  （Cookie 失效 / 评论区关闭 / 敏感词 / 风控）。
## v1.8.5 — 2026-10-25

### 修「看过的视频」没有封面

- **根因**：写 `watch_log` 时取的是 `video.get("pic")`，而候选字典里根本没有 `pic` 键；
  真正带封面的是 `analysis_info`（合并了 view API 的结果）。实测三条记录 `pic` 全是空串，
  所以前端只能显示「无法获取封面」。
- 改为 `analysis_info.get("pic") or video.get("pic", "")`，共 5 处写入点
  （`_run_proactive_inner` 三处、`_run_special_follow_inner` 两处）。
  中途误改了一处**搜索候选构造**（那里没有 `analysis_info`，会 NameError），已回退。
- 前端封面 `img` 加 `referrerPolicy = "no-referrer"`，避开 B站 图床的防盗链判定。
- **老记录不会自动补封面**：那几条写入时就没存，只有之后新刷的才带。

### 冷却 300 秒 → 30 秒

300 秒实测太钝——一轮本身就要一两分钟，跑完再罚站五分钟才能继续。30 秒足够挡住连点。
## v1.8.4 — 2026-10-25

### 防连点

- 「刷一个」加冷却：两次真刷至少隔 **300 秒**（`LIVE_COOLDOWN_SECONDS`）。冷却期按钮禁用，
  剩余秒数显示在提示行（按钮文字仍保持 4 字以内）。
- 冷却状态存在后端（plugin 实例属性），**刷新页面也拦得住**——按钮 disabled 只能挡当前页面。
- `GET trial/live` 返回 `cooldown_remaining` / `cooldown_total`，页面初始化时据此恢复禁用状态；
  被拒时返回 `retry_after`，前端立刻进入倒计时而不是只弹一句原因。
- 每刷一次都是一组真实的 B站 写操作，风控是累积的，这是加冷却的理由。
## v1.8.3 — 2026-10-25

### 试运行改成真的刷一个视频

- 自检页的「试运行」按钮改为**「刷一个」**：不再干跑，而是走主流程
  `_run_proactive(max_watch=1)`——真的取视频、分析、评价、**按配置互动**，并且真的写 `watch_log`。
- 一轮可能 1~3 分钟，所以改成后台任务 + 轮询：`POST trial/live` 立即返回启动结果，
  `GET trial/live` 返回 `running` / `elapsed_ms` / 这一轮看的视频与动作。
- 结果区显示：看了哪个视频、几分、什么心情、动了哪些手（点赞/投币/评论/@）、它说了什么。
- 重复点击会被拒（上一轮没跑完时返回 `started: false` 与原因），避免并发刷视频。
- 保留原干跑接口 `POST trial`（只取视频预览、不写任何东西），排查链路时仍可用。
## v1.8.2 — 2026-10-25

> 1.8.1 未单独发布，WebUI 整体重构与用量台账合并进本版。

### 用量与成本台账（后端）

- 新增 `core/usage.py`：把每次模型调用的 token 记进 `usage_log.jsonl`（按天裁剪 30 天），
  可按天 / 按用途 / 按模型聚合，并给出今日预算使用率。
- `core/llm.py` 三处埋点：AstrBot provider 走 `TokenUsage`（未缓存输入 / 缓存输入 / 输出三段，
  缓存输入单独记，因为它单价低一个量级）；独立 OpenAI 兼容 API 走 `CompletionUsage`
  （含 `prompt_tokens_details.cached_tokens`）。用途名随 `SUMMARY` / `GENERATION` 等分开记账。
- 新增只读路由 `GET usage/stats?days=1`：窗口汇总、今日、按用途、按模型、每日明细、预算使用率。
- 记账永不抛异常：盘满、只读、半行 JSON 都只跳过，绝不影响业务。

### WebUI 整体重构（前端）

样式层重建为 `pages/bilibot/design/`（tokens / base / shell / components / pages / studio / motion
＋ 第二轮 motion-pro），外壳改为悬浮玻璃侧边栏 + 粘性顶栏 + 内容列；深浅色、页面分层转场、
指针光照、滚动叙事、浮层景深。旧 `styles.css` / `creator.css` / `theme.css` 删除。

### 已知限制

- 媒体理解模块（`core/media/understanding.py`）**尚未接入主流程**（全仓无实例化点），
  所以没有它的「缓存命中率」可讲；用量台账只覆盖真正在跑的模型调用。
## v1.8.0 — 2026-10-24

### 新增

- **真 @ 提及**：发评论时带上 `at_name_to_mid` 映射，B站 才会把正文里的 `@昵称` 解析成
  真实提及并通知对方；读回 `content.members` 有值即为成功。纯文本 @ 不会通知。
- **评论复核**：带 @ 的评论发出 90 秒后读回一次，确认真的可见；被折叠或被吞都记进
  `comment_verify_log.json`。`missing` 只表示「没在前 20 条里」，不等于被删。
- **看过的视频页面**（`pages/history`）：封面卡片墙、按分数 / 心情 / 来源 / 是否推荐过 /
  是否评价失败 / 关键词筛选、分页、详情抽屉。
- **详细程度档位** `ANALYSIS_DEPTH`：`subtitle_only` / `lean` / `standard` / `deep` / `custom`。
  `standard` 与旧版行为逐项一致；非 `custom` 档时预设覆盖单项配置。
- **候选去重**：同一 BV 只留播放量最高那份（总是生效）；标题高度相似的可选合并
  （`DEDUPE_SIMILAR_TITLES`，默认关）。
- **陪伴联动**（可选）：`PC_BRIDGE_ENABLE` 开启后，QQ 推荐可借用
  `astrbot_plugin_private_companion` 7.0.0 的人格生成与通道投递，失败自动回退到本插件直发。
- **对外 provider 门面**：`extension_api.companion_v2_status()`，供陪伴插件在
  `/integration/manifest` 中识别本插件。

### 行为变更

- **HTTP 412 不再重试**：B站 风控页返回 HTML 而不是 JSON，原来会被当成网络错误重试三次；
  现在直接清 WBI 缓存并返回 `{"code": -412}`，避免加重限流。
- **先落账后互动**：评分一出就先写 `watch_log`，后续互动失败也不会丢「看过什么」。
- **包名**：`astrbot_plugin_bilibili_ai_bot` → `astrbot_plugin_bili_scroll`（目录、模块名、
  `PLUGIN_ID`、WebUI 路由、数据目录全部随之变更；从旧版迁移需重命名 `plugin_data` 目录）。
- **显示名**：`我会自己刷B站`；版本号 `1.7.2` → `1.8.0`；`repo` 清空，不再接受市场更新覆盖。

### 新增配置项

| 配置 | 默认 | 说明 |
|---|---|---|
| `ANALYSIS_DEPTH` | `standard` | 看多细：只看字幕 / 省 token / 标准 / 看更细 / 自定义 |
| `ANALYSIS_SUBTITLE_CHARS` | `1500` | 送进提示词的字幕上限（仅 `custom` 档生效） |
| `ANALYSIS_RESULT_CHARS` | `1600` | 分析结果进上下文的截断长度（仅 `custom` 档生效） |
| `MEDIA_MAX_FRAMES` | `8` | 视觉分析抽帧上限（仅 `custom` 档生效） |
| `MEDIA_TOKEN_BUDGET_DAILY` | `50000` | 每日媒体理解 token 上限（仅 `custom` 档生效） |
| `DEDUPE_SIMILAR_TITLES` | `false` | 是否合并标题高度相似的候选 |
| `PC_BRIDGE_ENABLE` | `false` | 是否借用陪伴插件的人格与通道 |

`VIDEO_VISUAL_ANALYSIS_POLICY` 增加第三个取值 `never`（完全不做视觉分析）。

### 开发

- 新增模块：`mention` / `verify` / `history` / `analysis_depth` / `dedup` / `pc_bridge` / `extension_api`。
- 测试：`pytest tests -q` → `450 passed`，另有 1 个上游既有失败
  （`test_video_diagnostics.py::test_failed_download_records_underlying_reason`）。
