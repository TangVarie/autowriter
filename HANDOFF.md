# autowriter / deskcore（aw）交接（2026-12-09 起）

> **先读 TV 的 [docs/handoff-2026-12-09-four-repos.md](https://github.com/TangVarie/truth-vault/blob/main/docs/handoff-2026-12-09-four-repos.md)**：四个库、两个会话的分工、等 owner 的、排了日子的都在那份里。待办只有一份，在 TV 的 `OPEN-ITEMS.md`；决定在 TV 的 `DECISIONS.md`。这一页只写 aw 自己的。
> 以前的交接（10 月到 11-23）原样挪到了 [docs/history/HANDOFF-aw-2026-10-to-11-23.md](docs/history/HANDOFF-aw-2026-10-to-11-23.md)。默认分支是 `claude/xhs-content-workstation-BSEuH`（不是 main）。

## 线上跑着什么

- **写作台 deskcore**（FastAPI + MCP，Railway）：发牌、借卡、存稿查重、拼交付稿、查规则（`check_rules`，编译结果来自 Jev）、导出回飞书（12-07 起写「撰稿人」一格，缺列就建）。`/health` 看 `build.commit`（合并提交前 12 位）和 `build.protocol_version`。
- **12-08 新上的**：迁移 025（规则留痕表 + 原子改动 / 撤销函数）、迁移 026（读 TV 当前策略版本，只读摘要），两份都已在生产跑过；项目背景卡（`project_context`，**暗着**，等 D-193 试做，另一个会话跟）；W-62 ②③（北京日的留出、读者评论数、曝光版本）。
- 写手端：WorkBuddy 或 DSH 桌面插件，协议改动要写手重导 skill 的只有值得每人重装一次才做。

## 手上做到一半的（2026-12-09）

**TangVarie/autowriter#201 规定页「用没用上」+ 写手自己停用 / 恢复 / 改字 / 删除**（本会话；本交接页也在这个 PR 里）。

- 规定页每条规则下面一行：下一批会不会带上（照写作台挑规则的同一处 `select_soft_rules` 算）、近 30 天查了几篇守住几篇、一共被记过几次；查不到的写「这条查不到(原因)」，只查了一部分的写「只查了一部分」。
- 做到：Codex 提的两条 P2 都修了（读规则池到点就停；题之外那部分代码没跑时「守住」要带限定），CI 绿，全量 6482 passed / 7 xfailed。
- 下一步：`@codex review` → 干净后转 ready → 闸门 → 合并（**最好 15:00 UTC 之前**：另一个会话的 aw#197 在那之后合，合之前会看两边有没有碰同样的文件）→ 核 `/health` → 量一次规定页的耗时。
- **自查留下的 5 条疑点（12-09 只核了第 1 条）**：合并前或之后逐条核，成立就修，不成立在这里划掉。
  1. 某条规则的题这一版没判回来时，页面跳过这一版，可 `check_rules` 判过这一版 → 这条的「查了几篇」少算。（一个复核者在本地用真的 `check_rules` 复现了。）
  2. `check_rules` 超时没判完的版本（那边绝不算守住），等 Jev 补完写进账本后，页面会照算守住。
  3. 停用 / 退役的规则，如果生效时编译过，页面显示「近 30 天查了 N 篇、守住 M 篇」（常是 0 / 0），而不是「这条查不到(现在不生效)」。
  4. 没接查稿的项目里，有题又有真能跑的代码检查的规则，被标成「这条查不到(这个项目没接查稿)」。
  5. 标题 / 正文那部分也有、但坏了（题形状不对或代码被拒）的规则，被标成「只看评论或话题」。
- 要是本会话没做完就断了：PR 开在 `claude/loving-mccarthy-v6g9uk`，照上面的下一步接着走。

**TangVarie/autowriter#197**（另一个会话）：tv-sync 复查 TV 改指向之前生成的写作台链接，默认 dry，15:00 UTC 以后合。

## 怎么测、怎么合

- venv 里装 `pip install -r requirements.lock -r requirements-dev.txt -r deskcore/requirements.txt httpx`（系统 python 没有 supabase，测试起不来）；`python -m pytest -q`。
- **CI 的 smoke**（`.github/workflows/ci.yml`）是十几段 `python - <<'PY'`，有几段**读源码字符串**（例如第 9 条「soft 规则过了相关性过滤」读 `build_writing_brief` 和 `select_soft_rules` 的源码）：把函数挪地方会红，要跟着改那段检查。本地跑法：把每个 step 的 `run` 抽出来逐段用 venv 的 python 跑。
- `python -m deskcore.cli selftest`；`python -m deskcore.cli sync-skill --check`。
- 合并流程见四库交接 §4；避开 00 / 08 / 16 UTC 整点前后。写作台的 Watch Paths（Railway 服务设置，抄本 `docs/railway-service-settings.json`）不看文档和本页。
- 写生产库只能走「本地重放两遍 → 复核 + Codex → 生产只跑一次 → 只读核」，而且要 owner 点过头（四库交接 §3）。

## 先读什么

1. `docs/deskcore.md`：设计和对接的唯一真源（§3.x 按时间排；§4 部署和环境变量；§5 踩过的坑）。
2. `docs/deskcore-runbook.md`；`migrations/README.md`（每个迁移不跑会怎样）。
3. `README.md`（四份 requirements 各管什么）；`clients/dsh-plugin*/README.md`。
