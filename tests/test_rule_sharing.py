"""写手把自己的规则分享给同事、同事只对自己关掉(2026-12-28, docs/deskcore.md §3.69; deskcore/sharing.py)。

钉住:
  1. 页面上选「分享给同事」: 同项目的同事下一批就带, 标着谁分享的、管写内容还是写评论; 只作建议; 能收回来、能撤;
  2. 分享不出去的: 所有项目通用的、试用的、那个项目已经有一条一样的团队规则的;
  3. 分享之前自己改的那几次, 同事在「最近改过的」里看不到;
  4. 只对自己关掉: 自己的简报、写评论都不带, 同事照带; 不进留痕; 硬约束、自己的、别人私有的关不了; 读不到时一条不少带;
  5. 谁能改哪一条: 分享的只有分享的人, 原来那些软的谁都行, 硬约束和所有项目通用的只有管理员; 核过之后变成硬约束的库里拒;
  6. 对话里四样一样能做, 拒的时候说清为什么、能怎么做; 再记一次分享过的那句不另记一条;
  7. 自己的规则先占名额, 同事分享得再多也挤不掉;
  8. 全队共用一个身份的没有这回事。
所有文本都是合成的。
"""
from __future__ import annotations

import json

import pytest

from deskcore import core, identity, mywriting as mw, sharing, store, styleprefs as sp, viewpage
from tests.test_my_writing import PROJ_2, R_2, SAME, _go, _own, db                                                                # noqa: F401
from tests.test_rule_state_chat_log import _PgError, _fake_027
from tests.test_rules_page_edit import (ADMIN, KEY_A, KEY_ADMIN, KEY_B, NAME_B, PROJ, PROJ_ELSE, R_A, R_B, R_B_TRIAL, R_G_B, R_G_TEAM,
                                        R_TEAM, TEAM, WRITER_A, WRITER_B, _forms, _fp, _keys, _post, _rid, _rule, _set_rule, _v3, _v4, env,
                                        http)                                                                        # noqa: F401
from tests.test_writer_facing_text import FORBIDDEN

NAME_A = "示例写手甲"
MINE_TEXT = "写手乙的个人规则"
R_NEW = _rid(51)


def _row(db, mid=R_B) -> dict:
    return next(r for r in db.rows["memories"] if r["id"] == mid)


def _share(db, http, **kw) -> str:
    return _go(http, "rule_save", text=MINE_TEXT, aim="team", p=[PROJ, PROJ_2], **{**_own(db), **kw})


def _page(http, user=WRITER_A, raw=KEY_A) -> str:
    return http.get(f"/v/{_v4(user=user, raw=raw)}").text


def _brief(db, uid) -> str:
    out = core.build_writing_brief(db, PROJ, user_id=uid, team_id=TEAM)
    return out["p0"] + out["p1"]


def _chat(db, mid, action, *, uid=WRITER_B, raw=KEY_B, admin=False, **kw):
    db.rpc_impl["deskcore_rule_set_state"] = _fake_027(db)
    return core.set_rule_state(db, mid, action, user_id=uid, team_id=TEAM, team_rule_admin=admin, by_name="示例", by_key=_fp(raw), **kw)


def _ledger(db, uid, mid=R_B) -> dict:
    return {r["memory_id"]: r for r in core.my_rules(db, PROJ, user_id=uid, team_id=TEAM, team_rule_admin=False)["rules"]}[mid]


# ── 1 · 分享、收回、撤 ──────────────────────────────────────────────────────

def test_a_shared_rule_reaches_colleagues_at_once_with_the_sharers_name(db, http):
    assert MINE_TEXT not in _brief(db, WRITER_A) and MINE_TEXT not in _page(http)
    assert _share(db, http) == "own_saved"
    row = _row(db)
    assert (row["layer"], row["severity"], row["user_id"], row["status"]) == ("team", "soft", WRITER_B, "confirmed")
    assert MINE_TEXT in _brief(db, WRITER_A) and MINE_TEXT in _brief(db, WRITER_B)
    page = _page(http)
    assert f"{NAME_B}分享的 · 管内容" in page and _forms(page)[R_B]["op"] == "off_me"
    assert viewpage.EDIT_MUTE_ALL_LABEL not in page.split(MINE_TEXT)[1].split("</article>")[0], "对大家停用只有分享的人有"
    mine = _page(http, WRITER_B, KEY_B).split("<h2>我的写法</h2>")[1].split("<h2>")[0]
    assert MINE_TEXT in mine and '<span class="chip mine">已分享</span>' in mine, "分享了还在「我的写法」里"


