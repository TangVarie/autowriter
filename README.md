# autowriter：写作台

扶摇ROC 系统里的**写作台**：写手在桌面插件里写小红书稿子和评论，这里管项目规则、发角度、借经验卡、查重、存档、按规则逐篇查、导出到飞书。写字的是写手那边的模型，写作台自己不调大模型。

## 先看哪里

| 你要 | 看 |
|---|---|
| 第一次来，想知道整个系统怎么转 | truth-vault 的 [系统总览](https://github.com/TangVarie/truth-vault/blob/main/docs/system-overview.md) |
| 要改代码、合并、动数据库 | truth-vault 的 [动手规矩](https://github.com/TangVarie/truth-vault/blob/main/docs/working-rules.md) |
| 写作台线上跑着什么、改之前要知道什么、最近改了什么 | [HANDOFF.md](HANDOFF.md) |
| 有什么没做完 | truth-vault 的 [OPEN-ITEMS.md](https://github.com/TangVarie/truth-vault/blob/main/OPEN-ITEMS.md)，只有这一份 |

默认分支是 `claude/xhs-content-workstation-BSEuH`，不是 `main`。**这个仓是公开的**，客户名、人名、表的标识、稿子原文、密钥都不能进来。

## 一批稿子怎么走

写手只说话，下面这些工具由写手那边的模型按[协议](deskcore/protocol.md)去调：

1. `list_projects`、`open_project`：找到项目，拿回一份简报：客户红线、项目规则、背景卡、这个人的写法。规则每次都重新带，不靠对话记着。
2. `draw_angles`、`borrow_lessons`：给每篇发一组不重样的切入点；从 truth-vault 借几张爆款经验卡。
3. 写完先 `check_drafts`：和这个项目以前所有的稿子查重，再查同一批里撞没撞。
4. `score_drafts`：存档，请判定服务打参考分，拼成交付稿，给一个排好版的页面链接。`check_rules` 再按项目规则逐篇查一遍。都只给建议，不拦交付。
5. 写手说「导出到飞书」时 `export_to_feishu`：在项目表里建一行，带着稿件编号。
6. 写手改过的地方用 `record_edit` 收回来，攒成这个人的写法；说「以后都这样」的用 `record_rule` 记成规则。
7. 发出去以后，每天 22:00 的 `tv-sync` 把帖子和存过的稿子对上号。

写评论走 `comments_for`（按帖子链接取简报）和 `score_comments`。全部工具在 `deskcore/tools.py` 末尾的 `TOOLS`。

## 部署单元

| 单元 | 入口 | 部署配置 | 状态 |
|---|---|---|---|
| deskcore MCP 服务 | `deskcore/app.py`（`uvicorn deskcore.app:app`） | Railway 服务设置（抄本 `docs/railway-service-settings.json`） | 在跑，`https://autowriter-production.up.railway.app` |
| tv-sync 每日 cron | `python -m deskcore.cli tv-sync --all --write-tv` | 同一份抄本里的 cron 服务（每天北京时间 22:00，UTC 14:00） | 在跑 |

两个服务的启动命令都写在 Railway 服务设置里，仓里没有 `Procfile`。

写手的客户端是 DSH 桌面端的插件（`clients/dsh-plugin/`）；早先经 WorkBuddy 调，12-02 起调用都来自 DSH（TV W-60）。
老的 Streamlit 网页工作台 2026-10-16 停服（TV W-14），代码 2026-12-22 删了（TV D-262），库里的数据一行没动。要看老代码：`git show 8cf59f2:app.py`。

## 代码布局

| 在哪 | 是什么 |
|---|---|
| `deskcore/` | 写作台本体，唯一的包。`app.py` 是服务入口（FastAPI + MCP），`tools.py` 是给模型的工具，`core.py` 是逻辑，`store.py` 读写库，`cli.py` 是运维命令。其余一个文件一个功能，文件开头写着管什么 |
| 根目录的 `.py` | 老网页工作台留下来的业务模块（`db.py`、`memory.py`、`dedup.py`、`generator.py`、`validator.py`、`projects.py`、`config.py` 等）和几个客户端（`judge_client.py` 判定服务、`librarian_client.py` 馆员）。写作台直接 import 它们，**不是死代码**；只是里面还有不少函数原来只有老界面调 |
| `clients/` | 桌面插件：`dsh-plugin/` 是现在用的，`dsh-plugin-compat-021/` 给停在 DSH 0.2.1 的机器，`dsh-plugin-index/` 是插件索引，写作台服务照它给写手的桌面端列版本 |
| `skills/` | 给 WorkBuddy 这类助手挂的 skill，协议正文由 `deskcore/protocol.md` 生成 |
| `migrations/` | 数据库的增量 SQL，手动跑，没有自动执行 |
| `tests/` | `conftest.py` 自己把仓库根加进 `sys.path`，因为根目录没有包结构 |

文档和注释里不带目录、又带行号的 `app.py:522` 这类写法，指的是删掉的那份老界面。

## 本地跑

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements.lock -r requirements-dev.txt -r deskcore/requirements.txt httpx
python -m pytest -q                                        # 全部离线, 不用密钥
python -m deskcore.cli selftest                            # 不连库不联网, 验查重/发牌/词表
```

四个 requirements 文件各有各的场合，别混：

| 文件 | 干什么 |
|---|---|
| `requirements.txt` | 源清单，每个依赖锁到下一个 major 之前（R-017） |
| `requirements.lock` | `uv pip compile` 出的**部署**闭包，线上装这份 |
| `requirements-dev.txt` | 只有 pytest 和它的并行插件，**部署环境不要装** |
| `deskcore/requirements.txt` | 相对主清单的增量：fastapi / uvicorn / mcp 和它们要的几个包（按版本钉死）；pypdf（运营面板传上来的 PDF 抽字，`docs/deskcore.md` §3.55） |

⚠️ `tests/sql_parity_check.py` **不是 pytest 用例**，它需要一个活的 PostgreSQL，由 CI 单独起一步跑。
本地跑法写在该文件末尾。

## 备用中转站 (D-148, 可选)

aw 现在没有哪个进程直接调 Claude：写作台不调，老的 Streamlit 工作台和 worker 已经删了。所以下面这套**现在用不上，也不用配变量**。

代码还在：机制在 `relay_failover.py`（和 truth-vault、Jev 是同一份文件，测试钉着它的 sha256），接线在 `clients.py`，
`generator.py`、`memory.py` 里老的生成和学习函数还引用它。变量名、切换规则、怎么看日志都写在 truth-vault 的
[`docs/12-daily-sync-troubleshooting.md`](https://github.com/TangVarie/truth-vault/blob/main/docs/12-daily-sync-troubleshooting.md)。
哪天 aw 又有服务要直接调 Claude，先经 owner 批准（D-119），再复核 `config.py` 里那几个花钱开关
（`ENABLE_COMPLIANCE_CHECK` / `ENABLE_UNDERCOUNT_TOPUP` / `ENABLE_MEMORY_MERGE`，默认都关）。

## 文档索引

| 在哪 | 是什么 |
|---|---|
| [`deskcore/README.md`](deskcore/README.md) | MCP 内核：结构、纪律、运维命令 |
| [`skills/README.md`](skills/README.md) | 挂给 AI 助手的 skill，以及运营端怎么装 |
| [`migrations/README.md`](migrations/README.md) | 增量 SQL：每个迁移不跑会怎样 |
| [`deskcore/vendor/README.md`](deskcore/vendor/README.md) | 从 truth-vault vendor 过来的词表怎么更新 |
| [`docs/deskcore.md`](docs/deskcore.md) | 每个功能怎么设计、为什么、怎么撤；部署和环境变量（§4） |
| [`docs/deskcore-runbook.md`](docs/deskcore-runbook.md) | 每个迁移怎么跑怎么核、协议怎么升版、踩过的坑（里面的待办是历史） |
| [`docs/knowledge-pack-template.md`](docs/knowledge-pack-template.md) | 行业知识包怎么写 |
| [`docs/history/`](docs/history/) | 以前的交接，按时间段 |
| [`docs/comment-handoff-online-2026-10-15.md`](docs/comment-handoff-online-2026-10-15.md) | 评论线 2026-10-15 的云端交接（历史） |
| [`docs/audit-2026-08-23-full.md`](docs/audit-2026-08-23-full.md) | 全量代码审计（历史） |
| [`docs/R-032-flywheel-librarian-consumer.md`](docs/R-032-flywheel-librarian-consumer.md) | 接 TV 飞轮馆员（pull 侧消费） |

跨仓决策记在 truth-vault 的 `DECISIONS.md`。

## 一条通用告诫

**这几份文档里的点位数字（表行数、工具个数、跑到第几个迁移）都会漂**，
历史上已经漂出过好几组互相矛盾的版本。要当前状态就去问系统，别照抄文档：

```bash
curl -s https://autowriter-production.up.railway.app/health   # 服务与依赖的实时状态
python -m deskcore.cli doctor                                 # 库跑到第几个迁移了(要连库)
```
