"""D-228 · 写作台写作反馈分流与防吞错守卫。

钉住五件事：
  1. ``ui_feedback`` 不依赖 Streamlit 上下文：toast 队列封顶、drain 清空、
     notice 按 scope 覆盖/清除且异常文本脱敏、undo 过期静默失效；
  2. ``db.restore_negative_proposal`` 只回写 ``items.example_label_proposal``，
     并清掉 ``list_negative_proposals`` 缓存，供「驳回」30 秒撤销用；
  3. 任何 ``st.warning`` / ``st.error`` 之后不得紧跟无条件 ``st.rerun()``，
     否则提示会在重跑前被丢掉；
  4. 任何被 ``st.error`` / ``st.warning`` 等直接展示的 except 异常文本，必须
     经过 ``logger_utils.mask_secrets`` 脱敏（或改写成不含原文的固定文案）；
  5. 测试不 import app.py；纯状态机在普通 dict 上即可跑。

所有文本与密钥都是测试里现编的。
"""

from __future__ import annotations

import ast
import pathlib

import pytest

import db as DB
import logger_utils
import ui_feedback

REPO = pathlib.Path(__file__).resolve().parent.parent
SOURCE_FILES = ("app.py", "memory.py", "projects.py")
DISPLAY_METHODS = {
    "error", "warning", "info", "success", "toast", "caption",
    "markdown", "code", "text", "write",
}
SECRET = "sk-ant-1234567890abcdefghijklmnop"


# ══════════════════════════════════════════════════════════════════════
# 1 · 纯状态机：toast / notice / undo
# ══════════════════════════════════════════════════════════════════════

