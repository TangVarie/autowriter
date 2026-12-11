"""规定页上直接停用 / 恢复(2026-12-10, W-73 / W-76 PR 2 第一步, docs/deskcore.md §3.50)。

钉住:
  1. v4 令牌: 来回一致; 被改、过期、钥匙不对是 None; 和 v3 / v2 / 按批的互相打不开; 指纹只认 16 位小写十六进制;
     mint_rules 只在有指纹、指纹带服务端秘密、开关开着时发 v4; 回包那一句照样被认页面链接的正则整行拿掉;
  2. 钥匙记录: caller_for_key_fp 在几把钥匙里找对那一把; 指纹不对、钥匙表配坏了是 None; 单钥匙模式也行;
     两个秘密都没有时 key_fp_keyed 是 False;
  3. GET v4: 按钮只在自己的个人规则上, 团队规则只给团队规则管理员, 所有项目通用的和试用的一律没有; 停用 / 恢复按状态;
     只有 v4 的 CSP 是 form-action 'self'; 没有脚本、链接、图片, 表单不带 action; 隐藏的值都转义; 只读库;
     钥匙删了、换了人 → 出错页, 一次库都不碰(换了团队: 读一次项目行之后出错页, 规则一条不读);
  4. POST 的形状: 别的动词照旧要钥匙; v2 / v3 / 按批的令牌是出错页(不读请求体、不碰库); 请求体太大、类型不对、
     op 不认识(含这一步还没有的 undo)、id 不是 UUID → r=bad 不碰库; 表单里夹带的名字、钥匙、via、user、团队一律不看;
  5. 调函数的参数: 正好 10 个具名参数; 停用 90 天 / 恢复是清掉 muted_until; _expect 是页面上看到的原样; 名字、by_key、
     团队、是不是管理员都从现在的钥匙记录拿;
  6. 报错 → 结果代号(只看错误码和 HINT); 别的异常是 busy, 日志里没有报错原文;
  7. 每把钥匙每小时 30 次: 别的钥匙的、一小时以前的不算;
  9. 恢复之后同对话那样在后台补编(用 core.sb()), 补编出错不影响结果;
 10. 写手看得到的新字都过 FORBIDDEN; 11. 日志里没有令牌、完整 id、名字; 12. 参数名和 027 的函数对得上。
所有文本都是合成的, 钥匙是测试里现编的。
"""
from __future__ import annotations

import base64
import inspect
import json
import logging
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit
from pathlib import Path

import pytest

from deskcore import core, identity, store, tools, tvlink, viewpage
from tests.fakes import FakeClient
from tests.test_viewpage import _Doc
from tests.test_writer_facing_text import FORBIDDEN

fastapi_testclient = pytest.importorskip("fastapi.testclient")

SECRET = "xianbian-de-gaiguiding-miyao-0001"                 # 现编的
KEY = viewpage.derive_key(SECRET)
OTHER_KEY = viewpage.derive_key("xianbian-de-gaiguiding-miyao-0002")
BASE = "https://desk.example.com"
NOW = 1_800_000_000
EXP = NOW + 3600

TEAM = "10000000-0000-4000-8000-000000000000"
WRITER_A = "20000000-0000-4000-8000-00000000000a"
WRITER_B = "20000000-0000-4000-8000-00000000000b"
ADMIN = "20000000-0000-4000-8000-0000000000ad"
OUTSIDER = "90000000-0000-4000-8000-000000000009"
PROJ = "30000000-0000-4000-8000-000000000001"
PROJ_ELSE = "30000000-0000-4000-8000-000000000002"

KEY_A = "k-shili-xieshou-jia-0123456789FAKE"                  # 现编的
KEY_B = "k-shili-xieshou-yi-0123456789FAKE"
KEY_ADMIN = "k-shili-guanliyuan-0123456789FAKE"
NAME_B = "示例写手乙"
NAME_ADMIN = "示例管理员"


def _rid(i: int) -> str:
    return f"{i:08x}-1111-4111-8111-{i:012x}"


R_TEAM, R_TEAM_MUTED, R_B, R_B_MUTED, R_B_TRIAL, R_B_DIR, R_A, R_G_TEAM, R_G_B, R_ELSE = (_rid(i) for i in range(1, 11))
FAR = "2099-01-05T00:00:00+00:00"


def _rule(rid: str, content: str, *, user_id=TEAM, layer="team", **kw) -> dict:
    row = {"id": rid, "content": content, "severity": "soft", "scope": "project", "project_id": PROJ,
           "user_id": user_id, "layer": layer, "status": "confirmed", "memory_type": "rule", "muted_until": None,
           "rule_kind": None, "rule_payload": None, "created_at": "2026-11-01T03:00:00+00:00", "frequency": 1,
           "applicability": None, "embedding": [0.1], "source_feedback": "deskcore"}
    row.update(kw)
    return row


def _rows() -> list[dict]:
    return [
        _rule(R_TEAM, "团队规则一条"),
        _rule(R_TEAM_MUTED, "团队规则停着的", muted_until=FAR),
        _rule(R_B, "写手乙的个人规则", user_id=WRITER_B, layer="personal", severity="hard"),
        _rule(R_B_MUTED, "写手乙停着的个人规则", user_id=WRITER_B, layer="personal", muted_until=FAR),
        _rule(R_B_TRIAL, "写手乙试用的个人规则", user_id=WRITER_B, layer="personal", status="candidate"),
        _rule(R_B_DIR, "写手乙另一个方向的规则", user_id=WRITER_B, layer="personal", applicability="流量向"),
        _rule(R_A, "写手甲的私密个人规则", user_id=WRITER_A, layer="personal"),
        _rule(R_G_TEAM, "团队所有项目通用的规则", scope="global", project_id=None),
        _rule(R_G_B, "写手乙所有项目通用的规则", user_id=WRITER_B, layer="personal", scope="global", project_id=None),
        _rule(R_ELSE, "别的项目的规则", project_id=PROJ_ELSE),
    ]


class _PgError(RuntimeError):
    """形状同 postgrest 的 APIError: 带 code / hint, str 里是那一整个报错(message 在里面)。"""

    def __init__(self, code: str, message: str = "合成的报错原文", hint=None):
        super().__init__(str({"code": code, "message": message, "hint": hint, "details": None}))
        self.code, self.hint, self.message = code, hint, message


def _fake_set_state(client: FakeClient):
    """027 的 deskcore_rule_set_state 在假件上的样子(只做这几条用例用得到的): 找行 → 比对 _expect → 一样就 noop →
    改 + 记一行 rule_edits。返回 ``TABLE(edit_id, before, after)``(before / after 是整行, 含规则原文)。"""
    def impl(args):
        row = next((r for r in client.rows["memories"] if r["id"] == args["_memory_id"]), None)
        if row is None:
            raise _PgError("PT404", "rule not found")
        exp = args.get("_expect") or {}
        if any(exp.get(k) != row.get(k) for k in exp):
            raise _PgError("PT409", "rule changed since it was read", hint="stale_read")
        before = {k: v for k, v in row.items() if k != "embedding"}
        if all(row.get(k) == v for k, v in args["_fields"].items()):
            return [{"edit_id": None, "before": before, "after": before}]
        row.update(args["_fields"])
        edits = client.rows.setdefault("rule_edits", [])
        new_id = len(edits) + 1
        edits.append({"id": new_id, "project_id": row["project_id"], "memory_id": row["id"], "via": args["_via"],
                      "by_name": args["_by_name"], "by_key": args["_by_key"],
                      "created_at": datetime.now(timezone.utc).isoformat()})
        return [{"edit_id": new_id, "before": before, "after": {k: v for k, v in row.items() if k != "embedding"}}]
    return impl


