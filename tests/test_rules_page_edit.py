"""规定页上直接停用 / 恢复(2026-12-10, W-73 / W-76 PR 2 第一步, docs/deskcore.md §3.50), 和「最近改过的」清单、撤销
(2026-12-11, 第二步, §3.51; 第 13 节起)。

钉住:
  1. v4 令牌: 来回一致; 被改、过期、钥匙不对是 None; 和 v3 / v2 / 按批的互相打不开; 指纹只认 16 位小写十六进制;
     mint_rules 只在有指纹、指纹带服务端秘密、开关开着时发 v4; 回包那一句照样被认页面链接的正则整行拿掉;
  2. 钥匙记录: caller_for_key_fp 在几把钥匙里找对那一把; 指纹不对、钥匙表配坏了是 None; 单钥匙模式也行;
     两个秘密都没有时 key_fp_keyed 是 False;
  3. GET v4: 按钮只在自己的个人规则上, 团队规则只给团队规则管理员, 所有项目通用的和试用的一律没有; 停用 / 恢复按状态;
     只有 v4 的 CSP 是 form-action 'self'; 没有脚本、链接、图片, 表单不带 action; 隐藏的值都转义; 只读库;
     钥匙删了、换了人 → 出错页, 一次库都不碰(换了团队: 读一次项目行之后出错页, 规则一条不读);
  4. POST 的形状: 别的动词照旧要钥匙; v2 / v3 / 按批的令牌是出错页(不读请求体、不碰库); 请求体太大、类型不对、
     op 不认识、id 不是 UUID(撤销没有 edit_id)→ r=bad 不碰库; 表单里夹带的名字、钥匙、via、user、团队一律不看;
  5. 调函数的参数: 正好 10 个具名参数; 停用 90 天 / 恢复是清掉 muted_until; _expect 是页面上看到的原样; 名字、by_key、
     团队、是不是管理员都从现在的钥匙记录拿;
  6. 报错 → 结果代号(只看错误码和 HINT; 12-11 起 PT409 的五种 HINT 各有一句); 别的异常是 busy, 日志里没有报错原文;
  7. 每把钥匙每小时 30 次: 别的钥匙的、一小时以前的不算;
  9. 恢复之后同对话那样在后台补编(用 core.sb()), 补编出错不影响结果;
 10. 写手看得到的新字都过 FORBIDDEN; 11. 日志里没有令牌、完整 id、名字; 12. 参数名和 027 的函数对得上。
13～22(12-11): 「最近改过的」读法(只取 JSON 路径上的几样)、清单(新的在前、最多 20、只列这一页上的规则、每种改动的说法)、
撤销按钮的六个条件、读挂了照出页面、v2 / v3 / 开关关着不读、POST undo 的参数和形状、HINT → 代号、限额、撤销之后补编、
doctor 的 8 参探测、页面上那一块(只在 v4、转义、表单只有 op 和 edit_id)。
所有文本都是合成的, 钥匙是测试里现编的。
"""
from __future__ import annotations

import base64
import inspect
import json
import logging
import re
import threading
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
R_SHARED = _rid(41)                              # 写手甲分享给同事的(要用的测试自己放进库)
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
        after = {k: v for k, v in row.items() if k != "embedding"}
        edits = client.rows.setdefault("rule_edits", [])
        new_id = max((e["id"] for e in edits), default=0) + 1
        edits.append({"id": new_id, "project_id": row["project_id"], "memory_id": row["id"], "target": "rule",
                      "action": "state", "before": before, "after": after, "via": args["_via"],
                      "by_name": args["_by_name"], "by_key": args["_by_key"], "undoes": None,
                      "created_at": datetime.now(timezone.utc).isoformat()})
        return [{"edit_id": new_id, "before": before, "after": after}]
    return impl


_STATE_FIELDS = ("status", "muted_until", "severity", "applicability")


def _fake_undo(client: FakeClient):
    """027 的 deskcore_rule_undo 在假件上的样子(只做这几条用例用得到的, 次序同真函数): via → 找那一次(不是这个项目的当
    没有)→ 只撤档位改动 → 归属 → 撤过了 / 之后又改过 / 留痕之外改过 → 改回那次改了的字段 + 记一行(undoes 指着它)。"""
    def impl(args):
        if args.get("_via") not in ("page", "chat"):
            raise _PgError("22023", "via must be page or chat")
        edits = client.rows.setdefault("rule_edits", [])
        ed = next((e for e in edits if e["id"] == args["_edit_id"]), None)
        if ed is None or (ed.get("project_id") is not None and ed["project_id"] != args["_project_id"]):
            raise _PgError("PT404", "edit not found")
        if ed.get("target") != "rule" or ed.get("action") != "state":
            raise _PgError("0A000", "undo of this edit is not supported yet")
        row = next((r for r in client.rows["memories"] if r["id"] == ed["memory_id"]), None)
        if row is None:
            raise _PgError("PT404", "rule not found")
        if row["layer"] == "personal" and row["user_id"] != args["_user_id"]:
            raise _PgError("42501", "personal rule of another identity")
        if row["layer"] == "team" and not args["_team_rule_admin"]:
            raise _PgError("42501", "team rule requires team_rule_admin")
        if any(e.get("undoes") == ed["id"] for e in edits):
            raise _PgError("PT409", "edit already undone", hint="already_undone")
        if any(e.get("memory_id") == ed["memory_id"] and e["id"] > ed["id"] for e in edits):
            raise _PgError("PT409", "rule changed again after this edit", hint="changed_again")
        if any(row.get(k) != ed["after"].get(k) for k in _STATE_FIELDS):
            raise _PgError("PT409", "rule changed outside the log since this edit", hint="outside_log")
        before = {k: v for k, v in row.items() if k != "embedding"}
        for k in _STATE_FIELDS:
            if ed["before"].get(k) != ed["after"].get(k):
                row[k] = ed["before"].get(k)
        after = {k: v for k, v in row.items() if k != "embedding"}
        new_id = max(e["id"] for e in edits) + 1
        edits.append({"id": new_id, "project_id": ed["project_id"], "memory_id": row["id"], "target": "rule",
                      "action": "state", "before": before, "after": after, "via": args["_via"],
                      "by_name": args["_by_name"], "by_key": args["_by_key"], "undoes": ed["id"],
                      "created_at": datetime.now(timezone.utc).isoformat()})
        return [{"edit_id": new_id, "before": before, "after": after}]
    return impl


_JSON_PATH_COL = re.compile(r"([a-z_]+):([a-z_]+)->>([a-z_]+)")


class _Db(FakeClient):
    """同 FakeClient, 另外认 select 里 PostgREST 的 JSON 路径取值 ``别名:列->>键``: 只回 select 里点了名的那几样(整列
    before / after 没点名就不回)。FakeClient 自己遇到别名一律回整行, 那样「只取几个字段」这件事在测试里就看不出来了。"""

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


def _db() -> FakeClient:
    c = _Db(rows={
        "projects": [
            {"id": PROJ, "name": "示例项目-产品向", "brand": "示例牌", "owner_id": TEAM, "system_prompt": "示例总要求",
             "default_params": "{}"},
            {"id": PROJ_ELSE, "name": "别人的项目", "brand": "丙牌", "owner_id": OUTSIDER, "default_params": "{}"},
        ],
        "memories": _rows(),
        "rule_edits": [],
    })
    c.rpc_impl["deskcore_rule_set_state"] = _fake_set_state(c)
    c.rpc_impl["deskcore_rule_undo"] = _fake_undo(c)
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
    """页面上每条规则右边的开关 → {memory_id: {隐藏字段..., "button": 按钮上的字}}(点开之后那个「对大家停用」在开关前面, 不算)。"""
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
    labels = re.findall(r'name="memory_id" value="([^"]+)".*?<button type="submit" aria-label="([^"]+)">([^<]+)</button>', text)
    for mid, name, label in labels:
        assert name.startswith(label + "："), "读屏的名字先念按钮上的字, 再念是哪一条"
        out[mid]["button"], out[mid]["name"] = label, name
    return out


MINE = {R_B, R_B_MUTED, R_B_DIR}                 # 写手乙自己的: 停用 / 恢复
OTHERS = {R_TEAM, R_TEAM_MUTED, R_G_TEAM}        # 团队的软规则: 只对自己关掉; 停着的恢复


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
    assert v == 4 and note.startswith("排好版的页面(这个项目现在的规定; 本项目的规则可以在页面上停用、恢复; 链接能改你的规则, 别转给别人): ")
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
    assert r.status_code == 200 and set(_forms(r.text)) == MINE | OTHERS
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

def test_a_writer_gets_a_switch_on_their_own_rules_and_on_the_teams_soft_ones(http, db):
    """12-28(§3.69)起团队的软规则也有开关: 关掉只对自己。原来那些软的(不是哪位写手分享的)停着时, 谁都能恢复。"""
    r = http.get(f"/v/{_v4()}")
    assert r.status_code == 200
    forms = _forms(r.text)
    assert set(forms) == MINE | OTHERS, "自己所有项目通用的、试用的没有开关"
    assert {i: forms[i]["op"] for i in OTHERS} == {R_TEAM: "off_me", R_TEAM_MUTED: "unmute", R_G_TEAM: "off_me"}
    assert forms[R_TEAM]["name"] == "只对我关掉：团队规则一条"
    assert re.findall(r'<form method="post" class="do-own">.*?value="mute".*?value="([^"]+)".*?>([^<]+)</button>', r.text) == \
        [(R_TEAM, viewpage.EDIT_MUTE_ALL_LABEL)], "对大家停用在点开之后; 所有项目通用的没有"
    assert forms[R_B] == {"op": "mute", "memory_id": R_B, "seen_status": "confirmed", "seen_muted_until": "",
                          "button": "停用 90 天", "name": "停用 90 天：写手乙的个人规则"}
    assert forms[R_B_MUTED] == {"op": "unmute", "memory_id": R_B_MUTED, "seen_status": "confirmed",
                                "seen_muted_until": FAR, "button": "恢复", "name": "恢复：写手乙停着的个人规则"}
    assert forms[R_B_DIR]["op"] == "mute"
    words = r.text
    assert "写手甲的私密个人规则" not in words and "别的项目的规则" not in words
    assert viewpage.TEAM_RULE_READONLY_NOTE not in words and viewpage.EDIT_OFF_ME_HINT in words
    # 12-22(TV D-277): 页头只留「别转给别人」那一句; 开关怎么用在页尾说一次, 点了会怎样在点开那一条之后
    assert words.count(viewpage.EDIT_KEEP) == 1 == words.count(viewpage.EDIT_FOOT_MINE) and viewpage.EDIT_UNMUTE_HINT in words
    assert f'<p class="keep">{viewpage.EDIT_KEEP}</p>' in words and "别转给别人" in viewpage.EDIT_KEEP
    assert viewpage.VIEW_FOOT not in words
    # 有的行能点、有的不能: 不能点的那几行右边是一把锁, 为什么在它的名字里
    locks = re.findall(r'<span class="lock" role="img" aria-label="([^"]+)" title="([^"]+)"></span></article>', words)
    assert {a for a, b in locks if a == b} == ({viewpage.PERSONAL_GLOBAL_NOTE} if viewpage.PERSONAL_GLOBAL_NOTE in words else set())
    until = datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=8))) + timedelta(days=90)
    assert viewpage.EDIT_MUTE_HINT.format(month=until.month, day=until.day) in words or \
        viewpage.EDIT_MUTE_HINT.format(month=(until - timedelta(days=1)).month, day=(until - timedelta(days=1)).day) in words