def test_what_the_writer_said_stays_with_the_writer(db, http, monkeypatch):
    """录规则时说的那句原话: 分享之后只有他自己看得到, 台账、页面都不给别人, 也不说成「当时没有记」。"""
    said = "这个客户上次为标题发过火"
    _row(db)["source_feedback"] = core.RULE_SAID_PREFIX + said
    _row(db, R_TEAM)["source_feedback"] = core.RULE_SAID_PREFIX + "负责人的原话"
    assert _share(db, http) == "own_saved"
    assert _ledger(db, WRITER_B)["user_said"] == said and said in _page(http, WRITER_B, KEY_B)
    for uid, raw in ((WRITER_A, KEY_A), (ADMIN, KEY_ADMIN)):
        got, page = _ledger(db, uid), _page(http, uid, raw)
        assert "user_said" not in got and got["user_said_private"] is True and said not in json.dumps(got, ensure_ascii=False)
        assert said not in page and viewpage.SAID_MISSING not in page.split(MINE_TEXT)[1].split("</article>")[0]
        assert _ledger(db, uid, R_TEAM)["user_said"] == "负责人的原话", "原来的团队规则照旧给"
    keys = _keys()
    keys.pop(KEY_B)
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps(keys, ensure_ascii=False))
    assert "user_said" not in _ledger(db, WRITER_A), "分享的人走了也不给"
    _row(db)["source_feedback"] = "deskcore"
    assert "user_said_private" not in _ledger(db, WRITER_A) and viewpage.SAID_MISSING in _page(http), "本来就没记的照实说"


@pytest.mark.parametrize("text, used", [("评论里不发表情", "写评论"), ("标题带一个数字", "写内容")])
def test_the_name_tag_says_what_the_rule_is_for(db, http, text, used):
    assert _go(http, "rule_add", text=text, aim="team", p=PROJ) == "own_saved"
    got = {r["content"]: r for r in core.my_rules(db, PROJ, user_id=WRITER_A, team_id=TEAM, team_rule_admin=False)["rules"]}[text]
    assert (got["shared_by"], got["used_for"], got["editable"], got["layer"]) == (NAME_B, used, False, "team")
    assert f"{NAME_B}分享的 · {viewpage._USED_FOR[used]}" in _page(http)
    assert core._rule_used_for({"content": text, "severity": "hard"}, {}) == "写内容和写评论", "硬约束两边都带"


def test_it_can_be_taken_back_and_the_share_can_be_undone(db, http):
    _share(db, http)
    assert _go(http, "rule_save", text=MINE_TEXT, aim="me", p=[PROJ, PROJ_2], **_own(db)) == "own_saved"
    assert _row(db)["layer"] == "personal" and MINE_TEXT not in _brief(db, WRITER_A)
    _set_rule(db, R_B, severity="hard")
    _share(db, http)
    edit = max(r["id"] for r in db.rows["rule_edits"])
    assert _go(http, "own_undo", edit_id=edit) == "undone"
    assert (_row(db)["layer"], _row(db)["severity"]) == ("personal", "hard"), "连原来的必须守一起回来"
    log = [(r["action"], r["before"]["layer"], r["after"]["layer"]) for r in db.rows["rule_edits"] if r["memory_id"] == R_B]
    assert log == [("text", "personal", "team"), ("text", "team", "personal"), ("text", "personal", "team"), ("text", "team", "personal")]
    shown = _page(http, WRITER_B, KEY_B)
    assert "分享给同事" in shown and "收回来自己用" in shown