def _db() -> FakeClient:
    c = FakeClient(rows={
        "projects": [
            {"id": PROJ, "name": "示例项目-产品向", "brand": "示例牌", "owner_id": TEAM, "system_prompt": "示例总要求",
             "default_params": "{}"},
            {"id": PROJ_ELSE, "name": "别人的项目", "brand": "丙牌", "owner_id": OUTSIDER, "default_params": "{}"},
        ],
        "memories": _rows(),
        "rule_edits": [],
    })
    c.rpc_impl["deskcore_rule_set_state"] = _fake_set_state(c)
    return c


def _keys(**override) -> dict:
    keys = {
        KEY_A: {"user_id": WRITER_A, "name": "示例写手甲", "team_id": TEAM, "team_rule_admin": False},
        KEY_B: {"user_id": WRITER_B, "name": NAME_B, "team_id": TEAM, "team_rule_admin": False},
        KEY_ADMIN: {"user_id": ADMIN, "name": NAME_ADMIN, "team_id": TEAM, "team_rule_admin": True},
    }
    keys.update(override)
    return {k: v for k, v in keys.items() if v is not None}


def _fp(raw: str) -> str:
    return identity.key_fingerprint(raw)


def _v4(user=WRITER_B, raw=KEY_B, project=PROJ, expires_in=3600, key=KEY) -> str:
    return viewpage.make_rules_edit_token(project, user, _fp(raw), int(time.time()) + expires_in, key)


def _v3(user=WRITER_B, project=PROJ) -> str:
    return viewpage.make_rules_writer_token(project, user, int(time.time()) + 3600, KEY, team_rule_admin=True)


def _v2(project=PROJ) -> str:
    return viewpage.make_rules_token(project, int(time.time()) + 3600, KEY)