def test_a_team_rule_admin_can_also_switch_hard_team_rules_from_the_live_record(http, db, monkeypatch):
    hard = {R_TEAM, R_TEAM_MUTED}
    for rid in hard:
        _set_rule(db, rid, severity="hard")
    r = http.get(f"/v/{_v4(ADMIN, KEY_ADMIN)}")
    forms = _forms(r.text)
    assert set(forms) == hard | {R_G_TEAM}
    assert forms[R_TEAM]["op"] == "mute" and forms[R_TEAM_MUTED]["op"] == "unmute" and forms[R_G_TEAM]["op"] == "off_me"
    assert "写手乙的个人规则" not in r.text
    # 同一把钥匙在现在的 DESKCORE_KEYS 里不再是管理员: 同一个链接, 团队规则的按钮没了
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps(_keys(**{KEY_ADMIN: {"user_id": ADMIN, "name": NAME_ADMIN,
                                                                        "team_id": TEAM, "team_rule_admin": False}}),
                                                   ensure_ascii=False))
    r = http.get(f"/v/{_v4(ADMIN, KEY_ADMIN)}")
    assert set(_forms(r.text)) == {R_G_TEAM} and viewpage.TEAM_RULE_READONLY_NOTE in r.text
    # 反过来: 写手乙的钥匙现在是管理员了 → 团队规则也有按钮(令牌里没有管理员标记, 只看现在的记录)
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps(_keys(**{KEY_B: {"user_id": WRITER_B, "name": NAME_B,
                                                                    "team_id": TEAM, "team_rule_admin": True}}),
                                                   ensure_ascii=False))
    assert set(_forms(http.get(f"/v/{_v4()}").text)) == MINE | OTHERS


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
    assert {(a.get("type"), a.get("name")) for a in doc.named("input") if a.get("type") != "hidden"} == {("radio", "aim")}, \
        "看得见的只有「我的写法」里那一格给谁用(§3.69; 只有一个项目可选时不列项目)"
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


def _result_class(code):
    if code in viewpage.RESULT_OK:
        return "result ok"
    if code in viewpage.RESULT_ERR:
        return "result err"
    return "result"


def test_the_result_banner_shows_only_known_codes_and_only_on_v4(http, db):
    for code, msg in viewpage.EDIT_RESULTS.items():
        r = http.get(f"/v/{_v4()}?r={code}")
        assert r.status_code == 200 and f'<p class="{_result_class(code)}" role="status">{msg}</p>' in r.text, code
    for junk in ("undo", "unknown", "<script>", "muted" * 40, ""):
        r = http.get(f"/v/{_v4()}", params={"r": junk})
        assert r.status_code == 200 and 'class="result"' not in r.text, junk
    plain = http.get(f"/v/{_v3()}")
    with_r = http.get(f"/v/{_v3()}", params={"r": "muted" * 40})
    assert with_r.status_code == 200 and 'class="result"' not in with_r.text
    strip = re.compile(r"nonce-[^']+|nonce=\"[^\"]+\"")
    assert strip.sub("", with_r.text) == strip.sub("", plain.text), "v3 的页面不看 r"


def test_get_only_reads_and_reads_the_edit_log_once_without_rule_text(http, db):
    for token in (_v4(), _v4(ADMIN, KEY_ADMIN), f"{_v4()}?r=muted"):
        assert http.get(f"/v/{token}").status_code == 200
    assert db.calls and {c["op"] for c in db.calls} == {"select"}, "页面不写库"
    reads = [c for c in db.calls if c["table"] == "rule_edits"]
    ours = [c for c in reads if c["cols"] == core.mywriting._EDIT_COLS]
    assert len(reads) - len(ours) == 3, "12-11 起 v4 页面每打开一次读一次「最近改过的」"
    assert all(c["cols"] == store.RULE_EDITS_RECENT_COLS for c in reads if c not in ours)
    # 12-28(§3.68)起再读一次自己在「我的写法」里改过的几次: 带规则原文, 所以只许按自己的钥匙取
    assert len(ours) == 3 and {dict((k, v) for op, k, v in c["filters"] if op == "eq").get("by_key") for c in ours} == {_fp(KEY_B), _fp(KEY_ADMIN)}
    assert not _set_state_calls(db) and not [n for n, _a in db.rpc_calls]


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
    assert "<form" not in r.text and 'class="result"' not in r.text and viewpage.VIEW_FOOT in r.text
    assert viewpage.EDIT_KEEP not in r.text and 'class="lock"' not in r.text, "谁都不能点的页面不用一行一把锁"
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
    """页面上没有按钮, 硬发过来: 库里那一关拒(42501 → forbidden), 页面照实说。替写手带上「管理员」那一位的只有他真能管的几条。"""
    _set_rule(db, R_TEAM, severity="hard")
    db.rows["memories"].append(_rule(R_SHARED, "写手甲分享的规则", user_id=WRITER_A))
    def guarded(args):
        row = next(r for r in db.rows["memories"] if r["id"] == args["_memory_id"])
        if row["layer"] == "personal" and row["user_id"] != args["_user_id"]:
            raise _PgError("42501", "personal rule of another identity")
        if row["layer"] == "team" and not args["_team_rule_admin"]:
            raise _PgError("42501", "team rule requires team_rule_admin")
        return _fake_set_state(db)(args)
    db.rpc_impl["deskcore_rule_set_state"] = guarded
    for rid in (R_A, R_TEAM, R_SHARED):
        r = _post(http, _v4(), op="mute", memory_id=rid, seen_status="confirmed")
        assert r.headers["location"].endswith("?r=forbidden"), rid
    assert all(r["muted_until"] in (None, FAR) for r in db.rows["memories"])
    # 原来那些软的团队规则: 谁都能对大家停用, 看到时的软硬一起交给库里比对
    _set_rule(db, R_TEAM, severity="soft")
    assert _post(http, _v4(), op="mute", memory_id=R_TEAM, seen_status="confirmed").headers["location"].endswith("?r=muted")
    args = _set_state_calls(db)[-1]
    assert args["_team_rule_admin"] is True and args["_expect"] == {"status": "confirmed", "muted_until": None, "severity": "soft"}


# ── 6. 报错 → 结果代号 ───────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("code,hint,want", [
    ("PT404", None, "not_found"), ("PT409", "stale_read", "stale_read"), ("PT409", "changed_again", "changed_again"),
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
                                          "rate", "busy", "off", "undone", "changed_again", "outside_log",
                                          "already_undone", "moved", "unsupported",
                                          "card_saved", "card_stale", "card_invalid", "card_audit",
                                          # 「我的写法」(2026-12-28, §3.68), 见 tests/test_my_writing.py
                                          "own_saved", "own_unchecked", "style_dropped", "rule_dropped", "own_stale", "own_none",
                                          "own_dup", "own_foreign", "own_text", "own_full", "own_rate",
                                          # 分享、只对自己关掉(§3.69), 见 tests/test_rule_sharing.py
                                          "own_shared", "own_wide", "own_trial", "off_me", "on_me"}
    assert viewpage.EDIT_RESULTS["muted"] == "停好了, 到期之前写稿、写评论都不带这条。点错了, 在下面「最近改过的」里撤销。"
    assert viewpage.EDIT_RESULTS["unmuted"] == "恢复好了, 下一批起照常用。点错了, 在下面「最近改过的」里撤销。"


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

def test_the_model_is_told_about_the_page_as_it_looks_now(http, db):
    """写作台在对话里教人用规定页的两处(my_rules 的说明、回包里的 page_next_step), 说法要和页面上看到的一样: 每条右边一个开关,
    复制回对话的那一句点开那条规则才有(12-22 重排), 而且只有没开关、自己又改得了的才有。照旧页面教, 写手在页面上找不到。"""
    assert "右边的开关" in viewpage.EDIT_FOOT and "点开它" in viewpage.VIEW_FOOT
    for text in (" ".join(tools.my_rules.__doc__.split()), core.RULES_PAGE_NEXT_STEP):
        assert "点一下右边的开关就改好了(关掉是停用 90 天)" in text
        for old in ("点「停用 90 天」", "或「恢复」", "下面有一句"):
            assert old not in text, old
    said = "没有开关、用户又改得了的本项目规则(比如试用的), 点开有一句给用户复制回来的话(比如「让这条规则生效("
    assert said in core.RULES_PAGE_NEXT_STEP and "用户改不了的团队规则、所有项目通用的规则页面上没有这一句" in core.RULES_PAGE_NEXT_STEP
    arts = re.findall(r"<article.*?</article>", http.get(f"/v/{_v4()}").text, re.S)
    rows = {k: x for x in arts for k in ("写手乙的个人规则", "写手乙试用的个人规则", "团队规则一条", "团队所有项目通用的规则") if f">{k}<" in x}
    assert len(rows) == 4, sorted(rows)
    assert {k for k, x in rows.items() if 'name="op" value="mute"' in x} == {"写手乙的个人规则", "团队规则一条"}
    assert {k for k, x in rows.items() if 'name="op" value="off_me"' in x} == {"团队规则一条", "团队所有项目通用的规则"}
    assert {k for k, x in rows.items() if "复制回写作台的对话里" in x} == {"写手乙试用的个人规则"}
    assert "让这条规则生效(" in rows["写手乙试用的个人规则"]
    _set_rule(db, R_TEAM, severity="hard")
    _set_rule(db, R_G_TEAM, severity="hard")
    text = http.get(f"/v/{_v4()}").text
    assert viewpage.TEAM_RULE_READONLY_NOTE in text and viewpage.GLOBAL_RULE_NOTE in text, "硬约束关不掉, 写着为什么"


