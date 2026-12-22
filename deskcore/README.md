# deskcore · 写作台内核

内容工作台的能力内核，做成 MCP 工具服务。**Streamlit 界面【计划】停用（TV D-041），库里的积累一条不迁。**
停服**尚未执行**——前置的归档链路取舍见 runbook §3「停 Streamlit 会把 aw → TV 这条链路断掉」与待办 P1 #5，选定之前不要停。

完整设计见 [`docs/deskcore.md`](../docs/deskcore.md)；**上线手册 / 对接 / 待办 / 已知不一致**见 [`docs/deskcore-runbook.md`](../docs/deskcore-runbook.md)。决策在 truth-vault：`DECISIONS.md` D-041 / `docs/10-sister-repo-followups.md` R-034。

> **本服务已部署**：Railway，`https://autowriter-production.up.railway.app`（2026-08-26 首次上线）。
> **库里各表的实时行数不要照抄本文件或 runbook 的快照**——那些是写下那天的点位，会漂。要当前状态就跑
> `python -m deskcore.cli doctor [--project <uuid>]` 查库。上线 / 回填 / 对接步骤看 runbook §2。

> **2026-12-01 · 项目背景卡（D-193）**：新建项目时模型问一次有没有这个项目的 brief / 产品资料 / 策略方向，有就原样交给新工具 **`project_context`**（存进 `project_context` 表，`migrations/024`）；三省六部的 worker 在后台整理成这个项目的背景卡，以后打开项目 `stable` 里就带着它（项目规则 ≥ 10 条、或者 `open_project` 回包放了全版就太长时用精简版），发给馆员的只多一行品类和人群的词表词（2027-02-08 之前只给没接 TV 的项目；`DESKCORE_CONTEXT_LIBRARIAN` **默认关**，TV 的成熟度 #4（别的客户的卡只给结构，D-191）上线后设 =1）。写作台仍然一次模型都不调；协议没动。卡进简报的开关 `DESKCORE_CONTEXT_CARD` **默认关**（影子试跑过目之后设 =1；关着时资料照存）。见 `docs/deskcore.md` §3.47。

> **2026-10-19 · D-120 写手侧改版**（写作台工具面以这一段为准，下面表格里的旧行保留作历史）：
> - 写完过 `check_drafts` 就调 **`score_drafts`**：存档（指纹、销角度、底稿）+ Jev 参考分（满分 100，每篇最多 3 条修改建议），**不拦交付**。`commit_drafts` 是它的旧名，过渡期保留。2026-11-10 起同一批里的重复说法和正文里混进来的版式残留带 `draft_checks`（先改再交）、开头一样的带 `batch_hints`（只提示），见 `docs/deskcore.md` §3.21。
> - **`review_drafts` / `export_drafts` 两个工具撤了**：定稿由写手贴进飞书，发布后 `tv-sync` 按内容对回来（core 里的函数保留，不再暴露给模型）。
> - 写评论按链接：**`comments_for(link)`** 从 TV 取帖子、已有评论、本项目评论规则和默认评论位，写完 **`score_comments`** 整组判一次。评论规则不只认「评论区：」开头：开头那一句说的是评论、或存的检查查评论的也算（2026-11-11，`docs/deskcore.md` §3.24）；评论位是四种评论，一组不止四条时其余的不带 slot。`comment_repair_plan_for` / `judge_thread` 不再是 MCP 工具。

> **2026-11-15 · 十三项里写作台的两项**：① 每批稿子写之前看到了哪几张经验卡、哪几条规律，服务端记在 `batches.params.lesson_exposure` 和查重底稿上（`migrations/022_lesson_exposure.sql`，先后都行；`cli lesson-exposure` 读数）。它是曝光记录，不是归因。② 存完档在后台给每一版判一次人感题和暗题，答案只落 TV 账本（`run_tag=shadow-human`），写手看不到；默认开，每版多一次 `/judge_draft`、每段至少一次 Jev 调用，`DESKCORE_SHADOW_HUMAN=0` 关。见 `docs/deskcore.md` §3.33 / §3.34。协议和 skill 没变。