def _editor(raw=KEY_B) -> identity.Caller:
    got = identity.caller_for_key_fp(_fp(raw))
    assert got is not None
    return got


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)
    monkeypatch.setenv("DESKCORE_VIEW_SECRET", SECRET)
    monkeypatch.setenv("DESKCORE_PUBLIC_URL", BASE)
    for name in ("DESKCORE_VIEW_PAGE", "RAILWAY_PUBLIC_DOMAIN", "DESKCORE_RULES_PAGE_EDIT", "DESKCORE_API_KEY",
                 "DESKCORE_ALLOW_ANONYMOUS", "DESKCORE_DEFAULT_USER_ID", "DESKCORE_DEFAULT_TEAM_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps(_keys(), ensure_ascii=False))
    kicks: list = []
    monkeypatch.setattr(core, "_kick_rule_compile", lambda *a, **k: kicks.append((a, k)) or "off")
    return kicks


@pytest.fixture()
def db(monkeypatch):
    import deskcore.app as A
    deadline = time.monotonic() + 5                        # 别的用例故意留在后台的读先等它退
    while A._view_inflight and time.monotonic() < deadline:
        time.sleep(0.02)
    d = _db()
    monkeypatch.setattr(A, "_view_client", lambda: d)
    return d


@pytest.fixture()
def http(db):
    import deskcore.app as A
    return fastapi_testclient.TestClient(A.app, raise_server_exceptions=False)


def _forms(text: str) -> dict[str, dict]:
    """页面上每个表单 → {memory_id: {隐藏字段..., "button": 按钮上的字}}。"""
    out, cur = {}, None
    doc = _Doc(text)
    for tag, attrs in doc.tags:
        if tag == "form":
            cur = {"_attrs": attrs}
        elif tag == "input" and cur is not None:
            cur[attrs.get("name")] = attrs.get("value")
            if attrs.get("name") == "memory_id":
                out[attrs.get("value")] = cur
    for f in out.values():
        f.pop("_attrs", None)
    labels = re.findall(r'name="memory_id" value="([^"]+)".*?<button type="submit">([^<]+)</button>', text)
    for mid, label in labels:
        out[mid]["button"] = label
    return out


def _post(http, token, **form):
    return http.post(f"/v/{token}", data=form, follow_redirects=False)


def _set_state_calls(db) -> list[dict]:
    return [a for n, a in db.rpc_calls if n == "deskcore_rule_set_state"]


# ── 1. v4 令牌 ───────────────────────────────────────────────────────────────────────────────────

def test_v4_token_round_trips_and_expires_at_the_stated_second():
    fp = _fp(KEY_B)
    token = viewpage.make_rules_edit_token(PROJ, WRITER_B, fp, EXP, KEY)
    want = {"project_id": PROJ, "expires_at": EXP, "viewer_user_id": WRITER_B, "team_rule_admin": None, "key_fp": fp,
            "version": viewpage.RULES_EDIT_TOKEN_VERSION}
    assert viewpage.open_rules_viewer_token(token, KEY, NOW) == want
    assert viewpage.open_rules_viewer_token(token, KEY, EXP - 1) == want
    assert viewpage.open_rules_viewer_token(token, KEY, EXP) is None
    assert viewpage.open_rules_viewer_token(token, OTHER_KEY, NOW) is None
    assert viewpage.open_rules_token(token, KEY, NOW) == (PROJ, EXP)
    assert len(token) <= viewpage._TOKEN_MAX_CHARS and set(token) <= set(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


def test_changing_any_single_character_of_a_v4_token_voids_it():
    token = viewpage.make_rules_edit_token(PROJ, WRITER_B, _fp(KEY_B), EXP, KEY)
    for at in range(len(token)):
        for swap in ("A", "B", "-"):
            if token[at] != swap:
                assert viewpage.open_rules_viewer_token(token[:at] + swap + token[at + 1:], KEY, NOW) is None, at
    for forged in (token[:-1], token + "A", token + "=", " " + token):
        assert viewpage.open_rules_viewer_token(forged, KEY, NOW) is None


def test_v4_v3_v2_and_batch_tokens_do_not_open_as_each_other():
    fp = _fp(KEY_B)
    v4 = viewpage.make_rules_edit_token(PROJ, WRITER_B, fp, EXP, KEY)
    v3 = viewpage.make_rules_writer_token(PROJ, WRITER_B, EXP, KEY, team_rule_admin=True)
    v2 = viewpage.make_rules_token(PROJ, EXP, KEY)
    assert viewpage.open_rules_viewer_token(v3, KEY, NOW)["version"] == viewpage.RULES_WRITER_TOKEN_VERSION
    assert viewpage.open_rules_viewer_token(v2, KEY, NOW)["version"] == viewpage.RULES_TOKEN_VERSION
    for t in (v4, v3, v2):
        assert viewpage.open_token(t, KEY, NOW) is None and viewpage.read_token(t, KEY, NOW) is None
    for n in (1, 2, 3, 4):
        batch = viewpage.make_token([str(uuid.UUID(int=k + 1)) for k in range(n)], EXP, KEY)
        assert viewpage.open_rules_viewer_token(batch, KEY, NOW) is None
    # 只改版本号那一个字节(签名不动): v4 ↔ v3 / v2 都验不过
    for token in (v4, v3):
        raw = bytearray(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
        for version in (2, 3, 4, 1):
            if version == raw[0]:
                continue
            raw2 = bytes([version]) + bytes(raw[1:])
            forged = base64.urlsafe_b64encode(raw2).rstrip(b"=").decode()
            assert viewpage.open_rules_viewer_token(forged, KEY, NOW) is None
            assert viewpage.open_token(forged, KEY, NOW) is None
    # v3 的长度 + 指纹那几个字节拼上 v3 的签名: 不是 v4
    raw3 = base64.urlsafe_b64decode(v3 + "=" * (-len(v3) % 4))
    padded = base64.urlsafe_b64encode(raw3[:-16] + b"\0" * 7 + raw3[-16:]).rstrip(b"=").decode()
    assert viewpage.open_rules_viewer_token(padded, KEY, NOW) is None


@pytest.mark.parametrize("bad", ["0123456789ABCDEF", "0123456789abcde", "0123456789abcdef0", "g123456789abcdef",
                                 "", None, 123, " 0123456789abcdef"])
def test_the_fingerprint_must_be_16_lowercase_hex(bad):
    with pytest.raises(ValueError):
        viewpage.make_rules_edit_token(PROJ, WRITER_B, bad, EXP, KEY)
    assert identity.caller_for_key_fp(bad) is None


def test_mint_rules_signs_v4_only_with_a_fingerprint_a_server_secret_and_the_switch_on(monkeypatch):
    env = {"DESKCORE_VIEW_SECRET": SECRET, "DESKCORE_PUBLIC_URL": BASE}
    fp = _fp(KEY_B)

    def version(**kw):
        out = viewpage.mint_rules(PROJ, now=NOW, env=kw.pop("env", env), **kw)
        token = out["url"].rsplit("/", 1)[1]
        return viewpage.open_rules_viewer_token(token, KEY, NOW)["version"], out["note"]

    v, note = version(viewer_user_id=WRITER_B, key_fp=fp)
    assert v == 4 and note.startswith("排好版的页面(这个项目现在的规定; 本项目的规则可以在页面上停用、恢复): ")
    assert version(viewer_user_id=WRITER_B)[0] == 3
    assert version(viewer_user_id=WRITER_B, key_fp="")[0] == 3
    assert version(key_fp=fp)[0] == 2, "没有查看者就没有 v4"
    for off in ("0", "false", "No", "OFF", " off "):
        v, note = version(viewer_user_id=WRITER_B, key_fp=fp, env={**env, "DESKCORE_RULES_PAGE_EDIT": off})
        assert v == 3 and note.startswith("排好版的页面(这个项目现在的规定, 只读"), off
    for on in ("1", "true", "yes", "", "anything"):
        assert version(viewer_user_id=WRITER_B, key_fp=fp, env={**env, "DESKCORE_RULES_PAGE_EDIT": on})[0] == 4, on
    monkeypatch.setattr(identity, "key_fp_keyed", lambda: False)
    assert version(viewer_user_id=WRITER_B, key_fp=fp)[0] == 3, "指纹没有服务端秘密(谁都算得出来)时不发 v4"


def test_the_v4_note_is_still_stripped_by_the_page_link_regex():
    url = f"{BASE}/v/{viewpage.make_rules_edit_token(PROJ, WRITER_B, _fp(KEY_B), EXP, KEY)}"
    note = viewpage.RULES_EDIT_NOTE.format(url=url)
    assert tvlink._VIEW_NOTE_RE.fullmatch(note) and tvlink._VIEW_NOTE_RE.fullmatch(note + "\n")
    body = "正文第一段\n" + note + "\n正文第二段"
    assert tvlink.strip_view_note(body) == "正文第一段\n正文第二段"


def test_my_rules_hands_out_v4_only_with_the_callers_fingerprint(db, http):
    out = core.my_rules(db, PROJ, user_id=WRITER_B, team_id=TEAM, team_rule_admin=False, key_fp=_fp(KEY_B))
    token = out["page"]["url"].rsplit("/", 1)[1]
    assert viewpage.open_rules_viewer_token(token, KEY, time.time())["version"] == 4
    assert out["page"]["note"] == viewpage.RULES_EDIT_NOTE.format(url=out["page"]["url"])
    assert "停用 90 天" in out["page_next_step"] and "不用再在对话里改一遍" in out["page_next_step"]
    r = http.get(out["page"]["url"][len(BASE):])
    assert r.status_code == 200 and set(_forms(r.text)) == {R_B, R_B_MUTED, R_B_DIR}
    plain = core.my_rules(db, PROJ, user_id=WRITER_B, team_id=TEAM, team_rule_admin=False)
    assert viewpage.open_rules_viewer_token(plain["page"]["url"].rsplit("/", 1)[1], KEY, time.time())["version"] == 3


def test_the_tool_passes_the_injected_fingerprint_through(monkeypatch):
    import deskcore.app as A
    assert "_caller_key_fp" in A._INJECTED_PARAMS
    params = inspect.signature(tools.my_rules).parameters
    assert params["_caller_key_fp"].default is None
    seen = {}
    monkeypatch.setattr(core, "sb", lambda: "sb")
    monkeypatch.setattr(core, "my_rules", lambda client, pid, **kw: seen.update(kw) or {"rules": []})
    tools.my_rules(PROJ, _user_id=WRITER_B, _team_id=TEAM, _team_rule_admin=False, _caller_key_fp="0123456789abcdef")
    assert seen["key_fp"] == "0123456789abcdef"
    doc = tools.my_rules.__doc__
    assert "停用 90 天" in doc and "恢复" in doc and "撤销" not in doc


# ── 2. 钥匙记录 ──────────────────────────────────────────────────────────────────────────────────

def test_caller_for_key_fp_picks_the_right_key_among_several():
    b = identity.caller_for_key_fp(_fp(KEY_B))
    assert (b.user_id, b.name, b.team_id, b.team_rule_admin, b.key_fp) == (WRITER_B, NAME_B, TEAM, False, _fp(KEY_B))
    admin = identity.caller_for_key_fp(_fp(KEY_ADMIN))
    assert (admin.user_id, admin.team_rule_admin) == (ADMIN, True)
    assert identity.caller_for_key_fp(_fp(KEY_A)).user_id == WRITER_A
    # 同 resolve 拿到的那一个
    for raw in (KEY_A, KEY_B, KEY_ADMIN):
        via_key, via_fp = identity.resolve(raw), identity.caller_for_key_fp(_fp(raw))
        assert (via_key.user_id, via_key.name, via_key.team_id, via_key.team_rule_admin, via_key.key_fp) == \
               (via_fp.user_id, via_fp.name, via_fp.team_id, via_fp.team_rule_admin, via_fp.key_fp)


def test_unknown_or_malformed_fingerprints_and_a_broken_key_map_are_none(monkeypatch):
    assert identity.caller_for_key_fp(_fp("k-not-configured-0000")) is None
    assert identity.caller_for_key_fp(_fp(KEY_B).upper()) is None
    monkeypatch.setenv("DESKCORE_KEYS", "{不是 JSON")
    assert identity.caller_for_key_fp(_fp(KEY_B)) is None
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps({KEY_B: WRITER_B}))
    assert identity.caller_for_key_fp(_fp(KEY_B)) is None
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps({KEY_B: {"user_id": "", "name": "空的"}}, ensure_ascii=False))
    assert identity.caller_for_key_fp(_fp(KEY_B)) is None, "这一条写坏了当成没对上(resolve 那边照旧 401)"
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps({KEY_B: {"user_id": WRITER_B, "team_rule_admin": "yes"}}))
    assert identity.caller_for_key_fp(_fp(KEY_B)) is None


