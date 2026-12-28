"""对话里改档位也留痕(2026-12-11, W-73 / W-76 PR 2 第三步, docs/deskcore.md §3.52)。

钉住:
  1. 每个 action 调一次 027 的 deskcore_rule_set_state, 参数名正好是 027 SQL 里那 10 个: ``_via='chat'``、``_expect`` 为 None、
     ``_fields`` 同原来直写的、``_project_id``(项目规则是 str, 所有项目通用的是 None)、``_team_id`` 是 effective team、
     ``_team_rule_admin`` 是显式的 bool;
  2. ``_by_name`` 是调用者的备注名(去空白、最多 40 字、控制字符当空格), 没有退回 ``user`` + id 前 8 位, 从不是空的;
     ``_by_key`` 只认 8~16 位小写十六进制, 别的形状是 None;
  3. 函数在就不直写; 函数不在退回直写一次、日志一行警告(没有规则原文, memory id 只有前 8 位);
  4. PT404 / 42501 / 22023 换成三句固定的话, 报错原文不进异常、不进日志; 别的错原样上抛, 也不直写;
  5. app 这边的检查先跑: 不是自己的个人规则、没有管理员标记的团队规则、别的团队的项目、不是规则、参数不对 → 拒, 函数一次不调;
  6. ``now`` 从函数回的 ``after`` 来(含 applicability, 没有是「通用」), ``content`` 从不从函数来;
  7. 试用转生效 / 恢复 / 改方向照旧补编(同一个 kick 替身的写法);
  8. 工具层: 注入的 ``_caller_name`` / ``_caller_key_fp`` 到 core, 调用方自己传的不算; MCP 入参、工具说明、protocol_version 不变;
  9. 规定页每把钥匙的限额只数 ``via='page'``; ``RECENT_HINT`` 新的那句; v3 页面逐字节不变;
 10. 在仿 027 的假库上走一遍: 真改了、记一行 ``rule_edits``(via chat), 本来就是这样的不记; 读之后归属变了库里拒。
所有文本、id、钥匙指纹都是合成的。
"""
from __future__ import annotations

import hashlib
import inspect
import json
import logging
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from deskcore import core, identity, store, tools, viewpage
from tests.fakes import FakeClient
from tests.test_mcp_surface_v1 import PINNED_PROTOCOL_VERSION, pinned_description
from tests.test_writer_facing_text import FORBIDDEN

TEAM = "10000000-0000-4000-8000-0000000000c0"
WRITER_A = "20000000-0000-4000-8000-0000000000ca"
WRITER_B = "20000000-0000-4000-8000-0000000000cb"
OUTSIDER = "90000000-0000-4000-8000-0000000000c9"
PROJ = "30000000-0000-4000-8000-0000000000c1"
PROJ_ELSE = "30000000-0000-4000-8000-0000000000c2"
TV = "示例-TV-项目"
NAME_B = "示例写手乙"
FP_B = "0123456789abcdef"                       # 合成的钥匙指纹(16 位小写十六进制, 同 identity.key_fingerprint 的形状)
FAR = "2099-01-05T00:00:00+00:00"
DB_TEXT = "合成的库里报错原文 带着整行 写手乙的个人规则原文"


def _rid(i: int) -> str:
    return f"{i:08x}-2222-4222-8222-{i:012x}"


R_B, R_B_MUTED, R_B_TRIAL, R_B_DIR, R_TEAM, R_A, R_G_TEAM, R_G_B, R_ELSE, R_NOTE = (_rid(i) for i in range(1, 11))
R_HARD, R_SHARED = _rid(11), _rid(12)


def _rule(rid: str, content: str, *, user_id=TEAM, layer="team", **kw) -> dict:
    row = {"id": rid, "content": content, "severity": "soft", "scope": "project", "project_id": PROJ,
           "user_id": user_id, "layer": layer, "status": "confirmed", "memory_type": "rule", "muted_until": None,
           "applicability": None, "created_at": "2026-11-01T03:00:00+00:00", "frequency": 1, "embedding": [0.1]}
    row.update(kw)
    return row


def _rows() -> list[dict]:
    return [
        _rule(R_B, "写手乙的个人规则原文", user_id=WRITER_B, layer="personal"),
        _rule(R_B_MUTED, "写手乙停着的个人规则", user_id=WRITER_B, layer="personal", muted_until=FAR),
        _rule(R_B_TRIAL, "写手乙试用的个人规则", user_id=WRITER_B, layer="personal", status="candidate"),
        _rule(R_B_DIR, "写手乙流量向的个人规则", user_id=WRITER_B, layer="personal", applicability="流量向"),
        _rule(R_TEAM, "团队规则一条"),
        _rule(R_A, "写手甲的私密个人规则", user_id=WRITER_A, layer="personal"),
        _rule(R_G_TEAM, "团队所有项目通用的规则", scope="global", project_id=None, status="candidate"),
        _rule(R_G_B, "写手乙所有项目通用的规则", user_id=WRITER_B, layer="personal", scope="global", project_id=None),
        _rule(R_ELSE, "写手乙记在别的团队项目里的规则", project_id=PROJ_ELSE, user_id=WRITER_B, layer="personal"),
        _rule(R_NOTE, "一条会话笔记", user_id=WRITER_B, layer="personal", memory_type="session"),
        _rule(R_HARD, "团队的硬约束", severity="hard"),
        _rule(R_SHARED, "写手甲分享的规则", user_id=WRITER_A),
    ]


