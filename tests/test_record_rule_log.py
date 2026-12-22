"""record_rule 新记 / 合并也留痕(2026-12-11, W-73 / W-76 PR 2 第四步, docs/deskcore.md §3.53)。

钉住:
  1. 第一次记 → ``rule_edits`` 一行: action 'create'、before NULL、after 是 upsert_memory 回的那一行去掉 embedding、
     project_id 取那一行的(所有项目通用的是 NULL)、via 'chat'、by_name / by_key 同对话里改档位; 只发那九个键(不带 id /
     created_at / undoes), 不要回显;
  2. 同一句再记一次 → 'merge'; frequency 没有 / 不是整数 → 'merge';
  3. 次序: 写 memories → 记这一行 → 方向那一写 → check 那一写;
  4. 记下的行过 025 的 CHECK(照 025 的 SQL 在测试里写一份, 另一条用例核这份和 SQL 对得上);
  5. 名字: 去空白、最多 40 字、控制字符当空格、没有就 user + 前 8 位; 钥匙指纹只认 8~16 位小写十六进制, 别的是 NULL;
  6. 记不上(带规则原文的报错 / 表不在 / 形状不对): 回包和不记时一字不差, 规则照存, 日志一行警告(memory 前 8 位),
     没有规则原文、完整 id、名字、钥匙指纹、报错原文;
  7. ``store.rule_edits_append`` 拒每一种坏形状, 一个请求都不发;
  8. 工具层: 注入的名字和指纹到 core, 调用方自己传的不算; 工具说明、MCP 入参、protocol_version 不变;
  9. 规定页: 一行新记、一行合并 → 「新记」「合并」「对话」, 都没有撤销按钮(同一页上的档位改动照旧有)。
所有文本、id、钥匙都是合成的。
"""
from __future__ import annotations

import copy
import hashlib
import html
import inspect
import json
import logging
import re
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

import db as aw_db
import dedup
from deskcore import core, identity, store, tools, viewpage
from tests.fakes import FakeClient
from tests.test_mcp_surface_v1 import PINNED_PROTOCOL_VERSION, pinned_description

TEAM = "10000000-0000-4000-8000-0000000000d0"
WRITER_B = "20000000-0000-4000-8000-0000000000db"
OTHER = "20000000-0000-4000-8000-0000000000da"
PROJ = "30000000-0000-4000-8000-0000000000d1"
NAME_B = "示例写手乙"
FP_B = "0123456789abcdef"                       # 合成的钥匙指纹(16 位小写十六进制, 同 identity.key_fingerprint 的形状)
CONTENT = "合成的规则原文 结尾不用感叹号"
VEC = [0.25, 0.5, 0.75]
NINE = {"project_id", "memory_id", "target", "action", "before", "after", "via", "by_name", "by_key"}
WARN = "record_rule: 这次新记 / 合并没留痕"


def _mid(i: int) -> str:
    return f"{i:08x}-3333-4333-8333-{i:012x}"


_JSON_PATH_COL = re.compile(r"([a-z_]+):([a-z_]+)->>([a-z_]+)")


class _Db(FakeClient):
    """同 FakeClient, 另外:
      · 记下每一次写发出去的那一份(深拷贝, 在假件补 id 之前)和 ``returning``, 看次序和发了什么;
      · memories 新建的 id 按次序发(两个库上跑同一串操作 id 一样, 回包才能逐字比);
      · rule_edits 照 025 补默认值: id 是从 1 往上的整数(identity 列), created_at 是现在(假件默认发 uuid 字符串, 页面会当坏行丢掉);
      · ``fail`` 设了异常时, 往 rule_edits 插就抛它;
      · select 认 PostgREST 的 JSON 路径 ``别名:列->>键``(同 tests/test_rules_page_edit.py 的 _Db)。"""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.writes: list[tuple] = []
        self.fail: Exception | None = None
        self._next_mem = 100

    def _execute(self, q):
        if q.op != "select":
            self.writes.append((q.table_name, q.op, copy.deepcopy(q.payload), getattr(q, "returning", None)))
        if q.table_name == "rule_edits" and q.op == "insert":
            if self.fail is not None:
                raise self.fail
            if isinstance(q.payload, dict):
                q.payload["id"] = max((e["id"] for e in self.rows.get("rule_edits", [])), default=0) + 1
                q.payload["created_at"] = datetime.now(timezone.utc).isoformat()
                q.payload.setdefault("undoes", None)
        if q.table_name == "memories" and q.op == "insert" and isinstance(q.payload, dict) and "id" not in q.payload:
            self._next_mem += 1
            q.payload["id"] = _mid(self._next_mem)
        return super()._execute(q)

    def _project_cols(self, row, cols):
        names = [c.strip() for c in (cols or "").split(",") if c.strip()]
        if not any(":" in n for n in names) or not all(
                _JSON_PATH_COL.fullmatch(n) or re.fullmatch(r"[a-z_]+", n) for n in names):
            return FakeClient._project_cols(row, cols)
        out = {}
        for n in names:
            m = _JSON_PATH_COL.fullmatch(n)
            out[m.group(1) if m else n] = self._resolve(row, f"{m.group(2)}->>{m.group(3)}" if m else n)
        return out