def test_single_key_mode_and_anonymous_mode(monkeypatch):
    monkeypatch.delenv("DESKCORE_KEYS")
    monkeypatch.setenv("DESKCORE_API_KEY", KEY_B)
    monkeypatch.setenv("DESKCORE_DEFAULT_USER_ID", WRITER_B)
    monkeypatch.setenv("DESKCORE_DEFAULT_TEAM_ID", TEAM)
    got = identity.caller_for_key_fp(_fp(KEY_B))
    assert (got.user_id, got.team_id, got.key_fp) == (WRITER_B, TEAM, _fp(KEY_B))
    assert identity.caller_for_key_fp(_fp(KEY_A)) is None
    monkeypatch.delenv("DESKCORE_DEFAULT_USER_ID")
    assert identity.caller_for_key_fp(_fp(KEY_B)) is None
    monkeypatch.delenv("DESKCORE_API_KEY")
    monkeypatch.setenv("DESKCORE_ALLOW_ANONYMOUS", "1")
    assert identity.caller_for_key_fp(_fp(KEY_B)) is None, "匿名开发模式没有哪把钥匙对得上"


def test_key_fp_keyed_needs_one_of_the_two_server_secrets(monkeypatch):
    import config
    assert identity.key_fp_keyed() is True
    monkeypatch.setattr(config, "SUPABASE_SERVICE_ROLE_KEY", "")
    assert identity.key_fp_keyed() is True, "DESKCORE_VIEW_SECRET 还在"
    monkeypatch.delenv("DESKCORE_VIEW_SECRET")
    assert identity.key_fp_keyed() is False
    assert core.rules_page_edit_live() is False
    monkeypatch.setenv("DESKCORE_VIEW_SECRET", "   ")
    assert identity.key_fp_keyed() is False


# ── 3. GET v4 ────────────────────────────────────────────────────────────────────────────────────

def test_a_writer_gets_buttons_only_on_their_own_rules_of_this_project(http, db):
    r = http.get(f"/v/{_v4()}")
    assert r.status_code == 200
    forms = _forms(r.text)
    assert set(forms) == {R_B, R_B_MUTED, R_B_DIR}, "团队规则只读; 所有项目通用的、试用的没有按钮"
    assert forms[R_B] == {"op": "mute", "memory_id": R_B, "seen_status": "confirmed", "seen_muted_until": "",
                          "button": "停用 90 天"}
    assert forms[R_B_MUTED] == {"op": "unmute", "memory_id": R_B_MUTED, "seen_status": "confirmed",
                                "seen_muted_until": FAR, "button": "恢复"}
    assert forms[R_B_DIR]["op"] == "mute"
    words = r.text
    assert "写手甲的私密个人规则" not in words and "别的项目的规则" not in words
    assert viewpage.TEAM_RULE_READONLY_NOTE in words and viewpage.GLOBAL_RULE_NOTE in words
    for s in viewpage.EDIT_SUB + (viewpage.EDIT_FOOT, viewpage.EDIT_UNMUTE_HINT, viewpage.EDIT_ALSO_CHAT):
        assert s in words, s
    assert "只能看, 不能在这里改" not in words
    until = datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=8))) + timedelta(days=90)
    assert viewpage.EDIT_MUTE_HINT.format(month=until.month, day=until.day) in words or \
        viewpage.EDIT_MUTE_HINT.format(month=(until - timedelta(days=1)).month, day=(until - timedelta(days=1)).day) in words


def test_a_team_rule_admin_gets_buttons_on_team_rules_from_the_live_record(http, db, monkeypatch):
    r = http.get(f"/v/{_v4(ADMIN, KEY_ADMIN)}")
    forms = _forms(r.text)
    assert set(forms) == {R_TEAM, R_TEAM_MUTED}
    assert forms[R_TEAM]["op"] == "mute" and forms[R_TEAM_MUTED]["op"] == "unmute"
    assert "写手乙的个人规则" not in r.text
    # 同一把钥匙在现在的 DESKCORE_KEYS 里不再是管理员: 同一个链接, 团队规则的按钮没了
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps(_keys(**{KEY_ADMIN: {"user_id": ADMIN, "name": NAME_ADMIN,
                                                                        "team_id": TEAM, "team_rule_admin": False}}),
                                                   ensure_ascii=False))
    assert _forms(http.get(f"/v/{_v4(ADMIN, KEY_ADMIN)}").text) == {}
    # 反过来: 写手乙的钥匙现在是管理员了 → 团队规则也有按钮(令牌里没有管理员标记, 只看现在的记录)
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps(_keys(**{KEY_B: {"user_id": WRITER_B, "name": NAME_B,
                                                                    "team_id": TEAM, "team_rule_admin": True}}),
                                                   ensure_ascii=False))
    assert set(_forms(http.get(f"/v/{_v4()}").text)) == {R_TEAM, R_TEAM_MUTED, R_B, R_B_MUTED, R_B_DIR}


def test_only_v4_pages_allow_posting_back_and_the_markup_stays_inert(http, db):
    r4 = http.get(f"/v/{_v4()}")
    csp4 = r4.headers["content-security-policy"]
    assert "form-action 'self'" in csp4 and "form-action 'none'" not in csp4
    no_nonce = re.compile(r"'nonce-[^']+'")
    for token in (_v3(), _v2()):
        r = http.get(f"/v/{token}")
        csp = r.headers["content-security-policy"]
        assert r.status_code == 200 and "form-action 'none'" in csp and "'self'" not in csp
        assert "<form" not in r.text and "<button" not in r.text
        # 两者只差 form-action 那一处
        assert no_nonce.sub("N", csp) == no_nonce.sub("N", csp4).replace("form-action 'self'", "form-action 'none'")
    doc = _Doc(r4.text)
    assert not doc.named("script") and not doc.named("a") and not doc.named("img")
    forms = doc.named("form")
    assert forms and all(set(f) == {"method", "class"} and f["method"] == "post" for f in forms)
    assert "action=" not in r4.text and "formaction" not in r4.text.lower()
    assert not [k for _tag, attrs in doc.tags for k in attrs if k.startswith("on")]
    assert all(a.get("type") in ("hidden",) for a in doc.named("input"))
    for h in ("cache-control", "referrer-policy", "x-robots-tag"):
        assert r4.headers[h] == http.get(f"/v/{_v3()}").headers[h]


EVIL = ['<script>alert(1)</script>', '"><img src=x onerror=alert(2)>', "</form><a href=//x>y</a>", "' onfocus='z"]