class _PgError(RuntimeError):
    """形状同 postgrest 的 APIError: 带 code / hint, str 里是那一整个报错(message 在里面)。"""

    def __init__(self, code: str, message: str = DB_TEXT, hint=None):
        super().__init__(str({"code": code, "message": message, "hint": hint, "details": None}))
        self.code, self.hint, self.message = code, hint, message


_ALLOWED = ("status", "muted_until", "severity", "applicability")
_PAGE_ALLOWED = ("status", "muted_until")


def _fake_027(client: FakeClient):
    """027 的 deskcore_rule_set_state 在假件上的样子, 次序同真函数: 入参 → 找行(PT404) → 归属和分层权限(42501) → 不是规则
    (22023) → _expect(PT409) → 值 → 一样就 noop(edit_id NULL, before = after) → 改 + 记一行 rule_edits。回整行(含规则原文)。"""
    def impl(a):
        if a["_via"] not in ("page", "chat"):
            raise _PgError("22023", "via must be page or chat")
        who = "".join(" " if unicodedata.category(c) == "Cc" else c for c in (a["_by_name"] or "")).strip(" ")
        who = who[:40].strip(" ")
        if not who:
            raise _PgError("22023", "by_name must not be empty")
        if a["_by_key"] is not None and not re.fullmatch(r"[0-9a-f]{8,16}", a["_by_key"]):
            raise _PgError("22023", "by_key must be 8-16 lowercase hex characters")
        if a["_via"] == "page" and a["_by_key"] is None:
            raise _PgError("22023", "page edits need by_key")
        if a["_user_id"] is None:
            raise _PgError("42501", "no caller identity")
        team = a["_team_id"] or a["_user_id"]
        admin = a["_team_rule_admin"]
        if admin is None:
            admin = a["_team_id"] is None or a["_team_id"] == a["_user_id"]
        fields = a["_fields"]
        if not isinstance(fields, dict) or not fields:
            raise _PgError("22023", "fields must be a non-empty object")
        if [k for k in fields if k not in (_PAGE_ALLOWED if a["_via"] == "page" else _ALLOWED)]:
            raise _PgError("22023", "fields not editable")
        cur = next((r for r in client.rows["memories"] if r["id"] == a["_memory_id"]), None)
        if cur is None:
            raise _PgError("PT404", "rule not found")
        layer = cur.get("layer") or "team"
        if cur.get("scope") == "global":
            if a["_via"] == "page":
                raise _PgError("42501", "global rule: not editable on the page")
            if layer == "personal":
                if cur["user_id"] != a["_user_id"]:
                    raise _PgError("42501", "personal rule of another identity")
            elif cur["user_id"] != team or not admin:
                raise _PgError("42501", "global rule of another identity")
        elif a["_project_id"] is None or cur.get("project_id") != a["_project_id"]:
            raise _PgError("42501", "rule outside this project")
        elif not any(p["id"] == cur["project_id"] and p.get("owner_id") == team for p in client.rows["projects"]):
            raise _PgError("42501", "rule outside this team")
        elif layer == "personal":
            if cur["user_id"] != a["_user_id"]:
                raise _PgError("42501", "personal rule of another identity")
        elif not admin:
            raise _PgError("42501", "team rule requires team_rule_admin")
        if cur.get("memory_type") != "rule":
            raise _PgError("22023", "not a writing rule")
        exp = a["_expect"]
        if exp is not None and any(cur.get(k) != v for k, v in exp.items()):
            raise _PgError("PT409", "rule changed since it was read", hint="stale_read")
        if "status" in fields and fields["status"] not in ("candidate", "confirmed"):
            raise _PgError("22023", "status must be candidate or confirmed")
        before = {k: v for k, v in cur.items() if k != "embedding"}
        if all(cur.get(k) == v for k, v in fields.items()):
            return [{"edit_id": None, "before": before, "after": before}]
        cur.update(fields)
        after = {k: v for k, v in cur.items() if k != "embedding"}
        edits = client.rows.setdefault("rule_edits", [])
        new_id = max((e["id"] for e in edits), default=0) + 1
        edits.append({"id": new_id, "project_id": None if cur.get("scope") == "global" else cur["project_id"],
                      "memory_id": cur["id"], "target": "rule", "action": "state", "before": before, "after": after,
                      "via": a["_via"], "by_name": who, "by_key": a["_by_key"], "undoes": None,
                      "created_at": datetime.now(timezone.utc).isoformat()})
        return [{"edit_id": new_id, "before": before, "after": after}]
    return impl