def _db() -> _Db:
    return _Db(rows={
        "projects": [{"id": PROJ, "name": "示例项目-产品向", "brand": "示例牌", "owner_id": TEAM, "default_params": "{}",
                      "system_prompt": "示例总要求"}],
        "memories": [],
        "rule_edits": [],
    })


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    """补编不起线程; 向量照样算(一个合成的三维向量), 好看出 after 里把它去掉了。"""
    kicks: list = []
    monkeypatch.setattr(core, "_kick_rule_compile", lambda *a, **k: kicks.append((a, k)) or "off")
    monkeypatch.setattr(dedup, "embeddings_available", lambda: True)
    monkeypatch.setattr(dedup, "embed_texts", lambda texts: [list(VEC) for _ in texts])
    return kicks


@pytest.fixture()
def returned(monkeypatch):
    """db.upsert_memory 每次回的那一行(深拷贝)。"""
    got: list[dict] = []
    real = aw_db.upsert_memory

    def spy(*a, **k):
        row = real(*a, **k)
        got.append(copy.deepcopy(row))
        return row
    monkeypatch.setattr(aw_db, "upsert_memory", spy)
    return got


def _record(c, content=CONTENT, **kw):
    kw.setdefault("user_id", WRITER_B)
    kw.setdefault("team_id", TEAM)
    kw.setdefault("team_rule_admin", False)
    kw.setdefault("by_name", NAME_B)
    kw.setdefault("by_key", FP_B)
    return core.record_rule(c, PROJ, content, **kw)


def _sent(c) -> list[dict]:
    """发去 rule_edits 的每一行(发出去时的样子)。"""
    return [p for t, op, p, _r in c.writes if t == "rule_edits" and op == "insert"]


# ── 025 的 CHECK, 照 SQL 写一份(migrations/025_rule_edits.sql 147~163 行) ───────────────────────────────────

_025_CLAUSES = (
    "(target = 'rule' AND memory_id IS NOT NULL)",
    "OR (target = 'requirement' AND memory_id IS NULL AND project_id IS NOT NULL AND action = 'text')",
    "CHECK (action IN ('create', 'merge', 'state', 'text', 'delete', 'restore'))",
    "(before IS NULL OR (jsonb_typeof(before) = 'object' AND NOT before ? 'embedding'))",
    "AND (after IS NULL OR (jsonb_typeof(after) = 'object' AND NOT after ? 'embedding'))",
    "AND (action <> 'create' OR before IS NULL)",
    "AND (action NOT IN ('create', 'merge', 'restore') OR after IS NOT NULL)",
    "AND (action <> 'delete' OR (before IS NOT NULL AND after IS NULL))",
    "AND (action NOT IN ('state', 'text') OR (before IS NOT NULL AND after IS NOT NULL))",
    "via IN ('page', 'chat')",
    "AND char_length(by_name) BETWEEN 1 AND 40",
    "AND by_name = btrim(by_name)",
    "AND by_name !~ '[[:cntrl:]]'",
    "AND (by_key IS NULL OR by_key ~ '^[0-9a-f]{8,16}$')",
    "AND (via <> 'page' OR by_key IS NOT NULL)",
    "CHECK (undoes IS NULL OR action IN ('state', 'text', 'delete', 'restore'))",
    "id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY",
    "created_at  TIMESTAMPTZ NOT NULL DEFAULT now()",
)


def _is_uuid(v) -> bool:
    try:
        uuid.UUID(str(v))
    except ValueError:
        return False
    return isinstance(v, str)


