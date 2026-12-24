"""写作台的路径过滤（build.watchPatterns）守卫。

2026-12-10 起（S-27）设置只在 Railway 服务设置里，deskcore/railway.json 已删；这里读抄本 docs/railway-service-settings.json
（改设置先在 Railway 改，再改抄本，用 get-service-config 读回核对）。抄本对不上线上，这些检查就只是在查抄本——所以抄本要跟着改。

写手白天一直开着写作台，每次部署都重启服务、打断正在写的人；只动文档、测试、Actions、脚本、迁移文件的合并不该重启它。
写法照 JevforCoentent 和 truth-vault：先全部包含（第一条 **，不带开头斜杠：不处理开头斜杠的比对方式下 /** 一个文件都匹配不上），
后面只排除。排除项写错或漏写，最坏也只是和以前一样每次合并都部署，不会出现「改了服务代码却没部署」。
能排除的只有服务运行和构建都不读的路径：
  · 服务从 uvicorn deskcore.app:app 起，import 到 deskcore/ 和仓库根的一批模块（db、memory、dedup、config……，下面按 AST 现算）；
  · 运行时按路径读 deskcore/protocol.md、deskcore/vendor/、skills/bywood-writing-desk/SKILL.md（它的头和 protocol.md 一起算协议版本号）、
    clients/dsh-plugin-index/index.json（GET /dsh/index.json 每次现读），所以 skills/、clients/ 不能排除；
  · 构建读 requirements.lock、deskcore/requirements.txt，Nixpacks 还看根目录的 requirements.txt、Procfile。
每个目录写两条（!/目录/ 和 !/目录/**）：按 git 自己的 gitignore 规则，父目录还被 ** 命中时，里面的文件反选不回来，
只写 !/目录/** 就排除不掉；逐文件比对的实现两种写法结果一样。"""
from __future__ import annotations

import ast
import functools
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RECORD = ROOT / "docs" / "railway-service-settings.json"
SERVICE = "autowriter"                                             # 写作台在 Railway 上的服务名
CRON_SERVICE = "victorious-delight"                                # tv-sync 每日 cron 的服务名
INCLUDE_ALL = "**"
SERVICE_ENTRY = ("deskcore/__init__.py", "deskcore/app.py")       # uvicorn deskcore.app:app
READ_AT_RUNTIME = ("skills", "clients")                            # 服务按路径读里面的文件，见文件头
PROTECTED = ("deskcore", "requirements", "Procfile") + READ_AT_RUNTIME
_DIR = re.compile(r"!/(?!\.{1,2}/)([A-Za-z0-9._-]+)/(\*\*)?")   # 根目录下的一个目录（不认 . 和 ..）：!/目录/ 是目录自己，!/目录/** 是里面的全部
_ROOT_MD = re.compile(r"!/([A-Za-z0-9._-]+\.md)")                 # 根目录的一个 .md，逐个写文件名，不用通配
_PATHLIKE = re.compile(r"(?:\.{0,2}/)*([^\s/]+)(?:/\S*)?")  # 像一个路径的字符串：先跳过开头任意多个 ./、../、/，取第一段


def _record() -> dict:
    return json.loads(RECORD.read_text(encoding="utf-8"))


def _cfg() -> dict:
    return _record()[SERVICE]


def _patterns() -> list:
    return _cfg()["build"]["watchPatterns"]


def _excluded_dirs() -> set:
    return {m.group(1) for m in map(_DIR.fullmatch, _patterns()) if m}


def _excluded_root_files() -> set:
    return {m.group(1) for m in map(_ROOT_MD.fullmatch, _patterns()) if m}


def _matched(node: str, is_dir: bool) -> bool:
    """一个路径（文件或目录）自己被不被命中：从上往下，后面对上的规则压过前面的。模式只有四种形状（下面的测试钉住）。"""
    hit = False
    for p in _patterns():
        body = p.lstrip("!")
        if body == INCLUDE_ALL:
            m = True
        elif body.endswith("/**"):
            m = node.startswith(body[1:-2])               # "/docs/**"：docs/ 里面的，不含 docs 自己
        elif body.endswith("/"):
            m = is_dir and node == body[1:-1]             # "/docs/"：docs 这个目录自己
        else:
            m = not is_dir and node == body[1:]           # "/README.md"：根目录那一个文件
        if m:
            hit = not p.startswith("!")
    return hit