> **2026-11-12 · 回流闸 v1**：发出去的帖大多不是在写作台里写的。tv-sync 每晚最后一步给每篇已发的帖记来源和「能不能拿来学」的结论（`postgate.py`，`tv_note_links` 的四列，`migrations/020`；只分拣、不拦，不调 Jev）。查重和「最近发出去」的标题照旧全收，配比和起量计数照旧按 `priors.is_clean`；只有学的那一路（简报的 working 标题、发牌卡上的起量帖参照、TV 馆员的教训卡）看结论。写作台读的一方在开关 `config.RETURN_GATE_ENFORCE` 后面，**2026-11-16 起代码默认开**（owner 看过三晚的结论分布之后定的；要临时关：环境变量设 `0`）：关着、020 没跑、或者那几列读不出来，简报和发牌同没有闸时一字不差。同一个开关还让同一个 TV 项目对着的几个写作台项目看得到彼此发出去的标题。补录副本不再当正负例（不看开关）。写手那边什么都不用做，协议没动。见 `docs/deskcore.md` §3.30、runbook §1.16。

> **2026-11-12**：`score_drafts` 的回包带 **`view`** —— 这批稿子排好版的页面的链接（一篇一行、左边笔记右边评论、逐篇可复制；改稿重存后刷新就是最新一版）。页面由服务端拿存下的稿子拼（`viewpage.py`，`GET /v/{令牌}`：令牌带签名、14 天过期，这是健康检查之外唯一不带钥匙的路径），写手那边的模型不用写 HTML。有交付模板的项目那一句接在 `delivery.text` 最后一行；没有模板的项目 `next_step` 里另给一份默认的排法。不用配任何东西；`DESKCORE_VIEW_PAGE=0` 关掉。链接和令牌不进日志、不进库。见 `docs/deskcore.md` §3.29。

> **2026-11-11**：项目定的评论配比写手可以在对话里改（**`set_comment_mix`**，只在用户明说时调；列改不了；留最近 20 次的记录）。钥匙对不上时 401 自己说收到的那一串长什么样，`/health` 多一块 `auth_rejections`（按固定的几个原因数被拒的请求，没有钥匙的任何一部分）。见 `docs/deskcore.md` §3.23。

> **2026-10-20 · D-121 写完按规则逐篇查**：规则由 Jev（`POST /compile_rules`）编成是非题 / 代码检查，按（规则 id, sha）缓存进
> `rule_compiles`（`migrations/015`）；`score_drafts` 之后调 **`check_rules(version_ids)`**（传 `score_drafts` 返回的
> `check_rules_version_ids`：只有新稿，改稿重存的不再查），hard 没守住报「必须改」、soft 报「建议改」、
> Jev 拿不准的每篇只报条数（偏向没守住的最多列 3 条规则），**只作建议、不拦存档**；没判出来的题、只看话题 / 评论的规则（只问评论 / 话题的规则题也不发）、只查了一部分的规则（Jev 编译时标了 partial，或者只有一部分要看话题 / 评论）、撤掉了代码检查又没有规则题的规则、还没有编译结果的规则都单独报数，不算守住。编译最坏 6 分钟，只在后台线程（`open_project` / `record_rule` / `check_rules` 触发）和
> `cli compile-rules` 里跑，写手的请求不等它；简报不动。见 `docs/deskcore.md` §3.11。

## 它解决什么