def test_what_cannot_be_shared(db, http):
    before = json.dumps(db.rows["memories"], sort_keys=True)
    assert _go(http, "rule_save", text="所有项目都这样写", aim="team", **_own(db, R_G_B)) == "own_wide"
    assert _go(http, "rule_save", text="写手乙试用的个人规则", aim="team", p=PROJ, **_own(db, R_B_TRIAL)) == "own_trial"
    assert _go(http, "rule_add", text="团队规则一条。", aim="team", p=PROJ) == "own_shared"
    assert _go(http, "rule_add", text=SAME, aim="hard", p=PROJ) == "bad" == _go(http, "rule_add", text=SAME, aim="", p=PROJ)
    assert json.dumps(db.rows["memories"], sort_keys=True) == before and not db.rows["rule_edits"]
    assert 'value="team"' not in _page(http, WRITER_B, KEY_B).split("所有项目通用的规则")[1].split("</article>")[0]


def test_two_writers_cannot_share_the_same_line_twice(db, http):
    _share(db, http)
    assert _go(http, "rule_add", raw=KEY_A, user=WRITER_A, text=MINE_TEXT + "。", aim="team", p=PROJ) == "own_shared"
    assert _go(http, "rule_add", raw=KEY_A, user=WRITER_A, text=MINE_TEXT, aim="me", p=PROJ) == "own_saved", "自己另记一条不拦"


# ── 3 · 同事看不到分享之前的改动 ─────────────────────────────────────────────

def test_colleagues_do_not_see_what_was_changed_before_sharing(db, http):
    assert _go(http, "rule_save", text="私下试过的写法", aim="must", p=[PROJ, PROJ_2], **_own(db)) == "own_saved"
    _post(http, _v4(), op="mute", memory_id=R_B, seen_status="confirmed")
    _post(http, _v4(), op="unmute", memory_id=R_B, seen_status="confirmed", seen_muted_until=_row(db)["muted_until"])
    _share(db, http, **_own(db))
    seen = core.rules_page_data(db, PROJ, 2000000000, viewer_user_id=WRITER_A, editor=identity.caller_for_key_fp(_fp(KEY_A)))
    assert [r["what"] for r in seen["recent"]["rows"] if r["mid8"] == R_B[:8]] == [["share"]]
    assert "私下试过的写法" not in _page(http)


# ── 4 · 只对自己关掉 ─────────────────────────────────────────────────────────

def test_off_for_me_changes_my_brief_only_and_leaves_no_trace(db, http):
    _share(db, http)
    n = len(db.rows["rule_edits"])
    off = lambda op: _go(http, op, raw=KEY_A, user=WRITER_A, memory_id=R_B, seen_status="confirmed")      # noqa: E731
    assert off("off_me") == "off_me" and off("off_me") == "noop"
    assert MINE_TEXT not in _brief(db, WRITER_A) and MINE_TEXT in _brief(db, WRITER_B)
    assert _forms(_page(http))[R_B]["op"] == "on_me" and core.RULE_OFF_FOR_ME in _page(http)
    assert _ledger(db, WRITER_A)["state"] == core.RULE_OFF_FOR_ME and _ledger(db, WRITER_B)["state"] == "生效中"
    assert off("on_me") == "on_me" and MINE_TEXT in _brief(db, WRITER_A)
    assert len(db.rows["rule_edits"]) == n and _row(db)["muted_until"] is None


def test_read_only_pages_also_say_it_is_turned_off(db, http, monkeypatch):
    """只读的链接、改规则的开关关着时: 关掉的照样不带, 页面不能说成生效中; 只多读这一样, 读不到页面照出。"""
    _share(db, http)
    assert _go(http, "off_me", raw=KEY_A, user=WRITER_A, memory_id=R_B, seen_status="confirmed") == "off_me"
    row = lambda page: page.split(MINE_TEXT)[1].split("</article>")[0]                                    # noqa: E731
    v3 = lambda user: http.get(f"/v/{_v3(user=user)}").text                                               # noqa: E731
    assert core.RULE_OFF_FOR_ME in row(v3(WRITER_A)) and core.RULE_OFF_FOR_ME not in row(v3(WRITER_B))
    monkeypatch.setenv("DESKCORE_RULES_PAGE_EDIT", "off")
    assert core.RULE_OFF_FOR_ME in row(_page(http)) and "<form" not in _page(http)
    entry = {"memory_id": R_B, "content": MINE_TEXT, "state": core.RULE_OFF_FOR_ME}
    assert core._rule_copy_line(entry).startswith("把我关掉的这条规则重新打开(编号 ")
    monkeypatch.setattr(sp, "load", lambda *a: (_ for _ in ()).throw(RuntimeError("读不到")))
    assert core.RULE_OFF_FOR_ME not in row(v3(WRITER_A))