def _violates_025(r: dict) -> list[str]:
    """一行(发出去的样子)违反 025 的哪几条。也核列的类型(uuid / jsonb)和 GENERATED ALWAYS 的 id 不能带。"""
    bad = []
    target, action = r.get("target", "rule"), r.get("action")
    before, after, name, key, via = r.get("before"), r.get("after"), r.get("by_name"), r.get("by_key"), r.get("via")
    if "id" in r:
        bad.append("id is GENERATED ALWAYS")
    if not ((target == "rule" and r.get("memory_id") is not None)
            or (target == "requirement" and r.get("memory_id") is None and r.get("project_id") is not None
                and action == "text")):
        bad.append("rule_edits_target_ck")
    if action not in ("create", "merge", "state", "text", "delete", "restore"):
        bad.append("rule_edits_action_ck")
    if not ((before is None or (isinstance(before, dict) and "embedding" not in before))
            and (after is None or (isinstance(after, dict) and "embedding" not in after))
            and (action != "create" or before is None)
            and (action not in ("create", "merge", "restore") or after is not None)
            and (action != "delete" or (before is not None and after is None))
            and (action not in ("state", "text") or (before is not None and after is not None))):
        bad.append("rule_edits_images_ck")
    if not (via in ("page", "chat") and isinstance(name, str) and 1 <= len(name) <= 40 and name == name.strip(" ")
            and not any(unicodedata.category(ch) == "Cc" for ch in name)
            and (key is None or (isinstance(key, str) and re.fullmatch(r"[0-9a-f]{8,16}", key)))
            and (via != "page" or key is not None)):
        bad.append("rule_edits_who_ck")
    if not (r.get("undoes") is None or action in ("state", "text", "delete", "restore")):
        bad.append("rule_edits_undoes_ck")
    if r.get("memory_id") is not None and not _is_uuid(r["memory_id"]):
        bad.append("memory_id is a uuid")
    if r.get("project_id") is not None and not _is_uuid(r["project_id"]):
        bad.append("project_id is a uuid")
    for side in (before, after):
        if side is not None:
            json.dumps(side)                    # jsonb: 发得出去
    return bad


def test_the_check_mirror_matches_the_025_sql():
    sql = (Path(__file__).resolve().parent.parent / "migrations" / "025_rule_edits.sql").read_text(encoding="utf-8")
    flat = " ".join(sql.split())
    for clause in _025_CLAUSES:
        assert " ".join(clause.split()) in flat, clause
    assert flat.count("CONSTRAINT rule_edits_") == 5


# ── 1. 新记 ───────────────────────────────────────────────────────────────────────────────────

def test_a_first_record_logs_one_create_row(returned):
    c = _db()
    _record(c, applicability="产品向", severity="hard")
    (mem,) = c.rows["memories"]
    (sent,) = _sent(c)
    (back,) = returned
    assert "embedding" in back and back["embedding"] == VEC, "upsert_memory 回的那一行带着向量"
    assert set(sent) == NINE, "不带 id / created_at / undoes"
    assert sent == {
        "project_id": PROJ, "memory_id": mem["id"], "target": "rule", "action": "create", "before": None,
        "after": {k: v for k, v in back.items() if k != "embedding"}, "via": "chat", "by_name": NAME_B, "by_key": FP_B}
    assert sent["after"]["frequency"] == 1 and sent["after"]["content"] == CONTENT
    assert sent["after"]["applicability"] == "产品向" and sent["after"]["severity"] == "hard"
    assert _violates_025(sent) == []
    (stored,) = c.rows["rule_edits"]
    assert stored["id"] == 1 and stored["created_at"] and stored["undoes"] is None, "id / created_at 用库里的默认值"


def test_the_insert_asks_for_no_returned_row():
    c = _db()
    _record(c)
    assert [r for t, op, _p, r in c.writes if t == "rule_edits"] == ["minimal"]


def test_a_global_rule_logs_no_project_id_even_though_the_request_named_one(returned):
    c = _db()
    _record(c, scope="global")
    (sent,) = _sent(c)
    assert returned[0].get("project_id") is None
    assert sent["project_id"] is None and sent["action"] == "create" and _violates_025(sent) == []


def test_project_id_is_the_returned_rows_not_the_requests(monkeypatch):
    c = _db()
    real = aw_db.upsert_memory
    elsewhere = "30000000-0000-4000-8000-0000000000d9"
    monkeypatch.setattr(aw_db, "upsert_memory", lambda *a, **k: dict(real(*a, **k), project_id=elsewhere))
    _record(c)
    (sent,) = _sent(c)
    assert sent["project_id"] == elsewhere and sent["after"]["project_id"] == elsewhere


# ── 2. 合并 ───────────────────────────────────────────────────────────────────────────────────

