# autowriter / deskcore（aw）交接（2026-12-09 起）

> **先读 TV 的 [docs/roc-1.0-release.md](https://github.com/TangVarie/truth-vault/blob/main/docs/roc-1.0-release.md)（扶摇ROC 1.0 版本说明，2026-12-17）**：五个仓各管什么、1.0 审查结论与修复、已知限制、等 owner 拍板的都在那份里；12-09 那份四库交接留作历史。待办只有一份，在 TV 的 `OPEN-ITEMS.md`；决定在 TV 的 `DECISIONS.md`。这一页只写 aw 自己的。
> 以前的交接（10 月到 11-23）原样挪到了 [docs/history/HANDOFF-aw-2026-10-to-11-23.md](docs/history/HANDOFF-aw-2026-10-to-11-23.md)。默认分支是 `claude/xhs-content-workstation-BSEuH`（不是 main）。

## 线上跑着什么

- **写作台 deskcore**（FastAPI + MCP，Railway）：发牌、借卡、存稿查重、拼交付稿、查规则（`check_rules`，编译结果来自 Jev）、导出回飞书（12-07 起写「撰稿人」一格，缺列就建）。`/health` 看 `build.commit`（合并提交前 12 位）和 `build.protocol_version`。
- **老网页工作台的代码 12-22 删了**（TV D-262）：根目录的 `app.py`、`auth.py`、`generation_service.py`、`worker.py`、`ui_feedback.py`、`Procfile`，还有 `memory.py`、`projects.py`、`image_handler.py` 里的网页部分和 `db.py` 那层 Streamlit 缓存。Railway 上两个服务用自己的启动命令（`uvicorn deskcore.app:app` 和每日 cron，抄本 `docs/railway-service-settings.json`），没人用它们。根目录其余模块（db、memory、generator、validator……）写作台还在 import，改了会影响线上。要看老代码：`git show 8cf59f2:app.py`。
- **12-08～12-15 在跑的关键能力**：迁移 025（规则留痕表 + 原子改动 / 撤销函数）、026（读 TV 当前策略版本，只读摘要）、027（多写手团队层 / 个人层隔离，W-76 / D-208）均已在生产执行；可选迁移 `028_batch_commit_helpers.sql`（存稿小批写入 61→5 趟，TangVarie/autowriter#221）**已在生产库执行生效（D-224）**；项目背景卡支持运营面板上传 + 写手个人层覆写（`TangVarie/autowriter#211`、`#219`，TV D-193、D-213、D-221），**`DESKCORE_CONTEXT_CARD=1` 已拍板开启（D-224，`DESKCORE_CONTEXT_LIBRARIAN` 在 2027-02-08 W-62 结束前保持关闭）**；W-62 ②③（北京日单双号留出、读者评论数、曝光版本）在跑，**2027-02-08 前不动对照口径**。
- **写手端与团队须知（D-221 / D-223）**：WorkBuddy 或 DSH 桌面插件，当前 `protocol_version` 为 `fb71e6f2580e`（2026-12-31 升版，见下一节；DSH 桌面插件自己会拉新的，写手不用做什么，还在用 WorkBuddy 的重导一次 skill）。写手钥匙一人一把（`user_id != team_id`）：新记规则默认落个人层（只管自己），要同事也用就自己分享，规定页 `v4` 个人链接含本人编辑权限**请勿转发他人**；2026-12-09 15:43 UTC 分层后的新稿仅本人可替换或单查，分层前的本团队存量老稿已放开同团队写手替换（`replaces_version_id`）与单查（`check_rules`）。`DESKCORE_WRITER_NOTICE` 全员通知播至 2026-12-23 23:59（北京时间）自动停播。

## 12-31 精品贴由运营指标触发（TV D-311）

改了什么、怎么撤在 `docs/deskcore.md` §3.72。没有迁移、没有新依赖、不加变量，协议没变。**合并会重启写作台一次**，挑写手不写稿的时候合。

- 运营在运营面板上给项目加一条指标「精品贴」，面板三分钟交过来一次（新路由 `POST /ops/goals`，钥匙还是 `DESKCORE_OPS_TOKEN`），写作台没写够就在每批里自动排几篇（最多三分之一），并说还差几篇。没有这条指标的项目一个字不变。
- 写手说了写哪种贴就照写手的，只在末尾提一句还差几篇。
- 指标只放在进程内存里：重启后三分钟内面板会再交一次。和 linkcheck 先上哪边都行。
- 上线后看：日志里有没有 `ops goals goals=N matched=M`；`matched` 比 `goals` 少，就是有项目在运营面板上没对上写作台代号。

## 12-31 精品贴单开一条通道（TV D-310）

改了什么、怎么撤在 `docs/deskcore.md` §3.71。没有迁移、没有新依赖、不加变量。**合并会重启写作台一次**，挑写手不写稿的时候合。

- 精品贴原来和产品贴共用一条通道。现在规则（方向档多一个「精品向」）、参考帖、卡面提醒、存稿提示都分开。写手说「这批写精品贴」才走这条，没说不变。
- 协议 `ba62272d1daa` → `fb71e6f2580e`。老 skill 照样能用。
- 上线后记下部署日期（W-62 读数分段）；第一批精品贴写出来以后，看卡面那三条自查写手照没照着做。

## 12-30 首页工作流图：五处数法（TV D-304）

首页 12-30 报了 6 个问题，这一头有 3 个是误报，数法在 `docs/deskcore.md` §3.65「12-30 改的五处数法」，怎么跑、怎么退在 runbook §1.29。写手看不到变化，协议没改，没有新依赖。**合并会重启写作台一次**（只因为 `doctor` 多了一条说明）。

- 新迁移 `033_flow_signals_counting.sql`：只重建 `flow_signals(_part)`，键没变。**生产库 12-30 05:18 UTC 跑过了**（负责人当天点头），读回来五个数都对；函数体和仓里这一份逐字一样（md5 核过）。首页最多半小时换成新数，不用等写作台重新部署。
- 给卡规则、判稿口径、打分模型、借卡那三个数都没碰（W-62）。「建议投流」只是在首页那一格不再数，投流怎么认还是原来那样，等 2027-02-08 以后和 linkcheck 对齐。

## 12-29 交稿后提醒写手可以直接导出到飞书（TV D-302）

为什么、怎么撤在 `docs/deskcore.md` §3.70。没有迁移、没有新依赖、不加变量。**合并会重启写作台一次**，挑写手不写稿的时候合。

- 导出 12-07 就上线了，一直没人用：协议叫模型「没说就不调，也不问」，写手不知道有这回事。
- 现在交付稿后面提醒一次，说清为什么（带着稿件编号，才知道发出去的是哪篇稿）；写手说要发了还没导的，再提一次就停。写手说要导才导。没配导出目标的项目不提醒。
- 协议 `4cb330f6f6d7` → `ba62272d1daa`。老 skill 照样能用，只是不会提醒。
- 上线后看：第一次真导出成没成（12-14 加了对外视图的保护以后还没真导过），夜跑读没读到（TV 的 W-71、I-43）。

## 12-28 写作台插件 1.2.0：DSH 0.4 能装；「发现」里重新有芭梧主题

没有迁移、没有新依赖、不加变量，协议不动。**合并会重启写作台一次**，登记索引再重启一次，挑写手不写稿的时候前后脚做完。

- 插件的版本范围放宽到 0.4（`>=0.2.2-rc.2 <0.5.0-0`）。旧的 1.1.x 遇上 DSH 0.4 会被跳过：DSH 照常启动，左侧栏的「写作台」整个不见。0.4 现在只有 npm 上的预发布版，桌面端什么时候推不知道，**赶在那之前登记，写手先点更新，就不会断**。
- 修了换模式的提示：在模式菜单里选「写作台」，或者点了「写作台」没说话又点「新会话」，给模型的那一段话现在当场跟着换。
- 1.1.1 的样子（12-24）没单独登记，并在这一版里。兼容版（Intel Mac）没动：它停在 DSH 0.2.1，碰不到 0.4；换模式那个毛病它也有，没修。
- 只在 Linux 命令行版 DSH 上用假模型真起过，试到哪一步写在 `clients/dsh-plugin/README.md` 开头。**登记之后先在负责人的桌面端更新一次、开一个写作台对话，再让写手更新。**
- 代码 12-28 合了（TangVarie/autowriter#243，`636d3bf`），1.2.0 按这次提交登记进索引。
- 芭梧主题的修复见 `docs/deskcore.md` §3.43。主题自己的版本范围是 `<0.3.0`，DSH 0.3 起装不上，要在 TangVarie/dsh-bywood 那边改。

## 12-28 评论规则不占写内容的名额；写手自己分享规则；整理问写手（TV D-299）

谁能改什么、怎么算、怎么撤在 `docs/deskcore.md` §3.69。没有迁移、没有新依赖、不加变量。**合并会重启写作台一次**，挑写手不写稿的时候合。

- 写内容时不再带只管评论的软规则，名额留给管内容的；写评论那边照旧一条不少。每篇要带评论一起交的项目不变。
- 写手能把自己的规则分享给写同一个项目的同事：马上生效，只作建议，标着谁分享的、管内容还是管评论。同事不想用，只对自己关掉。
- 团队规则不再全归管理员：原来的软规则谁都能对大家停用、恢复，留痕里有名字。硬约束和所有项目通用的还是只有管理员能动。
- 每两周一次，交稿之后由写手那边的模型问一两句：哪两条重复了、哪条一直没用上。写手点头才改，不找负责人。
- 协议 `d9213fdfee95` → `4cb330f6f6d7`（老协议叫写手去找负责人）。老 skill 照样能用。
- 给卡规则、判稿口径、打分模型、分组和曝光都没碰。合并后把部署时间记进 TV D-299，W-62 读数时分段用。

## 12-28 个人风格按人总结，写手自己在规定页上改（TV D-297）

为什么、怎么算、怎么撤在 `docs/deskcore.md` §3.68。没有迁移、没有新依赖、不加变量，协议没改，写手不用重导。**合并会重启写作台一次**，挑写手不写稿的时候合。

- 有自己钥匙的写手，开场不再带全项目混在一起的改稿摘要，换成只学他自己改过的稿（贴回来的，加上他的稿子发布前改过的地方，满 3 篇才学）。学完直接生效，交稿那条回复末尾告诉他学到了什么。
- 规定页最前面多一块「我的写法」：风格和自己的规则能改字、加、删，选用在哪几个项目，一次改完。写手自己写的、改过的，AI 动不了；撤掉的，AI 加不回来。
- 自己的规则像是撞上项目红线时，那一条下面有一句提示，只给写手本人看，不拦。
- 写评论也带上写手自己的风格；改过的评论贴回来也能学。
- 给卡规则、判稿口径、打分模型、分组和曝光都没碰。合并后把部署时间记进 TV D-297，W-62 读数时分段用。

## 12-25 仓转私有的准备（TV D-294 / S-25）

为什么、怎么切、怎么撤在 `docs/deskcore.md` §3.67。没有迁移、线上没有新依赖、协议没改。**合并会重启写作台一次，写手看到的和以前一样。** 12-25 owner 又定先不转、继续公开，这个 PR（TangVarie/autowriter#238）留着草稿，想转时再合。

- 写作台能发一条 7 天有效的 skill 下载链接（走 `/v/{令牌}`，没有多开免钥匙的地址；skill 头上有客户名，不能谁都能下）。升级提醒还是指 GitHub，配 `DESKCORE_SKILL_FROM_DESK=1` 才换；配之前先有人在 WorkBuddy 里真传一次。
- 插件索引能登记 npm 上的版本了，还没发。发布和写手换装的步骤在 `clients/dsh-plugin-index/README.md`。
- CI 不再对开着 PR 的分支跑两遍，pytest 按核数并行，用例没少。
- **本仓转私有之前还差**：插件发 npm 并登记、写手都换装、skill 上传试过并打开开关。

## 12-24 交稿页、规定页、插件打开页换成设计系统 v7.0（TV D-284）

每一页现在什么样、怎么撤在 `docs/deskcore.md` §3.66。没有迁移、没有新依赖、不加变量，协议没改。**合并会重启写作台一次。**

- 交稿页：标题、正文、话题、每条评论都能单独复制；顶上一排数跳到第几篇；键盘能换篇、能复制；改稿后刷新会停到改过的那一篇。整篇复制出去的内容一个字没变。
- 规定页：宽屏分两栏，规则在左；全守住的规则不画条，画出来的都是有没守住的。写的字、开关和表单都没动。
- 发出去的旧链接照样能开，打开就是新样子。
- 桌面插件（`clients/dsh-plugin` 1.1.1）：点侧栏后没打开时，「正在打开」换成一句提示和一颗「再开一次」，不再两句同时出；图标换色。兼容版同步（`1.0.1-compat021.4`）。1.1.1 没单独登记，并进 1.2.0（见上面 12-28 那一节）；兼容版不用专门让人重装。
- 给卡规则、判稿口径、打分模型、分组和曝光都没碰。

## 12-24 背景卡的红线从最多 8 条放到 12 条（TV D-282）

怎么算字数、为什么在 `docs/deskcore.md` §3.47。没有迁移、没有新依赖、不加变量。和下面那一节一起合，**写作台只重启一次**。

- 教育、处方药这类光法规底线就占 5 条，客户自己的只放得下 3 条。现在客户的最多放 7 条；多出来的几条另算字数，不挤事实。8 条以内的卡渲染出来一个字不变。写评论时带的红线也跟着放到 12 条。
- **要先部署写作台，再部署三省六部**：资料行上的 `card_fit` 现在写 3，三省六部看到 3 才出多于 8 条的卡。反过来也不坏：旧的那边看到 3 照旧出 8 条以内的。
- 撤回要小心：已经整理出多于 8 条红线的卡，旧写作台整张不认，那个项目的简报里就没有卡，**也不会自动退回上一版**。先用 `context-retire` 退掉这几张，再撤写作台。
- `deskcore/context.py` 改了，三省六部那份逐字节副本要跟着换。

## 12-23 行业知识用不上时，说一句（`knowledge_gap`）

每一句什么时候说、怎么算、怎么撤在 `docs/deskcore.md` §3.60。没有迁移、没有新依赖、不加变量。**合并会重启写作台一次。**

- 负责人要的：行业知识没人核、或者这个项目一条都没有，写作台要提醒（面板弹窗是 linkcheck 的另一个合并，先后都行）。`open_project` 回包多一个 `knowledge_gap`，模型在开场念它的 `message`，只念一次，照常写。12-24 起 `comments_for` 也带：写评论不用先开项目，只写评论的人原来听不到；同一个对话里念过就不再念。
- 现在线上唯一的包一条都没核、没有项目订它，所以合并后**每个项目开场都会多这一句**；订上包、有人核过，就变成「还有几条没核」，全核过就没有了。
- 没读到库、`default_params` 坏了都不说，不会把故障说成「一条都没有」。待核的内容照旧到不了写手。
- 协议 `d55e604f2184` → `d9213fdfee95`（「开场」多第 5 项，写评论第 1 步多一句），DSH 桌面插件自己会拉新的。给卡规则、判稿口径、打分模型、分组和曝光都没碰。
- `deskcore/knowledge.py` 改了，三省六部那份逐字节副本要跟着换（校验和写库那几段没动，晚一点换不影响起草）。

## 12-22 交稿页和规定页重排（TV D-277）

每一页现在怎么排、说明去了哪、怎么撤，在 `docs/deskcore.md` §3.66。没有迁移、没有新依赖，协议没改。**合并会重启写作台一次。**

- 只动 `deskcore/viewpage.py` 怎么画：说明字收进规定页页尾一个「口径和怎么改」，一条规则一行，停用 / 恢复画成开关，体检只在有事时出声；交稿页像一篇真帖，复制按钮贴着它复制的东西。
- 没动：读库、判法、口径、链接、`POST` 那几步、复制出去的内容。工具说明只改了 `my_rules` 里教人用规定页的那一句（右边的开关、点开那一条才有复制的话），协议号不变。发出去的旧链接照样能开，打开就是新样子。
- 顺手修了一处：交稿页上从标题第一个字开始拖选，原来会丢【标题】，贴进飞书认不出标题；现在带得上。

## 12-22 首页工作流图要的数：`GET /ops/flow`（TV D-274）

设计、每一段给哪一格用、怎么撤在 `docs/deskcore.md` §3.65；看不到数时怎么查在 runbook §1.28。写手看不到变化，协议没改，没有新依赖。**合并会重启写作台一次。**

- 新迁移 `032_flow_signals.sql`：两个只读函数，只回个数和时刻。**生产库还没跑**，等负责人确认；先后都行，没跑时那个路由回 503，首页的图写「看不到」。
- 新路由 `GET /ops/flow`（`deskcore/flowinfo.py`）：给运营面板的监控服务用，钥匙是已经配好的 `DESKCORE_OPS_TOKEN`，不用加变量。
- 写手工具：断在半路的（服务端把那次调用取消了）和按规矩回绝的，不算成功也不算失败，断了几次、成了几次另有 `cut_24h` / `cut_streak` / `ok_24h`。写手那头等不及先断开的照样跑完、记成 `ok`，要看 `p95_ms`（本机试过，`docs/deskcore.md` §3.65）。标了「暂时不用」的项目不算没做成的卡。
- 借卡那一段只有三个数，不回时刻、总次数、哪天、哪个项目（W-62）；给卡规则、判稿口径、打分模型、分组和曝光都没碰。
- 面板那一头是 linkcheck 的另一个合并，先后都行。它要认几个新键（`cut_24h` / `ok_24h` / `cut_streak`、`last_review_sent`、`notes_today`），没认之前：全断开的工具写成「这几天没人用」，刚出过一张资料太少的卡会误写「有一家没回话」。
- **跑完 032 要量一次**：两部分在生产上各要多久没量过（本地几万行的假数据是 0.3 秒和 0.7 秒），超过 3 秒告诉工程。

## 12-22 协议升版：压短、改准，查重先报、存档可只给 id

设计、数字和怎么撤在 `docs/deskcore.md` §3.64。协议 `00ff79b30fcc` → `d55e604f2184`，没有迁移、没有新依赖。合并会重启写作台一次。

- **协议和工具说明压短约两成**（合计约 7.5 万字 → 6.2 万字），补上后来加的五个工具，「团队共用一个身份」改成团队的 / 个人的（TV `OPEN-ITEMS.md` ROC-13）。
- **`check_drafts` 先报代码能算的问题**（禁词、字数、同批重复、混进正文的标记）：只提醒，不改判定；`DESKCORE_CHECK_EARLY_HINTS=0` 关掉这一项（`draft_id` 没有开关）。
- **`score_drafts` 可以只传 `draft_id`**，不用把正文再打一遍；老用法不变。回包的 `saved_text` 说明存进去的是哪一稿。
- 给卡规则、判稿口径、打分模型、分组和曝光都没碰；两组写手看到的一样，同一天起变。W-62 周报里「每次必须改条数」的绝对值从部署那天起可能略低一点（两组一样），原因见 §3.64。

## 12-22 核对报告里的五件内部加固

写手看不到变化，协议没改（`protocol_version` 不变，不用重导 skill）；都不碰 W-62 的给卡规则、判稿口径、打分模型。合并会重启写作台一次。

- **改稿查重排除旧版在库里比**（`docs/deskcore.md` §3.63）：新迁移 `031_dedup_exclude_versions.sql`（只加一个只读函数，**生产库还没跑**，等负责人确认；先后都行）。没跑时照旧把项目的历史指纹拉回来比，结果一样、只是慢；本地 PostgreSQL 16 上逐篇比过两条路。
- **`projects.default_params` 的七个写入方排同一个队**（§3.23 (I)）：评论占比、飞书标签、交付格式、归档、飞书表位置、知识包订阅（面板和 CLI）都先拿这个项目的写锁（`migrations/009` 那把，跨进程）、锁里重读再写，两边同时改不再互相盖掉。排队 20 秒等不到就说「正忙，稍后再试」。挡不住的：有人在 Supabase 里手改、部署交接那几十秒里还在跑的旧版本。
- **`GET /ops/context?codes=A,B,C`**（§3.55）：运营面板一次问几个项目的背景卡，不再一个一个问；单个 `code` 不变。面板那一头是 linkcheck 的另一个合并，先后都行。
- **自动起草失败说明**补上 `internal`（§3.61）；**`deskcore/knowledge.py` 的指纹**钉进测试：改了它就提醒把三省六部那份副本一起换掉。

## 12-22 背景卡事实不再被红线挤没、传文件不白等、条目带出处原文（最新；和三省六部那一半一起上，这边先部署）

- **背景卡**（ssll-33，`deskcore/context.py`，`docs/deskcore.md` §3.47）：每次一定带的改成品类和人群、**前 3 条事实**、全部红线；精简版从 500 字放宽到平时填到 900 字，两档最长都不超过 1300 字。写进资料行的每一段多一个 `card_fit`，三省六部看到它才把全部事实留在卡上。以前整理的卡照样能用，但删掉的事实要重新整理才回来（花多少、怎么做见三省六部仓 `HANDOFF.md`，要 owner 点头）。
- **传文件**（ssll-21 / aw-25）：运营面板传的文件存下就能开工；写手在对话里分段贴的照旧等 90 秒。
- **知识条目的出处原文 `quote`**（ssll-27，§3.60）：存、导入导出、面板保存都不丢，只给面板上核的人看，写手的三个出口都不带。
- `deskcore/context.py` 和 `deskcore/knowledge.py` 都改了，三省六部那边的逐字节副本要一起换。

## 12-21 评论默认放进代码块交、贴主回复另一段（评论组需求）

评论组 12-21：写作台每个新对话交出来的评论都带序号，复制进表单要删序号，写手每次都得补一句「整理成能直接复制的版本，帖主回复单独列出来，不要序号」。现在 `score_comments` 对**所有项目**回 `delivery_copy`（读者评论一段、贴主回复一段，一行一条、不编号不加标签）和 `delivery_copy_next_step`（各放进一个代码块交）；`comments_for` 的 `next_step` 多一句同样的话。配了飞书那一列的项目，`delivery_column.text` 改成只有读者评论（贴主回复在第二个代码块）——12-21 只读核过生产库：途鸽「维护评论」218 格没有一格放贴主那一行（贴主的写在「随贴评论」），这一格的行数又是「已铺几条」（TV D-150），所以贴主回复不进这一格；依据和改回去的办法见 `docs/deskcore.md` §3.62。只改回包和工具说明：协议 `00ff79b30fcc` 不变，写手不用重导 skill；0 迁移、0 新变量、0 新付费调用。测试 `tests/test_comment_delivery_copy.py`。

## 12-28 行业知识机器核对（D-298）

起草的事实条目由三省六部逐句拿官方原文核，每一句都对得上的直接存成已核给写手，其余照旧待核（开关 `KNOWLEDGE_CHECK` 在三省六部，默认关）。写作台只多带两样给面板：条目的 `check`、单子的 `passed` / `fixed` / `held`；写手看到的东西一个字不变。机制在 `docs/deskcore.md` §3.61「机器核对」。

## 12-18 自动起草知识包（D-238 续）

负责人 12-18：「直接总开关打开呀，没核实过的就直接不通过不进入」——开关 `DESKCORE_KNOWLEDGE=1` 当天已设、部署成功（待核的照样给不到写手）；「一个知识包基础知识从哪里来？……总不能直接让运营一条条手填，运营是核实以及补充」「网页搜索用模型自带搜索，然后小红书用我们的 linkcheck 的实时端口」。于是**机器起草、人核**，机制在 `docs/deskcore.md` §3.61：

- **写作台这一头**（本仓）：`knowledge.add_drafts`（只新增待核：只插库里没有的 key，不碰包头、不碰已有条目，一律待核、名字「自动起草」，每条一版）；`deskcore/knowledge_drafts.py`（单子和小红书摘要的形状、收拾、读写）；`POST /ops/knowledge` 多一个 `action=draft`（下单：要填名字，一个包同时一单、全部最多 3 单），`GET ?pack=` 多回 `drafts`（最近 5 单、计数、失败的中文）；请求体上限 64 KB → 320 KB（带摘要）。写作台照旧一次模型都不调。
- **新迁移** `030_knowledge_drafts.sql`（单子表；只授 `service_role`，开 RLS，幂等；基线带同一段；本地 PG16 `sql_parity_check` 全过，17 种写法）。**12-18 已在生产库执行**（Supabase 迁移记录名 `aw_030_knowledge_drafts`，见 TV `DECISIONS.md` D-239「执行」；runbook §1.26）。
- **另两头**：运营面板（linkcheck）「行业知识」页每个包下面一栏「自动起草」，用它的小红书实时端口采摘要后下单；三省六部 worker（sanshengliubu，开关 `KNOWLEDGE_DRAFT_JOBS`，12-18 10:33 UTC 起开着）认领、用模型自带的网页搜索查出处起草，出处必须是真搜到的链接（D-240 起「用户视角」条目例外：可以引面板采的小红书摘要，出处写「小红书用户说法」、不带链接，一律小心说，见 `docs/deskcore.md` §3.61）。各自一个 PR。
- **测试**：`tests/test_knowledge_drafts.py`；`tests/sql_parity_check.py` 的 `_check_knowledge_drafts`。

## 12-18 行业知识库（D-238；开关 12-18 已打开）

团队反馈写作台「只知道名词、不懂方法论，评论浮于表面只有情绪」。负责人定做**通用解法**：一个行业 / 领域一个知识包，所有项目、所有输出环节共用；教育（国际课程）只是第一个试点包。同一天负责人又定：条目要**实时更新和编辑**、**接进现有的运营面板**、**每一条不由总控决定**——团队在面板上改、核、退，改完写手下一次就用上。机制全在 `docs/deskcore.md` §3.60，写法在 `docs/knowledge-pack-template.md`。

- **新模块** `deskcore/knowledge.py`：条目校验（九种类型、包自己声明的标签维度、别名、要点、注意、出处、说法、版本、状态、核对人；只有「已核」的给写手模型）、Markdown 模板读写（读回来一字不差）、不调模型的别名匹配、按出口量预算的渲染、导入 / 导出 / 退役（都留名、每写一条存一版）。
- **面板改** `deskcore/knowledge_ops.py` + 两个服务对服务路由 `GET` / `POST /ops/knowledge`（同 `/ops/context` 那把 `DESKCORE_OPS_TOKEN`）：看包、看条目（三种状态，谁建 / 谁改 / 谁核、有毛病的中文）、看一条的最近 10 版；新建 / 改一条、核过 / 退役 / 改回待核、建包 / 改包、按写作台代号订 / 退包。**每次改要填名字**（面板一道共用口令、不分人）；核对人就是点「核过」的人，没有总控那一道；带版本号，两个人同时改不互相盖掉（409 说是谁改的）；写完当场清备忘，写手下一次就读新的。面板那一头的页在 linkcheck（运营面板「行业知识」页，另一个 PR）。
- **三个出口**：`comments_for` 回包多 `domain_knowledge`（帖子对得上核过的条目才有，≤ 1800 字 / 4 条）；`open_project` 回包多 `knowledge`（一句：写到专业知识前先查）；新工具 `domain_knowledge(project_id, query, keys)`。开关 `DESKCORE_KNOWLEDGE` **默认关**：关着时一个字不变、不读库；项目没订包时也不读知识库（12-23 起 `open_project` 会说一句，见上面）。**协议 `00ff79b30fcc` 不变**（新工具算协议外，说明部署即生效，写手不用重导 skill）；Jev、判分、馆员 brief、W-62 都没动（知识块单双号都给，算项目配置）。
- **新迁移** `029_knowledge.sql`（三张表：包、条目、版本；条目和包带 `created_by` / `updated_by`；只授 `service_role`，开 RLS，幂等；基线带同一段）。本地 PostgreSQL 16 `sql_parity_check` 全过（20 种写法、重放两遍、只跑基线的库）。**生产库 12-18 已跑**（`aw_029_knowledge`，读数在 `docs/deskcore-runbook.md` §1.25）。
- **CLI**（批量用）：`knowledge-check / import [--dry-run] [--by] / export / list / subscribe [--off] / retire [--by]`；条目文件不许在 git 工作树里（同背景卡资料）。
- **负责人要做的两件都已办完**：跑 `029`（12-18）；设 `DESKCORE_KNOWLEDGE=1`（12-18 负责人「直接总开关打开呀」，07:59Z 部署成功；没核过的照样给不到写手）。试点包（国际课程，47 条）12-18 已导成「待核」（记「工程导入」），草稿文件在仓外，团队在面板上核。
- **测试**：`tests/test_knowledge.py`（91 项）、`tests/test_knowledge_ops.py`（面板改的规矩和两个路由）；`tests/sql_parity_check.py` 的 `_check_knowledge`；`tests/golden/mcp_surface_v1.json` 多一个工具、两个说明换了。

## 12-17 扶摇ROC 1.0 审查修复（D-235）

全系统 1.0 阶段审查在 aw 的修复，系统级的结论、已知限制和等 owner 拍板的事见 TV 的 `docs/roc-1.0-release.md`。**协议 `00ff79b30fcc` 不变**（工具名、参数、说明、`protocol.md`、skill 一个字没动，`sync-skill --check` 通过），写手不用重导 skill；W-62 分组、借卡、曝光写入没动；0 迁移、0 新必填变量、0 新付费调用。

- **超时与卡死**：Gemini 向量客户端加请求超时（可选 `GOOGLE_HTTP_TIMEOUT_SEC`，默认 10 秒），超时走已有的查重降级；项目写锁的进程内锁改成限时获取，拿不到回 409，不再无限期挂起。
- **W5 内联规则检查收窄（修订 D-232 第 5 条）**：只有一波判得完（篇数 ≤ `CHECK_RULES_WORKERS`，即 ≤4 篇）才内联；5 篇起必然越过 6.5 秒软截止，以前是照付 Jev 的钱、结果作废，现在不调，照旧由模型单独调 `check_rules`。见 `docs/deskcore.md` §3.59 末尾。
- **出错信息**：`/health`、MCP 兜底、存稿身份、补录指纹这几处不再把异常原文（可能带库里的行）回给调用方或写进日志，只回类型 + 错误码 + ref；写给模型的正常拒绝（项目不存在、隔离、忙、调校笔记读不到、参数错）照旧原话回；REST 坏请求体回 400，不再当空参数执行。
- **多写手口径**：缺向量提示分个人层 / 团队层（团队层要管理员补）；调校笔记提炼在多写手时用「只属于你」的口径；CLI 的 `projects/open/draw/check/ingest` 加可选 `--team`。
- **读数与报告**：飞轮结果报告的查重分母、分页少算、读失败显示 n/a 不显示 0、「W-62 样本健康度」改数 W-62 七类、有效评论率写明含我方铺评；规则体检冲突只报真不可同时满足的、`desk-readiness` 的瘦身线和规定页一致（≥30）。
- **测试与守卫**：D-232 并行读库让两条用例时红时绿，改按多重集比较；新增 MCP 工具面快照守卫（29 个工具的名字、参数、说明 sha256）；`relay_failover.py` 的 sha256 钉进测试（TV、Jev 同值）。
- **清理**：删掉没人调用的 `desk_gaps` 计算和几处死代码；README 开头、`docs/deskcore.md`、`migrations/README`、vendor 说明按现状改；deskcore 里 8 个文件的换行改回 LF，加 `.gitattributes`。
- 全量 pytest **7435 passed / 5 xfailed**（基线 7330 passed / 1 failed），`ci.yml` 里 10 段内嵌回归本地全过。

## 12-16 D-233 规定页治理摘要与个人卡主题变量

- **只改规定页**：`deskcore/viewpage.py` 的 `_governance_block` 折叠摘要改为全量计数「规则池治理建议（重复 N 组 · 可归档 M 条 · 疑似冲突 K 处）」；`M` 按 `retire_candidates` 去重 ID 数，`N/K` 按全量组数 / 处数，明细仍各列前 12 项并明确「另有 X 组 / X 处没有列出来」。三项全零且核验成功才显示「生效 N 条 · 暂无明显重复或冲突」；只有聚类没有候选时仍报聚类。
- **核验失败不补零**：达到 30 条门槛但治理数据缺失、形状不对或带 error / failed / unavailable / `ok=false` 时，摘要显示「暂无法核验」并提示刷新，不写任何 0；低于门槛仍整块不生成。`core.rules_page_data` 在 `ruleaudit.audit_rules` 抛异常时当前仍不写 `governance` 键，本轮按交接边界只改 `viewpage.py`，真实异常到页面的失败标记留作后续 core 侧决定。
- **样式与边界**：`.gov code` 改为 `1×6px` 内距、4px 圆角、`var(--head-bg)`；个人卡 details 下边线改 `var(--line)`，textarea 改 `var(--btn-line)` / `var(--btn)` / `var(--text)`。保留 16/28 正文、硬约束 / 软规则层次、个人 / 团队可见范围、`_gov_id` 脱敏与 HTML 转义、原生 `<details class="gov">` 纯服务端渲染；0 新脚本、0 内联样式、0 归档入口、0 写操作。
- **测试**：`tests/test_d233_rules.py` 27 项覆盖 29/30 条门槛、全量摘要、全零、仅重复 / 仅冲突、超过 12 组、13 种缺失 / 失败、特殊字符转义、个人 / 团队可见范围、无脚本 / 无内联样式 / 无写操作和深浅色变量；改前在基线 `63f5c86` 为 21 failed / 6 passed，改后 27 passed。与 `test_ruleaudit` / 规定页相关定向共 289 passed；2 项 `test_rules_page_edit` 日志断言及全量其余环境失败均在未改基线复现（本机 `httpx2` logger、Python 3.14 计时 / 多进程 / 非 git 工作树），以 CI 为准。
- `deskcore/protocol.md`、MCP 工具签名与 `protocol_version`（`00ff79b30fcc`）未改；0 数据库迁移、0 新依赖、0 新增外部付费请求。

## 12-15 D-232 首屏提速、规则降噪与飞轮闭环

- **W1 `open_project` 提速**：`config.py` `OPEN_PROJECT_BORROW_SEC` 默认 15→1.5（范围 0.5–20），`OPEN_PROJECT_RESPONSE_BUDGET_SEC` 默认 5.0（范围 3–20），`OPEN_PROJECT_TAIL_RESERVE_SEC` 2.5→0.5；`build_writing_brief` 过权限闸 T=0 后台起选卡，本地 4 路只读查库并行（合规规则/正反例/角度债与近期标题/改动摘要），曝光记录 `rules` 由 `_patch_exposure_rules` 后补；`tools.open_project` 不再串行查第二次 `edit_digest`。选卡不取消，动笔前 `borrow_lessons`（18 秒上限保持）兜底。
- **W2 规则池治理与 `check_rules` 三级降噪**：新增零模型费用只读模块 `deskcore/ruleaudit.py` 与 CLI `rule-audit [--project <uuid>|--all] [--json]`（重复聚类 ≥0.88/词表重合 ≥80%、`max_len`/禁必词/是非题反向/硬软层遮蔽四类冲突、可归档 `memory_id`）；`check_rules` 硬约束全列，软建议按 `(代码命中, 团队层, 把握 p, 近 30 天, 使用次数)` 排序每篇 Top 3（代码命中或 p≥0.82），其余折叠入 `summary.folded_low_priority`，跨篇 ≥2 篇共犯聚簇为 `batch_focus_suggestions`（≤5 条）并在 `next_step` 要求合并汇报；规定页对 ≥30 条规则的项目顶部显示折叠治理建议。
- **W3/W4 齐套巡检**：`feishuexport.py` 新增只读 `desk-readiness [--days 14] [--json]`（近 N 天真实 batches 与工具调用留痕识别活跃写稿项目，含未入 `tv_project_map` 的野生活跃工作区；输出脱敏 pid 短号 / 映射代号 / 存稿批篇 / 背景卡状态 / 飞书导出配置 / 规则池条数）；`open_project` 对近 14 天已存 ≥2 批仍无 ready 卡的项目在 `counts.context` 标 `nudge_ops: true`（仅后台/规定页可见）。
- **W5 存稿并发内联规则检查**：`_judge_project_context` 加 10 分钟进程内 TTL 缓存（只缓存查到项目号的结果）；`commit_drafts` 放锁后若剩余预算 ≥4 秒且项目有已编译规则（`rule_compiles` inner join `memories` 一行探测），与通用评分并发跑轻量 `check_rules`（软截止 6.5 秒）；两者按时完成且无未判完规则题时回包挂 `rules_check` 并改写 `next_step` 无需再单独调 `check_rules`，否则不挂、维持原兜底。**D-235 修订**：另加篇数 ≤ `CHECK_RULES_WORKERS`（4，一波判得完）才内联，更多篇照旧由模型单独调 `check_rules`（理由见 `docs/deskcore.md` §3.59 末尾）。
- **W6 飞轮结果 Cohort**：新增只读零模型 `deskcore/flywheel_outcomes.py` 与 CLI `flywheel-outcomes [--days 28] [--lag-days 7] [--json]`：当期近 7 天交付质量（正式批/篇、首轮查重直接通过率、Jev 通用评分一次通过率、规则检查零硬伤率、改稿返工率）、成熟窗口 T-21～T-7 匹配发布/保留率中位数/轻改 vs 重写及按背景卡与规则池规模分组、发布满 7 天曝光中位数/有效评论率/高表现档位篇数；W-62 只报样本量不按臂拆效果。
- **验证**：`autowriter` 定向 pytest（W1/W2/W3/W5/W6 + 契约/规定页/ownership/rulecheck/commit judge）550 passed、6 skipped；全量此前仅余与本批无关的本机环境/计时抖动项（`phrase_dryrun` 非 git 工作树、`regex_safety` 0.1s 计时、`relay_failover` 多进程文件锁、commit 0.3s sleep 297ms 边界，均在未改该模块的用例复现）；`compileall`、`sync-skill --check`（`00ff79b30fcc` 一致）通过。`truth-vault` 侧 `librarian/core.py` 新增空 delta 基线预热（`warm_active_projects` / `/librarian/warm` / `python -m librarian.cli warm-active --days 30`；curate 整库手动真跑收尾带一次，`daily-sync.yml` 夜跑步骤待有 workflow 权限的提交补入），`HANDOFF.md` 已更正首图 `--apply` 线上已执行口径（修复 101/103，有效带字样本 72/150）；`check_librarian_shortlist.py`、`check_shelf_reads.py`、`check_system_map.py` 过。0 SQL 迁移、0 新依赖、0 改 `protocol_version` 与 `surfaced_questions`。

## 12-13～12-15 收口更新（D-219 / D-221 / D-223）

- **规定页首屏减负与动态提示**（TangVarie/autowriter#216，`7710788`，`docs/deskcore.md` §3.56）：打开规定页直接先看规则正文，说明收进默认折叠；顶栏「本周方向」仅在团队规则存在在用的「评论区：本周方向」时动态出现；背景卡未对写手开启时明确写「还没给写手打开」；页面异常求助文案统一为「请截图发 owner」。
- **写手个人背景卡覆写 + CLI 整批提交**（TangVarie/autowriter#219，`adbd386`，TV D-221，`docs/deskcore.md` §3.57）：运营上传的团队原卡一字不动，写手在规定页「背景卡（只对你）」可停用 / 恢复、改字、改回团队版或补充最多 5 行个人要点（落 `autowriter.memories` 的 `note` + `personal` 层，不加迁移，改动记入 `rule_edits`）；红线仅可改替换说法不可停用，事实改字仍过原文数字闸；CLI `context-submit` 同步改走 `store.insert_context_batch` 整份提交。owner 已核验并拍板开启 `DESKCORE_CONTEXT_CARD=1`（D-224，2026-12-15；`/health` 的 `config.ops_context.in_brief=true`，`DESKCORE_CONTEXT_LIBRARIAN` 在 2027-02-08 W-62 结束前保持关闭）。
- **飞书导出品牌视图守护、任务基线与去重减读**（TangVarie/autowriter#220，`3e1cd39`）：导出回飞书时直接复用已拉取的表字段检查并隐藏品牌对外视图敏感列（省去二次拉表且防露出）；长规则裁剪时明确保留合规硬约束尾段；评论打分如实透传上游 `judge_status`；合并 `open_project` 与向量读取中的重复查询。
- **存稿小批写入提速与同授权标题向量缓存**（TangVarie/autowriter#221，`0470a28`）：新增可选迁移 `migrations/028_batch_commit_helpers.sql`（`deskcore_consume_angles` / `deskcore_supersede_snapshots`，只授 `service_role`）配合批量插入将 10 篇存稿请求从 61 趟压至 5 趟，库未跑 028 时自动安全回退不重放已写条目；同授权范围内增加 300 秒标题向量短期复用缓存。
- **改稿归档断链防护与模型输出预算收紧**（TangVarie/autowriter#222，`e99b634`）：改稿新指纹入库后若挂接版本行异常，在项目写锁内向所属 batch 记 `revision_gap:{item}`，`tv-sync` 据此跳过把已被替换的旧版指纹误补回库；同时按模型精确钉死 `get_max_output_tokens` 输出预算（`SUP-006`）。
- **12-09 分层前存量老稿同团队替换放开**（W-76 收口，`docs/deskcore.md` §3.58）：以生产多写手拆分时刻 `2026-12-09T15:43:00Z` 为界，此前入库的本团队存量老稿（含挂在旧写手编号或团队共享 `team_id` 下的记录）允许同团队任意写手通过 `replaces_version_id` 查重 / 替换升版及 `check_rules` 单查；此后新建的稿件继续严格按个人 `items.user_id` 隔离。无迁移、无新增变量、`protocol_version` 不变。

## 12-15 写作台反馈分流与防吞错（D-228）

> 这一节改的都是老 Streamlit 界面，线上一行没生效；12-22 连同老界面一起删了（只剩 `db.restore_negative_proposal`）。留作记录。

- **纯模块 `ui_feedback.py`**：不 import streamlit / 不依赖 ScriptRunContext；`queue_toast` / `drain_toasts`（队列封顶最新 2 条、drain 后清空）、`push_notice` / `pop_notice` / `get_notice`（按 scope 持久提示，kind 限 error/warning/info/success，文本统一 `logger_utils.mask_secrets`）、`set_undo` / `get_undo` / `clear_undo`（默认 30s，过期静默移除且不消费有效项），并给纯 HTML 片段 `inline_note_html` / `undo_bar_html`。`app.py` 加 `.aw-inline-note` / `.aw-undo-bar` Studio 硬直角（`border-radius:0`）+ 4px 左缘强调条，认证后顶层与审核卡片 / 历史片段开头统一 drain。
- **`app.py` 反馈接线**：太子自动学习成功排 toast + 持久回执（无新观察也留完成回执），失败写脱敏 warning notice（`重试提炼` / `知道了` 位于审核页批量操作上方，重试清回执并重新学习）；手动保存调教笔记、封窗重开、删除批次在 `st.rerun()` 前的 `st.success` 改为排队 toast；`_run_iteration` 沉淀成功仅一条路由 toast，沉淀异常改 toast + `item_{id}` warning（新版已生成、可去记忆管理手动添加）；手动精修用 `calib_ok` 标记，成功单条 toast，失败 toast + `item_{id}` warning，卡片内可关闭；token / 批次 / 指标面板异常提示均脱敏。
- **`memory.py` / `db.py` / `projects.py`**：`db.restore_negative_proposal(client, item_id, proposal)` 仅回写 `items.example_label_proposal` 并清 `list_negative_proposals` 缓存（空 proposal 先 `ValueError` 不碰库）；`_safe_update_memory` 失败改为 `mem_table_{project_id|global}` 持久 warning 并在表格顶部关闭，成功清旧提示 + 排 toast；示例池顶部 30s 撤销条覆盖驳回候选（走 `restore_negative_proposal`）、移出池、切换标签（恢复旧 label，切换提示修正为「已切换为正例 / 反例」）；永久删除规则改 `confirm_del_mem_{id}` 两步确认（`确认删除` / `取消`）后才调 `delete_memory`；添加 / 导入 / 转为调校笔记 / 补算 embedding 反馈改排队 toast 或表级 notice；`memory.py` 与 `projects.py` 全部异常展示经 `logger_utils.mask_secrets`。
- **测试**：新增 `tests/test_ui_feedback_triage.py`（状态机 + toast / notice / undo、假客户端 `restore_negative_proposal` 与缓存失效、AST 守卫「warning/error 不得紧接无条件 rerun」「st.* 展示的 except 异常必须经 mask_secrets」，测试不 import `app.py`）。本地 `compileall`、`sync-skill --check`（`00ff79b30fcc` 一致）、`skillcheck` 过；新用例 + 交付 / 规定页 / 生成 / 同步 / 插件定向 184 项通过（`test_rules_page_edit.py` 2 项日志断言失败已在未改 HEAD 副本复现，为本机 httpx 日志名 `httpx2._client` 未被 `rec.name != "httpx"` 过滤，交 CI 为准）。0 数据库迁移、0 新增依赖、0 新增外部付费请求；`protocol_version` 仍 `00ff79b30fcc`。详见 `truth-vault/DECISIONS.md` D-228。

## 12-15 交付页与规定页底座升级（D-226）

- **`deskcore/viewpage.py`**：交付页 `_CSS` 与规定页 `_RULES_CSS` / `_RULES_EDIT_CSS` 统一动效 Token（`--ease-out` / `--ease-strong`）、`scrollbar-gutter:stable`、`:lang(zh)` 中西文自动留白与标点修剪、标题均衡换行 / 段落孤字抑制、等宽数字（`.sub/.count/.badge/.chip/.use/.fresh`）；圆角归入 4px 网格（`.badge/.chip` 6→4，`.copy/.say/.act button/.writer-card textarea` 6→8），追加 `@supports (corner-shape:superellipse(1.25))` 与 `prefers-reduced-motion` 降级；`.writer-card select` 与 `.act button` 补足触屏高度与不折行。
- **交付页复制按钮**：`_JS` 点击 `button.copy` 前记录原宽并写 `minWidth`，成功态「已复制」不缩宽、失败长文案临时放开、1.8s 恢复原标签时清掉锁宽；服务端输出仍 0 内联 `style`、标签白名单与单段脚本守卫不变。
- **规定页 v4 结果横幅**：成功类（`card_saved` / `muted` / `unmuted` / `undone`）渲染 `class="result ok"`（`--ok` 左边框），未成功 / 告警类渲染 `class="result err"`（`--err` 左边框），中性类（`noop` / `already_undone`）保持 `class="result"`；`<p>` 标签与文案一字不改；对应更新 `tests/test_rules_page_edit.py` 断言与 v3 页面字节快照哈希（D-226 有意改 CSS）。规定页 v2/v3 仍 0 脚本 / 0 `<svg>` / 0 内联样式，CSP 未动。
- `deskcore/protocol.md`、`tools.py` 与 `protocol_version`（`00ff79b30fcc`）未改动；0 数据库迁移、0 新依赖、0 新增外部付费请求。其余两仓见 DECISIONS D-226（truth-vault/dashboard F1、linkcheck F3）。

## 12-15 `export-audit` 只读分诊增强（D-229 U7，最新）

- `deskcore/feishuexport.py` `export_audit` 每条活跃绑定项目新增 `project_id_short`（pid 前 8 位）、`ingest_target`、只读 `batch_count` / `last_batch_date`（按 <=100 个 project_id 分批只读 `batches` 的 `project_id, created_at`，服务端谓词排除 `params.source = ingest` 的 TV 补录副本，不读 params 内容 / 标题）与未配行 `triage_hint`（`0 批成稿 → 候选归档` / `超 30 天未写 → 核实停投归档` / `近期在写 → 优先核实补绑`；批次查询失败时 `activity_known=false`、`batch_count=null`、提示 `批次活跃度未查到 → 暂缓归档`，不把未查到当 0 批）；新增跨期汇总 `by_code`（同代号跨 phase 合计 + `state` + `phases`）消除 `BJS` 同时落入未配与部分已配的歧义；既有 `missing_export_codes` / `partial_export_codes` / `by_tv` / 脱敏字段保持兼容。`format_export_audit` 增打印 pid 短号 / 批次活跃度 / 分诊建议 / 跨期汇总。
- 线上执行命令：`railway run -s autowriter python -m deskcore.cli export-audit`（实际服务名 `autowriter`）；`tests/test_export_audit.py` 新增 `test_export_audit_triage_activity_and_by_code` 与 `test_export_audit_batch_lookup_failure_is_unknown_not_zero`；定向 `pytest` 184 passed、1 skipped；协议哈希 `00ff79b30fcc` 与 MCP 工具签名未动；0 迁移、0 新依赖。

## 12-15 工作流缺口补齐（D-225）

- **规定页本周方向并轨背景卡**：无在用的「评论区：本周方向」团队规则时，若 `DESKCORE_CONTEXT_CARD=1` 且当前项目有 ready 背景卡且卡内 `direction` 非空，规定页顶栏显示「已随项目背景卡同步（见本页下方背景卡方向）」；复用同一次有截止时间的卡片读，不增加慢查询。
- **个人层评论规则即时提醒**：`record_rule` 最终写入个人层且规则指向评论区时，回包 `warning` 追加提醒（其他写评论的同事看不到；需全员共用请用带团队规则管理权限的钥匙明说『记成团队规则』）。
- **已配导出项目 `next_step` 轻提示**：飞书应用凭证就绪且项目 `default_params.feishu_export` 已配时，存稿 `next_step` 末尾补一句「定稿后说『导出到飞书』即可自动建行并填撰稿人」；未配导出目标的项目回包逐字不变。
- **只读 CLI `export-audit`**：`railway run -s autowriter python -m deskcore.cli export-audit` 对比 `tv_project_map` 活跃绑定项目与导出目标并列出 `[已配导出目标]` / `[未配导出目标]` 与未配代号汇总，同时输出 `DESKCORE_KEYS` 16 位短指纹 → name | `team_rule_admin` 与空名 / 疑似占位 / 跨钥匙重名标记（表标识仅前 4 位打码，绝不打印原始 key）；D-229 起另带 pid 短号、成稿批次活跃度与只读分诊建议。
- `deskcore/protocol.md`、`deskcore/tools.py` 与 `protocol_version`（`00ff79b30fcc`）未改动。

## 12-10～12-13 做完的（都已合、已上线）

这一阶段 12-14 收口（TV D-213），写作台 12-14 以后只修补。下面几段原来是「手上做到一半的」，12-13 核过都合了，改成各自的 PR 号；12-14 本地完成背景卡个人编辑和 CLI 整批提交，部署前看 [§3.57](docs/deskcore.md#357-写手个人背景卡d-221)。生产开关仍待发布后核验。

**规定页 5 条自查疑点**（TangVarie/autowriter#201 12-09 合了以后留下的；TangVarie/autowriter#205 修，12-10 合）：每条都用真的 `check_rules` 跑一遍再看页面（假 Jev 照 `write=true` 落账本），测试在 `tests/test_rules_page_use.py` 的 `test_doubt1`～`test_doubt5`。

1. ~~某条规则的题这一版没判回来时，页面跳过这一版~~：**成立，修了**。一版算不算「判完了」看落这条答案的那一次或更晚发的所有题（哪条规则的都算；更早那几次的旧题不算，Codex 提的），判完了、只是这条的题没判出来的算查了、不算守住。
2. ~~`check_rules` 超时没判完的版本，Jev 补完写进账本后页面照算守住~~：**情况属实，工程定成照账本数，不改**（owner 12-10 让工程接着修这 5 条；要改口径再说）。那一篇 Jev 确实判完了，后台补查也当它查过了、不会再查；不照账本数，这一版不算，「查了几篇」又少数。`check_rules` 那一次说「没判完」只是那一次没等到。docs §3.46 写明了。
3. ~~停用 / 退役、生效时编译过的规则显示「查了 0 篇」~~：**成立，修了**。这个月一篇都没查过的写「这条查不到(现在不生效, 不送去查)」；生效那几天查过的照数。
4. ~~没接查稿的项目里，有题又有能跑的代码检查的规则标成「这个项目没接查稿」~~：**成立，修了**。改写「代码查的那部分照查、不留每条的结果, 别的部分这个项目没接查稿」，不说成整条代码查的。
5. ~~标题 / 正文那部分坏了的规则标成「只看评论或话题」~~：**成立，修了**。改写「编出来的检查用不了, 现在没查」，同 `check_rules` 数进 `questions_unchecked` / `code_refused`。

复核时另看到一条以前就有的、没改：处方药项目在 `tv_project_map` 里有行、Jev 不放行的，页面当它接上了（docs §3.46「没做到的」里记着）。

**规定页上直接停用 / 恢复**（W-73 / W-76 PR 2 第一步，TangVarie/autowriter#206，12-11 合，`docs/deskcore.md` §3.50）：`my_rules` 拿到调用者的钥匙指纹时发 v4 链接，页面上写手能改的本项目规则有「停用 90 天」/「恢复」两个按钮，`POST /v/{令牌}` 只走 027 的 `deskcore_rule_set_state`，每次打开、每次点都查现在的 `DESKCORE_KEYS`；不用跑 SQL，开关 `DESKCORE_RULES_PAGE_EDIT`（可选，默认开）。第二步见下一段。

**规定页上的「最近改过的」和撤销**（W-73 / W-76 PR 2 第二步，TangVarie/autowriter#207，12-11 合，`docs/deskcore.md` §3.51）：**做完了**。v4 页面在软规则后面多一块「最近改过的」：这个人在这一页看得到的规则最近 20 次改动（读 `rule_edits` 只取 JSON 路径上的几个状态字段，不取整列 `before` / `after`；读挂了页面照出，写「这次没读到」），每一次档位改动能撤销一次，`POST` 的 `op=undo` 只走 027 的 `deskcore_rule_undo`（8 个具名参数，名字、钥匙、团队、管理员标记照旧从现在的钥匙记录拿），撤销也算每把钥匙每小时 30 次；`doctor` 的 027 那一段多探一次 8 参的 `deskcore_rule_undo`。不用跑 SQL，同一个开关把清单和撤销一起关。接下来：① 改字 / 删除等负责人三个回答（owner 12-11：12-14 以后再说，这一阶段不做，TV D-213）——删除是停掉、能找回，还是真删，能不能撤回；改字放不放到页面上；不是团队规则管理员的写手能不能只对自己停用一条团队规则；~~② 对话里的改动也走这个 RPC（`_via='chat'`），这样对话里改的也留痕、也出现在「最近改过的」里（现在那一块的提示写着对话里改的还不记在这里）~~——做完了，见下一段。

**对话里改档位也留痕**（W-73 / W-76 PR 2 第三步，TangVarie/autowriter#208，12-11 合，`docs/deskcore.md` §3.52）：**做完了**。对话里的 `set_rule_state` 过了原来那几道检查之后只走 027 的 `deskcore_rule_set_state`（10 个具名参数，`_via='chat'`、`_expect` 为空，名字和钥匙指纹是服务端注入的 `_caller_name` / `_caller_key_fp`），真改了就在 `rule_edits` 里记一行，规定页「最近改过的」里也列出来；库里拒了按错误码换成三句固定的话（PT404 / 42501 / 22023），别的原样上抛；只有没跑 027 时退回原来的直写（日志一行警告）。工具说明、MCP 入参、`protocol_version` 都没变，写手不用重导 skill；不用跑 SQL。规定页每把钥匙每小时 30 次只数页面上的（`via='page'`），「最近改过的」那一块的提示改成页面上点的和对话里改的都在。还没留痕的：~~`record_rule` 新记 / 合并的规则~~（做完了，见下一段）和改字，等上面 ① 的三个回答。

**`record_rule` 新记 / 合并也留痕**（W-73 / W-76 PR 2 第四步，TangVarie/autowriter#209，12-11 合，`docs/deskcore.md` §3.53）：**做完了**。按 025 文件头的约定不另建函数：`upsert_memory` 一回来、方向和 check 那两次写之前，写作台直接往 `rule_edits` 插一行（`frequency` 是 1 记 `create`、别的记 `merge`，`before` 为空，`after` 是回来的那一行去掉向量，`via='chat'`，名字和钥匙指纹同第三步）；插不进只记一行警告、规则照存、回包一字不变。工具说明、MCP 入参、`protocol_version` 都没变；不用跑 SQL。接受 025 写明的那种误拒（这一行不拿行锁，中间插进一次页面改动时撤那次改动会被拒成 `changed_again`，窗口一个请求来回）。

**规定页顶上「这个项目多久没更新」**（飞轮第 5 步，TV D-212；TangVarie/autowriter#210，12-11 合，`docs/deskcore.md` §3.54）：**做完了**。页头下面一行：团队规则最后新记约哪天（超过 30 天标黄）、共享基线有没有、背景卡有没有（只算 `ready` 的）、本周方向「还没接上」。只读，读不到就写「这次没读到」，页面照常出；不动 MCP 工具、文档串、协议版本和写稿路径。

**运营面板传文件 → 背景卡资料；评论工具带卡**（owner 12-11；TangVarie/autowriter#211，12-11 合，`docs/deskcore.md` §3.55，runbook §1.20 末尾「运营面板接写作台」）：**做完了，暗着**。新路由 `POST` / `GET /ops/context` 只给监控服务的运营面板用（`DESKCORE_OPS_TOKEN` 没设就 404）：抽字（md / txt / docx / pdf；pdf 用新钉的 `pypdf==7.3.1`，只在 `deskcore/requirements.txt`），按代号存进近 30 天在写的项目的背景卡资料（`source=ops`，一个项目一次上传 = 一版 = 一次整理）；`comments_for` 回包多 `project_card`（卡上的方向和红线，同 `DESKCORE_CONTEXT_CARD` 一个开关）。不用跑 SQL；工具说明多一行，协议版本没动，写手不用重导 skill。上线要写作台设 `DESKCORE_OPS_TOKEN`、监控服务设同一串 `OPS_DESK_TOKEN`，再照 runbook 的顺序开（12-11 两边都设好了，值不进仓）。一份文件切出的几段一次写进同一版（`store.insert_context_batch`，Codex 复审的 P1）；本分支的 CLI `context-submit` 也已改走 `insert_context_batch`，同一份内重复的段只存一次。

**运营面板选写作台代号 + 只抽字**（owner 12-11 自测：面板把自己的项目名当代号发过来，一律 400；TangVarie/autowriter#212，12-11 合；`docs/deskcore.md` §3.55）：**做完了，同一把钥匙**。`GET /ops/codes` 回写作台认得的代号（`tv_project_map` 第一个 `_` 前面那段），每个代号下是在写的项目名和不在写的个数，面板拿来给每个项目建议、挑「写作台代号」；`POST /ops/extract` 收一个文件只回抽出来的字（前 4 万字，不碰库、不存），给面板的 AI 起草节点和指标。不用跑 SQL、不加变量，写手不用重导 skill。

**TangVarie/autowriter#197**（另一个会话）：tv-sync 复查 TV 改指向之前生成的写作台链接，默认 dry，12-10 16:43 UTC 合了。

**运营面板说清楚卡为什么没整理成**（owner 12-13「0 信息的情况也都需要能处理」；TangVarie/autowriter#214，`docs/deskcore.md` §3.55）：`GET /ops/context` 的卡多三样——失败那一版的 `error_class`（只回固定样子的类别，别的一律 `other`）、整理好的后面又失败一版时的 `newer_failed`、攒着 / 整理中那一版进来的时刻 `open_at`，给运营面板翻成人话（资料太长 / 账户问题 / 模型忙 / 等太久）；`no_project` 那句话改成「写作台上代号 X 近 30 天没有写过稿的项目……写过一批以后点『重新交给写作台』」（以前说「还没对上」，可这时代号已经对上了）；`/health` 的 `config.ops_context` 多一个 `in_brief`，不读变量也能核写手看不看得到卡。不改库、不加变量，写手不用重导 skill。

## 怎么测、怎么合

- venv 里装 `pip install -r requirements.lock -r requirements-dev.txt -r deskcore/requirements.txt httpx`（系统 python 没有 supabase，测试起不来）；`python -m pytest -q`。
- **CI 的 smoke**（`.github/workflows/ci.yml`）是十几段 `python - <<'PY'`，有几段**读源码字符串**（例如第 9 条「soft 规则过了相关性过滤」读 `build_writing_brief` 和 `select_soft_rules` 的源码）：把函数挪地方会红，要跟着改那段检查。本地跑法：把每个 step 的 `run` 抽出来逐段用 venv 的 python 跑。
- **CI 跑两版 Python，和线上一样**（2026-12-30 起，以前只跑 3.11）：`smoke` 是 3.12（写作台），`nightly-sync-python` 是 3.13（每晚同步）。`requirements.txt` 里那句「CI 3.11」是旧的，单独改它要重启写作台，下次动依赖时顺手改。
- `python -m deskcore.cli selftest`；`python -m deskcore.cli sync-skill --check`。
- 合并流程见四库交接 §4；避开 00 / 08 / 16 UTC 整点前后。写作台的 Watch Paths（Railway 服务设置，抄本 `docs/railway-service-settings.json`）不看文档和本页。
- 写生产库只能走「本地重放两遍 → 复核 + Codex → 生产只跑一次 → 只读核」，而且要 owner 点过头（四库交接 §3）。

## 先读什么

1. `docs/deskcore.md`：设计和对接的唯一真源（§3.x 按时间排；§4 部署和环境变量；§5 踩过的坑）。
2. `docs/deskcore-runbook.md`；`migrations/README.md`（每个迁移不跑会怎样）。
3. `README.md`（四份 requirements 各管什么）；`clients/dsh-plugin*/README.md`。
