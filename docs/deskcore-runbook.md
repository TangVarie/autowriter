# deskcore 上线手册 · 对接 · 待办

> **2026-12-07「撰稿人」一格**（`docs/deskcore.md` §3.49；12-08 起表里没有这一列会自动建）：导出到飞书时，每一行顺带在「撰稿人」一列写调用者钥匙在 `DESKCORE_KEYS` 里的备注名（`name`），看得出这一行是谁导出的。表里没有这一列的，导出时写作台照缺的稿件 ID 列自动建一列**文本**列再写，回话里说一句这一列已经建好（留着不用删）。**负责人要做的**：核一遍 `DESKCORE_KEYS` 里每一行的 `name` 是团队里对这位写手的叫法。不用先在表里加这一列（六个稿件 ID 列是手工建的表，第一次导出也要建这一列：表开了高级权限的，应用要有「可管理」；12-07 能导、12-08 起说「没有这张表的编辑权限」的多半是这个原因）；已经手工加了的要是**多行文本**列（人员列、单选列写作台不写也不改），正文列不能叫这个名字。不加迁移、不加环境变量。钥匙没有备注名时不建这一列，行照建，这一格不写，导出的回话里说一句这几行的「撰稿人」没填。这一版之前导出过的行补不回去。这一列建好之后在表里的视图都可能看得到：品牌看得到的视图要检查一下把它藏起来（新建的列在已有视图里显不显示以飞书为准，第一次导出之后去看一眼）。名字也会跟着进 truth-vault：TV 夜跑把这一列当成没声明的列，值收进 `notes.raw_extra._undeclared`，行照常入库；TV 那边声明这一列之前，这些项目每次夜跑的「新增未声明列」警告里都会有「撰稿人」（原来没有这条警告的项目会多出一条），是预料之中的，不影响同步（TV 的待办，见 §3.49）。列名 12-08 定为「撰稿人」：写作台只认这一个名字，要换叫法先告诉工程改了（之后的导出会另建一列新名字的，旧的那一列留着）。

> **2026-12-02 封面文案一格**（`docs/deskcore.md` §3.48）：写手说的「封面字 / 封面大字报」，每篇稿子可选的一格 `cover_text`。**负责人什么都不用配**：不加迁移、不加环境变量，不带它的稿子交付稿、页面、导出都和原来一字不差。飞书目标表里可以加一列**文本**列，列名就叫「封面文案」（可选，不能是正文列）：有就把封面文案写进去；没有就不写，行照建，导出的回话里说一句这几篇的封面文案没写进飞书。写作台不会替你建这一列；加这一列之前导出过的那几版补不回去。

> **2026-11-14 审查修复**：调校笔记的写回改成按任务版本比较，完整笔记和精修销账在同一个事务里；旧笔记读不到时不发空历史的学习任务。负责人在 SQL Editor 跑一次 `migrations/021_style_distillation_cas.sql`，先于或后于部署都行（没跑时照 021 之前的写法保存，服务日志里响一次警告），写手不用做什么。同一分支里的「硬约束拿不准」改动已撤回。细节见 [审查修复说明](audit-fixes-2026-11-14.md)。11-14 写这段时 021 还没进生产库；**2026-11-23 只读核过已经在了**（函数 `deskcore_save_style_cas` 和触发器 `deskcore_user_calib_updated_at` 都在，哪天跑的没记下），见 §1.17。

