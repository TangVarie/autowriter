# migrations/

> **2026-12-30 首页工作流图：五处数法**：首页把几件正常的事报成了坏（补录的老帖没标题、写手手改版不做改稿对比、起草单花到上限停下、后面那单在等前面那单、「建议投流」）。`033_flow_signals_counting.sql` 只重建 `flow_signals(_part)`，换五个数的数法，键不变、别的段一个字没动。要先有 032；先于或后于部署都行，写手不用做什么（写作台只多了 `doctor` 里一条说明，数一跑完就换）。**生产库 12-30 05:18 UTC 跑过了**（`docs/deskcore-runbook.md` §1.29，`docs/deskcore.md` §3.65「12-30 改的五处数法」）。

> **2026-12-22 首页工作流图要的数**：`032_flow_signals.sql` 加两个只读函数 `flow_signals(_part)`、`flow_snapshot()`，写作台 `GET /ops/flow` 用，给运营面板首页那张工作流图（TV D-274）。只回个数和时刻，没有项目名、代号、帖子编号；借卡那一段只有三个数（W-62）。先于或后于部署都行（没跑时那个路由回 503，首页的图写「看不到」），写手不用做什么。**生产库 2026-12-23 跑过了**（TV D-274）（`docs/deskcore-runbook.md` §1.28，`docs/deskcore.md` §3.65）。

> **2026-12-22 改稿查重排除旧版在库里比**：`031_dedup_exclude_versions.sql` 加一个只读函数 `deskcore_check_drafts_excluding`，改稿查重不用再把整个项目的历史指纹拉回写作台比。结果和原来逐篇一样，原来的查重函数一个字没动；先于或后于部署都行（没跑时自动走原来那条路），写手不用做什么。**生产库 2026-12-23 跑过了**（TV D-280）（`docs/deskcore-runbook.md` §1.27，`docs/deskcore.md` §3.63）。

> **2026-12-18 自动起草知识包**：负责人 12-18「知识包的基础知识不能让运营一条条手填，运营是核实以及补充」「网页搜索用模型自带搜索，小红书用 linkcheck 的实时端口」。`030_knowledge_drafts.sql` 建一张单子表 `knowledge_draft_jobs`：运营面板下单（带它用小红书实时端口采的摘要），写作台只存单，三省六部的 worker 上网查出处起草、只新增待核条目，结果写回这一行；一个包同时最多一单在排队或起草。只授 `service_role`、开 RLS、幂等，要先有 029。先于或后于部署都行（没跑时面板说表还没建，看条目、手动改条目照常），写手不用做什么。**生产库 2026-12-18 跑过了**（TV D-239）（`docs/deskcore-runbook.md` §1.26，`docs/deskcore.md` §3.61）。

> **2026-12-08 规则改动留痕**：规定页以后要让写手自己停用、恢复规则并能撤销（负责人 12-08 定），每次改动都要留下谁改的、从页面还是对话、改前改后、什么时候、撤销的是哪一次。`migrations/025_rule_edits.sql` 建一张只追加的表 `rule_edits`（改不了、删不掉，只随项目一起删）和两个函数 `deskcore_rule_set_state` / `deskcore_rule_undo`：在一个事务里锁住那条规则、核它属于这个项目、改档位、记一行；页面只能停用和恢复。撤销前核这条规则之后没再改过、留痕之外也没改过、没撤过、没挪过项目，有一条不对就拒（`PT409`）；不是这个项目的规则和改动一律当作没有（`PT404`）。不动 `memories` 和别的表，不碰任何数据。负责人 12-08 让工程先本地跑两遍、复核，再在生产库跑一次、只读核；先于代码跑，跑了什么都不变（还没有代码用它），写手不用做什么。生产库 12-08 已跑 025，当天只读核过（`docs/deskcore-runbook.md` §1.21）。2026-12-10 起规定页的停用 / 恢复、12-11 起规定页的「最近改过的」和撤销用它（`docs/deskcore.md` §3.50 / §3.51）。

> **2026-12-08 策略版本**：写作台读 TV 的策略当前版（只读、只回摘要）。先跑 TV 的 `schemas/strategy_v1.sql`，再跑 `migrations/026_strategy_current.sql`；顺序反了也不坏（读不到就返回空）。两份都用 `postgres` 整份跑（026 用 SQL Editor、`execute_sql` 或 MCP `apply_migration` 都行）。写手不用做什么。TV 的 `strategy_v1` 12-08 已在生产跑过、核过；026 已于 12-08 合并（aw#200）后在生产执行、当天只读核过（`docs/deskcore-runbook.md` §1.22）。

> **2026-11-14 审查修复**：调校笔记的写回改成按任务版本比较，完整笔记和精修销账在同一个事务里；旧笔记读不到时不发空历史的学习任务。负责人在 SQL Editor 跑一次 `migrations/021_style_distillation_cas.sql`，先于或后于部署都行（没跑时照 021 之前的写法保存，服务日志里响一次警告），写手不用做什么。同一分支里的「硬约束拿不准」改动已撤回。细节见 [审查修复说明](../docs/audit-fixes-2026-11-14.md)。生产库已跑 021（11-23 只读核过：函数和触发器都在）。

> **2026-11-23 查重超时**：`023_dedup_no_seqscan.sql` 给两个查重函数加计划器开关，修 `check_drafts` / `score_drafts` 的 8 秒超时（`docs/deskcore.md` §3.38）。负责人 2026-11-23 让工程直接在生产库跑了，已核；新库照编号跑。

> **2026-11-15 十三项第 3 项**：查重底稿上多记一列「这一场看到了哪几张经验卡、哪几条规律」。负责人在 SQL Editor 跑一次 `migrations/022_lesson_exposure.sql`，先于或后于部署都行（没跑时底稿照 022 之前的样子写，服务日志里响一次警告；跑了之后最多十分钟自动用上），写手不用做什么。生产库已跑 022（11-23 只读核过：11-16 起底稿上有这一列）。

> **2026-12-01 项目背景卡**：团队贴进来的资料（brief / 产品资料 / 策略方向）一版一行存进新表 `project_context`，三省六部的 worker 整理成这个项目自己的背景卡（`docs/deskcore.md` §3.47）。负责人在 SQL Editor 跑一次 `migrations/024_project_context.sql`，先于或后于部署都行（没跑时简报照旧、没有卡，`context-*` 命令说表还没建），写手不用做什么。生产库 12-08 已跑 024（合并前，用 MCP 以 `postgres` 身份整份跑一次），当天只读核过，读数见 `docs/deskcore-runbook.md` §1.20。

给**已存在的库**打的增量 SQL。

## 基线与增量

| | 作用 | 何时跑 |
|---|---|---|
| `000_baseline.sql` | schema 的**源头**，fresh install 一把建全 | 新环境初始化 |
| `001+.sql` | 增量，把已有的库升到和源头一致 | 已有库升级 |

**加表/加列/改函数必须两边都改。** 只改增量 → 新环境缺东西；只改基线 →
生产库升不上去。两边都写成幂等（`IF NOT EXISTS` / `CREATE OR REPLACE` /
`DROP … IF EXISTS`），重复执行必须是干净 no-op。