def test_hidden_values_and_rule_text_are_escaped():
    page = {"project": EVIL[0], "expires_at": EXP, "rules": [
        {"content": EVIL[1], "state": "生效中", "severity": "soft", "scope": "project", "layer": "personal",
         "direction": "通用", "created_at": "2026-11-01T03:00:00+00:00", "muted_until": None, "said": EVIL[2], "copy": "x",
         "use": None, "edit": {"op": "mute", "memory_id": EVIL[0], "status": EVIL[1], "muted_until": EVIL[3]}},
        {"content": "停着的", "state": "已停用", "severity": "hard", "scope": "project", "layer": "personal",
         "direction": "通用", "created_at": None, "muted_until": FAR, "said": None, "copy": "",
         "use": None, "edit": {"op": EVIL[2], "memory_id": EVIL[2], "status": EVIL[3], "muted_until": EVIL[1]}},
    ], "tags": {}, "comments": [], "baseline": {}, "use": {}, "edit": {"result": "muted", "mute_until": EVIL[1]}}
    out = viewpage.render_rules(page, "n0nce")
    for e in EVIL:
        assert e not in out, e
    doc = _Doc(out)
    assert not doc.named("script") and not doc.named("a") and not doc.named("img")
    values = [a["value"] for a in doc.named("input")]
    assert EVIL[0] in values and EVIL[1] in values and EVIL[3] in values, "转义之后原样交回来"
    assert [a["value"] for a in doc.named("input") if a["name"] == "op"] == ["mute", "mute"], "op 只有两种"
    assert viewpage.EDIT_RESULTS["muted"] in out


def test_the_result_banner_shows_only_known_codes_and_only_on_v4(http, db):
    for code, msg in viewpage.EDIT_RESULTS.items():
        r = http.get(f"/v/{_v4()}?r={code}")
        assert r.status_code == 200 and f'<p class="result" role="status">{msg}</p>' in r.text, code
    for junk in ("undone", "unknown", "<script>", "muted" * 40, ""):
        r = http.get(f"/v/{_v4()}", params={"r": junk})
        assert r.status_code == 200 and 'class="result"' not in r.text, junk
    plain = http.get(f"/v/{_v3()}")
    with_r = http.get(f"/v/{_v3()}", params={"r": "muted" * 40})
    assert with_r.status_code == 200 and 'class="result"' not in with_r.text
    strip = re.compile(r"nonce-[^']+|nonce=\"[^\"]+\"")
    assert strip.sub("", with_r.text) == strip.sub("", plain.text), "v3 的页面不看 r"


def test_get_only_reads_and_never_reads_the_edit_log(http, db):
    for token in (_v4(), _v4(ADMIN, KEY_ADMIN), f"{_v4()}?r=muted"):
        assert http.get(f"/v/{token}").status_code == 200
    assert db.calls and {c["op"] for c in db.calls} == {"select"}, "页面不写库"
    assert not [c for c in db.calls if c["table"] == "rule_edits"], "这一步 GET 不读改动记录"
    assert not _set_state_calls(db)


def test_a_revoked_or_reassigned_key_closes_the_link_before_the_database(http, db, monkeypatch):
    token = _v4()
    # 钥匙从 DESKCORE_KEYS 里拿掉了
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps(_keys(**{KEY_B: None}), ensure_ascii=False))
    for verb in ("get", "post"):
        r = getattr(http, verb)(f"/v/{token}", **({"data": {"op": "mute", "memory_id": R_B}} if verb == "post" else {}))
        assert r.status_code == 404 and "这个链接打不开了" in r.text, verb
    # 同一把钥匙现在是别人的
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps(_keys(**{KEY_B: {"user_id": WRITER_A, "name": NAME_B,
                                                                    "team_id": TEAM}}), ensure_ascii=False))
    assert http.get(f"/v/{token}").status_code == 404
    assert _post(http, token, op="mute", memory_id=R_B).status_code == 404
    assert not db.calls and not db.rpc_calls
    # 钥匙还是这个人的, 但换了团队: 读了项目行(要它的 owner 才知道)之后出错页, 规则一条不读、什么都不改
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps(_keys(**{KEY_B: {"user_id": WRITER_B, "name": NAME_B,
                                                                    "team_id": OUTSIDER}}), ensure_ascii=False))
    assert http.get(f"/v/{token}").status_code == 404
    assert _post(http, token, op="mute", memory_id=R_B, seen_status="confirmed").status_code == 404
    assert [c["table"] for c in db.calls] == ["projects", "projects"] and not db.rpc_calls


def test_with_the_switch_off_a_v4_link_is_read_only(http, db, monkeypatch):
    monkeypatch.setenv("DESKCORE_RULES_PAGE_EDIT", "off")
    r = http.get(f"/v/{_v4()}?r=muted")
    assert r.status_code == 200 and "form-action 'none'" in r.headers["content-security-policy"]
    assert "<form" not in r.text and 'class="result"' not in r.text and "只能看, 不能在这里改" in r.text
    p = _post(http, _v4(), op="mute", memory_id=R_B, seen_status="confirmed")
    assert p.status_code == 303 and p.headers["location"].endswith("?r=off")
    assert not _set_state_calls(db) and not [c for c in db.calls if c["table"] == "rule_edits"]


# ── 4. POST 的形状 ───────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE", "HEAD"])
def test_other_verbs_with_a_v4_token_still_need_a_key(http, db, method):
    assert http.request(method, f"/v/{_v4()}").status_code == 401
    assert not db.calls and not db.rpc_calls


def test_a_post_with_any_other_token_reads_no_body_and_touches_nothing(http, db, monkeypatch):
    import deskcore.app as A

    async def _boom(*_a, **_k):
        raise AssertionError("the body was read before the token was checked")
    monkeypatch.setattr(A, "_read_small_body", _boom)
    batch = viewpage.make_token([str(uuid.uuid4())], int(time.time()) + 3600, KEY)
    for token in (_v2(), _v3(), batch, _v4(key=OTHER_KEY), _v4(expires_in=-1), _v4()[:-1], "A" * 82):
        r = _post(http, token, op="mute", memory_id=R_B)
        assert r.status_code == 404 and "这个链接打不开了" in r.text, token
    monkeypatch.setenv("DESKCORE_VIEW_PAGE", "0")
    assert _post(http, _v4(), op="mute", memory_id=R_B).status_code == 404, "页面整个关着"
    assert not db.calls and not db.rpc_calls


def test_a_big_body_or_the_wrong_content_type_is_bad_without_the_database(http, db):
    token = _v4()
    big = "op=mute&memory_id=" + R_B + "&seen_status=confirmed&pad=" + "x" * 2100
    for kw in ({"content": big, "headers": {"content-type": "application/x-www-form-urlencoded"}},
               {"json": {"op": "mute", "memory_id": R_B}},
               {"content": f"op=mute&memory_id={R_B}", "headers": {"content-type": "text/plain"}},
               {"files": {"op": ("a", b"mute")}, "data": {"memory_id": R_B}},
               {"content": f"op=mute&memory_id={R_B}"}):
        r = http.post(f"/v/{token}", follow_redirects=False, **kw)
        assert r.status_code == 303 and r.headers["location"] == f"./{token}?r=bad", kw
    assert not db.calls and not db.rpc_calls