def test_every_new_writer_facing_string_passes_the_forbidden_list():
    page = (list(viewpage.EDIT_RESULTS.values())
            + [viewpage.EDIT_KEEP, viewpage.VIEW_FOOT, viewpage.CARD_HINT, viewpage.TAGS_HINT, viewpage.GOV_NOTE, viewpage.GOV_UNKNOWN,
               viewpage.USE_UNREAD_NOTE, viewpage.EDIT_MUTE_LABEL, viewpage.EDIT_UNMUTE_LABEL, viewpage.EDIT_MUTE_HINT, viewpage.EDIT_UNMUTE_HINT,
               viewpage.EDIT_FOOT, viewpage.RULES_EDIT_NOTE, viewpage.WEEKLY_CARD_NOT_HERE, core.RULES_PAGE_NEXT_STEP,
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


# ══════════════════════════════════════════════════════════════════════
# 12-11 「最近改过的」和撤销(W-73 / W-76 PR 2 第二步, docs/deskcore.md §3.51)
# ══════════════════════════════════════════════════════════════════════

AT = "2026-12-10T02:30:00+00:00"                 # 北京 12 月 10 日 10:30
LATER = "2027-03-04T17:00:00+00:00"              # 北京 2027 年 3 月 5 日 01:00
UNDO_FIELDS = {"op", "edit_id"}


def _snap(rid: str, **kw) -> dict:
    """那条规则的整行快照(去掉向量), 同 027 记进 before / after 的那样(里面有规则原文)。"""
    row = next(r for r in _rows() if r["id"] == rid)
    out = {k: v for k, v in row.items() if k != "embedding"}
    out.update(kw)
    return out


def _edit(eid: int, rid: str, *, before=None, after=None, at=AT, by=NAME_B, via="page", undoes=None,
          action="state", target="rule", project=PROJ) -> dict:
    return {"id": eid, "project_id": project, "memory_id": rid, "target": target, "action": action,
            "before": _snap(rid, **(before or {})), "after": _snap(rid, **(after or {})), "via": via, "by_name": by,
            "by_key": _fp(KEY_B), "undoes": undoes, "created_at": at}


def _mute_edit(eid: int, rid: str = R_B, **kw) -> dict:
    return _edit(eid, rid, before={"muted_until": None}, after={"muted_until": LATER}, **kw)


def _set_rule(db, rid: str, **kw) -> None:
    next(r for r in db.rows["memories"] if r["id"] == rid).update(kw)


def _recent(db, raw: str = KEY_B, user: str = WRITER_B) -> dict:
    return core.rules_page_data(db, PROJ, EXP, viewer_user_id=user, editor=_editor(raw))["recent"]


def _can(db, raw: str = KEY_B, user: str = WRITER_B) -> dict[int, bool]:
    return {r["edit_id"]: r["can_undo"] for r in _recent(db, raw, user)["rows"]}


def _undo_forms(text: str) -> list[dict]:
    """页面上的撤销表单: 每个 → {"_attrs": 表单的属性, 隐藏字段..., "_inputs": 几个 input}。"""
    out, cur = [], None
    for tag, attrs in _Doc(text).tags:
        if tag == "form":
            cur = {"_attrs": attrs, "_inputs": []}
            out.append(cur)
        elif tag == "input" and cur is not None:
            cur["_inputs"].append(attrs)
            cur[attrs.get("name")] = attrs.get("value")
    return [f for f in out if f.get("op") == "undo"]


def _undo_calls(db) -> list[dict]:
    return [a for n, a in db.rpc_calls if n == "deskcore_rule_undo"]


def _recent_cells(r: dict) -> tuple[str, ...]:
    """「最近改过的」一行的几格(12-22, TV D-277): 几时、谁、改了什么、哪条规则、那一行的 title(在哪改的、编号)。"""
    import html as _html
    got = re.fullmatch(r'<li title="([^"]*)"><time[^>]*>([^<]*)</time><span class="who">([^<]*)</span>'
                       r'<span class="what">([^<]*)</span><span class="of">([^<]*)</span>(?:<form.*</form>)?</li>',
                       viewpage._recent_row(r))
    title, *cells = (_html.unescape(x) for x in got.groups())
    return (*cells, title)


# ── 13. 读法: 一次读, 只取 JSON 路径上的几样 ──────────────────────────────────────────────────────

PLAIN = ["id", "memory_id", "created_at", "via", "by_name", "undoes", "target", "action"]
PATHS = ["b_status:before->>status", "a_status:after->>status", "b_muted:before->>muted_until",
         "a_muted:after->>muted_until", "b_sev:before->>severity", "a_sev:after->>severity",
         "b_app:before->>applicability", "a_app:after->>applicability",
         "b_layer:before->>layer", "a_layer:after->>layer"]


def test_the_recent_read_selects_eight_columns_and_ten_json_paths_never_whole_snapshots():
    cols = [c.strip() for c in store.RULE_EDITS_RECENT_COLS.split(",")]
    assert cols == PLAIN + PATHS
    for bare in ("before", "after", "by_key", "*", "project_id"):
        assert bare not in cols, bare
    assert not [c for c in cols if re.search(r"\b(before|after)\b", c) and "->>" not in c]
    c = _db()
    c.rows["rule_edits"] = [_mute_edit(i) for i in range(1, 71)]
    got = store.rule_edits_recent(c, PROJ)
    (call,) = c.calls
    assert call["table"] == "rule_edits" and call["op"] == "select" and call["cols"] == store.RULE_EDITS_RECENT_COLS
    assert call["filters"] == [("eq", "project_id", PROJ)]
    assert call["orders"] == ["id"] and call["range"] == (0, 59), "order id desc, limit 60"
    assert [r["id"] for r in got] == list(range(70, 10, -1)), "新的在前, 最多 60"
    assert set(got[0]) == set(PLAIN) | {p.split(":")[0] for p in PATHS}
    assert (got[0]["b_muted"], got[0]["a_muted"], got[0]["b_status"], got[0]["a_sev"]) == (None, LATER, "confirmed", "hard")
    assert "写手乙的个人规则" not in json.dumps(got, ensure_ascii=False), "规则原文一个字都不回"


class _Returns:
    """什么都照收、execute 回给定 data 的假件(看 store 怎么核形状)。"""

    def __init__(self, data):
        self.data = data

    def table(self, _name):
        return self

    def select(self, *_a, **_k):
        return self

    def eq(self, *_a):
        return self

    def order(self, *_a, **_k):
        return self

    def limit(self, *_a):
        return self

    def execute(self):
        return type("R", (), {"data": self.data})()


def test_rule_edits_recent_drops_rows_of_the_wrong_shape_and_keeps_only_its_keys():
    data = [{"id": 3, "memory_id": R_B, "before": {"content": "规则原文"}, "after": {"content": "规则原文"}, "x": 1},
            {"id": "4"}, {"id": True}, {"id": None}, "not a dict", None, {"id": 5, "undoes": "2"},
            {"id": 6, "undoes": 2}, {"id": 7, "undoes": False}]
    got = store.rule_edits_recent(_Returns(data), PROJ)
    assert [r["id"] for r in got] == [3, 6]
    assert all(set(r) == set(PLAIN) | {p.split(":")[0] for p in PATHS} for r in got)
    assert "规则原文" not in json.dumps(got, ensure_ascii=False)
    for bad in (None, {"id": 1}, "rows"):
        with pytest.raises(RuntimeError):
            store.rule_edits_recent(_Returns(bad), PROJ)


# ── 14. 清单: 新的在前、最多 20、只列这一页上的规则、每种改动的说法 ───────────────────────────────────

def test_the_list_is_newest_first_at_most_20_and_only_rules_on_this_page(http, db):
    db.rows["rule_edits"] = (
        [_mute_edit(i) for i in range(1, 26)]                                # 写手乙自己的, 25 次
        + [_mute_edit(30, R_A, by="示例写手甲")]                              # 写手甲的个人规则: 写手乙看不到
        + [_mute_edit(31, R_G_TEAM, project=None)]                           # 所有项目通用的: project_id 为 NULL, 读不到
        + [dict(_mute_edit(32), memory_id=_rid(99))]                         # 不在这一页上的规则
        + [_mute_edit(33, R_ELSE, project=PROJ_ELSE)]                        # 别的项目的
    )
    rec = _recent(db)
    assert rec["unread"] is False
    assert [r["edit_id"] for r in rec["rows"]] == list(range(25, 5, -1))
    top = rec["rows"][0]
    assert top == {"edit_id": 25, "when": AT, "by": NAME_B, "via": "page", "head": "写手乙的个人规则", "more": False,
                   "mid8": R_B[:8], "undo_row": False, "what": ["mute"], "mute_to": LATER, "can_undo": True}
    assert [r["can_undo"] for r in rec["rows"]] == [True] + [False] * 19, "只有这条规则最新的那一次能撤"
    page = http.get(f"/v/{_v4()}").text
    assert "示例写手甲" not in page and "写手甲的私密个人规则" not in page and _rid(99)[:8] not in page
    assert page.count('<li title="在页面上改的 · 编号 00000003"><time title="2026 年 12 月 10 日 10:30">12-10 10:30</time>'
                      '<span class="who">示例写手乙</span><span class="what">停用到 3 月 5 日</span>'
                      '<span class="of">写手乙的个人规则</span>') == 20
    (form,) = _undo_forms(page)
    assert form["edit_id"] == "25"


def test_the_head_is_the_first_30_characters_with_whitespace_collapsed(db, http):
    _set_rule(db, R_B, content="第一行  有\t空格\n第二行" + "长" * 40)
    db.rows["rule_edits"] = [_mute_edit(1)]
    (row,) = _recent(db)["rows"]
    want = ("第一行 有 空格 第二行" + "长" * 40)[:30]
    assert row["head"] == want and len(row["head"]) == 30 and row["more"] is True
    assert f'<span class="of">{want}…</span>' in http.get(f"/v/{_v4()}").text


def _what(**kw) -> list[str]:
    base = {"action": "state", "created_at": AT, "b_status": "confirmed", "a_status": "confirmed", "b_muted": None,
            "a_muted": None, "b_sev": "soft", "a_sev": "soft", "b_app": None, "a_app": None}
    base.update(kw)
    return core._recent_what(base)


def test_what_changed_is_read_from_the_before_and_after_fields():
    assert _what(a_muted=LATER) == ["mute"]
    assert _what(b_muted=LATER) == ["unmute"]
    assert _what(b_muted=LATER, a_muted="2027-06-01T00:00:00+00:00") == ["remute"]
    assert _what(b_muted=LATER, a_muted="2027-03-05T01:00:00+08:00") == ["other"], "同一刻换了写法不算改了日子"
    assert _what(b_status="candidate") == ["promote"]
    assert _what(a_status="candidate") == ["demote"]
    assert _what(a_sev="hard") == ["severity"]
    assert _what(a_app="流量向") == ["direction"]
    assert _what() == ["other"]
    assert _what(b_status="candidate", b_muted=LATER, a_app="产品向", a_sev="hard") == \
        ["unmute", "promote", "severity", "direction"]
    # 停没停着按这一次自己的时间算, 不按现在
    assert _what(b_muted="2026-12-01T00:00:00+00:00", a_muted=LATER) == ["mute"], "改之前那个日子已经过了: 之前没停着"
    assert _what(created_at="2025-06-01T00:00:00+00:00", a_muted="2025-09-01T00:00:00+00:00") == ["mute"], \
        "那时停到了以后(现在早过了), 那一次照样是停用"
    assert _what(a_muted="不是时间") == ["other"] and _what(b_muted="不是时间", a_muted=None) == ["other"]
    for action, code in (("create", "create"), ("merge", "merge"), ("text", "text"), ("delete", "delete"),
                         ("restore", "restore"), ("rename", "other"), (None, "other")):
        assert core._recent_what({"action": action, "a_muted": LATER}) == [code], action


def _row(**kw) -> dict:
    r = {"edit_id": 7, "when": AT, "by": NAME_B, "via": "page", "head": "写手乙的个人规则", "more": False,
         "mid8": R_B[:8], "undo_row": False, "what": ["mute"], "mute_to": LATER, "can_undo": False}
    r.update(kw)
    return r


def test_each_change_is_worded_and_mute_days_are_beijing_days():
    def said(**kw):
        when, by, what, of, title = _recent_cells(_row(**kw))
        assert (when, by, of, title) == ("12-10 10:30", NAME_B, "写手乙的个人规则", f"在页面上改的 · 编号 {R_B[:8]}")
        return what
    assert said() == "停用到 3 月 5 日"
    for codes, want in ((["remute"], "停用改到 3 月 5 日"), (["unmute"], "恢复"), (["promote"], "改成生效"),
                        (["demote"], "降回试用"), (["severity"], "改了软硬"), (["direction"], "改了方向"),
                        (["other"], "改了"), ([], "改了"), (["unmute", "promote", "direction"], "恢复、改成生效、改了方向"),
                        (["create"], "新记"), (["merge"], "合并"), (["text"], "改字"), (["delete"], "删除"),
                        (["restore"], "找回"), (["whatever"], "改了")):
        assert said(what=codes) == want, codes
    assert said(undo_row=True, what=["unmute"]) == "撤销 · 恢复"
    assert said(what=["mute"], mute_to="不是时间") == "停用"
    assert said(what=["remute"], mute_to=None) == "改了停用的日子"
    assert _recent_cells(_row(via="chat", more=True, by="", when="不是时间")) == (
        "时间不详", "不详", "停用到 3 月 5 日", "写手乙的个人规则…", f"在对话里改的 · 编号 {R_B[:8]}")
    # 北京时间跨日: UTC 16:30 是北京第二天 00:30
    assert _recent_cells(_row(when="2026-12-10T16:30:00Z"))[0] == "12-11 00:30"


def test_an_undo_row_is_prefixed_and_carries_no_button(http, db):
    db.rows["rule_edits"] = [_mute_edit(1), _edit(2, R_B, before={"muted_until": LATER}, after={"muted_until": None},
                                                 undoes=1)]
    rows = _recent(db)["rows"]
    assert [(r["edit_id"], r["undo_row"], r["what"], r["can_undo"]) for r in rows] == \
        [(2, True, ["unmute"], False), (1, False, ["mute"], False)]
    page = http.get(f"/v/{_v4()}").text
    assert '<span class="what">撤销 · 恢复</span><span class="of">写手乙的个人规则</span></li>' in page and not _undo_forms(page)


# ── 15. 撤销按钮的六个条件(每一个单独不满足都没有按钮) ───────────────────────────────────────────

def test_the_undo_button_needs_each_of_the_six_conditions(db):
    db.rows["rule_edits"] = [_mute_edit(1)]
    assert _can(db) == {1: True}, "基准: 写手乙自己的个人规则, 只停了一次"
    # 1. 不是档位改动
    for kw in ({"action": "text"}, {"action": "delete"}, {"target": "requirement"}):
        db.rows["rule_edits"] = [dict(_mute_edit(1), **kw)]
        assert _can(db) == {1: False}, kw
    # 2. 它自己就是一次撤销
    db.rows["rule_edits"] = [_mute_edit(1, undoes=99)]
    assert _can(db) == {1: False}
    # 3. 窗口里有一行撤销了它(那一行是哪条规则的都算, 这一页上没有的也算)
    db.rows["rule_edits"] = [_mute_edit(1), dict(_mute_edit(2, undoes=1), memory_id=_rid(99))]
    assert _can(db) == {1: False}
    # 4. 不是这条规则在窗口里最新的一次
    db.rows["rule_edits"] = [_mute_edit(1), _edit(2, R_B, before={"muted_until": LATER}, after={"muted_until": None})]
    assert _can(db) == {2: True, 1: False}
    # 5. 改了软硬、改了方向(027 不许页面撤这两样)
    db.rows["rule_edits"] = [_edit(1, R_B, before={"muted_until": None, "severity": "soft"},
                                   after={"muted_until": LATER, "severity": "hard"})]
    assert _can(db) == {1: False}
    db.rows["rule_edits"] = [_edit(1, R_B, before={"applicability": None}, after={"applicability": "流量向"})]
    assert _can(db) == {1: False}
    # 6. 现在的钥匙不能动这条: 团队的硬约束 + 普通写手; 所有项目通用的规则(改动记在这个项目下, 后来挪成了通用的)
    db.rows["rule_edits"] = [_mute_edit(1, R_TEAM)]
    assert _can(db) == {1: True}, "原来那些软的团队规则谁都能停, 也就能撤(§3.69)"
    _set_rule(db, R_TEAM, severity="hard")
    assert _can(db) == {1: False}
    db.rows["rule_edits"] = [_mute_edit(1, R_G_B)]
    assert _can(db) == {1: False}


def test_hard_team_rule_edits_get_a_button_only_with_an_admin_key_and_state_does_not_matter(db, monkeypatch):
    db.rows["rule_edits"] = [_mute_edit(1, R_TEAM), _edit(2, R_B_TRIAL, before={"status": "confirmed"},
                                                          after={"status": "candidate"})]
    _set_rule(db, R_TEAM, severity="hard")
    assert _can(db) == {1: False, 2: True}, "试用的规则也能撤(撤的是那次降回试用)"
    assert _can(db, KEY_ADMIN, ADMIN) == {1: True}, "管理员看得到团队规则、看不到写手乙的个人规则"
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps(_keys(**{KEY_ADMIN: {"user_id": ADMIN, "name": NAME_ADMIN,
                                                                        "team_id": TEAM, "team_rule_admin": False}}),
                                                   ensure_ascii=False))
    assert _can(db, KEY_ADMIN, ADMIN) == {1: False}, "现在的钥匙记录不是管理员了: 按钮跟着没了"


# ── 16. 读挂了: 页面照出, 那一块写「这次没读到」 ───────────────────────────────────────────────────

@pytest.mark.parametrize("err", [
    RuntimeError("合成的驱动报错 带着 写手乙的个人规则 " + PROJ),
    _PgError("PGRST205", "Could not find the table 'autowriter.rule_edits' in the schema cache " + PROJ),
    _PgError("57014", "canceling statement due to statement timeout"),
])
def test_a_failed_read_shows_the_page_with_the_unread_line_and_no_buttons(http, db, monkeypatch, caplog, err):
    db.rows["rule_edits"] = [_mute_edit(1)]
    orig = db.table

    def table(name):
        if name == "rule_edits":
            raise err
        return orig(name)
    monkeypatch.setattr(db, "table", table)
    with caplog.at_level(logging.DEBUG):
        r = http.get(f"/v/{_v4()}")
    assert r.status_code == 200 and viewpage.RECENT_UNREAD in r.text and viewpage.RECENT_TITLE in r.text
    assert not _undo_forms(r.text)
    assert set(_forms(r.text)) == MINE | OTHERS, "停用 / 恢复的按钮照旧"
    lines = [rec.getMessage() for rec in caplog.records if "最近改过的" in rec.getMessage()]
    code = getattr(err, "code", None)
    assert lines == [f"rules_page_data: 读最近改过的失败({type(err).__name__}{f' code={code}' if code else ''}, "
                     f"project={PROJ[:8]})"]
    logged = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "写手乙的个人规则" not in logged and "schema cache" not in logged and PROJ not in logged
    assert "statement timeout" not in logged
    assert _recent(db) == {"unread": True, "rows": []}


# 读慢了(Codex 在 autowriter#207): 那一读在工作线程里跑, 最多等 RULES_PAGE_RECENT_BUDGET_SEC 秒、不过页面的截止

def _stalled_edit_log(db, monkeypatch):
    """rule_edits 那一读卡住, 等 ``release``(最多 5 秒)之后才照常读; ``started`` 记发了几次, ``finished`` 是读完了。"""
    release, finished, started = threading.Event(), threading.Event(), []
    orig = db.table

    def table(name):
        if name != "rule_edits":
            return orig(name)
        started.append(name)
        release.wait(5)
        try:
            return orig(name)
        finally:
            finished.set()
    monkeypatch.setattr(db, "table", table)
    return release, finished, started


def test_a_stalled_read_is_let_go_at_its_budget_and_the_rest_of_the_page_still_comes_back(db, monkeypatch, caplog):
    db.rows["rule_edits"] = [_mute_edit(1)]
    fast = core.rules_page_data(db, PROJ, EXP, viewer_user_id=WRITER_B, editor=_editor())
    assert fast["recent"]["unread"] is False and fast["recent"]["rows"]
    assert all(r["use"]["next"] != "unread" for r in fast["rules"])
    release, finished, started = _stalled_edit_log(db, monkeypatch)
    monkeypatch.setattr(core, "RULES_PAGE_RECENT_BUDGET_SEC", 0.2)     # 「用没用上」的 4 秒不动
    try:
        with caplog.at_level(logging.DEBUG):
            t0 = time.monotonic()
            got = core.rules_page_data(db, PROJ, EXP, viewer_user_id=WRITER_B, editor=_editor())
            took = time.monotonic() - t0
    finally:
        release.set()
        assert finished.wait(5), "卡住的那一读放开之后得自己收场, 不留线程给别的用例"
    assert started == ["rule_edits"] * 2, "这个项目的一次, 自己在「我的写法」里改过的一次(§3.68)"
    assert took < 2.0, f"等了 {took:.2f} 秒: 卡住的那一读没有到点就放下"
    assert got["recent"] == {"unread": True, "rows": []}
    assert got["rules"] == fast["rules"], "规则和「用没用上」照出, 没被这一读饿着"
    lines = [rec.getMessage() for rec in caplog.records if "最近改过的" in rec.getMessage()]
    assert lines == [f"rules_page_data: 最近改过的到点没读完, 这一块写「这次没读到」(project={PROJ[:8]})"]
    logged = "\n".join(rec.getMessage() for rec in caplog.records)
    assert PROJ not in logged and "写手乙的个人规则" not in logged


def test_a_deadline_already_past_never_starts_the_read(db, monkeypatch, caplog):
    db.rows["rule_edits"] = [_mute_edit(1)]
    release, _finished, started = _stalled_edit_log(db, monkeypatch)
    release.set()
    with caplog.at_level(logging.DEBUG):
        got = core.rules_page_data(db, PROJ, EXP, deadline=time.monotonic(), viewer_user_id=WRITER_B, editor=_editor())
    assert started == [] and not [c for c in db.calls if c["table"] == "rule_edits"]
    assert got["recent"] == {"unread": True, "rows": []}
    assert [rec.getMessage() for rec in caplog.records if "最近改过的" in rec.getMessage()] == [
        f"rules_page_data: 最近改过的到点没读完, 这一块写「这次没读到」(project={PROJ[:8]})"]


def test_the_recent_budget_is_two_seconds_and_inside_the_page_clock():
    import deskcore.app as A
    assert core.RULES_PAGE_RECENT_BUDGET_SEC == 2.0
    assert core.RULES_PAGE_RECENT_BUDGET_SEC < core.RULES_PAGE_USE_BUDGET_SEC < A._VIEW_TIMEOUT


def test_an_empty_list_takes_no_room_and_does_not_look_unread(http, db):
    r = http.get(f"/v/{_v4()}")
    assert f"<h2>{viewpage.RECENT_TITLE}</h2>" not in r.text and viewpage.RECENT_UNREAD not in r.text and not _undo_forms(r.text)
    assert _recent(db) == {"unread": False, "rows": []}


# ── 17. v2 / v3 / 开关关着的 v4: 一次都不读 rule_edits, v2 / v3 一个字不变 ─────────────────────────────

def test_v2_v3_and_a_switched_off_v4_never_read_the_edit_log(http, db, monkeypatch):
    db.rows["rule_edits"] = [_mute_edit(1)]
    for token in (_v2(), _v3()):
        r = http.get(f"/v/{token}")
        assert r.status_code == 200 and viewpage.RECENT_TITLE not in r.text and "<form" not in r.text
    monkeypatch.setenv("DESKCORE_RULES_PAGE_EDIT", "off")
    r = http.get(f"/v/{_v4()}")
    assert r.status_code == 200 and viewpage.RECENT_TITLE not in r.text and "<form" not in r.text
    monkeypatch.delenv("DESKCORE_RULES_PAGE_EDIT")
    monkeypatch.setattr(identity, "key_fp_keyed", lambda: False)
    assert viewpage.RECENT_TITLE not in http.get(f"/v/{_v4()}").text
    assert not [c for c in db.calls if c["table"] == "rule_edits"]
    page = core.rules_page_data(db, PROJ, EXP, viewer_user_id=WRITER_B)
    assert "recent" not in page and "edit" not in page


# 一份固定的 v3 页面数据(没有 edit): 渲染出来的 sha256, 一个字节都不许变。原来钉的是 12-11 之前(2555d7d)那一版;
# 2026-12-15(D-226)有意改过一次: 底座排版开关、动效 Token、4px 网格同心圆角与 reduced-motion 补齐。
# 2026-12-13(WD-3)有意改过一次: 页头下面只留一句, 状态和「用没用上」的两段长说明收进默认关着的 <details>, 软规则的
# 小字改成指向那个框(见 tests/test_rules_page_use.py 的
# test_the_first_rule_comes_before_the_long_notes_which_sit_in_a_closed_details)
# 2026-12-22(TV D-277)有意改过一次: 整页重排(一条规则一行、说明收进页尾一处)。
# 2026-12-24 有意改过一次: 换成芭梧线上设计系统 v7.0 的颜色和字号, 宽屏左右两栏; 写的字一个没变。
# 2026-12-29 有意改过一次: 「交付稿的话题」里的虚线框「自己写 N 个」换成一句话, 后面加一行去哪改。
_V3_PAGE = {"project": "示例项目-产品向", "expires_at": 1_800_000_000, "rules": [
    {"content": "团队规则一条", "state": "生效中", "severity": "soft", "scope": "project", "layer": "team",
     "direction": "通用", "created_at": "2026-11-01T03:00:00+00:00", "muted_until": None, "said": "原话一句",
     "copy": "把这一条停用", "use": {"next": "carried", "check": {"checked": 3, "held": 2}, "times": 2}},
    {"content": "写手乙停着的个人规则", "state": "已停用", "severity": "hard", "scope": "project", "layer": "personal",
     "direction": "通用", "created_at": None, "muted_until": FAR, "said": None, "copy": "恢复这一条",
     "use": {"next": "muted", "check": {"unread": True}, "times": 1}},
    {"content": "团队所有项目通用的规则", "state": "生效中", "severity": "soft", "scope": "global", "layer": "team",
     "direction": "通用", "created_at": "2026-11-01T03:00:00+00:00", "muted_until": None, "said": None, "copy": "",
     "use": None},
    {"content": "团队规则只读", "state": "试用", "severity": "soft", "scope": "project", "layer": "team",
     "direction": "产品向", "created_at": "2026-11-02T03:00:00+00:00", "muted_until": None, "said": None, "copy": "",
     "readonly": True, "use": {"next": "off", "check": {"none": "inactive"}, "times": 1}},
], "tags": {"content": 3, "fixed": ["话题一"], "locked": [], "conditional": [], "log": []},
    "comments": ["每篇 5 条评论"], "baseline": {"chars": 12, "head": "示例总要求", "more": False},
    "use": {"cap": 8, "days": 30}}
_V3_SHA256 = "43e04301e855dc6f5a68ce5454ddcacab878835e0bdfff00c14041b2e5a7820a"


def test_a_read_only_page_renders_byte_for_byte_as_before():
    # 2026-12-28(§3.69)重钉过一次: 只差锁着的团队规则下面那一句(TEAM_RULE_READONLY_NOTE), 原来写的「仅管理员可修改」不对了
    # 2026-12-31(§3.71)又重钉过一次: 只差页尾口径里多说了「只管精品向」
    import hashlib
    out = viewpage.render_rules(_V3_PAGE, "fixed-nonce-0001", now=0)      # 不看钟: 链接快到期那天才多一格
    assert hashlib.sha256(out.encode("utf-8")).hexdigest() == _V3_SHA256 and len(out) == 22875
    # 没有 edit 时就算带着 recent 也不出那一块(只有 v4 出)
    with_recent = dict(_V3_PAGE, recent={"unread": False, "rows": [_row(can_undo=True)]})
    assert viewpage.render_rules(with_recent, "fixed-nonce-0001", now=0) == out
    assert viewpage._RULES_EDIT_CSS not in out


# ── 18. POST op=undo ─────────────────────────────────────────────────────────────────────────────

def test_undo_sends_exactly_the_8_named_args_from_the_live_record(http, db):
    db.rows["rule_edits"] = [_mute_edit(1)]
    _set_rule(db, R_B, muted_until=LATER)                     # 规则现在就是那次改完的样子
    r = _post(http, _v4(), op="undo", edit_id="1", memory_id=R_A, by_name="冒名的人", by_key="ffffffffffffffff",
              via="chat", user_id=WRITER_A, team_id=OUTSIDER, team_rule_admin="true")
    assert r.status_code == 303 and r.headers["location"].endswith("?r=undone")
    (args,) = _undo_calls(db)
    assert list(args) == list(store.RULE_UNDO_ARGS) and len(args) == 8
    assert args == {"_edit_id": 1, "_project_id": PROJ, "_user_id": WRITER_B, "_via": "page", "_by_name": NAME_B,
                    "_by_key": _fp(KEY_B), "_team_id": TEAM, "_team_rule_admin": False}
    assert isinstance(args["_edit_id"], int)
    assert next(x for x in db.rows["memories"] if x["id"] == R_B)["muted_until"] is None, "回到了那次之前"
    assert not _set_state_calls(db)
    undo_row = db.rows["rule_edits"][-1]
    assert (undo_row["undoes"], undo_row["via"], undo_row["by_name"]) == (1, "page", NAME_B)


def test_the_undo_args_match_the_027_function_parameters():
    sql = (Path(__file__).resolve().parent.parent / "migrations" / "027_writer_layers.sql").read_text(encoding="utf-8")
    m = re.search(r"CREATE OR REPLACE FUNCTION autowriter\.deskcore_rule_undo\((.*?)\)\s*RETURNS TABLE\((.*?)\)",
                  sql, re.S)
    assert m, "027 里找不到 deskcore_rule_undo"
    params = [ln.strip().split()[0] for ln in m.group(1).split(",") if ln.strip()]
    assert params == list(store.RULE_UNDO_ARGS)
    assert [c.strip().split()[0] for c in m.group(2).split(",")] == ["edit_id", "before", "after"]
    assert list(core._MIGRATION_027_RULE_UNDO_ARGS) == params


def test_undo_name_and_admin_flag_come_from_the_live_record(http, db, monkeypatch):
    token = _v4(ADMIN, KEY_ADMIN)
    db.rows["rule_edits"] = [_mute_edit(1, R_TEAM)]
    _set_rule(db, R_TEAM, muted_until=LATER)
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps(_keys(**{KEY_ADMIN: {"user_id": ADMIN, "team_id": TEAM,
                                                                        "team_rule_admin": True}}), ensure_ascii=False))
    assert _post(http, token, op="undo", edit_id="1").headers["location"].endswith("?r=undone")
    (args,) = _undo_calls(db)
    assert args["_by_name"] == f"user {ADMIN[:8]}" and args["_team_rule_admin"] is True
    assert args["_by_key"] == _fp(KEY_ADMIN) and args["_user_id"] == ADMIN
    # 同一把钥匙现在不是管理员了: 硬约束传 False, 库里拒(42501 → forbidden)
    db.rows["rule_edits"] = [_mute_edit(1, R_TEAM)]
    _set_rule(db, R_TEAM, muted_until=LATER, severity="hard")
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps(_keys(**{KEY_ADMIN: {"user_id": ADMIN, "team_id": TEAM,
                                                                        "team_rule_admin": False}}), ensure_ascii=False))
    assert _post(http, token, op="undo", edit_id="1").headers["location"].endswith("?r=forbidden")
    assert _undo_calls(db)[-1]["_team_rule_admin"] is False