def _db(*, with_027: bool = True) -> FakeClient:
    c = FakeClient(rows={
        "projects": [
            {"id": PROJ, "name": "示例项目-产品向", "brand": "示例牌", "owner_id": TEAM, "default_params": "{}"},
            {"id": PROJ_ELSE, "name": "别的团队的项目", "brand": "丙牌", "owner_id": OUTSIDER, "default_params": "{}"},
        ],
        "memories": _rows(),
        "rule_edits": [],
        "tv_project_map": [{"tv_project_id": TV, "project_id": PROJ, "ingest_target": True}],
    })
    if with_027:
        c.rpc_impl["deskcore_rule_set_state"] = _fake_027(c)
    return c


def _row(c: FakeClient, rid: str) -> dict:
    return next(r for r in c.rows["memories"] if r["id"] == rid)


def _calls(c: FakeClient) -> list[dict]:
    return [a for n, a in c.rpc_calls if n == "deskcore_rule_set_state"]


def _as_b(c, rid, action, **kw):
    """写手乙(不是团队规则管理员)在对话里改一条。"""
    kw.setdefault("by_name", NAME_B)
    kw.setdefault("by_key", FP_B)
    return core.set_rule_state(c, rid, action, user_id=WRITER_B, team_id=TEAM, team_rule_admin=False, **kw)


def _as_admin(c, rid, action, **kw):
    return core.set_rule_state(c, rid, action, user_id=WRITER_A, team_id=TEAM, team_rule_admin=True,
                               by_name="示例管理员", by_key="fedcba9876543210", **kw)


@pytest.fixture(autouse=True)
def kicks(monkeypatch):
    """补编的替身(同 test_rule_compile 的写法): 只记 (项目, 参数), 不起线程。"""
    got: list = []
    monkeypatch.setattr(core, "_kick_rule_compile", lambda client, pid, **kw: got.append((pid, kw)))
    return got


@pytest.fixture()
def direct_writes(monkeypatch):
    """store.update_memory_fields 被调了几次(照样真写, 只是记下来)。"""
    seen: list = []
    real = store.update_memory_fields

    def spy(client, memory_id, fields):
        seen.append((memory_id, dict(fields)))
        return real(client, memory_id, fields)
    monkeypatch.setattr(store, "update_memory_fields", spy)
    return seen


# ── 1. 参数: 正好是 027 的那 10 个 ────────────────────────────────────────────────────────────────

def _027_params() -> list[str]:
    sql = (Path(__file__).resolve().parent.parent / "migrations" / "027_writer_layers.sql").read_text(encoding="utf-8")
    m = re.search(r"CREATE OR REPLACE FUNCTION autowriter\.deskcore_rule_set_state\((.*?)\)\s*RETURNS TABLE\((.*?)\)",
                  sql, re.S)
    assert m, "027 里找不到 deskcore_rule_set_state"
    assert [col.strip().split()[0] for col in m.group(2).split(",")] == ["edit_id", "before", "after"]
    return [ln.strip().split()[0] for ln in m.group(1).split(",") if ln.strip()]


def test_the_027_function_takes_the_10_args_the_store_sends():
    assert _027_params() == list(store.RULE_SET_STATE_ARGS)


@pytest.mark.parametrize("rid,action,kw,fields", [
    (R_B, "mute", {"days": 7}, None),
    (R_B_MUTED, "unmute", {}, {"muted_until": None}),
    (R_B, "retire", {}, {"status": "candidate"}),
    (R_B_TRIAL, "promote", {}, {"status": "confirmed"}),
    (R_B, "set_direction", {"direction": "流量向"}, {"applicability": "流量向"}),
    (R_B_DIR, "set_direction", {"direction": "通用"}, {"applicability": None}),
    (R_B_DIR, "set_direction", {"direction": ""}, {"applicability": None}),
], ids=["mute", "unmute", "retire", "promote", "direction-tag", "direction-general", "direction-empty"])
def test_each_action_calls_the_logged_function_once_with_exactly_its_10_args(rid, action, kw, fields, direct_writes):
    c = _db()
    t0 = datetime.now(timezone.utc)
    _as_b(c, rid, action, **kw)
    (args,) = _calls(c)
    assert list(args) == _027_params(), "正好那 10 个具名参数, 次序同 027"
    assert args["_memory_id"] == rid and args["_user_id"] == WRITER_B
    assert args["_via"] == "chat" and args["_expect"] is None
    assert args["_project_id"] == PROJ and isinstance(args["_project_id"], str)
    assert args["_team_id"] == TEAM
    assert args["_team_rule_admin"] is False, "显式的 bool, 不是 None"
    assert (args["_by_name"], args["_by_key"]) == (NAME_B, FP_B)
    if fields is None:                                      # mute: 现在 + days 天
        assert set(args["_fields"]) == {"muted_until"}
        until = datetime.fromisoformat(args["_fields"]["muted_until"])
        assert timedelta(days=7) <= until - t0 <= timedelta(days=7, minutes=1)
    else:
        assert args["_fields"] == fields
    assert direct_writes == [], "函数在就不直写"