def test_a_comment_rule_turned_off_is_not_given_when_writing_comments(db, http):
    assert _go(http, "rule_add", text="评论里不发表情", aim="team", p=PROJ) == "own_saved"
    mid = next(r["id"] for r in db.rows["memories"] if r["content"] == "评论里不发表情")
    given = lambda uid: [r["content"] for r in store.shared_memories(db, PROJ, uid, team_id=TEAM)[1]]      # noqa: E731
    assert _go(http, "off_me", raw=KEY_A, user=WRITER_A, memory_id=mid) == "off_me"
    assert "评论里不发表情" not in given(WRITER_A) and "评论里不发表情" in given(WRITER_B)


def test_what_cannot_be_turned_off_for_me(db, http):
    db.rows["memories"].append(_rule(R_NEW, "团队的硬约束", severity="hard"))
    for rid, want in ((R_NEW, "forbidden"), (R_B, "forbidden"), (R_A, "not_found"), (_rid(99), "not_found"), (R_G_TEAM, "off_me")):
        assert _go(http, "off_me", memory_id=rid) == want, rid
    core_off = sp.load(db, PROJ, WRITER_B)[0]["off"]
    assert set(core_off) == {R_G_TEAM}
    assert "团队的硬约束" in _brief(db, WRITER_B)


def test_a_rule_that_became_hard_is_given_even_if_it_was_turned_off(db, http):
    assert _go(http, "off_me", memory_id=R_TEAM) == "off_me" and "团队规则一条" not in _brief(db, WRITER_B)
    _set_rule(db, R_TEAM, severity="hard")
    assert "团队规则一条" in _brief(db, WRITER_B)


def test_when_the_switches_cannot_be_read_nothing_is_dropped(db, http, monkeypatch, caplog):
    assert _go(http, "off_me", memory_id=R_TEAM) == "off_me"
    monkeypatch.setattr(sp, "load", lambda *a: (_ for _ in ()).throw(RuntimeError("团队规则一条")))
    soft = store.shared_memories(db, PROJ, WRITER_B, team_id=TEAM)[1]
    assert "团队规则一条" in [r["content"] for r in soft]
    assert "团队规则一条" not in caplog.text and "RuntimeError" in caplog.text


# ── 5 · 谁能改 ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("row, uid, admin, want", [
    (dict(layer="personal", user_id=WRITER_B), WRITER_B, False, True), (dict(layer="personal", user_id=WRITER_B), WRITER_A, True, False),
    (dict(user_id=WRITER_B), WRITER_B, False, True), (dict(user_id=WRITER_B), WRITER_A, False, False), (dict(user_id=WRITER_B), WRITER_A, True, True),
    (dict(), WRITER_A, False, True), (dict(severity="hard"), WRITER_A, False, False), (dict(severity="hard"), WRITER_A, True, True),
    (dict(scope="global", project_id=None), WRITER_A, False, False), (dict(user_id="离开的写手"), WRITER_A, False, True)])
def test_who_may_change_a_rule(row, uid, admin, want):
    assert sharing.can_manage(_rule(R_NEW, "甲", **row), uid, TEAM, admin) is want


def test_a_leavers_shared_rules_become_ordinary_team_rules(db, http, monkeypatch):
    _share(db, http)
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps(_keys(**{KEY_B: None}), ensure_ascii=False))
    assert sharing.sharer(_row(db), TEAM) is None and "分享的" not in _page(http).split(MINE_TEXT)[1].split("</article>")[0]
    assert _chat(db, R_B, "retire", uid=WRITER_A, raw=KEY_A)["now"]["status"] == "candidate"