@pytest.mark.parametrize("edit_id", ["0", "-1", "abc", "1.5", "01", " 1", "1 ", "+1", "1e3", "0x10", "", "１",
                                     "12345678901234567890", "9223372036854775808", "99999999999999999999", None])
def test_bad_edit_ids_are_bad_without_the_database(http, db, edit_id):
    token = _v4()
    form = {"op": "undo", "memory_id": R_B, "seen_status": "confirmed"}
    if edit_id is not None:
        form["edit_id"] = edit_id
    r = _post(http, token, **form)
    assert r.status_code == 303 and r.headers["location"] == f"./{token}?r=bad", edit_id
    assert not db.calls and not db.rpc_calls


def test_the_largest_bigint_edit_id_is_accepted_and_only_the_database_says_no(http, db):
    r = _post(http, _v4(), op="undo", edit_id="9223372036854775807")
    assert r.headers["location"].endswith("?r=not_found")
    (args,) = _undo_calls(db)
    assert args["_edit_id"] == 9223372036854775807
    assert _post(http, _v4(), op="undo", edit_id="1", **{f"f{i}": "x" for i in range(9)}).headers["location"] \
        .endswith("?r=bad"), "照旧最多 10 个字段"


@pytest.mark.parametrize("edit_id", [None, 0, -1, True, "1", 1.0, 9223372036854775808])
def test_core_refuses_a_bad_edit_id_before_the_database(db, edit_id):
    assert core.rules_page_edit(db, PROJ, viewer_user_id=WRITER_B, editor=_editor(), op="undo",
                                edit_id=edit_id) == "bad"
    assert not db.rpc_calls and not [c for c in db.calls if c["table"] == "rule_edits"]