def test_global_rules_send_no_project_id():
    c = _db()
    _as_b(c, R_G_B, "mute", days=3)
    _as_admin(c, R_G_TEAM, "promote")
    b, admin = _calls(c)
    assert b["_project_id"] is None and admin["_project_id"] is None
    assert (b["_team_id"], b["_team_rule_admin"]) == (TEAM, False)
    assert (admin["_team_id"], admin["_team_rule_admin"], admin["_user_id"]) == (TEAM, True, WRITER_A)
    assert _row(c, R_G_B)["muted_until"] and _row(c, R_G_TEAM)["status"] == "confirmed"


def test_the_admin_flag_is_the_same_bool_the_app_side_check_used():
    """没传 team_rule_admin: 多写手模式(团队 ≠ 自己)当 False, 单人模式(团队 = 自己 / 没给团队)当 True —— 照样是显式的 bool。"""
    c = _db()
    core.set_rule_state(c, R_B, "retire", user_id=WRITER_B, team_id=TEAM)
    c.rows["projects"][0]["owner_id"] = WRITER_B               # 单人模式: 这个项目就是写手乙自己的
    _row(c, R_B)["status"] = "confirmed"
    core.set_rule_state(c, R_B, "retire", user_id=WRITER_B)
    multi, solo = _calls(c)
    assert multi["_team_rule_admin"] is False and multi["_team_id"] == TEAM
    assert solo["_team_rule_admin"] is True and solo["_team_id"] == WRITER_B


# ── 2. 名字和钥匙指纹 ──────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("given,want", [
    (NAME_B, NAME_B),
    ("  " + NAME_B + "\t ", NAME_B),
    ("名" * 50, "名" * 40),
    ("甲\n乙", "甲 乙"),
    ("", f"user {WRITER_B[:8]}"),
    (None, f"user {WRITER_B[:8]}"),
    ("   ", f"user {WRITER_B[:8]}"),
    ("\x01\x02\x7f", f"user {WRITER_B[:8]}"),
], ids=["plain", "padded", "too-long", "newline", "empty", "none", "blank", "control-only"])
def test_by_name_is_the_callers_name_trimmed_with_the_user_fallback(given, want):
    c = _db()
    _as_b(c, R_B, "mute", by_name=given)
    (args,) = _calls(c)
    assert args["_by_name"] == want and args["_by_name"].strip()
    assert c.rows["rule_edits"][0]["by_name"] == want, "库里(假件同 027)记下的也是它"


@pytest.mark.parametrize("given,want", [
    (FP_B, FP_B), ("abcdef12", "abcdef12"), (None, None), ("", None), ("ABCDEF12", None), ("abc1234", None),
    ("0123456789abcdef0", None), ("abcdef12\n", None), ("abcdefgh", None), (12345678, None),
])
def test_by_key_passes_only_8_to_16_lowercase_hex(given, want):
    c = _db()
    _as_b(c, R_B, "mute", by_key=given)
    (args,) = _calls(c)
    assert args["_by_key"] == want
    assert c.rows["rule_edits"][0]["by_key"] == want, "别的形状不报 22023, 记成 NULL"


# ── 3. 函数不在: 退回直写, 只有这一条退路 ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("missing", [
    None,                                                       # 假件里没有这个函数: PGRST202
    _PgError("42883", "function autowriter.deskcore_rule_set_state(uuid) does not exist"),
    _PgError("PGRST202", "Could not find the function autowriter.deskcore_rule_set_state in the schema cache"),
], ids=["no-function", "42883", "PGRST202"])
def test_a_missing_function_falls_back_to_the_direct_write_once_and_says_so(missing, direct_writes, caplog):
    c = _db(with_027=missing is not None)
    if missing is not None:
        def boom(_a):
            raise missing
        c.rpc_impl["deskcore_rule_set_state"] = boom
    with caplog.at_level(logging.DEBUG):
        out = _as_b(c, R_B, "mute", days=30)
    assert len(_calls(c)) == 1 and len(direct_writes) == 1
    assert direct_writes[0][0] == R_B and set(direct_writes[0][1]) == {"muted_until"}
    assert _row(c, R_B)["muted_until"] == out["now"]["muted_until"] and c.rows["rule_edits"] == []
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert (f"set_rule_state: 027 的 deskcore_rule_set_state 不在, 对话里这次改动没留痕(memory={R_B[:8]})"
            in logged)
    assert R_B not in logged and "写手乙的个人规则原文" not in logged and NAME_B not in logged and FP_B not in logged
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING and "set_rule_state" in r.getMessage()]
    assert len(warnings) == 1