def test_the_database_checks_again_that_the_rule_is_still_advice(db, monkeypatch):
    """核的时候是软的, 改之前被管理员设成了硬约束: 替写手带的「管理员」那一位不能让他把硬约束停掉。"""
    real = store.memory_row
    monkeypatch.setattr(store, "memory_row", lambda c, m: dict(real(c, m)))

    def race(args):
        _set_rule(db, R_TEAM, severity="hard")
        return _fake_027(db)(args)
    db.rpc_impl["deskcore_rule_set_state"] = race
    with pytest.raises(ValueError) as got:
        core.set_rule_state(db, R_TEAM, "mute", user_id=WRITER_B, team_id=TEAM, team_rule_admin=False, by_name="示例", by_key=_fp(KEY_B))
    assert str(got.value) == core.RULE_CHAT_CHANGED and _row(db, R_TEAM)["muted_until"] is None


# ── 6 · 对话里 ───────────────────────────────────────────────────────────────

def test_sharing_in_chat_does_the_same_and_says_so_when_it_was_a_must(db):
    _set_rule(db, R_B, severity="hard")
    got = _chat(db, R_B, "share")
    assert (got["layer"], got["changed"]) == ("team", True) and "只作建议" in got["note"]
    assert got["projects"] == ["示例项目一", "示例项目二"], "同一句用在两个项目的, 两边一起(同页面), 分享给了谁要说清"
    assert {(_row(db, i)["layer"], _row(db, i)["severity"]) for i in (R_B, R_2)} == {("team", "soft")}
    assert [(r["via"], r["action"]) for r in db.rows["rule_edits"]] == [("chat", "text")] * 2
    assert _chat(db, R_B, "share")["changed"] is False and len(db.rows["rule_edits"]) == 2
    assert _chat(db, R_B, "unshare")["layer"] == "personal" == _row(db)["layer"]


def test_a_personal_must_is_not_softened_by_taking_back_what_was_never_shared(db):
    _set_rule(db, R_B, severity="hard")
    assert _chat(db, R_B, "unshare")["changed"] is False and _row(db)["severity"] == "hard"


def test_off_for_me_in_chat(db):
    _chat(db, R_B, "share")
    got = _chat(db, R_B, "off_for_me", uid=WRITER_A, raw=KEY_A)
    assert (got["changed"], got["project_id"]) == (True, PROJ) and MINE_TEXT not in _brief(db, WRITER_A)
    assert _chat(db, R_B, "on_for_me", uid=WRITER_A, raw=KEY_A)["changed"] is True
    with pytest.raises(ValueError, match="project_id"):
        _chat(db, R_G_TEAM, "off_for_me")
    assert _chat(db, R_G_TEAM, "off_for_me", project_id=PROJ)["changed"] is True
    with pytest.raises(PermissionError):
        _chat(db, R_G_TEAM, "off_for_me", project_id=PROJ_ELSE)
    with pytest.raises(ValueError, match="mute"):
        _chat(db, R_B, "off_for_me")


@pytest.mark.parametrize("mid, admin_only, words", [(R_B, False, NAME_B), (R_NEW, True, "硬约束"), (R_G_TEAM, True, "所有项目通用")])
def test_a_refusal_says_why_and_what_the_writer_can_do(db, mid, admin_only, words):
    db.rows["memories"].append(_rule(R_NEW, "团队的硬约束", severity="hard"))
    _chat(db, R_B, "share")
    with pytest.raises(PermissionError) as got:
        _chat(db, mid, "mute", uid=WRITER_A, raw=KEY_A)
    said = str(got.value)
    assert words in said and ("off_for_me" in said) == (mid != R_NEW) and not [w for w in FORBIDDEN if w in said]
    if admin_only:
        assert _chat(db, mid, "mute", uid=ADMIN, raw=KEY_ADMIN, admin=True)["now"]["muted_until"]


def test_what_cannot_be_shared_in_chat(db):
    for mid, words in ((R_G_B, "所有项目通用"), (R_B_TRIAL, "试用"), (R_TEAM, "不是用户自己的")):
        with pytest.raises(ValueError, match=words):
            _chat(db, mid, "share")
    with pytest.raises(PermissionError):
        _chat(db, R_A, "share")