| 症状 | 机制 |
|---|---|
| WorkBuddy 老忘记之前定的规则 | `open_project` 每次生成前重新注入 P0 硬约束层，不依赖对话记忆 |
| 写出来像 AI 不像本人 | `record_edit` 收手动精修 diff（最高权重信号），蒸馏成个人调校笔记 |
| 跨批次越写越像 | `draw_angles` 发牌台账 + `check_drafts` 全量成稿指纹硬闸 |
| 正例池是 recency top-5，模仿最近 5 条 → 被标 positive → 窗口滚动，语感越收越窄 | 正例改按**相关性**选取（`core.py` 新增四样之三，断掉趋同回路）；`borrow_lessons` 另从 TV 飞轮图书馆借真实爆款经验卡 |
| 一个项目 5 个提示词要点 5 次 | `open_project` 一次拿全 |
| 运营端那份 SKILL.md 改了没人知道，模型照旧协议写 | 协议正文进技能文件（系统提示，整场对话都在模型眼前）；`get_protocol` 只核对版本，本地是旧版时才下发新正文并提醒重新导入。09-10 曾只留引线、正文每次由工具下发——09-11 起入库率从 110% 掉到 22%，34 KB 的返回值在写完十几篇之后已经离得太远，模型不记得还要查重入库 |
| 只用写作台写稿、定稿、导出的团队，永远产不出一条人工审核决定 | `review_drafts` 把**用户真的给出的**结论落库（`decision_source=human_via_agent` + 真实 reviewer + 时间 + 用户原话 `user_words`，必填；`human` 只留给 Streamlit 里亲手点按钮的路——审计 A-01）。定稿仍然只建 `pending`——定稿不是审核，`commit_drafts` 只多了一句 `next_step` 提醒别自己去审 |
| 稿子发出去就断线了，TV 那边 `v_model_comparison` 长期查出空集还不报错 | `export_drafts` 导的 xlsx 带六列 `_source_autowriter_*`，是笔记回到写作台的唯一线索；列名写错会让 TV 整行 quarantine，判据见 `tests/test_lineage_contract.py`（六个名字手抄在用例里，**不**从 `exporter` 读） |
| 经验卡是可选工具，模型 95% 的对话不调（2026-09-01~16：71 批成稿、3 次借阅），通道 2 一直黑着 | `open_project` 随简报自动借（`lessons` / `lessons_status`），借阅不再取决于模型想不想多调一个工具；三种失败结局各记一条 WARN |
| 借阅失败和"这次没匹配"长得一模一样，用不上经验也没人知道 | `borrow_lessons` 回 `status`：`borrowed` / `empty` / `not_configured` / `timeout` / `error` 五种结局分开，带耗时 |
| `open_project` 等 15 秒先交简报、叫模型补借一次；补借却等满 60 秒（客户端约 22 秒就断），还向馆员再发一次选卡 | `borrow_lessons` 最多等 18 秒（`BORROW_LESSONS_WAIT_SEC`），`open_project` 起的那次选卡还在跑就等它、不发第二次；到点回一句「卡还在选，照常写，不用再调」（`docs/deskcore.md` §3.26） |
| 模型跳过 `check_drafts` 直接 `commit_drafts`，同题重写的稿子整批进库（TUGE 09-10 四个标题各入库两次，两两 Jaccard 只有 0.33） | **入库自带闸**：`commit_drafts` 先跑和 `check_drafts` 同一套判定（标题语义、开头、四字串、本批内互比），判 reject 的不进 RPC；没带 `angle_key` 的数出来（`unattributed`），台账销不了账的角度下一批会再被抽到 |
| 协议让 `commit_drafts` 等「用户确认定稿」再调，运营拿了稿子就走，近一周 214 个角度只有 20 条走到入库；改稿时新稿又撞上自己旧版的指纹 | 协议改成**交付即入库**（待审，不代表定稿；定稿与否由飞书 → TV 的 `tv-sync` 对照回来），改稿用 `replaces_version_id` 原地升版：先摘旧指纹再过闸，成功同一个 item 加一版，被拒或异常把指纹放回（2026-09-18） |
| 09-11 起 78% 的角度发出去了、稿子没入库，指纹库不知道它们，下一批查重看不见——而 `/health` 一直 ok | `doctor` 和 `/health` 的 `config.pipeline` 报近 7 天「发了角度没入库」的比例，超过 50% 标红（不进顶层 `ok`：那是流程在漏，不是服务坏了） |
| 已经发出去、没走 commit 的稿子永远补不回指纹库 | 工具 `ingest_published`（运营在 WorkBuddy 里把表粘给模型，≤ 50 条一次，重复调安全）或 `python -m deskcore.cli ingest --xlsx 飞书表` 从导出格式或「标题/正文」两列读回来，建身份（出处记在 `batches.params`，**不碰** `items.external_source`——那列是 TV 同步的标记）+ 写指纹，**不过闸**——已发生的事实拦它没有意义 |
| 交付的稿子入库时没有任何「像不像、踩没踩线」的判定，写作台的稿和已发布笔记也没法用同一把尺子比 | `commit_drafts` 入库、放锁之后把稿子发给 JevforCoentent 的 judge（`judge_client.py`，HTTP，deskcore 仍零 LLM），答案进 TV 账本 `aw_version`；**不拦**，结局在返回值的 `judge` 与 `batch_metrics` 里（2026-10-19 起 D-120：每篇带参考分 `score` 与 `fixes` 给写手看，不再是影子）。只判走写作台交付的稿，补录进来的已发布笔记归 TV 事后抽取。见 `docs/deskcore.md` §3.8 |
| TV 里 5966 条已发笔记一条都认不回写作台（lineage 全 NULL）；让运营手抄六个 ID 列进飞书三周零匹配 | `tv-sync`（`migrations/009`）在库里按内容对：正文前 40 字 / 标题 / 时间窗内四字串包含度；对不上的直接从 TV 的全文补录进指纹库；`--write-tv` 才回填 TV 的两列。**运营不做任何事，飞书表不加列**。见 `docs/deskcore.md` §3.7 |
| 只有 `score_drafts` 在库里留一行；开项目、查重、查规则多久、怎么收场，写评论那一路判了几条、哪一样检查打回几条，只能翻留一周左右的网关日志 | 每次工具调用（REST 和 MCP 都算）回包之后，后台往 `batch_metrics` 写一行只有数的记录（`meta.mode = 'tool_call'`，`deskcore/calllog.py`）：工具、通道、耗时、结局、条数、回包多长，查重的过 / 拒和定的信号，评论每样检查的条数。稿子、评论、规则的字一个都不存；写不进去不影响回包；`DESKCORE_TOOL_CALL_LOG=0` 关掉。存档那一行另记借卡带出去几张卡、skill 版本构成、规则还有几条没编出来。见 `docs/deskcore.md` §3.8 末尾 |
| 写手要交出来的稿子像一张排好版的页面（一篇一行、评论在旁边），让她的模型每次写 HTML 又太慢 | 页面由服务端拿已经存下的稿子拼（`viewpage.py`），`score_drafts` 的回包带一个签了名、14 天过期的链接 `view.url`；改稿重存后刷新就是最新一版，逐篇可复制成贴进飞书的那一段。模型一个字不用多写；没有交付模板的项目另给一份默认的排法。见 `docs/deskcore.md` §3.29 |