# ── 4. 库里拒了: 三句固定的话; 别的原样上抛 ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("code,exc_type,message", [
    ("PT404", core.ProjectNotFound, f"规则不存在: {R_B}"),
    ("42501", PermissionError, "这条规则当前身份不能修改(可能刚换了归属或权限); 请用户找负责人看一下。"),
    ("22023", ValueError, "这个值不能用在这条规则上, 没改。"),
])
def test_refusals_map_by_code_and_never_carry_the_database_text(code, exc_type, message, direct_writes, caplog):
    c = _db()

    def refuse(_a):
        raise _PgError(code)
    c.rpc_impl["deskcore_rule_set_state"] = refuse
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(exc_type) as got:
            _as_b(c, R_B, "mute")
    assert str(got.value) == message
    assert got.value.__cause__ is None and got.value.__suppress_context__, "库里的报错不挂在异常链上"
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert DB_TEXT not in logged and DB_TEXT not in str(got.value)
    assert f"set_rule_state: 库里没让改(_PgError code={code}, memory={R_B[:8]})" in logged
    assert direct_writes == [] and _row(c, R_B)["muted_until"] is None


def test_a_refusal_whose_text_looks_like_a_missing_function_is_still_a_refusal(direct_writes):
    """先看错误码: 42501 的报错原文里碰巧有 "does not exist" 也不会被当成没跑 027、退回直写。"""
    c = _db()

    def refuse(_a):
        raise _PgError("42501", "role does not exist 合成的")
    c.rpc_impl["deskcore_rule_set_state"] = refuse
    with pytest.raises(PermissionError):
        _as_b(c, R_B, "mute")
    assert direct_writes == [] and _row(c, R_B)["muted_until"] is None


@pytest.mark.parametrize("err", [
    _PgError("PT409", "rule changed since it was read", hint="stale_read"),
    _PgError("55P03", "lock timeout"),
    _PgError("0A000", "not supported"),
    ConnectionError("合成的网络错误 " + DB_TEXT),
    RuntimeError("deskcore_rule_set_state returned an unexpected shape"),
], ids=["PT409", "55P03", "0A000", "network", "shape"])
def test_other_errors_are_raised_as_is_without_a_direct_write(err, direct_writes, caplog):
    c = _db()

    def boom(_a):
        raise err
    c.rpc_impl["deskcore_rule_set_state"] = boom
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(type(err)) as got:
            _as_b(c, R_B, "retire")
    assert got.value is err
    assert direct_writes == [] and _row(c, R_B)["status"] == "confirmed"
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "合成的网络错误" not in logged and DB_TEXT not in logged
    assert f"set_rule_state: 留痕的改动没成({type(err).__name__}" in logged


@pytest.mark.parametrize("err", [
    _PgError("42P01", 'relation "autowriter.rule_edits" does not exist'),
    _PgError("42703", 'column "applicability" does not exist'),
    _PgError("42883", "function autowriter.some_helper(uuid) does not exist"),
    RuntimeError('relation "autowriter.rule_edits" does not exist'),
], ids=["42P01", "42703", "42883-other-function", "no-code-relation"])
def test_a_missing_table_or_column_is_not_a_missing_function(err, direct_writes, caplog):
    """D-235: 只有「027 的函数不在」才退回直写。缺表 / 缺列 / 函数体里别的函数不在, 报错里也有 "does not exist", 原来
    rpc_missing 一律当成没跑 027, 静默改成不留痕的直写(规定页撤销找不到这次改动)。现在原样上抛、不直写、不记 rule_edits。"""
    c = _db()

    def boom(_a):
        raise err
    c.rpc_impl["deskcore_rule_set_state"] = boom
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(type(err)) as got:
            _as_b(c, R_B, "mute", days=30)
    assert got.value is err
    assert direct_writes == [] and _row(c, R_B)["muted_until"] is None and c.rows["rule_edits"] == []
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "没留痕" not in logged and "set_rule_state: 留痕的改动没成(" in logged


@pytest.mark.parametrize("exc, missing", [
    (RuntimeError("PGRST202 Could not find the function in the schema cache"), True),
    (RuntimeError("Could not find the function autowriter.deskcore_rule_set_state(_fields) in the schema cache"), True),
    (RuntimeError('{"code":"42883","message":"function autowriter.deskcore_rule_set_state(uuid) does not exist"}'), True),
    (RuntimeError('relation "autowriter.rule_edits" does not exist'), False),
    (RuntimeError('column "applicability" does not exist'), False),
    (RuntimeError('{"code":"42883","message":"function autowriter.some_helper(uuid) does not exist"}'), False),
    (_PgError("PGRST202", "Could not find the function"), True),
    (_PgError("42883", "function autowriter.deskcore_rule_set_state(uuid) does not exist"), True),
    (_PgError("42883", "operator does not exist: text = uuid"), False),
    (_PgError("42P01", "relation does not exist"), False),
    (_PgError("42703", "column does not exist"), False),
    (TimeoutError("timed out"), False),
], ids=["text-pgrst202", "text-named", "text-42883-named", "text-relation", "text-column", "text-42883-other",
        "code-PGRST202", "code-42883-named", "code-42883-operator", "code-42P01", "code-42703", "timeout"])
def test_the_missing_function_check_is_narrow(exc, missing):
    assert store.rule_set_state_missing(exc) is missing