def test_undo_with_the_switch_off_is_off(http, db, monkeypatch):
    monkeypatch.setenv("DESKCORE_RULES_PAGE_EDIT", "0")
    assert _post(http, _v4(), op="undo", edit_id="1").headers["location"].endswith("?r=off")
    assert not db.rpc_calls and not [c for c in db.calls if c["table"] == "rule_edits"]


def test_store_rule_undo_refuses_other_arg_sets_and_returns_only_two_fields():
    c = FakeClient(rpc_impl={"deskcore_rule_undo": lambda a: [
        {"edit_id": 9, "before": {"content": "规则原文", "status": "confirmed", "muted_until": FAR, "severity": "soft"},
         "after": {"content": "规则原文", "status": "confirmed", "muted_until": None, "severity": "soft"}}]})
    args = {k: None for k in store.RULE_UNDO_ARGS}
    got = store.rule_undo(c, args)
    assert got == {"edit_id": 9, "before": {"status": "confirmed", "muted_until": FAR},
                   "after": {"status": "confirmed", "muted_until": None}}
    assert "规则原文" not in json.dumps(got, ensure_ascii=False)
    for broken in ({**args, "_extra": 1}, {k: v for k, v in args.items() if k != "_team_rule_admin"},
                   {k: None for k in store.RULE_SET_STATE_ARGS}):
        with pytest.raises(ValueError):
            store.rule_undo(c, broken)