> 另有两条改在**常规生成那条路**（根目录的 `memory.py` / `generation_service.py`），
> 不经过 deskcore，列在这里只是免得两边打架：未验证的经验卡现在会在提示词里
> 显形（deskcore 这侧一直是对的——原样回卡字段，协议里解释了 `synthetic`）；
> 生成时会记下**真进了提示词的那几张卡**的 id。deskcore 这条路记不了后者：
> 借阅是模型单独调的一次工具，入库时它已经不知道当时借了什么。

## 结构

```
deskcore/
├── __init__.py     先设 AW_DISABLE_ST_CACHE=1 再 import db(R-042), 见下面第三条纪律
├── core.py         逻辑层, 不 import FastAPI/MCP —— 简报/发牌/查重/学习
├── store.py        db.py 里【没有的】查询形状(共享层规则/带向量的正负例/四张新表)
├── fingerprint.py  指纹与判定, 【只用标准库】
├── delivery.py     交付版式模板的校验与拼装(纯函数, 2026-10-20, 见 docs/deskcore.md §3.9)
├── exposurereport.py  经验卡的曝光读数: 每张卡 / 每条规律被几批稿子看到过、那几批发出去几篇、几篇起量(纯函数, 只有计数, 2026-11-15, §3.33)
├── postgate.py     回流闸 v1: 已发帖的来源 / 结论 / 原因的名字, 判的先后, 哪个原因挡哪一路(纯函数, 2026-11-12, 见 docs/deskcore.md §3.30)
├── viewpage.py     一批稿子排好版的页面: 令牌、签名的钥匙、对外地址、HTML(纯函数, 2026-11-12, 见 docs/deskcore.md §3.29)
├── rulecheck.py    带 check 的规则逐篇代码查(纯函数, 2026-10-20, 见 docs/deskcore.md §3.10)
├── rulecompile.py  Jev 编译规则的结果: sha / 发给 Jev 的形状 / 拼题库 / 读答案(纯函数, 2026-10-20, D-121, 见 docs/deskcore.md §3.11)
├── structure.py    简报里的 recent_structure: 问哪几题、怎么算扎堆(纯函数, 2026-10-20, 见 docs/deskcore.md §3.1)
├── context.py      项目背景卡 ctx_card_v1: 校验 / 渲染(full 装到 1200, compact 装到 900) / 给馆员的那一行(纯函数, 2026-12-01, §3.47)
├── vocab.py        闭集: essence 来自 vendor JSON, surface 引用 generator.py
├── identity.py     API key → user_id, 「个人风格私有」的前提
├── tools.py        MCP 工具面, docstring 是给模型看的
├── protocol.md     写作台协议正文的【源文件】; skills/…/SKILL.md 里那份由 cli sync-skill 生成, 测试盯着两边一致
├── app.py          FastAPI + MCP(streamable HTTP) + REST 兜底 + /health 配置回显 + 排好版的页面 GET /v/{令牌}
├── cli.py          本地 adapter, 含【不连库不联网】的 selftest
├── vendor/         从 truth-vault 原样复制的词表 + sha256(见 vendor/README.md)
├── requirements.txt 相对主 lockfile 的增量依赖: fastapi / uvicorn / mcp
                   (Railway 设置不在仓里: 在 Railway 服务设置里改, 抄本 docs/railway-service-settings.json)
```