> ⚠️ **加表还有第三步：发 `GRANT`。建出来 ≠ 能访问。**
>
> `service_role` **绕过 RLS，但不绕过表级 `GRANT`**——两套独立机制。它在
> `public` 下看着无所不能，靠的是 Supabase 给 `public` 配的 default privileges；
> `autowriter` 是本仓自建的 schema，**没有**这份默认授权，新表出生就是零权限。
>
> 代价在 2026-08-26 首次真部署当天兑现：`001` 建的四张表一行 `GRANT` 都没有
> （它只给两个**函数**发了 `EXECUTE`，于是"权限这块齐了"的错觉很完整——函数
> 能跑是因为 `SECURITY DEFINER` 走 owner 权限，和表权限无关）。deskcore 除
> `list_projects` 外每个工具都挂在 `42501 permission denied for table
> draft_fingerprints`，而 `/health` 全绿。补丁是 `007_deskcore_table_grants.sql`。
>
> 同一次排查还翻出 `calibration_note_audit` 也不在基线的授权名单里。现存库
> 看不出来（那张表建于 Supabase 授权口径变更之前，带着历史 `GRANT`），坏的只有
> **新开的库**——而 `db.log_calibration_audit` 的写入是 `except: pass`，表现是
> 调教笔记的审计流水**静默地一条都不留**。
>
> 现在 `tests/sql_parity_check.py` 常驻一条断言：**`autowriter` 下每一张表都必须
> 对 `service_role` 有 `SELECT/INSERT/UPDATE/DELETE`**。断的是不变量而不是名单，
> 以后加表忘了发 `GRANT`，CI 自己会红，不需要谁想起来更新清单。

> ⚠️ **基线原来是 `db.py` 里一个 1162 行的 Python 字符串（`CREATE_TABLES_SQL`）。**
> 审计 SUP-010 把它搬成了文件。搬的理由不是"db.py 太大"（虽然确实从 4438 行降到
> 3280），而是**没有任何代码执行过它，所以也没有任何东西验证过它**。
>
> 代价是真实发生过的：2026-08-24 修 COR-014 时发现，`db.py` 里那份
> `deskcore_commit_fingerprints` 还带着"空开头的 title-only 稿会互相精确撞车"这个
> bug——而 `001` 里同一个函数早就修好了。也就是说**任何一个新环境都会带着一个老
> bug 出生**，而没人会发现。
>
> 现在 `tests/sql_parity_check.py`（CI 每次跑）会在一个空库上真的执行：
> 空库 → `000` → 目录下**全部**增量（它 glob 整个目录，新增的自动进链）→ **再跑一遍全部**
> （验幂等）→ 抽查表与函数是否都在 → **`autowriter` 下每张表对 `service_role` 的四个权限一个不缺**
> → **`008` 的按模型过滤落在 `deskcore_check_drafts` 的最终函数体里**（问的是终态，不是「008 跑没跑」）
> → **`019` 的两个记号落在两条查重函数的最终函数体里**（只验写法，不断言计划：夹具只有几行，计划器对小表本来就选顺序扫描）
> → 逐例比对下推 SQL 与 Python 算出来的数（`019` 起多一例：别的项目里的同一篇不许算进来）。
> **这才是"消双写"真正的意思：不是只留一份，而是让两份必须对得上、对不上就报错。**
>
> 这个 harness 上线当天就抓到两个真问题：`004` 的 `CREATE OR REPLACE` 在
> 005-era 基线上会报 `cannot change return type`；`005` 里 6 参版的
> `deskcore_commit_fingerprints` 用了裸 `CREATE FUNCTION`，重跑会报
> `already exists`（也就是**不幂等**，而 README 这一节正好承诺了幂等）。

> ⚠️ **但它有个天生的盲区，2026-09-16 补上了。**
>
> 这个 harness 跑的是**完整链条**（`000` → 全部增量）。而增量里凡是 `DROP` 掉再
> 重建的函数，都会把基线那一版盖掉——于是**基线自己漂了也永远看不出来**，
> 因为终态总是对的。
>
> 实际漂的就是这两个：`deskcore_check_drafts` 停在 2 参（缺 `005` 的样本量前置闸、
> 缺 `008` 的按 `embedding_model` 过滤）；`deskcore_commit_fingerprints` 签名对但
> 函数体缺两处样本量闸，**而且 `INSERT` 的列里根本没有 `embedding_model`**。
> 后者最坏：一个只跑 `000` 的新库写进去的指纹全都没有模型名，而查重那一路按
> 模型名过滤——**指纹写了，却永远匹配不上**，不报错。
>
> 而「只跑 `000`」正是本文件第一张表承诺的 fresh install 路径。
>
> 现在 `tests/test_baseline_parity.py`（**纯文本比对，不需要数据库，每次 pytest 都跑**）
> 守四条：基线里的函数块与「最后改它的那个增量」**字节级相同**；`GRANT` 签名跟着
> 函数签名走；`FINAL_SOURCE` 登记的确实是目录里最后定义它的那个文件（防的是以后
> 加 `009` 又漂）；增量里 `DROP` 掉重建的函数都得登记。
>
> **所以改增量里那些函数的维护方式是：把整块原样复制进基线。** 刻意要求字节相同、
> 而不是"语义等价"——后者得先解析 SQL，而解析器一旦有 bug，失效方式恰好是
> "看起来绿、其实漂了"，正是这条要治的病。基线特有的说明写在 `CREATE` 上方，
> 不要写进函数块里面。

## 历史

`001` 之前的 schema 变更记在 **truth-vault 仓的 `autowriter-migrations/`**
（编号 001–008）——⚠️ 注意那是**另一套**编号，与本目录的 `001`–`008` 同号不同物，
本目录的 `001` 不是它的续号。那批存在于 TV，是因为当年 TV 为**集成**改 autowriter 的
schema（`external_source` / `example_label_proposal` / `tv_synced_user_id` 回填
等都是集成产物，007 只是 `db.py::CREATE_TABLES_SQL` 的一份快照）。

那不构成「TV 拥有 autowriter 的 schema」的通则。**autowriter 自己的能力，
schema 归自己**——本目录从 deskcore 开始（TV `DECISIONS.md` D-041 /
`docs/10-sister-repo-followups.md` R-034）。

## 怎么跑

Supabase SQL Editor 粘贴执行，或 MCP `apply_migration`。
**建议先在 branch 库跑一遍 + `get_advisors` 核验无回归再进 prod。**

**跑之前和跑之后各查一次库到底是什么状态**——别照着这份清单推断：

⚠️ `doctor` **直连库**读 schema，所以要先有 `SUPABASE_URL` + `SUPABASE_SERVICE_ROLE_KEY`。
没配时抛的是一句讲「worker 领不到 job」的 `RuntimeError`（`db.get_service_client` 的通用文案），
跟迁移无关——不是你命令敲错了。

```bash
python -m deskcore.cli doctor                    # 逐个探测, 只读; 缺哪个、缺了会怎样
python -m deskcore.cli doctor --project <uuid>   # 额外打印这个项目的指纹回填缺口
```

它用的判据与真正消费这些迁移的代码同源（`store.rpc_missing`），所以不会出现
"文档说跑过了、代码认为没跑"这种分歧。`003` 建的是唯一索引，PostgREST 看不见
索引，它会诚实地报 `unprobeable` 并把该跑的 SQL 交出来。

> 这条命令是补上去的，因为**没跑迁移这件事在运行期完全看不见**：2026-08-26
> 实测生产库 `kduysqedr` 只跑过 `001`，而 runbook §0 当时写着"schema 也上了
> 生产"。查一次库就知道，但在这之前没有任何一条命令能查。

## 清单