def test_recording_the_same_sentence_again_logs_a_merge(returned):
    c = _db()
    _record(c)
    _record(c, severity="hard")
    first, again = _sent(c)
    assert (first["action"], again["action"]) == ("create", "merge")
    assert first["memory_id"] == again["memory_id"] and len(c.rows["memories"]) == 1
    assert again["before"] is None and again["after"]["frequency"] == 2 and again["after"]["severity"] == "hard"
    assert again["after"] == {k: v for k, v in returned[1].items() if k != "embedding"}
    assert "embedding" in returned[1], "命中已有那一路回的整行也带着向量"
    assert _violates_025(first) == [] and _violates_025(again) == []
    assert [e["id"] for e in c.rows["rule_edits"]] == [1, 2]


@pytest.mark.parametrize("freq", ["missing", None, "1", True, 1.0, 0, 2, 7])
def test_anything_but_an_int_frequency_of_one_is_a_merge(freq, monkeypatch):
    c = _db()
    real = aw_db.upsert_memory

    def odd(*a, **k):
        row = dict(real(*a, **k))
        if freq == "missing":
            row.pop("frequency")
        else:
            row["frequency"] = freq
        return row
    monkeypatch.setattr(aw_db, "upsert_memory", odd)
    _record(c)
    (sent,) = _sent(c)
    assert sent["action"] == "merge" and _violates_025(sent) == []


def test_the_insert_path_writes_one_and_the_update_paths_add_one():
    """create / merge 是按 db._upsert_memory_locked 的写法分的: 新建那一路写 1, 命中已有的那一路写旧值 + 1。"""
    src = inspect.getsource(aw_db._upsert_memory_locked)
    assert '"frequency": 1,' in src
    assert src.count("new_freq = old_freq + 1") == 1 and src.count('new_freq = latest["frequency"] + 1') == 1
    assert src.count('{"frequency": new_freq,') == 2


# ── 3. 次序 ───────────────────────────────────────────────────────────────────────────────────

def test_the_log_row_goes_in_after_the_rule_and_before_the_two_follow_up_writes():
    c = _db()
    _record(c, applicability="流量向", check={"kind": "forbidden_word", "words": ["合成词"]})
    got = [(t, op, sorted(p) if isinstance(p, dict) else p) for t, op, p, _r in c.writes]
    assert got == [
        ("memories", "insert", got[0][2]),
        ("rule_edits", "insert", sorted(NINE)),
        ("memories", "update", ["applicability"]),
        ("memories", "update", ["rule_kind", "rule_payload"]),
    ]


def test_a_merge_is_logged_in_the_same_place():
    c = _db()
    _record(c)
    c.writes.clear()
    _record(c, applicability="产品向", check={"kind": "forbidden_word", "words": ["合成词"]})
    assert [(t, op) for t, op, _p, _r in c.writes] == [
        ("memories", "update"), ("rule_edits", "insert"), ("memories", "update"), ("memories", "update")]
    assert _sent(c)[0]["action"] == "merge"


# ── 5. 名字和钥匙指纹 ─────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("given,want", [
    (NAME_B, NAME_B),
    ("  " + NAME_B + "\t ", NAME_B),
    ("名" * 50, "名" * 40),
    ("名" * 39 + " 尾", "名" * 39),
    ("甲\n乙", "甲 乙"),
    ("甲\x00\x1f乙\x7f", "甲  乙"),
    ("", f"user {WRITER_B[:8]}"),
    (None, f"user {WRITER_B[:8]}"),
    ("   ", f"user {WRITER_B[:8]}"),
    ("\x01\x02\x7f", f"user {WRITER_B[:8]}"),
], ids=["plain", "padded", "too-long", "cut-then-strip", "newline", "controls", "empty", "none", "blank",
        "control-only"])
def test_by_name_is_the_callers_name_trimmed_with_the_user_fallback(given, want):
    c = _db()
    _record(c, by_name=given)
    (sent,) = _sent(c)
    assert sent["by_name"] == want and _violates_025(sent) == []


@pytest.mark.parametrize("given,want", [
    (FP_B, FP_B), ("abcdef12", "abcdef12"), (None, None), ("", None), ("ABCDEF12", None), ("abc1234", None),
    ("0123456789abcdef0", None), ("abcdef12\n", None), ("abcdefgh", None), (12345678, None),
])
def test_by_key_passes_only_8_to_16_lowercase_hex(given, want):
    c = _db()
    _record(c, by_key=given)
    (sent,) = _sent(c)
    assert sent["by_key"] == want and _violates_025(sent) == []


