"""老的 Streamlit 网页工作台和后台 worker 2026-12-22 从仓里删了(TV D-262)。

线上只有两个服务: 写作台 ``uvicorn deskcore.app:app`` 和每日 cron ``python -m deskcore.cli``。12-15 有一轮
提示和撤销条做在老 ``app.py`` 上, 线上一行没生效 —— 所以这里钉住: 老文件不回来, 也没有代码再 import 它们。
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RETIRED_MODULES = ("app", "auth", "generation_service", "ui_feedback", "worker")


def _py_files():
    files = list(ROOT.glob("*.py"))
    for d in ("deskcore", "scripts", "tests"):
        files += (ROOT / d).rglob("*.py")
    return sorted(files)


def _imported_top_names(path: Path) -> set[str]:
    """这个文件 import 的顶层模块名(只算绝对 import; ``from .app import x`` 是包里自己的, 不算)。"""
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            names.add(node.module.split(".")[0])
    return names


def test_retired_files_stay_gone():
    back = [n for n in [f"{m}.py" for m in RETIRED_MODULES] + ["Procfile", ".streamlit"] if (ROOT / n).exists()]
    assert not back, f"{back} 是删掉的老网页工作台的文件, 线上不跑; 新功能做在 deskcore/(见 AGENTS.md)"


def test_nothing_imports_the_retired_modules():
    hits = {p.relative_to(ROOT).as_posix(): sorted(_imported_top_names(p) & set(RETIRED_MODULES)) for p in _py_files()}
    assert "deskcore/app.py" in hits, "没扫到 deskcore/, 守卫自己坏了"
    assert not {p: h for p, h in hits.items() if h}


def test_services_start_from_deskcore():
    """没有 Procfile 了, 启动命令只在 Railway 服务设置里: 抄本里两条都从 deskcore 起。"""
    rec = json.loads((ROOT / "docs" / "railway-service-settings.json").read_text(encoding="utf-8"))
    cmds = [v["deploy"]["startCommand"] for k, v in rec.items() if k != "_note"]
    assert len(cmds) == 2 and all("deskcore." in c for c in cmds), cmds