> **现在线上是什么样，看 [HANDOFF.md](../HANDOFF.md)；整个系统怎么转，看 truth-vault 的 [系统总览](https://github.com/TangVarie/truth-vault/blob/main/docs/system-overview.md)；待办只看 truth-vault 的 `OPEN-ITEMS.md`。** 这份手册从 2026-08 一路记下来，§0、§1 的快照和 §4 的待办是历史；日常用得上的是 §1.x 每个迁移怎么跑怎么核、§2 上线步骤、§5 踩过的坑、§6 在本仓迭代要知道的。
>
> **2026-10-15当前交接见 [HANDOFF.md](../HANDOFF.md)**：PR96已部署、现场隔离词已配置，评论仍关闭；借卡真实客户端截止与角度漏账仍待验。下面08-26快照及更早“未配/未迁移”字样是历史，不可替代当前核验。

> **这份文档的定位**：`docs/deskcore.md` 讲的是**为什么这么设计**，这份讲的是
> **现在到底是什么状态、还差什么、你下一步做什么**。以后主要在本仓迭代，从这里开始读。
>
> 快照时间：**2026-08-26**。所有数字都是当天从生产库（`kduysqedr`）和线上服务实测的，
> 不是照文档抄的。**改动之后请回来更新这些数字**，否则它就变成下一份"写着已经有了、
> 实际没有"的文档——本仓在这上面栽过好几次，登记在 §5。

---

## 0. 一句话现状

**整条链路已经跑通并验证过**：八个迁移全部落库（08-26 当时一共八个；现在到 `028`：2026-11-04 只读核过生产库 `001`–`018` 都在，2026-11-23 只读核过 `019`–`023` 也都在，2026-12-08 只读核过 `024`、`025`，`026` 12-08 合并（aw#200）后在生产跑了、当天只读核过，`027` 12-09、`028` 12-15（TV DECISIONS D-224 第 1 条）也已在生产执行，见 §1.15–§1.24；以 `doctor` 为准）、服务在 Railway 上线、指纹库
回填完 **3,678 行 / 44 个项目**、四路查重信号全部到齐。剩下的只有一件是**你要做**
的——把 deskcore 挂到客户端（见 §2 第 3 步），不挂上去这一整套没人用。

离线自测：全套 pytest（条数以实跑为准，别在文档里钉死——前几次提交都在 commit message 里报了新数却没回来改这里）+ selftest + 真 PostgreSQL 上的迁移叠加与 SQL/Python
逐例比对，全绿。线上实测：`/health` 全绿、工具清单与 `tools.py` 的 `TOOLS` 对得上
（**个数同样别在文档里钉死**，打一下 `/health` 就知道）、`semantic_degraded`
为 `false`；四路查重信号**各自都当过一次判定信号**（`opening` / `title` /
`ngram` / `contain` 各有一个专属探针，见 §1.5）。

> ⚠️ **这一段的历史值得留着看**，它是本仓那条老毛病的活标本：
>
> - 2026-08-23 版写的是"schema 也上了生产"。**那是错的**——08-26 实测时只有
>   `001`，另外五个一个都没跑。修这条的同时补了 `deskcore.cli doctor`。
> - 补齐六个之后服务仍然除 `list_projects` 外全挂在 `42501`：`001` 建的四张表
>   **一行 `GRANT` 都没有**，而 `/health` 照样全绿。→ `007`（见 §1.3）
> - `007` 之后查重能跑了，但最贵的那一路是**哑的**：换掉下线的
>   `text-embedding-004` 时才发现 `embedding_model` 这一列存在了几个月、
>   **从来没有任何代码读过它**。→ `008`（见 §1.4）
> - 换模型的修复本身又带出两个：回填时**一条空标题让整批 embedding 作废**
>   （靠前一步刚补的日志才抓住）；修那条又把 `check_drafts` 的下推路径
>   **打崩成 500**（判据只问下标越没越界、不问那一位有没有东西）。
>
> **五次都是同一个形态：写着已经有了，实际没有，而且不报错。**
> 没有一次是读代码读出来的——全靠真打一次。最后两个尤其说明问题：一个是被
> 前一个的修复抓住的，另一个是被**验证部署的探针**抓住的。
> `/health` 全绿在这五次里**一次都没帮上忙**。

---

## 1. 实测状态快照（2026-08-26）

### 1.1 TV 侧（truth-vault）——在跑，且是自动的

| 部件 | 实测结果 |
|---|---|
| `daily-sync` cron | 190+ 次 run，连续全绿；cron 写的是 02:17 UTC，但 GitHub 定时实际 **08:04–09:00 UTC 起跑**（北京 16–17 点），跑 45–55 分钟（2026-10-01 ~ 10-08 八次实测）——写作台回程 cron 要排在它后面 |
| librarian 服务 | `https://truth-vault-production.up.railway.app/health` → `{"ok":true,"service":"flywheel-librarian"}` |
| worker 服务 | `https://tv-worker-production.up.railway.app/health` → `ok`，`auth.ok=true`、`mode=X-Worker-Key` |
| 数据 | `truth_vault.notes` 4,223 · 经验卡标注 347 · 馆员缓存 5 · `prepublish_evaluations` 598（全 human） |

TV 每天自己干的事：飞书 → `truth_vault.notes` → LLM 标 essence → 策展成经验卡 → 进书架；
同时把本仓的人工审稿决定倒灌回 `prepublish_evaluations` 存档。**这条线不需要本仓管。**

### 1.2 本仓（autowriter）——全部到位，只差挂到客户端

| 部件 | 实测结果 |
|---|---|
| `deskcore/` 代码 | 齐。`selftest` → **PASS**；`pytest tests/` → **全绿**（条数每次提交都在涨，以实跑为准）；`tests/sql_parity_check.py` 在真 PostgreSQL 上 → 基线 + `migrations/` 下全部迁移叠起来、重跑幂等、SQL 与 Python 逐例一致，**全绿** |
| **schema** | ✅ 迁移 `001`–`023` **都已跑进生产**（`001`–`018` 2026-11-04 只读核对，`019`–`023` 2026-11-23 只读核对；08-26 那时是八个，见 §1.3 / §1.4）。`019_dedup_gin_first`（查重提速）负责人 11-12 跑的（W-21），两个函数体里两个记号都在，见 §1.15；`020_tv_link_gate`（回流闸的四列）负责人 11-13 跑的，四列都在，3,830 行对照行行有结论（判于 11-13～11-22），见 §1.16；`021_style_distillation_cas`（调校笔记按版本写回）函数 `deskcore_save_style_cas` 和触发器都在，哪天跑的没记下，见 §1.17；`022_lesson_exposure`（查重底稿上记这一场看到了哪几张经验卡）这一列在，11-16～11-23 有 176 条底稿带着它，见 §1.18；`023_dedup_no_seqscan`（查重的两个函数不许走全表顺序扫描，**不跑就会超时、写手交付不了**）11-23 负责人让工程直接跑了、已核，见 §1.19。`025_rule_edits`（规则改动留痕表和改档位 / 撤销两个函数）12-08 合并后在生产跑了、当天只读核过，见 §1.21。`026_strategy_current`（写作台读 TV 的策略当前版，只回摘要）12-08 合并（aw#200）后由工程在生产跑了（owner 12-08「SQL你去跑」）、当天只读核过，它前面要的 TV `strategy_v1` 12-08 已在生产跑过、核过，见 §1.22。`024_project_context`（项目背景卡，可降级）12-08 合并前在生产跑了、当天只读核过，见 §1.20。以后再加的迁移照旧以 `doctor` 为准 |
| **跑的是哪一份代码** | 打 `/health` 看 `build`：`commit`（12 位）和 `protocol_version`。**不需要 key。**<br>2026-09-20 加的，起因是同一天卡了两次：早上把「Railway 还没重新部署」当事实写进记录（其实没核实、它早就上线了），下午 Railway 一次部署真失败、服务停在 6 小时前的版本，而**从外面看不出来**（`/health` 不带版本、`/tools` 要 key）。<br>· `commit` 与 `main` 上的 SHA 不一致 → 部署没跟上，去 Railway 看那次 build 的日志。2026-12-02 起只动 `docs/`、`tests/` 这类路径的合并不部署（§6.6），要对的是最后一次动到别的路径的合并。<br>· `protocol_version` 与 `skills/bywood-writing-desk/SKILL.md` 末尾那行不一致 → 运营手里那份 skill 该重新导入了。<br>· 显示 `unknown` → 只是这个诊断字段没取到值，**不代表服务不健康**（它刻意不参与 `ok`）。 |
| **写手的 skill 是不是最新版** | `curl -H "X-Deskcore-Key: <你的 key>" https://autowriter-production.up.railway.app/skill-versions`（**要 key**，不放 `/health`：那里不鉴权，按 `app.py` 的规矩不许放业务数据）。`writers_24h` 是 24 小时内报上来的版本里最新 / 旧版 / 没报各几个——按「身份 × 版本」数，一个团队共用一个身份时读作「这 24 小时里有几种版本在用」，不是人数；`outdated_versions` 是旧版各是哪一版；只有计数，没有是谁。<br>2026-10-16 加的服务端探针（`deskcore/skillcheck.py`）：`open_project` / `comments_for` 带 `skill_version`、`get_protocol` 带 `local_version`。**2026-10-30 发布收尾起，提醒只看这一次调用报上来的版本**：最新不提醒；旧版（含认不出的值）在返回值里带 `skill_update`，`message` 末尾两行是升级入口（仓库里 skill 的地址 + `更新技能/bywood-writing-desk`），模型照抄给写手；没报（或报「无」这类占位）只记一笔计数、不提醒。其它工具不再捎提醒。不拦写稿。<br>原来按身份记版本、没报就沿用 12 小时内的记录或提醒「没核到版本」、其它工具 30 分钟抽查一次——一个团队共用一个身份时，一个人的旧 skill 让所有人收到提醒，重启后每场开头又报一句「没核到」，所以撤了。计数在进程内存里，重启清零。要找还在用旧版的人：看 `outdated_versions` 有没有值，在群里让大家各自看一眼 skill 里那一行。<br>**2026-11-11 起不带 key、重启之后也查得到**：每次存档那一行指标带 `meta.skill_versions`（就是这份计数），`open_project` / `comments_for` 的调用记录带 `meta.skill`（这一次报上来的是最新 / 旧版 / 没报），只读 SQL 见 `docs/deskcore.md` §3.8 末尾。 |
| **每个工具调了几次、多久、怎么收场** | 只读 SQL 查 `autowriter.batch_metrics` 里 `meta->>'mode' = 'tool_call'` 的行（2026-11-11 起每次工具调用一行，只有数；查询在 `docs/deskcore.md` §3.8 末尾）。评论那一路判了几条、哪一样检查打回了几条也在这里（W-51 不用再翻网关日志）。写不进去不影响任何调用，只在服务日志里留一行 `工具调用留痕: 没写进库`（5 分钟最多一行）；要停就设 `DESKCORE_TOOL_CALL_LOG=0`。 |
| **排好版的页面发不发得出链接** | `curl -s <服务地址>/health | jq .view_page`（**不需要 key**）：`{"enabled": true}` 就是发得出；发不出时 `reason` 是固定的几个词之一 —— `switched_off`（设了 `DESKCORE_VIEW_PAGE=0`）、`no_secret`（没有 service_role，服务本来也起不来）、`secret_too_short`（`DESKCORE_VIEW_SECRET` 配了但不到 16 个字符）、`bad_public_url`（`DESKCORE_PUBLIC_URL` 不是 `https://主机`）、`no_public_url`（没配地址、平台没给公网域名、这次请求又不是 https：从内网打 `/health` 会看到它，写手走 https 的调用照样发得出）。不用配任何东西就能用，见 `docs/deskcore.md` §3.29。每次存档发没发在 `batch_metrics` 那一行的 `meta.view.issued`（只有发没发、几个 batch、batch id 前 8 位；**链接和令牌不进库、不进日志**）。写手说链接打不开：过了 14 天、链接没贴全、或者轮换过 service_role / 换过 `DESKCORE_VIEW_SECRET`。没贴全的，对话里原来那一行还在，重新复制；过期 / 作废了的，**同样的稿子再存一次拿不到新链接**（会被判成和它自己重复、不存），写作台也没有给旧稿子补发链接的工具 —— 让她在写作台里改其中任意一篇（改稿重存的回包里带新的链接，看的是那一篇所在的那一批；一天半以内的改稿还带上同一次交付的另外几组），或者等下一次存新稿。出错页上写的也是这两条。同一次交付分几组存的（一次最多 10 篇），后一组的链接带上前面几组（同一个项目、前后相隔不到 30 分钟的写作台 batch，最多 4 个）；`meta.view.batches` 是这个链接带了几个。要停：`DESKCORE_VIEW_PAGE=0`，发出去的链接也一并打不开；要让发出去的链接全部作废而功能照开：换一个 `DESKCORE_VIEW_SECRET`。⚠️ 拿到链接的人不用钥匙就能看那一批稿子；平台自己的边缘日志会记带令牌的路径，这一层管不到 |
| **服务部署** | ✅ Railway，`https://autowriter-production.up.railway.app`。`/health` 全绿、工具清单与 `tools.py` 的 `TOOLS` 一致（陆续加过 `my_rules` / `set_rule_state` / `reembed_my_rules`（2026-08-28）与 `get_protocol`（2026-09-10）——**个数以 `/health` 为准，不在这里钉死**）、`DESKCORE_ALLOW_ANONYMOUS` **未设**（`anonymous_allowed: false`） |
| **四路查重信号** | ✅ 全部到齐——`check_drafts` 实测 `semantic_degraded: false`（2026-08-26 换 `gemini-embedding-001` + 换 key 之后） |
| `draft_fingerprints` | ✅ **3,678 行 / 44 个项目**（2026-08-26 回填，见 §1.5）。当前模型 3,671 / 来路不明 0 / 别的模型 0 / 维度 min=max=768 / 重复 `version_id` 0 |
| `angle_ledger` / `user_calibration_notes` / `style_edits` | **全 0** ← 没人用过 |
| `memories` | 303 条 |
| ⚠️ `memories.severity` | **303 条全是 `soft`，`hard` = 0** |
| `items` | 4,574 条 / 61 个项目 / 6 个 owner |
| `versions` | 5,532 行（跑 `003` 前后一致——重编号只改号，不增删行） |
| ⚠️ `versions.embedding` | **非空 0 条** |
| `(item_id, version_num)` 重复 | **0**（`003` 之前是 339 对） |
| 最后一次真实使用 | 2026-08-19（item / batch / memory 的最新 `created_at` 都停在这天） |

### 1.3 迁移落库记录（2026-08-26）

跑之前实测只有 `001`。按 `006 → 002 → 003 → 004 → 005` 补齐，每跑一个验一个；
`007` 是**服务真跑起来之后**才被逼出来的第七个，见表下那段：

| 迁移 | 结果 | 怎么验的 |
|---|---|---|
| `006_item_decision_provenance` | ✅ | 三列 + CHECK + 部分索引都在；用**与 `db.update_item_status` 完全相同的 SET 子句**、`where` 匹配 0 行跑了一次 UPDATE，不再报缺列 |
| `002_calibration_cas` | ✅ | `SECURITY INVOKER`、`search_path` 固定、`anon` 已 REVOKE、`authenticated`+`service_role` 已 GRANT；witness 不匹配返 0 行 |
| `003_versions_unique_num` | ✅ | 见下 |
| `004_deskcore_check_pushdown` | ✅ | 两个 RPC 都在 |
| `005_deskcore_containment` | ✅ | `check_drafts` 只剩 **3 参**那版、`commit_fingerprints` 只剩 **6 参**那版（**没有重载残留**，留着旧签名调用时会报 ambiguous）；拿一条真数据跑通四路比对，10 列都回来了 |
| `007_deskcore_table_grants` | ✅ | 四张表对 `service_role` 的 `SELECT/INSERT/UPDATE/DELETE` 都在；更值钱的是反过来问的那条——`autowriter` 下**没有一张表**缺 `service_role` 权限 |

**`007` 是服务打通之后才发现的**，值得单独记，因为它的失败形态骗过了前面每一道检查：

- 症状：`doctor` 全绿、`/health` 全绿、六个迁移全部核验过，而 deskcore 除
  `list_projects` 外**每个工具**都回 `42501 permission denied for table
  draft_fingerprints`。
- 根因：`001` 建了四张表，却只给两个**函数**发了 `EXECUTE`，表本身一行 `GRANT`
  都没有。`service_role` **绕过 RLS，但不绕过表级 `GRANT`**——两套独立机制。它在
  `public` 下看着无所不能，靠的是 Supabase 给 `public` 配的 default privileges；
  `autowriter` 是本仓自建 schema，**没有**这份默认授权。
- 同一次排查还翻出 `calibration_note_audit` 也不在基线的授权名单里——而
  `db.log_calibration_audit` 的写入是 `except: pass`，表现是调教笔记的审计流水
  **静默地一条都不留**。
  > ⚠️ 我当时判断"现存库带着历史 `GRANT`，所以只补基线就行"。**那是从一个库
  > 推出来的结论，错了**（codex 在 aw#65 上指出）：任何在 Supabase 授权口径变更
  > **之后**用旧版基线开出来的库都缺这份授权，而它们升级走的是增量、不重跑基线。
  > 现在 `000_baseline.sql` 和 `007` 两边都补了。
  >
  > 顺带按 `user_logins` 的先例收成 append-only（`authenticated` 只给
  > `SELECT + INSERT`）——能被改写或删除的流水，回答不了"这条观察为什么变了"。
- 补了两道守卫，免得靠人肉 `curl` 才发现下一个：`tests/sql_parity_check.py` 断言
  **`autowriter` 下每一张表都必须对 `service_role` 有 `SELECT/INSERT/UPDATE/DELETE`**
  （断不变量而不是名单）；`doctor` 把 `42501` 单独报成 `denied` 而不是混进
  `error`，并直接指向 `migrations/007`，而且**四个权限一个个探**——"读得到"
  证明不了"写得进"，只探 `SELECT` 的话一个部分授权的库会报全绿。

### 1.4 `008_embedding_model_isolation` —— 换模型逼出来的第八个

换掉下线的 `text-embedding-004` 之后才发现的，形态和 `007` 是同一类：
**一样东西写着已经有了，实际从来没生效过。**

`draft_fingerprints.embedding_model` 从 `001` 起就在，它的 `COMMENT` 写着是"换
embedding 供应商时唯一的救命稻草"——而**四路查重里没有任何一路读过它**，SQL 侧和
Python 侧都是拿 `title_embedding IS NOT NULL` 当"可比"。

为什么没被任何检查拦住：`text-embedding-004` 和 `gemini-embedding-001` 都能出
768 维，维度守卫过、写库不报错。但两套向量空间毫不相干，跨模型的余弦是噪声，
而且**双向出错**——真重复的算出来很低（放行），无关的算出来很高（误杀）。
最坏的一层是 `semantic_degraded` 报 `false`：这一路不但失灵，还在报告里说自己
跑过了。

改了四处：`008` 给 SQL 侧加按模型过滤（`CREATE OR REPLACE`，签名不变）；Python
兜底路径同一口径；`backfill` 不再把来路不明的 `versions.embedding` 贴上当前模型
的标签（那张表没有模型标记，来路无法证明）；`reembed` 从只补 `NULL` 扩到也能重算
**换模型作废**和**来路不明**的行——否则老行既进不了比对、又永远不会被重算，
卡在一个没有出口的状态里。

> ⚠️ **写 `008` 的当时生产库不受影响**：`draft_fingerprints` 还是 **0 行**、
> `versions.embedding` 非空 **0 条**，没有任何存量向量可污染。**同日晚些时候
> 回填了 3,678 行**（§1.5），全部是 `gemini-embedding-001` 现算的、来路不明 0 条
> ——这套隔离是**在库里还空着的时候**装好的，正好赶在第一批向量写进去之前。
> 下一次换模型时它才真正开始干活。

**落库记录（2026-08-26，记为 `aw_008_embedding_model_isolation`）**——`008` 是
`CREATE OR REPLACE`，签名与返回列一个字都没动，所以**跑没跑过从调用侧完全看不出来**，
验证只能查函数体：

| 验什么 | 结果 |
|---|---|
| 函数体里真有那句过滤（**剥掉注释再查**） | ✅ `(_model IS NULL OR f.embedding_model = _model)` |
| 用的不是 `IS NOT DISTINCT FROM` | ✅ 代码里没有 |
| 会从 `_rows` 里读模型名 | ✅ `_model := NULLIF(r->>'embedding_model', '')` |
| 签名没变、无重载残留 | ✅ 只有一个 `(uuid,jsonb,integer)` |
| `STABLE` / `search_path` 固定 / 只授 `service_role` | ✅ 三项都对（`anon` / `authenticated` 均 false） |

> ⚠️ **"剥掉注释再查"不是讲究，是踩过的坑。** 第一遍直接 `prosrc LIKE
> '%IS NOT DISTINCT FROM%'` 报了 `true`，吓一跳——其实是**解释"为什么不用这个
> 操作符"的注释**里出现了那句话。本地那条同名断言也在同一处被自己打红过。
> 查函数体的断言一律先 `regexp_replace(ln, '--.*$', '')`。

**还在真 pgvector 上做了一次功能验证**，因为这一块**所有自动化测试都覆盖不到**——
`tests/sql_parity_check.py` 把 pgvector shim 成了 text 域（见该文件头），单元测试
用的是假件。做法：造三条**向量完全相同**、只有 `embedding_model` 不同的历史指纹，
所以余弦都是 `1.0`，**命中谁只可能由模型过滤决定**：

| 送什么模型 | 命中 | `best_sim` |
|---|---|---|
| `gemini-embedding-001` | AAA 本模型 | 1.0000 |
| `text-embedding-004` | BBB 老模型 | 1.0000 |
| `no-such-model-xyz` | **（无命中）** | **0.0000** |
| 不带模型（兼容路径） | AAA 本模型 | 1.0000 |

> ⚠️ **只跑第一行是不够的**，我差点就收工了：三条余弦都是 1.0，"命中本模型的行"
> 也可能只是标题排序碰巧。第 2 行（换模型就换命中）证明它是**按模型选**而不是
> 按标题选；第 3 行（送一个不存在的模型 → 一条都不命中）是决定性的那条。
>
> 整个夹具包在 `BEGIN … ROLLBACK` 里，生产库一行都不留；跑完复查过
> 项目数 61 不变、`draft_fingerprints` 仍是 0 行。**完整的可重跑查询写在
> `migrations/008_embedding_model_isolation.sql` 末尾**——它只存在于这次对话里
> 的话，下一个环境等于没有。


### 1.5 `009_tv_links` —— 让 TV 的笔记认回写作台（2026-09-17）

TV 里 5966 条已发笔记，`source_autowriter_version_id` 全 NULL。原设计（§3.5 步）让运营把
`export_drafts` 导出的六个 lineage 列手抄进飞书表，三周零匹配——到 TV 手里的飞书表
**根本没有那六列**（TV 存的原始列名里连 `_source_autowriter` 开头的键都没有）。

改法：两边在同一个 Supabase 项目里，内容都是写作台产的，**在库里按内容对**。
`009` 建 `tv_project_map`（TV 的 `project_id` ↔ 写作台项目，谁是补录目标）与
`tv_note_links`（每条笔记对到哪一版、怎么对上的），加两个跨 schema 的 `SECURITY DEFINER`
RPC：读 `truth_vault.notes`、把对照写回 TV 的两列（只填 NULL 的行）。

跑法（合并部署之后）：

```bash
python -m deskcore.cli tv-map add --tv-project SPX_phase1   --project 5ca1ab1e-0000-4000-8000-000000000003 --ingest-target
python -m deskcore.cli tv-map add --tv-project TUGE_phase1  --project 5ca1ab1e-0000-4000-8000-000000000004 --ingest-target
python -m deskcore.cli tv-map add --tv-project LNKT_phase1  --project 5ca1ab1e-0000-4000-8000-000000000005 --ingest-target
python -m deskcore.cli tv-map add --tv-project XIWU_phase1  --project 5ca1ab1e-0000-4000-8000-000000000006 --ingest-target
python -m deskcore.cli tv-map add --tv-project ANSHEN_phase1 --project 5ca1ab1e-0000-4000-8000-000000000007 --ingest-target
python -m deskcore.cli tv-map add --tv-project BJS_phase1   --project 5ca1ab1e-0000-4000-8000-000000000008 --ingest-target
# TUGE还有 8 个子项目(TUGE求职 / TUGE D-1..D-7, 08-19 建的)有版本: 各加一行**不带** --ingest-target,
# 它们的版本也参与对照, 但对不上的只补录进上面那个目标项目。id 用 `projects --user <owner>` 查。
python -m deskcore.cli tv-sync --all --dry-run     # 先看数: 对上多少、分不出多少、会补录多少
python -m deskcore.cli tv-sync --all               # 写对照 + 补录指纹, 不碰 TV
python -m deskcore.cli tv-sync --all --write-tv    # 回填 source_autowriter_*(TV 2026-09-18 已确认, 见下)
```

之后每天跑一次 `tv-sync --all --write-tv`。Railway 上另建一个 service（同仓同分支），当时 config-as-code
指到 `deskcore/railway.cron.json`；现在设置只在 Railway 里，那份已删（2026-12-10，S-27，抄本 `docs/railway-service-settings.json`）（cron `0 14 * * *` = 北京 22:00，启动命令就是这条），变量用
Variable Reference 引 deskcore 主服务的三个：`SUPABASE_URL` / `SUPABASE_SERVICE_ROLE_KEY` /
`GOOGLE_API_KEY`（CLI 不读 `SUPABASE_ANON_KEY`，那是 Streamlit app 的）。增量：已对上的笔记只比 TV 正文的指纹，
指纹没变就跳过，变了才核；整篇换了的会挪（§1.13）。`--rematch` 是全部按内容重对。一个 TV 项目抛错（锁没等到、库错）不影响 `--all` 里后面的项目，退出码非零；
补录某一块抛错时前面已对上的对照照样写，没处理到的记 `unmatched` + 原因、明晚重来。
**没有补录目标的 TV 项目**（RIO ×5 这类只判不入库，D-119）：对不上的留 `unmatched`；上次就是同样的
`unmatched`（没版本、没备注）的不再每晚重写一遍（W-10，2026-10-23；RIO 782 行原来每晚只刷一次
`updated_at`），报表里记成「其中 N 条上次就是 unmatched，没重写」。每晚照样重新对一次，写作台后来存了
对得上的版本照样会写。所以 `tv_note_links` 的 `max(updated_at)` 不能当 tv-sync 跑没跑的证据，看下面这一行。

**每晚跑没跑、成没成（2026-12-22 起库里有一行，不用跑迁移）。** 原来只在 cron 日志里，Railway 只留 7 天。现在 `tv-sync --all`
（不带 `--dry-run`）开跑先往 `autowriter.batch_metrics` 记一行 `running`，跑完把同一行改成结局：

```sql
select (created_at at time zone 'Asia/Shanghai')::timestamp(0) as started, meta->>'status' as status, meta->>'elapsed_s' as secs,
       meta->'crashed' as crashed, meta->'warned' as warned, meta->>'error' as error
  from autowriter.batch_metrics where meta->>'mode' = 'tv_sync_run' and meta->>'railway' = 'true'
 order by created_at desc limit 14;
```

- 那晚没有行 = 没跑起来（或者连不上库）；一直是 `running` = 跑到一半被杀了。
- `ok` 全成；`partial` 有项目炸了（`crashed`，带异常类型）或有一步没做成（`warned` 是哪几个项目；两样都空就是最后删过期底稿
  或补标题向量那一步）；`failed` 一个项目都没对成，或者没跑完就抛了（`error`）。细节还在当晚的 cron 日志里。
- `railway = false` 是人在别处手动跑的。只跑一个项目、预演、`--rescore-misses` 不记。

**对不上的帖也有分数（2026-11-11，`docs/deskcore.md` §3.28）**：`unmatched` / `ingested` 行的 `score` 记这篇帖的
四字串有多少在写作台最像的那一稿里（存过档的版本和只查过重的底稿都算），只是读数，判定和补录不变，不用跑迁移。
不到 0.15 是在别处写的，0.30 以上是拿写作台的稿子改的，NULL 是没算过（这次上线之前补录的行不回头补）或没得比
（没正文、帖太短）。上线后第一晚，没有补录目标的项目里以前记的 `unmatched` 各重写一次把分数补上（「没重写」那个数
这一晚是 0），之后照旧。只数不取文字的查法：

```sql
select tv_project_id, match_kind,
       count(*) filter (where score < 0.15)  as elsewhere,
       count(*) filter (where score >= 0.15 and score < 0.30) as in_between,
       count(*) filter (where score >= 0.30) as rewritten,
       count(*) filter (where score is null) as not_scored
  from autowriter.tv_note_links
 where match_kind in ('unmatched', 'ingested') and updated_at > now() - interval '30 days'
 group by 1, 2 order by 1, 2;
```
对这类项目跑 `tv-resolve` 会说明「只判不入库」、退出码 1，对照不动。
**飞书里已删的篇**（TV 的 `v_notes_vanished`）`016` 起 tv-sync 读不到：不重对、不补录，已有的对照一行不动；对它跑 `tv-resolve` 报「TV 里没有」。见 §1.12。

**为什么是 UTC 14:00（2026-10-08 从 04:00 挪过来）**：TV 的夜跑（飞书 → `truth_vault.notes`）
cron 写的是 02:17 UTC，但 GitHub 定时实际 08:04–09:00 UTC 才起跑、跑 45–55 分钟；04:00 排在它
**前面**，每天对照的都是前一天的笔记（TV 审计 A-05）。14:00 留了 4 小时余量，也避开
features-sync（实际 16:45–20:48 UTC 起）。

**补录副本不进对照索引（2026-10-08，TV 审计 A-02）**：`versions_for_linking` 跳过
`batches.params.source = 'ingest'` 的版本。否则隔天另一条正文相同的笔记（SPX 的父记录继承让同一段
正文出现在多条笔记上）会 `body_exact` 命中副本，`--write-tv` 把"来自 TV 的版本"写成它的来源——
生产库查到 31 篇这样的血缘，TV 的模型对比视图把它们算成写作台产出。

**`--write-tv` 的口径（TV 2026-09-18 核对后定的）**：只回写真对上的
`body_exact` / `title_exact` / `fuzzy`（含 `tv_lineage`）；`ingested` 的**不写**——那些版本是从
这条笔记复制进写作台的，写回去等于说"笔记来源于版本 X"而 X 来源于笔记，因果倒置，TV 的
`v_model_comparison` 会多出上千行没信息量的 `deskcore`。它们留在 `tv_note_links` 里就够了。
TV 那边 RPC 只填 NULL、不覆盖 TV 自己的值；TV 的夜跑 upsert 不带那两列，不会冲掉。
另外 TV 把这两列的语义改成"写作台里对应的版本"而不是"生成来源"：回写的 380 条里约 208 条
`lag_days < 0`（写作台记录比发布晚，`title_exact` 中位数晚 7 天）。真要看方向查
`autowriter.tv_note_links.lag_days`。

> 两边没有跨 schema 外键。写作台这边 `tv_note_links.version_id` 是 `ON DELETE SET NULL`，
> 但 TV 那两列不会跟着清——deskcore 现在没有任何删版本的路径，以后若加，得顺手把
> `truth_vault.notes.source_autowriter_*` 里指向它的清掉，否则 TV 的 `verify_supabase_state.sql`
> 会报悬空指针。

验收：`select count(*) from truth_vault.notes where source_autowriter_version_id is not null`
从 0 变成非 0；`doctor` 里 `009` 三条探测 applied；`tv-sync` 报表里 `ambiguous` 的
那几条要人看一眼（它列出候选，不硬猜）。看完是「对不上」就 `tv-resolve --note <note_id> --ingest`：
TV 的正文补进指纹库，对照改成 `ingested`（2026-09-18 TUGE `TUGE_phase1_recZZZZZZZZZZZ` 就是这样处理的：
两版同标题的稿子都是评论稿，真正的正文写作台里没有）。

> ⚠️ 第 3.5 步（飞书建六列）**作废**。`export_drafts` 仍然带那六列，粘了不坏，但对照不再依赖它。
> 09-17 写这段时 HATHERINE 在 TV 里一条都没有（那张飞书表没接进 TV 同步，接进去之后加一行 `tv-map` 即可）。现在它已接进 TV，
> 写作台的 HATHERINE 项目 9 个里 8 个在 `tv_project_map` 里（2026-11-04 只读核过，同 §1.7 第 4 步）。

### 1.6 `010_tv_links_rls` —— 009 那三张表开 RLS（2026-09-18）

TV 核对 `--write-tv` 时顺手从 Supabase advisor 转来的：`tv_project_map` / `tv_note_links` /
`ingest_locks`（以及生产库里手工留的 `versions_num_backup_20260826`）RLS 是关的。不是漏洞
（anon / authenticated 没有表级 GRANT，拿 anon key 读不到），但本 schema 其他每张表都开着，
补齐。service_role 绕 RLS，对 deskcore / CLI 零影响。生产库已于 2026-09-18 跑过
（`aw_010_tv_links_rls`）。`doctor` 报它 `unprobeable`，要核就在 SQL Editor 跑
`core.MIGRATION_010_PROBE_SQL` 那句。

### 1.7 `011_angle_outcomes_view` + 入库判定 judge（2026-09-24；`011` 已在生产库，judge 已配上，2026-11-04 只读核过）

两件事一起上，彼此不依赖：

**① 入库判定（代码，不需要迁移）。** `commit_drafts` 锁放掉之后把真的建成了 versions 行的稿子发给
JevforCoentent 仓的 judge 服务（`POST /judge_draft`），影子期只记不拦。设计与两条决定（覆盖面只到
`commit_drafts`、判定在锁和恢复指纹的 try 之外）见 `docs/deskcore.md` §3.8。上线步骤：

1. judge 服务先在 Railway 起来，`/health` 的 `auth.mode` 是 `key`、`write_enabled` 为 true。
2. deskcore 主服务加两个变量：`JUDGE_URL` / `JUDGE_API_KEY`（与 judge 那边的 `JUDGE_API_KEY` 同值）；
   `JUDGE_TIMEOUT_SEC` 先不设（默认 8）。改变量不用发版（config 在进程启动时读，Railway 改变量会自动重新部署）。
3. `curl -s $DESKCORE_URL/health | jq .config.judge` → `configured: true`。
4. 确认要判的项目都在 `tv_project_map` 里（`python -m deskcore.cli tv-map`）：**没接 tv-map 的项目一篇都不会
   发**（出境口径要 TV 项目号，见 §3.8），返回里是 `not_configured` + 补救命令。（09-24 写这段时 HATHERINE 不在 TV 里、稿子不判；现在它已接进 TV，
   写作台的 HATHERINE 项目 9 个里 8 个映射上了，2026-11-04 只读核过；没映射的那个照旧不判。）
5. 端到端：随手 commit 一篇，返回里 `judge.summary` 是 `{"ok": 1}`；TV 里
   `select count(*) from truth_vault.note_feature_answers where subject_type = 'aw_version'` 从 0 变非 0。
6. 一两周后按 `docs/deskcore.md` §3.8 那两句 SQL 从 `batch_metrics` 取分位数，重定 `JUDGE_TIMEOUT_SEC`。

出事时的开关：删掉 `JUDGE_URL`（不用发版，重新部署后生效），`commit_drafts` 回到改动前的行为，只是返回里多一块
`not_configured` 和计时（计时照样落 `batch_metrics`）。

**② `011_angle_outcomes_view.sql`（迁移）。** 视图 `autowriter.v_angle_outcomes`：发牌台账用掉的坐标 →
`tv_note_links` → `truth_vault.notes.tier`，给发牌加权（docs/31 位置 ④）算「哪些坐标出了爆文」。
⚠️ **必须用底表属主跑**（Supabase SQL Editor / MCP `apply_migration` 的默认身份 `postgres` 就是）：
视图以属主身份读三张 RLS-on 无 policy 的底表，换一个普通角色建出来的会**永远 0 行且不报错**，所以迁移
先验当前角色、不够格当场 `RAISE`。只 GRANT 给 `service_role`（明细视图，不外放）。先在 branch 库跑、
`get_advisors` 核一遍——advisor 会把它报成 security definer view，那是有意的（同 TV 的
`dashboard_views_v1.sql`），理由写在迁移文件头。验收：`doctor` 里「视图 v_angle_outcomes」applied；
`select count(*), count(note_id), count(*) filter (where tier in ('爆','大爆')) from autowriter.v_angle_outcomes`
三个数说得通（第二个 ≤ 第一个）。

### 1.29 `033_flow_signals_counting` —— 首页工作流图：五处数法（2026-12-30，TV D-304，`docs/deskcore.md` §3.65，**生产库 12-30 05:18 UTC 跑过了，负责人当天点头**）

只重建 `autowriter.flow_signals(text)`：五个数换数法，键、签名、授权不变，别的段和 `032` 逐字一样。不建表、不碰数据。`BEGIN` / `COMMIT` 包着、幂等，`000_baseline.sql` 带同一块。

- **安全降级**：要先有 `032`；先于或后于部署都行，写作台和面板不用重新部署。没跑时首页那几格照旧误报，写手用的功能不受影响。
- **执行**：负责人确认后用 `postgres`（SQL Editor 或 MCP `apply_migration`）整份跑合进默认分支的那一版，跑一次。不锁表，不影响正在写的人。
- **只读核**：文件头那一句应当一行都没有。再跑 `select autowriter.flow_signals('desk')->'embed', autowriter.flow_signals('desk')->'links'->'last_diff', autowriter.flow_signals('desk')->'knowledge'->'last_done', autowriter.flow_signals('tv')->'intake'->'boost_unread';`，
  12-30 用同样的写法在生产上只读试算过：没向量的 0 篇、`last_diff` 等于最近一次写回、`last_done` 是 12-29 那一单、`boost_unread` 是 0。最多半小时后首页换成新数。
- **12-30 05:18 UTC 跑过了**（MCP `apply_migration`，名字 `aw_033_flow_signals_counting`）：在库里那份 032 的函数体上只换那五处，换前、换后各用 md5 和仓里的文件对，对不上就整段不做；
  跑完函数体、属主、授权都核过，没有一段是 `err`，四个数和上面试算的一样。
- **回滚**：把 `migrations/032_flow_signals.sql` 整份再跑一遍。

### 1.28 `032_flow_signals` —— 首页工作流图要的数（2026-12-22，TV D-274，`docs/deskcore.md` §3.65，**生产库 2026-12-23 跑过了，见 TV D-274**）

加两个只读函数 `autowriter.flow_signals(text)`、`autowriter.flow_snapshot()`，只授 `service_role`；不建表、不建索引、不碰数据。`BEGIN` / `COMMIT` 包着、幂等，`000_baseline.sql` 带同一块。

- **安全降级**：先于或后于部署都行。函数不在时 `GET /ops/flow` 回 503 `not_ready`，首页的工作流图写「看不到」；写手用的功能一样不少。
- **执行**：负责人确认后在 SQL Editor（身份 `postgres`）或 MCP `apply_migration` 整份跑合进默认分支的那一版 `migrations/032_flow_signals.sql`，跑一次。不锁表，不影响正在写的人。
- **只读核**：跑文件头那两句。第一句应当两行，`proconfig` 里 `search_path` 是空的，`service_role` 是 `t`、`anon` 是 `f`，`flow_snapshot` 的属主是 `postgres`；第二句列出哪一段是 `err`，应当一行都没有。再跑 `select rolbypassrls from pg_roles where rolname = 'service_role';`，应是 `t`（Supabase 默认就是）：是 `f` 的话写作台那些开了 RLS 的表读出来全是 0，不报错。再看两部分各要多久：`explain analyze select autowriter.flow_signals('desk');`、`… ('tv')`，**超过 3 秒就告诉工程**（写作台连库 6 秒就断；本地几万行的假数据上是 0.3 秒和 0.7 秒）。`doctor` 里「flow_signals」是 applied。
- **回滚**：`drop function if exists autowriter.flow_signals(text); drop function if exists autowriter.flow_snapshot();`，那个路由退回 503，不用重新部署。

#### `GET /ops/flow` 看不到数时怎么查

钥匙是 `DESKCORE_OPS_TOKEN`（和 `/ops/context` 同一把，§1.20 末尾）。在能拿到钥匙的机器上，先把钥匙放进环境变量 `OPS`，别打在命令里：

```bash
curl -s -H "Authorization: Bearer $OPS" https://<写作台域名>/ops/flow | python -m json.tool
```

| 看到 | 是什么 | 怎么办 |
|---|---|---|
| 404 | 写作台没设钥匙，或不到 32 个字符 | §1.20 末尾「设钥匙」 |
| 401 | 两边的钥匙不一样 | §1.20 末尾「换钥匙」 |
| 503 `not_ready` | `032` 还没跑 | 上面「执行」；跑完最多半分钟自动好 |
| 503 `unavailable` | 两部分都没读成 | 看服务日志里 `ops flow: desk failed …` 那几行（只有类型和错误码），再看 `/health` 的 `config.supabase` |
| 200，`errors` 里 `{"desk": "timeout"}` | 那一部分太慢，或刚重启还没读完 | 等一分钟再看；一直这样就照上面量一次要多久 |
| 200，某一段是 `{"err": "42P01"}` | 那张表不在（`42703` 是缺列，`42501` 是没权限） | 只有那一段没数。`snapshot` 是 `42501`：`032` 不是用 `postgres` 跑的，换 `postgres` 重跑一遍 |

`desk` 170 秒、`tv` 15 分钟换一次数，面板来问才换，看 `at` 是几点读的。写作台重启后 `proc.last_plugin_at` 是空的，写手插件每 30 分钟来一次，等它来。

### 1.27 `031_dedup_exclude_versions` —— 改稿查重排除旧版在库里比（2026-12-22，`docs/deskcore.md` §3.63，**生产库 2026-12-23 跑过了，见 TV D-280**）

加一个只读函数 `autowriter.deskcore_check_drafts_excluding`（改稿查重时点名排除旧版那几行，四字串和标题语义在库里比），只授 `service_role`；不建表、不建索引、不碰数据，原来的两个查重函数一个字没动。`BEGIN` / `COMMIT` 包着、幂等，`000_baseline.sql` 带同一块。

- **安全降级**：先于或后于部署都行。函数不在时 `check_drafts` 自动走原来那条路（把项目的历史指纹拉回来比），结果一样、只是慢。
- **执行**：负责人确认后在 SQL Editor（身份 `postgres`）整份跑合进默认分支的那一版 `migrations/031_dedup_exclude_versions.sql`，跑一次。不锁表，不影响正在写的人。
- **只读核**：跑文件头那句（一行：`proconfig` 里有 `enable_seqscan=off`，`service_role` 是 `t`，`anon` 是 `f`）；`doctor` 里「deskcore_check_drafts_excluding」是 applied。之后有人改稿查重时，写作台日志那一行「排除了这一次被替换的旧版重比」结尾是「库里比」（没跑时是「拉回来比」）。
- **回滚**：`drop function if exists autowriter.deskcore_check_drafts_excluding(uuid, jsonb, integer);`，写作台下一次调用就退回原来那条路，不用重新部署。

### 1.26 `030_knowledge_drafts` —— 自动起草知识包的单子（2026-12-18，D-238 续，`docs/deskcore.md` §3.61，**生产库 2026-12-18 跑过了，见 TV D-239**）

建 `autowriter.knowledge_draft_jobs`（一单一行：包代号、状态、要覆盖什么、小红书搜索词、想要几条、面板采的小红书摘要、下单人、认领 / 心跳 / 做完的时刻、worker 写回的计数和失败类别；一个包同时最多一单在排队或起草，随包级联删），只授 `service_role`，`anon` / `authenticated` 全收回，开 RLS 不建 policy；`BEGIN` / `COMMIT` 包着、幂等，`000_baseline.sql` 带同一段；要先有 `029`。

- **安全降级**：代码先于 030 部署完全安全。表不在时面板「自动起草」说表还没建（`POST /ops/knowledge` 的 `draft` 回 503 `not_ready`），看条目、手动改条目照常（`GET` 回 `drafts_ready: false`）；三省六部的认领线程读不到表就空转、记一行警告。
- **执行**：负责人确认后在 SQL Editor（或 MCP `apply_migration`）整份跑合进默认分支的那一版 `migrations/030_knowledge_drafts.sql`，跑一次。
- **只读核**：SQL Editor 跑 `030` 文件头那句核权限（4 行都是 true），再跑 `select has_table_privilege('anon','autowriter.knowledge_draft_jobs','SELECT');` 应是 `f`；`select indexname from pg_indexes where tablename = 'knowledge_draft_jobs';` 有主键和三条索引（`knowledge_draft_jobs_one_open`、`_queue`、`_pack`）。
- **之后**：三省六部合并、设 `KNOWLEDGE_DRAFT_JOBS=1` 部署；运营面板合并部署；团队在「行业知识」页某个包下面下一单，起草出来的条目是待核（建人「自动起草」），看过、改过、点「核过」才给写手。
- **回滚**：`DROP TABLE IF EXISTS autowriter.knowledge_draft_jobs;`（先把 worker 的开关设回 0；只丢单子，已经起草进 `knowledge_entries` 的条目不受影响，不想要的在面板上退役）。

### 1.25 `029_knowledge` —— 行业知识库三张表（2026-12-18，D-238，`docs/deskcore.md` §3.60，**合并（aw#227）后生产库 12-18 已执行，当天只读核过**：工程跑的，负责人 12-18「合并后跑 029」）

建 `autowriter.knowledge_packs`（包）、`autowriter.knowledge_entries`（条目，`(pack, entry_key)` 唯一，随包级联删）和 `autowriter.knowledge_revisions`（每改一次一版，谁改的；只追加，随包级联删），只授 `service_role`，`anon` / `authenticated` 全收回，开 RLS 不建 policy；`BEGIN` / `COMMIT` 包着、幂等，`000_baseline.sql` 带同一段。

- **安全降级**：代码先于 029 部署完全安全。开关 `DESKCORE_KNOWLEDGE` 默认关；就算开着而表不在，`comments_for` / `open_project` 只是不带知识，`domain_knowledge` 工具回 `status=unavailable`，运营面板「行业知识」页说表还没建（`GET /ops/knowledge` 回 503 `not_ready`），`knowledge-*` 命令说「先跑 029」、退出码 1。
- **执行**：负责人确认后在 SQL Editor（或 MCP `apply_migration`）整份跑合进默认分支的那一版 `migrations/029_knowledge.sql`，跑一次。
- **只读核**：`python -m deskcore.cli doctor` 里「表 knowledge_packs」「表 knowledge_entries」「表 knowledge_revisions」都是 `applied`；SQL Editor 跑 `029` 文件头那句核权限（12 行都是 true），再跑 `select has_table_privilege('anon','autowriter.knowledge_entries','SELECT');` 应是 `f`。
- **之后（团队做，不用负责人一条条定）**：运营面板合并部署后，团队在「行业知识」页上建包、写条目（或把起草好的一批 `knowledge-import --by 名字` 导进来，都是待核）、有人看过点「核过」、给试点代号订包；负责人设 `DESKCORE_KNOWLEDGE=1` 部署一次，`/health` 的 `config.knowledge.on` 为 true。
- **回滚**：`DROP TABLE IF EXISTS autowriter.knowledge_revisions; DROP TABLE IF EXISTS autowriter.knowledge_entries; DROP TABLE IF EXISTS autowriter.knowledge_packs;`（先把开关设回 0；条目和版本会一起删掉，删前先 `knowledge-export` 留一份在仓外）。

**生产上跑的那一次（2026-12-18）。** 合并（aw#227，`c6677ca`，07:20 UTC；Railway 07:22 部署成功）后，工程用 MCP `apply_migration` 在生产库跑了合进默认分支的那份文件，迁移名记为 `aw_029_knowledge`（跑的文件和默认分支上的 md5 一样，`7e9a22bb…`），整份一次跑完，用 `postgres`。当天只读核过：三张表都在，属主 `postgres`，都开了 RLS、没有 policy；`service_role` 的 SELECT / INSERT / UPDATE / DELETE 三张表 12 项都是 true，`anon`、`authenticated` 24 项全是 false；索引 6 个（三个主键、`knowledge_entries_pack_entry_key_key`、`knowledge_entries_reviewed`、`knowledge_revisions_entry`）。PostgREST 的 `pgrst_ddl_watch` 事件触发器开着，建表后它自己刷新，不用手动重载。

**试点包导入（同一天）。** 包 `intl_curriculum`（国际课程，标签维度「体系」「科目」），47 条全是「待核」、第 1 版，建人和改人都记「工程导入」，`knowledge_revisions` 每条一版（动作 `import`）。行由 `deskcore.knowledge` 的 `parse_markdown` + `import_pack(by="工程导入")` 算出来（和 `knowledge-import --by 工程导入` 同一段代码，只是把写库换成生成 SQL），经 `execute_sql` 分 6 个事务写入：先包，再 4 批条目，最后整包的版本；每个事务开头先查有没有导过，导过就整段报错、什么都不写。导完逐条比 `md5(status|kind|title|sha|revision|created_by|updated_by|body)`，和本地 PostgreSQL 16 上同一份导入 47 条全一致，整包校验和也一致。条目文件在仓外，不进仓。开关 `DESKCORE_KNOWLEDGE` 没动（关着），写手的输出不变；团队在运营面板「行业知识」页核。

### 1.24 `028_batch_commit_helpers` —— 存稿小批写入辅助 RPC（2026-12-14，Card I，**生产库 12-15 已执行（TV DECISIONS D-224 第 1 条）**）

建 `deskcore_consume_angles(UUID, UUID, JSONB)` 与 `deskcore_supersede_snapshots(UUID, JSONB)` 两个函数（`SECURITY INVOKER`，只授 `service_role`，不改表结构与锁内查重函数），配合应用层批量插入 `items`（直接携带 `best_version_id`）与 `versions`，将 10 篇新稿三段 DB 往返从 `61` 趟降至 `5` 趟。

- **安全降级**：代码先于 `028_batch_commit_helpers.sql` 部署完全安全；库里还没跑 028 时，应用层通过 `store.rpc_missing` 自动回退纯 PostgREST / 逐篇路径（且中途失败不重放已成功条目）。
- **上线核验（12-15 已做）**：负责人确认后在生产库整份执行了 `migrations/028_batch_commit_helpers.sql`，复核过 `deskcore_consume_angles` 与 `deskcore_supersede_snapshots` 两个函数都已建、只有 `service_role` 有 EXECUTE（TV DECISIONS D-224 第 1 条）。新库照编号跑完后用 `python -m deskcore.cli doctor` 确认这两个函数均为 `applied`。
- **回滚**：`DROP FUNCTION IF EXISTS autowriter.deskcore_consume_angles(UUID, UUID, JSONB); DROP FUNCTION IF EXISTS autowriter.deskcore_supersede_snapshots(UUID, JSONB);`（应用层自动切回纯 PostgREST 路径，无需回滚代码）。

### 1.23 `027_writer_layers` —— 多写手团队层 / 个人层隔离（2026-12-09，D-208 / W-76，**生产库 12-09 已执行**）

为多写手团队引入「团队层 + 个人层」隔离：`autowriter.memories` 新增 `layer TEXT NOT NULL DEFAULT 'team'` 列及两条部分索引（存量规则自动归入团队层）；`deskcore_save_style_cas` 升级为 6 参（加 `_team_id DEFAULT NULL`）；`deskcore_rule_set_state` / `deskcore_rule_undo` 升级为 10 / 8 参（加 `_team_id` / `_team_rule_admin DEFAULT NULL`），所有函数仍只授 `service_role`。

12-09 已在生产库跑过（下面是当时的上线顺序，留着备查）。2026-12-10 起规定页的停用 / 恢复调的就是这里升级后的 10 参 `deskcore_rule_set_state`（§1.21、`docs/deskcore.md` §3.50），`doctor` 的 027 那一段多一行探它；2026-12-11 起规定页「最近改过的」里的撤销调这里升级后的 8 参 `deskcore_rule_undo`（`docs/deskcore.md` §3.51），`doctor` 的 027 那一段再多一行「`deskcore_rule_undo(8 参, 含 _team_id / _team_rule_admin; via 为空的探测, 不写行)`」（8 个参数全传 NULL，只认第一句 `_via` 为空的 22023，写不了东西），应是 applied。

上线顺序：
1. 按 `scripts/migrate_calibration_notes_w76.sql` 先审阅并清理历史上共用的 `user_calibration_notes`（去掉过时/冲突项），迁入 `projects.calibration_notes` 作为项目共享基线；
2. 执行 `migrations/027_writer_layers.sql` 并跑 `python -m deskcore.cli doctor` 核验 `memories 的 layer 列` 与 `deskcore_save_style_cas(6 参, 含 _team_id)` 为 `applied`；
3. 部署代码并核 `/health` 绿灯；
4. 在 Railway 更新 `DESKCORE_KEYS`：为每位写手分配独立 `user_id`，统一 `team_id` 指向原有 `projects.owner_id`，并给需要维护团队规则的写手钥匙加上 `"team_rule_admin": true`；
5. 上线并完成切换后，再配置可选环境变量 `DESKCORE_WRITER_NOTICE` 通过写作台向全部写手（含仅写评论的写手）广播本次升级说明。

### 1.22 `026_strategy_current` —— 写作台读 TV 的策略当前版，只回摘要（2026-12-08，**合并（aw#200）后生产库已执行，当天只读核过**：工程跑的，owner 12-08「SQL你去跑」）

策略版本存在 TV 的 `strategy` 里（`schemas/strategy_v1.sql`：只能新增的版本表 + 每个项目当前那一版的视图 `strategy.v_current`）。026 只建一个函数 `deskcore_strategy_current(_project_id)`：写作台项目 → `tv_project_map` → `v_current`，每个对上的 TV 代号一行，回版本号、本周方向到哪天、内容方向、本周方向（过了到期日是 NULL）、给写手的要点；不回原文、文档链接、谁改的、几号起。只授 `service_role`。今天没有调用方（规定页和简报读它是后面的 PR）。

怎么跑：先 TV 的 `schemas/strategy_v1.sql`，再 `migrations/026_strategy_current.sql`，各整份跑一次，都用 `postgres`。生产库上两份 12-08 都跑过、核过了（026 那次见下面「生产上跑的那一次」）；别的库照这个顺序：026 和 025 一样用 MCP `apply_migration` 整份跑一次（SQL Editor 或 `execute_sql` 也行）。顺序反了也不坏（读不到就返回空），再跑一次 TV 那份就接上，026 不用重跑。

跑完核（只读，一行）：

```sql
select p.prosecdef, p.proconfig, p.proowner::regrole as fn_owner, p.proacl,
       has_function_privilege('service_role', p.oid, 'EXECUTE') as service_role_exec,
       has_function_privilege('anon', p.oid, 'EXECUTE') as anon_exec,
       has_function_privilege('authenticated', p.oid, 'EXECUTE') as authenticated_exec,
       has_function_privilege('public', p.oid, 'EXECUTE') as public_exec,
       (select s.nspowner::regrole from pg_namespace s where s.nspname = 'strategy') as strategy_owner,
       (select c.relowner::regrole from pg_class c join pg_namespace s on s.oid = c.relnamespace
         where s.nspname = 'strategy' and c.relname = 'v_current') as v_current_owner,
       has_schema_privilege('service_role', 'strategy', 'USAGE') as service_role_strategy_usage
from pg_proc p join pg_namespace n on n.oid = p.pronamespace
where n.nspname = 'autowriter' and p.proname = 'deskcore_strategy_current';
```

该是 `t`、`{search_path=pg_catalog}`、`postgres`、`{postgres=X/postgres,service_role=X/postgres}`、`t`、`f`、`f`、`f`、`postgres`、`postgres`、`f`（`public_exec` 是 `f` 说明 026 自己那句 `REVOKE ... FROM PUBLIC` 起了作用：生产上函数是 026 第一次建的，不像 CI 里先由基线建）。三个属主（函数、`strategy`、`v_current`）不是同一个角色时函数一直返回空（守卫当 strategy 不存在）。重跑改不了属主：`CREATE OR REPLACE` 沿用原来的属主，`postgres` 不是属主时重跑只会报 `must be owner of ...` 或 TV 那份自检的「这些不归 postgres 所有」，什么都没改。要先把不对的那一样的属主改回 `postgres`（`ALTER FUNCTION autowriter.deskcore_strategy_current(UUID) OWNER TO postgres;`、`ALTER SCHEMA strategy OWNER TO postgres;`、`ALTER VIEW strategy.v_current OWNER TO postgres;`，只有 superuser 或继承了那个属主权限的角色改得动：`postgres` 自己跑报 `must be owner of ...` 就是改不动（PG16 以后 `postgres` 自己建的角色默认只给 ADMIN、不继承）；`strategy` 里别的表、视图、函数也要都归 `postgres`，TV 那份的自检才过），改完再跑一次上面那一行核。`postgres` 改不动时（比如属主是平台角色、或是它自己建的角色）先停下来问；别为了改属主删 `strategy`，版本都在里面。那一行查 `v_current` 的属主只走目录、不用 `to_regclass`：`postgres` 对别人建的 `strategy` 没有 USAGE 时 `to_regclass` 会报错，整行读不出来。`doctor` 里「deskcore_strategy_current」applied。

跑完把日期和上面那一行读数记在这一节（TV 那份自己的核对读数记在 TV 的台账），免得以后只有清单、没有读数。

**生产上跑的那一次（2026-12-08）。** 合并（aw#200）后，工程用 MCP `apply_migration` 在生产库跑了合进默认分支的那份文件，迁移名记为 `aw_026_strategy_current`（跑的文件和默认分支上的 md5 一样），整份一次跑完。当天只读核过：上面那一行照写的一样，`prosecdef` 是 `t`，`proconfig` 是 `{search_path=pg_catalog}`，函数属主 `postgres`，`proacl` 是 `{postgres=X/postgres,service_role=X/postgres}`；`service_role` 能执行，`anon`、`authenticated`、`public` 都不能；`strategy` 和 `v_current` 的属主都是 `postgres`；`service_role` 对 `strategy` 没有 USAGE。`md5(prosrc)` 和本地库建出来的一样。再以 `service_role` 在只读事务里调了一遍：全 0 的 UUID 和每个在 `tv_project_map` 里对上了的写作台项目都回 0 行，这是预料之中的，`strategy.versions` 里还没有任何一版。

读出来是空的时候：这个写作台项目没在 `tv_project_map` 里对上 TV 代号；对上的代号还没有生效的版本（生效日在北京今天以后）；TV 那份还没跑；或者上面说的属主不一致。一个写作台项目对上多个 TV 代号时每个一行，调用方逐行带代号显示。

回滚：`DROP FUNCTION autowriter.deskcore_strategy_current(UUID);`（TV 那边不受影响）。

### 1.21 `025_rule_edits` —— 规则改动留痕表（2026-12-08，**生产库已执行，当天只读核过**）

建表 `autowriter.rule_edits`（规则的每次改动一行；只追加：改、删、清空由两个开成 `ALWAYS` 的触发器挡，只随项目级联删）和两个函数 `deskcore_rule_set_state` / `deskcore_rule_undo`（改档位、撤销一次，真改了才记一行）。都只授 `service_role`，表开 RLS、不建 policy。为什么、以后怎么用、错误码都在文件头，`docs/deskcore.md` §4.1.1 那一条是摘要。

**怎么跑的。** 12-08 合并后用 MCP `apply_migration` 在生产库跑了合进默认分支的那一版（`postgres` 身份，整份文件一次跑完），跑完按下面「跑过没有」那四句只读核过，读数都和那里写的一样，表里 0 行，目录里的形状和本地库一致。不依赖 024，先于 024 跑也行。跑之前看的几样（长事务、谁对 schema 有 CREATE）和跑完的逐行对照写在文件头。

**跑过没有**（只读。第一句 `true`；第二句是两个函数和触发器函数，三行，`service_role` 都是 `true`、`clients` 都是 `false`；第三句两行，`tgenabled` 都是 `A`、`fn_ok` 都是 `true`；第四句一行，`rls` 是 `true`、`policies` 是 0、`service_role` 是 `true`、`clients` 是 `false`）：

```sql
select to_regclass('autowriter.rule_edits') is not null as table_exists;
select p.proname, p.proacl, has_function_privilege('service_role', p.oid, 'EXECUTE') as service_role,
       has_function_privilege('anon', p.oid, 'EXECUTE') or has_function_privilege('authenticated', p.oid, 'EXECUTE') as clients
from pg_proc p join pg_namespace n on n.oid = p.pronamespace
where n.nspname = 'autowriter' and p.proname in ('deskcore_rule_set_state', 'deskcore_rule_undo', 'deskcore_rule_edits_append_only')
order by 1;
select tgname, tgenabled, tgfoid = to_regproc('autowriter.deskcore_rule_edits_append_only') as fn_ok
from pg_trigger where tgrelid = to_regclass('autowriter.rule_edits') and not tgisinternal order by 1;
select c.relrowsecurity as rls, (select count(*) from pg_policy p where p.polrelid = c.oid) as policies,
       (select bool_and(has_table_privilege('service_role', c.oid, x)) from unnest(array['SELECT', 'INSERT', 'UPDATE', 'DELETE']) x) as service_role,
       has_table_privilege('anon', c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE') or has_table_privilege('authenticated', c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE') as clients
from pg_class c where c.oid = to_regclass('autowriter.rule_edits');
```

`doctor` 里「表 rule_edits」和两个函数 applied。**回滚**照文件头「回滚」那一段（留痕跟着没了；等锁最多 3 秒）。

**2026-12-10 起代码用它了：规定页上的停用 / 恢复**（`docs/deskcore.md` §3.50）。页面上点一下，写作台调 027 升级后的 10 参 `deskcore_rule_set_state`（`via='page'`，名字和 `by_key` 从服务端现在的钥匙记录拿），函数在一个事务里改那条规则、记一行留痕。**不用跑任何 SQL**：025 12-08、027 12-09 都已经在生产库跑过。代码不直接改 `memories`、不直接往这张表插行。

**2026-12-11 起还有「最近改过的」和撤销**（`docs/deskcore.md` §3.51）。能改规则的那种链接（v4）打开时多读一次这张表：本项目最近 60 次，只取几个普通列和 JSON 路径上的几个状态字段（`before->>status` 之类，**不取整列 `before` / `after`、不取 `by_key`**），页面上列这个人看得到的规则最近 20 次改动；读挂了页面照出，那一块写「这次没读到」。每一次档位改动能撤销一次：写作台只调 027 升级后的 8 参 `deskcore_rule_undo`（`via='page'`，名字、钥匙指纹、团队、管理员标记从服务端现在的钥匙记录拿），库里核那次之后没再改过、留痕之外没改过、没撤过、没换归属，改回去并记一行（`undoes` 指着那一次）。撤销也算进每把钥匙每小时 30 次。**同样不用跑 SQL。** `doctor` 的 027 那一段多一行探 8 参的 `deskcore_rule_undo`（§1.23），应是 applied。

- **关掉**：Railway 上设 `DESKCORE_RULES_PAGE_EDIT=0`（`false` / `no` / `off` 也行），重启生效。之后 `my_rules` 只发只读的链接；已经发出去的能改的链接照样打得开，但没有按钮、没有「最近改过的」那一块（也不读这张表），点了（停用 / 恢复 / 撤销都一样）说「这个链接现在不能改规则」。写手照旧在对话里改。
- **作废一个人的链接**：把那把钥匙从 `DESKCORE_KEYS` 里拿掉，下次部署起它发出去的能改的链接就打不开、也改不了（每次打开、每次点都按链接里的钥匙指纹查现在的钥匙表）。要所有链接一起作废：换一个 `DESKCORE_VIEW_SECRET`（稿子页、规定页的链接一起作废）。
- **看最近谁改了什么**（只读，不带规则原文）：

```sql
select id, project_id, action, via, by_name, undoes, created_at from autowriter.rule_edits order by id desc limit 20;
```

  `undoes` 不为空的那一行是撤销，指着被撤的那一次的 `id`。每把钥匙每小时最多在页面上改 30 次（撤销也算，只数 `via = 'page'` 的；页面上说「先停一停」）；几个人同时点会多出去几次，是近似值。写手说「撤销不了」时，页面上那一句已经说了是哪种（那次之后又改过、留痕之外改过、撤过了、换了归属、这一次不是档位改动），照它让写手直接在规则下面点停用或恢复，或者在对话里改。**2026-12-11 起对话里改的档位也记在这张表里**（`via = 'chat'`，`by_name` / `by_key` 是对话那把钥匙的；`docs/deskcore.md` §3.52），页面上「最近改过的」照样列出来；027 没跑时对话那一路退回直写、不记，日志一行「027 的 deskcore_rule_set_state 不在」。12-11 第四步起 `record_rule` 新记 / 合并也记（`action` 是 `create` / `merge`，`via = 'chat'`，`before` 为空，写作台直接插，`docs/deskcore.md` §3.53）；插不进时规则照存，日志一行「record_rule: 这次新记 / 合并没留痕」。改字还不记。

### 1.20 `024_project_context` —— 项目背景卡：团队贴的资料一版一行，三省六部整理成卡（2026-12-01，owner 定，D-193，**生产库 12-08 已执行，当天只读核过**）

新表 `project_context`（`docs/deskcore.md` §3.47）。负责人在 SQL Editor 跑一次 `migrations/024_project_context.sql`（可重跑），先于或后于部署都行：没跑时没有项目背景卡、简报照旧，CLI 的 `context-*` 命令说表还没建。跑完核（三行 true、一行 false：这张表故意不给 `DELETE`）：

```sql
select p, has_table_privilege('service_role', 'autowriter.project_context', p)
from unnest(array['SELECT','INSERT','UPDATE','DELETE']) p;
```

**怎么跑的。** 12-08 21:51 UTC（aw#187 合并、写作台部署好之后，这个 PR 合并之前）用 MCP 在生产库跑了这个 PR 里的那一版（`postgres` 身份，去掉整行注释和空行，整份一次跑完）。跑之前核过：表不在、当前角色 `postgres`、没有超过 1 分钟的事务。跑完只读核：上面那一句三行 `true`、`DELETE` 一行 `false`；`anon` / `authenticated` 对这张表什么都没有；RLS 开着、0 条 policy；6 个索引（主键、`(project_id, version)` 唯一、文件里建的四个）；表里 0 行。

负责人自己存资料、看卡、退版本（资料文件放在任何 git 工作树外面，命令会拒工作树里的文件；输出里没有资料的字）：

```bash
python -m deskcore.cli context-submit --project <uuid> --file ~/背景资料/某项目.txt [--direction-file ~/背景资料/方向.txt]
python -m deskcore.cli context-list [--project <uuid>]          # 各版状态、建议的品类、段数字数
python -m deskcore.cli context-show --project <uuid> [--version N] [--level full|compact|show]
python -m deskcore.cli context-retire --project <uuid> --version N   # 这一版不合适: 退掉, 回到上一版
```

整理是三省六部的 worker 做的（另一个仓，按 owner 12-01 批的花费：一个新项目约 ¥0.25、一版最多 ¥1、一个月最多 40 版）；写作台这边一次模型都不调。`/health` 的 `config.project_context` 是各状态几版、几个项目有卡（只有数）。


#### 运营面板接写作台（2026-12-11，`docs/deskcore.md` §3.55）

运营在监控服务的运营面板上传方向 / 知识文件（原文件存在那边的飞书附件），监控服务服务对服务打写作台的 `POST /ops/context`：写作台抽字，存进代号对上的每个在写的写作台项目的背景卡资料，三省六部整理成卡；面板打开时打 `GET /ops/context?code=…`（12-22 起 `?codes=A,B` 一次问几个） 看每个项目现在的卡和最近几版。面板给项目定「写作台代号」时打 `GET /ops/codes` 看写作台认得哪些代号；面板的 AI 要读方向文件时打 `POST /ops/extract` 只抽字（不碰库、不存）。三个面板（监控、运营、策略）各管各的，写作台只认这四个路由。

- **设钥匙。** `DESKCORE_OPS_TOKEN` 设在写作台 web 服务（autowriter）上：随机 ≥ 32 个字符（例如 `python -c "import secrets; print(secrets.token_urlsafe(32))"`，出来 43 个字符），和监控服务那边的 `OPS_DESK_TOKEN` 是同一串。只配在这两个服务的变量里，不贴进聊天、文档、仓库。设好重新部署，`/health` 的 `config.ops_context.configured` 变成 `true`（只报配没配，不报值和长度）。不需要别的变量，也不用跑 SQL（用的是 §1.20 那张表）。
- **换钥匙。** 生成一串新的：先改写作台的 `DESKCORE_OPS_TOKEN` 部署，再改监控服务的 `OPS_DESK_TOKEN` 部署。两边换完之前那几分钟，运营面板上传、看卡会被 401（面板上会说钥匙不对），换完就好。钥匙漏了就立刻换。
- **关掉。** 删掉写作台的 `DESKCORE_OPS_TOKEN`（或者设成不到 32 个字符）重新部署：四个路由 404，和没有这个功能一样。已经存进去的资料、整理好的卡不受影响（要退卡见下面）。
- **上线顺序。** ① 三省六部 worker 开 `CONTEXT_JOBS=1`（不开的话资料存着、一直「攒着」不整理）→ ② 运营传第一份（面板上看到「已交给后台」，几分钟后看卡那一路变成整理好）→ ③ 负责人用 `python -m deskcore.cli context-show --project <id>` 看卡，觉得可以 → ④ 写作台设 `DESKCORE_CONTEXT_CARD=1` 部署一次：卡进写稿简报，`comments_for` 回包里多 `project_card`（卡上的方向和红线）。第 ④ 步之前运营照样可以传、面板照样看得到卡，只是写手和评论工具还看不到。
- **出问题怎么退。** 某一版卡不对：`python -m deskcore.cli context-retire --project <id> --version N`，回到上一版整理好的（写作台和面板上都没有撤回卡的按钮，要退找负责人）。整体先不带卡：`DESKCORE_CONTEXT_CARD=0` 部署一次（简报和评论工具都不带卡；存资料、面板看卡不受影响）。不想再收运营面板的文件：见上面「关掉」。
- **花费。** 一个项目一次上传 = 一版 = 一次整理，受三省六部那边的 `CONTEXT_MONTHLY_JOB_CAP` 管；一个代号对上几个在写的项目（近 30 天存过稿、没归档的）就整理几次。同一份文件再传不再整理。写作台一次模型都不调。
- **看日志。** 写作台日志里一次上传一行 `ops context code=… kind=… chars=… projects=… results=…`；拒的一行 `ops context: refused <状态码> <错误名>`（抽字那一路是 `ops extract: refused …`）；看代号一次一行 `ops codes codes=N`，抽字一次一行 `ops extract chars=N truncated=…`；钥匙不对一行 `ops context: rejected a request with a wrong or missing token`。文件名、一句话说明、正文、项目名都不进日志。上传回 503 `not_ready` = 024 没跑（本节上面）；503 `unavailable` = 写作台这会儿读不了库，过几分钟重传。

### 1.19 `023_dedup_no_seqscan` —— 查重的两个函数不许走全表顺序扫描（2026-11-23，**生产库已执行，当天只读核过**）

写手报「查重 `check_drafts` 连续报错（`APIError`）、交付不了」时先看这一条。服务日志搜 `code=57014`（语句超时，约 8.6 秒一次）：PostgREST 每条请求上限 8 秒，查重函数超时。原因和做法见 `docs/deskcore.md` §3.38。

核（SQL Editor，两行、两个 true）：

```sql
select p.proname, coalesce('enable_seqscan=off' = any(p.proconfig), false) as no_seqscan
from pg_proc p join pg_namespace n on n.oid = p.pronamespace
where n.nspname = 'autowriter' and p.proname in ('deskcore_check_drafts', 'deskcore_commit_fingerprints');
```

是 false 就跑一次 `migrations/023_dedup_no_seqscan.sql`（可重跑，用 `postgres`），跑完马上生效，不用重新部署，写手在原来那场对话里再查一次重就行。2026-11-23 跑完的读数：一个项目最近 5 条指纹当稿子 19.3 秒 → 0.26 秒；最大的项目 10 篇一组 2.9 秒。以后要是又慢到 8 秒附近，先看 `pg_stat_statements` 里 `deskcore_check_drafts` 的最长用时，再看上面那条核对是不是还两个 true：**谁照 019 的回滚或整块复制重建过这两个函数，开关就被冲掉了**，再跑一次 023。要看计划，得在 `begin read only; set local enable_seqscan = off; … rollback;` 里 `EXPLAIN` 取候选那一步（SQL Editor 自己的会话顺序扫描是开着的，单拿出来看会是 Seq Scan，不代表函数里也是），该是 `Bitmap Index Scan on draft_fp_ngram_gin_idx`；最准的还是拿真稿子调一次函数看用时（019 文件末尾的 ②）。

### 1.18 `022_lesson_exposure` —— 查重底稿上记这一场看到了哪几张经验卡；存完档在后台判人感题（2026-11-15，十三项第 3 / 7 项，**生产库已执行，11-23 只读核过**：这一列在，最早一条带它的底稿是 11-16）

这一节是 11-15 那次部署的两件事，只有第一件带迁移。设计和读法在 `docs/deskcore.md` §3.33 / §3.34。

**① 经验卡的曝光记录（`022`）。** 借卡时服务端记下带出去的是哪几张卡、哪几条规律；存档时写进 `batches.params.lesson_exposure`
（不用迁移），查重时写到底稿上（`draft_snapshots.lesson_exposure`，022 加的这一列）。022 只加一个可空的 JSONB 列，
**不碰数据**，不建表、不建函数、不发 GRANT。

**顺序。** 代码不依赖它，先于或后于部署都行，可以重复跑。没跑时：记底稿那一步去掉这一列再写一次，服务日志里响一次
「draft_snapshots 还没有 lesson_exposure 这一列」的警告，底稿和以前一模一样；tv-sync 读底稿退回原来那几列；存档的批次照样记。
少的只是「只查了重、没存档就发出去」的稿子转正时带不上这一场看到的卡。跑了之后最多十分钟自动用上，不用重新部署。
① SQL Editor 跑 `022`。② 不用手动验收：`doctor` 里「draft_snapshots 的 lesson_exposure 列」applied。写手不用做什么，
skill 不用重新导入（协议正文没变，`sync-skill --check` 还是 `6f23eba491fd`）。

**读数**（只读，想看的时候跑）：`python -m deskcore.cli lesson-exposure --days 90`。每张卡被几批稿子看到过、那几批发出去
几篇、几篇起量，只有 id 和计数。它是曝光，不是「这张卡起了作用」的证明；共用身份的几场会并在一起；借卡之后服务重启过的
批次记的是「不知道」。

**② 人感题和暗题的影子判定（不带迁移）。** 部署之后默认就开：每次存档真存进去了版本，后台对每一版多发一次 `/judge_draft`
（只判人感题库、逐段判、`run_tag=shadow-human`），答案只落 TV 账本，写手和模型看不到，不影响参考分。**这是一笔新的
Jev 开销**：每版一次请求，Jev 那边每段至少一次模型调用（正文每个非空行算一段），一批十篇约一百五十次。实数查
`batch_metrics.meta.shadow_human`（SQL 在 §3.34）。要停：Railway 上设 `DESKCORE_SHADOW_HUMAN=0`，重启后生效；不设就是开。

部署后看一眼：存一批稿子，几分钟后那一行 `batch_metrics` 的 `meta.shadow_human.status` 是 `judged`、`ledger_errors` 是 0；
账本里 `run_tag = 'shadow-human'` 有了行。`status` 是 `not_configured` = 这个项目没接 `tv_project_map`（和存档那次判定同一个
原因）；`statuses` 里有 `timeout`、带 `stopped_early` = Jev 慢，那一批剩下的没发（下一批照常）；`statuses` 里是 `unavailable` = key 不对、
服务没起，或者 `judge_client.HUMAN_BANK_NAME` 那个题库文件在 Jev 那边被删了。**Jev 给人感题库升版本不会报错**（旧文件留着，
照样回 200，答的是旧题库）：Jev 升的时候要手工改这个常量。

**要 TV 那边跟着改的一处**：`scripts/verify_supabase_state.sql` 第 84 项按 `subject_id` 整串对 `autowriter.versions`，段级行的
`subject_id` 是 `<版本 id>:p<段号>`，会被数成孤儿。那一项要先去掉 `:p<段号>` 再对；没改之前那个数会涨，不代表有版本被删。

### 1.17 `021_style_distillation_cas` —— 调校笔记按任务版本写回（2026-11-14，外部审查 F01，**生产库已执行，11-23 只读核过**：函数和触发器都在，哪天跑的没记下）

原来的写回是两步：整份覆盖笔记，再按 `edit_ids` 销精修。两份蒸馏任务前后脚写回时，后写的会盖掉先写的；读旧笔记失败时，
任务里的 `existing_notes` 是空的，模型照着它提炼出来的笔记写回去，旧笔记就整份没了。021 加一个函数
`deskcore_save_style_cas`，在一个事务里比较版本、替换笔记、销这一批精修，并把 `updated_at` 的触发器换成每次更新都往前走的版本。
**不碰数据**：不重写任何现有笔记或精修。

**顺序。** 代码不依赖它：没跑时 `save_my_style` 照 021 之前的写法保存（整份覆盖、按 id 销账），服务日志里响一次
「deskcore_save_style_cas 还没建」的警告。和这个分支之前比有两处不一样（都在写库之前，跑没跑 021 都一样）：带了 `edit_ids`
没带 `expected_revision` 的调用会被拒，模型按那句话多走一个来回；不带 `edit_ids` 的手动改笔记会先读一次当前笔记，这次读失败
就不保存、叫模型稍后再调（以前不读、直接写）。先于或后于部署都行，可以随时跑、重复跑；跑过之后服务自动改用新函数，
不用重新部署。只有「函数不存在」（PGRST202 / 42883）才退回旧写法，别的错误照旧报错。
① SQL Editor 跑 `021`。② 不用手动验收：`doctor` 里「deskcore_save_style_cas（空笔记探测，不写行）」applied。写手不用做什么，
skill 也不用重新导入（协议正文没变）。

**跑没跑都生效的部分**（只在代码里）：
- 读旧笔记失败时不发任务。`record_edit` 照样把精修存下来，回 `stored=true, distillation_status=pending`，叫模型稍后调
  `my_style` 接着做；`save_my_style`、`my_style` 读不到时如实说没读到，不当成「还没有笔记」。
- 写作简报（`open_project`）里这份笔记只是参考：读不到就记一条日志、不带它接着出简报，和以前一样。
- 蒸馏任务多一个 `expected_revision`，和 `edit_ids` 一起原样传回 `save_my_style`。带了 `edit_ids` 没带它会被拒，拒绝的那句话
  写明了下一步怎么做。版本对不上（别人先写回了）也拒，笔记和精修都不改，模型调 `my_style` 重取后重新合并。

### 1.16 `020_tv_link_gate` —— 每篇已发的帖记来源和「能不能拿来学」的结论（2026-11-12，回流闸 v1，**生产库已执行，11-23 只读核过**：负责人 11-13 跑的）

发出去的帖大多不是在写作台里写的（11-12 只读实测：近 45 天对照表里的 TV 项目发了 912 篇，775 篇是别处写的）。它们当晚被抄进
指纹库，这没问题；可同一批帖也会被当成「可以学」的样子摆给模型，而承诺功效的、后来在飞书里删掉的、特征题还没答完的没有
哪一处筛。020 只给 `autowriter.tv_note_links` 加四个可空的列（`origin` / `gate` / `gate_reasons` / `gate_at`），**不碰数据**，
不建表、不建函数、不发 GRANT。取值、判的先后、哪个原因挡哪一路都在 `deskcore/postgate.py` 一处。

**顺序。** 代码不依赖它：没跑时 tv-sync 的最后一步读不到这四列就整步跳过（日志里一行「回流闸: 020 没跑, 这一步跳过」，
退出码不变），别的一切照旧。先于或后于部署都行，可以随时跑、重复跑。
① SQL Editor 跑 `020`。② 不用手动验收：当晚 14:00 UTC 的 tv-sync 起每个 TV 项目的日志里多一行
「回流闸: 范围 … 行, 判了 …: pass … / fail … / unsure … / hold … / withdrawn …」，`doctor` 里
「tv_note_links 的回流闸四列」applied。想看就跑（只读）：

```sql
select tv_project_id, origin, gate, count(*), max(gate_at)
  from autowriter.tv_note_links group by 1, 2, 3 order by 1, 2, 3;
```

**这一步做什么、不做什么**（`core._tv_gate`）。
- 排在 tv-sync 的最后：对照、补录、指纹都已经写进库了才开始；它出什么错都不改 tv-sync 的结果（只多一行 ⚠️、退出码 1，
  各行留着上一晚的结论）。dry-run 不跑。每个 TV 项目最多 120 秒，用完就停，没判完的明晚排最前。
- 范围：发布时间在近 60 天里的、从没判过的（所以跑完 020 的第一晚会把全部对照判一遍，不用带参数）、还在等的（上一晚是
  `hold` / `unsure`，或者是 `fail` 而原因里还带着 `unsure`——功效题的答案到了得把它摘掉，教训卡才借得了）、判过
  `withdrawn` 而这晚又读到了的、有定论而这晚没读到的（不管多老：每晚的同步读的是整个项目，没读到的只有飞书里删了的，
  老帖删了也要记 `withdrawn`；记过的不再问）。带 `--since` 手动跑时没读到的行都在范围里，「范围」和「没读到」的数会大
  一些，一行不写。`tv-sync --tv-project <项目> --gate-all` 把一个项目的对照全部重判。
- 只 `UPDATE` 那四列，值一样的行一次写，结论没变的只刷新 `gate_at`。对照本身的列（`match_kind` / `version_id` / `score` /
  `candidates` / `updated_at`）一个不碰，补录的、人定过的对照照旧钉着。
- 飞书里删了的：缺席满 36 小时才记 `withdrawn`（同改稿差异那一步的宽限），不满的留着上一晚的结论。
- 来源（`origin`，只是标签，不参与结论）：对上了写作台版本的是 `desk`（标题对上的要包含度到 0.30，不到的记 `unclear`），
  `edited` 是 `desk_edited`，那一版晚于发布的（`lag_days < 0`）是 `copied_back`。对不上的（`ingested` / `unmatched`）看它和
  **发布那天及之前**就在写作台里的文字的四字串重合（`tvlink.prior_overlap`：存过档的版本加没被查重打回的底稿，按北京日历日，
  往前 30 天）：不到 0.15 是 `elsewhere`，其余 `unclear`。对照上存着的 `score` 不能直接拿来定——它把发布之后才存进写作台的
  那版也算上（把发出去的帖抄回来存一版，`score` 就接近 1）；两个数都有时取小的。重合量过一次就记在 `gate_reasons.overlap`
  里、之后沿用，不每晚重量：发布之前有什么不会再变，而对照索引会变。⚠️ 老对照第一次量的时候，45 天以前的底稿已经不读、
  改过稿的 item 索引里只剩最新那版，量出来偏低——老帖里的 `elsewhere` 会比实际多一点；020 之后新发的帖没有这个问题。这晚量重合的时间用完、还没量的行，
  结论照存、来源先记 `unclear`，`gate_reasons` 里带 `"overlap_pending": true`：带着它的行不管帖多老、结论定没定，第二晚都还在
  范围里，量上了这个键就没了（没有它的话，60 天以前的帖第一晚没量上，之后永远不进范围）。这晚查重底稿没读出来
  （一时的故障，`snapshots.error` 有值）也一样：结论照判，重合整晚不量、都记成欠着的——拿缺了底稿的索引量出来的数会被
  记下来一直沿用。欠着的行来源一律 `unclear`，不拿对照上的 `score` 单独定「别处写的」。量的时候把帖那一刻的文字指纹一起记下
  （`gate_reasons.overlap_fp`，`tvlink.text_fp` 的 16 位，不是文字）：补录的帖正文后来在飞书里改了（对照是钉住的、不重对），
  这晚读到它、正文那一半指纹对不上，就进范围重量；只改了标题、标点、话题的，或者只是写作台这边的索引变了，不重量。
  正文变过的行同时记 `"score_stale": true`、一直带着：对照上的 `score` 是对着旧文字算的（钉住的对照不改它），之后定来源
  不再拿它和重合取小的，只看发布前的重合。
  代价：量过重合的对不上的行各带各的指纹，第一次判的时候一行一次 UPDATE（最大的项目约 800 行，在这一步的 120 秒里；
  时间用完没写的留到第二晚、排在最前）；之后结论没变的行照旧合成几次只刷新 `gate_at` 的 UPDATE。
- 结论（`gate`）按先后：`withdrawn` → `hold`（没有发布时间 / 排期在后面 / 正文还是空的 / 合成数据——都是「还没到齐」；
  发出去的短帖有字就照走后面几步。正文有没有看 tv-sync 从 `raw_content` 拆出来的那段，不看 `truth_vault.notes.body`）→ `fail`（`not_clean` 就是 `priors.is_clean` 说不干净；
  `risk` = tier 风控；`efficacy` = TV 存的 `efficacy_promise` 答案是「是」）→ `unsure`（那一题还没有答案）→ `pass`。
  `gate_reasons.reasons` 把成立的原因都列上，各处按原因决定挡不挡：写作台的两处六个原因都挡（`postgate.BLOCKS_DESK`），
  教训卡不看 `not_clean`（`postgate.BLOCKS_CARDS`，D-133 第 1 条）。
- 笔记的状态列、`efficacy_promise` 的答案、投流事件三样任何一样读不到，这个项目这晚整步报错、一行不写。投流事件平时
  用进程里缓存的那一份（`priors.paid_boosted`）；缓存里拿不到（读挂之后 5 分钟的退避里）时这一步自己直接再读一次，
  所以一次读挂不会让同一晚后面的 TV 项目都不判。
- 结论写到一半挂了：打出来的「改了 N」是真写进去的行数；结论没变的行这晚不刷新 `gate_at`（TV 的灯靠它看出这一晚没判全）。
- 这一步只记、不拦：结论写在对照上，读不读它由各处自己的开关定（写作台的 working 标题和起量帖参照、TV 馆员的筛选；
  当初开关都默认关、等看过三晚的分布再开，写作台这边 11-16 起默认开，见下面「读的一方」，TV 馆员的开关在 TV 那边）。
  开关没开、或者这一行还没有结论时，各处的行为和没有闸时一样。

**第一晚和重判。** 跑完 020 的第一晚不用带任何参数：从没判过的行本来就都在范围里，所以全部对照（11-12 是 3,711 行）当晚
判一遍，之后每晚只判近 60 天的和还在等的。预期第一晚（11-12 按同一套判法在库里数的，差几行算对得上）：`pass` 约 3,013 /
`fail` 约 445 / `hold` 约 172（144 没有发布时间、14 排期在后面、11 合成、3 正文是空的）/ `unsure` 12 / `withdrawn` 69。
`hold` 要是多出一截（最初「正文不到 50 个字」的口径下是 388），就是有一批已发的帖被放着了，先查再开读的一方的开关；
开 TV 馆员那个开关之前另看它 `/health` 的 `select.return_gate.would_drop`。改了判法、或者想把老帖按新口径重来一遍：
`python -m deskcore.cli tv-sync --tv-project <项目> --gate-all`（或 `--all --gate-all`），照常同步、最后一步把这个项目的
对照全部重判。`--dry-run` 不跑这一步。

**读的一方：一个开关，2026-11-16 起默认开**（aw#163 把 `config.py` 的 `RETURN_GATE_ENFORCE_DEFAULT` 从 `"0"` 改成
`"1"`；`config.RETURN_GATE_ENFORCE`，详见 `docs/deskcore.md` §3.30）。不用配任何环境变量。**紧急关**：服务上设
`RETURN_GATE_ENFORCE=0`、重启，不用回滚代码。

| | 关着（11-16 之前；或者设了 `RETURN_GATE_ENFORCE=0`） | 开着（11-16 起的默认） |
|---|---|---|
| 简报的 working 标题 | 同没有闸时（只按 `priors.is_clean` 筛） | 再去掉闸判过、没放行的（承诺功效 / 删了 / 功效题没答 / 暂缓 / 风控） |
| 发牌卡上的起量帖参照 | 同没有闸时 | 同上；被挡的帖照旧算进「前一成」的门槛，别的帖不会因此补进来 |
| 简报的「最近发出去」标题、标题字数那一句 | 只有挂在本项目名下的对照 | 这个写作台项目对着的 TV 项目的全部对照（兄弟项目发出去的也看得到）；**不过闸** |
| 查重、指纹库、配比、起量标签和计数、`project_now`、`draw-report` | 不变 | 不变 |
| 正负例 | 补录副本不回（不看开关，11-12 起） | 同左 |

- **不用配环境变量。** 默认值写在代码里（`config.py` 的 `RETURN_GATE_ENFORCE_DEFAULT`，11-16 起是 `"1"`，aw#163；之前是
  `"0"`）。关着、或者开着但 020 没跑、或者开着但那几列这次读不出来，简报和发牌同没有闸时一字不差
  （`tests/test_return_gate_readers.py` 整块比）。
- **怎么开（历史：11-16 已照这一条开了，下面是当时的步骤，留着备查）**：020 跑过、tv-sync 的「回流闸:」那一行连着
  三晚都在、分布和预期差不出几个点（近 45 天的帖：`fail` 8–13%、`withdrawn` 4–9%、发出三天以上的帖里 `unsure` 不到 3%；
  11-12 排练是 10% / 7% / 1%），就提一行的 PR 把 `"0"` 改成 `"1"`，合并、部署。TV 馆员那边是它自己的开关，同一时间开。
  三晚的数用下面这句看（只读；开了之后想看分布也用它）：

  ```sql
  select gate, count(*), round(100.0 * count(*) / sum(count(*)) over (), 1) as pct, max(gate_at)
    from autowriter.tv_note_links l join truth_vault.notes n using (note_id)
   where n.publish_time >= now() - interval '45 days' and n.publish_time <= now()
   group by 1 order by 2 desc;
  ```

  11-13～11-15 三晚的实测和 11-16 定开的经过在 `docs/deskcore.md` §3.30「怎么开」末尾。
- **要临时关（紧急开关）**：服务上设 `RETURN_GATE_ENFORCE=0`、重启；不用回滚代码。去掉这个变量、重启，就回到默认的开。
  tv-sync 那一步不看这个开关，照常每晚记。
- **开了之后怎么验**（只读）：working 里不该有被挡的帖。下面这句列的是「够格进 working、却被闸挡着」的篇数，开着时这些帖
  不会出现在任何简报的 working 一栏里；发牌那边看 `angle_ledger` 里 `dims->'_draw'->>'ref'` 指到的帖有没有被挡的（应为 0，
  项目块两小时一建，刚开的两小时里可能还有旧的）：

  ```sql
  select l.tv_project_id, count(*)
    from autowriter.tv_note_links l join truth_vault.notes n using (note_id)
   where l.gate in ('fail', 'unsure', 'hold', 'withdrawn')
     and n.publish_time between now() - interval '30 days' and now() - interval '3 days'
     and (n.tier in ('爆', '大爆') or n.comments_count >= 20)
   group by 1 order by 1;

  select count(*) from autowriter.angle_ledger a
    join autowriter.tv_note_links l on 'note:' || l.note_id = a.dims->'_draw'->>'ref'
   where a.drawn_at >= now() - interval '7 days' and l.gate in ('fail', 'unsure', 'hold', 'withdrawn');
  ```

- **兄弟项目能多看到多少**（11-12 只读，近 30 天，简报的窗口）：BJS_phase2 里写手在写的那个项目 24 → 136 个发过的标题
  （working 候选 0 → 3），它的补录目标 112 → 136；HATHERINE_phase1 的 7 个、TUGE_phase1 的 9 个非补录目标项目 0 → 43 / 0 → 71
  （这 16 个近 45 天没人写）。SPX_phase1、XIWU_phase2 只对着一个写作台项目，不变。45 天的数和量法在 §3.30。
  一个写作台项目只看得到 `tv_project_map` 里它对着的 TV 项目的帖；想让某个项目不并（比如它其实不该对着那张表），
  改的是对照表（`tv-map`），不是开关。

**对不上的旧对照补分数（一次性，可选）。** `tv-sync --all --rescore-misses [--rescore-days 60] [--dry-run]`：给
`ingested` / `unmatched`、`score` 还空着的对照补上「和写作台的稿子最像到什么程度」（11-11 之前补录的三千多行都是空的），
只写 `score` 一列，不同步、不依赖 020。回流闸定来源**不等它**：那一步自己量「和发布前写作台里的文字的重合」
（`tvlink.prior_overlap`，发了之后才抄回写作台的那版不算），记在 `gate_reasons.overlap` 里。

### 1.15 `019_dedup_gin_first` —— 查重取候选先走四字串的索引（2026-11-11，W-21 / AU-F08，**生产库已执行，11-23 只读核过**：负责人 11-12 跑的）

历史多的项目里查重慢：两条查重函数取候选时按项目把历史指纹逐行比一遍，四字串的 GIN 索引轮不上。11-11 生产库最大的
项目（1,163 条指纹）10 篇一组 3,677 毫秒，而一组稿子在查重、入库前重查、入库写指纹三处各付一次。019 只换
`deskcore_check_drafts` 和 `deskcore_commit_fingerprints` 里取候选的那一步（先按四字串从全库取、再筛项目），候选集和结论
不变，**不碰数据**。为什么非得是 `MATERIALIZED` 加 `(SELECT ng)`、量过的数，见 `docs/deskcore.md` §3.27 和迁移文件头。

**顺序。** 代码不依赖它（Python 没改，签名和返回列没动），先于或后于部署都行；没跑之前一切照旧。
① SQL Editor（`postgres`，函数属主）跑 `019`。② 验收（SQL Editor，只读）：

```sql
-- 两行, 四个 true(先剥注释再查: 注释里也写着这两个词)
select p.proname,
       regexp_replace(p.prosrc, '--[^\n]*', '', 'g') like '%cand AS MATERIALIZED (%'        as gin_first,
       regexp_replace(p.prosrc, '--[^\n]*', '', 'g') like '%f.ngram_hashes && (SELECT ng)%' as array_hidden
  from pg_proc p join pg_namespace n on n.oid = p.pronamespace
 where n.nspname = 'autowriter' and p.proname in ('deskcore_check_drafts', 'deskcore_commit_fingerprints');

-- 拿最大的项目最近 10 篇的 sketch 调一次线上函数(STABLE, 一行都不写), 看最后一行 Execution Time:
-- 这个数跟着最近 10 篇的长短走: 11-11 那一组跑 019 之前 3,677 毫秒、照新写法 341 毫秒; 11-12 最近 10 篇里有 5 篇长稿,
-- 之前约 7 秒、照新写法约 1.3 秒。跑完在 3 秒以内就是走上了 GIN
explain (analyze, costs off, timing off)
select r.idx, r.best_j
  from (select project_id from autowriter.draft_fingerprints
         group by project_id order by count(*) desc limit 1) p
 cross join lateral (
       select jsonb_agg(jsonb_build_object('opening_hash', '',
                                           'ngram_hashes', to_jsonb(t.ngram_hashes))) as j
         from (select f.ngram_hashes from autowriter.draft_fingerprints f
                where f.project_id = p.project_id and array_length(f.ngram_hashes, 1) is not null
                order by f.created_at desc limit 10) t
       ) d
 cross join lateral autowriter.deskcore_check_drafts(p.project_id, d.j, 15) r;
```

③ `doctor` 里 019 那一行是 `unprobeable`（PostgREST 读不到函数体，同 `008` / `016`），不算红；它给的就是上面第一句。
④ 下一批存档之后看 `commit_parts_ms` 的 `gate` 和 `fingerprints`（`docs/deskcore.md` §3.8 第二条查询）：历史多的项目应从
每篇约 0.4 秒降到 0.1 秒上下（长稿候选多，每篇 0.2～0.3 秒也正常：剩下的时间花在逐条算重合上，019 不动这一步）。

**第二句还在 3 秒以上**，说明计划器没走 GIN。结论不受影响，只是没变快；退回原来的写法：SQL Editor 里整个重跑
`008_embedding_model_isolation.sql`（`deskcore_check_drafts` 回到 008 那一版），再只跑 `005_deskcore_containment.sql` 里
`CREATE OR REPLACE FUNCTION autowriter.deskcore_commit_fingerprints(` 到它的 `$$;` 那一块。别整个重跑 `005`：它会先 DROP
`deskcore_check_drafts`、建回没有按模型过滤的那一版，跑完还得再跑一遍 `008`。

**要知道的。** 二三十条指纹以下的小项目每篇多 10~20 毫秒（GIN 的钱跟全库命中的行数走，不跟项目走）；全库涨到几万行
时再看一次这一步。生产库的函数体和仓库里的只差注释（11-11 剥掉注释、压掉空白之后 md5 相同），跑完 019 连注释也一致了。

### 1.14 `018_draft_snapshots` —— 查重时记下底稿，tv-sync 拿飞书的帖来对（2026-10-29，W-38）

写手没有「存档」这一步（D-120）：稿子写完贴进飞书，写作台自己按内容对回来。可写作台的稿只在模型调了 `score_drafts`
时才进库；没调的那几轮（10-28 TUGE一轮 10 张牌），发出去的帖只能被补录成副本——牌不销、没有改稿差异，TV 的角度台账灯
还把它算成「发了牌没写」。018 建 `draft_snapshots`：`check_drafts`（每篇必过的硬闸）每查一篇记一行，不进指纹库；
tv-sync 对不上写作台版本的帖先拿底稿对，对上了转成真的版本（规则见 `docs/deskcore.md` §3.7「查重底稿」）。

**顺序（先迁移、再代码）。** 018 本身可降级，但同一次部署已经不再催模型存档（给模型的话改成「没存上的稿子发出去以后写作台会自己对回来」）：
代码先上线、018 没跑的那段时间，只查了重的稿子发出去会被补录成副本（终态，再也认不回）。① SQL Editor 跑 `018`（只建表，旧代码不碰它）。
② 验收（SQL Editor）：

```sql
-- 一行: draft_snapshots, RLS 开着
select relname, relrowsecurity from pg_class
 where relnamespace = 'autowriter'::regnamespace and relname = 'draft_snapshots';
-- 授权: service_role 有, anon / authenticated 没有(存的是稿子全文)
select has_table_privilege('service_role', 'autowriter.draft_snapshots', 'SELECT'),
       has_table_privilege('anon', 'autowriter.draft_snapshots', 'SELECT'),
       has_table_privilege('authenticated', 'autowriter.draft_snapshots', 'SELECT');
```

③ 合并（自动部署），`doctor` 里「表 draft_snapshots」applied。④ 第一次有人在写作台查重之后：

```sql
select count(*), count(angle_key), count(distinct check_id) from autowriter.draft_snapshots;
```

三个数都 > 0、`count(angle_key)` 接近 `count(*)`（模型查重时带了 `angle_key`；带得少说明模型没把牌带到查重这一步，发出去以后
对得上、但销不了牌）。⑤ 下一次 tv-sync（14:00 UTC）的日志里每个 TV 项目多一行「查重底稿(W-38): N 篇帖对上了没存档的底稿,
转成版本 M …」（没有对上的就不打）；出错的打 ⚠️ 并退出码 1，一时读不出底稿的那晚对不上的帖**不补录**（记 unmatched，明晚再对；
缺权限 / 缺列这种配置问题照旧补录）。`--all` 跑完多一行「查重底稿: 删了 N 行超过 60 天的」（有才打）。同一晚改稿差异那行的「对照补上 lag」
会多出一批：以前按 UTC 日期记成 −1、按北京日是 0 的对照（10-29 估计 26 条），改回来之后它们的差异进下一份摘要。

想先看会转哪几篇，用 PR 分支、cron 服务的环境跑一次只算不写的预演：

```bash
python -m deskcore.cli tv-sync --all --dry-run
```

### 1.13 `017_tv_link_text_fp` —— tv-sync 核对已对上的对照的 TV 正文（2026-10-27，W-34，生产库已执行，10-27 核对）

有版本的对照以前每晚记 `already_linked`、不再看 TV 的正文。运营在飞书里把一篇整篇换成另一篇（`note_id` 不变），对照、写回 TV 的
`source_autowriter_*` 和改动差异就一直挂在原来那版上（D-129：BJS_phase1 14 条；10-27 还有 SPX_phase1 / TUGE_phase1 各 1 条）。
`--rematch` 也救不了：写回过 TV 的对照一重对，就走 TV 的 lineage 分支对回同一版。017 加 `tv_note_links.tv_text_fp` 和
`deskcore_tv_clear_lineage`；代码每晚只核指纹变了的对照，整篇换了的按内容重对，挪之前先撤回 TV 里我们自己写的那一对。
规则见 `docs/deskcore.md` §3.7「正文换了」。

**顺序（不能换）。** ① SQL Editor（`postgres`，函数属主）跑 `017`。只加东西，旧代码不读它。② 验收（SQL Editor）：

```sql
-- 一行: tv_text_fp
select column_name from information_schema.columns
 where table_schema = 'autowriter' and table_name = 'tv_note_links' and column_name = 'tv_text_fp';
-- []
select autowriter.deskcore_tv_clear_lineage('[]'::jsonb);
-- 授权: true / false
select has_function_privilege('service_role', 'autowriter.deskcore_tv_clear_lineage(jsonb)', 'EXECUTE'),
       has_function_privilege('anon', 'autowriter.deskcore_tv_clear_lineage(jsonb)', 'EXECUTE');
```

③ 用 PR 分支、cron 服务的环境跑一次只算不写的预演，**看清会挪哪几条再合并**：

```bash
python -m deskcore.cli tv-sync --all --write-tv --dry-run
```

每个 TV 项目多一行「正文核对」和 `↻ note_id: 旧判定 旧版本 → 新判定 新版本 (重叠 x)`：预演和超上限时**每一条都列**，平时最多 10 条
（多出的报「另有 K 条」）。首晚绝大多数对照只是第一次记指纹（10-27 估计约 500 条）；这些对照的改动差异也按现在的正文重算一遍
（同一版，`computed_at` 不动、不重放摘要），所以首晚「改动差异」那行的重算数是几百，之后每晚只有改过字的那几条。只该出现 W-34 查到的那几条；出现别的，先别合并，或者在 cron 服务上设 `TV_SYNC_RELINK_MAX=0`
（只记指纹、只报不挪、差异先隔离，退出码 1），第二天看清单再放开。④ 合并（自动部署），`doctor` 里 017 两项 applied。

**一晚之后验收：**

```sql
-- 有版本、不是 ingested、还没记指纹的: 只该剩飞书里已删的那些(016 之后不再读, 不核)
select count(*) from autowriter.tv_note_links l
 where l.version_id is not null and l.match_kind <> 'ingested' and l.tv_text_fp is null
   and not exists (select 1 from truth_vault.v_notes_vanished v where v.note_id = l.note_id);   -- 0
-- 挪过的: candidates 第一条是 W-34 的备注
select note_id, match_kind, version_id, candidates->0->>'note' from autowriter.tv_note_links
 where candidates::text like '%W-34%' order by updated_at desc;
```

**cron 退出码 1、日志里出现这几种时：**

- `⚠️ 正文整篇换了的有 N 条, 超过每晚上限 M`：一条都没挪，差异已隔离。先 `tv-sync --tv-project X --write-tv --dry-run` 看清单；
  是运营把一张表挪作他用（BJS 那种）就照 D-129 的路子由人处理，确实都该挪就手动跑一次
  `TV_SYNC_RELINK_MAX=N python -m deskcore.cli tv-sync --tv-project X --write-tv`。
- `⚠️ 撤回 TV 旧血缘失败`：库 / RPC 出错（或 `service_role` 没有这个函数的 EXECUTE，看 `doctor`；017 没跑的话更早就整个项目 ❌ 了）。
  一条都没挪，差异已隔离，修好后下一晚自己挪。撤回之前那几条对照已标成「没回填过」，哪一步断了，回填都会把对照现在那一版补回 TV。
- `⚠️ TV 里的血缘已经不是我们写的那一对`：TV 那两列被别人改过（或 item 对不上）。没挪；到 TV 里看那一行，确认后人工处理。
- `⚠️ 正文指纹没记上`：只是下一晚再核一遍，结论一样。改过字的差异这晚没算成时，指纹也先不记（日志「指纹先不记」），下一晚再核、再算。

`tv_lineage`（TV 自己带的来源）正文整篇换了：不挪、只在日志里报（不改退出码），差异隔离，要人看。

**外部审计 11-02 F04（2026-11-02）：只有标题一样的旧对照。** 标题档以前不看正文，生产库 124 条 `title_exact` 里 2 条是标题一样、
正文不像的（SPX_phase1 那条 0.063、TUGE_phase1 那条 0.076，写作台那版都有完整正文；都回填进了 TV，TUGE那条的改动差异是
2697 → 188 字）。不用单独跑什么：tv-sync 每晚把存着的包含度不到 0.30 的 `title_exact` 再核一遍（连着的那一版不是 best 了也去库里
取），正文确实不像的走 W-34 挪对照那条路——要 `--write-tv`（cron 带着）、受 `TV_SYNC_RELINK_MAX` 上限，日志「正文核对」那行多一个
「只有标题一样、正文不像 N」，样本行的原因是「只有标题一样、正文不像(F04), 已按内容重对」。挪完记 `ambiguous`、等人看 7 天
（`TV_WEAK_TITLE_GRACE_DAYS`），满了没人判就补录（W-40 已经把这两条的文字记在原来那版名下的话，补录会按「指纹库里已有」跳过、
记 `unmatched`——文字还在指纹库里，查重照样看得见）。部署后第一晚验收（SQL Editor）：

```sql
-- 标题档连着、包含度不到 0.30、写作台那版有正文的(只有标题的稿不算): SPX / TUGE那两条不该再在里面; 剩下的只该是笔记正文
-- 太短的(不到 15 个四字串, 只有标题 / 一两句) —— 那种正文没得比, 照旧认标题
select l.tv_project_id, l.note_id, l.score from autowriter.tv_note_links l
  join autowriter.versions v on v.id = l.version_id
 where l.match_kind = 'title_exact' and l.score < 0.30 and length(coalesce(v.body, '')) > 20;
-- 挪走的那两条: 不再连着版本, 候选里有 F04 的备注; TV 的血缘清了、差异降回旧口径(diff_rev 0)
select l.note_id, l.match_kind, l.version_id, l.candidates->0->>'note' note, d.diff_rev
  from autowriter.tv_note_links l left join autowriter.tv_edit_diffs d using (note_id)
 where l.candidates::text like '%F04%' order by l.updated_at desc;
```

第一个查询第二晚还有那两条：多半是那一晚没挪成（日志里有「没开 --write-tv」「撤回 TV 旧血缘失败」「超过每晚上限」），看日志处理；
想先看会挪哪几条，跑 `python -m deskcore.cli tv-sync --tv-project X --write-tv --dry-run`（也可以加 `--rematch`，整个项目按内容重对）。
等人看的那些：`select note_id, candidates from autowriter.tv_note_links where candidates::text like '%weak_title_since%' and match_kind = 'ambiguous'`；
人看完确认对不上就 `tv-resolve --note … --ingest`，不处理的 7 天后自动补录。

**AU-F02b（2026-12，TV D-173 第 7 条）：改指之前配上的对照重对一次。** 运营在飞书里把一行的发布链接和账号一起换成另一篇帖
（「改指」，D-173 第 1 条：同一次 UPDATE 同时改了 `publish_url` 和 `account_id`，链接去掉首尾空白之后前后都不空、不一样），
`note_id` 不变。改指之前配上的对照是按旧帖的文字配的，平时的同步重对不了：补录的（`ingested`）是终态，字没变的按内容的对照每晚只记
`already_linked`。12-01 生产库只读数：这样的对照 12 条，和 D-173 第 7 条记的一样（补录的 10 条：HATHERINE 3、SPX 1、TUGE 4、
XIWU_phase2 2；按内容的 2 条：SPX `body_exact` 1、TUGE `title_exact` 1）。TUGE 那条 `title_exact` 的 `updated_at` 晚于改指 5 个多小时，
但那不是重对：那一晚补 lag 那一步（`store.tv_links_set_lag`，只改 `lag_days`，也推 `updated_at`）写的，回填标记
`synced_to_tv_at` 还早于改指 1,000 多小时（tv-sync 每次重写对照都会把它清空、当晚回填时再标），所以照样挑。

tv-sync 每晚先挑：有版本、是按内容的四种或补录的、不是人定的（candidates 里没有 D-xxx / 人工判定）、这篇在 `truth_vault.audit_log`
里最后一次改指（`occurred_at` 不带时区，按 UTC 读）之后对照没重写过——对照的 `updated_at` 早于改指，或者是按内容的、回填标记
`synced_to_tv_at` 早于改指（补 lag 只推 `updated_at`，见上）。补录的只看 `updated_at`（补录的不回填、也不补 lag）。挑法的边界：
按内容的对照要是改指之后被补了 lag、又从来没回填过（`synced_to_tv_at` 是空的；cron 带 `--write-tv`，正常不会这样），就挑不出来。
所以挑上了、这晚没定下来的（dry、超上限没挪成、没正文、原来那版取不到）这晚不往库里补 lag（算改稿差异时照样按这晚算出的 lag 判：
连着的那版是发布之后才存的，差异照常降回旧口径、不写新的，和不开的晚上一样），等定下来那晚再补；挪了的、重对过定了不挪的
照常补（codex review on aw#197）。同样的道理，只靠回填标记挑出来的（`updated_at` 不早于改指），apply 挪的时候不先标成没回填：
撤回 TV 旧血缘失败的话，标记原样留着，下一个 apply 夜照样挑出来再挪；撤回在库里提交了、客户端却报错的，TV 那两列已经空了，
下一个 apply 夜不用再撤、直接挪到对的那版（中间 dry 那晚也不会把错的那版回填回去）。靠 `updated_at` 挑出来的照 W-34 先标。再按现在的正文重对（原来那版不在索引里时多取的那份正文只给重对用，平时那几步看不到它）：

- 补录的：重对出按内容的四种之一、对上一个写作台版本才挪，直接连上那一版（不进补录名单、不让底稿再看一遍）；对不上就一行不写，
  F07（补录的帖改过字）照旧核。
- 按内容的：同 `--rematch`——还对回原来那版（或原来那版在分不出的候选里）就不挪；原来那版不在对照索引里、取不到正文或正文还是那一篇
  也不挪；要挪的走上面 W-34 那条路（每晚上限 `TV_SYNC_RELINK_MAX`，我们写回 TV 的旧血缘先撤回，要 `--write-tv`，cron 带着）。
- 挪走的那条在 candidates 第一条记「AU-F02b 日期: 改指之后重对 (原来 判定 版本前 8 位)」，不带决策号，不会钉死对照；回流闸这晚把它
  重判一遍（发布早于 60 天也判）；这晚回流闸出错或到了上限没判成的，之后每晚只要存着的来源和对照对不上（比如补录的挪成了
  body_exact、来源还记着 elsewhere）就接着进范围，判成为止（不另记标记；12-08 生产库判过的 4,035 行里这样的 0 行）。补录的挪走之后，补录时建的那一版还留在指纹库里——那些字确实发出去过，留着无妨。

**开关**：环境变量 `TV_SYNC_RECHECK_REPOINTED`（cron 服务上设，同 `TV_SYNC_RELINK_MAX` 的先例，不改启动命令；命令行
`--recheck-repointed` 比它优先）：

| 值 | 做什么 |
|---|---|
| 不设 / `dry`（默认） | 读 audit_log、挑、重对，只报：日志每个 TV 项目多一行「改指重对(AU-F02b, 预演, 一条都不挪): 改指之前配上的对照 N 条, 会挪 X, 不挪 Y」，会挪的每一条都在「正文核对」下面列一行 `↻ … AU-F02b 预演`。一行都不因它多写；挑上的那几条这晚不补 lag（见上），只会少写 |
| `apply` | 真挪（规则见上） |
| `off` | 一行 audit_log 都不读（同合并之前） |

**顺序**：① 合并部署之后第一个 cron 夜（14:00 UTC）默认就是 dry，什么都不用设，第二天读日志（只读这一行和 ↻ 样本，只记数）。
② 一条都不会挪：不用 apply，把读数记进 TV（D-173 补、OPEN-ITEMS AU-F02b）就结束。③ 有会挪的、人看过清单都该挪：在 cron 服务上设
`TV_SYNC_RECHECK_REPOINTED=apply` 跑一晚（会挪的加上那晚 W-34 要挪的超过 5 条时，同一晚再设 `TV_SYNC_RELINK_MAX=N`，日志预演那行
会提醒），第二天看日志「挪了 N」和下面的 SQL，然后删掉这两个变量（回到 dry）。不想每晚多读一次 audit_log 就设 `off`。
读不到 audit_log 或对照的 `updated_at`（权限 / 网络 / 语句超时）：日志「⚠️ 改指重对(AU-F02b, …)没做」，这晚不重对、别的照常，
明晚再读。dry（每晚的默认）退出码不变——一直读不到的原因不该让每晚的 cron 都红；一直读不到就设 `off`，再查原因。apply 那晚退出码 1
（要挪的那晚没挪成，要人知道）。

验收（SQL Editor，只数）：

```sql
-- 改指重对挪走的: candidates 第一条是 AU-F02b 的备注
select tv_project_id, match_kind, count(*) from autowriter.tv_note_links
 where candidates->0->>'note' like 'AU-F02b %' group by 1, 2 order by 1, 2;
-- 还挑得出来的(同代码的挑法; dry 一行不写: dry 夜之后还是选上的全部 = 会挪的 + 不挪的; apply 夜之后 = 选上的减去挪了的)
with rp as (
  select a.row_id as note_id, max(a.occurred_at) as last_rp
    from truth_vault.audit_log a
   where a.schema_name = 'truth_vault' and a.table_name = 'notes' and a.operation = 'UPDATE'
     and a.changed_cols ? 'publish_url' and a.changed_cols ? 'account_id'
     and btrim(coalesce(a.changed_cols->'publish_url'->>0, ''), E' \t\r\n') <> ''
     and btrim(coalesce(a.changed_cols->'publish_url'->>1, ''), E' \t\r\n') <> ''
     and btrim(a.changed_cols->'publish_url'->>0, E' \t\r\n') <> btrim(a.changed_cols->'publish_url'->>1, E' \t\r\n')
   group by a.row_id)
select l.tv_project_id, l.match_kind, count(*)
  from rp join autowriter.tv_note_links l on l.note_id = rp.note_id
 where l.version_id is not null
   and l.match_kind in ('body_exact', 'title_exact', 'fuzzy', 'edited', 'ingested')
   and coalesce(l.candidates::text, '') !~ '(?<![A-Za-z])D-\d{3}(?!\d)|人工判定'
   and (l.updated_at < (rp.last_rp at time zone 'UTC')
        or (l.match_kind <> 'ingested' and l.synced_to_tv_at < (rp.last_rp at time zone 'UTC')))
 group by 1, 2 order by 1, 2;
-- 12-01: HATHERINE ingested 3 / SPX body_exact 1 / SPX ingested 1 / TUGE ingested 4 / TUGE title_exact 1 / XIWU_phase2 ingested 2
```

### 1.12 `016_tv_notes_skip_vanished` —— tv-sync 不再读飞书里已删的篇（2026-10-26，I-22，生产库已执行，10-27 核对）

TV 的 `truth_vault.notes` 只增不删：飞书里删掉或挪去别的表的篇，TV 那一行留着，进 `truth_vault.v_notes_vanished`（D-103）。
009 版的 `deskcore_tv_notes` 不看这张视图，tv-sync 每晚把它们照样读回来重对：有补录目标时对不上的会被补录成副本，没有时每晚
重写一遍 unmatched（HATHERINE_phase1 6 条，每晚 14:00 UTC）。10-26 运营把 79 篇成人藻油从 BJS_phase1 的飞书表挪到新表
（TV 记为 BJS_phase2），BJS_phase1 那 79 行进了视图，其中 14 篇是 unmatched、有正文。016 让 RPC 不返回视图里的篇；
签名不变，Python 不改，删了的篇已有的 `tv_note_links` 一行不动。

**顺序。** ① SQL Editor（`postgres`，函数属主）跑 `016`。代码不依赖它，先后于部署都行。② 验收（SQL Editor）：

```sql
-- 两列都该是 true(doctor 报 unprobeable 时给的就是这句)
select p.prosrc like '%v_notes_vanished%' as skips_vanished,
       to_regclass('truth_vault.v_notes_vanished') is not null as view_present
  from pg_proc p join pg_namespace n on n.oid = p.pronamespace
 where n.nspname = 'autowriter' and p.proname = 'deskcore_tv_notes';
-- 授权没丢: true / false
select has_function_privilege('service_role', 'autowriter.deskcore_tv_notes(text,timestamptz,text,integer)', 'EXECUTE'),
       has_function_privilege('anon', 'autowriter.deskcore_tv_notes(text,timestamptz,text,integer)', 'EXECUTE');
-- 读出来的里面没有已删的篇: 必须是 0(各项目的行数随 TV 同步变, 只看这个 0)
select count(*) from autowriter.deskcore_tv_notes('BJS_phase1', null, null, 1000) t
  join truth_vault.v_notes_vanished v using (note_id);
```

第二晚 cron 之后：`select max(l.updated_at) from autowriter.tv_note_links l join truth_vault.v_notes_vanished v using (note_id) where l.match_kind = 'unmatched'`
不再往前走（HATHERINE_phase1 那 6 条不再被重写）。

③ **016 验收过了，才能打开有已删篇的 TV 项目的补录目标**（10-26：BJS_phase1 → `efe112d3`，10-23 暂时关的）。打开前再查一次，
这就是下一晚会被补录的篇数，必须是 0：

```sql
select count(*) from autowriter.deskcore_tv_notes('BJS_phase1', null, null, 1000) t
  left join autowriter.tv_note_links l using (note_id)
 where l.version_id is null;
```

打开之后的下一晚：`select count(*) from autowriter.tv_note_links l join truth_vault.v_notes_vanished v using (note_id) where l.match_kind = 'ingested' and l.updated_at > now() - interval '1 day'` 是 0。

**不要删**旧项目里已删篇的对照和副本（BJS_phase1 那 79 条对照、`efe112d3` 里 25 份补录副本）：TV 的
`check_angle_ledger_leak` 只靠 `match_kind = 'ingested'` 认副本，删了对照，副本就像真稿；已对上的对照带着已经回填进 TV 的血缘；
016 之后那 14 条 unmatched 不再被读，无害。

**新表那一边（BJS_phase2）** 是数据，不是迁移（本仓的 `tv_project_map` 从来不在迁移里种，一律 `tv-map add` 或 SQL Editor）：
成人藻油的写作台项目 `5ca1ab1e-0000-4000-8000-000000000009` 当补录目标；10-21 之前的成人稿写在 `5ca1ab1e-0000-4000-8000-000000000008`，所以它也挂一行、
**不带** `--ingest-target`，只参与对照。`465c66dd` 不挂（79 篇一篇都没对上它）。TV 先接上 BJS_phase2（映射合并、`truth_vault.projects`
有一行、首次同步），tv-sync 下一晚才有东西对。

```bash
python -m deskcore.cli tv-map add --tv-project BJS_phase2 --project 5ca1ab1e-0000-4000-8000-000000000008
python -m deskcore.cli tv-map add --tv-project BJS_phase2 --project 5ca1ab1e-0000-4000-8000-000000000009 --ingest-target
python -m deskcore.cli tv-sync --tv-project BJS_phase2 --dry-run     # 先看数: 最多 40 篇对上 efe112d3 里的原稿, 其余有正文的补录进 89d3e7aa
```

手边没有能跑 CLI 的环境（dry-run 跑不了）时换个检查点：两行先都不带补录目标（SQL Editor 里 `ingest_target = false` 插两行），
看一晚 `select match_kind, project_id, count(*) from autowriter.tv_note_links where tv_project_id = 'BJS_phase2' group by 1, 2` ——
对上的都该指向 `efe112d3`、`ingested` 是 0；再把 `89d3e7aa` 那一行改成 true。

以前在 BJS_phase1 下补录的那 25 篇不会对上旧副本（副本不进对照索引，A-02），会在 `89d3e7aa` 里再补录一份；旧副本留在 `efe112d3`。
这几个数都是**上限**：新表 Preflight 读到 76 行、有正文 70 行，而 BJS_phase1 挪走的旧行是 79 行（26 行没有发布时间和链接），
至少 9 行在新表里没有对应，「40 篇对上 / 25 篇再补录」只算挪进新表、正文没大改的那些（TV 侧配对见 TV OPEN-ITEMS I-22 ②）。

**评论按链接找帖（`comments_for` / `score_comments`）不走这个 RPC**，直读 `truth_vault.notes`，016 管不到。同一分支（I-22）里
`core._note_from_link` 先查 `truth_vault.v_notes_vanished`（`store.tv_vanished_note_ids`）：同一条链接有活的一行就用活的那行；
只剩已删的那行时照样用它定项目和取已有评论，回包带 `tv_note_vanished: true` 和一句说明；写手给的 `project_id` 不在那行旧项目的
映射里时不再 403，当作链接没找到、走贴正文那条路（照样过归属闸，旧行内容不回）；视图读不到时按原来的办法取（记 ERROR 日志）。
这是代码改动，**随部署生效，不依赖 016**。为什么要改：挪表后同一条链接在 TV 里两行、发布时间相同，原来按 note_id 取第一行，
`BJS_phase1_…` 排在 `BJS_phase2_…` 前面，写手在成人项目 `89d3e7aa` 下给这 79 篇里任何一篇写评论都会 403，不给项目则落到儿童项目、
用它的评论规则。部署之前，给这几篇写评论请贴正文 + `project_id`、不带链接。

### 1.11 `015_rule_compiles` —— 规则编译结果的缓存 + `compile-rules`（2026-10-20，D-121，生产库已执行，10-27 核对）

规则交给 Jev 的 `POST /compile_rules` 编成写后检查，结果按（规则 id, sha）存进 `autowriter.rule_compiles`；写手存档之后调
`check_rules` 按它逐篇查，只作建议（hard → 必须改，soft → 建议改，不拦存档）。设计见 `docs/deskcore.md` §3.11。

**顺序。** ① SQL Editor / `apply_migration` 跑 `015`（幂等，**先于**代码部署——没跑时后台补编和 `compile-rules` 读缓存就失败、
不会去花编译的钱，`check_rules` 回 `status: error`、记 ERROR 日志，写手那边是这次规则没查成）；`doctor` 里「表 rule_compiles」applied。② 部署 deskcore，**服务上先设 `RULE_COMPILE_AUTO=0`**。
③ 先看数再编（跑的机器上要有 `JUDGE_URL` / `JUDGE_API_KEY`，dry-run 也查）：

```bash
python -m deskcore.cli compile-rules --all --dry-run     # 每个项目一行: 池子 / 已编过 / 要编几条, 一条不发
python -m deskcore.cli compile-rules --all               # 真编; 一批 ≤ 60 条, 最坏 6 分钟一批, 全部跑完要一阵
python -m deskcore.cli compile-rules --project <uuid>    # 只编一个项目
python -m deskcore.cli compile-rules --project <uuid> --force   # 已编过的也重编、覆盖(花钱; 只在 Jev 改了编译之后)
```

④ 跑完去掉 `RULE_COMPILE_AUTO`（Railway 改变量就重新部署，不用发版），后台补编打开时规则都已经在缓存里。⑤ 写手重新导入一次 skill（协议版本变了）。

⚠️ **后台补编开着的时候不要对线上跑 `compile-rules`，尤其是 `--force`。** 服务进程的后台补编和 CLI 不共用锁、看不见对方在编什么：
两边同时编同一个项目（或同一个 owner 的两个项目——global 规则在每个项目的池子里）时，同一条规则会发两遍、Jev 收两遍钱，upsert 把后到
的那份盖上去，数据里看不出来。要跑就照 ②–④ 先关再开。

dry-run 的数和真编同一个口径：`--all` 一次运行里 owner 的 global 规则只算 / 只发一次（`--force` 也是），「要编」合计就是真编要发的条数；
「池子」合计是各项目池子相加，global 规则按项目数重复算。没配 `JUDGE_*` / 没接 tv-map 的项目 dry-run 也报 ✗。

`✗` 的那一行看方括号里的状态：`not_configured`（这个项目没接 `tv_project_map`，补 `tv-map add`，或 deskcore 没配 `JUDGE_*`）/
`policy_blocked`（出境口径挡下，处方药没清出境）/ `timeout`（一批读超时，**后面几批不再发**——超时那批 Jev 多半还在编、照样计费；
`--all` 也就此停下，后面的项目一个都不试，`⏸` 那一行列着它们；等 Jev 恢复再跑一次）/ `unavailable`（连不上 Jev，包括 3 秒内没连上的
连接超时——请求没发出去、没花钱，`--all` 接着试下一个项目）/ `jev_mock`（Jev 回的是 `JUDGE_MOCK` 的假结果，一条没存：`JUDGE_URL` 指到
测试 / 本地的 Jev 了）/ `jev_failed` / `partial`（一部分规则没编出来，下面列着每条的原因；再跑一次只重编失败的那几条）。
没编出来的规则（带 error 的、整批 `jev_failed` 的）当场拆成每次 ≤ 3 条各重发一次（2026-11-11；被挡 / 读超时的不重发），报告里多一行
「没编出来的 N 条拆成每次 ≤ 3 条重发了一次, 又编出 M 条」；重发还失败的在服务日志里有一行 WARNING
`compile_rules: 拆小重发 … 还有 K 条没编出来(project=…): <归类>: <规则 id 前 8 位>`（归类是一个短词，不带规则原文）。
后台补编对**重发之后还是**编失败的规则 6 小时内不重编；Jev 生成端过载（原因里是「生成端调用失败：GeneratorHTTPError: HTTP 429 / 5xx」，504 / 524 除外）
没计费，只停 30 分钟（独立复审 on aw E）。
退出码：有项目没编成、或者因为读超时有项目没试，就是 1。之后不用再手动跑：`open_project` / `record_rule` / `check_rules` 会在后台补编
新增和改过的规则（每个项目同时一个线程、5 分钟冷却；任何一个项目读超时之后，整个服务进程 30 分钟内哪个项目都不发，`record_rule` 也不例外；
`RULE_COMPILE_AUTO=0` 可关）。

⚠️ **日志里有编译在跑的时候别重新部署 / 改变量**（Railway 改一个变量就重新部署）：后台补编是 daemon 线程，进程一退就被杀在半路，
那一批 Jev 照样编完、照样计费，结果没存，新进程会再发一遍、再付一次。看得见：每发一批有一行 INFO
`compile_rules: 发一批 N 条去 Jev 编译(project=…)`，跑完有一行 `rule compile (project=…): status=…`；发了还没有结束行的就是在路上
（一批最坏 6 分钟）。被打断了，退出时那个进程的日志里有 WARNING「后台补编被进程退出打断(project=…)」——不用手动补：新进程里那个项目
下一次 `open_project` / `record_rule` 会自己重编；要马上补，就照上面 ②–④ 先关 `RULE_COMPILE_AUTO` 再跑 `compile-rules --project <uuid>`。

**查 `rule_compiles` 的数**（SQL Editor）：

```sql
-- 每个项目: 规则池里几条规则有任何版本的编译结果、各是什么结论(按规则去重; 只数池子里的: confirmed、规则类、没静音、
-- 原文非空的项目规则; global 规则另算)
select m.project_id,
       count(distinct m.id) as rules,
       count(distinct c.memory_id) as compiled,
       count(distinct c.memory_id) filter (where c.result->>'verdict' = 'questions') as questions,
       count(distinct c.memory_id) filter (where c.result->>'verdict' = 'code') as code,
       count(distinct c.memory_id) filter (where c.result->>'verdict' = 'not_checkable') as not_checkable,
       max(c.compiled_at) as last_compiled
  from autowriter.memories m
  left join autowriter.rule_compiles c on c.memory_id = m.id
 where m.scope = 'project' and m.status = 'confirmed'
   and (m.memory_type is null or m.memory_type = 'rule')
   and (m.muted_until is null or m.muted_until <= now())
   and coalesce(btrim(m.content), '') <> ''
 group by 1 order by 2 desc;
-- 全表: 一共几行、几条规则有不止一个版本(改过原文 / 适用范围)
select count(*), count(distinct memory_id), count(*) - count(distinct memory_id) as old_versions
  from autowriter.rule_compiles;
```

⚠️ 上面第一条按规则去重了（一条规则改过原文会有好几行编译结果，旧 sha 的行故意留着），但仍然不核 sha：`compiled` 是「有任何一个版本的
结果」，各结论那几列也可能数到旧版本（同一条规则新旧两版结论不同时两列各算一次）。session 规则和静音的规则不在池子里，没算。
权威的数是 `compile-rules --dry-run` 的「已编过 / 要编」（它按当前原文算 sha）。查 `check_rules` 判出来的答案：TV 账本 `note_feature_answers` 里
`subject_type = 'aw_version' and run_tag = 'shadow-rules'` 的行（和存档那次的 `primary` 分开）。
2026-11-11 起只问评论 / 话题的规则题不发（`docs/deskcore.md` §3.11 步骤 3），这些题不再写账本；在那之前写进去的答案是对着一篇没有评论的
稿子判的（11-11 一个项目 15 版里 15 版的硬规则违反都是这种），校准时要排除。哪些题被拿掉看服务日志里「只问评论 / 话题」那一行（只有题号）。

**哪些规则写评论时会给（2026-11-11，`docs/deskcore.md` §3.24）。** 不只认「评论区：」开头：开头那一句（到第一个标点）的前 12 个字里有
「评论」、或者存的检查 `rule_payload.where` 里有 `comments` 的也算。写手问「这条怎么写评论时没给」：看 `record_rule` 当时回的
`given_when_writing_comments`，或者对那个项目调一次 `comments_for` 看 `comment_rules`；没给的把原文改成「评论区：」开头再记一次
（回包带 `muted_note` 的是这条正停用着，`set_rule_state` 的 unmute 恢复）。
开头只说评论的规则，存的检查按只查评论算：`memories.rule_payload.where` 里可能还存着 `body`（11-11 之前记的那一条），库里不改，
`score_drafts` 的 `rule_checks` 和 `my_rules` 的 `check` 都按 `["comments"]` 算——对账时以 `my_rules` 回的为准，不以库里那一列为准。
`where` 里没有 `comments` 的那种（2026-11-12 起）读的时候不改，库里是什么就是什么。

### 1.10 `014_tv_edit_diff_rev` —— 改动差异的口径版本（2026-10-20）

013 首晚 440 条差异里 125 条"改过"只差写作台稿子末尾那行 #话题（TV 里发出去的正文多半不带），品牌次数也跟着少一次。
`tvlink.edit_diff` 现在两边先去掉话题再比；`tv_edit_diffs.diff_rev` 记每行按哪一版口径（`tvlink.DIFF_REV`）算的。
tv-sync 把 `diff_rev` 过时的行按新口径重算（同一版不推 `computed_at`，每个 TV 项目每晚最多 500 条），`edit_digest` 只读当前口径的行。
SQL Editor / `apply_migration` 直接跑（幂等），**先于**代码部署。验收：`doctor` 里「tv_edit_diffs 的 diff_rev 列」applied；
下一晚 tv-sync 之后 `select d.diff_rev, count(*), count(*) filter (where d.changed) from autowriter.tv_edit_diffs d join autowriter.tv_note_links l using (note_id) where l.version_id is not null and l.match_kind in ('body_exact','title_exact','fuzzy','edited','tv_lineage') and (l.lag_days is null or l.lag_days >= 0) group by 1` 全是当前口径（`lag_days < 0` 的抄回行、降回 0 的行故意留在旧口径，见下一段，验收时排除）。
以后改 `edit_diff` 的算法就把 `DIFF_REV` +1，不用再加迁移。
`DIFF_REV = 2`（10-20）：写作台那版晚于发布的（`tv_note_links.lag_days < 0`，发了之后才抄回写作台）不再算差异。首晚 440 条里 212 条是这种，不是人改写作台的稿；它们的旧行停在旧口径上，不重算、摘要也不读（不删库）。以前对上时没记 lag 的对照（笔记那时还没有发布时间，或老代码对上的），tv-sync 在两边时间都有了时补上并写回 `tv_note_links`，补出来 < 0 的同样不算；`--rematch` 重对过的笔记只看重对后的对照。已经按当前口径算过、但对照现在不该算的差异行降回 `diff_rev = 0`（cron 日志的「改动差异」那行会带「对照补上 lag N 条 / 降回旧口径 N 行」；这两笔和写差异各写各的，哪笔失败就单独报一行 ⚠️、退出码非零）。差异行记的那一版和现在的对照不是同一版的（重对那晚差异没写成）也会重算，computed_at 记新时间。

### 1.9 `013_tv_edits` —— 改得多的同一篇也认 + 人在发布前改了什么（2026-10-19，D-120 / W-23）

tv-sync 多一档 `edited`（包含度 0.30~0.60 且领先第二名 ≥0.15），每条对上的笔记算一条改动差异写 `tv_edit_diffs`，
`open_project` 带 `edit_digest`（ack 之后一周内不再带；没 ack 就每次打开都带）、写手的模型归纳成规则建议，看完调 `ack_edit_digest` 写 `tv_edit_digest_acks`。W-33（10-30）：10-21～10-26 摘要给了 8 次只 ack 过 1 次，模型拿到就直接去发牌，所以摘要多了一句 `message`。2026-10-30 复审起摘要不挡写稿：`message` 原样放进开场（项目名之后），照常写完交付，归纳出的改法列在交付那条回复的末尾，发出那条回复之前就 ack（`rules_recorded=0`，不等写手回话），用户之后要记的 `record_rule` 记下再 ack 一次（`through` 不变）。`through` 只认摘要给出去的那个（某一行差异的 `computed_at`），猜的时间回 400、叫模型用同样的参数再调一次 `open_project` 拿回来。没有投递记录；周检用 Supabase 网关日志数 `tv_edit_digest_acks` / `tv_edit_diffs` 的读法还原。差异跟写稿的写作台项目走，不跟 TV 项目的补录目标走（W-39）。
SQL Editor / `apply_migration` 直接跑（幂等）。验收：`doctor` 里「表 tv_edit_diffs / tv_edit_digest_acks」applied；
下一晚 tv-sync 之后 `select match_kind, count(*), count(*) filter (where changed) from autowriter.tv_edit_diffs group by 1`
有数（第一晚会把以前对上的补算，每个 TV 项目最多 500 条）。⚠️ 没跑它之前 tv-sync 写 `edited` 的那一块会被旧 CHECK 拒；差异表读写失败时 tv-sync 照写对照、但退出码 1 并打「改动差异没写成」。
差异里除了删 / 加的句子，还有「还在但改了字」的句子对（`edited_sentences`，原句 → 改后）；摘要从上次看到的地方**从旧往新**每次最多 200 篇改过的，看不完的下一份接着给；`acked_through` 只往前走。

### 1.8 `012_review_via_agent_provenance` —— 经代理转述的人审分开记（2026-10-09，审计 A-01，生产库已执行，10-27 核对）

实查生产库：`autowriter.items` 里 `decision_source='human'` 的 32 行**全部**是 deskcore 的
`review_drafts` 写的，而且全落在模型自己的工具链里（check → commit → review → export，
距 commit 10~27 秒，没有一个人读得完稿子的窗口）。deskcore 不记成功的工具调用，库里分不出
「模型自己点了」和「用户说了全过、模型照实记」。协议和 docstring 都写着「用户没表态不许调」，
但服务端没有闸，也判不了。

迁移做三件事：`decision_source` 的 CHECK 多认 **`human_via_agent`**（工具从此只写它，`human`
留给 Streamlit 里真的点了按钮的路）；`items` 加 **`decision_note`**（用户原话，≤ 200 字，
工具参数 `user_words` **必填**）和 **`decided_within_s`**（距被审那一版 `versions.created_at` 的秒数，服务端算；不按批次，替换稿不换批）；
另建一条只盖 `human_via_agent` 的部分索引，006 那条 `human` 的不动。存量 32 行**不回填**。
幂等；SQL Editor / `apply_migration` 直接跑。验收：`doctor` 里「items 的 decision_note /
decided_within_s 两列」applied；`select decision_source, count(*) from autowriter.items group by 1`
里从此出现 `human_via_agent`。

⚠️ **没跑它之前 `review_drafts` 每条都报 `failed`**（写 `human_via_agent` 会被旧 CHECK 拒，
写两列会缺列；`db.update_item_status` 把报错翻译成"跑 012"）。Streamlit 不受影响。
⚠️ **TV 侧没接**：`sync_autowriter_decisions_to_prepublish.py` 只认恰好等于 `human` 的行，
`human_via_agent` 会被归成 `unverified`——要不要算人工反馈由 TV 的 DECISIONS 定。
协议正文 `protocol.md` 这次刻意没改（改它会换 `protocol_version`、逼全员重新导入 skill），
规则在工具 docstring 和 `commit_drafts` 返回的 `next_step` 里。

### 1.5 指纹库回填记录（2026-08-26）

只回填了**有实质调教痕迹的两个 owner**——按"调教笔记 + 记忆规则 + 人工决策 + 反馈"
四个维度筛，不按 items 总量：

| owner | 项目 | 有笔记的项目 | 笔记字数 | 记忆 | items | 已标注 | 人工决策 | 反馈 | 跑了吗 |
|---|---|---|---|---|---|---|---|---|---|
| `85f5f888` | 29 | **15** | **16,591** | **152** | 3,385 | 73 | 343 | 17 | ✅ |
| `afbaf84e` | 20 | 4 | 4,989 | **139** | 667 | 42 | **206** | **40** | ✅ |
| `b907ec9d` | 6 | 3 | 1,630 | 11 | 504 | 2 | 34 | 2 | ❌ 太薄 |
| 另外三个 | 6 | ≤1 | ≤460 | ≤1 | 18 | ≤1 | ≤3 | 0 | ❌ 全零 |

> ⚠️ **`afbaf84e` 只看 items 总量会被漏掉**：它的 items 只有 `85f5f888` 的五分之一，
> 但记忆 139 条几乎持平、人工决策 206 条、**反馈 40 条比对方的 17 条还多**。
> 按密度算它是调教最扎实的一个。筛选口径用错维度，就会把最该回填的那个丢掉。

**库那侧核过的形状**（不是看脚本自报的数）：

```
3,678 行 / 44 个项目
当前模型 3,671   来路不明 0   别的模型 0
向量维度 min = max = 768
重复 version_id 0        ← 中途掐断重跑过, 幂等没破
没有向量 7 条            ← 全部是标题为空的历史脏数据
```

**端到端（在 385 条历史的项目上，1.3–2 秒返回）**：

⚠️ **`fingerprint.deciding_signals` 是短路的**：`opening → title → ngram → contain`，
前面命中就直接返回。所以要证明"四路各自都能独立判死"，**必须让每一路都当过一次
`decided_by`**——只看信号值都算出来了是不够的，那四个数就算全是噪声，探针照样
全过。（codex review · aw#68 指出我第一版只证了两路就写了"四路各自在发言"。）

| 场景 | `decided_by` | 关键信号 |
|---|---|---|
| 原样照搬 | `opening` | 开头精确 ✓ |
| 近义改写标题 + **完全无关的正文** | **`title`** | **cos=0.9797**，J=0.0075，开头 ✗ |
| 只搬正文后半段（开头也不同） | `ngram` | J=0.498 |
| **从长稿中段截 110 字**（不含开头） | **`contain`** | **J=0.272 够不着 0.35 硬闸，包含度 100%（样本 97）** |
| 无关新稿（对照组） | — `pass` | J=0.003 / 包含度 0.01 |

最后一行就是 `migrations/005` 存在的全部理由：短稿整段照搬长稿时，**Jaccard 会被
长度差稀释**（0.272 < 0.35 的硬闸），只有包含度抓得住。这一路要是坏了，前三个探针
一个都不会红。

⚠️ **回填过程中撞出两个 bug，都已修**（见 §0 那条时间线的最后一项）：一条空标题
让整批 embedding 作废；修那条又把 `check_drafts` 的下推路径打崩成 500。前者靠日志
抓住，后者靠"验证部署有没有生效"的探针抓住。

**`003` 是唯一改数据的一个**，所以单独记：

- 跑之前存了快照表 `autowriter.versions_num_backup_20260826`（5,532 行，回滚 SQL 写在表注释里）。**确认无误之后可以 drop 它。**
- 先干跑（只 SELECT）：339 个 item 受影响 / 715 个版本行 / **实际会改 376 行** / 改完仍重复 **0** 对 / 未触碰却重复 **0** 对。
- 跑完实测：唯一索引已建、重复清零、行数 5,532 → 5,532、与快照相比改了 **376** 行（与干跑一致）。
- ⚠️ 单独验了一件事：**受影响的 339 个 item 里，"代表版本"（最大号那一行）被换掉的是 0 个**。重编号的排序键是 `(version_num, created_at, id)`，最大号仍是最大号——这正是 COR-004 要保住的东西。

跑完 `get_advisors(security)`：没有一条与本次迁移相关。报出来的 ERROR 全在 `public`
schema（dashboard 视图 / pipeline 表，既有问题）；`autowriter` 四张表的
`rls_enabled_no_policy` 是 INFO 且**设计如此**（deskcore 走 service_role 绕 RLS，
隔离由 `store.py` 显式执行，启用 RLS 无策略 = 对其它角色一律拒绝）。
**没有 `function_search_path_mutable`** —— 五个函数的 `search_path` 都固定了。

> ⚠️ 一个跑之前没料到的坑：`006` 里的 `ALTER TABLE items` **不带 schema 前缀**
> （它假定在 SQL Editor 里 `search_path` 已含 `autowriter`），而 Supabase 的
> `apply_migration` 用的是 `"$user", public, extensions`。好在 `public.items`
> **不存在**，所以那句会当场报错而不是改错表——但下次谁在别的环境跑，先确认
> `search_path`，或者在前面加一句 `SET search_path = autowriter, public, extensions;`。

以后不用手写这些 SQL：

```bash
python -m deskcore.cli doctor        # 只读; 逐个探测缺哪个、缺了会怎样、下一步跑什么
```

单项目体量（`backfill` 口径 = 每个 item 的**有版本的**那些，所以略小于 item 数）：

| 项目 | project_id | owner_id | backfill 应有 |
|---|---|---|---|
| WTG-No.3产品直给体验型 | `5ca1ab1e-0000-4000-8000-00000000000a` | `85f5f888…` | 385 |
| WTG-No.1某主播背书直给型 | `5ca1ab1e-0000-4000-8000-00000000000b` | `85f5f888…` | 375 |
| WTG-No.2某主播关键词占位型 | `5ca1ab1e-0000-4000-8000-00000000000c` | `85f5f888…` | 359 |
| WTG-No.4贴竞品P | `5ca1ab1e-0000-4000-8000-00000000000d` | `85f5f888…` | 315 |
| TXQ成分党 | `5ca1ab1e-0000-4000-8000-00000000000e` | `b907ec9d…` | 229 |
| RIO便利店调酒 | `5ca1ab1e-0000-4000-8000-00000000000f` | `b907ec9d…` | 104 |

owner 分布（只列前 8 位：本仓公开，完整 UUID 不进仓。配 `DESKCORE_KEYS` 时 `user_id` 一律填团队身份 —— 第一行 `85f5f888…`（在用的那几个项目都归它；按项目数认会认错，表是 08-28 的数），完整值从 Railway 现有那几行抄或用 `select distinct owner_id from autowriter.projects` 查，**别新造**）：

| owner_id | 项目数 | items |
|---|---|---|
| `85f5f888…` | 29 | 3,385 |
| `afbaf84e…` | 20 | 667 |
| `b907ec9d…` | 6 | 504 |
| 另外三个 | 6 | 18 |

---

## 2. 上线五步（顺序不能换）

### 第 0 步 · 补齐迁移 ✅ **已完成（2026-08-26，见 §1.3 / §1.4）**

> 这一步在当前生产库上已经做完了。**下面这段留着不是历史记录，是给下一套库
> （branch 库、新环境、灾备重建）用的** —— 顺序和坑都在这儿。

**`006` 排在最前面，因为它是唯一一个"代码已经发了、迁移没跑就当场坏"的**：
`db.update_item_status` 无条件写 `decision_source` / `reviewer_id` /
`decided_at`，缺列时现有工作台的「通过 / 打回」按钮、硬规则自动标记、查重自动
标记全部报错。

跑法：Supabase SQL Editor 粘贴执行，或 MCP `apply_migration`。建议先在 branch 库
跑一遍 + `get_advisors` 核验再进 prod。顺序：

```
006 → 002 → 003 → 004 → 005 → 007 → 008 → 009
```

`006` 之外按编号顺序即可。**`005` 必须在 `004` 之后**（它 DROP 掉 `004` 建的那版
`deskcore_check_drafts` 再重建，跳过 `004` 会缺 `deskcore_fingerprint_counts`）。
**`007` 只发 `GRANT`**，不依赖顺序，但**不能省**——省了它服务能起、`/health`
全绿、而每个工具都挂在 `42501`（见 §1.3 那段）。全新库跑 `000_baseline.sql`
的话这条已经含在里面了。

**`008` 必须在 `005` 之后**（它 `CREATE OR REPLACE` 的正是 `005` 建的那版 3 参
`deskcore_check_drafts`）。⚠️ 顺序错了**不会报错**：`CREATE OR REPLACE` 在参数表
不同的时候安静地新建一个重载（只有返回类型变了才报错，PG 16.13 实测），所以
「跑了、没报错」不等于「顶上去了」。2026-09-16 起基线自己带 `DROP FUNCTION IF EXISTS`
清历史签名，`tests/sql_parity_check.py` 也有一条常驻断言；但**增量之间的顺序仍然要人守**。
见 §1.4。

⚠️ **`003` 会改数据**，不只是建索引：它按 `(version_num, created_at, id)` 稳定
重编号，再建唯一索引。重复号是 `bulk_create_initial_versions` 给多引擎批次每个
引擎都写 `version_num=1` 留下的历史（审计 §0.4 第 1 条），不是数据损坏。

08-26 那次的做法，下次照抄即可：

1. **先存快照**（`create table ... as select id, item_id, version_num from versions`），
   回滚 SQL 写进表注释。
2. **干跑**：把 `003` 的两个 CTE 原样跑成 SELECT，看四个数——受影响 item / 版本行 /
   实际会改的行 / **改完仍重复的对子（必须是 0，否则唯一索引建不起来）**。顺带查
   一次"未被触碰却重复的对子"也必须是 0。
3. 跑迁移。
4. **验代表版本没被换掉**：每个受影响 item 的最大号那一行，改前改后必须是同一行
   （拿快照 join 一次）。这条才是 COR-004 真正要保住的东西，只看"索引建起来了"
   是不够的。

跑完立刻自检——**别照文档推断，去查库**：

```bash
python -m deskcore.cli doctor
```

期望输出是「迁移: 全部到位」。`003` 会报 `unprobeable`（PostgREST 看不见索引），
它会把该跑的 SQL 一起交出来，自己跑一次确认。

> 这条命令是 2026-08-26 补的。此前**没有任何办法**一眼看出库跑到第几个迁移，
> 于是这份 runbook 的 §0 写了三天"schema 也上了生产"，而实际只有 `001`。
> 判据与真正消费这些迁移的代码同源（`store.rpc_missing`），不会出现"文档说跑过
> 了、代码认为没跑"。

### 第 0.5 步 · 先想清楚「协议不通怎么办」

WorkBuddy 的 HTTP MCP 到底认不认自定义 header，官方只说了支持 HTTP MCP 和 OAuth
（v4.7.3），**没有权威文档**。**这一步不通的话整个形态要换**，所以它是排在最前面
的风险——但它**验不了**，因为那时候还没有可连的地址。

所以实际顺序是：**先部署（第 1 步，很便宜），部好立刻验协议（第 3 步的前半段），
通了再往下走**。别把回填和铺开放在协议验证之前。

key 支持两种传法（`X-Deskcore-Key` 头、`Authorization: Bearer`），见 `docs/deskcore.md` §4.3。
`?key=` 查询参数 2026-10-23 起不收（W-09）：查询串会进访问日志且删不掉，一周计数没人在用。

> 想在部署之前先摸一遍工具面：`uvicorn deskcore.app:app --port 8000` 本地起，
> 打 `POST /tool/{name}`。但**这验不了 WorkBuddy 的协议**——那需要一个
> WorkBuddy 够得着的公网地址。

### 第 1 步 · 部署 deskcore service ✅ **已完成（2026-08-26，Railway）**

新建一个独立的 Railway service，当时 config 指
`deskcore/railway.json`；2026-12-10 起设置只在 Railway 服务设置里（S-27），抄本 `docs/railway-service-settings.json`。

| env | 必需 | 说明 |
|---|---|---|
| `SUPABASE_URL` | ✅ | 与主服务同一套 |
| `SUPABASE_SERVICE_ROLE_KEY` | ✅ | service_role，绕 RLS。它还兼两件事：钥匙指纹 `key_fp` 的 HMAC 根（`deskcore/identity.py` 的 `key_fingerprint`，先用它、没有才用 `DESKCORE_VIEW_SECRET`），以及查看链接签名钥匙的回退（`deskcore/viewpage.py`，先用 `DESKCORE_VIEW_SECRET`、没配才从它派生；两处优先顺序相反，别为了统一去调换 identity 那边，那样线上所有 `key_fp` 当场全变）。**轮换的后果**：所有 `key_fp` 一起变，`rule_edits.by_key` 这类按指纹记的留痕前后对不上；规定页能改规则的 v4 链接全部失效；没配 `DESKCORE_VIEW_SECRET` 时，稿子页和规定页发出去的所有链接也一起失效。建议另配 `DESKCORE_VIEW_SECRET`（可选），让查看链接不跟着轮换 |
| `DESKCORE_KEYS` | ✅ **必需** | 见下方格式。不配 = 所有请求 401（ROB-003 起 fail-closed，不再匿名放行） |
| `GOOGLE_API_KEY` | 强烈建议 | 没有的话查重降级成纯确定性，同角度换说法的标题会漏 |
| `LIBRARIAN_URL` | 建议 | `https://truth-vault-production.up.railway.app`（已验活） |
| `LIBRARIAN_API_KEY` | 建议 | = TV librarian 那把 key |
| `DESKCORE_ALLOWED_HOSTS` | 可选 | 逗号分隔；设了才开 MCP 的 Host 校验。配错的表现是 **421**，看着像客户端的问题 |
| `DESKCORE_SKILL_FROM_DESK` | 可选 | 默认关。`1` 之后，skill 的升级提醒让写手从写作台下载（一条 7 天有效的链接）、在 WorkBuddy 里上传（2026-12-25，`docs/deskcore.md` §3.67）。本仓转私有之前要打开；打开之前先有人真传一次 |
| `DESKCORE_VIEW_PAGE` / `DESKCORE_VIEW_SECRET` / `DESKCORE_PUBLIC_URL` | 可选 | 管「排好版的页面」（`GET /v/{令牌}`，2026-11-12，`docs/deskcore.md` §3.29）。**都不配也能用**：签名的钥匙从 service_role 派生，地址用 Railway 给的公网域名（没有就用写手那次请求自己的 https 地址）。`DESKCORE_VIEW_PAGE=0` 整个关掉；`DESKCORE_VIEW_SECRET`（≥16 个字符）让链接不跟着 service_role 的轮换失效；`DESKCORE_PUBLIC_URL`（`https://主机`）只在换了自定义域名时需要。配了但用不了的不会退回默认，功能直接关着，`/health` 的 `view_page.reason` 说是哪一个。另有 `DESKCORE_PLAIN_LAYOUT=0`：不给没有交付模板的项目那句默认的排法（默认给） |
| `DESKCORE_OWNER_WEBHOOK_URL` | 可选 | 写手新建项目时提醒负责人接判定服务（2026-11-16，`docs/deskcore.md` §3.35）。在要收提醒的飞书群里加一个「自定义机器人」，安全设置选「自定义关键词」填 `写作台`（不要选签名校验），把它给的 webhook 地址配到这里，重新部署。不配不发，写手会被请去转告负责人。收到提醒后照消息里的命令 `tv-map add`；想看还有哪些在写的项目没接，跑 `python -m deskcore.cli tv-map list`，对照表后面那一段就是 |
| `DESKCORE_FEISHU_APP_ID` / `DESKCORE_FEISHU_APP_SECRET` | 可选 | 飞书企业自建应用的凭证，写手说「导出到飞书」时服务端往飞书表里建行用（2026-12-02，`docs/deskcore.md` §3.45）。两个都配才算接上，配完重新部署，`/health` 的 `config.feishu_export.configured` 变成 true；不配时那个工具回「找负责人配置」，别的不受影响。每个项目导到哪张表另用 `python -m deskcore.cli export-target` 设 |
| `DESKCORE_OPS_TOKEN` | 可选 | 运营面板（监控服务）服务对服务打 `GET` / `POST /ops/context`、`GET /ops/codes`、`POST /ops/extract`、`GET` / `POST /ops/knowledge`、`GET /ops/flow`、`POST /ops/goals` 用（2026-12-11，`docs/deskcore.md` §3.55）。随机 ≥ 32 个字符，和监控服务的 `OPS_DESK_TOKEN` 是同一串；不设或太短 = 那几个路由 404，别的不受影响。怎么设、换、关和上线顺序见 §1.20 末尾「运营面板接写作台」 |
| `DESKCORE_ALLOWED_ORIGINS` | 可选 | 逗号分隔的完整 origin。**不设 = 允许全部，这是安全的**：身份靠显式传的 key、从不靠 cookie，浏览器不会自动附上，所以没有 CSRF 面。配错的表现是客户端 **`fetch failed`**，服务端零痕迹 |
| `DESKCORE_ALLOW_ANONYMOUS` | ⛔ 仅本地 | 设 `1` 才允许免 key 访问。**生产绝不能设** —— service_role 绕 RLS，匿名 = 全租户数据开放 |

> 上面两条口径 `/health` 的 `config` 里会回显（`mcp_allowed_origins` /
> `mcp_allowed_hosts`）。这不是可有可无的排查便利：它俩配错时**服务端一行日志
> 都不会有**，报错全在客户端那头，而且报的是传输层错误。回显出来才对得上。

`DESKCORE_KEYS` 格式（**钥匙一人一把，`user_id` 全填团队身份那一个**，2026-11-02 D-136 起）：

```json
{"k-owner-xxxx": {"user_id": "<团队身份的 user_id>", "name": "owner"},
 "k-writer-yyy": {"user_id": "<团队身份的 user_id>", "name": "示例写手"}}
```

> **钥匙按人发，身份只有一个。**
>
> - **钥匙一人一把**：谁的钥匙漏了只换谁那一把，别人不受影响。`name` 只是 Railway 配置里的备注：日志和 `/skill-versions` 都分不出是哪把钥匙（日志只记 `user_id` 前 8 位，D-136 之后每把都一样；`/skill-versions` 只有计数）。所以 `name` 要写清是谁的，漏了的时候只能靠它认出该换哪一行。
> - **`user_id` 全是团队身份**：项目归团队（`projects.owner_id`），每个项目级工具按 `owner_id == user_id` 校验
>   （审计 COR-015，2026-08-24 起；`create_project` 恒以调用者为 owner 建新的，`get_protocol` 不碰项目），
>   所以只有团队身份打得开那几个在用的项目。个人层（正负例、`my_style` 调校笔记）跟着也是整个团队一份 ——
>   D-136 就是这么定的，不再按人分身份（08-22 定的「个人风格私有」从这天起不按人分）。
> - **加一个写手 = 在 `DESKCORE_KEYS` 里加一行**（`user_id` 填团队身份），不建项目、不改 `owner_id`。步骤见下面「加一个写手」。
> - ❌ 给新人一个全新 UUID：他**一个项目都打不开**，`list_projects` 回空列表、**不报错**，写手只会觉得写作台是空的。
> - 团队身份的 UUID **不写进本仓**（公开仓）：从 Railway 上现有那几行抄，认前 8 位 `85f5f888…`。要从库里查，按这前 8 位：
>   `select owner_id, count(*), string_agg(name, '、') from autowriter.projects where owner_id::text like '85f5f888%' group by 1;`（应只回一行；名下是现在在写的那几个项目）
>   ⚠️ 别按「项目最多」认：另一个 owner 名下有 30 个旧项目，填成它 `list_projects` 不是空的、而是一堆旧项目，下面「回空列表 = 填错了」那条就不灵了。
>
> 口径与"改成团队共享要改哪儿"见 `docs/deskcore.md` §2.2.1。
>
> **为什么不是 RLS 的事**：deskcore 持 `service_role`，**绕过 RLS**，个人层是靠
> `store.py` 里一串显式 `.eq("user_id", user_id)` 隔离的（:143 / :471 / :499 / :524 /
> :542 / :553），`label_example` 还另做了一次归属校验（`core.py:990` 的 docstring 写了
> 为什么）。TV `autowriter-migrations/RUNBOOK.md:150-153` 那次 RLS 屏蔽事故是
> **TV sync + Streamlit** 那条路径上的，机制不同，别把结论搬过来。
>
> 查已有身份：
> ```sql
> select user_id, count(*) from autowriter.items group by user_id order by 2 desc;
> select distinct owner_id from autowriter.projects;
> ```
> 当前 items 最多的三个 `user_id`：`85f5f888…`(3,385) · `afbaf84e…`(667) · `b907ec9d…`(504)。

#### key 轮换（怎么换、为什么这么换）

key 一旦在聊天窗口、截图、工单里出现过，就当它已经泄露 —— deskcore 持
`service_role` 绕过 RLS，一把有效 key 等于那个人名下**全部项目数据 + 全部
工具（含写）**。轮换是唯一的补救。

**只漏了一把**（某个写手的钥匙出现在聊天 / 截图里）：不用全换。按下面第一步的脚本只给她生成一行，在 Railway 的 `DESKCORE_KEYS` 里**只换她那一行的钥匙串**（引号里 `k-…` 那一段；她的 `name` / `user_id` 和前后的逗号、括号都不动，别把脚本输出整行贴过去 —— 末尾那个逗号贴在最后一行会让整份 JSON 坏掉、全员 401），`/health` 的条数不变、`auth.ok` 是 true，新钥匙私发给她。别人不受影响。下面四步是**整份 `DESKCORE_KEYS` 或好几把都可能漏了**时用的。

**第一步：生成新钥匙，钥匙值不经过对话。**

```bash
python - <<'EOF'
import secrets
TEAM = "<团队身份的 user_id>"          # 从 Railway 现有的 DESKCORE_KEYS 抄
WHO = ["<现在 DESKCORE_KEYS 里每一行的 name>"]   # 一行不落, 照 Railway 上现有的抄; 漏一个她就 401
for who in WHO:
    # 钥匙本身只用 ASCII: 它走 HTTP 头, 中文名进钥匙客户端会报错或对不上(401)。名字只放 name 里
    print(f'  "k-{secrets.token_urlsafe(24)}": '
          f'{{"user_id": "{TEAM}", "name": "{who}"}},')
EOF
```

自己本地跑最稳：脚本只吐字符串到屏幕，不联网、不落盘。

要 Claude 生成也行（11-03 加写手就是这么做的），但输出必须**直接重定向进文件**，对话里只能出现文件路径、不能出现内容（`EOF` 和 `)` 各占一行，写在一行里 bash 会报语法错）：

```bash
(umask 077; python - > <仓库外的路径>/deskcore-keys.txt <<'EOF'
<第一步那段脚本>
EOF
)
```

你从文件里拷到 Railway，拷完删掉文件。
钥匙一旦在聊天记录、工具输出、截图里出现过，就等于又漏了一次 —— 那正是轮换要堵的洞。

**第二步**：把输出拼成 JSON（去掉最后一个逗号），整体替换 Railway 上的
`DESKCORE_KEYS`，等服务重启。

**第三步**：`curl -s <服务地址>/health | grep auth` 确认 `note` 的条数和你配的一样（11-03 起是 `4 key(s)`）、`auth.ok` 是 true。条数少了，先看是不是第一步漏了谁；`auth.ok` 是 false 就是 JSON 写坏了（`note` 里写了原因）。`auth.ok` 是 true 而写手 401，是她手上还是旧钥匙 —— 第四步发完才好。注意 `_key_map()` 是 **fail-closed** 的：
解析失败一律 401，不会退化成"没配"（那曾经等于匿名全开，见 ROB-003）。

**第四步**：把新 key 分别发给本人，**一人一把，不要群发**。旧 key 在第二步
替换的瞬间就失效了，不需要额外撤销动作。

⚠️ **`name` 字段只是给人看的备注，不参与鉴权**。2026-08-27 踩过一次：一把叫
`k-owner-…` 的 key，`user_id` 指向的其实是同事的账号 —— 拿它写稿会把稿子记进
**别人**的历史库。D-136 之后判据简单了：**每一行的 `user_id` 都该是团队身份那一个**，轮换时逐行核，
有一行不是就是配错了。

#### 加一个写手（不轮换）

1. 按第一步的脚本只生成一行（`WHO` 只写这位写手的名字，名字只进 `name`），`user_id` 填团队身份。`name` 填团队里对这位写手的叫法：导出到飞书时它会写进表里的「撰稿人」一格（`docs/deskcore.md` §3.49）。
2. 加进 Railway 上的 `DESKCORE_KEYS`（原有几行不动），等服务重启。
3. `/health` 的 `auth.note` 多一条、`auth.ok` 是 true。
4. 拿新钥匙调一次 `list_projects`，回来的应该就是团队在用的那几个项目；随便编一把钥匙应该是 401（那一句会说收到的那一串多长、最后 4 位是什么，见「连不上时按这个顺序查」）。
   回空列表不报错 = `user_id` 填错了（见上面「格式」那段）。
5. 钥匙单独私发给她本人。上手步骤给她《写作台评论写手入门指南》（不含钥匙值）。

> ⚠️ 少写一层（`{"k": "<uuid>"}`）是**合法 JSON**，`identity.py` 会当成配置错误抛
> 可读的 401——不会漏到运行期变成 500。JSON 整个写错也一律 401，**不会**退化成
> "没配鉴权"然后放行（这条曾经是 fail-open 的）。

部好之后第一件事：

```bash
curl -sS "$DESKCORE_URL/health" | jq
```

⚠️ **别只看顶层 `ok`。** 它只由三项决定（`app.py:176`）：

```python
"ok": db_ok and vocab_ok and auth_ok
```

**embeddings 和 librarian 都不在里面**，而且这两项的回显只是「配没配」，不是「通不通」：

| 字段 | 它真正说明的 | 它**不**说明的 |
|---|---|---|
| `config.embeddings.ok` | google-genai SDK 装了、client **构造得起来**（`clients.py:107` `get_genai_client() is not None`） | key 有没有效、有没有欠费、配额用没用尽。**这三种情况它照样 `true`** |
| `config.librarian.configured` | `LIBRARIAN_URL` 与 `LIBRARIAN_API_KEY` 两个环境变量都非空 | 地址对不对、key 有没有效、服务活没活 |

也就是说：跟着 `/health` 全绿走下去，`borrow_lessons` 可能一直静默返回空列表，
`backfill` 可能一条向量都没取到。所以这两项要**各自实打实探一次**：

```bash
# librarian 真的通不通 —— 看返回里有没有卡, 不是看 configured
curl -sS -X POST "$DESKCORE_URL/tool/borrow_lessons" \
  -H "X-Deskcore-Key: $KEY" -H 'content-type: application/json' \
  -d '{"project_id":"<uuid>","draft_topic":"测试"}' | jq

# embedding 真的取得到 —— 看 backfill 的返回, 见第 2 步
```

> 2026-11-11 起 `borrow_lessons` 最多等 `BORROW_LESSONS_WAIT_SEC`（默认 18 秒，`docs/deskcore.md` §3.26）。馆员冷的时候这一探
> 可能回 `status: timeout`、`detail` 是「卡还在选…」：那不是不通，选卡还在后台跑。隔半分钟原样再发一次，回的就是选好的卡
> （馆员的缓存）；`error` / `not_configured` 才是要查的。

### 第 2 步 · 回填历史指纹 ✅ **已完成（2026-08-26，见 §1.5）**

> 当前生产库这一步已经做完了。下面这段留着是给**下一套库**用的——口径、坑和验证方式都在这儿。

```bash
python -m deskcore.cli backfill --project <uuid>    # 每个项目跑一次
```

迁移建的是**空表**，`check_drafts` 只读这张表、只有 `commit_drafts` 会往里写。
不回填的话，上线第一天号称"比对全量历史"的硬闸手里**一条历史都没有**——
几年老稿子对它全是新的，重复原样放行。

**建议只回填你真要用的那两三个项目**，61 个全跑没必要。

幂等（按 `version_id` 跳过），可以反复跑。

**怎么算回填完了**——⚠️ **不能**看 `select count(*) from autowriter.draft_fingerprints > 0`，
那是**全局**的；也不能看 `empty_history_warning` 消失，它的条件是
`if not history`（`core.py:488`），**这个项目有第 1 条指纹它就不见了**。
两个都会在「主力项目还差几百条」的时候报绿。

按项目逐个比对**该项目应有的条数**：

```bash
python -m deskcore.cli doctor --project <uuid>
```

`还差` 归零才算完。

> 这里原来给的是一段手写的三表 join SQL。换掉它是因为那是把回填的口径**抄了
> 第二份**——`backfill` 取的是 `store.legacy_version_pages` 那一套，抄出来的
> SQL 一旦和它漂开，验收标准就会在"主力项目还差几百条"的时候报绿。而验收标准
> 报绿正是本仓最怕的那类失败（§5 整节）。`doctor --project` 直接调回填自己用的
> 那两个函数（`existing_fingerprint_version_ids` + `legacy_version_pages`），
> 两者不可能漂；`tests/test_migration_doctor.py` 有一条 AST 断言钉着这件事。

另外看 `backfill` 的返回值：`missing_embeddings` 不为 0
就是**该有向量却没取到**（key 欠费/配额用尽——`embeddings_available()` 那时仍是
`true`，见第 1 步），那批行只有确定性指纹，补好 key 之后要跑 `reembed`。

> ⚠️ **先配好 `GOOGLE_API_KEY` 再回填。** 没配也能回填，但那批行没有标题向量、
> 只参与确定性查重；补配之后重跑**不会**给已写入的行补向量（幂等是按 `version_id`
> 跳过的），得先把这些行删掉再跑。
>
> ⚠️ **2026-08-24 起还多一步——但这次上线用不上。** `fingerprint.normalize` 的
> 口径改了（原来不去中文弯引号 `“ ”` 和 `【】`，是一条能绕过查重的路子，审计
> COR-014 后续）。**只有在那之前回填过的项目才要补跑重算**——而本库的 3,678 行
> 指纹全部是 **2026-08-26 回填的**（§1.5），已经按新口径算，所以**一个项目都不用
> 跑**。留着这段是因为以后再改 `normalize` 时还会用到：
> ```bash
> python -m deskcore.cli recompute-fingerprints --project <uuid>
> ```
> 从没回填过的项目不用管——`backfill` 本来就按当前口径算。
> 返回值里 `ngram_unrecoverable` 不为 0 说明有些行的正文已经不在库里
> （WorkBuddy 经 `commit_drafts` 写的，`version_id` 为空），那部分的四字串修不
> 回来；开头指纹是全部修好的。
>
> 事后补救用 `reembed`（给**已在指纹库里、但当时没取到向量**的行补向量）：
> ```bash
> python -m deskcore.cli reembed --project <uuid>
> ```
> `backfill` 和 `reembed` 够得着的行不一样：`backfill` 扫的是 `items × versions`，
> 而 WorkBuddy 写进来的稿子 `version_id` 是空的、根本不在那张表里——那些行
> **`backfill` 永远够不着**，只能靠 `reembed`。

### 第 3 步 · 挂上去

Claude Code（先在这儿验）：

```bash
claude mcp add --transport http deskcore <url>/mcp --header "X-Deskcore-Key: k-xxx"
```

WorkBuddy，项目级 `mcp.json`：

```json
{"mcpServers": {"deskcore": {"url": "https://<你的>/mcp",
                             "headers": {"X-Deskcore-Key": "k-xxx"}}}}
```

**skill：从本仓直接装，别手工复制。**

```
TangVarie/autowriter → skills/bywood-writing-desk
```

WorkBuddy 支持从 GitHub 装 skill，用这条。手工复制那份**会悄悄过期**——skill
改了之后没有任何东西提醒你去同步，而它管的是流程纪律（必须先 `open_project`、
`p0` 原样带进上下文、`check_drafts` 判 reject 的不许交付），过期的代价是模型
按老规矩写而没人发现。**又是同一种病，这次不给它机会。**

**本仓转私有以后**（2026-12-25 起准备，`docs/deskcore.md` §3.67）上面那条装不了，改成：让任何一位连着写作台的人
说「调 get_protocol，local_version 填 0，把里面的下载链接给我」（要先配 `DESKCORE_SKILL_FROM_DESK=1`；链接 7 天有效，
里面有客户名，别发到外面），下载后在 WorkBuddy 的「专家·技能·连接器」→「技能」里
先卸载旧的写作台技能，再「添加技能」→「上传技能」选这个文件。

（CodeBuddy 的 skill 目录是 `.codebuddy/skills/`；它要是不支持从仓库装，那份
拷贝就要自己记着同步。）

#### 连不上时按这个顺序查

客户端报的错基本分两类，**先分清是哪一类再动手**：

| 客户端报什么 | 说明什么 | 怎么办 |
|---|---|---|
| `401 missing X-Deskcore-Key` | 请求到了服务器，只是没带 key | header 没生效 → 换 `Authorization: Bearer k-xxx`（`?key=` 10-23 起不收，W-09） |
| `401 ?key= is no longer accepted` | 客户端还把 key 放在地址里 | 改成 `X-Deskcore-Key` 头或 `Authorization: Bearer`；这把 key 进过访问日志，当它半公开、换一把 |
| `401 invalid X-Deskcore-Key: …` | 带了钥匙但服务器不认识：贴了截短的示例、多了引号、把 `Bearer` 填进了 `X-Deskcore-Key`，或不在 `DESKCORE_KEYS` 里 | 那一句自己说了收到的那一串长什么样和怎么办（2026-11-11，见下面「写手说连不上」）；`auth.ok` 是 false 时先修服务端的配置 |
| 返回空列表（不报错） | key 通了但 `user_id` 配错 | 必须是库里已有的 `projects.owner_id`，编的 UUID **不报错只返空** |
| `fetch failed` / `TypeError` | **请求根本没到服务器**，或到了但浏览器不让读 | 见下 |
| `421 Misdirected Request` | `DESKCORE_ALLOWED_HOSTS` 配了但没包含线上域名 | 对着 `/health` 的 `mcp_allowed_hosts` 改 |

**写手说连不上（401），而你看不到她的屏幕（2026-11-11）。** 三处能看，都不用她把钥匙发给你（别让她发）：

1. **她那边的报错**。钥匙对不上时 401 的那一句只说**她发来的那一串**长什么样：长度、最后 4 位、有没有首尾空格 / 中间空格 / 引号 / 省略号 / 开头多出来的 Bearer / 非英文字符 / 像示例里的占位，后面跟一句怎么办（对照发给她的那把，在客户端的写作台连接设置（`mcp.json`）里把整把钥匙重新粘贴一遍，不带空格、不带省略号，钥匙外面只留一对引号；然后重启客户端、开一个新对话；钥匙不要发到对话里）。让她把这一句念给你：长度和最后 4 位跟你发给她的那把对一下，就知道是贴错了还是拿了旧的。服务端配了哪几把、配了几把，这一句里没有。
2. **她的客户端不显示响应体时**（带 OAuth 的客户端收到 401 会先去走登录流程），让她在自己机器上跑一条，钥匙从她的配置里原样拷：

   ```bash
   curl -s https://<你的>/tools -H "X-Deskcore-Key: <她配置里那一串, 原样>"
   ```

   回的 JSON 里 `detail` 是那一句，`reason` 是下面计数里的原因名，`key_shape` 是那几个是 / 否。只发这段 JSON 给你就够，里面最多有她那一串的最后 4 位。
3. **你这边**：`curl -s <服务地址>/health` 看 `auth_rejections`——进程启动以来被拒的请求按原因数（`missing` 没带、`invalid` 对不上但形状没毛病、`invalid_whitespace` / `invalid_quotes` / `invalid_ellipsis` / `invalid_bearer_prefix` 对不上而且有这一样、`query_param` 钥匙放在地址里、`misconfigured` 服务端配置有问题、`other`），外加最后一次的时间 `last_at`（UTC）。让她重连一次，看哪一个数涨了。Railway 日志里搜 `auth rejected`，每拒一次一行：原因、路径、从哪儿传的、长度、那几个是 / 否（没有钥匙，也没有最后 4 位）。`invalid_ellipsis` 在涨，多半又是谁把带「…」的示例原样贴了（11-03 那次）；`invalid` 在涨而长度和你发的那把一样，多半是旧钥匙；`missing` 在涨，是 header 没带上（客户端没重启，或配置写错了位置）。

`misconfigured` 在涨是服务端的 `DESKCORE_KEYS` 写坏了，所有人都 401：她那边只有固定的一句，哪里不对看 `/health` 的 `auth.note`（只报第几条，不带钥匙）和 Railway 日志。

首尾多出来的空白不用管：服务端查之前会去掉（钥匙走 HTTP 头，首尾的空白不算钥匙的一部分；去掉之后整把对上才放行，而且只对得上整串是普通英文字符的钥匙——配置里带「…」的那种怎么发都对不上）。引号、省略号、多出来的 Bearer 不会替她改，要她自己重贴。详见 `docs/deskcore.md` §3.23。

`fetch failed` 这一类要先把「机器出不去」和「CORS」分开，一条命令就够：

```bash
curl -i https://<你的>/mcp        # 期望: 401 + {"detail":"missing X-Deskcore-Key","reason":"missing"}
```

- **拿到 401** → 机器到服务器是通的，问题在 CORS 或客户端配置
- **超时 / 证书错 / 连不上** → 是本地网络或代理，跟本服务无关

确认是 CORS 那一路的话，再打一次**预检**（浏览器在真请求之前发的那个）：

```bash
curl -i -X OPTIONS https://<你的>/mcp \
  -H "Origin: http://localhost" \
  -H "Access-Control-Request-Method: POST" \
  -H "Access-Control-Request-Headers: content-type,x-deskcore-key"
```

必须看到 `access-control-allow-origin`。**看不到就是服务端的问题，不是客户端的**
——预检按规范就不带自定义头，所以它不带 key；这一层要是被鉴权拦掉，客户端
只会看到一个传输层错误，完全看不出是鉴权的事。详见 §5.7。

### 第 3.5 步 · 飞书表先建好那六个 lineage 列（**只影响交付那一段**）

`export_drafts` 导出的 Excel 带 6 个**命名可见列**，列名由 TV 定
（`exporter.LINEAGE_COLUMNS` 是唯一真源，与 TV
`scripts/sync_feishu_notes_to_truth_vault.py` 的映射表对得上）：

| 列名 | 飞书列类型 | 去处 |
|---|---|---|
| `_source_autowriter_project_id` | 文本 | `notes.raw_extra` |
| `_source_autowriter_batch_id` | 文本 | `notes.raw_extra` |
| `_source_autowriter_item_id` | 文本 | `notes.source_autowriter_item_id`（FK） |
| `_source_autowriter_version_id` | 文本 | `notes.source_autowriter_version_id`（FK，`v_model_comparison` JOIN 它） |
| `_ai_engine` | 文本 | `raw_extra`；TV 按它 GROUP BY 出模型胜率 |
| `_exported_at` | **日期** | `raw_extra` |

⚠️ **列名逐字相同，写错的代价不是丢一列**：未声明的列会让 TV 的 D-021 把**整行**
quarantine，那条笔记连正文带指标一起进不了库。`export_drafts` 的返回值里直接带
`columns`，不必翻文档。

这一步不做不影响写稿，只影响"发出去之后爆没爆"能不能回流——可以等第 4 步验完
再补，但**别忘了**，`v_model_comparison` 长期查出空集就是因为这一段一直没通。

### 第 4 步 · 端到端验一轮

挑一个真实项目（建议 `RIO便利店调酒` / `5ca1ab1e-0000-4000-8000-00000000000f`，
104 条，体量适中；owner 是 `b907ec9d…`，`DESKCORE_KEYS` 里要有这把 key），完整跑：

```
open_project（简报自带 lessons）→ draw_angles(n=20) → 生成 20 篇
             → check_drafts → score_drafts（交付即存档 + 参考分，改稿带 replaces_version_id）
             → 写手把定稿贴进飞书（不再导出，D-120）
```

> 2026-10-19（D-120）：`export_drafts` / `review_drafts` 已从 MCP 撤下，下面第 6 条是"发布后看 `tv_note_links`
> 有没有对上"。

然后验六件事：

1. 给一条"以后都这样"的反馈 → `record_rule(severity='hard')` → **下一轮生成时它出现在 P0 里**
2. 手改一篇 → `record_edit` → 提炼 → `save_my_style` → **`my_style` 能读到变化，换个 key 看不到**
3. 故意塞两篇近义改写进 `check_drafts` → **被 reject 且指出撞的是哪一条**
4. 拿历史上被投诉重复的那批稿子回灌 → **新查重能抓出来**（这是唯一能证明"确实修好了"的测试）
5. `commit_drafts` 的返回值里 **`batch_id` 和 `version_ids` 都不为空**，且**没有** `identity_warning`
   —— 有 warning 说明指纹写进去了但 `batches`/`items`/`versions` 没建成，lineage 会断
   （可逆，重跑即可，但别当没看见）
6. 写手把定稿**贴进飞书、发出去之后**（D-120 起不再导出），等当晚的 `tv-sync` 跑完，查一次
   `select match_kind, count(*) from autowriter.tv_note_links where version_id = any(<这批 version_ids>) group by 1`
   —— 这批稿子出现在 `body_exact` / `title_exact` / `fuzzy` 里，才说明"按内容对回来"这条路真的通了
   （对上之后 TV 的 `source_autowriter_version_id` 也会被回填）

⚠️ 第 5、6 条是 2026-08-25 新增的那一段（`commit_drafts` 建身份 + lineage）的验收，2026-08-23 版的清单里
没有它们；第 6 条 2026-10-19 改成按内容对回（D-120）。

---

## 3. TV ↔ aw 对接矩阵

| 方向 | 通道 | 谁调谁 | 配置 | 失败时 |
|---|---|---|---|---|
| TV → aw | `open_project` 随简报借爆款经验卡（`borrow_lessons` 再借） | deskcore 调 TV librarian `POST /librarian` | `LIBRARIAN_URL` + `LIBRARIAN_API_KEY` | 返回空列表，**照常写稿**。飞轮永远不是写稿的前置依赖 |
| aw → judge → TV | `commit_drafts` 之后的入库判定（影子期），答案由 judge 写进 TV 的 `note_feature_answers(aw_version)` | deskcore 调 judge `POST /judge_draft`（JevforCoentent 仓） | `JUDGE_URL` + `JUDGE_API_KEY`；项目要在 `tv_project_map` 里 | 记 `judge_status`（返回值 + `batch_metrics`），**照常入库**。判定永远不是入库的前置条件（`docs/deskcore.md` §3.8）。补录进来的已发布笔记**不走**这条，由 TV 的事后特征抽取覆盖 |
| aw → TV | 人工审稿决定归档 | TV 的 `sync_autowriter_decisions_to_prepublish.py` 每天读 `autowriter.items` 的 `status` | TV 侧 secrets，本仓不用管 | TV 侧 daily-sync 报红发邮件 |
| ⚠️ 同上 | **仅对 Streamlit 时期的存量成立** | deskcore **不写** `items.status` | — | 停了 Streamlit 就没有新决策进 TV，见下 |
| 共库 | 同一个 Supabase 项目 `kduysqedr` | `truth_vault` / `autowriter` 两个 schema | — | — |

**跨仓约定（重要）**：本仓如果改 `items` / `batches` / `versions` 的列，
**必须通知 TV**——TV 那边 `sync_truth_vault_baokuan_to_autowriter_items.py`、
`extract_negative_examples_from_autowriter.py`、`sync_autowriter_decisions_to_prepublish.py`
和跨 schema 视图都依赖这些列。症状是 TV 的 CI SQL apply 步骤变红，或运行时
PostgREST 报 `column does not exist`。

**TV 侧刚做的一件相关改动**（TV PR #105，D-043）：`sync_autowriter_decisions_to_prepublish.py`
的时间窗已经改成 `created_at >= since OR updated_at >= since`，用的就是本仓
`migrations/001_deskcore.sql` 加的 `items.updated_at` + 触发器。所以**触发器的
`WHEN` 子句不能随便改**——它现在是 TV 那条归档链路的依据：

```sql
WHEN (old.status IS DISTINCT FROM new.status
   OR old.example_label IS DISTINCT FROM new.example_label)
```

### ⚠️ 停 Streamlit 会把 aw → TV 这条链路断掉

把 deskcore 的**全部写操作**列出来（`store.py` 里所有 `.insert/.upsert/.update/.rpc`）：

```
angle_ledger · draft_fingerprints · user_calibration_notes · style_edits
deskcore_reserve_angles · deskcore_commit_fingerprints
items.example_label（只有 label_example 这一个，走 db.set_item_example_label）
```

**没有任何一个工具会写 `items.status`。** 而 TV 那条归档链路读的正是
`status ∈ (approved, needs_revision)`。

> **2026-08-25 起这条只对了一半。** `commit_drafts` 现在**会**建
> `batches` / `items` / `versions`（§ `docs/deskcore.md` 3.4），所以"新写的稿子
> 不进 `autowriter.items`"已经不成立了。但它建的是 `status='pending'`、决策三列
> 全空，**刻意不标 approved**——标了就等于让每条定稿变成一条伪造的人工评价去
> 校准 TV 的评估模型（而写作台没有"打回"这个动作，灌进去的会是清一色正例）。

> ✅ **2026-09-16 起这条不再成立：`review_drafts` 补上了那个动作。**
> （2026-09-16 评测 AW-01。）
>
> 缺的从来不是"把 pending 改成 approved"，是**一个真的有人点过的动作**。
> 现在有了：用户看过稿子给了结论之后，调 `review_drafts` 把结论落库，
> `decision_source='human'`、`reviewer_id` 是真的点了这一下的那个人、
> `decided_at` 是真实时间。
>
> ⚠️ **2026-10-09 起这条路写的是 `decision_source='human_via_agent'`，不再是 `human`**
> （审计 A-01，§1.8）：结论来自用户、经模型转述写入，原话落 `decision_note`（工具参数
> `user_words` 必填），`decided_within_s` 记距入库的秒数。`human` 只剩 Streamlit 的按钮会写。
>
> 三条纪律写进了工具本身，别在下一次迭代里松掉：
>
> 1. **审稿人恒为调用者**，签名里没有 reviewer 参数（COR-004 治的正是"把
>    owner 当 reviewer"，留个口子等于把它请回来）；
> 2. **只认 `approved` / `needs_revision`**——`pending` 也在拒绝之列，
>    迭代后重置回待审是 `SYSTEM`，从人审入口进来就是伪造；
> 3. **打回和通过同等公民**——只能点通过的入口产出的仍然是清一色正例，与不做无异。
>
> `commit_drafts` 那边**一个字没改**，仍然是 pending + 决策三列全空。
> 定稿不是审核，这条不许因为有了审核入口就松掉（`tests/test_deskcore_review.py`
> 最后一条断言专门守它）。

所以这条路上剩下的是 **TV 侧要接**：它现在仍然把捞到的全部写成
`evaluator_type='human'`、不读 `decision_source`。AW 这侧的字段已经齐了。

顺带一个连带效应：停服之后 `items.updated_at` 唯一还会被刷的来源就是
`label_example` 改正负例标注，于是 TV 打印的「创建后被动过」会**全部**是标注活动。

> ✅ **2026-09-20 复查：这一段的前提已经过期。** 选项 A 两侧都建好了 —— 本仓 `review_drafts`（09-16）落 `status` + `decision_source='human'` + `reviewer_id` + `decided_at`；TV 侧 `sync_autowriter_decisions_to_prepublish.py` 也已经按`decision_source` 分流（下面那条「卡在 TV」的跨仓待办**已解决**，别再照着它去推 TV）。
>
> 但实查生产库：`autowriter.items` 6,688 行的 `decision_source` **全是 NULL**，`review_drafts` **一次都没被调用过**；`prepublish_evaluations` 停在 **2026-08-20**，而 Streamlit 末次出稿是 **08-19**。**这条链路已经自己断了一个月**。
>
> 所以问题不再是「停 Streamlit 会不会把它弄断」，而是「要不要把它重新点亮」。
>
> ✅ **2026-09-20 owner 拍板：不点亮，标 legacy-only（选项 C）**（TV D-072）。
> 决定的理由不是「人工审稿没价值」，是**那张表现在没有消费者**：`prepublish_evaluations`
> 的 598 行里 `pred_tier_class` / `actual_tier` 一条都没填、`was_correct` 全 NULL ——
> 它从上线到现在只写不读，真实消费者（L2 Predictor）要等特征层过闸三才谈得上。
> 让写手每场多做一个动作换一张没人读的表，性价比不对。
>
> **重新点亮的条件**（三条都到了再说）：① 特征层过闸三、打分器开始往那张表写
> `evaluator_type='model'` 的行；② 有人真的要算「模型预测 vs 人怎么判 vs 实际爆没爆」；
> ③ 有人负责填 `actual_tier`（`notes.source_autowriter_version_id` 已有 404 行，
> lineage 不再是空的，反推有了地基）。
>
> **管子不拆**：TV 的 `sync_autowriter_decisions_to_prepublish.py` 继续在夜跑里，
> 哪天真有行了会自动流进来；改的是对沉默的解释——捞不到新行是预期的，不是故障。
> `review_drafts` 这个工具也**不下线**：用户真表了态照样该记，只是不再当成待办去推。
>
> ⚠️ **将来点亮时也不许用「让模型多调 review_drafts」来实现**：协议里「用户没表态就别调」守的正是「别替用户点通过」，松掉就是往评估模型里灌伪造的正例，比不记更糟。这条不随 legacy-only 一起放松。

**三条路，第一期之前必须选一条**（列进待办 #5 的前置；上面那条复查说明 A 已建好、链路已断）：

| 选项 | 做什么 | 现在到哪一步了 |
|---|---|---|
| A · deskcore 补写回 | `commit_drafts` 时建 item/version（**✅ 已做**），再加一个能落 `status` 的动作（**✅ 已做** —— `review_drafts`，2026-09-16） | **代码全做完，零调用**（见 §4 待办 7d） |
| B · 换一条归档源 | 让 TV 改读 `draft_fingerprints` + 一个新的决策表 | 没动，跨仓 |
| C · 明确接受断掉 | 把这一行标成 legacy-only，`prepublish_evaluations` 冻结在存量 598 条 | ✅ **2026-09-20 选了这条**（TV D-072），理由见上方复查段 |

~~**在选定之前不要停 Streamlit。**~~ → 2026-09-20：Streamlit 末次出稿 08-19，事实上已经停了；这句话保护的东西已经不在了。

⚠️ ~~**另有一条跨仓待办卡在 TV 那边**~~（**2026-09-20 已解决**，TV 侧 `sync_autowriter_decisions_to_prepublish.py` 已按 `decision_source` 分流；下面这段保留作背景）：`migrations/006` 加的
`decision_source` / `reviewer_id` / `decided_at` 三列，**TV 至今一处都没读**
（2026-08-26 在 truth-vault 全仓 grep 过，零命中）。也就是说 COR-004 的修复只做了
生产侧：本仓现在诚实地记下了"这个状态是机器判的还是人判的"，而
`sync_autowriter_decisions_to_prepublish.py` 仍然把两者一起当人工反馈灌进
`prepublish_evaluations`。**训练标签污染还在，只是现在有办法分辨了。**
TV 侧要做的是在那条 sync 上加一句 `.eq("decision_source", "human")`（外加对存量
NULL 行的口径决定）。

---

**反向依赖**：`items.updated_at` 只有跑过本仓 `migrations/001_deskcore.sql` 的库才有——
TV 自己那份建库脚本 `autowriter-migrations/007_fresh_install_autowriter_schema.sql`
里的 `items` 只有 `created_at`。TV 那个脚本对【且仅对】"没有这一列"降级回旧口径
（只按 `created_at`）并大声告警，不会把归档链路打死；但降级之后迟到的人工决策
会重新开始漏收。**所以新装一套库的时候，001_deskcore 要记得跑。**

> 顺带记一笔口径：TV 那边打印的「创建后被动过」是按 `updated_at > created_at` 数的，
> 因为上面那个 `WHEN` 对 `status` 和 `example_label` 都刷时间戳，**它不等于
> 「迟到的审稿决定」有多少条**。库里没有 `status` 专属的时间戳，想要更细的口径
> 得先加一个。

---

## 4. 待办

> **这一节已冻结，只留作历史记录；待办以 TV 的 `OPEN-ITEMS.md` 为准**（只有那一份）。

### P0 · 挡着上线的

| # | 事 | 为什么 | 验收标准 |
|---|---|---|---|
| 0 | ~~补齐迁移 `002`–`006`~~ | ✅ **2026-08-26 已完成**（见 §1.3）。六个全跑进生产，逐条验过；`003` 的快照表 `versions_num_backup_20260826` 还留着，确认无误后可 drop | — |
| 1 | ~~部署 deskcore service~~ | ✅ **2026-08-26 已完成**。Railway，`/health` 每项 ok、13 个工具都在 | — |
| 2 | ~~回填指纹~~ | ✅ **2026-08-26 已完成**（§1.5）：3,678 行 / 44 个项目。⚠️ **只覆盖 `85f5f888` 和 `afbaf84e`**——见下一行 | — |
| 2b | ⚠️ **重新启用休眠项目之前**先回填它 | **2026-09-20 实查收窄了这一条**：9 月还在出稿的项目（TUGE / HATHERINE / SPX / BJS-藻油 …）指纹覆盖是 **100%**，一条不差。一条指纹都没有的是 **9 个休眠项目**、共 718 条历史稿，末次出稿在 2026-03 ~ 08-19：TXQ成分党 356、RIO便利店调酒 119、RIO破圈 96、TXQ直出 93、TUGE求职 29，其余四个 ≤ 10。**它们不在跑，就不构成风险**；谁要重新启用其中一个，先给那个项目 `backfill` | `doctor --project <uuid>` 的「还差」归零；且 `backfill` 返回的 `missing_embeddings` = 0。⚠️ **不能**拿全局 `count(*) > 0` 或「`empty_history_warning` 消失了」当验收——两个都会在主力项目还差几百条时报绿 |
| 3 | 验 WorkBuddy 的鉴权头 | 不通就要换形态 | MCP 握手成功、错 key 返 401 |

### P1 · 上线后第一周

| # | 事 | 为什么 |
|---|---|---|
| 4 | ~~**把真正的硬规则设成 `hard`**~~ | ✅ **2026-09-20 实查：已经在做了**。全库 465 条规则里 hard **53 条**（47 confirmed / 6 candidate），soft 412 条。P0 硬约束层不再是空的，这一条从待办降级为「继续攒」。（`protocol.md` 里那句「现存库里 300 多条全是 soft、一条 hard 都没有」也同步改了——它会让模型把真的配置问题当成正常） |
| 5 | 老 Streamlit 工作台停服 | ✅ **2026-10-16 已执行**：owner 在 Railway 停掉了 Streamlit 服务；之后 deskcore、Jev、TV、tv-worker 的 `/health` 都正常，没停错服务。决策是"停服但不删仓，Supabase 一行不动"；老界面和 worker 的代码 2026-12-22 删了（TV D-262），库照旧没动。两套同时开着会让指纹库漏记（Streamlit 写的稿子不走 `commit_drafts`）。✅ **前置已解除（2026-09-20，TV D-072）**：A/B/C 选了 **C** —— `prepublish_evaluations` 标成 legacy-only。那条链路事实上已经断了一个月（Streamlit 末次出稿 08-19、表末条 08-20、`review_drafts` 零调用），而且**那张表本来就没有消费者**（598 行里 `pred_tier_class` / `actual_tier` 一条没填）。**停 Streamlit 不再被这条挡着**；管子不拆、`review_drafts` 不下线，重新点亮的条件见 §3 |
| 6 | 观察 `borrow_lessons` 选卡质量 | TV 书架规模下的选卡准确率**从来没人测过**。不行就在 `librarian/core.py` 那个 `CANDIDATE_CAP`（TV D-089 起 50→24，D-088 起已有按项目的冷路径预筛）的口子再加 embedding 预筛 |
| 7 | 让 `check_drafts` 的降级信号被人看见 | `semantic_degraded` / `empty_history_warning` 这两个字段没人盯的话，表现就是"查重跑了、全 pass、看着一切正常" |
| 7b | ~~**推 TV 那边读 `decision_source`**~~ | ✅ **TV 已接**（`scripts/sync_autowriter_decisions_to_prepublish.py` 按 human / rule_based / unverified 分流，只有 `decision_source` 恰好等于 `human` 才算人工）。⚠️ **但这条管子现在零流量**，见下面 7d |
| ~~7d~~ | ~~**人工审稿这条管子一个月零流量**~~ ✅ **2026-09-20 已定案：legacy-only**（TV D-072，理由与重新点亮的条件见 §3）。下面是当时查到的事实，保留作背景 | 2026-09-20 实查生产库：`autowriter.items` **6,688 行里 `decision_source` 全是 NULL** —— `review_drafts`（2026-09-16 上线）**一次都没被调用过**。存量 598 条 approved/needs_revision 是 Streamlit 时代留下的，TV 那边已按新口径全部归成 `evaluator_type='unverified'`，`prepublish_evaluations` **最后一条停在 2026-08-20**（Streamlit 末次出稿 08-19）。两侧代码都通，**没人拧龙头** —— 与 D-063 通道 2 那次同一个形状。⚠️ 修法**不是**让模型主动多调：协议里「用户没表态就别调」那条守的正是「别替用户点通过」，松掉就是灌伪造正例。这是给人看的决策，不是给代码修的 bug。**已定案：不点亮** |
| ~~7c~~ | ~~打通 lineage 回程~~ ✅ 不再靠六列 | 2026-09-17 起 `tv-sync` 按内容把发出去的笔记对回写作台（`009`，§1.5、`docs/deskcore.md` §3.7），飞书表不用加列，写手也没有导出这一步。2026-11-04 只读：`tv_note_links` 3,454 行，TV `notes.source_autowriter_version_id` 非空 528 条 |
| ~~7e~~ | ~~接上入库判定并攒样本（§1.7 ①）~~ ✅ 已接上，样本也取过 | env 早已配上：`batch_metrics`（`meta.mode='deskcore_commit'`）里第一批判出 `ok` 的在 2026-10-12，到 11-02 有 37 批（2026-11-04 只读）。10-16 J-08 拿 10-12～10-15 的样本（9 批 / 84 篇，判定段最长 4.3 秒）把判定的截止改成只拿整次回包剩下的时间，`JUDGE_TIMEOUT_SEC` 仍是默认 8（`docs/deskcore.md` §3.8）。之后照 §3.8 那几句 SQL 看 `commit` / `delivery_rules` / `judge` / `total` 的 p95 就行；`timeout` 占比高先看是不是并发不够（`JUDGE_MAX_WORKERS`），别先加截止 |
| 7f | 覆盖面决定回写 truth-vault `DECISIONS.md` | 跨仓决策归 TV 记。本仓定的是「入库判定只挂 `commit_drafts`，补录的已发布笔记由 TV 事后抽取（docs/31 位置 ①）覆盖」（设计审查 2026-09-23 §4 #1 纠正了 D-071 的读法），写在 `docs/deskcore.md` §3.8；TV 那边要补一条引用它，并确认 ① 的抽取确实覆盖补录进来的那些项目 |
| ~~7g~~ | ~~跑 `011` 并给 `tv_project_map` 补齐映射~~ ✅ 已跑、已补 | 2026-11-04 只读：`011` 的视图 `v_angle_outcomes` 在生产库；HATHERINE 已接进 TV，写作台的 HATHERINE 项目 9 个里 8 个在 `tv_project_map` 里，没映射的那个照旧不判（§1.7 第 4 步）。入库判定按 TV 项目号走出境口径，以后新接的项目没映射照样一篇都不发，`tv-map add` 补上，tv-sync 也跟着覆盖到它 |
| 7h | W-31 部署后看头几场存档（2026-10-27，纯代码、不用迁移） | `score_drafts` 现在把「带了 key、台账却对不上」单独数（`unknown_angle_keys` / `used_angle_keys`，`batch_metrics.counters` 同名），key 对不上的再按 `meta.angle_key_mismatch[].problem` 分 `unknown`（编的）/ `other_project`（别的项目的牌）/ `not_in_ledger`（台账没写进去）/ `used`，模型传回的臂对不上服务端发的时以服务端为准（`meta.flywheel_arm_reported` 记传回的那个；部署重启后核对不了的另标 `meta.flywheel_arm_unverified`，分析对照组时剔掉），被拒的按原因记进 `meta.rejected_by` / `rejected_signals` / `rejected_scope` / `empty_body_fields`。看：① 有 key 对不上的批次，之后同一场的批次 `unknown_angle_keys` 回到 0（写手那边的 AI 看到回包改了）；② TV 夜跑角度台账判据 A 不再因为 key 对不上点名整轮；③ 全拒（written 0）的批次 `rejected_by` 有值；④ `not_in_ledger` 多起来就去查发牌那一步 `record_draw` 的失败日志，不是写手的问题。SQL 在 `docs/deskcore.md` §3.12。`archive_pending.angle_key_mismatch` 记在进程内存里，部署重启后清空，属正常 |
| ~~7i~~ | ~~回流闸 v1：负责人跑 `020`，看三晚的结论分布，再打开读的一方（2026-11-12）~~ ✅ **2026-11-23 关掉**：负责人 11-13 跑了 `020`；11-13～11-15 三晚的分布对得上，11-16 aw#163 把 `RETURN_GATE_ENFORCE_DEFAULT` 改成 `"1"`，写作台读的一方默认开，紧急关是 `RETURN_GATE_ENFORCE=0`（§1.16）。11-23 只读：3,830 行对照行行有结论（判于 11-13～11-22）。TV 馆员那个开关看 TV 那边。右边是当时的说明，保留作背景 | 结论从跑完 `020` 的当晚起每晚记；读的一方（working 标题、起量帖参照、兄弟项目的标题）在 `config.RETURN_GATE_ENFORCE` 后面，代码默认关。三晚的分布和预期对得上（§1.16 里那句 SQL 和范围）就提一行 PR 把 `RETURN_GATE_ENFORCE_DEFAULT` 改成 `"1"`，TV 馆员的开关同时开。没跑 `020` 之前、开关没开之前，简报和发牌同今天一字不差 |

### P2 · 攒够再做

| # | 事 | 触发条件 |
|---|---|---|
| ~~8~~ | ~~查重搬到 pgvector 服务端~~ ✅ 已经在库里比全量 | 查重下推（`004`，生产库已跑）在库里比全部历史，没有 4,000 条的上限。4,000 条（`store.fingerprints` 的 `limit`）只剩两处：`004` 不在时退回的 Python 逐对比对，和改稿那几篇去掉旧版之后的重比，超过就只比最近的这些、返回里带 `history_truncated_warning`。2026-11-04 只读：单项目指纹最多 937 条 |
| 9 | commit 的原子重查覆盖语义信号 | 现在锁内只查确定性信号（开头精确 + 四字串 Jaccard），标题语义相似度没查——竞态窗口里"换个说法的同角度稿"仍可能两条都进。等 backfill 把历史向量补齐之后再做 |
| 10 | "把我的调校笔记提升为项目基线" | 同一项目两人各自驯化会让风格分叉。指纹库共享、笔记不共享。跑一段时间看分叉严重程度 |
| 11 | 拆 `db.py` / `memory.py`（`app.py` 2026-12-22 删了） | TV R-020，触发式延后。真在这些文件里频繁改动时才做 |
| 12 | 给 native 正例补 essence 标注 | 运营手标的正例没有 `external_source_id`，join 不到 `truth_vault.notes`，TV 的饱和度监控对它们只能报"无法评估" |
| 13 | `projects` 加 `UNIQUE (owner_id, lower(btrim(name)))` | `create_project` 的撞名保护是**应用层 check-then-insert**，两次并发调用会各自查空、各自建成。判据（大小写与首尾空格都不算差异）已经和这个索引对齐，加索引就是把它下推给数据库——与 `docs/deskcore.md` §2.3-D「并发正确性交给数据库」同一口径。**做之前要先处理存量可能已有的重名行**，所以单独一次迁移。现网并发建项目的概率极低，不阻塞 |
| 14 | `store.recent_angle_keys` 也走 `_paged` | 它读 `angle_ledger` 仍是裸 `.execute()`，同 COR-005/006/008 那一族的静默截断。台账被钳短的后果是**已经用过的角度组合会被当成没用过再抽一次**，跨批次去重悄悄退化。现网台账还很小，等它长起来之前做掉 |
| 15 | `/health` 回显注入封顶 | **纯便利, 不是唯一手段** —— `open_project` 的返回里已经有 `counts.soft_rules_cap_per_scope`(`deskcore/core.py:330`, 直接取自 `MAX_INJECTED_MEMORIES_PER_SCOPE`), 拿一把 key 和一个 project_id 就能确认线上生效值。放进 `/health` 的好处是**不需要 key、不需要 project_id**, 改完 env 立刻能验。(初稿把这条写成「线上无法验证」—— 错的, codex review 指出, 已改) |
| ~~16~~ | ~~`memories.embedding` 回填~~ | ✅ **2026-08-28 两个入口都就位**：① MCP 工具 `reembed_my_rules` —— 写手/运维在 WorkBuddy 里一句话触发, 一次 50 条, 只补调用者自己名下的, `remaining` 归零为止；② CLI `python -m deskcore.cli reembed-rules --user <uuid>`。⚠️ **只管存量, 不是给「新规则没向量」兜底** —— 新规则本来就有向量：`db.upsert_memory` 在写入时就算(`db.py:1748`)。缺向量的 174 条来自：① 2026-08-28 用**裸 SQL** 灌的 66 条技艺库种子(绕过了 upsert_memory, 见 §4.5)；② 更早那批建于这段代码之前、或当时没配 GOOGLE_API_KEY 的。按人分布：写手A → 111 条、写手B → 44 条、owner → 18 条、写手C → 1 条(无孤儿行)。`my_rules` 的 counts 里会显示「缺向量：N」提醒。
**2026-09-20 复查：这一条实际只剩 1 条。** 现在全库缺向量的有 196 行，但其中 **195 行是 `memory_type='session'`**（`scope='project'`，最新一条停在 2026-08-19）——而所有召回路径都带 `memory_type.is.null,memory_type.eq.rule` 这道过滤（`store.py` 四处 + `db.py:1983`），**session 记忆从来不参与语义召回，缺不缺向量都一样**。真正缺向量的规则只有 **1 条**（global / confirmed / soft，2026-03-11 建的）。上面那个「174 条」把 session 一起算了进去，照着它去回填是在修一个不存在的问题 |
| 17 | 发牌按结果加权 | `v_angle_outcomes`（`011`）让「哪些坐标出了爆文」查得出来，但 `draw_angles` 仍均匀随机。触发条件：闸二有了验证过的特征、且每个主维度取值下已对上笔记的样本够分出高低；保留 15% 纯随机（D-065 续），只筛「写不出」、不筛「不够爆」（docs/31 位置 ④） |
| 18 | 入库判定出影子期 | 闸二之后把「落在历史最低 20%」「平台题库硬命中」标成 `revise`，**仍然不拦**（docs/31 §5.1）；到那时再定修改单要不要回给写手（现在刻意不回，见 `docs/deskcore.md` §3.8） |

---

## 4.5 个人技艺库种子（2026-08-28 已投放）

把 27 份项目调校笔记（约 25,000 字、381 条工艺批注）聚成 37 簇、经三路独立
质疑分档之后，按人写进各自的 `scope='global'` 库。

**写法上的三个决定**，每条都对应一句产品要求（「技艺库要跟着写的人自己长，
不能靠一个不写稿的人在后端调」）：

| 决定 | 为什么 |
|---|---|
| `scope='global'`，不是项目规则 | 读路径里 global 是**私有**的（`.eq("user_id", user_id)`），队友互相看不见。这是个人技艺，不是团队规范 |
| **每条只写进真正记过它的那个人** | 簇的 `owners` 字段有记录。只有一个人记过的就只进那个人的库——写进别人库里就是「后端下发」 |
| `applicability` 一律留空 | 方向档的初值**推不出来**：37 簇是在没有方向维度的前提下聚的，连质疑者点名为「方向分支」的三对（结尾截断 vs 收口、去品牌标签 vs 嵌品牌名、编号分点 vs 叙事）项目集都是交叠的。填上去就是猜。第一个方向标签留给写手用 `set_rule_state set_direction` 自己打 |

**分档与落库形态**

| 档 | 判据 | 条数 | `status` |
|---|---|---|---|
| A | 三路质疑零异议 | 9 | `confirmed`（进简报） |
| B | 2/3 通过，一票保留 | 8 | `candidate` |
| C | 无多数 | 14 | `candidate` |
| D | ≥2 票判品牌方向特有 | 6 | **不入库**，留项目层 |

B 档没有直接设成 `confirmed`，是因为每条都带一票保留意见——让写手自己
`promote` 比替她转正更符合上面那句要求，也顺带避开了下面这个坑。

**实际落库**（`source_feedback='craft-seed-2026-08-28'`）

| 人 | 种子 | 其中生效 | 其中试用 | 她原有 | global 合计 |
|---|---|---|---|---|---|
| 写手A（策略） | 31 | 9 | 22 | 18 | 49 |
| 写手B（执行） | 22 | 8 | 14 | 0 | 22 |
| owner | 13 | 7 | 6 | 1 | 14 |

另有 2 簇的记录人是 `other`（匹配不上花名册），**没写**。

### 4.5.1 灌之前必须先调 cap —— 差点造成的一次事故

`db._rank_memories_for_injection` 对 **7 天内新建的规则一律优先**，然后砍到
`MAX_INJECTED_MEMORIES_PER_SCOPE`。策略（写手A）有 18 条自己设了几个月的 global 规则，
cap 当时是 12：

| 灌入量 | 她的旧规则还剩几条进简报 |
|---|---|
| 9 条 | 3 条 |
| 31 条（原计划） | **0 条，持续 7 天，无提示** |

所以顺序是**先把 cap 调到 18（PR #72）并等部署落地，再灌种子**。调完之后
实测她的注入池是「9 条技艺种子 + 她自己票数最高的 9 条」，正好 18。

⚠️ 这也是为什么 B+C 档全进 `candidate`：22 条如果一起 `confirmed`，即使
cap=18 也会把她的旧规则重新挤空。

### 4.5.2 怎么撤

全部种子带同一个标记，撤销是一条语句：

```sql
delete from autowriter.memories
where source_feedback = 'craft-seed-2026-08-28';
```

只撤某一个人的，加 `and user_id = '<uuid>'`。**原始的 27 份笔记在
`projects.calibration_notes` 里一个字没动**——种子是 `memories` 的新增行，
两者互不影响。

---

## 5. ⚠️ 已知的「文档与实际不一致」

这一节单独存在，因为本仓反复栽在同一种坑上：**文字写着已经有了，实际没有，
而且不报错**。发现新的请追加到这里。

### 5.1 `versions.embedding` 生产库里一条都没有 —— 所以"复用历史向量"复用不到

`docs/deskcore.md` §4.1.1 原本写着「历史行有向量就**直接复用**，只有缺的才补算——
几千条重算既慢又费钱」。

**实测：`autowriter.versions` 5,532 行，`embedding` 非空的是 0 条。**

所以 backfill 时 `reused_embeddings` 会是 0，4,574 条标题向量**全部现算**。
量级不大（几分钟、几毛钱），但你要知道它会真的去调 API，而不是像文档暗示的那样大部分白拿。

**为什么会一条都没有**——这条路径上每一层都是静默的：

| 层 | 位置 | 失败时的行为 |
|---|---|---|
| 取向量 | `dedup.py:58` `embed_texts` | 没 client / API 报错 / SDK 形状变了 → **返回 `None`**，不抛异常、不打日志 |
| 调用方 | `app.py:522` | `if not new_vecs: return` → **整个 embedding + 查重段直接跳过** |
| 落库（批量） | `db.py:1339` `bulk_update_version_embeddings` | docstring 明写「errors are swallowed so an embedding failure never blocks the user's batch」 |
| 落库（单条） | `db.py:1313`（在 `update_version_content` 里） | `except Exception: pass`，注释写着「保持静默」 |

叠加上 `config.py` 的 `ENABLE_DEDUP_REGEN` **默认是 `"0"`**（查重命中了也不重生、
不拦，只写一条 UI 警告），以及 R-034 记过的 `_parse_pgvector` 缺失（PostgREST 把
`vector(768)` 序列化成字符串，不归一则 `cosine_similarity` 因长度不等**静默返回 0.0**，
"跨批语义查重的 DB 历史池自上线起 0 命中"）——

**结论（可查证的部分）**：老工作台的语义查重在生产里**没有历史向量可比**，
而且这条路径的每一层失败都不可见。这足以解释"跨批次越写越像"这个症状，
但不宜断言它是唯一原因——重复率还受提示词侧 `historical[-20:]` 截断、
正例池 recency top-5 趋同回路等因素影响（`docs/deskcore.md` §1.1 列了四个根因）。

**给 deskcore 的直接启示**：`check_drafts` **绝不 fail-open**（`deskcore/README.md`
三条纪律之一）就是冲着这个来的。查重挂了必须抛，不能静默放行。

### 5.2 `memories` 里没有任何 `hard` 规则

**实测：303 条记忆，`severity` 全是 `soft`，`hard` = 0。**

`SKILL.md` 里**曾经**写着「如果 `counts.hard_rules` 是 0 而用户以前明明定过规则，
说明可能传错了 project_id，问一句」——**不是传错，是真的一条都没有**。照那句执行，
模型每次开工都会怀疑 project_id 传错并问一遍。

> **2026-08-28 已改**（见 §5.8）。`SKILL.md` 和 `deskcore/tools.py` 的
> `open_project` docstring 两处都改成了「`hard_rules=0` 属于正常」，真正该起疑的
> 判据是 `soft_rules` 与 `soft_rules_pool` **同时**为 0。上面那句引文保留在这里
> 是为了记住这个坑长什么样，**不要照它去改代码**。

P0 硬约束层是「规则不忘」的实现机制，在有 hard 规则之前它是空转的。
见待办 #4。

### 5.3 `draft_fingerprints` 是空表 ✅ **已解决（2026-08-26）**

原文记的是"实测 0 行"。**已回填 3,678 行 / 44 个项目**，见 §1.5。

⚠️ **但只覆盖两个 owner，这条约束现在仍然成立。** `b907ec9d`（6 个项目 /
504 items）按"调教痕迹"的口径被跳过了，它的历史稿**至今没有指纹**：

> `check_drafts` 比的是**项目指纹**，跟这个 owner 有没有调教笔记毫无关系。
> 筛选口径当初是按"值不值得投入回填成本"定的，而**保护范围不是按那个口径
> 划的**——两件事被混过一次。所以只要 `b907ec9d` 拿到 `DESKCORE_KEYS` 里的
> 一个条目接上来，它那 504 条老稿子对查重就是隐形的：老稿重发会被当成新的
> 放行，而 `check_drafts` 只在 summary 里报一句 `empty_history_warning`，
> **不会拦**。
>
> **要么先给它跑回填，要么别给它发 key。**（codex review · aw#68）

### 5.4 历史教训：`backfill_fingerprints` 曾经根本不存在

CLI 子命令、设计文档、PR 描述、连"部署必跑一次"的措辞都写好了，唯独没写函数体，
`deskcore.cli backfill` 每次都 `AttributeError`——**回填这件事从头到尾没发生过，
而所有文字都写着它已经有了**。`py_compile` 抓不到（属性错误是运行期）。

现在 CI 有一步反射 `cli.py` 里所有 `core.xxx(` 调用、逐个断言存在。

留在这里是因为它是本节存在的理由：**别信文档，去查库、去 curl**。

### 5.5 `db.py` 的注释引了一个不存在的函数名（本次已修）

`db.py:1625` 的 docstring 写着「分页写法照搬本文件 `_fetch_recent_titles(:1462)` 那套」。

**全仓搜不到 `_fetch_recent_titles`。** `:1454` 上的真名是
`_collect_recent_canonical_versions`。

值得记一笔的是这条错误**已经传播过一次**：autowriter#57 的 PR 描述里照抄了这个名字和行号，
而那份描述是照着注释写的、没去查函数是否存在。这正是 truth-vault `DECISIONS.md` D-042
第 5 节记的那个错法——**按注释判断代码，而不是按代码**。

本次已把注释改成正确的名字和行号。**引用 `file:line` 之前先 grep 一下真的有没有。**

### 5.6 部署文档漏掉了一半迁移，而生产库其实只跑过 `001`（2026-08-26，已修）

三处同时不一致，任何一处单独看都不显眼：

| 哪儿 | 写的 | 实际 |
|---|---|---|
| 本文 §0 | 「schema 也上了生产」 | 只有 `001`。`002`/`003`/`004`/`005`/`006` 一个都没有 |
| `docs/deskcore.md` §4.1.1 | 「跑 `001`，以及后续的 `002` / `003` / `004`」 | 少写了 `005` 和 `006` |
| `migrations/README.md` 清单 | 只列到 `005`，并写「五个迁移都不跑也不会坏」 | `006` 没进清单，**而且它不跑就是硬失败** |

照着这三份文档部署的人会漏掉 `005`（短稿整段照搬长稿从此抓不到，而 `check_drafts`
只在 `summary` 里埋一句没人看的 warning）和 `006`（现有工作台的审稿按钮直接抛
PostgREST 原话）。**两边都不会有任何东西提醒他漏了**——又一次同样的形状。

三道处理，一道比一道靠前：

1. **文档改对**（三份都改了）；
2. **`python -m deskcore.cli doctor`** —— 此前没有任何办法一眼看出库跑到第几个
   迁移，只能手写 `information_schema` / `pg_proc` 查询。判据与真正消费这些迁移
   的代码同源（`store.rpc_missing`）；
3. **`tests/test_migration_doctor.py` 钉死**：`migrations/*.sql` 的每个文件名必须
   出现在本文、`docs/deskcore.md`、`migrations/README.md` 三份里，且必须被 `doctor`
   探到。钉的是【被禁止的形态】（新增迁移漏进文档 / 漏进 doctor），不是"代码现在
   长这样"——所以以后加迁移忘了写文档会**当场红**，而不是等下一次部署踩到。

顺带把 `db.update_item_status` 缺列时的报错翻译成人话（原来抛的是
`column "decision_source" ... does not exist`，点「通过」的人看到那句完全不知道
该做什么）。**刻意不降级**：去掉三列重试一次就等于让机器判定继续伪装成人工反馈
去污染 TV 的评估模型，正是 COR-004 要治的那件事。

### 5.7 浏览器侧的 MCP 客户端一个都连不上（2026-08-27，已修）

第一次真的往 WorkBuddy 上挂就炸了，报的是：

```
streamableHttp connect failed: fetch failed
sse connect failed: sse connect timed out after 12000ms
```

**SSE 那条可以忽略**——服务端是 `stateless_http=True`，压根没有老的 SSE 端点，
客户端两种传输都试是正常行为。真正的问题是 `fetch failed`。查出来是**两个**
独立的毛病，都属于本仓那个老病：*部署显示健康、curl 全绿、功能整个不可用*。

**一、整个服务一行 CORS 头都不发。**

浏览器/Electron 渲染层在发带自定义头的请求前，会先发一个 `OPTIONS` 预检。
预检**按规范就不带任何自定义头**，也就不带 `X-Deskcore-Key`——于是它一头撞进
鉴权中间件，拿到 401。而浏览器对「预检没通过」的报法是 `TypeError: fetch
failed`，**不是 401**。客户端那头看到的是一个传输层错误，怎么查都查不到鉴权
上去。

为什么一直没发现：**所有手工验证都绕开了 CORS**。curl 不做预检；浏览器地址栏
直接打 `/health` 是同源导航，也不做预检；REST 的 `/tool/{name}` 自测同样是
curl；CI 的冒烟测试用 TestClient 直接发 `initialize`，也不做预检。于是每一条
验证路径都是绿的，而真实客户端一个都连不上。

修法是加 `CORSMiddleware`，**必须注册在鉴权中间件之后**——Starlette 里最后注册
的跑在最外层，装在里面等于没装：唯一会被拦的请求（401）恰恰是最需要被客户端
读到的那个。`allow_credentials` 必须是 `False`：本服务的身份靠显式传的 key、
从不靠 cookie，浏览器不会自动附上，所以放开 origin 没有 CSRF 面；而且开了
credentials 时浏览器**拒绝**通配的 `Access-Control-Allow-Origin`，两者不能同时要。

**二、`/mcp` 不带斜杠时每次都先吃一个 307。**

`app.mount("/mcp", ...)` 建的 `Mount` 正则是 `^/mcp(?P<path>/.*)$`，光秃秃的
`/mcp` **匹配不上**，落到 Starlette 的 `redirect_slashes` 兜底：307 跳到 `/mcp/`。
而文档、CI、给客户端的地址写的全都是不带斜杠的那个。

平时看不出来，是因为验证用的东西**都自动跟随重定向**（`curl -L`、TestClient、
httpx 默认）。跨源时这一跳是独立的失败路径：预检是针对 `/mcp` 做的，跳到
`/mcp/` 后按 Fetch 规范要重新预检，各家实现对「预检过的请求能不能跟重定向」
处理并不一致——失败的报法同样是 `fetch failed`，同样零痕迹。

修法是一个纯 ASGI 中间件把 `/mcp` 就地改写成 `/mcp/`。**刻意不用**
`@app.middleware("http")`：那是 `BaseHTTPMiddleware`，会把响应体收进内存再吐
出去，对 MCP 的流式响应有害。

**三道闸，都钉的是被禁止的形态：**

1. `tests/test_deskcore_cors.py`（19 条）——预检不许 401、401 本身必须带 CORS 头、
   CORS 必须在 `user_middleware[0]`、通配 origin 与 credentials 不许同时开、
   `/mcp` 不许 307（`follow_redirects=False` 是这条的全部意义，默认跟随的话 307
   和 200 看起来一模一样）。另有两条防回归：带 `Origin` 不等于免鉴权、
   `/mcpfoo` 这种前缀撞名的路径不许被顺手改写。
2. **CI 的 deskcore 冒烟测试加了预检那一段**——就接在原来那两条
   （lifespan / 421）后面，因为这是同族的第三个。
3. `/health` 现在回显 `mcp_allowed_origins` / `mcp_allowed_hosts`。
   `_register_mcp` 的注释里原本就写着「`/health` 会回显当前生效的口径」，
   **而实际上没有**——写了但没实现，又是一次"说有其实没有"，一并补上。

### 5.8 新品牌根本进不来，而任何一份文档都没写（2026-08-27，已修）

团队第一次真用起来就撞上了。要给六个新品（SPX / XIWU / LNKT / BJS藻油 / ANSHEN / TUGE）开项目，模型如实回答：

> 这六个我这边都建不了——不是没努力，是 deskcore 这套工具里压根没有「新建项目」这个动作。

它没说错。建项目的代码当时只在 `projects.py`（老 Streamlit 页面，2026-12-22 删了）里，MCP 这侧一个入口都没有；而 skill 又强制「动笔前必须先 `open_project`」。**想建建不了，想跳过又不让跳。**

这个缺口的性质值得记一笔：它不是 bug，是**整条路径从没被走过**。上线检查表里每一项都绿——迁移跑完了、`/health` 全绿、12 个工具都在、端到端验过一轮——因为那轮验证用的是**已经存在的项目**。「新项目怎么来」这一步在任何一份文档、任何一条 CI 断言里都不存在，于是它既没被实现也没被发现，直到有人真要开新品。

修法与三条设计决定见 [`docs/deskcore.md` §3.0](deskcore.md)。CI 的 deskcore 冒烟现在会断言 `create_project` 在 MCP 工具表里、且 schema 里**没有任何归属参数**。

顺带修了 `SKILL.md` 里一句会**每次都误报**的话：原文写着「如果 `hard_rules` 是 0 而用户以前明明定过规则，说明可能传错了 project_id，问一句」——而 §5.2 早就实测出 `hard` 全局为 0。照那句话执行，模型每次开工都会怀疑 project_id 传错并问一遍。现在改成明说 `hard_rules=0` 是正常的，真正该起疑的是 `soft_rules` 也为 0。

---

## 6. 在本仓迭代时要知道的

### 6.1 CI 里已有的闸（改代码前先看一眼会被哪条拦）

| 步骤 | 拦什么 |
|---|---|
| `deskcore selftest` | 查重硬闸 + 发牌 + vendor 词表完整性 |
| 迁移在真 PostgreSQL 上跑 | 空库 → `000` → `001..005` → 再跑一遍验幂等 → 抽查表/函数 → 下推 SQL 与 Python 逐例比对（审计 SUP-010/COR-014） |
| `pytest tests/` | 护栏（价档前缀 / 规则解析 / 笔记去重）+ **归属校验**（含一条 AST 断言：新加工具忘了加校验会红）+ 两条 `xfail(strict)` 立案（SUP-006 / COR-014） |
| round-5 回归 | fail-closed / 规则口径 / 触发器条件 |
| round-6 回归 | **回填函数存在** / 撞车归因 / 坐标块完整 |
| round-7 回归 | 空开头 / key map / 翻页 / 角度洗牌 |
| round-8 回归 | 蒸馏搬给调用方模型的两步闭环 |
| app 真的能起 | `/health` 不炸 + MCP 能握手 + 越权拒绝真的返 403 |
| 真实 import 图 | 抓依赖 API 漂移 |
| supabase schema-aware client 契约 | TV 通道 2 sync 依赖 |
| `list_items_for_batches` 必须分页 | 假件带 `server_cap`，模拟 PostgREST 把请求钳短 |

### 6.2 三条不能破的纪律

1. **fail-open 只有四个工具，别扩大。** `_safe()` 包装会把异常变成一个**看起来成功**、
   只多一个 `error` 字段的结果，`hint` 里还写着"写稿可以继续"。目前只包了
   `list_projects` / `borrow_lessons` / `my_style` / `my_rules` —— 读，且拿不到只是
   少点参考。这个集合被 `ci.yml` 的 `SAFE_OK` 钉死，增减都会红。

   **`open_project` 刻意没包**（`tools.py` 里 `_safe` 的 docstring 专门讲了原因）：拿不到 P0
   硬约束就照常开写，产出的是违规内容，而调用方看到的是一份 `p0` 为空的**正常简报**。
   `store.shared_memories()` 为此故意不吞异常，外面再包一层 `_safe` 等于把那个设计
   原样抵消掉。**写类工具**（`draw_angles` / `commit_drafts` / `record_rule` /
   `record_edit` / `label_example`）同理，全都不包。

   ⚠️ **`PermissionError` 是 `_safe` 的显式例外**（审计 COR-015）：归属校验的拒绝
   原样上抛，不包成降级结果。理由和上面同一条判据——权限拒绝不是"这次没拿到"，
   重试也一样，而包住它会让调用方模型继续拿同一个错 `project_id` 试下一个工具。
   REST 层映射成 **403**（401 = key 没过；403 = key 过了但项目不是你的；500 = 真故障）。

   `check_drafts` 更不能包 —— 查重出错必须抛，理由见 §5.1。

   判据一句话：**失败之后调用方还会不会当作成功继续往下走。会 → 不能包。**
2. ~~别在 `deskcore/__init__` 之前 import `db`~~：2026-12-22 起不用管了。`db.py` 那层 Streamlit 缓存随老界面删了，
   每次都真读库；`AW_DISABLE_ST_CACHE` 只剩 `/health` 回显。
3. **读 embedding 必须过 `db._parse_pgvector`。** 不归一则 `cosine_similarity` 静默返回
   `0.0`——查重变哑弹且不报错（R-034）。`store.py` 已在读取边界统一处理。

### 6.3 分页（2026-08-23 审计）

`fetch`/翻页类查询必须带**唯一且稳定**的排序键。`created_at` 在 bulk insert 下大量并列
（同一语句共享 `NOW()`），无序 OFFSET 跨页会漏行/重行，**而且不报错**。

终止判据是**空页**不是**短页**——PostgREST 的 `max-rows`（本库实测 **1000**）会把请求
钳短，按短页收工会静默截断。offset 按**实拿到的行数**前进。

`_collect_recent_canonical_versions`（`db.py:1454`）和 `list_items_for_batches` 是两个正确范例。

### 6.4 不要再立第四套语言规则

已经有三套并列口径了。分工：

| skill | 管什么 |
|---|---|
| `human-writing` | 这一篇读起来像不像人写的（去 AI 味、禁用句式、跨篇指纹） |
| `bywood-writing-desk`（本仓） | 这一批守不守项目规则、跟历史重不重 |
| `seeding-prompt-refiner` | 提示词本身怎么迭代 |

deskcore 落地后，`seeding-prompt-refiner/references/cross-batch-diversity.md` 里那四套
**用户手动维护**的补偿机制（角度编号库 / 历史回避清单 / 跨批次分布档案 / 账号差异化种子）
可以全部退役——它自己就标注了那是"过渡方案，不是长期方案"。

### 6.5 协议升版怎么发（以 2026-11-13「写作台排第一」这一版为例，`2d357c4b6075` → `6f23eba491fd`）

协议正文或 skill 头改了一个字，版本号就变，写手要重新导入一次 skill。顺序不能换：

**合并前（改的人做）**

1. 改 `deskcore/protocol.md` 和 / 或 `skills/bywood-writing-desk/SKILL.md` 标记行以上的头。
2. `python -m deskcore.cli sync-skill`，再 `python -m deskcore.cli sync-skill --check`：两边要是同一个新版本号。
3. 这一版对写手来说有值得说的变化：在 `deskcore/skillcheck.py` 的 `WHATS_NEW` 里加一行 `"新版本号": "一句大白话"`（它在升级提醒的第一行里）。不加也行，提醒就只说有新版。
4. `docs/deskcore.md` 加一节写为什么改、新旧版本号。全量 pytest、`python -m deskcore.cli selftest`。CI 和线上一样跑两版：写作台 3.12、每晚同步 3.13（2026-12-30 起，以前是 3.11）。本机是更新的 Python 时，另用 3.12 跑一次 `python -m compileall -q *.py deskcore/`（更新的版本才认的写法本机测不出来）。

**合并后（owner 做，按这个顺序）**

1. 等 PR 的 CI 全绿再合并到默认分支（CI 红着不合：服务端起不来而默认分支上已经是新 skill，重导的人会被旧服务端判成版本不一致）。升级提醒里的地址指的就是默认分支上的 `skills/bywood-writing-desk`，合并了那里才是新版。
2. 等 Railway 部署完，打 `/health`（不用 key）：`build.commit` 是合并的那个提交，`build.protocol_version` 是新版本号（这一版是 `6f23eba491fd`）。不是，就去 Railway 看那次 build，**先不要通知写手**：服务端还是旧版时重导，她们拿到的新 skill 反而会被判成版本不一致。
3. 部署好之后才跟写手说一声（这一版的原话，三行，可以直接发群里）：

   > 写作台更新了：和别的 skill 一起用时，写作台现在排第一，别的 skill 只当参考。
   > 麻烦每人重新导入一次 skill：在 WorkBuddy 里说「更新技能/bywood-writing-desk」。
   > 导完开一个新对话再写，别的都不用改。

   不发也行：谁手上是旧版，下一次开项目时开场就会出现那三行升级提醒（`skill_update.message`）。
4. 过一两天看还有没有旧版在用：`curl -H "X-Deskcore-Key: <你的 key>" <服务地址>/skill-versions`，`writers_24h.outdated` 是 0 就都换完了；`outdated_versions` 里是还在用的旧版本号（只有计数，没有是谁）。

**写手做的只有一件**：在 WorkBuddy 里说「更新技能/bywood-writing-desk」（或者从升级提醒里那个地址重新导入），然后开一个新对话。`DESKCORE_SKILL_FROM_DESK=1` 之后换成：从提醒里的地址下载，在 WorkBuddy 里卸载旧的、上传新的（通知写手的那段话也照着改）。已经开着的对话里 skill 还是旧的那份。

**没重导之前不会坏。** 旧版 skill 对新服务端：所有工具照常，入口工具多回一个 `skill_update`（升级提醒）；开场核版本时 `get_protocol` 把新正文发下去，模型照新正文执行。这一版另外两处不靠 skill：MCP `instructions` 和入口工具回包的 `desk_first`，部署完就生效。只有 skill 的 `description`（平台据它决定加载哪个 skill）和「整场都在系统提示里」这两样要等重导。

**要撤回**：revert 那个提交再部署，版本号回到 `2d357c4b6075`；已经重导的写手会收到一次升级提醒（指回旧版），再导一次。能不撤就不撤，往前修一版。

### 6.6 哪些合并会重新部署写作台（2026-12-02，写作台的 `build.watchPatterns`）

> **2026-12-10 起（S-27）**：Railway 2027-01-01 起不读仓里的 `railway.json`。写作台的设置（含下面的 Watch Paths）已经只在 Railway 服务设置里，`deskcore/railway.json` 和没在用的 `deskcore/railway.cron.json` 已删。改设置：先在 Railway 改，再改抄本 `docs/railway-service-settings.json`（改它不部署），`tests/test_railway_watch_patterns.py` 读抄本、并钉住仓里不再出现 `railway.json` / `railway.toml`。下面写「`deskcore/railway.json`」的地方都按「Railway 服务设置 + 抄本」读。

写手白天一直开着写作台，每次部署都会重启服务、打断正在写的人。所以 `deskcore/railway.json` 加了路径过滤（写法和 JevforCoentent、truth-vault 一样）：第一条 `**` 先全部包含，后面只排除服务运行和构建都不读的路径：`docs/`、`tests/`、`.github/`、`scripts/`、`migrations/`，以及根目录的 `README.md`、`HANDOFF.md`。

- **只动这些路径的合并不部署、不重启。** 所以 `/health` 的 `build.commit` 可以落后于 `main` 的最新提交，该对上的是最后一次动到别的路径的合并。动到别的任何文件（`deskcore/`、`skills/`、`clients/`、根目录的 `.py`、`requirements*`、`Procfile`，以及这里没列的新路径）照旧部署。空提交也不再触发部署，要原样再部署一次就在 Railway 控制台手动点。
- **`skills/`、`clients/` 不排除**：服务运行时按路径读它们。`skills/bywood-writing-desk/SKILL.md` 的头和 `deskcore/protocol.md` 一起算协议版本号，`clients/dsh-plugin-index/index.json` 是 `GET /dsh/index.json` 每次现读的。`migrations/` 能排除：代码里只按文件名提到它们（`doctor` 的提示），不读文件；迁移照旧在 SQL Editor 手动跑。
- **改排除项之前**：只能排除服务不 import、也不按路径读的路径。`tests/test_railway_watch_patterns.py` 钉住：第一条是全包含、后面只有排除项、目录成对写（`!/docs/` 和 `!/docs/**`，按 git 的规则只写后一条排除不掉）、排除项碰不到 `deskcore`、`requirements`、`Procfile`、`skills`、`clients` 和服务 import 到的根目录模块；从 `deskcore.app` 走得到的代码不 import 被排除的目录，也不用常见写法拼出指向它们的路径。拼出来的文件名、环境变量给的路径它抓不到，加读文件的代码时自己看一眼。排除项写错或漏写，最坏是和以前一样每次合并都部署。
- **只管写作台这一个 service。** tv-sync 的 cron service 没加过滤，和以前一样（12-10 读回时它已经不指配置文件，设置在 Railway 里，抄本见上）。

**合并后怎么验证**（三步都看到才算生效）：

1. 加上这份配置的那次合并改了 `deskcore/railway.json`，Railway 上写作台应当有一条新部署，部署完 `/health` 的 `build.commit` 是那次合并。
2. 之后第一次只动被排除路径的合并（比如只改 `docs/`）：GitHub 上那个提交的状态里，写作台这个 service 显示 "No deployment needed - watched paths not modified"；合并后等 15 分钟左右，Railway 上没有新部署，`build.commit` 不变。
3. 之后第一次动到 `deskcore/` 或别的没排除路径的合并：Railway 上必须有一条新部署，`build.commit` 变成那次合并。没有就是全包含那条没起作用：先在控制台手动部署一次，再按下面撤掉、查原因。

**要撤回**：从 `deskcore/railway.json` 删掉 `watchPatterns` 那一段（`"//"` 里那句说明一起删），`tests/test_railway_watch_patterns.py` 也删掉（它钉着这一段），合并；然后在 Railway 控制台给写作台手动部署一次（照理这次合并改了 `deskcore/railway.json`，会自己部署；但要是撤回正是因为过滤没按预期起作用，这次也未必，手动补一次最稳）。

---

## 7. 相关文档

| 文档 | 在哪 | 讲什么 |
|---|---|---|
| `docs/deskcore.md` | 本仓 | 设计原理、工具面、为什么这么拆 |
| `skills/bywood-writing-desk/SKILL.md` | 本仓 | 写作台协议（给模型看的） |
| `deskcore/README.md` | 本仓 | 目录结构 + 三条纪律 + 快速自测 |
| `migrations/README.md` | 本仓 | ⚠️ 没有自动执行机制——SQL Editor 粘贴或 MCP `apply_migration`，建议先过 branch 库 + `get_advisors`。**加表/加列必须 `migrations/` 和 `db.py::CREATE_TABLES_SQL` 两边都改** |
| `DECISIONS.md` D-041 / D-042 / D-043 | truth-vault | 外置为 MCP 的决策 / 分页与互斥锁 / 迟到决策时间窗 |
| `docs/10-sister-repo-followups.md` R-034 | truth-vault | 跨仓待办总账 |
| `docs/15` / `docs/19` | truth-vault | librarian 接入说明与 quickstart |
| `docs/00-decisions.md` #4 / #7、`docs/31` §5、`docs/02-design-review-2026-09-23.md` §4–§5 | JevforCoentent（judge） | 入库判定的拍板（advisory、8 秒、影子期）、数据出境口径、接入清单；`judge/api.py` 是 `/judge_draft` 的契约 |