@pytest.mark.parametrize("bad_return", [[], None, ["not a dict"], [{"edit_id": "7"}], [{"edit_id": True}],
                                        [{"edit_id": 7, "after": "x"}], [{"edit_id": 7, "before": ["x"]}]])
def test_an_unexpected_undo_return_shape_is_busy(db, bad_return):
    db.rpc_impl["deskcore_rule_undo"] = lambda a: bad_return
    assert core.rules_page_edit(db, PROJ, viewer_user_id=WRITER_B, editor=_editor(), op="undo", edit_id=1) == "busy"


def test_an_undo_without_an_edit_id_back_is_busy(db):
    db.rpc_impl["deskcore_rule_undo"] = lambda a: [{"edit_id": None, "before": {}, "after": {}}]
    assert core.rules_page_edit(db, PROJ, viewer_user_id=WRITER_B, editor=_editor(), op="undo", edit_id=1) == "busy"


# ── 19. 撤销被拒 → 结果代号(只看错误码和 HINT) ────────────────────────────────────────────────────

@pytest.mark.parametrize("code,hint,want", [
    ("PT409", "stale_read", "stale_read"), ("PT409", "changed_again", "changed_again"),
    ("PT409", "outside_log", "outside_log"), ("PT409", "already_undone", "already_undone"), ("PT409", "moved", "moved"),
    ("PT409", "something_new", "busy"), ("PT409", None, "busy"), ("PT409", ["moved"], "busy"), ("PT409", "MOVED", "busy"),
    ("0A000", None, "unsupported"), ("PT404", None, "not_found"), ("42501", None, "forbidden"), ("22023", None, "bad"),
    ("55P03", None, "busy"), ("57014", None, "busy"), ("40P01", None, "busy"),
    ("PGRST202", None, "off"), ("PGRST205", None, "off"), ("42883", None, "off"), ("42P01", None, "off"),
])
def test_each_undo_error_maps_to_one_result(db, code, hint, want):
    def boom(args):
        raise _PgError(code, "合成的报错原文", hint=hint)
    db.rpc_impl["deskcore_rule_undo"] = boom
    got = core.rules_page_edit(db, PROJ, viewer_user_id=WRITER_B, editor=_editor(), op="undo", edit_id=1)
    assert got == want


def test_0a000_is_unsupported_only_for_undo_and_missing_function_is_off(db):
    def boom(args):
        raise _PgError("0A000", "合成的报错原文")
    db.rpc_impl["deskcore_rule_set_state"] = boom
    assert core.rules_page_edit(db, PROJ, viewer_user_id=WRITER_B, editor=_editor(), op="mute", memory_id=R_B,
                                seen={"status": "confirmed"}) == "bad"
    assert core._rule_edit_result(_PgError("0A000"), "undo") == "unsupported"
    assert core._rule_edit_result(_PgError("0A000"), "unmute") == "bad"
    assert core._rule_edit_result(_PgError("0A000")) == "bad"
    del db.rpc_impl["deskcore_rule_undo"]                  # 没跑 027: PostgREST 找不到 8 参的签名
    assert core.rules_page_edit(db, PROJ, viewer_user_id=WRITER_B, editor=_editor(), op="undo", edit_id=1) == "off"


def test_the_real_refusals_come_back_as_their_codes_end_to_end(http, db):
    token = _v4()
    shown = _forms(http.get(f"/v/{token}").text)[R_B]
    assert _post(http, token, **{k: v for k, v in shown.items() if k != "button"}).headers["location"] \
        .endswith("?r=muted")                                                  # 第 1 次: 停用
    page = http.get(f"/v/{token}?r=muted").text
    assert viewpage.EDIT_RESULTS["muted"] in page
    (form,) = _undo_forms(page)
    assert form["edit_id"] == "1"
    shown = _forms(page)[R_B]
    assert _post(http, token, **{k: v for k, v in shown.items() if k != "button"}).headers["location"] \
        .endswith("?r=unmuted")                                                # 第 2 次: 恢复
    assert _post(http, token, op="undo", edit_id="1").headers["location"].endswith("?r=changed_again")
    assert [f["edit_id"] for f in _undo_forms(http.get(f"/v/{token}").text)] == ["2"]
    assert _post(http, token, op="undo", edit_id="2").headers["location"].endswith("?r=undone")   # 第 3 次: 撤销
    row = next(x for x in db.rows["memories"] if x["id"] == R_B)
    assert row["muted_until"] is not None, "撤了那次恢复: 又停着了"
    assert _post(http, token, op="undo", edit_id="2").headers["location"].endswith("?r=already_undone")
    after = http.get(f"/v/{token}?r=undone").text
    assert viewpage.EDIT_RESULTS["undone"] in after and not _undo_forms(after), "撤销那一行和被撤的那一行都没有按钮"
    assert "撤销 · 停用到" in after
    # 留痕之外改了(对话里不留痕地改了): 撤不了
    row["muted_until"] = FAR
    db.rows["rule_edits"].append(_mute_edit(10, R_B_DIR))
    _set_rule(db, R_B_DIR, muted_until="2027-01-01T00:00:00+00:00")
    assert _post(http, token, op="undo", edit_id="10").headers["location"].endswith("?r=outside_log")
    assert _post(http, token, op="undo", edit_id="77").headers["location"].endswith("?r=not_found")


def test_every_new_result_code_shows_its_line_on_v4(http, db):
    for code in ("undone", "changed_again", "outside_log", "already_undone", "moved", "unsupported"):
        r = http.get(f"/v/{_v4()}?r={code}")
        assert f'<p class="{_result_class(code)}" role="status">{viewpage.EDIT_RESULTS[code]}</p>' in r.text, code
    assert viewpage.EDIT_RESULTS["undone"] == "撤销好了, 这条规则回到了那次改动之前的样子。"
    assert viewpage.EDIT_RESULTS["changed_again"] == \
        "撤销不了: 那次之后这条规则又被改过。要改, 直接点这条规则右边的开关。"
    assert viewpage.EDIT_RESULTS["outside_log"] == ("撤销不了: 那次之后这条规则被改过, 那次改动没记在这里。"
                                                    "要改, 直接点这条规则右边的开关。")
    assert viewpage.EDIT_RESULTS["already_undone"] == "这一次已经撤销过了, 不用再点。"
    assert viewpage.EDIT_RESULTS["moved"] == \
        "撤销不了: 这条规则后来换了归属(比如从团队规则变成了个人规则)。要改, 在写作台的对话里说。"
    assert viewpage.EDIT_RESULTS["unsupported"] == "这一次改动在页面上撤销不了。要改, 在写作台的对话里说。"


# ── 20. 每把钥匙每小时 30 次: 撤销也算、也被挡 ────────────────────────────────────────────────────

def test_undo_counts_toward_and_is_blocked_by_the_hourly_limit(http, db):
    db.rows["rule_edits"] = _edits(30, by_key=_fp(KEY_B), minutes_ago=10)
    r = _post(http, _v4(), op="undo", edit_id="1000")
    assert r.headers["location"].endswith("?r=rate") and not _undo_calls(db)
    reads = [c for c in db.calls if c["table"] == "rule_edits"]
    assert len(reads) == 1 and reads[0]["cols"] == "id"
    # 28 次 + 1 次停用(都在这一小时里)= 29: 撤销照做, 撤完正好 30, 再点停用就停
    now = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    db.rows["rule_edits"] = ([dict(e, memory_id=_rid(98)) for e in _edits(28, by_key=_fp(KEY_B), minutes_ago=10)]
                             + [_mute_edit(1, at=now)])
    _set_rule(db, R_B, muted_until=LATER)
    assert _post(http, _v4(), op="undo", edit_id="1").headers["location"].endswith("?r=undone")
    r = _post(http, _v4(), op="mute", memory_id=R_B, seen_status="confirmed", seen_muted_until="")
    assert r.headers["location"].endswith("?r=rate") and not _set_state_calls(db)


# ── 21. 撤销之后补编: 只在撤完这条变成生效的时候 ─────────────────────────────────────────────────

def test_undo_kicks_a_compile_only_when_it_makes_the_rule_live(db, env, monkeypatch):
    kicks = env
    service = object()
    monkeypatch.setattr(core, "sb", lambda: service)

    def undo(edit, rid, **now):
        db.rows["rule_edits"] = [edit]
        _set_rule(db, rid, **now)
        kicks.clear()
        assert core.rules_page_edit(db, PROJ, viewer_user_id=WRITER_B, editor=_editor(), op="undo",
                                    edit_id=edit["id"]) == "undone"
        return list(kicks)

    # 撤一次停用: 回到没停着、生效 → 补编(同恢复)
    ((a, k),) = undo(_mute_edit(1), R_B, muted_until=LATER)
    assert a == (service, PROJ) and a[0] is not db
    assert k == {"reason": "rules_page", "bypass_cooldown": True, "user_id": WRITER_B, "team_id": TEAM}
    # 撤一次恢复: 又停上了 → 不补
    assert undo(_edit(1, R_B_MUTED, before={"muted_until": FAR}, after={"muted_until": None}),
                R_B_MUTED, muted_until=None) == []
    # 撤一次降回试用: 回到生效 → 补
    assert len(undo(_edit(1, R_B_TRIAL, before={"status": "confirmed"}, after={"status": "candidate"}),
                    R_B_TRIAL, status="candidate")) == 1
    # 撤一次改成生效: 回到试用 → 不补
    assert undo(_edit(1, R_B_TRIAL, before={"status": "candidate"}, after={"status": "confirmed"}),
                R_B_TRIAL, status="confirmed") == []
    # 撤一次改停用日子: 撤完还停着 → 不补
    assert undo(_edit(1, R_B_MUTED, before={"muted_until": FAR}, after={"muted_until": LATER}),
                R_B_MUTED, muted_until=LATER) == []