def test_recording_a_shared_line_again_adds_no_private_copy(db):
    _chat(db, R_B, "share")
    n = len(db.rows["memories"])
    again = core.record_rule(db, PROJ, MINE_TEXT, user_id=WRITER_B, team_id=TEAM)
    assert (again["layer"], len(db.rows["memories"])) == ("team", n)
    with pytest.raises(core.RuleInputError, match="unshare"):
        core.record_rule(db, PROJ, MINE_TEXT, severity="hard", user_id=WRITER_B, team_id=TEAM)
    assert _row(db)["severity"] == "soft"
    core.record_rule(db, PROJ, MINE_TEXT, user_id=WRITER_A, team_id=TEAM)
    assert len(db.rows["memories"]) == n + 1, "别的写手记的是他自己的"


def test_a_plain_writer_is_pointed_to_sharing_not_to_an_admin(db):
    with pytest.raises(PermissionError) as got:
        core.record_rule(db, PROJ, SAME, layer="team", user_id=WRITER_B, team_id=TEAM, team_rule_admin=False)
    assert "share" in str(got.value) and "不用找负责人" in str(got.value)


# ── 7 · 名额 ─────────────────────────────────────────────────────────────────

def test_my_own_rules_come_first_when_there_is_not_enough_room():
    shared = [_rule(_rid(100 + i), f"同事分享的第 {i} 条", user_id=WRITER_A, frequency=9) for i in range(20)]
    mine = [_rule(_rid(200 + i), f"自己的第 {i} 条", user_id=WRITER_B, layer="personal") for i in range(3)]
    wide = [_rule(_rid(300), "全团队通用的", scope="global", project_id=None)]
    kept = core.select_soft_rules(shared + mine + wide, direction="", cap=5, own=WRITER_B)[0]
    assert {r["content"] for r in kept} >= {r["content"] for r in mine + wide} and len(kept) == 6
    plain = core.select_soft_rules(shared + mine + wide, direction="", cap=5)[0]
    assert not {r["content"] for r in plain} & {r["content"] for r in mine}, "全队共用一个身份的照旧"


# ── 8 · 全队共用一个身份 ─────────────────────────────────────────────────────

def test_a_team_sharing_one_identity_has_none_of_this(db, monkeypatch):
    monkeypatch.setattr(sp, "load", lambda *a: pytest.fail("不该多读这一次"))
    assert "团队规则一条" in [r["content"] for r in store.shared_memories(db, PROJ, TEAM, team_id=TEAM)[1]]
    for action in ("share", "unshare", "off_for_me", "on_for_me", "keep"):
        with pytest.raises(ValueError, match="全队共用"):
            core.set_rule_state(db, R_TEAM, action, user_id=TEAM, team_id=TEAM)
    rules = core.my_rules(db, PROJ, user_id=TEAM, team_id=TEAM)["rules"]
    assert not [r for r in rules if "shared_by" in r or "used_for" in r]


def test_names_come_only_from_personal_keys(monkeypatch):
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps({
        "k-shared-0000000000": {"user_id": TEAM, "name": "共用", "team_id": TEAM}, "k-old-000000000000": {"user_id": WRITER_A, "name": "没有团队"},
        "k-b-00000000000000": {"user_id": WRITER_B, "name": "  写 手\n乙 " + "长" * 60, "team_id": TEAM}}, ensure_ascii=False))
    names = identity.personal_names()
    assert set(names) == {WRITER_B} and names[WRITER_B].startswith("写 手 乙 长") and len(names[WRITER_B]) == 40
    assert sharing.sharer_name("不认识") == sharing.NAMELESS
    monkeypatch.setenv("DESKCORE_KEYS", "{坏的")
    assert identity.personal_names() == {}


def test_everything_the_model_is_told_reads_well():
    said = [core.RULE_NOT_YOURS, core.RULE_HARD_TEAM, core.RULE_GLOBAL_TEAM, core.RULE_OFF_HINT, core.RECORD_TEAM_REFUSED, core.RECORD_SHARED_HARD,
            core.RULE_CHAT_CHANGED, core.MY_RULES_SHARE_NOTE, core.PERSONAL_COMMENT_RULE_NOTE, *core._SHARE_REFUSED.values()]
    assert not [(t, w) for t in said for w in FORBIDDEN if w in t]
    assert mw.CHAT_OPS == ("rule_share", "rule_unshare")