@pytest.mark.parametrize("form", [
    {"op": "undo", "memory_id": R_B}, {"op": "delete", "memory_id": R_B}, {"op": "", "memory_id": R_B},
    {"op": "MUTE", "memory_id": R_B}, {"memory_id": R_B}, {"op": "mute", "memory_id": "not-a-uuid"},
    {"op": "mute"}, {"op": "mute", "memory_id": R_B, "seen_status": "retired"},
    {"op": "mute", "memory_id": R_B, "seen_muted_until": "tomorrow"},
    {"op": "mute", "memory_id": R_B, "seen_muted_until": "1" * 41},
    {"op": "mute", "memory_id": R_B, **{f"f{i}": "x" for i in range(10)}},
])
def test_unknown_ops_and_malformed_fields_are_bad(http, db, form):
    token = _v4()
    r = _post(http, token, **form)
    assert r.status_code == 303 and r.headers["location"] == f"./{token}?r=bad"
    assert not _set_state_calls(db) and not db.calls


def test_the_redirect_is_same_origin_and_not_cached(http, db):
    token = _v4()
    r = _post(http, token, op="mute", memory_id=R_B, seen_status="confirmed", seen_muted_until="")
    assert r.status_code == 303 and r.headers["location"] == f"./{token}?r=muted"
    assert r.headers["cache-control"] == "private, no-store" and r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["x-robots-tag"] == "noindex, nofollow" and not r.content
    follow = http.get(urljoin(f"http://testserver/v/{token}", r.headers["location"]))
    assert viewpage.EDIT_RESULTS["muted"] in follow.text
    assert _forms(follow.text)[R_B]["op"] == "unmute", "停好了, 这条下面换成「恢复」"


def test_the_redirect_keeps_a_public_path_prefix(http, db):
    """服务挂在路径前缀下(DESKCORE_PUBLIC_URL=https://…/desk)时, 303 还回到这一页, 不跳出前缀(Codex on aw#206)。"""
    token = _v4()
    loc = _post(http, token, op="mute", memory_id=R_B, seen_status="confirmed", seen_muted_until="").headers["location"]
    for page in (f"https://example.com/desk/v/{token}", f"https://example.com/v/{token}",
                 f"https://example.com/a/b/v/{token}"):
        target = urlsplit(urljoin(page, loc))
        assert (target.scheme, target.netloc) == ("https", "example.com")
        assert target.path == urlsplit(page).path and target.query == "r=muted", (page, loc)


def test_injected_identity_fields_in_the_form_are_ignored(http, db):
    r = _post(http, _v4(), op="mute", memory_id=R_B, seen_status="confirmed", seen_muted_until="",
              by_name="冒名的人", by_key="ffffffffffffffff", via="chat", user_id=WRITER_A, team_id=OUTSIDER)
    assert r.headers["location"].endswith("?r=muted")
    (args,) = _set_state_calls(db)
    assert (args["_by_name"], args["_by_key"], args["_via"], args["_user_id"], args["_team_id"]) == \
           (NAME_B, _fp(KEY_B), "page", WRITER_B, TEAM)
    assert args["_team_rule_admin"] is False


# ── 5. 调函数的参数 ──────────────────────────────────────────────────────────────────────────────

def test_mute_sends_exactly_the_10_named_args(http, db):
    before = datetime.now(timezone.utc)
    _post(http, _v4(), op="mute", memory_id=R_B, seen_status="confirmed", seen_muted_until="")
    (args,) = _set_state_calls(db)
    assert list(args) == list(store.RULE_SET_STATE_ARGS) and len(args) == 10
    assert args["_memory_id"] == R_B and args["_project_id"] == PROJ and args["_user_id"] == WRITER_B
    assert args["_via"] == "page" and args["_expect"] == {"status": "confirmed", "muted_until": None}
    assert set(args["_fields"]) == {"muted_until"}, "页面只改 muted_until, status 只在 _expect 里"
    until = datetime.fromisoformat(args["_fields"]["muted_until"])
    assert timedelta(days=90) <= until - before <= timedelta(days=90, minutes=1)
    assert (args["_by_name"], args["_by_key"], args["_team_id"], args["_team_rule_admin"]) == \
           (NAME_B, _fp(KEY_B), TEAM, False)
    row = next(r for r in db.rows["memories"] if r["id"] == R_B)
    assert row["muted_until"] == args["_fields"]["muted_until"]


def test_unmute_clears_muted_until_and_sends_the_raw_values_the_page_showed(http, db):
    r = http.get(f"/v/{_v4()}")
    shown = _forms(r.text)[R_B_MUTED]
    _post(http, _v4(), **{k: v for k, v in shown.items() if k != "button"})
    (args,) = _set_state_calls(db)
    assert args["_fields"] == {"muted_until": None}
    assert args["_expect"] == {"status": "confirmed", "muted_until": FAR}


def test_the_admin_flag_and_name_come_from_the_live_record_not_the_token(http, db, monkeypatch):
    token = _v4(ADMIN, KEY_ADMIN)
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps(_keys(**{KEY_ADMIN: {"user_id": ADMIN, "team_id": TEAM,
                                                                        "team_rule_admin": True}}), ensure_ascii=False))
    _post(http, token, op="mute", memory_id=R_TEAM, seen_status="confirmed")
    (args,) = _set_state_calls(db)
    assert args["_by_name"] == f"user {ADMIN[:8]}", "记录里没有名字: 退回 user + id 前 8 位"
    assert args["_team_rule_admin"] is True and args["_by_key"] == _fp(KEY_ADMIN)


def test_a_writer_cannot_edit_another_writers_rule_by_posting_its_id(http, db):
    """页面上没有按钮, 硬发过来: 库里那一关拒(42501 → forbidden), 页面照实说。"""
    def guarded(args):
        row = next(r for r in db.rows["memories"] if r["id"] == args["_memory_id"])
        if row["layer"] == "personal" and row["user_id"] != args["_user_id"]:
            raise _PgError("42501", "personal rule of another identity")
        if row["layer"] == "team" and not args["_team_rule_admin"]:
            raise _PgError("42501", "team rule requires team_rule_admin")
        return _fake_set_state(db)(args)
    db.rpc_impl["deskcore_rule_set_state"] = guarded
    for rid in (R_A, R_TEAM):
        r = _post(http, _v4(), op="mute", memory_id=rid, seen_status="confirmed")
        assert r.headers["location"].endswith("?r=forbidden"), rid
    assert all(r["muted_until"] in (None, FAR) for r in db.rows["memories"])


# ── 6. 报错 → 结果代号 ───────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("code,hint,want", [
    ("PT404", None, "not_found"), ("PT409", "stale_read", "stale_read"), ("PT409", "changed_again", "busy"),
    ("PT409", None, "busy"), ("42501", None, "forbidden"), ("22023", None, "bad"), ("0A000", None, "bad"),
    ("55P03", None, "busy"), ("57014", None, "busy"), ("40P01", None, "busy"),
    ("PGRST202", None, "off"), ("PGRST205", None, "off"), ("42883", None, "off"), ("42P01", None, "off"),
])
def test_each_error_code_maps_to_one_result(db, code, hint, want):
    def boom(args):
        raise _PgError(code, "函数 does not exist 合成的原文" if code == "42P01" else "合成的报错原文", hint=hint)
    db.rpc_impl["deskcore_rule_set_state"] = boom
    got = core.rules_page_edit(db, PROJ, viewer_user_id=WRITER_B, editor=_editor(), op="mute", memory_id=R_B,
                               seen={"status": "confirmed", "muted_until": ""})
    assert got == want