> ⚠️ 这里的 `app.py` 是 deskcore 的 FastAPI 服务，**不是**仓库根目录那个 Streamlit 工作台的 `app.py`。同名，两回事。

**薄是刻意的。** 分层 prompt 用 `memory.build_layered_system_prompt`，DB 客户端用
`db.get_service_client`，embedding 用 `dedup`，借经验卡用 `librarian_client` ——
本仓已有的一律直接调，不重写。两份"怎么拼分层 prompt"的代码分居两处是最容易
烂掉的那种结构。

**工具数量不写在这里。** 它变过好几次（文档里至今留着 12 / 13 / 16 三个版本的残影）。
要准确数字就问服务：`curl -s <base>/health | jq '.tools | length'`，或读 `tools.py` 的 `TOOLS`。

## 快速自测

```bash
python -m deskcore.cli selftest    # 不装 supabase/anthropic 也能跑, 不连库不联网
```

它验五组：vendor 的词表副本没被手改（连带 lever→valence 派生表和「通用」排他规则）、
三条查重用例（开头精确撞车能拦 / 换皮改写能拦 / 真正不同的稿子不误伤）、
n-gram bottom-k 截断的内容稳定性、正例多样性上限、`angle_key` 不受叠加项影响。
查重那三条是 autowriter 原来抓不到的（它只比标题）。

## 运维命令