def _deploys(path: str) -> bool:
    """按 git 的口径算（比逐文件比对严）：哪一级父目录还被命中，里面的文件就算命中，反选不回来。"""
    parts = path.split("/")
    return any(_matched("/".join(parts[:i]), True) for i in range(1, len(parts))) or _matched(path, False)


# ── 服务 import 得到哪些本仓文件（AST 静态走一遍，含函数里的 import 和相对 import） ──

def _resolve(name: str) -> Path | None:
    """本仓里的模块文件（a.b → a/b/__init__.py 或 a/b.py，取最长的那段）；不在本仓（标准库、装的包）回 None。"""
    parts = [p for p in name.split(".") if p]
    for i in range(len(parts), 0, -1):
        base = ROOT.joinpath(*parts[:i])
        for cand in (base / "__init__.py", base.with_suffix(".py")):
            if cand.is_file():
                return cand
    return None


def _imports(src: Path) -> list:
    """(行号, 模块名)。from x import y 记 x 和 x.y 两个（y 可能是子模块）；import_module / __import__ 只认字面量。"""
    pkg = src.parent.relative_to(ROOT).parts
    out = []
    for node in ast.walk(ast.parse(src.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            out += [(node.lineno, a.name) for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                base = ".".join(list(pkg[:len(pkg) - node.level + 1]) + ([node.module] if node.module else []))
            out += [(node.lineno, base)] + [(node.lineno, f"{base}.{a.name}" if base else a.name) for a in node.names]
        elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant) \
                and isinstance(node.args[0].value, str) \
                and getattr(node.func, "attr", getattr(node.func, "id", None)) in ("import_module", "__import__"):
            out.append((node.lineno, node.args[0].value))
    return [(n, name) for n, name in out if name]


@functools.cache
def _service_modules() -> dict:
    """从 deskcore.app 走得到的本仓 .py 文件 → 它的 import 列表。"""
    seen, todo = {}, [ROOT / s for s in SERVICE_ENTRY]
    while todo:
        src = todo.pop()
        if src in seen:
            continue
        seen[src] = _imports(src)
        todo += [t for t in (_resolve(name) for _, name in seen[src]) if t is not None and t not in seen]
    return seen


def _service_root_modules() -> set:
    mods = {p.name for p in _service_modules() if p.parent == ROOT}
    assert {"db.py", "memory.py", "dedup.py", "exporter.py", "validator.py", "config.py", "relay_failover.py"} <= mods, \
        "按 AST 走出来的 import 图少了明摆着的几个根目录模块，守卫自己坏了"
    return mods


# ── 测试 ──

def test_recorded_settings_match_what_was_read_back():
    """抄本里写作台和 tv-sync cron 的设置 = 2026-12-10 从 Railway 读回的（删 railway.json 之前逐项核过）。"""
    rec = _record()
    assert set(rec) == {"_note", SERVICE, CRON_SERVICE}
    d = _cfg()
    assert d["build"]["builder"] == "NIXPACKS"
    assert d["build"]["buildCommand"] == "pip install -r requirements.lock -r deskcore/requirements.txt"
    assert d["deploy"]["startCommand"] == "uvicorn deskcore.app:app --host 0.0.0.0 --port $PORT"
    assert d["deploy"]["healthcheckPath"] == "/health"
    assert (d["deploy"]["restartPolicyType"], d["deploy"]["restartPolicyMaxRetries"]) == ("ON_FAILURE", 3)
    assert d["deploy"]["drainingSeconds"] == 30, "没有停机宽限，部署会掐断写手正在等的那次调用"
    cron = rec[CRON_SERVICE]
    assert cron["build"]["buildCommand"] == d["build"]["buildCommand"], "cron 和写作台装同一份依赖"
    assert cron["deploy"]["startCommand"] == "python -m deskcore.cli tv-sync --all --write-tv"
    assert (cron["deploy"]["cronSchedule"], cron["deploy"]["restartPolicyType"]) == ("0 14 * * *", "NEVER")
    assert "watchPatterns" not in cron["build"], "cron 服务没加路径过滤（runbook §6.6）"


def test_no_config_as_code_file_comes_back():
    """Railway 2027-01-01 起不读 railway.json / railway.toml（S-27）。两个服务都不指配置文件了；
    再放一份回来，读的人会以为改它能改线上。"""
    found = sorted(str(f.relative_to(ROOT)) for d in (ROOT, ROOT / "deskcore")
                   for pat in ("railway*.json", "railway*.toml") for f in d.glob(pat))
    assert found == [], f"仓里又有 Railway 配置文件：{found}；设置只在 Railway 里改，抄本是 {RECORD.relative_to(ROOT)}"
    assert "railway" in RECORD.name and RECORD.parent.name == "docs", "抄本放在 docs/ 下，改它不部署"


def test_first_pattern_includes_everything_and_the_rest_only_exclude():
    pats = _patterns()
    assert isinstance(pats, list) and all(isinstance(p, str) for p in pats)
    assert pats[0] == INCLUDE_ALL
    assert len(pats) > 1 and all(p.startswith("!") for p in pats[1:]), "第一条之后只能是排除项：再加包含规则会让前面的排除失效或漏掉文件"
    assert len(set(pats)) == len(pats)


def test_exclusions_never_touch_what_the_service_or_the_build_reads():
    words = PROTECTED + tuple(sorted(_service_root_modules()))
    whole, inside = set(), set()
    for p in _patterns()[1:]:
        for word in words:
            assert word.lower() not in p.lower(), f"{p}：{word} 是服务运行或构建要读的，不能排除"
        d, md = _DIR.fullmatch(p), _ROOT_MD.fullmatch(p)
        assert d or md, f"{p}：排除项只能是根目录下的一个目录（!/目录/ 加 !/目录/**）或根目录的一个 .md（!/文件名.md）"
        assert (ROOT / d.group(1)).is_dir() if d else (ROOT / md.group(1)).is_file(), f"{p}：仓库里没有这个路径（写错了就等于没排除）"
        if d:
            (inside if d.group(2) else whole).add(d.group(1))
    assert whole == inside, f"目录要成对写（!/目录/ 和 !/目录/**），缺一条的：{sorted(whole ^ inside)}"


def test_which_merges_still_deploy():
    for path in ("deskcore/app.py", "deskcore/tools.py", "deskcore/protocol.md", "deskcore/README.md",
                 "deskcore/vendor/controlled_vocab_v0_2.json", "deskcore/anything.json",
                 "deskcore/requirements.txt", "deskcore/docs/notes.md", "requirements.lock", "requirements.txt",
                 "requirements-dev.txt", "Procfile", "skills/README.md", "skills/bywood-writing-desk/SKILL.md",
                 "clients/dsh-plugin-index/index.json", "clients/dsh-plugin/index.js", "clients/dsh-plugin/docs/README.md",
                 "app.py", "worker.py", "docs.py", ".streamlit/config.toml", ".gitignore", "runtime.txt", "nixpacks.toml",
                 "newdir/anything.py", *sorted(_service_root_modules())):
        assert _deploys(path), f"{path} 变了必须部署"
    for path in ("README.md", "HANDOFF.md", "docs/deskcore-runbook.md", "docs/deskcore.md", "docs/new/anything.md",
                 "docs/railway-service-settings.json",
                 "tests/test_railway_watch_patterns.py", "tests/golden/anything.json", ".github/workflows/ci.yml",
                 "scripts/build_angle_priors.py", "scripts/sql/anything.sql", "migrations/024_anything.sql",
                 "migrations/README.md"):
        assert not _deploys(path), f"只动 {path} 不该重启线上写作台"


def test_service_code_imports_nothing_from_an_excluded_directory():
    """排除了 scripts/ 这类目录，前提是服务不 import 它。deskcore/cli.py 离线回测时把 scripts/ 塞进 sys.path 再 import，
    app 现在走不到 cli；哪天走到了，下面「只在被排除目录里有」那条会红。
    哪天从 deskcore.app 走得到的代码 import 了被排除目录里的东西，就把那个目录的两条排除项从 Railway 服务设置（和抄本）里拿掉。"""
    excluded = _excluded_dirs()
    assert {"docs", "tests", ".github"} <= excluded
    mods = _service_modules()
    assert ROOT / "deskcore" / "tools.py" in mods, "import 图没走到 deskcore/tools.py，守卫自己坏了"
    for src, imports in mods.items():
        rel = src.relative_to(ROOT).as_posix()
        assert rel.split("/")[0] not in excluded, f"{rel} 在被排除的目录里，服务却 import 到了它"
        for lineno, name in imports:
            top = name.split(".")[0]
            assert top not in excluded, f"{rel}:{lineno} import 了 {name}，路径过滤不能再排除这个目录"
            if _resolve(name) is None:       # 不在本仓根下：标准库、装的包，或者被塞进 sys.path 的目录里的模块
                hidden = sorted(d for d in excluded if (ROOT / d / f"{top}.py").is_file() or (ROOT / d / top / "__init__.py").is_file())
                assert not hidden, f"{rel}:{lineno} import 的 {name} 只在 {hidden} 里有，路径过滤不能再排除这个目录"


def test_files_the_service_reads_at_runtime_still_deploy():
    """服务按路径读的文件：路径取代码里的常量，代码挪了路径这里跟着走。skills/、clients/ 因此整个不排除。"""
    from deskcore import dshindex, priors, tools, vocab

    excluded = _excluded_dirs()
    for d in READ_AT_RUNTIME:
        assert d not in excluded, f"{d}/ 里有服务运行时读的文件，不能排除"
    for p in (tools.PROTOCOL_PATH, tools.SKILL_PATH, dshindex.DESK_INDEX_PATH,
              priors.SNAPSHOT_PATH, vocab._VOCAB_PATH, vocab._SHA_PATH):
        p = Path(p).resolve()
        assert p.is_file(), f"{p} 不在仓库里"
        rel = p.relative_to(ROOT).as_posix()
        assert _deploys(rel), f"服务运行时读 {rel}，改了它必须部署"


def test_pathlike_skips_leading_dots_and_slashes():
    for s in ("docs/x.md", "/docs/x.md", "./docs/x.md", "../docs/x.md", "../../docs", "./../docs/x.md", "/../docs/x.md"):
        m = _PATHLIKE.fullmatch(s)
        assert m and m.group(1) == "docs", s
    assert _PATHLIKE.fullmatch("提示 docs/x.md") is None           # 带空格的提示文字不算路径


def test_service_code_names_no_path_inside_an_excluded_path():
    """按路径读的常见写法（Path(...) / "docs" / ...、os.path.join(..., "docs", ...)、"docs/x.md"）会在代码里留一个以被排除的
    目录名或文件名开头的字符串。从 deskcore.app 走得到的代码里不许有（文档字符串不算；提示文字里带空格的也不算）。
    别的读法（拼出来的名字、环境变量给的路径、"%s/docs" 和 "{}/docs".format(...) 这类占位符开头的）这里抓不到，
    加新的读文件代码时要自己看一眼。"""
    names = _excluded_dirs() | _excluded_root_files()
    for src in _service_modules():
        tree = ast.parse(src.read_text(encoding="utf-8"))
        docstrings = {id(n.body[0].value) for n in ast.walk(tree)
                      if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                      and n.body and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
                m = _PATHLIKE.fullmatch(node.value)
                assert not (m and m.group(1) in names), \
                    f"{src.relative_to(ROOT)}:{node.lineno} 像是在读 {node.value!r}，它在路径过滤的排除项里"