# ── 6. 记不上: 回包不变、规则照存、日志一行 ──────────────────────────────────────────────────────────

class _PgError(RuntimeError):
    """形状同 postgrest 的 APIError: 带 code, str 里是那一整个报错(message 在里面)。"""

    def __init__(self, code: str, message: str):
        super().__init__(str({"code": code, "message": message, "hint": None, "details": None}))
        self.code, self.message = code, message


_DETAIL = (f"Failing row contains (7, {PROJ}, {_mid(101)}, rule, create, null, "
           f"{{\"content\": \"{CONTENT}\"}}, chat, {NAME_B})")


def _baseline(monkeypatch, **kw) -> dict:
    """同一串操作在一个不记留痕的库上回什么。"""
    c = _db()
    with monkeypatch.context() as m:
        m.setattr(core, "_record_rule_log", lambda *a, **k: None)
        out = _record(c, **kw)
    assert c.rows["rule_edits"] == []
    return out


@pytest.mark.parametrize("make", [
    lambda: _PgError("23514", 'new row violates check constraint "rule_edits_images_ck" ' + _DETAIL),
    lambda: RuntimeError("合成的网络错误 " + _DETAIL),
    lambda: _PgError("42P01", 'relation "autowriter.rule_edits" does not exist ' + CONTENT),
    lambda: _PgError("PGRST205", "Could not find the table 'autowriter.rule_edits' in the schema cache " + CONTENT),
    "validator",
], ids=["check-23514", "generic", "42P01", "PGRST205", "validator"])
@pytest.mark.parametrize("kw", [{}, {"applicability": "产品向", "check": {"kind": "forbidden_word", "words": ["合成词"]},
                                    "user_said": "以后都别用感叹号"}], ids=["plain", "with-follow-up-writes"])
def test_a_failed_log_never_changes_what_record_rule_returns(make, kw, monkeypatch, caplog):
    want = _baseline(monkeypatch, **kw)
    c = _db()
    if make == "validator":
        monkeypatch.setattr(core, "_chat_by_key", lambda _k: "NOT-HEX " + CONTENT)
        label = "ValueError"
    else:
        c.fail = make()
        label = type(c.fail).__name__ + (f" code={c.fail.code}" if getattr(c.fail, "code", None) else "")
    with caplog.at_level(logging.DEBUG):
        out = _record(c, **kw)
    assert out == want, "回包一字不差"
    assert json.dumps(out, ensure_ascii=False, sort_keys=True) == json.dumps(want, ensure_ascii=False, sort_keys=True)
    (mem,) = c.rows["memories"]
    assert mem["content"] == CONTENT and c.rows["rule_edits"] == [], "规则照存, 留痕没有"
    if kw:
        assert mem["applicability"] == "产品向" and mem["rule_kind"] == "forbidden_word", "后面两次写照常"
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert [r.getMessage() for r in warnings] == [f"{WARN}(memory={mem['id'][:8]}) {label}"]
    logged = "\n".join(r.getMessage() for r in caplog.records) + "\n" + caplog.text
    for secret in (CONTENT, mem["id"], NAME_B, FP_B, "Failing row", "does not exist", "schema cache", "合成的网络错误",
                   "NOT-HEX", "以后都别用感叹号"):
        assert secret not in logged, secret


def test_a_successful_log_returns_the_same_too(monkeypatch, caplog):
    want = _baseline(monkeypatch)
    c = _db()
    with caplog.at_level(logging.WARNING):
        assert _record(c) == want
    assert len(c.rows["rule_edits"]) == 1 and not [r for r in caplog.records if WARN in r.getMessage()]


def test_a_failure_is_not_retried():
    c = _db()
    c.fail = _PgError("55P03", "lock timeout")
    _record(c)
    assert len(_sent(c)) == 1


def test_no_row_back_or_no_id_logs_nothing():
    for row in (None, {}, {"id": None}, {"id": ""}):
        c = _db()
        core_row = row
        with pytest.MonkeyPatch.context() as m:
            m.setattr(aw_db, "upsert_memory", lambda *a, **k: core_row)
            _record(c)
        assert _sent(c) == [], row


# ── 7. store.rule_edits_append 的形状核对 ──────────────────────────────────────────────────────

def _good(**kw) -> dict:
    row = {"project_id": PROJ, "memory_id": _mid(1), "target": "rule", "action": "create", "before": None,
           "after": {"id": _mid(1), "content": CONTENT, "frequency": 1}, "via": "chat", "by_name": NAME_B,
           "by_key": FP_B}
    row.update(kw)
    return row