和 selftest 不是一类：**这些全都要连库**（`SUPABASE_URL` + `SUPABASE_SERVICE_ROLE_KEY`），
补向量的还要 `GOOGLE_API_KEY`。没配时抛的是一句讲「worker 领不到 job」的 `RuntimeError`
（`db.get_service_client` 的通用文案），跟你敲的命令无关——不是命令错了。

| 命令 | 干什么 |
|---|---|
| `doctor [--project <uuid>]` | 这个库跑到第几个迁移了、缺的那些各自会怎样；带 `--project` 还打印该项目的指纹回填缺口 |
| `backfill --project <uuid>` | 把历史成稿补进指纹库。**部署时必跑一次**，否则号称"比对全量历史"的硬闸手里一条历史都没有 |
| `reembed --project <uuid>` | 给指纹库里缺标题向量的行补向量（欠费恢复、换 embedding 模型之后跑） |
| `recompute-fingerprints --project <uuid>` | 按当前 normalize 口径重算确定性指纹。**只在改了 `normalize` 之后跑** |
| `reembed-rules --user <uuid>` | 给**规则**补向量——soft 规则的相关性过滤靠它才有意义 |
| `ingest --project <uuid> --user <uuid> --xlsx 表.xlsx [--dry-run]` | 把**已经发出去、没走 commit** 的稿子从飞书表补进库（身份 + 指纹，不过闸）。认 `export_drafts` 的导出格式（带 `version_id` 的行跳过）或「标题」「正文」两列（`--title-col/--body-col` 可指定）。先 `--dry-run` 看它认出几条 |
| `tv-map add --tv-project SPX_phase1 --project <uuid> --ingest-target` / `tv-map list` | TV 项目 ↔ 写作台项目的对照表；每个 TV 项目只能有一个补录目标 |
| `tv-sync --all [--dry-run] [--write-tv] [--since …] [--rematch]` | 把 TV 的笔记按内容对到写作台的版本，对不上的补进指纹库（不过闸、按全文幂等）。先 `--dry-run` 看数；`--write-tv` 才回填 TV 的 `source_autowriter_*`。**每天跑一次**。对不上的那一行（`unmatched` / `ingested`）的 `score` 记这篇帖和写作台的稿子最像到什么程度，用来分开「在别处写的」和「拿写作台的稿子改的」（只是读数，`docs/deskcore.md` §3.28） |
| `tv-resolve --note <note_id> --ingest` | `tv-sync` 报「分不出」的那几条，人看过之后落判定：目前只有一种，「对不上，按 TV 的正文补录」。对照改成 `ingested`，原候选保留。**不硬猜**、也**不提供「指定某一版」**（`match_kind` 没有 manual 一档，硬记成 `body_exact` 是撒谎） |
| `lesson-exposure --days 90 [--project <uuid>] [--json]` | **只读。** 经验卡的曝光读数（2026-11-15）：每张卡、每条已验证规律被几批稿子看到过，那几批里发出去几篇、几篇起量；只有 id 和计数。是曝光不是归因，各行不能相加（`docs/deskcore.md` §3.33） |
| `draw-report --days 28 [--project <uuid>] [--json]` | **只读。** 发牌的读数：来源 × 项目 × 周的写了 / 发了 / 留着 / 撞车、试新牌对比和健康度；2026-11-11 起多三项「牌面对不对得上」（牌面的内容形式、情绪杠杆对发出去那篇的 TV 标签，牌面的标题句式对 Jev 答的「标题是不是问句」），每个比例旁边带碰巧一样的比例（`docs/deskcore.md` §3.28）。只有计数和比率，不取标题和正文 |
| `compile-rules (--project <uuid> \| --all) [--force] [--dry-run]` | 把规则池里还没编的规则交给 Jev 编成写后检查（`check_rules` 用），结果缓存进 `rule_compiles`；已编过的（规则 id + 原文 sha 都没变）不再发；`--all` 一次运行里 owner 的 global 规则只发一次（`--force` 也是）。先 `--dry-run` 看要编几条（和真编同一个结局：没接 tv-map / 没配 `JUDGE_*` 照样报 ✗）。后台也会自己补编，这个命令是上线时补一遍（先关 `RULE_COMPILE_AUTO`，见 runbook §1.11）、或 Jev 改了编译之后 `--force` 用。一个项目一行计数，有项目没编成退出码 1；一批读超时就不再发后面几批，`--all` 也不再试后面的项目（列出来），Jev 恢复后再跑（2026-10-20，D-121）。没编出来的规则当场拆成每次 ≤ 3 条各重发一次，重发还失败的才算失败（2026-11-11） |
| `context-submit --project <uuid> --file 资料.txt [--direction-file 方向.txt]` / `context-show` / `context-list` / `context-retire --version N` | 项目背景卡（2026-12-01，`migrations/024`）：负责人存一份资料等三省六部整理、看卡、看各版状态、退掉一版。资料文件**不许在任何 git 工作树里**（本仓和 TV 都是公开仓）；`context-submit` 只打印段数和字数，`context-show` 只打到屏幕上，`context-list` 只有状态、版本、建议的品类和计数（`docs/deskcore.md` §3.47、runbook §1.20） |
| `sync-skill [--check]` | **不连库。** 改了 `protocol.md` 之后跑，把正文接进 `skills/…/SKILL.md`；`--check` 只比对，给 CI 用。两边不一致时 `test_protocol_tool.py` 会红 |

