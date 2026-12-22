"""MCP 工具面的快照守卫(ROC1.0 审查): 工具名、参数、说明文字, 改了就红。

``protocol_version`` 只对 skill 引线头 + ``deskcore/protocol.md`` 取哈希; 工具说明是 ``tools.py`` 的 docstring
(``app._register_mcp`` 里 ``mcp.add_tool(..., description=(fn.__doc__ or "").strip())``), 参数来自函数签名 ——
这两样改了, 协议号不变、原来也没有用例会红, 而写手那边模型看到的工具已经变了。1.0 期间 MCP 工具签名和说明冻结,
这里把它钉成 ``tests/golden/mcp_surface_v1.json``:

  · 每个工具: 名字、needs_user、模型看得见的参数(``_`` 开头的是服务端注入的, ``app._wrap`` 从签名里摘掉, 不算)
    —— 名字 / 种类 / 有没有默认值 / 默认值 / 标注; 说明文字(``inspect.cleandoc`` 规整之后)的 sha256;
  · 协议号。

**有意改工具面时**(1.0 之后、按 D-114 走): 先想清楚写手要不要重导 skill, 然后重新生成快照、和改动一起提交::

    python -m tests.test_mcp_surface_v1 > tests/golden/mcp_surface_v1.json

第二条用例(装了 fastapi + mcp 才跑)直接问 FastMCP 的 tools/list, 核对快照记的就是真发给客户端的那一份。

说明文字先过 ``inspect.cleandoc`` 再算哈希: Python 3.13 起编译器会把 docstring 每行的公共缩进去掉, 3.11 / 3.12 不去,
同一份源码在 CI(3.11)和生产(3.12 / 3.13)上 ``__doc__`` 的空白不一样; 只比去掉缩进之后的字, 换解释器版本不红,
改了一个字照样红。
纯测试: 不碰 protocol.md、skills/ 和 tools.py。
"""
from __future__ import annotations

import hashlib
import inspect
import json
from pathlib import Path

import pytest

from deskcore import tools

GOLDEN = Path(__file__).parent / "golden" / "mcp_surface_v1.json"
REGEN = "python -m tests.test_mcp_surface_v1 > tests/golden/mcp_surface_v1.json"
# 现在这一版协议号。别的用例要钉「这个功能没动协议」时从这里拿, 不各抄一份: 有意升级协议时只重新生成快照这一处。
PINNED_PROTOCOL_VERSION = json.loads(GOLDEN.read_text(encoding="utf-8"))["protocol_version"]



def pinned_description(name: str) -> str:
    """快照里这个工具说明的 sha256(同上: 别的用例钉「这个工具的说明没动」时从这里拿)。"""
    return _golden()["tools"][name]["description_sha256"]


def _norm(text: str | None) -> str:
    return inspect.cleandoc(text or "")                 # 去掉各版本 Python 之间只差缩进的那部分(见模块说明)


def _description(fn) -> str:
    return _norm(fn.__doc__)                            # app._register_mcp 交给 mcp.add_tool 的那一份, 规整缩进后


def _visible_params(fn) -> list[inspect.Parameter]:
    return [p for k, p in inspect.signature(fn).parameters.items() if not k.startswith("_")]   # 同 app._wrap


def _param(p: inspect.Parameter) -> dict:
    has_default = p.default is not inspect.Parameter.empty
    ann = p.annotation
    return {
        "name": p.name,
        "kind": p.kind.name,
        "required": not has_default,
        "default": repr(p.default) if has_default else None,
        "annotation": None if ann is inspect.Parameter.empty else (ann if isinstance(ann, str) else repr(ann)),
    }


def surface() -> dict:
    return {
        "protocol_version": tools.protocol_text()[1],
        "tools": {
            name: {
                "needs_user": bool(needs_user),
                "params": [_param(p) for p in _visible_params(fn)],
                "description_sha256": hashlib.sha256(_description(fn).encode("utf-8")).hexdigest(),
            }
            for name, (fn, needs_user) in sorted(tools.TOOLS.items())
        },
    }


def _golden() -> dict:
    return json.loads(GOLDEN.read_text(encoding="utf-8"))


def test_tool_surface_matches_the_v1_snapshot():
    want, got = _golden(), surface()
    assert got["protocol_version"] == want["protocol_version"], f"协议号变了; 有意升级时重新生成快照: {REGEN}"
    added = sorted(set(got["tools"]) - set(want["tools"]))
    removed = sorted(set(want["tools"]) - set(got["tools"]))
    assert not added and not removed, f"工具增删了: 新增 {added}, 去掉 {removed}(1.0 冻结; 有意改时 {REGEN})"
    for name, w in want["tools"].items():
        g = got["tools"][name]
        assert g["params"] == w["params"], f"{name} 的参数变了(1.0 冻结; 有意改时 {REGEN})"
        assert g["needs_user"] == w["needs_user"], f"{name} 的 needs_user 变了"
        assert g["description_sha256"] == w["description_sha256"], (
            f"{name} 的工具说明(docstring)变了 —— 写手那边模型每次连接拿到的就是它(1.0 冻结; 有意改时 {REGEN})")


def test_snapshot_is_what_fastmcp_actually_serves():
    pytest.importorskip("fastapi")
    pytest.importorskip("mcp")
    anyio = pytest.importorskip("anyio")
    import deskcore.app as A
    assert A._mcp is not None
    served = {t.name: t for t in anyio.run(A._mcp.list_tools)}
    want = _golden()["tools"]
    assert set(served) == set(want)
    for name, w in want.items():
        t = served[name]
        assert hashlib.sha256(_norm(t.description).encode("utf-8")).hexdigest() == w["description_sha256"], name
        schema = t.inputSchema or {}
        assert set(schema.get("properties") or {}) == {p["name"] for p in w["params"]}, name
        assert set(schema.get("required") or []) == {p["name"] for p in w["params"] if p["required"]}, name


if __name__ == "__main__":
    print(json.dumps(surface(), ensure_ascii=False, indent=1, sort_keys=True))
