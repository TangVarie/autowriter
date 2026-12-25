# autowriter

> **接手先读 [HANDOFF.md](HANDOFF.md) 的最新一节**：线上跑着什么、最近做完的、下一步。待办只有一份，在 TV 的 `OPEN-ITEMS.md`；整个扶摇ROC 系统（五个仓）的 1.0 版本说明在 TV 的 [docs/roc-1.0-release.md](https://github.com/TangVarie/truth-vault/blob/main/docs/roc-1.0-release.md)。

BYWOOD（芭梧文化传媒）小红书种草文案的生成与写作台系统。

一句话分工：在跑的两个服务是 **deskcore**（`uvicorn deskcore.app:app`，把写作台的能力外置成 MCP 工具服务）和每日
**tv-sync cron**（`python -m deskcore.cli tv-sync --all --write-tv`）；写手的客户端是 DSH 桌面插件（`clients/dsh-plugin*`）。

> 能力外置之后推理归调用方模型，deskcore 只做轻量数据操作。老的 Streamlit 网页工作台 2026-10-16 停服（TV W-14），
> 它和从没部署过的后台 worker 的代码 2026-12-22 删了（TV D-262，W-74），根目录其余模块也不再 import Streamlit；库里的数据一行没动。要看老代码：
> `git show 8cf59f2:app.py`（`auth.py`、`generation_service.py`、`worker.py` 同样）。
> 早先写手经 WorkBuddy 调写作台，12-02 起调用都来自 DSH（TV W-60）。

## 部署单元

| 单元 | 入口 | 部署配置 | 状态 |
|---|---|---|---|
| deskcore MCP 服务 | `deskcore/app.py`（`uvicorn deskcore.app:app`） | Railway 服务设置（抄本 `docs/railway-service-settings.json`） | 在跑，`https://autowriter-production.up.railway.app` |
| tv-sync 每日 cron | `python -m deskcore.cli tv-sync --all --write-tv` | 同一份抄本里的 cron 服务（每天 UTC 14:00） | 在跑 |

两个服务的启动命令都写在 Railway 服务设置里，仓里没有 `Procfile`。

## 代码布局

业务模块**平铺在仓库根目录**，没有包结构、没有 `pyproject.toml`：
`db.py` / `generator.py` / `memory.py` / `dedup.py` / `exporter.py` / `validator.py` /
`projects.py` / `config.py` 等。
`tests/conftest.py` 自己把仓库根塞进 `sys.path`，测试才 import 得到它们。
写作台（deskcore）直接 import 它们，不是死代码；只是里面还有不少函数原来只有老界面调。

**`deskcore/` 是唯一的包。** 服务入口是它里面的 `app.py`（FastAPI）。文档和注释里不带目录、又带行号的
`app.py:522` 这类写法，指的是删掉的那份老界面。

## 本地跑

```bash
pip install -r requirements.lock -r requirements-dev.txt   # 跑测试
python -m pytest tests/ -q

pip install -r deskcore/requirements.txt                   # 再装这份才起得了 deskcore 服务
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
| [`docs/deskcore.md`](docs/deskcore.md) | deskcore 的完整设计与对接参数 |
| [`docs/deskcore-runbook.md`](docs/deskcore-runbook.md) | 上线手册 / 跨仓对接 / 待办 / 已知不一致 |
| [`docs/comment-handoff-online-2026-10-15.md`](docs/comment-handoff-online-2026-10-15.md) | 评论线 2026-10-15 的云端交接（历史） |
| [`docs/audit-2026-08-23-full.md`](docs/audit-2026-08-23-full.md) | 全量代码审计 |
| [`docs/R-032-flywheel-librarian-consumer.md`](docs/R-032-flywheel-librarian-consumer.md) | 接 TV 飞轮馆员（pull 侧消费） |

跨仓决策记在 truth-vault：`DECISIONS.md` / `docs/10-sister-repo-followups.md`。

## 一条通用告诫

**这几份文档里的点位数字（表行数、工具个数、跑到第几个迁移）都会漂**，
历史上已经漂出过好几组互相矛盾的版本。要当前状态就去问系统，别照抄文档：

```bash
curl -s https://autowriter-production.up.railway.app/health   # 服务与依赖的实时状态
python -m deskcore.cli doctor                                 # 库跑到第几个迁移了(要连库)
```