def test_every_result_code_is_a_message_and_only_these(db):
    assert set(viewpage.EDIT_RESULTS) == {"muted", "unmuted", "noop", "stale_read", "not_found", "forbidden", "bad",
                                          "rate", "busy", "off"}
    assert viewpage.EDIT_RESULTS["muted"] == ("停好了。到期之前写稿、写评论都不带这条; 点错了或想提前用, "
                                              "点这条下面的「恢复」。")
    assert viewpage.EDIT_RESULTS["unmuted"] == "恢复好了, 下一批起照常用。点错了再点一次「停用 90 天」。"


def test_a_missing_function_is_off_and_a_noop_is_noop(http, db):
    del db.rpc_impl["deskcore_rule_set_state"]            # 没跑 027: PostgREST 找不到函数(PGRST202)
    assert _post(http, _v4(), op="mute", memory_id=R_B, seen_status="confirmed").headers["location"].endswith("?r=off")
    db.rpc_impl["deskcore_rule_set_state"] = _fake_set_state(db)
    r = _post(http, _v4(), op="unmute", memory_id=R_B, seen_status="confirmed", seen_muted_until="")
    assert r.headers["location"].endswith("?r=noop"), "本来就没停着: edit_id 为 NULL"
    db.rows.pop("rule_edits")
    db.rpc_impl["deskcore_rule_set_state"] = lambda a: [{"before": {}, "after": {}}]
    assert core.rules_page_edit(db, PROJ, viewer_user_id=WRITER_B, editor=_editor(), op="mute", memory_id=R_B,
                                seen={}) == "noop", "返回里没有 edit_id 也是 noop"


def test_a_stale_page_is_told_so(http, db):
    token = _v4()
    shown = _forms(http.get(f"/v/{token}").text)[R_B]
    next(r for r in db.rows["memories"] if r["id"] == R_B)["muted_until"] = FAR      # 同事刚在对话里停了它
    r = _post(http, token, **{k: v for k, v in shown.items() if k != "button"})
    assert r.headers["location"].endswith("?r=stale_read")


@pytest.mark.parametrize("bad_return", [[], None, ["not a dict"], [{"edit_id": "7"}], [{"edit_id": True}],
                                        [{"edit_id": 7, "after": "x"}]])
def test_an_unexpected_return_shape_is_busy(db, bad_return):
    db.rpc_impl["deskcore_rule_set_state"] = lambda a: bad_return
    assert core.rules_page_edit(db, PROJ, viewer_user_id=WRITER_B, editor=_editor(), op="mute", memory_id=R_B,
                                seen={}) == "busy"


def test_a_generic_exception_is_busy_and_its_text_stays_out_of_the_log(http, db, caplog):
    secret_text = "合成的驱动报错 带着整行 写手乙的个人规则"

    def boom(args):
        raise RuntimeError(secret_text)
    db.rpc_impl["deskcore_rule_set_state"] = boom
    with caplog.at_level(logging.DEBUG):
        r = _post(http, _v4(), op="mute", memory_id=R_B, seen_status="confirmed")
    assert r.headers["location"].endswith("?r=busy")
    logged = "\n".join(rec.getMessage() for rec in caplog.records)
    assert secret_text not in logged and "写手乙的个人规则" not in logged
    assert f"rules page edit: project={PROJ[:8]} op=mute result=busy (RuntimeError)" in logged
    # 路由那一层出错(读项目行就挂了): 同样 busy, 日志只有类型名
    caplog.clear()
    import deskcore.app as A
    with caplog.at_level(logging.DEBUG):
        orig = store.project_row
        try:
            store.project_row = lambda *a, **k: (_ for _ in ()).throw(RuntimeError(secret_text))
            r = _post(http, _v4(), op="mute", memory_id=R_B, seen_status="confirmed")
        finally:
            store.project_row = orig
    assert r.headers["location"].endswith("?r=busy")
    logged = "\n".join(rec.getMessage() for rec in caplog.records)
    assert secret_text not in logged and "view page edit: failed: RuntimeError" in logged
    assert A  # noqa: B018


def test_a_slow_database_is_busy_not_an_error(http, db, monkeypatch):
    import deskcore.app as A
    monkeypatch.setattr(A, "_VIEW_TIMEOUT", 0.2)

    def slow(args):
        time.sleep(0.6)
        return [{"edit_id": 1, "before": {}, "after": {"status": "confirmed"}}]
    db.rpc_impl["deskcore_rule_set_state"] = slow
    r = _post(http, _v4(), op="mute", memory_id=R_B, seen_status="confirmed")
    assert r.status_code == 303 and r.headers["location"].endswith("?r=busy")
    time.sleep(0.6)


# ── 7. 每把钥匙每小时 30 次 ──────────────────────────────────────────────────────────────────────

def _edits(n: int, *, by_key: str, minutes_ago: int) -> list[dict]:
    at = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    return [{"id": 1000 + k, "project_id": PROJ, "memory_id": R_B, "via": "page", "by_name": "x", "by_key": by_key,
             "created_at": at} for k in range(n)]


def test_thirty_edits_in_the_last_hour_stop_the_next_one(http, db):
    db.rows["rule_edits"] = _edits(30, by_key=_fp(KEY_B), minutes_ago=10)
    r = _post(http, _v4(), op="mute", memory_id=R_B, seen_status="confirmed")
    assert r.headers["location"].endswith("?r=rate") and not _set_state_calls(db)
    reads = [c for c in db.calls if c["table"] == "rule_edits"]
    assert len(reads) == 1 and reads[0]["cols"] == "id", "只数编号, 不读 before / after(里面是规则原文)"


def test_twenty_nine_and_other_keys_and_old_rows_do_not_stop_it(http, db):
    db.rows["rule_edits"] = (_edits(29, by_key=_fp(KEY_B), minutes_ago=10)
                             + _edits(40, by_key=_fp(KEY_ADMIN), minutes_ago=5)
                             + _edits(40, by_key=_fp(KEY_B), minutes_ago=61))
    r = _post(http, _v4(), op="mute", memory_id=R_B, seen_status="confirmed")
    assert r.headers["location"].endswith("?r=muted") and len(_set_state_calls(db)) == 1
    # 这一次记了一行(假件里的函数记的), 现在正好 30: 再点就停
    r = _post(http, _v4(), op="unmute", memory_id=R_B, seen_status="confirmed",
              seen_muted_until=next(x for x in db.rows["memories"] if x["id"] == R_B)["muted_until"])
    assert r.headers["location"].endswith("?r=rate") and len(_set_state_calls(db)) == 1


def test_the_rate_window_and_cap_are_the_documented_ones():
    assert (core.RULES_PAGE_EDIT_RATE, core.RULES_PAGE_EDIT_WINDOW_SEC, core.RULE_MUTE_DEFAULT_DAYS) == (30, 3600, 90)
    assert "30 次" in viewpage.EDIT_RESULTS["rate"]


# ── 9. 恢复之后补编 ──────────────────────────────────────────────────────────────────────────────