@pytest.mark.parametrize("row", [
    _good(), _good(action="merge"), _good(project_id=None), _good(by_key=None), _good(by_name="名" * 40),
    _good(by_key="abcdef12"), _good(after={}),
], ids=["create", "merge", "global", "no-key", "name-40", "key-8", "empty-after"])
def test_the_store_sends_good_rows_once_as_given(row):
    c = FakeClient(rows={"rule_edits": []})
    assert store.rule_edits_append(c, copy.deepcopy(row)) is None
    (call,) = c.calls
    assert call["table"] == "rule_edits" and call["op"] == "insert"
    assert {k: v for k, v in call["payload"].items() if k != "id"} == row, "假件补的 id 之外原样"
    assert _violates_025(row) == []


def _without(key: str) -> dict:
    row = _good()
    row.pop(key)
    return row


_BAD = {
    "not-a-dict": ["not a row"],
    "id": _good(id=7),
    "created_at": _good(created_at="2026-12-11T00:00:00+00:00"),
    "undoes": _good(undoes=None),
    "unknown-key": _good(note="x"),
    "target-requirement": _good(target="requirement"),
    "no-target": _without("target"),
    "memory-id-empty": _good(memory_id=""),
    "memory-id-blank": _good(memory_id="  "),
    "memory-id-none": _good(memory_id=None),
    "memory-id-int": _good(memory_id=1),
    "action-state": _good(action="state"),
    "action-text": _good(action="text"),
    "action-delete": _good(action="delete"),
    "action-none": _good(action=None),
    "project-int": _good(project_id=1),
    "project-empty": _good(project_id=""),
    "before-object": _good(before={"status": "confirmed"}),
    "before-empty-object": _good(before={}),
    "after-none": _good(after=None),
    "after-list": _good(after=[1]),
    "after-string": _good(after="{}"),
    "after-embedding": _good(after={"content": CONTENT, "embedding": VEC}),
    "after-embedding-null": _good(after={"embedding": None}),
    "via-page": _good(via="page"),
    "via-none": _good(via=None),
    "name-empty": _good(by_name=""),
    "name-none": _good(by_name=None),
    "name-int": _good(by_name=5),
    "name-41": _good(by_name="名" * 41),
    "name-leading-space": _good(by_name=" " + NAME_B),
    "name-trailing-tab": _good(by_name=NAME_B + "\t"),
    "name-newline": _good(by_name="甲\n乙"),
    "name-del": _good(by_name="甲\x7f乙"),
    "name-c1": _good(by_name="甲\x85乙"),
    "key-upper": _good(by_key="ABCDEF12"),
    "key-short": _good(by_key="abc1234"),
    "key-long": _good(by_key="0123456789abcdef0"),
    "key-newline": _good(by_key="abcdef12\n"),
    "key-not-hex": _good(by_key="abcdefgh"),
    "key-int": _good(by_key=12345678),
    "key-empty": _good(by_key=""),
}


@pytest.mark.parametrize("name", list(_BAD))
def test_the_store_refuses_every_bad_shape_without_a_request(name):
    c = FakeClient(rows={"rule_edits": []})
    with pytest.raises(ValueError) as got:
        store.rule_edits_append(c, copy.deepcopy(_BAD[name]))
    assert c.calls == [] and c.rows["rule_edits"] == []
    assert CONTENT not in str(got.value) and NAME_B not in str(got.value), "报错里不带这一行的内容"


def test_every_bad_shape_the_store_refuses_that_025_also_refuses_is_refused_by_the_mirror():
    """反过来核这份 CHECK 的抄本: 025 管得着的那几种坏形状, 抄本也认得出来(防抄本写得太松, 上面的 [] 断言就是假绿)。"""
    for name in ("id", "target-requirement", "memory-id-none", "action-none", "before-object", "after-none",
                 "after-list", "after-embedding", "name-empty", "name-41", "name-leading-space", "name-newline",
                 "name-del", "key-upper", "key-short", "key-newline", "project-int", "memory-id-int"):
        assert _violates_025(_BAD[name]), name
    assert "rule_edits_images_ck" in _violates_025(_good(action="create", before={"status": "confirmed"}))
    assert "rule_edits_undoes_ck" in _violates_025(_good(action="merge", undoes=3))
    assert "rule_edits_who_ck" in _violates_025(_good(via="page", by_key=None))