def test_ui_feedback_module_needs_no_streamlit_context_and_imports_no_streamlit():
    assert callable(ui_feedback.queue_toast)
    assert callable(ui_feedback.drain_toasts)
    tree = ast.parse((REPO / "ui_feedback.py").read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "streamlit" not in imported
    assert "app" not in imported
    state: dict = {}
    ui_feedback.queue_toast("纯函数可直接调用", state=state)
    assert state[ui_feedback.TOASTS_KEY][-1]["text"] == "纯函数可直接调用"


def test_toast_queue_keeps_latest_two_and_drain_emits_then_clears():
    class _FakeSt:
        def __init__(self) -> None:
            self.toasts: list[tuple[str, str | None]] = []

        def toast(self, text: str, icon: str | None = None) -> None:
            self.toasts.append((text, icon))

    state: dict = {}
    ui_feedback.queue_toast("旧 1", icon="1", state=state)
    ui_feedback.queue_toast("旧 2", icon="2", state=state)
    ui_feedback.queue_toast("新 3", icon="3", state=state)
    queued = state[ui_feedback.TOASTS_KEY]
    assert [x["text"] for x in queued] == ["旧 2", "新 3"], "只保留最新 2 条"

    st_mod = _FakeSt()
    emitted = ui_feedback.drain_toasts(st_mod, state=state)
    assert [x["text"] for x in emitted] == ["旧 2", "新 3"]
    assert st_mod.toasts == [("旧 2", "2"), ("新 3", "3")]
    assert ui_feedback.TOASTS_KEY not in state or not state[ui_feedback.TOASTS_KEY]
    assert ui_feedback.drain_toasts(st_mod, state=state) == []
    assert len(st_mod.toasts) == 2


def test_notice_round_trip_masks_secret_and_overwrites_same_scope():
    state: dict = {}
    pushed = ui_feedback.push_notice(
        "item_1", "warning",
        f"反馈沉淀失败：{SECRET}，请手动添加。",
        action_key="retry", state=state,
    )
    assert SECRET not in pushed["text"]
    assert "***REDACTED***" in pushed["text"]
    assert pushed["scope"] == "item_1" and pushed["kind"] == "warning"
    assert pushed["action_key"] == "retry"

    got = ui_feedback.get_notice("item_1", state=state)
    assert got == pushed and SECRET not in got["text"]
    html = ui_feedback.inline_note_html(got)
    assert "aw-inline-note" in html and "aw-note-warning" in html
    assert SECRET not in html

    ui_feedback.push_notice("item_1", "success", "已恢复", state=state)
    assert ui_feedback.get_notice("item_1", state=state)["text"] == "已恢复"
    assert ui_feedback.pop_notice("item_1", state=state)["kind"] == "success"
    assert ui_feedback.get_notice("item_1", state=state) is None
    # 未登记的 kind 归一成 info，不抛异常
    assert ui_feedback.push_notice("x", "bogus", "hi", state=state)["kind"] == "info"


def test_undo_expires_silently_after_ttl_and_clear_removes_it(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(ui_feedback, "_now", lambda: clock["now"])
    state: dict = {}
    payload = {"kind": "dismiss_proposal", "item_id": "i-1", "proposal": "negative_feedback_iter"}
    ui_feedback.set_undo("pool_p", payload, state=state)
    assert ui_feedback.get_undo("pool_p", ttl_sec=30, state=state) == payload

    clock["now"] = 1029.9
    assert ui_feedback.get_undo("pool_p", ttl_sec=30, state=state) == payload, "未到 TTL 仍可撤销"

    clock["now"] = 1030.0
    assert ui_feedback.get_undo("pool_p", ttl_sec=30, state=state) is None, "到点即过期"
    assert "pool_p" not in (state.get(ui_feedback.UNDOS_KEY) or {}), "过期项静默清掉"
    assert state.get(ui_feedback.NOTICES_KEY) in (None, {}), "过期不产生任何告警"

    ui_feedback.set_undo("pool_p", payload, state=state)
    ui_feedback.clear_undo("pool_p", state=state)
    assert ui_feedback.get_undo("pool_p", state=state) is None


def test_ui_feedback_display_helpers_escape_html_and_mask_toast():
    state: dict = {}
    ui_feedback.queue_toast(f"<b>坏</b> {SECRET}", state=state)
    text = state[ui_feedback.TOASTS_KEY][-1]["text"]
    assert SECRET not in text and "***REDACTED***" in text
    html = ui_feedback.undo_bar_html(f"<script>x</script> {SECRET}")
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert SECRET not in html and "***REDACTED***" in html
    assert "aw-undo-bar" in html and "aw-undo-hint" in html
    note = ui_feedback.inline_note_html({"kind": "warning", "text": "<script>x</script>\n第二行"})
    assert "<script>" not in note and "&lt;script&gt;" in note
    assert "<br>第二行" in note, "换行照旧变 <br>"


# ══════════════════════════════════════════════════════════════════════
# 2 · 数据库撤销：restore_negative_proposal
# ══════════════════════════════════════════════════════════════════════

class _FakeTable:
    def __init__(self, sink: dict) -> None:
        self._sink = sink

    def update(self, payload: dict):
        self._sink["payload"] = payload
        return self

    def eq(self, col: str, val):
        self._sink.setdefault("eq", []).append((col, val))
        return self

    def execute(self):
        row = {"id": self._sink.get("item_id"), **self._sink["payload"]}
        return type("R", (), {"data": [row]})()


class _FakeClient:
    def __init__(self) -> None:
        self.sink: dict = {}

    def table(self, name: str):
        self.sink["table"] = name
        return _FakeTable(self.sink)


def test_restore_negative_proposal_writes_proposal_only_and_clears_cache():
    client = _FakeClient()
    client.sink["item_id"] = "item-1"
    cleared = {"n": 0}
    original_clear = getattr(DB.list_negative_proposals, "clear", None)
    DB.list_negative_proposals.clear = lambda: cleared.__setitem__("n", cleared["n"] + 1)
    try:
        row = DB.restore_negative_proposal(client, "item-1", "negative_batch_rejected")
    finally:
        if original_clear is not None:
            DB.list_negative_proposals.clear = original_clear
    assert client.sink["table"] == "items"
    assert client.sink["payload"] == {"example_label_proposal": "negative_batch_rejected"}
    assert "example_label" not in client.sink["payload"]
    assert client.sink["eq"] == [("id", "item-1")]
    assert row["example_label_proposal"] == "negative_batch_rejected"
    assert cleared["n"] == 1


def test_restore_negative_proposal_refuses_empty_proposal_before_touching_db():
    client = _FakeClient()
    cleared = {"n": 0}
    original_clear = getattr(DB.list_negative_proposals, "clear", None)
    DB.list_negative_proposals.clear = lambda: cleared.__setitem__("n", cleared["n"] + 1)
    try:
        with pytest.raises(ValueError):
            DB.restore_negative_proposal(client, "item-1", "")
    finally:
        if original_clear is not None:
            DB.list_negative_proposals.clear = original_clear
    assert client.sink == {}
    assert cleared["n"] == 0


# ══════════════════════════════════════════════════════════════════════
# 3 · AST 守卫：提示不得被紧跟的 rerun 吞掉
# ══════════════════════════════════════════════════════════════════════

def _is_st(node: ast.AST, attr: str) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Attribute)
        and isinstance(node.value.func.value, ast.Name)
        and node.value.func.value.id == "st"
        and node.value.func.attr == attr
    )