def test_an_unexpected_return_shape_is_raised_too():
    c = _db()
    c.rpc_impl["deskcore_rule_set_state"] = lambda a: []
    with pytest.raises(RuntimeError):
        _as_b(c, R_B, "retire")


def test_the_three_sentences_pass_the_writer_facing_checks():
    for t in (core.RULE_CHAT_NOT_FOUND, core.RULE_CHAT_FORBIDDEN, core.RULE_CHAT_BAD_VALUE, core.RULE_EDITS_IMPACT):
        assert not [f for f in FORBIDDEN if f in t], t
        assert not [f for f in ("SQL", "RPC", "rule_edits", "PT409", "42501", "22023", "DESKCORE_") if f in t], t


# ── 5. app 这边的检查先跑 ─────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("rid,action,kw,exc_type", [
    (R_A, "mute", {}, PermissionError),                       # 别的写手的个人规则
    (R_HARD, "mute", {}, PermissionError),                    # 团队的硬约束, 没有管理员标记
    (R_SHARED, "mute", {}, PermissionError),                  # 同事分享的: 只能对自己关掉
    (R_G_TEAM, "promote", {}, PermissionError),               # 团队所有项目通用的, 没有管理员标记
    (R_ELSE, "mute", {}, PermissionError),                    # 别的团队的项目
    (R_NOTE, "mute", {}, ValueError),                         # 不是规则
    (_rid(99), "mute", {}, core.ProjectNotFound),             # 没有这条
    (R_B, "delete", {}, ValueError),                          # 不认识的 action
    (R_B, "mute", {"days": -1}, ValueError),
    (R_B, "set_direction", {"direction": "产品"}, ValueError),  # 半个方向词
], ids=["other-writer", "team-hard", "shared-by-another", "global-team", "other-team-project", "not-a-rule", "missing", "action", "days",
        "direction"])
def test_app_side_checks_refuse_before_any_function_call(rid, action, kw, exc_type, direct_writes, monkeypatch):
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps({"k-writer-a-000000": {"user_id": WRITER_A, "name": "写手甲", "team_id": TEAM}}))
    c = _db()
    with pytest.raises(exc_type):
        _as_b(c, rid, action, **kw)
    assert _calls(c) == [] and direct_writes == [] and c.rows["rule_edits"] == []


def test_the_admin_still_cannot_touch_another_writers_personal_rule():
    c = _db()
    with pytest.raises(PermissionError):
        _as_admin(c, R_B, "mute")
    assert _calls(c) == []


# ── 6. 回报: now 从 after 来, content 从 row 来 ───────────────────────────────────────────────────

def test_now_comes_from_the_functions_after_and_content_never_does():
    c = _db()
    c.rpc_impl["deskcore_rule_set_state"] = lambda a: [{
        "edit_id": 7, "before": {"content": "函数回来的原文", "status": "candidate"},
        "after": {"content": "函数回来的原文", "status": "confirmed", "muted_until": FAR, "applicability": "产品向",
                  "severity": "hard", "user_id": WRITER_A}}]
    out = _as_b(c, R_B_TRIAL, "promote")
    assert out == {"memory_id": R_B_TRIAL, "content": "写手乙试用的个人规则", "action": "promote", "layer": "personal",
                   "now": {"status": "confirmed", "muted_until": FAR, "applicability": "产品向"}}
    assert "函数回来的原文" not in json.dumps(out, ensure_ascii=False)


def test_a_null_applicability_reads_as_general_and_a_noop_reports_the_current_state():
    c = _db()
    out = _as_b(c, R_B, "set_direction", direction="通用")       # 本来就是通用: 函数回 edit_id NULL
    assert out["now"] == {"status": "confirmed", "muted_until": None, "applicability": "通用"}
    assert c.rows["rule_edits"] == [], "没改就不记"
    out = _as_b(c, R_B_DIR, "set_direction", direction="产品向")
    assert out["now"]["applicability"] == "产品向" and len(c.rows["rule_edits"]) == 1


# ── 7. 补编照旧 ────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("rid,action,kw,kicked", [
    (R_B_TRIAL, "promote", {}, True),
    (R_B_MUTED, "unmute", {}, True),
    (R_B, "set_direction", {"direction": "流量向"}, True),
    (R_B_DIR, "set_direction", {"direction": "流量向"}, False),   # 方向没变
    (R_B, "mute", {}, False),
    (R_B, "retire", {}, False),
], ids=["promote", "unmute", "direction-changed", "direction-same", "mute", "retire"])
def test_compile_kicks_exactly_as_before(rid, action, kw, kicked, kicks):
    c = _db()
    _as_b(c, rid, action, **kw)
    want = [(PROJ, {"reason": "set_rule_state", "bypass_cooldown": True, "user_id": WRITER_B, "team_id": TEAM})]
    assert kicks == (want if kicked else [])