def test_undo_does_not_kick_when_the_rule_was_already_live(db, env, monkeypatch):
    monkeypatch.setattr(core, "sb", lambda: object())
    live = {"status": "confirmed", "muted_until": None}
    db.rpc_impl["deskcore_rule_undo"] = lambda a: [{"edit_id": 5, "before": live, "after": live}]
    assert core.rules_page_edit(db, PROJ, viewer_user_id=WRITER_B, editor=_editor(), op="undo", edit_id=1) == "undone"
    assert not env


def test_a_failing_compile_kick_after_undo_does_not_change_the_result(db, monkeypatch, caplog):
    monkeypatch.setattr(core, "sb", lambda: object())

    def boom(*_a, **_k):
        raise RuntimeError("合成的补编报错原文")
    monkeypatch.setattr(core, "_kick_rule_compile", boom)
    db.rows["rule_edits"] = [_mute_edit(1)]
    _set_rule(db, R_B, muted_until=LATER)
    with caplog.at_level(logging.DEBUG):
        got = core.rules_page_edit(db, PROJ, viewer_user_id=WRITER_B, editor=_editor(), op="undo", edit_id=1)
    assert got == "undone"
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "合成的补编报错原文" not in logged and "compile kick failed: RuntimeError" in logged


# ── 22. doctor: 027 那一段多探一次 8 参的 deskcore_rule_undo ─────────────────────────────────────

_027_UNDO = "deskcore_rule_undo(8 参, 含 _team_id / _team_rule_admin; via 为空的探测, 不写行)"


def test_doctor_probes_the_8_arg_rule_undo_with_null_named_args():
    from tests.test_migration_doctor import _ALL_RPCS, _TABLES, _rule_fn_guard, _states
    sb = FakeClient(rows=_TABLES, rpc_impl=_ALL_RPCS)
    report = core.migration_state(sb)
    row = next(c for c in report["checks"] if c["probe"] == _027_UNDO)
    assert row["state"] == "applied" and row["migration"] == core.MIGRATION_WRITER_LAYERS
    assert row["impact"] == core.RULE_EDITS_IMPACT
    eight = [a for n, a in sb.rpc_calls if n == "deskcore_rule_undo" and "_team_rule_admin" in a]
    assert len(eight) == 1 and list(eight[0]) == list(store.RULE_UNDO_ARGS)
    assert all(v is None for v in eight[0].values())
    assert report["ok"] is True

    def only_025(args):         # 只跑过 025 的库: PostgREST 找不到带 _team_id 的签名
        if "_team_id" in args or "_team_rule_admin" in args:
            raise RuntimeError("PGRST202 Could not find the function autowriter.deskcore_rule_undo(_team_id)")
        return _rule_fn_guard(args)
    rep = core.migration_state(FakeClient(rows=_TABLES, rpc_impl={**_ALL_RPCS, "deskcore_rule_undo": only_025}))
    st = _states(rep)
    assert st[_027_UNDO] == "missing" and st["deskcore_rule_undo(via 为空的探测, 不写行)"] == "applied"
    assert rep["missing"] == [core.MIGRATION_WRITER_LAYERS] and rep["errors"] == []

    def other(args):            # 过了第一句、或者别的报错: error, 不是 applied
        raise _PgError("42501", "permission denied")
    rep = core.migration_state(FakeClient(rows=_TABLES, rpc_impl={**_ALL_RPCS, "deskcore_rule_undo": other}))
    assert _states(rep)[_027_UNDO] == "error"
    assert "撤销" in core.RULE_EDITS_IMPACT and "这次没读到" in core.RULE_EDITS_IMPACT


# ── 23. 页面上那一块 ─────────────────────────────────────────────────────────────────────────────

def test_the_recent_block_sits_after_soft_rules_and_its_forms_are_inert(http, db):
    db.rows["rule_edits"] = [_mute_edit(1)]
    _set_rule(db, R_B, muted_until=LATER)
    page = http.get(f"/v/{_v4()}").text
    assert page.index("<h2>软规则") < page.index("<h2>最近改过的</h2>") < page.index("<h2>项目总要求")
    assert page.index("<details class=\"more\">") < page.index(viewpage.RECENT_HINT), "怎么撤的那句在页尾"
    (form,) = _undo_forms(page)
    assert form["_attrs"] == {"method": "post", "class": "act"}, "没有 action, 交回这一页"
    assert [(i["type"], i["name"]) for i in form["_inputs"]] == [("hidden", "op"), ("hidden", "edit_id")]
    assert {i["name"] for i in form["_inputs"]} == UNDO_FIELDS and form["edit_id"] == "1"
    assert '<button type="submit" aria-label="撤销：停用到 3 月 5 日，写手乙的个人规则">撤销</button>' in page
    assert ".log .act{" in page and re.search(r'<li title="[^"]*">(?:(?!</li>).)*</form></li>', page), "按钮跟在那一行后面"
    doc = _Doc(page)
    assert not doc.named("script") and not doc.named("a") and not doc.named("img")
    # 页脚照旧
    assert viewpage.EDIT_FOOT_MINE in page


def test_names_and_rule_heads_in_the_list_are_escaped(http, db):
    _set_rule(db, R_B, content=EVIL[1] + " 后面的字")
    db.rows["rule_edits"] = [_mute_edit(1, by=EVIL[0]), _mute_edit(2, R_B_DIR, by=EVIL[2])]
    page = http.get(f"/v/{_v4()}").text
    for e in EVIL[:3]:
        assert e not in page, e
    doc = _Doc(page)
    assert not doc.named("script") and not doc.named("a") and not doc.named("img")
    items = [t for tag, t in doc.text if tag == "span"]
    assert EVIL[0] in items and any(t.startswith(EVIL[1][:30]) for t in items), items
    out = viewpage._recent_block({"unread": False, "rows": [_row(by=EVIL[3], head=EVIL[2], mid8=EVIL[0],
                                                                  edit_id=3, can_undo=True)]})
    assert EVIL[2] not in out and EVIL[0] not in out and "' onfocus='z" not in out
    out = viewpage._recent_block({"unread": False, "rows": [_row(edit_id="1\"><script>", can_undo=True),
                                                            _row(edit_id=True, can_undo=True)]})
    assert "<form" not in out, "编号不是正整数的不出按钮"


def test_every_new_writer_facing_string_passes_the_wording_checks():
    new = ([viewpage.EDIT_RESULTS[k] for k in ("muted", "unmuted", "undone", "changed_again", "outside_log",
                                                "already_undone", "moved", "unsupported")]
           + [viewpage.RECENT_TITLE, viewpage.RECENT_HINT, viewpage.RECENT_UNREAD,
              viewpage.RECENT_UNDO_LABEL, viewpage.RECENT_UNDO_PREFIX, core.RULE_EDITS_IMPACT]
           + list(viewpage.RECENT_VIA.values()) + list(viewpage.RECENT_WHAT.values())
           + list(viewpage.RECENT_WHAT_NO_DAY.values()))
    for t in new:
        assert not [f for f in FORBIDDEN if f in t], t
        assert not re.search(r"(?<!其)[他她]", t), t
        assert not [f for f in ("SQL", "RPC", "rule_edits", "PT409", "DESKCORE_", "HINT", "edit_id") if f in t], t


def test_the_whole_v4_page_with_a_list_passes_the_forbidden_list(http, db):
    db.rows["rule_edits"] = [_mute_edit(1), _edit(2, R_B_DIR, before={"status": "candidate"}, after={"status": "confirmed"},
                                                 via="chat"), _mute_edit(3, R_B_MUTED, undoes=1)]
    for code in viewpage.EDIT_RESULTS:
        r = http.get(f"/v/{_v4()}?r={code}")
        words = "\n".join(text for tag, text in _Doc(r.text).text if tag not in ("style", "script", "title"))
        assert not [f for f in FORBIDDEN if f in words], code


# ── 24. 日志 ─────────────────────────────────────────────────────────────────────────────────────

def test_undo_logs_one_line_without_the_edit_id_names_or_ids(http, db, caplog):
    db.rows["rule_edits"] = [_mute_edit(4321)]
    _set_rule(db, R_B, muted_until=LATER)
    token = _v4()
    with caplog.at_level(logging.DEBUG):
        http.get(f"/v/{token}")
        _post(http, token, op="undo", edit_id="4321")
        _post(http, token, op="undo", edit_id="4321")              # 撤过了
        _post(http, token, op="undo", edit_id="0")                 # 表单不对
    logged = "\n".join(rec.getMessage() for rec in caplog.records if rec.name != "httpx")
    assert f"rules page edit: project={PROJ[:8]} op=undo result=undone" in logged
    assert f"rules page edit: project={PROJ[:8]} op=undo result=already_undone (_PgError code=PT409)" in logged
    for secret in ("4321", token, PROJ, R_B, WRITER_B, TEAM, NAME_B, _fp(KEY_B), "写手乙的个人规则"):
        assert secret not in logged, secret


@pytest.fixture
def writer_card(db, monkeypatch):
    from tests.test_project_context_brief import _ctx_row
    from tests.test_project_context_card import card
    monkeypatch.setenv("DESKCORE_CONTEXT_CARD", "1")
    monkeypatch.setattr(core, "_ctx_memo", {})
    row = _ctx_row(c=card(), project_id=PROJ)
    db.rows["project_context"] = [row]
    return row


def _my_card_page(db):
    return core.rules_page_data(db, PROJ, 2000000000, viewer_user_id=WRITER_B, editor=_editor())["card"]


def test_where_this_weeks_direction_is_depends_on_whether_the_card_is_on_the_page(http, db, writer_card, monkeypatch):
    """方向写在背景卡里时: 页面上有卡的那种链接说「见本页「我的背景卡」」, 看不到卡的(只读链接、开关关着、这次没读到卡)不说。"""
    assert "见本页「我的背景卡」" in viewpage.WEEKLY_IN_CARD and "本页" not in viewpage.WEEKLY_CARD_NOT_HERE
    with_card = http.get(f"/v/{_v4()}").text
    assert "<h2>我的背景卡</h2>" in with_card and "本周方向：" + viewpage.WEEKLY_IN_CARD in with_card
    monkeypatch.setattr(core, "_rules_page_writer_card", lambda *a, **kw: {"unavailable": True})
    unread = http.get(f"/v/{_v4()}").text
    read_only = http.get(f"/v/{_v3()}").text
    monkeypatch.setenv("DESKCORE_RULES_PAGE_EDIT", "off")
    for page in (unread, read_only, http.get(f"/v/{_v4()}").text):
        assert "本周方向：" + viewpage.WEEKLY_CARD_NOT_HERE in page and "见本页" not in page


def _card_post(http, db, op, label=None, text="", key=None):
    page = _my_card_page(db)
    if label:
        key = next(row["key"] for row in page["rows"] if row["label"].startswith(label))
    return _post(http, _v4(), op=op, stamp=page["stamp"], line=key or "", text=text).headers["location"].split("?r=")[1]