def _is_rerun(node: ast.AST) -> bool:
    if _is_st(node, "rerun"):
        return True
    if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
        f = node.value.func
        return isinstance(f, ast.Name) and f.id == "_rerun_app"
    return False


def _is_feedback_call(node: ast.AST) -> bool:
    return _is_st(node, "warning") or _is_st(node, "error")


def _path_can_end_in_feedback(stmt: ast.stmt) -> bool:
    """某条执行路径是否可能以 st.warning / st.error 作为最后一句。"""
    if _is_feedback_call(stmt):
        return True
    if isinstance(stmt, ast.If):
        branches = [b for b in (stmt.body, stmt.orelse) if b]
        return any(_path_can_end_in_feedback(b[-1]) for b in branches)
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return bool(stmt.body) and _path_can_end_in_feedback(stmt.body[-1])
    if isinstance(stmt, ast.Try):
        paths = [stmt.body] + [h.body for h in stmt.handlers] + [stmt.orelse, stmt.finalbody]
        return any(p and _path_can_end_in_feedback(p[-1]) for p in paths)
    if isinstance(stmt, (ast.For, ast.AsyncFor)):
        return bool(stmt.body) and _path_can_end_in_feedback(stmt.body[-1])
    return False


def _scan_swallowed_reruns(body: list[ast.stmt], fn_name: str, out: list[str]) -> None:
    for i, stmt in enumerate(body):
        if isinstance(stmt, ast.Expr) and _is_rerun(stmt):
            continue
        nxt = body[i + 1] if i + 1 < len(body) else None
        if nxt is not None and _is_rerun(nxt) and _path_can_end_in_feedback(stmt):
            out.append(f"{fn_name} L{stmt.lineno}: 提示（warning/error）紧接无条件 rerun，用户看不到")
        for child_body in _child_blocks(stmt):
            _scan_swallowed_reruns(child_body, fn_name, out)


def _child_blocks(stmt: ast.stmt) -> list[list[ast.stmt]]:
    blocks: list[list[ast.stmt]] = []
    for attr in ("body", "orelse", "finalbody"):
        val = getattr(stmt, attr, None)
        if isinstance(val, list) and val and isinstance(val[0], ast.stmt):
            blocks.append(val)
    if isinstance(stmt, ast.Try):
        for handler in stmt.handlers:
            blocks.append(handler.body)
    return blocks


def test_no_warning_or_error_is_immediately_followed_by_unconditional_rerun():
    problems: list[str] = []
    for name in SOURCE_FILES:
        tree = ast.parse((REPO / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _scan_swallowed_reruns(node.body, f"{name}:{node.name}", problems)
    assert not problems, "\n".join(problems)


# ══════════════════════════════════════════════════════════════════════
# 4 · AST 守卫：展示的异常文本必须经 mask_secrets 脱敏
# ══════════════════════════════════════════════════════════════════════

def _handler_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.ExceptHandler) and isinstance(sub.name, str):
            names.add(sub.name)
    return names


def _is_display_call(node: ast.Call) -> str | None:
    f = node.func
    if (
        isinstance(f, ast.Attribute)
        and isinstance(f.value, ast.Name)
        and f.value.id == "st"
        and f.attr in DISPLAY_METHODS
    ):
        return f.attr
    return None


def _is_mask_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    f = node.func
    if isinstance(f, ast.Attribute) and f.attr == "mask_secrets":
        return True
    return isinstance(f, ast.Name) and f.id == "mask_secrets"


def test_displayed_exception_text_must_pass_through_mask_secrets():
    problems: list[str] = []
    for name in SOURCE_FILES:
        src = (REPO / name).read_text(encoding="utf-8")
        tree = ast.parse(src)
        parents: dict[ast.AST, ast.AST] = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                parents[child] = parent
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            exc_names = _handler_names(fn)
            if not exc_names:
                continue
            for node in ast.walk(fn):
                if not isinstance(node, ast.Call):
                    continue
                method = _is_display_call(node)
                if not method:
                    continue
                for sub in ast.walk(node):
                    if not (isinstance(sub, ast.Name) and sub.id in exc_names):
                        continue
                    cur: ast.AST | None = sub
                    masked = False
                    while cur is not None and cur is not node:
                        parent = parents.get(cur)
                        if parent is not None and _is_mask_call(parent) and cur in parent.args:
                            masked = True
                            break
                        cur = parent
                    if not masked:
                        problems.append(
                            f"{name}:{node.lineno} st.{method} 直接展示异常变量 {sub.id!r}，"
                            "必须经 logger_utils.mask_secrets 脱敏"
                        )
                        break
    assert not problems, "\n".join(sorted(set(problems)))