def test_unmuting_a_trial_rule_does_not_kick_and_promoting_an_already_live_one_still_does(kicks):
    c = _db()
    _row(c, R_B_TRIAL)["muted_until"] = FAR
    _as_b(c, R_B_TRIAL, "unmute")
    assert kicks == [], "试用的规则恢复了也不生效"
    _as_b(c, R_B, "promote")                                    # 本来就生效: 函数说没改, 补编照旧(同原来直写)
    assert [pid for pid, _ in kicks] == [PROJ] and c.rows["rule_edits"][-1]["memory_id"] == R_B_TRIAL


def test_a_global_rule_kicks_on_the_teams_mapped_project(kicks):
    c = _db()
    _as_admin(c, R_G_TEAM, "promote")
    assert kicks == [(PROJ, {"reason": "set_rule_state", "bypass_cooldown": True, "user_id": WRITER_A,
                             "team_id": TEAM})]


# ── 8. 工具层 ─────────────────────────────────────────────────────────────────────────────────

_SCHEMA = {"properties": {"action": {"title": "Action", "type": "string"},
                          "days": {"default": 90, "title": "Days", "type": "integer"},
                          "direction": {"default": "", "title": "Direction", "type": "string"},
                          "memory_id": {"title": "Memory Id", "type": "string"},
                          "project_id": {"default": "", "title": "Project Id", "type": "string"}},
           "required": ["memory_id", "action"], "title": "set_rule_stateArguments", "type": "object"}


def test_the_tool_passes_the_injected_name_and_key_fingerprint_to_core(monkeypatch):
    c = _db()
    monkeypatch.setattr(core, "sb", lambda: c)
    tools.set_rule_state(R_B, "mute", days=5, _user_id=WRITER_B, _team_id=TEAM, _team_rule_admin=False,
                         _caller_name=NAME_B, _caller_key_fp=FP_B)
    (args,) = _calls(c)
    assert (args["_by_name"], args["_by_key"], args["_via"]) == (NAME_B, FP_B, "chat")


def test_the_server_injects_name_and_key_and_ignores_what_the_caller_sends(monkeypatch):
    pytest.importorskip("fastapi")                                   # CI 第一遍不装 deskcore 的依赖, 第二遍装了再跑
    import deskcore.app as A
    c = _db()
    monkeypatch.setattr(core, "sb", lambda: c)
    token = A._caller.set(identity.Caller(WRITER_B, NAME_B, True, team_id=TEAM, team_rule_admin=False, key_fp=FP_B))
    try:
        A._call_tool("set_rule_state", {"memory_id": R_B, "action": "mute", "_caller_name": "冒名的人",
                                        "_caller_key_fp": "ffffffffffffffff", "_user_id": WRITER_A,
                                        "_team_rule_admin": True})
    finally:
        A._caller.reset(token)
    (args,) = _calls(c)
    assert (args["_by_name"], args["_by_key"], args["_user_id"], args["_team_rule_admin"]) == \
           (NAME_B, FP_B, WRITER_B, False)
    assert {"_caller_name", "_caller_key_fp"} <= set(A._INJECTED_PARAMS)


def _description_sha(fn) -> str:
    # 先 cleandoc 再算: 3.13 编译时会去掉说明的缩进, 3.11 (CI) 不去, 直接算两边对不上
    return hashlib.sha256(inspect.cleandoc(fn.__doc__).encode("utf-8")).hexdigest()


def test_the_tool_description_and_protocol_version_match_the_snapshot():
    assert _description_sha(tools.set_rule_state) == pinned_description("set_rule_state"), "说明跟快照对不上"
    assert tools.protocol_text()[1] == PINNED_PROTOCOL_VERSION


def test_the_mcp_schema_does_not_show_the_injected_name_and_key():
    anyio = pytest.importorskip("anyio")
    pytest.importorskip("fastapi")
    pytest.importorskip("mcp")
    import deskcore.app as A
    assert A._mcp is not None
    by = {t.name: t for t in anyio.run(A._mcp.list_tools)}
    assert by["set_rule_state"].inputSchema == _SCHEMA, "注入的 _caller_name / _caller_key_fp 不露出来"
    assert by["set_rule_state"].description == tools.set_rule_state.__doc__.strip()


def test_a_bad_value_is_invalid_input_at_the_tool_layer(monkeypatch):
    c = _db()
    monkeypatch.setattr(core, "sb", lambda: c)

    def refuse(_a):
        raise _PgError("22023")
    c.rpc_impl["deskcore_rule_set_state"] = refuse
    with pytest.raises(tools.InvalidInput) as got:
        tools.set_rule_state(R_B, "mute", _user_id=WRITER_B, _team_id=TEAM, _team_rule_admin=False)
    assert str(got.value) == core.RULE_CHAT_BAD_VALUE


# ── 9. 规定页: 限额只数页面上的、提示那一句、v3 页面不变 ────────────────────────────────────────────────