| | 内容 | 不跑会怎样 |
|---|---|---|
| `000_baseline.sql` | 全部 15 张表 + 8 个函数 + RLS policy + 索引 + 触发器 | 新环境什么都没有。**已有库不要跑它**——跑增量就够。它幂等、落在任何中途态上也不会留下重复重载（2026-09-16 起两条断言守着：函数体与增量字节相同、基线落在历史签名之上仍只剩一个重载，见下） |
| `001_deskcore.sql` | 发牌台账 / 成稿指纹 / 个人调校笔记 / 精修 diff 四张表（含它们的表级 `GRANT`，与 `007` 同一条语句）+ 两个 RPC（`deskcore_reserve_angles` / `deskcore_commit_fingerprints`）+ `items.updated_at` 与两个 `updated_at` 触发器 | deskcore 整个不可用；另外 `items.updated_at` 缺席会让 TV 的 `sync_autowriter_decisions_to_prepublish` 退回只按 `created_at` 增量同步，迟到的人工决策重新开始漏收 |
| `002_calibration_cas.sql` | `update_calibration_notes_cas`（审计 COR-003） | 退回旧 CAS 路径并埋 `calibration_cas_rpc_missing`；长笔记（>4000 字级）的自动学习仍然静默停摆 |
| `003_versions_unique_num.sql` | `UNIQUE(item_id, version_num)`（审计 COR-004） | 少了数据库层保护；应用层重试本身不依赖它。⚠️ 会先把历史重复对子重编号再建索引 |
| `004_deskcore_check_pushdown.sql` | `deskcore_check_drafts` + `deskcore_fingerprint_counts`（审计 SUP-002/SUP-004/ROB-004/ROB-011） | `check_drafts` 退回 Python 逐对比对并埋 `deskcore_rpc_missing`：结论一致但慢，且回到 4000 条上限；`list_projects` 退回逐项目 count |
| `005_deskcore_containment.sql` | **替换** `deskcore_check_drafts` 与 `deskcore_commit_fingerprints`（审计 COR-014）：正文四字串改走 bottom-k 的标准估计式，并多回一路**包含度** | 查重仍然跑，但**短稿整段照搬长稿抓不到**——那种形状下 Jaccard 的真值本来就够不着硬闸线。`check_drafts` 会在 `summary.containment_skipped_warning` 里明说这一路没生效；`commit` 侧自动回退 4 参旧签名（竞态窗口仍然关着，只是不做包含度重查） |
| `006_item_decision_provenance.sql` | `items` 加 `decision_source` / `reviewer_id` / `decided_at` 三列 + 一条部分索引（跨库审计 COR-004 / COR-007） | ⚠️ **这一个不跑是硬失败，不是降级**——见下 |
| `007_deskcore_table_grants.sql` | 把 `001` 建的那四张表授权给 `service_role`（2026-08-26 之前那版 `001` 只给函数发了 `EXECUTE`，表漏了；现在的 `001` 已含同一条 `GRANT`，所以这一半对新库是 no-op）+ 给 `calibration_note_audit` 补 `service_role` 全套 / `authenticated` 的 `SELECT,INSERT`，并**收回** `authenticated` 对它的 `UPDATE`/`DELETE`（审计表 append-only）——后面这三条只在这里和基线里有，所以**任何跑过 `001` 的库仍然都要跑 `007`** | ⚠️ **硬失败**：碰 `001` 那四张表的工具全挂在 `42501 permission denied`，而 `/health` 全绿——见下 |
| `008_embedding_model_isolation.sql` | `deskcore_check_drafts` 的标题语义那一路加**按 `embedding_model` 过滤**（`CREATE OR REPLACE`，签名不变） | 换过 embedding 模型的库上，标题语义比对会把**别的模型产的**向量也算进来。跨模型余弦是噪声：既放过真重复、也误杀无关稿，而 `semantic_degraded` 照报 `false`——见下 |
| `009_tv_links.sql` | 写作台 ↔ TV 的稿子对照：`tv_project_map`（TV 的 `project_id` ↔ 写作台项目，谁是补录目标）、`tv_note_links`（每条 TV 笔记对到哪一版、怎么对上的）+ 两个跨 schema 的 `SECURITY DEFINER` RPC：`deskcore_tv_notes`（读 `truth_vault.notes`）、`deskcore_tv_backfill_lineage`（把对照写回 TV 的 `source_autowriter_*` 两列，**只填 NULL**）。两个函数用 `to_regclass` 守着，库里没有 `truth_vault` 时返回空，本地 harness 与新库都建得出来。另有 `ingest_locks` + `deskcore_ingest_lock` / `deskcore_ingest_unlock`：补录的**跨进程**互斥（服务进程的 `ingest_published` 工具与 CLI/cron 的 `tv-sync` 都会「先读指纹再写」），按项目一行、带 TTL、到期可接管 | `tv-sync` 整个不可用：TV 的笔记认不回写作台的版本，已发未入库的稿子补不进指纹库，「爆没爆」永远回不到写作台（2026-09-17 之前的状态：5966 条笔记 lineage 全 NULL） |
| `010_tv_links_rls.sql` | `009` 建的三张表（`tv_project_map` / `tv_note_links` / `ingest_locks`）开 RLS，与本 schema 其他表同一口径；生产库里那张手工留的 `versions_num_backup_20260826` 也顺手开（`to_regclass` 守着，本地与新库跳过）。**幂等，doctor 不探它**（RLS 开没开从 PostgREST 探不到，且漏跑不影响功能）；`tests/sql_parity_check.py` 守「autowriter 下每张表都开了 RLS」这条不变量 | 什么功能都不坏：anon / authenticated 对这几张表本来就没有表级 GRANT，service_role 绕 RLS。差的是 Supabase advisor 一直报 `rls_disabled_in_public`，以及以后谁给 anon 发了 GRANT 会一下子把整张表露出去 |
| `011_angle_outcomes_view.sql` | 视图 `autowriter.v_angle_outcomes`：发牌台账用掉的坐标 → `tv_note_links` → `truth_vault.notes.tier`（2026-09-24，JevforCoentent docs/00「顺手查到 · 写作台」）。只列用掉了的坐标，还没对上笔记的 `note_id` / `tier` 为 NULL（算爆文率要分母）；只认真对上的对照（与 `core._TV_BACKFILL_KINDS` 同一份名单，`ingested` 不认）。⚠️ **要用底表属主跑**（Supabase 上 SQL Editor / `apply_migration` 的默认身份 `postgres`）：视图以属主身份读底表（`security_invoker = false`），三张底表 RLS 开着且无 policy，换一个普通角色建出来的视图会**永远 0 行且不报错**——所以它先验当前角色，不够格当场 `RAISE`。**只 GRANT 给 `service_role`**，显式收回 anon / authenticated（明细视图，看板要看就在 TV 那边建 public 聚合视图）。库里没有 `truth_vault.notes` 时整段 NOTICE 跳过，TV 落库之后重跑即可；基线里有逐字相同的一段 | **可降级**：今天没有任何代码读它，缺了只是发牌加权（docs/31 位置 ④）拿不到结果。`doctor` 探得到：视图不在报 missing；视图在但没授权也报 missing 并指回 011（GRANT 在它自己里面，不是 `007`） |
| `012_review_via_agent_provenance.sql` | 经代理转述的人审要和「人亲手点的」分开（2026-10-09，审计 A-01：生产库 `decision_source='human'` 的 32 行全是 deskcore `review_drafts` 在模型自己的工具链里写的，分不出是不是真有人说过）。`decision_source` 的 CHECK 多认 **`human_via_agent`**（工具从此只写它，`human` 留给 Streamlit 的按钮）；`items` 加 `decision_note`（用户原话，`CHECK char_length ≤ 200`，工具参数 `user_words` 必填）/ `decided_within_s`（距被审那一版 `versions.created_at` 的秒数，服务端算）两列；另建一条只盖 `human_via_agent` 的部分索引，006 那条 `human` 的不动。存量不回填。幂等（CHECK 用 DO 块看现有定义，有新值就跳过）；基线里有同样的改动 | ⚠️ **硬失败，和 006 一样**：`update_item_status` 每次决定都整行重写两列（没传就写 NULL，不许顶着上一次代理决定的原话），所以没跑 012 的库上任何审稿决定都写不进去（翻译成"跑 012"）；`review_drafts` 还会撞旧 CHECK。`doctor` 探两列（CHECK 从 PostgREST 探不到，用列当代理） |
| `013_tv_edits.sql` | 人改得多的同一篇也认 + 记下人在发布前改了什么（2026-10-19，D-120 / W-23）。`tv_note_links.match_kind` 的 CHECK 多认 **`edited`**（包含度 0.30~0.60 且领先第二名 ≥0.15）；新表 `tv_edit_diffs`（每条对上的笔记一行改动差异，tv-sync 每晚写）和 `tv_edit_digest_acks`（每个项目的每周摘要看到哪儿了，`ack_edit_digest` 写）；`v_angle_outcomes` 视图在的话把 `edited` 也算作对上（视图块与基线逐字相同，`tests/test_angle_outcomes_view.py`）。幂等（CHECK 先删后加同名；表 IF NOT EXISTS）；基线里有同样的改动 | ⚠️ 硬失败只打 tv-sync 写 `edited` 的那一块（旧 CHECK 拒，那一块对照当晚写不进去）；差异和每周摘要缺表时只记 WARN、不报错。`doctor` 探两张表 |
| `014_tv_edit_diff_rev.sql` | 改动差异的口径版本（2026-10-20）：`tv_edit_diffs.diff_rev`。013 首晚 125 条"改过"只差稿子末尾的 #话题 行，`edit_diff` 改成两边先去话题；旧口径的行由 tv-sync 重算，每周摘要只读当前口径。幂等（ADD COLUMN IF NOT EXISTS）；基线里有同样的列 | 不跑：tv-sync 读差异失败（对照照写、退出码 1），open_project 不带摘要。`doctor` 探这一列 |
| `015_rule_compiles.sql` | 规则编译结果的缓存（2026-10-20，D-121）：新表 `rule_compiles`（`memory_id` → `memories(id)` ON DELETE CASCADE、`sha`、`result` jsonb、`model`、`compiled_at`，主键 `(memory_id, sha)`），存 Jev `POST /compile_rules` 每条规则的结果（带 `error` 的不存）。sha 与 Jev `rules.rule_sha` 同算法，规则原文或适用范围一改就重编。**不复用** `memories.rule_payload`（那是人手设的代码检查）。只授 `service_role`，开 RLS。幂等；基线里有同样的表 | **可降级**：`compile-rules` 与后台补编在读缓存这一步就失败（status error、记 WARN，一条都不发给 Jev，不花编译的钱）；`check_rules` 回 `status: error`、记 ERROR 日志（写手那边是这次规则没查成、不能说守住了，存档已成功、交付不受影响；不是 500，也不是「规则还没编好」）；简报和存档不受影响。`doctor` 探这张表 |
| `016_tv_notes_skip_vanished.sql` | tv-sync 不再读飞书里已删的篇（2026-10-26，I-22）：`deskcore_tv_notes` 多一个条件，TV 的视图 `truth_vault.v_notes_vanished`（D-103：盖过 last_seen 戳、但不在本项目最近一次完整同步里）在时，不返回本项目里它列着的篇。签名、返回列、`SECURITY DEFINER` 与 009 相同，`CREATE OR REPLACE` 即可、授权照发；视图不在（新库、本地 harness）就照旧全给。tv-sync 与 tv-resolve 都只经这个 RPC 读 TV，Python 不改；删了的篇已有的 `tv_note_links` 一行不动（血缘、补录副本、unmatched 都留着）。**用函数属主跑**（SQL Editor / `apply_migration` 的默认身份 `postgres`，它有 BYPASSRLS）。幂等；基线里有逐字节相同的函数块（`tests/test_baseline_parity.py`），`tests/sql_parity_check.py` 用 TV 视图原文在真库上验 | ⚠️ **静默错答**，和 008 同类：不报错、不留痕。飞书里删掉或挪走的篇 tv-sync 每晚照样读回来重对：项目有补录目标时，对不上的被当成新稿补录成副本、进那个项目的指纹库（查重会拿它拦新稿）；没有补录目标时每晚重写一遍 unmatched（10-26：HATHERINE_phase1 6 条）。10-26 起 BJS_phase1 里挪去 BJS_phase2 的 79 篇在这张视图里，其中 14 篇是 unmatched：**016 没跑之前别把 BJS_phase1 的补录目标改回 true**。`doctor` 报 `unprobeable`（函数体从 PostgREST 读不到），给出查函数体和视图的那句 SQL |
| `017_tv_link_text_fp.sql` | tv-sync 核对已对上的对照的 TV 正文（2026-10-27，W-34）：`tv_note_links` 加 `tv_text_fp`（最近一次核对时 TV 正文的指纹），新 RPC `deskcore_tv_clear_lineage(_links)` 把 TV 的 `source_autowriter_version_id / _item_id` 清成 NULL——**只清两列都还等于传进来那一对的行**（写作台自己当初写回去的），返回清了的 `note_id`（JSONB 数组）。清完同一晚 009 的回填（只填 NULL）写新版本；009 的规则不变。新列不另发 GRANT（表级权限覆盖）。**用函数属主跑**（SQL Editor / `apply_migration` 的默认身份 `postgres`）。幂等；基线里有逐字节相同的函数块（`tests/test_baseline_parity.py`），`tests/sql_parity_check.py` 在真库上验 compare-and-swap | **硬失败、不写错数据**：代码先于本迁移上线时 tv-sync 读 `tv_note_links` 选不到 `tv_text_fp`，每个 TV 项目都失败、退出码 1、一行不写。所以**先跑 017 再合并代码**。`doctor` 探列和 RPC（空 `_links` 一行不碰） |
| `018_draft_snapshots.sql` | 查重时记下的底稿（2026-10-29，W-38）：新表 `draft_snapshots`（`project_id` → `projects(id)` ON DELETE CASCADE、`user_id`、`check_id`（一次查重一个）、`title`、`body`、`angle_key`、`text_fp`（`tvlink.text_fp`）、`status`（查重结论）、`flywheel_arm` / `flywheel_arm_source`、`checked_at`，转正后填 `version_id` / `promoted_at` / `note_id`），两条部分索引（没转正的按项目、时间；带 `angle_key` 的按项目、写手、时间）。`check_drafts` 每查一篇记一行，**不进 `draft_fingerprints`**（不挡后面的稿子）；tv-sync 对不上写作台版本的帖先拿它对，对上了转成真的版本（建身份、写指纹、销牌）。存的是稿子全文：只授 `service_role`，开 RLS、不建 policy；留 60 天（`tv-sync --all` 每晚删更早的）。幂等；基线里有同样的表 | **可降级，但先跑 018 再部署代码**：不跑的话 `check_drafts` 照常判（记底稿失败只记 WARN，不碰判定），tv-sync 跳过底稿那一步、照旧补录——模型没调 `score_drafts` 的稿子发出去以后认不回写作台（补录成副本、牌不销、没有改稿差异），和 018 之前一样；可同一次部署已经不再催模型存档，这段时间只查了重的稿子会被补录成副本（终态）。`doctor` 探这张表 |
| `019_dedup_gin_first.sql` | 查重取候选先走四字串的 GIN 索引、再筛项目（2026-11-11，W-21 / AU-F08）：**只换** `deskcore_check_drafts`（`008` 那一版）和 `deskcore_commit_fingerprints`（`005` 那一版）里取候选的那一步，写成 `cand AS MATERIALIZED (... WHERE f.ngram_hashes && (SELECT ng))`，项目条件挪到读 `cand` 的那一层。原来的写法计划器按项目索引取出整个项目的行再逐行比，`draft_fp_ngram_gin_idx` 轮不上：生产库最大的项目（1,163 行）10 篇一组 3.7 秒，一组稿子在查重、入库前重查、入库写指纹三处各付一次。两个记号缺一不可（`MATERIALIZED` 挡项目条件下推；`(SELECT ng)` 对计划器藏起数组的值，否则每条连接头几次执行走全表顺序扫描；`OFFSET 0` 的写法同样走顺序扫描，不能用）。候选集、判定公式、阈值、签名、返回列、授权都不变，不碰数据；`CREATE OR REPLACE`，幂等；基线里是同样两块（`tests/test_baseline_parity.py`），`tests/test_dedup_gin_first.py` 钉两个记号和「只换了这一步」。Python 不改，先于或后于部署都行。**用函数属主跑**（SQL Editor 的 `postgres`）；跑完用文件末尾那句 `EXPLAIN` 核一次，回滚也写在文件末尾 | **不影响结论，只是慢**：取候选按项目把历史指纹逐行比一遍，耗时跟项目的历史条数涨（千行的项目每篇约 0.4 秒）。跑了之后二三十行以下的小项目每篇多 10~20 毫秒（GIN 的钱跟全库命中的行数走）。`doctor` 探不到函数体，报 `unprobeable` 并给出查两个记号的 SQL |
| `020_tv_link_gate.sql` | 回流闸 v1（2026-11-12）：给 `tv_note_links` 加四个可空的列——`origin`（帖的来源：`desk` / `desk_edited` / `copied_back` / `elsewhere` / `unclear`，只是标签）、`gate`（这篇已发的帖能不能拿来学：`pass` / `fail` / `unsure` / `hold` / `withdrawn`）、`gate_reasons`（原因名和一个重合数，没有帖的文字）、`gate_at`（最近一次判它的时刻）。别的什么都不动：不建表、不建函数、不发 GRANT（007/009 的表级权限覆盖新列）、不碰一行数据、不加 CHECK（取值和判法都在 `deskcore/postgate.py` 一处）。写的一方是 tv-sync 每晚的最后一步（`core._tv_gate`），只 `UPDATE` 这四列。幂等；基线里有同样的几行 | **可降级，先于或后于部署都行**：不跑的话 tv-sync 的最后一步读不到这四列就整步跳过（对照、补录照常，退出码不变），每篇已发的帖没有结论，读结论的各处当作「没判过」、行为和以前一样。跑了之后当晚的 tv-sync 起开始记，不用别的操作。`doctor` 探这四列 |
| `021_style_distillation_cas.sql` | 调校笔记写回的比较并替换（2026-11-14，外部审查 F01）：新函数 `deskcore_save_style_cas(_project_id, _user_id, _notes, _expected_updated_at, _edit_ids)` 在一个事务里比较笔记的版本（`updated_at`）、整份替换笔记、只销传进来的那几条精修；版本对不上，或者有一条精修不属于这个项目和身份、已经销过，就什么都不改、回 0 行。`user_calibration_notes` 的 `updated_at` 触发器换成 `deskcore_style_revision()`：每次更新版本都往前走，同一个事务里连改两次、系统时间回拨也不会重复。只授 `service_role`。不重写任何现有笔记或精修。幂等；基线里有逐字节相同的函数块（`tests/test_baseline_parity.py`），`tests/sql_parity_check.py` 在真库上验两份任务相争、首次保存相争、失败时笔记和销账一起回滚 | **可降级，先于或后于部署都行**：没跑时 `save_my_style` 照 021 之前的写法保存（整份覆盖、按 id 销账，不比较版本），服务日志里响一次警告；跑过之后自动改用新函数，不用重新部署。只认「函数不存在」（PGRST202 / 42883），别的错误照旧报错。`doctor` 里「deskcore_save_style_cas」applied 即到位 |
| `022_lesson_exposure.sql` | 查重底稿上的曝光记录（2026-11-15，十三项第 3 项）：给 `draft_snapshots` 加一个可空的列 `lesson_exposure`（JSONB，`{"cards": [source_note_id…], "patterns": [规律标识…], "borrows", "first_at", "last_at"}`；NULL = 那次查重时不知道）。不建表、不建函数、不发 GRANT、不碰数据；同样的一行也进了 `000_baseline.sql`。它是曝光记录，不是「这篇稿子用了这张卡」的证明（`docs/deskcore.md` §3.33）。 | **可降级，先后都行**：`check_drafts` 记底稿那一步发现没有这一列就去掉它再写一次（警告一次），底稿和以前一模一样；tv-sync 读底稿退回原来那几列。存档的批次照样在 `batches.params.lesson_exposure` 里记，少的只是「只查了重、没存档就发出去」的稿子转正时带不上。跑了之后最多十分钟自动用上，不用重新部署。`doctor` 探得到。 |
| `023_dedup_no_seqscan.sql` | 查重的两个函数不许走全表顺序扫描（2026-11-23）：`deskcore_check_drafts`、`deskcore_commit_fingerprints` 各 `ALTER FUNCTION … SET enable_seqscan = off`，只在函数执行期间生效。函数体、签名、返回列、授权、数据都不动；同样两句也进了 `000_baseline.sql`。起因：指纹表长到约 8,000 行之后计划器绕开 `draft_fp_ngram_gin_idx` 改走全表顺序扫描（一篇约 3.5 秒，走索引约 0.16 秒），一批 5 篇超过 PostgREST 的 8 秒上限。可重跑；回滚写在文件头。**用函数属主跑**（SQL Editor 的 `postgres`）。2026-11-23 负责人让工程直接在生产库跑了、只读核过（`docs/deskcore.md` §3.38）。 | **不跑就会坏**：查重结论不变，但大一点的批会超时，`check_drafts` / `score_drafts` 报 `APIError code=57014`，写手那边照协议停下、交付不了。`doctor` 探不到函数配置，报 `unprobeable` 并给出查的 SQL。 |
| `024_project_context.sql` | 项目背景卡（2026-12-01，owner 定，D-193）：新表 `project_context`，一个项目一版一行——团队贴的资料原文（`materials`，一段 ≤ 12000 字、一版最多 4 段、合计 ≤ 40000 字，`parts` 记每段的 sha / 字数 / 位置）、三省六部的 worker 整理出的卡（`card`，`ctx_card_v1`）、复核结论（`review`）、每一步的用量（`run`，只有模型名、token、毫秒、钱，没有字）、状态（`pending` 攒资料 → `building` 整理中 → `ready` / `failed`；`retired` 是负责人退掉的那一版）。同一个项目最多一行 `pending`、最多一行 `building`（两条部分唯一索引）；`error_class` 只许小写字母和下划线。存的是客户资料原文：只授 `service_role` 的 `SELECT, INSERT, UPDATE`（**不授 `DELETE`**：不要的版本改成 `retired`，项目删了随项目级联删；`tests/sql_parity_check.py` 对这张表反过来查「没有 DELETE」），开 RLS、不建 policy，显式收回 anon / authenticated。幂等；基线里有同样的表 | **可降级，先于或后于部署都行**：没跑时 `open_project` 的简报和以前一模一样（读不到这张表就当没有卡，服务日志里警告一次；卡进简报那一步上线之后才有这一读），写手那边的 `project_context` 工具（同样上线之后才有）说资料这次没存上、这一场照贴的资料写；CLI 的 `context-*` 命令说表还没建、退出码 1。跑了之后不用重新部署。`doctor` 探这张表 |
| `025_rule_edits.sql` | 规则改动留痕（2026-12-08，负责人定）：新表 `rule_edits` 一次改动一行——`project_id`（全局规则为 NULL）、`memory_id`（不建外键：规则删了留痕还在）、`target`（`rule`，以后还有项目总要求 `requirement`）、`action`（`create` / `merge` / `state` / `text` / `delete` / `restore`，后三种以后用）、`before` / `after`（整行，不带向量）、`via`（`page` / `chat`）、`by_name`（钥匙备注名，1~40 字，不带控制字符和首尾空格）、`by_key`（钥匙短指纹：带服务端密钥的 HMAC-SHA256 截成 16 位十六进制，页面改动必带）、`undoes`（撤销的是哪一次）。`via` / `by_name` / `by_key` 由写作台按路由和服务端的钥匙记录填，数据库验证不了，不能取请求里的值。只追加：照样授 `service_role` 四个权限（`tests/sql_parity_check.py` 的不变量不开例外），改、删、清空由触发器挡（属主也挡；两个触发器开成 `ALWAYS`，`session_replication_role = replica` 也关不掉），只在项目删了时随项目级联删：触发器函数 `SECURITY INVOKER`，要当前身份是表的属主（PG 做外键级联时切成引用表的属主）并且项目已经不在了，先把项目挪到别的 id 再删留痕的那一招挡得住；挡不住的是拿着 `service_role` 删掉整个项目再按原编号插回去，写在文件头。`deskcore_rule_set_state`：对话能改 `status` / `muted_until` / `severity` / `applicability`（`store.update_memory_fields` 的白名单去掉 `frequency`，那是 `record_rule` 的计数），页面只能改这个项目的项目规则的 `status` / `muted_until`；可带「我看到的是这样」的核对，对不上 `PT409`。`deskcore_rule_undo` 只撤档位改动，之后又改过、值对不上、撤过了、规则挪过项目或范围都拒（`PT409`，`HINT` 各是一个固定的词，代码按它分措辞）；规则或改动不存在、不是这个项目的（页面上还有全局规则的改动）都回 `PT404`。三个函数都 `SECURITY INVOKER`、`search_path` 只有 `pg_catalog`，只授 `service_role`；规则的行锁用 `FOR NO KEY UPDATE`（不挡别的表插指向它的外键）；表开 RLS、不建 policy。record_rule 新建 / 合并的留痕由应用直接 `INSERT`，约定写在文件头。开头 `SET LOCAL lock_timeout = '3s'`（第一次跑要短暂锁 `projects`）。幂等；基线里有逐字节相同的一段（`tests/test_baseline_parity.py`），`tests/sql_parity_check.py` 在完整链条、只跑基线、只跑 025 的三种库上验行为、授权和目录形状，并验两个会话抢同一条规则时排队（撤销对改动、改动对改动）。回滚和删行的写法在文件头，都带 `lock_timeout` | **写手照旧能在对话里改**：2026-12-10 起规定页的停用 / 恢复用它（页面调的是 027 升级后的 10 参 `deskcore_rule_set_state`）；2026-12-11 起规定页的「最近改过的」读这张表（只取 JSON 路径上的几个状态字段，不取整列 `before` / `after`），撤销调 027 升级后的 8 参 `deskcore_rule_undo`。没跑时页面上的按钮照出（GET 不探函数），点了说「这个链接现在不能改规则」，「最近改过的」那一块写「这次没读到」，写手照旧在对话里改、不留痕（`docs/deskcore.md` §3.50 / §3.51）。`doctor` 探这张表和两个函数（文件头说「第一个用它的代码 PR 补 doctor 探测」，这一步已先补上）；两个触发器探不到，报 `unprobeable` 并给出查的 SQL |
| `026_strategy_current.sql` | 写作台读 TV 的策略当前版（2026-12-08，owner：策略版本存在我们自己的库里，写作台只拿摘要）：新函数 `deskcore_strategy_current(_project_id)`，写作台项目 → `tv_project_map` → TV 的 `strategy.v_current`（「当前版」怎么算只在 TV 那边写一处，策略面板和写作台看到的第几版是同一个口径）。回 TV 代号、版本号、本周方向到哪天、内容方向、本周方向（过了到期日是 NULL）、给写手的要点；**不回原文、文档链接**，也不回谁改的、几号起。一个写作台项目可能对上多个 TV 代号，每个一行，调用方逐行带代号显示；空 = 读不到（没对上代号、还没有生效的版本、TV 那份还没跑）。`SECURITY DEFINER`、`search_path` 钉在 `pg_catalog`、只授 `service_role`，`to_regclass` 守着，库里没有 `strategy` 时返回空；守卫还核 `strategy` 和 `v_current` 的属主就是函数的属主，不是就返回空。幂等；基线里有逐字节相同的函数块（`tests/test_baseline_parity.py`），`tests/sql_parity_check.py` 用 TV 视图原文在真库上验。**先跑 TV 的 `schemas/strategy_v1.sql`，再跑这份**（生产库上 TV 那份 12-08 已跑过、核过）；用 `strategy.v_current` 的属主 `postgres` 跑（SQL Editor、`execute_sql` 或 MCP `apply_migration`）。跑完的核对和读数记在 runbook §1.22 | **可降级**：今天没有调用方（规定页和简报读它是后面的 PR），缺了只是写作台读不到策略版本。`doctor` 探这个 RPC（全零的 UUID 对不上项目，回空、不写东西） |
| `027_writer_layers.sql` | 多写手团队层 / 个人层隔离（2026-12-09，W-76 / D-208）：`memories` 加列 `layer TEXT NOT NULL DEFAULT 'team'` + `memories_layer_ck CHECK (layer IN ('team', 'personal'))` + 两条部分索引（存量规则自动落 `'team'`，零重写）；升级 `deskcore_save_style_cas` 为 6 参（加 `_team_id UUID DEFAULT NULL`，按 `COALESCE(_team_id, _user_id)` 核项目归属，`user_calibration_notes` / `style_edits` 仍严格按 `_user_id` 隔离）；升级 `deskcore_rule_set_state`（10 参）/ `deskcore_rule_undo`（8 参），加 `_team_id` / `_team_rule_admin`：`personal` 规则只许本人改/撤（即使 `team_rule_admin` 也不能碰别人的个人规则），`team` 规则只许 `team_rule_admin` 改/撤，改了 `layer` 后撤销旧改动报 `PT409 (moved)`。先 `DROP FUNCTION IF EXISTS` 021/025 旧签名再建，幂等，开头 `SET LOCAL lock_timeout = '3s'`。基线里有同口径列/约束/索引与逐字节相同的三个函数块（`tests/test_baseline_parity.py`），`tests/sql_parity_check.py` 在真 PG16 上验多写手隔离与 025→027 升级路径。存量团队 `user_calibration_notes` 清理并迁入 `projects.calibration_notes` 见 `scripts/migrate_calibration_notes_w76.sql` | **先跑 027 再切多写手 `DESKCORE_KEYS`**：代码上线前先跑 027 零影响（新增参数均有 `DEFAULT NULL`，存量规则默认 `'team'`）；不跑 027 就切独立 `user_id != team_id` 时，多写手写个人规则会 fail-closed 拒写（绝不静默混进团队层），`save_my_style` 会报权限拒（42501）。规定页的停用 / 恢复（12-10）和「最近改过的」里的撤销（12-11）调的是这里升级后的 10 / 8 参函数，没跑 027 时点了说「这个链接现在不能改规则」（`docs/deskcore.md` §3.50 / §3.51） |
| `028_batch_commit_helpers.sql` | 存稿小批写入辅助 RPC（2026-12-14，Card I）：新函数 `deskcore_consume_angles(_project_id, _user_id, _items)` 与 `deskcore_supersede_snapshots(_project_id, _pairs)`，将多篇存稿时的角度台账销账与查重底稿转正各合并为 1 趟批量 RPC（配合应用层批量 `items` / `versions` 插入，10 篇三段 DB 往返从 `61` 趟降至 `5` 趟），逐篇返回结构化回执。保留本人角度优先、`FOR UPDATE SKIP LOCKED` 并发防双销、同 `version_id` 超时重试幂等，不触碰锁内查重函数与 `023` 配置。`SECURITY INVOKER`，只授 `service_role`，开头 `SET LOCAL lock_timeout = '3s'`，幂等；`000_baseline.sql` 携带逐字节相同函数块（`tests/test_baseline_parity.py`），`tests/sql_parity_check.py` 在隔离 PostgreSQL 16 上与 Python 逐项比对。**生产库 12-15 已整份执行（TV DECISIONS D-224 第 1 条，见 runbook §1.24）** | **完全可降级，先于或后于部署都行**：生产库尚未跑 `028` 时，`store.consume_angles` 与 `store.supersede_snapshots` 经 `store.rpc_missing` 自动回退纯 PostgREST / 逐篇路径（中途失败亦仅对未完成条目回退，绝不重放已成功条目），业务结论与台账状态 100% 一致，只是多篇批量存稿多几次数据库往返。`doctor` 用空数组只读探测两个 RPC |
| `029_knowledge.sql` | 行业知识库（2026-12-18，D-238，docs/deskcore.md §3.60）：新表 `knowledge_packs`（`pack` 主键 + 代号 CHECK、`title` 1～20 字、`facets` jsonb 数组）和 `knowledge_entries`（`pack` → `knowledge_packs(pack)` ON DELETE CASCADE、`entry_key` CHECK、`status` 三种、`kind` 九种、`title` 1～40 字、`body` jsonb 对象、`sha`、`revision` ≥ 1、`reviewed_at` / `retired_at`；`UNIQUE (pack, entry_key)`；`status='reviewed'` 的部分索引）；两张表都有 `created_by` / `updated_by`（≤ 20 字，运营面板上改要填名字）；第三张 `knowledge_revisions`（每改一次一行：`revision` ≥ 1、`action` save / status / import、`status`、`kind`、`title`、`body`、`by_name` ≤ 20 字；随包级联删；按条目、版本倒序一条索引）。只授 `service_role` 四种权限，`anon` / `authenticated` 全收回，开 RLS 不建 policy；`BEGIN` / `COMMIT` 包着、幂等；`000_baseline.sql` 带同一段。`tests/sql_parity_check.py` 抽查三张表并钉住 CHECK / 唯一 / 级联 / 授权（20 种写法）。**本地 PostgreSQL 16 已重放两遍；生产库 12-18 已执行（`docs/deskcore-runbook.md` §1.25）** | **完全可降级，先于或后于部署都行**：没跑时开关 `DESKCORE_KNOWLEDGE` 开着也只是三个出口都没有（`domain_knowledge` 工具回 `status=unavailable`，评论、简报照常），`knowledge-*` 命令说「先在 SQL Editor 跑 migrations/029_knowledge.sql」 |
| `030_knowledge_drafts.sql` | 自动起草知识包的单子（2026-12-18，D-238 续，docs/deskcore.md §3.61）：新表 `knowledge_draft_jobs`（`pack` → `knowledge_packs(pack)` ON DELETE CASCADE、`status` pending / running / done / failed、`scope` 1～200 字、`seeds` jsonb 数组、`want` 1～40、`material` jsonb 对象（面板采的小红书摘要）和 `material_notes`、`requested_by` 1～20 字、认领 / 心跳 / 做完的时刻、`attempts`、`result` jsonb 对象、`error_class` ≤ 40 字）；部分唯一索引 `knowledge_draft_jobs_one_open`（一个包同时最多一单在排队或起草）+ 排队、按包看两条索引；只授 `service_role`，开 RLS 不建 policy；幂等；要先有 `029` | 运营面板「自动起草」说表还没建（503），看条目、手动改条目照常；三省六部的起草线程读不到表就空转。**生产库 2026-12-18 跑过了**（TV D-239） |
| `031_dedup_exclude_versions.sql` | 改稿查重时点名排除旧版那几行、在库里比（2026-12-22，docs/deskcore.md §3.63）：新函数 `deskcore_check_drafts_excluding(_project_id, _rows, _contain_min_sample)`，每篇带 `exclude_ids`（指纹行的 id），四字串和标题语义两路去掉那几行再比，每篇只回一行。算法照 `019` 的 `deskcore_check_drafts`（差在哪三处见文件头，`tests/test_dedup_exclude_versions.py` 守着不漂），`deskcore_check_drafts` / `deskcore_commit_fingerprints` 一个字没动。`SECURITY INVOKER`、只读、函数头自带 `enable_seqscan = off`，只授 `service_role`，幂等；`000_baseline.sql` 带逐字节相同的一块。`tests/sql_parity_check.py` 在 PostgreSQL 16 上与原来那条路逐篇比过。**生产库 2026-12-23 跑过了**（TV D-280） | **完全可降级，先于或后于部署都行**：没跑时改稿查重照旧把整个项目的历史指纹拉回来比，结果一样，只是历史多的项目慢几秒；新稿查重、存档不受影响。`doctor` 用空数组只读探测 |
| `032_flow_signals.sql` | 首页工作流图要的数（2026-12-22，TV D-274，docs/deskcore.md §3.65）：新函数 `flow_signals(_part)`（`'desk'` 写作台自己的十二段、`'tv'` truth_vault 那边的十段，别的词回 `{}`）。一段一个 `BEGIN … EXCEPTION`：缺表、缺列、没权限只有那一段回 `{"err": 五位码}`，别的段照常。另一个 `flow_snapshot()` 是 `SECURITY DEFINER`（`service_role` 读不到 `workbench`），只回最近一份快照的日期、时刻、耗时。两个都只读、`search_path` 是空的、只授 `service_role`；不建表、不建索引、不锁表；幂等；`000_baseline.sql` 带逐字节相同的一块。`tests/sql_parity_check.py` 在 PostgreSQL 16 上造数逐段核对，并试了缺表、缺列、没权限。**生产库 2026-12-23 跑过了**（TV D-274） | **完全可降级，先于或后于部署都行**：没跑时 `GET /ops/flow` 回 503 `not_ready`，首页的工作流图写「看不到」，写手用的功能一样不少。**要用 `postgres` 跑**：换个角色建，快照那段会一直回 `42501`。`doctor` 用一个不认得的词只读探测 |
| `033_flow_signals_counting.sql` | 首页工作流图五处数法（2026-12-30，TV D-304，docs/deskcore.md §3.65）：重建 `flow_signals(_part)`，签名和键都不变。`embed` 只看有标题的稿；`links.last_diff` 改成「改稿对比做齐到几点」；`knowledge.last_done` 把花到上限但写出过草稿的单子算跑成过，`oldest_wait` 在前一单还在做时是空的；`intake.boost_unread` 不数「建议投流」（TV D-292）。投流怎么认、发给写作台的卡、借卡那段都没动。只读、只授 `service_role`，幂等；`000_baseline.sql` 带逐字节相同的一块；`tests/sql_parity_check.py` 在 PostgreSQL 16 上造数核过，该报的照报。**生产库 12-30 05:18 UTC 跑过了** | **完全可降级，先于或后于部署都行**：没跑时照旧按 032 数，首页那几格会误报，写手用的功能不受影响。要先有 `032`，用 `postgres` 跑。退回：把 `032` 整份再跑一遍 |