# ── 8. 工具层 ─────────────────────────────────────────────────────────────────────────────────

_SCHEMA = {
    "properties": {
        "applicability": {"default": "", "title": "Applicability", "type": "string"},
        "check": {"anyOf": [{"additionalProperties": True, "type": "object"}, {"type": "null"}], "default": None,
                  "title": "Check"},
        "content": {"title": "Content", "type": "string"},
        "layer": {"default": "personal", "title": "Layer", "type": "string"},
        "project_id": {"title": "Project Id", "type": "string"},
        "scope": {"default": "project", "title": "Scope", "type": "string"},
        "severity": {"default": "soft", "title": "Severity", "type": "string"},
        "user_said": {"default": "", "title": "User Said", "type": "string"},
    },
    "required": ["project_id", "content"], "title": "record_ruleArguments", "type": "object"}


def test_the_tool_passes_the_injected_name_and_key_fingerprint_to_core(monkeypatch):
    c = _db()
    monkeypatch.setattr(core, "sb", lambda: c)
    out = tools.record_rule(PROJ, CONTENT, _user_id=WRITER_B, _team_id=TEAM, _team_rule_admin=False,
                            _caller_name=NAME_B, _caller_key_fp=FP_B)
    (sent,) = _sent(c)
    assert (sent["by_name"], sent["by_key"], sent["via"], sent["action"]) == (NAME_B, FP_B, "chat", "create")
    assert out["memory_id"] == sent["memory_id"]


def test_without_injected_values_the_tool_falls_back_to_the_user_name(monkeypatch):
    c = _db()
    monkeypatch.setattr(core, "sb", lambda: c)
    tools.record_rule(PROJ, CONTENT, _user_id=WRITER_B, _team_id=TEAM, _team_rule_admin=False)
    (sent,) = _sent(c)
    assert (sent["by_name"], sent["by_key"]) == (f"user {WRITER_B[:8]}", None)


def test_the_server_injects_name_and_key_and_ignores_what_the_caller_sends(monkeypatch):
    pytest.importorskip("fastapi")                                   # CI 第一遍不装 deskcore 的依赖, 第二遍装了再跑
    import deskcore.app as A
    c = _db()
    monkeypatch.setattr(core, "sb", lambda: c)
    token = A._caller.set(identity.Caller(WRITER_B, NAME_B, True, team_id=TEAM, team_rule_admin=False, key_fp=FP_B))
    try:
        A._call_tool("record_rule", {"project_id": PROJ, "content": CONTENT, "_caller_name": "冒名的人",
                                     "_caller_key_fp": "ffffffffffffffff", "_user_id": OTHER, "_team_rule_admin": True})
    finally:
        A._caller.reset(token)
    (sent,) = _sent(c)
    assert (sent["by_name"], sent["by_key"]) == (NAME_B, FP_B)
    assert sent["after"]["user_id"] == WRITER_B and sent["after"]["layer"] == "personal"
    assert {"_caller_name", "_caller_key_fp"} <= set(A._INJECTED_PARAMS)
    params = inspect.signature(tools.record_rule).parameters
    assert params["_caller_name"].default is None and params["_caller_key_fp"].default is None


def _description_sha(fn) -> str:
    # 先 cleandoc 再算: 3.13 编译时会去掉说明的缩进, 3.11 (CI) 不去, 直接算两边对不上
    return hashlib.sha256(inspect.cleandoc(fn.__doc__).encode("utf-8")).hexdigest()


def test_the_tool_description_and_protocol_version_match_the_snapshot():
    assert _description_sha(tools.record_rule) == pinned_description("record_rule"), "说明跟快照对不上"
    assert tools.protocol_text()[1] == PINNED_PROTOCOL_VERSION


def test_the_mcp_schema_does_not_show_the_injected_name_and_key():
    anyio = pytest.importorskip("anyio")
    pytest.importorskip("fastapi")
    pytest.importorskip("mcp")
    import deskcore.app as A
    assert A._mcp is not None
    by = {t.name: t for t in anyio.run(A._mcp.list_tools)}
    assert by["record_rule"].inputSchema == _SCHEMA, "注入的 _caller_name / _caller_key_fp 不露出来"
    assert by["record_rule"].description == tools.record_rule.__doc__.strip()


# ── 9. 规定页: 新记、合并照样列, 没有撤销按钮 ─────────────────────────────────────────────────────

KEY_B = "k-shili-xieshou-yi-record-0123FAKE"                      # 现编的


