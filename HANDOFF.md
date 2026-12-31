# 写作台（autowriter）交接

> 第一次来，先读 truth-vault 的 [系统总览](https://github.com/TangVarie/truth-vault/blob/main/docs/system-overview.md)：六个仓库各管什么、每天什么时候跑什么、出问题先看哪里。要动手改东西，再读 [动手规矩](https://github.com/TangVarie/truth-vault/blob/main/docs/working-rules.md)。
> 待办只有一份，在 truth-vault 的 [OPEN-ITEMS.md](https://github.com/TangVarie/truth-vault/blob/main/OPEN-ITEMS.md)；决定在 [DECISIONS.md](https://github.com/TangVarie/truth-vault/blob/main/DECISIONS.md)（下文写的「TV D-xxx」就是它）。这一页只写写作台自己的。
> 默认分支是 `claude/xhs-content-workstation-BSEuH`，**不是 `main`**。12-31 和更早的进展段落原样挪到了 [docs/history/](docs/history/HANDOFF-aw-2026-12-10-to-12-31.md)。

## 线上跑着什么

Railway 上两个服务，都从默认分支部署，用同一个 Supabase 库的 `autowriter` schema：

- **写作台**（`uvicorn deskcore.app:app`，服务名 `autowriter`）。写手在桌面插件里写稿，插件里的模型经 MCP 调它。发牌、借卡、查重、存档、拼交付稿、查规则、导出到飞书、评论、项目背景卡、行业知识都在这里。**它自己一次大模型都不调**，写字的是写手那边的模型；要判断的事去问 JevforCoentent，借卡去问 truth-vault 的馆员。
  - `/health` 看三样：`build.commit`（合并提交的前 12 位；只动文档的合并不部署，落后几个提交是正常的）、`build.protocol_version`（协议版本）、各依赖是不是 ok。
  - 两种给人看的页面：**交稿页**（一批稿子排好版，能逐篇复制）和**规定页**（写手看、改自己的规则和写法）。链接带签名，规定页的个人链接能改东西，**别转发**。
  - 给运营面板（linkcheck）用的接口都在 `/ops/` 下：背景卡、项目代号、抽文件的字、行业知识、首页流程图的数、精品贴指标。钥匙是 `DESKCORE_OPS_TOKEN`，两边各配一份。
- **晚间对账**（`python -m deskcore.cli tv-sync --all --write-tv`，服务名 `victorious-delight`，每天 22:00）。把 truth-vault 当天入库的帖和写作台存过的稿子按内容对上号，对上的写回 truth-vault；对不上的帖补录进写作台，以后查重也会和它比。

写手的客户端是 DSH 桌面端里的「写作台」插件（`clients/dsh-plugin/`，现在 1.2.0），会自己从写作台取协议。还在用 WorkBuddy 的，协议在 `skills/bywood-writing-desk/`，要手动重导。

**现在的开关**（都在写作台的 Railway 变量里，完整的一张表在 [docs/deskcore.md](docs/deskcore.md) §4.1）：

| 变量 | 现在 | 说明 |
|---|---|---|
| `DESKCORE_CONTEXT_CARD` | 开 | 开项目、写评论时带上项目背景卡（TV D-224） |
| `DESKCORE_KNOWLEDGE` | 开 | 行业知识，只有核过的条目给写手（TV D-238） |
| `DESKCORE_CONTEXT_LIBRARIAN` | 关 | 2027-02-08 以前保持关（TV D-224） |
| `DESKCORE_W62_HOLDOUT`、`DESKCORE_W62_READER_NUMBERS` | 代码默认开 | 2027-02-08 以前**别碰** |

## 改之前要知道的

1. **2027-02-08 以前，给卡规则、判稿口径、打分模型不动。** 有一个对照实验在跑，动了就读不出来。拿不准的先查 `OPEN-ITEMS.md`。
2. **新功能只做在 `deskcore/`。** 根目录的 `db.py`、`memory.py`、`generator.py`、`validator.py` 这些是老网页工作台留下来的，写作台还在 import，改了会影响线上。老网页的代码 12-22 删了（TV D-262），别加回来，有测试守着。
3. **写作台永远不挡交付。** 判稿、借卡、查规则超时或报错，都照样让写手交稿，只如实说一句这次没判成。反过来，**拿不到项目硬规则、查重出错必须报错**，不能装作成功。哪几个工具允许失败了还往下走，CI 里钉着名单（`docs/deskcore-runbook.md` §6.2）。
4. **动协议要按顺序来。** `deskcore/protocol.md` 或 skill 的头改一个字，协议版本就变。改完跑 `python -m deskcore.cli sync-skill`，步骤在 runbook §6.5。只是参数和返回值的说明，写在 `deskcore/tools.py` 的函数说明里，不用动协议。
5. **几份文件和别的仓库一字不差**，改了要一起换：`deskcore/context.py`、`deskcore/knowledge.py`（sanshengliubu 有副本）；`relay_failover.py`（truth-vault、JevforCoentent 各一份）；`deskcore/vendor/`（从 truth-vault 整份拿来，别在这里改）。
6. **面板和写作台谁先上线都不能坏。** `/ops/` 下加接口、加字段，另一头没上的时候要能照旧。
7. **代码要能在迁移还没跑的库上跑。** 缺表缺列就退回老办法、日志说一句。每个迁移不跑会怎样，写在 `migrations/README.md`。到 033 为止，生产库都跑过了。
8. **这个仓是公开的。** 客户名、人名、飞书表的标识、稿子原文、密钥的值都不能进来，提交信息和 PR 也算（动手规矩第 2 节）。

## 怎么测、怎么合

- 用 Python 3.12：`pip install -r requirements.lock -r requirements-dev.txt -r deskcore/requirements.txt httpx`，再 `python -m pytest -q`。用系统自带的 Python 会因为包的版本不对假红一大片，先建一个干净的 venv。
- 另外两条离线检查：`python -m deskcore.cli selftest`（查重、发牌、词表）；`python -m deskcore.cli sync-skill --check`（协议和 skill 一不一致）。
- 自动检查跑两版 Python，和线上一样：`smoke` 用 3.12（写作台），`nightly-sync-python` 用 3.13（晚间对账）。`smoke` 里有几段会**读源码里的字符串**，把函数挪了地方会红，要跟着改那段检查。
- **合并就会重启写作台，打断正在写稿的人。** 例外是只动 `docs/`、`tests/`、`.github/`、`scripts/`、`migrations/`、`README.md` 和这一页。`AGENTS.md`、`CLAUDE.md`、`skills/`、`clients/` 会重启。
- 登记一版新插件（`clients/dsh-plugin-index/`）也是一次会重启的合并。顺序是先合代码，再按那次提交登记；先在负责人的桌面端更新试一次，再让写手更新。
- 合并步骤见 [动手规矩](https://github.com/TangVarie/truth-vault/blob/main/docs/working-rules.md) 第 3、4 节；写生产库见第 6 节。

## 再往下读

| 想知道 | 看哪里 |
|---|---|
| 每个功能怎么设计、为什么、怎么撤 | [docs/deskcore.md](docs/deskcore.md)。四千多行，按节号查：§3.x 是一个个功能，按时间往后排；§4 是部署和变量；§5 是踩过的坑 |
| 服务报错、迁移怎么跑怎么核、协议怎么升版 | [docs/deskcore-runbook.md](docs/deskcore-runbook.md) |
| 数据库每份 SQL 做什么、不跑会怎样 | [migrations/README.md](migrations/README.md) |
| 工具有哪些、运维命令 | [deskcore/README.md](deskcore/README.md) |
| 桌面插件怎么装、怎么改、怎么发版 | [clients/dsh-plugin/README.md](clients/dsh-plugin/README.md)、[clients/dsh-plugin-index/README.md](clients/dsh-plugin-index/README.md) |
| 某个改动当时怎么想的 | [docs/history/](docs/history/HANDOFF-aw-2026-12-10-to-12-31.md)，和 truth-vault 的 `DECISIONS.md` |

## 最近一批，上线后还要看的

以后每批进展写进 truth-vault 的 `DECISIONS.md`，这里只留最近一批。

| 上线 | 改了什么 | 还要看什么 |
|---|---|---|
| 12-31 | 运营在面板上给项目加一条「精品贴」指标，写作台没写够就在每批里自动排几篇，最多三分之一（TV D-311，`docs/deskcore.md` §3.72） | 日志 `ops goals goals=N matched=M`，`matched` 比 `goals` 少就是有项目在面板上没对上写作台代号。指标只放在内存里，重启后三分钟内面板会再交一次 |
| 12-31 | 精品贴单开一条通道，规则、参考帖、提醒都和产品贴分开（TV D-310，§3.71） | 第一批写出来以后，看写手照没照卡面那三条自查做 |
| 12-30 | 首页流程图五处数法改准（TV D-304，§3.65） | 没有 |
| 12-29 | 交稿后提醒写手可以直接导出到飞书（TV D-302，§3.70） | 2027-01-11 看有没有人用起来（`OPEN-ITEMS.md` 的 W-71） |
| 12-28 | 个人风格按人总结，写手自己在规定页上改（TV D-297，§3.68）；写手能把自己的规则分享给同事，每两周整理一次（TV D-299，§3.69） | 没有 |
| 12-28 | 桌面插件 1.2.0，能装在 DSH 0.4 上 | DSH 0.2.1 用的兼容版（Intel Mac）没动，换模式时提示不跟着换那个毛病它也有，没修 |