def test_the_page_rate_limit_counts_page_edits_only():
    at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    rows = ([{"id": 100 + k, "via": "chat", "by_key": FP_B, "created_at": at} for k in range(40)]
            + [{"id": 200 + k, "via": "page", "by_key": FP_B, "created_at": at} for k in range(3)]
            + [{"id": 300 + k, "via": "page", "by_key": "fedcba9876543210", "created_at": at} for k in range(5)])
    c = FakeClient(rows={"rule_edits": rows})
    since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    assert store.rule_edits_count_by_key(c, FP_B, since, 30) == 3
    (call,) = c.calls
    assert ("eq", "via", "page") in call["filters"] and call["cols"] == "id"


def test_chat_edits_do_not_use_up_the_pages_thirty_per_hour():
    c = _db()
    for _ in range(16):                                         # 32 次对话里的改动, 都带同一个 by_key
        _as_b(c, R_B, "mute")
        _as_b(c, R_B, "unmute")
    assert len(c.rows["rule_edits"]) == 32 and {e["via"] for e in c.rows["rule_edits"]} == {"chat"}
    since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    assert store.rule_edits_count_by_key(c, FP_B, since, core.RULES_PAGE_EDIT_RATE) == 0


def test_the_recent_hint_says_chat_edits_are_listed_too():
    assert viewpage.RECENT_HINT == ("这里列你在这一页看得到的规则最近 20 次改动(页面上点的和在对话里改的都在)。"
                                    "每次改动只能撤销一次; 那次之后这条规则又改过的, 撤销不了, 直接点规则右边的开关。")
    assert "还不记在这里" not in viewpage.RECENT_HINT


def test_a_read_only_page_is_still_byte_for_byte_the_same():
    from tests.test_rules_page_edit import _V3_PAGE, _V3_SHA256
    out = viewpage.render_rules(_V3_PAGE, "fixed-nonce-0001", now=0)
    assert hashlib.sha256(out.encode("utf-8")).hexdigest() == _V3_SHA256


# ── 10. store 那一层和在仿 027 的假库上走一遍 ──────────────────────────────────────────────────────

def test_store_hands_back_only_the_state_fields_it_was_asked_for():
    full = {"content": "规则原文", "status": "confirmed", "muted_until": FAR, "applicability": "产品向",
            "severity": "hard", "user_id": WRITER_B}
    c = FakeClient(rpc_impl={"deskcore_rule_set_state": lambda a: [{"edit_id": 3, "before": full, "after": full}]})
    args = {k: None for k in store.RULE_SET_STATE_ARGS}
    assert store.rule_set_state(c, args) == {"edit_id": 3, "after": {"status": "confirmed", "muted_until": FAR}}, \
        "页面那一路(默认)原样只有两样"
    got = store.rule_set_state(c, args, keep=core.RULE_STATE_CHAT_KEEP)
    assert got == {"edit_id": 3, "after": {"status": "confirmed", "muted_until": FAR, "applicability": "产品向"}}
    assert "规则原文" not in json.dumps(got, ensure_ascii=False)
    n = len(c.rpc_calls)
    for bad in (("status", "content"), ("user_id",), ()):
        with pytest.raises(ValueError):
            store.rule_set_state(c, args, keep=bad)
    assert len(c.rpc_calls) == n, "keep 不对就不调函数"


def test_end_to_end_chat_edits_change_the_rule_and_log_one_row_each():
    c = _db()
    _as_b(c, R_B, "mute", days=10)
    _as_b(c, R_B, "mute", days=11)                              # 日子不同: 又记一行
    _as_b(c, R_B_DIR, "set_direction", direction="流量向")       # 本来就是: 不记
    _as_b(c, R_G_B, "retire")                                   # 所有项目通用的: project_id 是 NULL
    edits = c.rows["rule_edits"]
    assert [(e["memory_id"], e["project_id"], e["via"], e["by_name"], e["by_key"]) for e in edits] == [
        (R_B, PROJ, "chat", NAME_B, FP_B), (R_B, PROJ, "chat", NAME_B, FP_B), (R_G_B, None, "chat", NAME_B, FP_B)]
    assert edits[0]["before"]["muted_until"] is None and edits[0]["after"]["muted_until"]
    assert _row(c, R_G_B)["status"] == "candidate"
    recent = store.rule_edits_recent(c, PROJ)
    assert [r["id"] for r in recent] == [2, 1] and {r["via"] for r in recent} == {"chat"}


def test_ownership_that_changed_after_the_read_is_refused_by_the_function(monkeypatch, direct_writes):
    """app 这边读的是旧的一行(那时还是写手乙的个人规则), 库里锁行时已经成了团队规则: 027 拒(42501), 一个字不改、不记。"""
    c = _db()
    stale = dict(_row(c, R_TEAM), layer="personal", user_id=WRITER_B)
    real = store.memory_row
    monkeypatch.setattr(store, "memory_row", lambda client, mid: dict(stale) if mid == R_TEAM else real(client, mid))
    with pytest.raises(PermissionError) as got:
        _as_b(c, R_TEAM, "mute")
    assert str(got.value) == core.RULE_CHAT_FORBIDDEN
    assert _row(c, R_TEAM)["muted_until"] is None and c.rows["rule_edits"] == [] and direct_writes == []