@pytest.fixture()
def page_env(monkeypatch):
    monkeypatch.setenv("DESKCORE_VIEW_SECRET", "xianbian-de-record-rule-miyao-0001")
    for name in ("DESKCORE_RULES_PAGE_EDIT", "DESKCORE_API_KEY", "DESKCORE_ALLOW_ANONYMOUS", "DESKCORE_DEFAULT_USER_ID",
                 "DESKCORE_DEFAULT_TEAM_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps(
        {KEY_B: {"user_id": WRITER_B, "name": NAME_B, "team_id": TEAM, "team_rule_admin": False}}, ensure_ascii=False))
    editor = identity.caller_for_key_fp(identity.key_fingerprint(KEY_B))
    assert editor is not None and core.rules_page_edit_live()
    return editor


def _undo_ids(page: str) -> list[str]:
    return re.findall(r'<input type="hidden" name="op" value="undo"><input type="hidden" name="edit_id" value="(\d+)">',
                      page)


def test_the_rules_page_lists_create_and_merge_as_chat_rows_without_an_undo_button(page_env):
    c = _db()
    other = _mid(7)
    c.rows["memories"].append({"id": other, "content": "合成的另一条规则", "severity": "soft", "scope": "project",
                               "project_id": PROJ, "user_id": WRITER_B, "layer": "personal", "status": "confirmed",
                               "memory_type": "rule", "muted_until": None, "applicability": None, "frequency": 1,
                               "created_at": "2026-11-01T03:00:00+00:00", "source_feedback": "deskcore"})
    snap = {k: v for k, v in c.rows["memories"][0].items()}
    c.rows["rule_edits"].append({"id": 1, "project_id": PROJ, "memory_id": other, "target": "rule", "action": "state",
                                 "before": snap, "after": dict(snap, muted_until="2099-01-05T00:00:00+00:00"),
                                 "via": "page", "by_name": NAME_B, "by_key": page_env.key_fp, "undoes": None,
                                 "created_at": datetime.now(timezone.utc).isoformat()})
    c.rows["memories"][0]["muted_until"] = "2099-01-05T00:00:00+00:00"
    _record(c, by_key=page_env.key_fp)
    _record(c, by_key=page_env.key_fp)
    assert [(e["id"], e["action"], e["before"]) for e in c.rows["rule_edits"][1:]] == [(2, "create", None),
                                                                                       (3, "merge", None)]
    data = core.rules_page_data(c, PROJ, 1_800_000_000, viewer_user_id=WRITER_B, editor=page_env)
    rows = data["recent"]["rows"]
    assert data["recent"]["unread"] is False
    assert [(r["edit_id"], r["what"], r["via"], r["can_undo"]) for r in rows] == [
        (3, ["merge"], "chat", False), (2, ["create"], "chat", False), (1, ["mute"], "page", True)]
    page = viewpage.render_rules(data, "fixed-nonce-0001")
    text = html.unescape(page)
    mid8 = c.rows["rule_edits"][1]["memory_id"][:8]
    head = CONTENT[:30]
    rows = re.findall(r'<li title="([^"]*)"><time title="[^"]+">[^<]+</time><span class="who">([^<]*)</span>'
                      r'<span class="what">([^<]*)</span><span class="of">([^<]*)</span>', text)
    assert (f"在对话里改的 · 编号 {mid8}", NAME_B, "合并", head) in rows
    assert (f"在对话里改的 · 编号 {mid8}", NAME_B, "新记", head) in rows
    assert _undo_ids(page) == ["1"], "只有那次档位改动有撤销按钮"
    assert "时间不详" not in text and ">改了</span>" not in text, "库里的时间默认值照出、不说「改了」"


def test_the_recent_read_handles_a_null_before():
    c = _Db(rows={"rule_edits": [
        {"id": 5, "project_id": PROJ, "memory_id": _mid(5), "target": "rule", "action": "create", "before": None,
         "after": {"status": "confirmed", "muted_until": None, "severity": "soft", "applicability": None,
                   "content": CONTENT}, "via": "chat", "by_name": NAME_B, "by_key": None, "undoes": None,
         "created_at": "2026-12-11T02:30:00+00:00"}]})
    (got,) = store.rule_edits_recent(c, PROJ)
    assert (got["b_status"], got["b_muted"], got["b_sev"], got["b_app"]) == (None, None, None, None)
    assert (got["a_status"], got["a_sev"], got["action"]) == ("confirmed", "soft", "create")
    assert CONTENT not in json.dumps(got, ensure_ascii=False)
    assert core._recent_what(got) == ["create"]