> ⚠️ **`008` 治的是"这一列存在了几个月却从来没有代码用过它"。**
>
> `draft_fingerprints.embedding_model` 从 `001` 起就在，它的 `COMMENT` 写着"换
> embedding 供应商时唯一的救命稻草"。2026-08-26 真换模型时才发现：**四路查重
> 里没有任何一路读过它**，SQL 侧和 Python 侧都是拿 `title_embedding IS NOT NULL`
> 当"可比"。
>
> 为什么维度守卫救不了：`text-embedding-004` 和 `gemini-embedding-001` 都能出
> 768 维，写库不报错、长度校验也过。但两套向量空间毫不相干。
>
> `008` 只改函数体（`CREATE OR REPLACE`，签名和返回列一个字没动），所以**跑没跑过
> 从调用侧完全看不出来**——`doctor` 因此把它报成 `unprobeable` 并交出查函数体的
> SQL，而不是蒙一个 applied。
>
> 存量的老模型向量从此不参与比对，`semantic_degraded` 会如实报 `true`。用
> `python -m deskcore.cli reembed --project <id>` 拿当前模型重算即可。
> **"少比并说出来"好过"混着比不说话"。**

> ⚠️ **`006` 与上面五个不是一类，别把"不跑也不会坏"套到它头上。**
>
> `db.update_item_status` **无条件**写这三列（`source` 做成了必填关键字参数，
> 理由见该函数的 docstring）。缺列时 PostgREST 直接报
> `column "decision_source" ... does not exist`，于是现有工作台的**「通过 / 打回」
> 按钮、硬规则自动标记、查重重生耗尽的自动标记全部报错**。
>
> 刻意**不做**"去掉三列重试一次"的降级：那等于让机器判定继续伪装成人工反馈
> 去污染 TV 的评估模型，正是 COR-004 要治的那件事。只把报错翻译成人话
> （`db.py` 里那段 `except`），告诉人该跑哪个迁移。
>
> **所以升级顺序上，`006` 应该排在最前面**——它是唯一一个"代码已经发了、迁移
> 没跑就当场坏"的。