另有 `health` / `projects` / `open` / `draw` / `check` 几个只读的手动验证入口。完整参数与验收判据见 runbook §2。

运行期 env（`DESKCORE_KEYS` 钥匙一人一把、`user_id` 全是团队身份（D-136）、`SUPABASE_*`、`GOOGLE_API_KEY`、`DESKCORE_ALLOWED_*`）
见 [`docs/deskcore.md`](../docs/deskcore.md) §4.1。**两侧都 fail-closed**：key 一个都没配时所有请求 401
（本服务持 `service_role` 绕 RLS，匿名放行等于开放全部租户数据）。

## 四条纪律

**fail-open 只有 `list_projects` / `borrow_lessons` / `my_style` / `my_rules` 四个。**
这个集合被 `.github/workflows/ci.yml` 的 `SAFE_OK` 钉死，增减都会红。
`open_project`（拿不到 P0 硬约束就照常开写 = 产出违规内容）和全部写类工具都**刻意
没包** `_safe` —— 判据见 `tools.py` 里 `_safe` 的 docstring：失败之后调用方还会不会当作成功
继续往下走，会就不能包。`check_drafts` 更不能，查重出错必须抛：静默放行就是重演
`config.py` 里 `ENABLE_DEDUP_REGEN` 默认关着、查重跑了但不拦的老问题。
`get_protocol` 同理不包——它报错说明服务端的协议文件坏了；模型该按本地 skill 那份（同一份正文）继续、但知道版本没核上，包成带 `error` 的"成功"会让它以为核过了。

**归属拒绝不在 fail-open 范围内**（审计 COR-015）。`_safe` 兜的是瞬时故障；
`PermissionError` 重试一万次也一样，包成"看起来成功"会让调用方模型继续拿同一个错
`project_id` 去试下一个工具。REST 层的状态码口径是「这是谁的错」：
**401** = key 没过，**403** = key 过了但项目不是你的，**404** = 工具名不存在、或项目查无此 ID
（`core.ProjectNotFound`，与 403 同理刻意不返 500），**500** = 服务端真的坏了。

**别在 `deskcore/__init__` 之前 import db。** 它要先设 `AW_DISABLE_ST_CACHE=1`
（R-042，同 `worker.py` 顶部那行 `os.environ.setdefault`），否则 headless 进程会拿
`st.cache_data` 的 30-60s 旧数据。

**读 embedding 必须过 `db._parse_pgvector`。** PostgREST 把 `vector(768)` 序列化成
字符串，不归一的话 `cosine_similarity` 静默返回 0.0 —— 查重变哑弹且不报错（R-034）。