def test_writer_card_personal_through_all_views(http, db, writer_card):
    orig = writer_card["card"]["direction"]
    old = _my_card_page(db)
    shown = http.get(f"/v/{_v4()}").text
    assert "<h2>我的背景卡</h2>" in shown
    # 第几版写手用不上, 不在标题旁边, 在页尾那一处说明里; 编辑框的名字是它改的那一样, 不是一溜「改字」
    block, notes = shown.split("<h2>我的背景卡</h2>", 1)[1].split("<details class=\"more\">", 1)
    assert "版" not in block.split("<div class=\"pane\">", 1)[0] and f"团队的原卡现在是第 {writer_card['version']} 版。" in notes
    names = re.findall(r'<(?:textarea|select) name="text"[^>]*aria-label="([^"]*)"', block)
    assert names == [row["label"] for row in old["rows"] if not row["off"]] + ["加一行"]
    assert "我的背景卡" not in http.get(f"/v/{_v3()}").text
    assert _card_post(http, db, "card_change", "策略方向", "从个人经历开始") == "card_saved"
    r = _post(http, _v4(), op="card_add", stamp=old["stamp"], text="过期提交")
    assert r.headers["location"].endswith("r=card_stale")
    assert _card_post(http, db, "card_add", text="最后再讲感受") == "card_saved"
    assert writer_card["card"]["direction"] == orig
    for user, raw in ((WRITER_A, KEY_A), (WRITER_B, KEY_B)):
        own = user == WRITER_B
        brief, _ = core._ctx_brief_block(db, {"id": PROJ}, 0, user_id=user)
        shown = core.project_context(db, PROJ, user_id=user, team_id=TEAM)["card"]
        html = http.get(f"/v/{_v4(user, raw)}").text
        for output in [brief, shown, html]:
            assert ("从个人经历开始" in output) == own
            assert ("最后再讲感受" in output) == own
        comment = core._ctx_comment_block(db, PROJ, user_id=user)
        assert comment["direction"] == ("从个人经历开始" if own else orig)
        assert "最后再讲感受" not in str(comment)
    assert len(db.rows["rule_edits"]) == 2
    assert "从个人经历开始" not in str(db.rows["rule_edits"])
    assert core._ctx_state(db, PROJ)["card"]["direction"] == orig
    assert _card_post(http, db, "card_off", "策略方向") == "card_saved"
    assert not core._ctx_comment_block(db, PROJ, user_id=WRITER_B)["direction"]
    assert _card_post(http, db, "card_on", "策略方向") == "card_saved"
    assert core._ctx_comment_block(db, PROJ, user_id=WRITER_B)["direction"] == "从个人经历开始"
    assert _card_post(http, db, "card_reset", "策略方向") == "card_saved"
    assert core._ctx_comment_block(db, PROJ, user_id=WRITER_B)["direction"] == orig


def test_writer_card_red_lines_numbers_limits_and_rate(http, db, writer_card):
    assert _card_post(http, db, "card_off", "红线") == "card_invalid"
    assert _card_post(http, db, "card_change", "事实", "每节9999分钟") == "card_invalid"
    assert _card_post(http, db, "card_change", "事实", "共12节") == "card_saved"
    assert _card_post(http, db, "card_change", "红线", "写准备步骤") == "card_saved"
    assert "写准备步骤" in core._ctx_comment_block(db, PROJ, user_id=WRITER_B)["red_lines"][0]
    assert _card_post(http, db, "card_add", text="甲"*61) == "card_invalid"
    assert viewpage.CARD_FULL not in http.get(f"/v/{_v4()}").text
    for word in "甲乙丙丁戊":
        assert _card_post(http, db, "card_add", text=word) == "card_saved"
    full = http.get(f"/v/{_v4()}").text
    assert viewpage.CARD_FULL in full and 'value="card_add"' not in full, "加的地方不见了, 要说一句为什么"
    assert _card_post(http, db, "card_add", text="己") == "card_invalid"
    key = _my_card_page(db)["extras"][0][0]
    assert _card_post(http, db, "card_delete", key=key) == "card_saved"
    assert len(_my_card_page(db)["extras"]) == 4
    db.rows["rule_edits"] = _edits(30, by_key=_fp(KEY_B), minutes_ago=15)
    assert _card_post(http, db, "card_add", text="己") == "rate"


def test_writer_card_changes_follow_unchanged_lines_only(http, db, writer_card):
    assert _card_post(http, db, "card_change", "策略方向", "先说感受") == "card_saved"
    assert _card_post(http, db, "card_off", "背景") == "card_saved"
    writer_card["version"] += 1
    writer_card["card"]["direction"] = "最新方向"
    page = _my_card_page(db)
    assert any(r["text"] == "最新方向" and not r["changed"] for r in page["rows"])
    assert any(r["label"] == "背景" and r["off"] for r in page["rows"])
    assert page["stale"][0][-1] == "先说感受"
    assert _card_post(http, db, "card_reset", key=page["stale"][0][0]) == "card_saved"
    assert not _my_card_page(db)["stale"]


def test_writer_card_audit_failure_restores_previous_version(http, db, writer_card, monkeypatch):
    assert _card_post(http, db, "card_change", "策略方向", "我的原方向") == "card_saved"
    real = db._execute

    def no_audit(query):
        if query.table_name == "rule_edits" and query.op == "insert":
            raise RuntimeError("private details not for a response")
        return real(query)

    monkeypatch.setattr(db, "_execute", no_audit)
    assert _card_post(http, db, "card_change", "策略方向", "不应保存的方向") == "busy"
    assert core._ctx_comment_block(db, PROJ, user_id=WRITER_B)["direction"] == "我的原方向"
    assert len(db.rows["rule_edits"]) == 1


def test_writer_card_compact_and_hidden_facts_never_drop_red_lines(http, db, writer_card):
    assert _card_post(http, db, "card_off", "事实") == "card_saved"
    assert _card_post(http, db, "card_change", "口吻", "made_up") == "card_invalid"
    assert _card_post(http, db, "card_change", "口吻", "mixed") == "card_saved"
    assert _card_post(http, db, "card_add", text="写一写日常") == "card_saved"
    full, counts = core._ctx_brief_block(db, {"id": PROJ}, 0, user_id=WRITER_B)
    assert "一对一课程共12节" not in full and "据F1" not in full
    assert "素人和博主两种口吻都有" in full
    out = {"project_id": PROJ, "counts": {"context": counts}, "stable": "x" * 9000 + full}
    fitted = core.fit_context_card(out, client=db, user_id=WRITER_B)
    assert fitted["counts"]["context"]["level"] == "compact"
    assert "写一写日常" in fitted["stable"] and "不承诺包过" in fitted["stable"]
    assert len(fitted["stable"]) <= 9500


def test_compact_keeps_red_lines_and_facts_when_a_fact_is_hidden(http, db, writer_card):
    from deskcore import context
    card = writer_card["card"]
    for i in (1, 2):
        card["facts"][i]["text"] = "乙" * 64
    for i, word in enumerate("甲丙丁", start=4):
        card["facts"].append(dict(id=f"F{i}", text=word * 80, quote="所有新学员可以免费试听一次", sayable="careful"))
    assert not context.validate(card)
    assert _card_post(http, db, "card_off", "事实") == "card_saved"
    compact, _ = core._ctx_brief_block(db, {"id": PROJ}, 10, user_id=WRITER_B)
    assert compact and len(compact) <= context.CAPS[context.COMPACT]
    assert "一对一课程共12节" not in compact and all(w * 80 in compact for w in "甲丙丁"), "藏一条短的, 别的照样都在"
    assert all(line["rule"] in compact for line in card["red_lines"])
    full, _ = core._ctx_brief_block(db, {"id": PROJ}, 0, user_id=WRITER_B)
    assert "丁" * 80 in full


def test_a_card_with_my_own_lines_still_fills_only_to_the_usual_length(http, db, writer_card):
    """写手自己补了一句的卡走另一条拼法: 精简版照样装到 FILL(900 字)为止, 不会一路装到硬上限 1300。"""
    from deskcore import context
    card = writer_card["card"]
    for i, word in enumerate("甲乙丙丁戊己庚辛壬", start=4):
        card["facts"].append(dict(id=f"F{i}", text=word * 80, quote="所有新学员可以免费试听一次", sayable="careful"))
    assert not context.validate(card)
    assert _card_post(http, db, "card_add", text="写一写日常") == "card_saved"
    compact, _ = core._ctx_brief_block(db, {"id": PROJ}, 10, user_id=WRITER_B)
    assert context.FILL[context.COMPACT] - 100 < len(compact) <= context.FILL[context.COMPACT]
    assert "写一写日常" in compact and all(line["rule"] in compact for line in card["red_lines"])


def test_expired_rules_deadline_skips_writer_card(db, writer_card, monkeypatch):
    calls = []
    monkeypatch.setattr(core, "_ctx_read", lambda *args: calls.append(args))
    page = core.rules_page_data(db, PROJ, EXP, deadline=time.monotonic(), viewer_user_id=WRITER_B, editor=_editor())
    assert not calls and page["card"] == {"unavailable": True}


@pytest.mark.parametrize("slow", ["team", "personal"])
def test_optional_writer_card_timeout_preserves_rules(http, db, writer_card, monkeypatch, slow):
    import deskcore.app as app
    monkeypatch.setattr(app, "_VIEW_TIMEOUT", 1.5)
    monkeypatch.setattr(app, "_VIEW_RULES_USE_MARGIN", 1.0)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    target, name = (core, "_ctx_read") if slow == "team" else (core.cardprefs, "page")
    original = getattr(target, name)

    def delayed(*args):
        started.set()
        try:
            release.wait(5)
            return original(*args)
        finally:
            finished.set()

    monkeypatch.setattr(target, name, delayed)
    try:
        response = http.get(f"/v/{_v4()}")
        assert started.is_set() and response.status_code == 200
        assert "这次没读到背景卡" in response.text and "写手乙的个人规则" in response.text
    finally:
        release.set()
        assert finished.wait(5)


def test_writer_card_escapes_html_and_requires_enabled_signed_view(http, db, writer_card, monkeypatch):
    assert _card_post(http, db, "card_change", "背景", "甲<乙 & 丙>丁") == "card_saved"
    token = _v4()
    rendered = http.get(f"/v/{token}").text
    assert "甲&lt;乙 &amp; 丙&gt;丁" in rendered and "甲<乙" not in rendered
    page = _my_card_page(db)
    assert _post(http, _v3(), op="card_add", stamp=page["stamp"], text="新内容").status_code == 404
    monkeypatch.setenv("DESKCORE_CONTEXT_CARD", "0")
    assert "背景卡（只对你）" not in http.get(f"/v/{token}").text
    assert _post(http, token, op="card_add", stamp=page["stamp"], text="新内容").headers["location"].endswith("r=off")
    assert len(db.rows["rule_edits"]) == 1