> ⚠️ **`007` 和 `006` 一样是硬失败，不是降级。** 缺了它，凡是读写 `001` 那四张表的工具
> 全挂在 `42501`：`open_project`（调校笔记）、`draw_angles`（发牌台账）、
> `check_drafts` / `commit_drafts`（成稿指纹）、`my_style` / `save_my_style`、`record_edit`。
> `get_protocol` 不碰库，`create_project` 只碰 `projects`，另有一批只碰 `memories` / `items` 的
> （`record_rule` / `my_rules` / `set_rule_state` / `label_example` / `export_drafts` /
> `borrow_lessons`）同样不受影响。
>
> **`list_projects` 更坏一点**：指纹计数的 `42501` 被 `store.fingerprint_counts` 与 core 里的
> 逐项目兜底**两层**吞掉，于是它返回一份看起来正常、`fingerprint_count` 全是 0 的清单——
> 而 `/health` 仍然全绿（它探的是连得上、不是访问得了）。
>
> 任何跑过 `001` 的库都要补，排在 `006` 之后即可（它只发 `GRANT`，不依赖其它迁移的顺序）。

> ⚠️ **换签名必须自己 `DROP`，`CREATE OR REPLACE` 兜不住。** 这条值得单独记，
> 因为它的失效方式是无声的（PG 16.13 实测）：
>
> | 改了什么 | `CREATE OR REPLACE` 的反应 |
> |---|---|
> | 返回类型 | 报 `cannot change return type of existing function` |
> | **参数表** | **一句话都不说，安静地新建一个重载** |
>
> 第二行就是 2026-09-16 那个洞的成因：基线把 `deskcore_check_drafts` 从 2 参换成
> 3 参，只写 `CREATE OR REPLACE`，于是任何一个用旧基线起过、又没跑到 `005` 的库
> 重跑基线之后，库里同时有两个重载，两参调用当场
> `function autowriter.deskcore_check_drafts(uuid, jsonb) is not unique`。
> 现在基线在两处 `CREATE` 前面各自带了一句 `DROP FUNCTION IF EXISTS`（全新库上是
> 干净 no-op），`tests/sql_parity_check.py` 的「基线落在历史签名之上」那条守着它。
>
> ⚠️ `005` 里两个函数的建法**不一样**，别按一种记：
> `deskcore_check_drafts` 是 **DROP（两个签名都删）+ 裸 `CREATE`**——返回列变了，
> 光靠 `REPLACE` 会报 `cannot change return type`；`deskcore_commit_fingerprints`
> 是 **DROP 掉 4 参旧版**（留着会变同名重载，调用时报 ambiguous）
> **+ `CREATE OR REPLACE` 建 6 参版**——这一半必须是 `OR REPLACE`，因为基线里已经有
> 6 参那版了，裸 `CREATE` 会报 `already exists`
> （就是上面那条「harness 上线当天抓到的第二个真问题」）。
> **必须先跑 `004`**（它建的 `deskcore_fingerprint_counts` 本文件不动）。
>
> **存量指纹不用重算。** 新估计式只用已经存下来的两个 sketch。`ngram_hashes`
> 的 cap 同时从 200 提到 400，新旧混着比是正确的（`t = min(两边最大值)`，精度
> 退回旧的那一边，与今天持平）。想让老行也升到新分辨率就重跑一次
> `backfill`——**可选**，不跑不会坏。