def test_unmute_kicks_a_compile_like_chat_does_with_the_service_client(db, env, monkeypatch):
    kicks = env
    service = object()
    monkeypatch.setattr(core, "sb", lambda: service)
    got = core.rules_page_edit(db, PROJ, viewer_user_id=WRITER_B, editor=_editor(), op="unmute", memory_id=R_B_MUTED,
                               seen={"status": "confirmed", "muted_until": FAR})
    assert got == "unmuted"
    ((a, k),) = kicks
    assert a == (service, PROJ) and a[0] is not db, "用 sb(), 不用页面那个带超时的 client"
    assert k == {"reason": "rules_page", "bypass_cooldown": True, "user_id": WRITER_B, "team_id": TEAM}
    kicks.clear()
    assert core.rules_page_edit(db, PROJ, viewer_user_id=WRITER_B, editor=_editor(), op="mute", memory_id=R_B,
                                seen={"status": "confirmed"}) == "muted"
    assert core.rules_page_edit(db, PROJ, viewer_user_id=WRITER_B, editor=_editor(), op="unmute", memory_id=R_B_DIR,
                                seen={"status": "confirmed"}) == "noop"
    assert not kicks, "停用、没改成的都不补编"


def test_a_failing_compile_kick_does_not_change_the_result(db, monkeypatch, caplog):
    monkeypatch.setattr(core, "sb", lambda: object())

    def boom(*_a, **_k):
        raise RuntimeError("合成的补编报错原文")
    monkeypatch.setattr(core, "_kick_rule_compile", boom)
    with caplog.at_level(logging.DEBUG):
        got = core.rules_page_edit(db, PROJ, viewer_user_id=WRITER_B, editor=_editor(), op="unmute",
                                   memory_id=R_B_MUTED, seen={"status": "confirmed", "muted_until": FAR})
    assert got == "unmuted"
    assert "合成的补编报错原文" not in "\n".join(r.getMessage() for r in caplog.records)


def test_chat_set_rule_state_kicks_a_compile_on_unmute_too():
    """页面照着对话做(A.8): 对话里的 set_rule_state 恢复之后也补编, 理由同。"""
    src = inspect.getsource(core.set_rule_state)
    assert '_kick_rule_compile(client, compile_project, reason="set_rule_state", bypass_cooldown=True' in src
    assert '"unmute"' in src


# ── 10. 写手看得到的字 ───────────────────────────────────────────────────────────────────────────

def test_every_new_writer_facing_string_passes_the_forbidden_list():
    page = (list(viewpage.EDIT_RESULTS.values()) + list(viewpage.EDIT_SUB)
            + [viewpage.EDIT_MUTE_LABEL, viewpage.EDIT_UNMUTE_LABEL, viewpage.EDIT_MUTE_HINT, viewpage.EDIT_UNMUTE_HINT,
               viewpage.EDIT_ALSO_CHAT, viewpage.EDIT_FOOT, viewpage.RULES_EDIT_NOTE, core.RULES_PAGE_NEXT_STEP,
               core.RULE_EDITS_IMPACT])
    for t in page + [tools.my_rules.__doc__]:
        bad = [f for f in FORBIDDEN if f in t]
        assert not bad, (t[:30], bad)
    for t in page:                          # 页面上的新字: 不带性别的说法, 不露库里的名字
        assert not re.search(r"(?<!其)[他她]", t), t
        assert not [f for f in ("SQL", "RPC", "rule_edits", "PT409", "DESKCORE_") if f in t], t


def test_the_whole_v4_page_passes_the_forbidden_list(http, db):
    for code in viewpage.EDIT_RESULTS:
        r = http.get(f"/v/{_v4()}?r={code}")
        words = "\n".join(text for tag, text in _Doc(r.text).text if tag not in ("style", "script", "title"))
        assert not [f for f in FORBIDDEN if f in words], code


# ── 11. 日志 ─────────────────────────────────────────────────────────────────────────────────────

def test_no_log_line_carries_the_token_full_ids_or_names(http, db, caplog, monkeypatch):
    token, admin_token = _v4(), _v4(ADMIN, KEY_ADMIN)
    with caplog.at_level(logging.DEBUG):
        http.get(f"/v/{token}")
        _post(http, token, op="mute", memory_id=R_B, seen_status="confirmed")
        _post(http, token, op="mute", memory_id=R_B, seen_status="confirmed")          # stale
        _post(http, admin_token, op="unmute", memory_id=R_TEAM_MUTED, seen_status="confirmed", seen_muted_until=FAR)
        _post(http, token, op="undo", memory_id=R_B)
        monkeypatch.setenv("DESKCORE_KEYS", json.dumps(_keys(**{KEY_B: None}), ensure_ascii=False))
        _post(http, token, op="mute", memory_id=R_B)
        http.get(f"/v/{token}")
    logged = "\n".join(rec.getMessage() for rec in caplog.records if rec.name != "httpx")
    for secret in (token, token[:20], admin_token, PROJ, R_B, R_TEAM_MUTED, WRITER_B, ADMIN, TEAM, NAME_B, NAME_ADMIN,
                   _fp(KEY_B), _fp(KEY_ADMIN), KEY_B, SECRET, "写手乙的个人规则"):
        assert secret not in logged, secret
    assert f"rules page edit: project={PROJ[:8]} op=mute result=muted" in logged
    assert f"rules page edit: project={PROJ[:8]} op=mute result=stale_read (_PgError code=PT409)" in logged
    assert "key behind the link no longer matches" in logged


# ── 12. 和 027 的函数对得上 ──────────────────────────────────────────────────────────────────────

def test_the_args_match_the_027_function_parameters(http, db):
    sql = (Path(__file__).resolve().parent.parent / "migrations" / "027_writer_layers.sql").read_text(encoding="utf-8")
    m = re.search(r"CREATE OR REPLACE FUNCTION autowriter\.deskcore_rule_set_state\((.*?)\)\s*RETURNS TABLE\((.*?)\)",
                  sql, re.S)
    assert m, "027 里找不到 deskcore_rule_set_state"
    params = [ln.strip().split()[0] for ln in m.group(1).split(",") if ln.strip()]
    assert params == list(store.RULE_SET_STATE_ARGS)
    assert [c.strip().split()[0] for c in m.group(2).split(",")] == ["edit_id", "before", "after"]
    _post(http, _v4(), op="mute", memory_id=R_B, seen_status="confirmed")
    (args,) = _set_state_calls(db)
    assert list(args) == params


def test_store_refuses_other_arg_sets_and_returns_no_rule_text():
    c = FakeClient(rpc_impl={"deskcore_rule_set_state": lambda a: [
        {"edit_id": 3, "before": {"content": "规则原文", "status": "confirmed"},
         "after": {"content": "规则原文", "status": "confirmed", "muted_until": FAR}}]})
    args = {k: None for k in store.RULE_SET_STATE_ARGS}
    got = store.rule_set_state(c, args)
    assert got == {"edit_id": 3, "after": {"status": "confirmed", "muted_until": FAR}}
    assert "规则原文" not in json.dumps(got, ensure_ascii=False)
    for broken in ({**args, "_extra": 1}, {k: v for k, v in args.items() if k != "_by_key"}):
        with pytest.raises(ValueError):
            store.rule_set_state(c, broken)
