# 给 AI 代理和新会话的说明（autowriter）

动手之前先读 `HANDOFF.md`，再读 TV 的 [docs/roc-1.0-release.md](https://github.com/TangVarie/truth-vault/blob/main/docs/roc-1.0-release.md)（扶摇ROC 系统的版本说明）。待办只有一份，在 TV 的 `OPEN-ITEMS.md`；决定记在 TV 的 `DECISIONS.md`。

## 线上跑的是什么

- Railway 上只有两个服务（抄本 `docs/railway-service-settings.json`）：写作台 `uvicorn deskcore.app:app`，每日 cron `python -m deskcore.cli tv-sync --all --write-tv`。
- 写手用的「写作台」就是 `deskcore/`（FastAPI + MCP），写手端是 WorkBuddy / DSH 桌面插件，不是网页界面。

## 新功能只做在 `deskcore/`

- 老的 Streamlit 网页工作台和后台 worker 12-22 删了（TV D-262）：根目录不再有 `app.py`、`auth.py`、`generation_service.py`、`worker.py`、`ui_feedback.py`、`Procfile`。别加回来，`tests/test_retired_web_ui.py` 会红。
- 新功能、界面、提示文案、报错处理一律做在 `deskcore/`。12-15 D-228 在老 `app.py` 上做了一轮 toast / 撤销条，线上一行没生效。
- 仓里没有代码再 import Streamlit，读库也没有缓存层了（`tests/test_root_modules_without_streamlit.py` 守着）。
- 根目录其余模块（`db`、`memory`、`generator`、`validator`、`config`、`projects`……）写作台还在 import，不是死代码，改了会影响线上。
- 注释和老文档里带行号的 `app.py:520` 指的是删掉的那份，要看用 `git show 8cf59f2:app.py`。
- 再要删退役代码，先在 TV `DECISIONS.md` 记一条 D 号（版本说明 §7 第 4 条），一次删一块。

## 冻结期

- W-62（借卡效果的对照实验）到 2027-02-08 结束。这段时间里给卡规则、判稿口径、闸三打分模型都不能动，动了实验读不出来。拿不准的先查 TV 的版本说明和 `OPEN-ITEMS.md`。

## 合并会不会重启线上写作台

- 写手白天一直开着写作台，每次部署都会重启服务、打断正在写的人。
- 只动 `docs/`、`tests/`、`.github/`、`scripts/`、`migrations/` 和根目录的 `README.md`、`HANDOFF.md`，合并不会重新部署。
- 动根目录任何 `.py`、`deskcore/`、`skills/`、`clients/`、依赖文件，或者在根目录新加文件（包括本文件和 `CLAUDE.md`），合并就会重新部署。规则和守卫见 `tests/test_railway_watch_patterns.py`。