**`002`–`005` 的共同点：都设计成"不跑也不会坏"** —— 应用侧检测到 RPC 不存在会
降级**并留痕**，而不是硬失败。这是刻意的：未迁移的库上硬失败会让整条功能停掉，比
降级更糟。但降级都是**有代价**的，别把"不会坏"读成"可以不跑"。

**三个不在这个共同点里的，各是各的坏法**：`001` 建的是表，不跑等于 deskcore 整个不可用；
`006` / `007` 是硬失败，缺了当场报错（见上面那两段）；`008` 最坏——它不跑**不报错也不留痕**，
标题语义那一路混着别的模型的向量算，而 `semantic_degraded` 照报 `false`。

加新迁移时先问一句它属于**硬失败 / 可降级 / 静默错答**哪一类，然后把答案写进上面那张表——
`deskcore.cli doctor` 的 `impact` 字段就是照着这张表写的，而 `tests/test_migration_doctor.py`
有两条守卫：`test_every_migration_is_listed_in_the_deployment_docs` 断言**每个增量 `.sql` 的
文件名都在这三份部署文档里各出现过**（本文件 + `docs/deskcore.md` + `docs/deskcore-runbook.md`；
`000_baseline.sql` 不在此列），`test_doctor_probes_every_incremental_migration` 断言
`core.migration_state` 里每个增量迁移都有一条探测。
两条都只保证"提到了 / 探到了"——**写进表格哪一格、`impact` 写得对不对，仍然要人自己看。
漏写不会静默通过，写错会。**
