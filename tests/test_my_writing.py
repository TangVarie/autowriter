"""规定页上的「我的写法」(2026-12-28, docs/deskcore.md §3.68; deskcore/mywriting.py)。

钉住:
  1. 只有自己的: 文风和个人规则都只读、只改这把钥匙的那个人的; 别人的、团队的动不了, 也不出现;
  2. 风格: 改字、加、撤掉、恢复, 一条用在几个项目; 改过的 AI 动不了, 撤掉的回不来; 最后一条也能撤;
  3. 规则: 同一句在几个项目是一条, 存一次一起改; 勾上的补、去掉的删; 所有项目通用的只能改字和删;
  4. 每次改动留痕, 一组几行一起撤; 之后又改过的、别人的、撤过的撤不了; 哪一步没成都退回去;
  5. 页面打开之后变过的不改; 别的项目的专属词、重复的、空的、太长的不收; 自己一个限额, 不占停用恢复的那 30 次;
  6. 和红线冲突只提示; 写手看得到的字过 FORBIDDEN; 库里来的字全转义; 日志里没有正文;
  7. 没读到时照旧样子出, 不显示一份缺了东西的; 全队共用一个身份的没有这一块。
所有文本都是合成的。
"""
from __future__ import annotations

import copy
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from deskcore import core, mywriting as mw, store, styleprefs as sp, viewpage
from tests.test_rules_page_edit import (KEY_A, KEY_B, NAME_B, OUTSIDER, PROJ, PROJ_ELSE, R_A, R_B, R_ELSE, R_G_B, R_TEAM, TEAM,
                                        WRITER_A, WRITER_B, _Db, _PgError, _db, _editor, _fake_set_state, _fake_undo, _fp, _keys, _post, _rid, _rule, _v3,
                                        _v4, env, http)                                    # noqa: F401
from tests.test_writer_facing_text import FORBIDDEN

PROJ_2 = "30000000-0000-4000-8000-000000000003"
PROJ_3 = "30000000-0000-4000-8000-000000000004"
R_2 = _rid(21)
SAME = "标题不超过十八个字"


class _Live(_Db):
    """假库再像真库一点: rule_edits 自己编号, 守 025 的 CHECK 和「一次改动只许撤一次」; 调校笔记按版本存。"""
    fail_on: tuple | None = None

    def _execute(self, q):
        if self.fail_on == (q.table_name, q.op):
            raise _PgError("57014", "合成的报错原文")
        if q.table_name == "rule_edits" and q.op == "insert":
            rows = self.rows["rule_edits"]
            self.calls.append({"table": q.table_name, "op": q.op})
            for row in q.payload if isinstance(q.payload, list) else [q.payload]:
                b, a, act = row["before"], row["after"], row["action"]
                ok = (act in ("create", "text", "delete", "restore", "state") and not any("embedding" in x for x in (b, a) if x)
                      and (act != "create" or b is None) and (act not in ("create", "restore") or a)
                      and (act != "delete" or (b and a is None)) and (act != "text" or (a and b)) and row["by_key"] and row["by_name"])
                if not ok:
                    raise _PgError("23514", "合成的报错原文")
                if row.get("undoes") is not None and any(r.get("undoes") == row["undoes"] for r in rows):
                    raise _PgError("23505", "合成的报错原文")
            for row in q.payload if isinstance(q.payload, list) else [q.payload]:
                rows.append({"undoes": None, "created_at": datetime.now(timezone.utc).isoformat(), **copy.deepcopy(row),
                             "id": max((r["id"] for r in rows), default=0) + 1})
            return type("R", (), {"data": [], "count": 0})()
        if q.table_name == "memories" and q.op == "insert":
            ids = {r["id"] for r in self.rows["memories"]}
            for r in q.payload if isinstance(q.payload, list) else [q.payload]:
                r.setdefault("id", str(uuid.uuid4()))                        # 库里的默认值
            if any(r["id"] in ids for r in (q.payload if isinstance(q.payload, list) else [q.payload])):
                raise _PgError("23505", "合成的报错原文")
        return super()._execute(q)


def _cas(db):
    n = {"n": 0}

    def impl(args):
        rows = db.rows.setdefault("user_calibration_notes", [])
        row = next((r for r in rows if (r["project_id"], r["user_id"]) == (args["_project_id"], args["_user_id"])), None)
        if (row or {}).get("updated_at") != args["_expected_updated_at"]:
            return []
        assert args["_notes"].strip() and args["_edit_ids"] == [] and args.get("_team_id") == TEAM
        n["n"] += 1
        new = {"project_id": args["_project_id"], "user_id": args["_user_id"], "notes": args["_notes"],
               "updated_at": (datetime(2027, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=n["n"])).isoformat()}
        row.update(new) if row else rows.append(new)
        return [{"revision": new["updated_at"], "edits_absorbed": 0}]
    return impl


@pytest.fixture()
def db(monkeypatch):
    import deskcore.app as A
    d = _Live(rows=_db().rows)
    d.rpc_impl = {"deskcore_rule_set_state": _fake_set_state(d), "deskcore_rule_undo": _fake_undo(d), "deskcore_save_style_cas": _cas(d)}
    d.rows["projects"][0]["name"] = "示例项目一"
    d.rows["projects"] += [
        {"id": PROJ_2, "name": "示例项目二", "brand": "示例牌", "owner_id": TEAM, "default_params": "{}"},
        {"id": PROJ_3, "name": "示例项目三", "brand": "戊牌", "owner_id": TEAM, "default_params": {"isolation_terms": ["戊牌面霜"]}}]
    d.rows["memories"] += [_rule(R_2, "写手乙的个人规则。", user_id=WRITER_B, layer="personal", severity="hard", project_id=PROJ_2)]
    d.rows["batches"] = [{"id": "b1", "project_id": PROJ_3, "user_id": WRITER_B, "created_at": datetime.now(timezone.utc).isoformat()}]
    d.rows["user_calibration_notes"] = [
        {"project_id": PROJ, "user_id": WRITER_B, "notes": "少用感叹号\n结尾不升华", "updated_at": "2026-12-01T00:00:00+00:00"},
        {"project_id": PROJ, "user_id": WRITER_A, "notes": "写手甲的私密风格", "updated_at": "2026-12-01T00:00:00+00:00"}]
    monkeypatch.setattr(A, "_view_client", lambda: d)
    monkeypatch.setattr(core, "_embed_own_rules", lambda uid: None)
    monkeypatch.setattr(core, "_ctx_memo", {})
    return d


def _mine(db, raw=KEY_B, user=WRITER_B, project=PROJ) -> dict:
    return core.rules_page_data(db, project, 2000000000, viewer_user_id=user, editor=_editor(raw))["mine"]


def _go(http, op, *, raw=KEY_B, user=WRITER_B, project=PROJ, **form) -> str:
    if op in ("rule_add", "rule_save"):
        form.setdefault("aim", "me")                          # 页面上那一格默认点着「自己用」
    return _post(http, _v4(user=user, raw=raw, project=project), op=op, **form).headers["location"].split("?r=")[1]


def _style(db, text) -> dict:
    x = next(x for x in _mine(db)["style"] if x["text"] == text)
    return {"key": x["key"], "seen": x["seen"]}


def _own(db, mid=R_B) -> dict:
    x = _mine(db)["rules"][mid]
    return {"key": x["id"], "seen": x["seen"]}


def _notes(db, project=PROJ, user=WRITER_B) -> str | None:
    return next((r["notes"] for r in db.rows["user_calibration_notes"] if (r["project_id"], r["user_id"]) == (project, user)), None)


def _rules(db, user=WRITER_B) -> dict:
    """{项目: [规则原文]}, 这个人名下的(来历那一行不算)。"""
    out: dict = {}
    for r in db.rows["memories"]:
        if r["user_id"] == user and r["layer"] == "personal" and r.get("memory_type", "rule") == "rule":
            out.setdefault(r["project_id"], []).append(r["content"])
    return out


def _log(db) -> list[dict]:
    return [r for r in db.rows["rule_edits"] if mw.OP_KEY in ((r["after"] or r["before"]) or {})]


# ── 1 · 只有自己的 ───────────────────────────────────────────────────────────

def test_the_section_lists_only_the_writers_own_style_and_rules(db, http):
    got = _mine(db)
    assert [x["text"] for x in got["style"]] == ["少用感叹号", "结尾不升华"]
    assert got["rules"][R_B]["projects"] == sorted([PROJ, PROJ_2]) and got["rules"][R_G_B]["global"] is True
    assert not {R_A, R_TEAM, R_ELSE, R_2} & set(got["rules"])
    assert [p["name"] for p in got["projects"]] == ["示例项目一", "示例项目三", "示例项目二"], "这一页的在前, 别的团队的不在里面"
    page = http.get(f"/v/{_v4()}").text
    mine, rest = page.split("<h2>我的写法</h2>", 1)[1].split("<h2>硬约束", 1)
    assert "写手乙的个人规则" in mine and "写手乙所有项目通用的规则" in mine and "少用感叹号" in mine
    assert "写手乙的个人规则" not in rest.split("<div class=\"rest\">")[0], "不在两处各列一遍"
    assert "写手甲" not in page and "写手甲" not in json.dumps(got, ensure_ascii=False)
    assert "我的写法" not in http.get(f"/v/{_v3()}").text


@pytest.mark.parametrize("mid", [R_A, R_TEAM, R_ELSE, R_2, _rid(99)])
def test_rules_that_are_not_mine_on_this_page_cannot_be_touched(db, http, mid):
    before = copy.deepcopy(db.rows["memories"])
    for op in ("rule_save", "rule_drop", "rule_drop_all"):
        assert _go(http, op, key=mid, seen=_own(db)["seen"], text="改掉", p=PROJ) == "own_stale"
    assert db.rows["memories"] == before and not db.rows["rule_edits"]


def test_another_writer_with_the_same_words_is_left_alone(db, http):
    db.rows["memories"].append(_rule(_rid(30), "写手乙的个人规则", user_id=WRITER_A, layer="personal"))
    assert _go(http, "rule_drop_all", **_own(db)) == "rule_dropped"
    assert _rules(db, WRITER_A)[PROJ] == ["写手甲的私密个人规则", "写手乙的个人规则"] and PROJ_2 not in _rules(db)


# ── 2 · 风格 ─────────────────────────────────────────────────────────────────

def test_editing_a_style_line_makes_it_mine_and_keeps_its_place(db, http):
    assert _go(http, "style_save", text="- 一个感叹号都不用 ", p=PROJ, **_style(db, "少用感叹号")) == "own_saved"
    assert _notes(db) == "一个感叹号都不用\n结尾不升华"
    meta = sp.load(db, PROJ, WRITER_B)[0]
    assert sp.mine(_notes(db), meta) == ["一个感叹号都不用"]
    assert sp.learned(_notes(db), "少用感叹号\n结尾不升华", meta, [], datetime.now(timezone.utc))["notes"] == "结尾不升华\n一个感叹号都不用"
    assert _notes(db, user=WRITER_A) == "写手甲的私密风格"


def test_a_style_line_can_serve_several_projects_at_once(db, http):
    assert _go(http, "style_save", text="少用感叹号", p=[PROJ, PROJ_2], **_style(db, "少用感叹号")) == "own_saved"
    assert _notes(db, PROJ_2) == "少用感叹号"
    assert _go(http, "style_save", text="不用感叹号", p=[PROJ_2, PROJ_3], **_style(db, "少用感叹号")) == "own_saved"
    assert (_notes(db), _notes(db, PROJ_2), _notes(db, PROJ_3)) == ("结尾不升华", "不用感叹号", "不用感叹号")


def test_taking_a_line_away_and_bringing_it_back(db, http):
    assert _go(http, "style_drop", **_style(db, "少用感叹号")) == "style_dropped"
    got = _mine(db)
    assert _notes(db) == "结尾不升华" and [x["text"] for x in got["removed"]] == ["少用感叹号"]
    assert "撤掉的 1 条" in http.get(f"/v/{_v4()}").text
    assert _go(http, "style_back", key=got["removed"][0]["key"]) == "own_saved"
    assert _notes(db) == "结尾不升华\n少用感叹号" and not _mine(db)["removed"]
    assert _go(http, "style_back", key=got["removed"][0]["key"]) == "own_stale"


def test_the_last_line_can_go_too_and_everywhere_at_once(db, http):
    _go(http, "style_save", text="少用感叹号", p=[PROJ, PROJ_2], **_style(db, "少用感叹号"))
    assert _go(http, "style_drop_all", **_style(db, "少用感叹号")) == "style_dropped"
    assert _notes(db) == "结尾不升华" and _notes(db, PROJ_2) is None
    assert _go(http, "style_add", text="评论：说细节", p=PROJ_2) == "own_saved" and _notes(db, PROJ_2) == "评论：说细节"


def test_a_project_holds_a_limited_number_of_lines(db, http):
    lines = [f"第{i}条写法是这样的{chr(0x4e00 + i * 37)}" for i in range(sp.LINES_MAX)]
    db.rows["user_calibration_notes"][0]["notes"] = "\n".join(lines)
    assert _go(http, "style_add", text="再加一条", p=PROJ) == "own_full"
    assert _go(http, "style_save", text="改这一条", p=PROJ, **_style(db, lines[0])) == "own_saved"


def test_a_note_saved_elsewhere_in_between_is_not_overwritten(db, http):
    real, hit = db.rpc_impl["deskcore_save_style_cas"], {"n": 0}

    def racing(args):
        hit["n"] += 1
        if hit["n"] == 1:
            db.rows["user_calibration_notes"][0].update(notes="少用感叹号\n结尾不升华\n别的对话刚加的", updated_at="2026-12-02T00:00:00+00:00")
        return real(args)
    db.rpc_impl["deskcore_save_style_cas"] = racing
    assert _go(http, "style_drop", **_style(db, "少用感叹号")) == "style_dropped"
    assert _notes(db) == "结尾不升华\n别的对话刚加的" and hit["n"] == 2


# ── 3 · 规则 ─────────────────────────────────────────────────────────────────

def test_one_save_changes_every_copy_adds_the_new_and_drops_the_unticked(db, http, env):
    assert _go(http, "rule_save", text=SAME, aim="must", p=[PROJ, PROJ_3], **_own(db)) == "own_saved"
    got = _rules(db)
    assert SAME in got[PROJ] and got[PROJ_3] == [SAME] and PROJ_2 not in got
    new = next(r for r in db.rows["memories"] if r["project_id"] == PROJ_3 and r["content"] == SAME)
    assert (new["layer"], new["status"], new["severity"], new["user_id"], new["scope"]) == ("personal", "confirmed", "hard", WRITER_B, "project")
    changed = next(r for r in db.rows["memories"] if r["id"] == R_B)
    assert changed["embedding"] is None, "字变了, 旧向量不留"
    assert {a[1] for a, _k in env} == {PROJ, PROJ_2, PROJ_3}, "变了的几个项目都补编"


def test_a_new_rule_goes_to_every_ticked_project(db, http):
    assert _go(http, "rule_add", text=" 每段最多三行 \r\n\r\n 一段一件事 ", p=[PROJ, PROJ_2]) == "own_saved"
    rows = [r for r in db.rows["memories"] if r["content"] == "每段最多三行\n一段一件事"]
    assert {r["project_id"] for r in rows} == {PROJ, PROJ_2} and {r["severity"] for r in rows} == {"soft"}
    page = http.get(f"/v/{_v4()}").text
    assert "每段最多三行<br>一段一件事" in page


def test_a_rule_can_be_dropped_here_only_or_everywhere(db, http):
    assert _go(http, "rule_drop", **_own(db)) == "rule_dropped"
    assert "写手乙的个人规则" not in _rules(db)[PROJ] and _rules(db)[PROJ_2] == ["写手乙的个人规则。"]


def test_a_rule_for_all_projects_changes_words_and_strength_only(db, http):
    assert _go(http, "rule_save", text="所有项目都这样写", p=PROJ_2, **_own(db, R_G_B)) == "own_saved"
    row = next(r for r in db.rows["memories"] if r["id"] == R_G_B)
    assert (row["content"], row["scope"], row["project_id"]) == ("所有项目都这样写", "global", None)
    assert _log(db)[0]["project_id"] is None
    assert _go(http, "rule_drop", **_own(db, R_G_B)) == "rule_dropped" and None not in _rules(db)


def test_a_muted_copy_stays_muted_when_its_words_change(db, http):
    until = "2099-01-05T00:00:00+00:00"
    next(r for r in db.rows["memories"] if r["id"] == R_B)["muted_until"] = until
    _go(http, "rule_save", text=SAME, aim="must", p=[PROJ, PROJ_2], **_own(db))
    assert next(r for r in db.rows["memories"] if r["id"] == R_B)["muted_until"] == until


@pytest.mark.parametrize("text, words, code", [
    ("禁止使用「小娃娃」", ["小娃娃"], "own_saved"), ("禁止使用「小娃娃」和「宝贝」", ["小娃娃", "宝贝"], "own_saved"),
    ("孩子就写妹妹", None, "own_unchecked"), ("标题必须使用「宝贝」", None, "own_unchecked"), ("标题里禁止使用「小娃娃」「宝贝」", None, "own_unchecked"),
    ("禁止使用别的叫法，「小娃娃」「宝贝」可以", None, "own_unchecked")])
def test_the_word_check_follows_the_new_words(db, http, text, words, code):
    row = next(r for r in db.rows["memories"] if r["id"] == R_B)
    row.update(content="禁止使用「小娃娃」「宝贝」", rule_kind="forbidden_word", rule_payload={"words": ["小娃娃", "宝贝"], "where": ["title", "body"]})
    assert _go(http, "rule_save", text=text, aim="must", p=PROJ, **_own(db)) == code
    row = next(r for r in db.rows["memories"] if r["id"] == R_B)
    assert (row["rule_payload"] or {}).get("words") == words and (row["rule_kind"] is None) == (words is None)


# ── 4 · 留痕和撤销 ───────────────────────────────────────────────────────────

def _undo_ids(http) -> list[str]:
    return re.findall(r'value="own_undo"><input type="hidden" name="edit_id" value="(\d+)"', http.get(f"/v/{_v4()}").text)


def test_one_undo_takes_back_the_whole_save(db, http):
    before = copy.deepcopy(db.rows["memories"])
    _go(http, "rule_save", text=SAME, aim="me", p=[PROJ, PROJ_3], **_own(db))
    assert sorted(r["action"] for r in _log(db)) == ["create", "delete", "text"] and len({(r["after"] or r["before"])[mw.OP_KEY] for r in _log(db)}) == 1
    assert {(r["by_name"], r["by_key"], r["via"]) for r in _log(db)} == {(NAME_B, _fp(KEY_B), "page")}
    ids = _undo_ids(http)
    assert len(ids) == 1, "一次提交在「最近改过的」里是一行"
    assert "改字、改了软硬、改了用在哪些项目" in http.get(f"/v/{_v4()}").text
    assert _go(http, "own_undo", edit_id=ids[0]) == "undone"
    drop = lambda rows: sorted(({k: v for k, v in r.items() if k in mw._RULE_COLS and k not in ("source_batch_id", "expires_at")}   # noqa: E731
                                for r in rows if r.get("memory_type") == "rule"), key=lambda r: r["id"])
    assert drop(db.rows["memories"]) == drop(before)
    assert _go(http, "own_undo", edit_id=ids[0]) == "already_undone" and not _undo_ids(http)
    assert "撤销 · " in http.get(f"/v/{_v4()}").text


def test_a_dropped_rule_shows_in_the_recent_list_and_comes_back(db, http):
    _go(http, "rule_drop_all", **_own(db))
    page = http.get(f"/v/{_v4()}").text
    recent = page.split("<h2>最近改过的</h2>", 1)[1]
    assert "删除" in recent and "写手乙的个人规则" in recent
    assert _go(http, "own_undo", edit_id=_undo_ids(http)[0]) == "undone"
    assert "写手乙的个人规则" in _rules(db)[PROJ] and _rules(db)[PROJ_2] == ["写手乙的个人规则。"]
    assert {r["id"] for r in db.rows["memories"]} >= {R_B, R_2}, "找回来的还是原来那两条"


def test_a_later_change_blocks_the_undo_and_then_unblocks_nothing_else(db, http):
    _go(http, "rule_save", text=SAME, aim="must", p=[PROJ, PROJ_2], **_own(db))
    first = _undo_ids(http)[0]
    _go(http, "rule_save", text="又改了一次的规则", aim="must", p=[PROJ, PROJ_2], **_own(db))
    assert first not in _undo_ids(http) and len(_undo_ids(http)) == 1
    assert _go(http, "own_undo", edit_id=first) == "changed_again"


@pytest.mark.parametrize("op, form", [("rule_add", {}), ("rule_save", {})])
def test_a_rule_switched_off_since_is_not_undone(db, http, op, form):
    """新加(或改字)之后又停用了: 撤销会把停用一起抹掉, 所以不撤, 页面上也不再给「撤销」(同 deskcore_rule_undo)。"""
    _go(http, op, text="刚写的一条规则", aim="must", p=[PROJ, PROJ_2], **(_own(db) if op == "rule_save" else {}))
    rid = next(r["id"] for r in db.rows["memories"] if r["content"] == "刚写的一条规则" and r["project_id"] == PROJ)
    n = _undo_ids(http)[0]
    assert _post(http, _v4(), op="mute", memory_id=rid, seen_status="confirmed", seen_muted_until="").headers["location"].endswith("r=muted")
    before = copy.deepcopy(db.rows["memories"])
    assert n not in _undo_ids(http) and _go(http, "own_undo", edit_id=n) == "changed_again"
    assert db.rows["memories"] == before


def test_a_rule_changed_outside_the_log_is_not_undone(db, http):
    _go(http, "rule_add", text="刚写的一条规则", p=PROJ)
    row = next(r for r in db.rows["memories"] if r["content"] == "刚写的一条规则")
    row["muted_until"] = "2099-01-05T00:00:00+00:00"
    assert _go(http, "own_undo", edit_id=_undo_ids(http)[0]) == "changed_again" and row in db.rows["memories"]


@pytest.mark.parametrize("op", ["rule_add", "rule_save", "rule_drop_all"])
def test_nothing_is_undone_in_a_project_that_left_the_team(db, http, op):
    if op != "rule_drop_all":
        _go(http, op, text="刚写的一条规则", p=[PROJ, PROJ_2], **(_own(db) if op == "rule_save" else {}))
    else:
        _go(http, op, **_own(db))
    n = _undo_ids(http)[0]
    next(p for p in db.rows["projects"] if p["id"] == PROJ_2)["owner_id"] = "10000000-0000-4000-8000-0000000000ff"
    before = copy.deepcopy(db.rows["memories"])
    assert _go(http, "own_undo", edit_id=n) == "moved" and db.rows["memories"] == before


@pytest.mark.parametrize("long", [False, True])
@pytest.mark.parametrize("op", ["rule_save", "rule_drop", "rule_drop_all"])
def test_two_saves_at_once_never_overwrite_each_other(db, http, monkeypatch, op, long):
    """两次提交都在对方写之前读完: 后写的那次不许盖掉、删掉先写的, 也不许多留一行痕(不然先写的那次撤不了)。"""
    if long:
        next(r for r in db.rows["memories"] if r["id"] == R_B)["content"] = "很长的100%_规则\\" + "一二三四五" * 150
    form, read = _own(db), copy.deepcopy(mw._own_rules(db, WRITER_B))
    assert _go(http, "rule_save", text="先存的这一句", p=[PROJ], **form) == "own_saved"
    rules, log = copy.deepcopy(db.rows["memories"]), copy.deepcopy(_log(db))
    with monkeypatch.context() as m:
        m.setattr(mw, "_own_rules", lambda *_a: copy.deepcopy(read))
        assert _go(http, op, text="后存的那一句", p=[PROJ, PROJ_3], **form) == "own_stale"
    assert db.rows["memories"] == rules and _log(db) == log
    assert _go(http, "own_undo", edit_id=_undo_ids(http)[0]) == "undone"


def test_pressing_save_twice_makes_one_rule(db, http, monkeypatch):
    read = copy.deepcopy(mw._own_rules(db, WRITER_B))
    assert _go(http, "rule_add", text="连点两下的一条", p=[PROJ, PROJ_2]) == "own_saved"
    with monkeypatch.context() as m:
        m.setattr(mw, "_own_rules", lambda *_a: copy.deepcopy(read))
        assert _go(http, "rule_add", text="连点两下的一条", p=[PROJ, PROJ_2]) == "own_dup"
    assert all(_rules(db)[p].count("连点两下的一条") == 1 for p in (PROJ, PROJ_2))
    # 改成别的话以后, 原来那句还能再加一条
    mid = next(r["id"] for r in db.rows["memories"] if r["content"] == "连点两下的一条" and r["project_id"] == PROJ)
    assert _go(http, "rule_save", text="改成了另一句", p=[PROJ, PROJ_2], **_own(db, mid)) == "own_saved"
    assert _go(http, "rule_add", text="连点两下的一条", p=[PROJ]) == "own_saved"
    assert {"连点两下的一条", "改成了另一句"} <= set(_rules(db)[PROJ])


@pytest.mark.parametrize("text,kind,payload,copied,code", [
    ("正文必须提及完整产品名", "required_phrase", {"any": ["甲牌面霜"]}, None, "own_unchecked"),
    ("正文必须提及完整产品名", "required_phrase", {"target": "甲牌面霜"}, None, "own_unchecked"),
    ("正文必须写「早晚各一次」", "required_phrase", {"any": ["早晚各一次"]}, "required_phrase", "own_saved"),
    ("正文必须写「早晚各一次」", "required_phrase", {"any": ["早晚各一次", "甲牌面霜"]}, None, "own_unchecked"),
    ("不许写「绝对」", "forbidden_word", {"words": ["绝对"]}, "forbidden_word", "own_saved")])
def test_a_copy_never_carries_another_projects_words_unseen(db, http, text, kind, payload, copied, code):
    row = next(r for r in db.rows["memories"] if r["id"] == R_B)
    row.update(content=text, rule_kind=kind, rule_payload=payload, source_feedback=core.RULE_SAID_PREFIX + "示例项目一都要写全名")
    assert _go(http, "rule_save", text=text, p=[PROJ, PROJ_3], **_own(db)) == code
    new = next(r for r in db.rows["memories"] if r["project_id"] == PROJ_3 and r["content"] == text)
    assert new["rule_kind"] == copied and new["rule_payload"] == (payload if copied else None)
    assert new["source_feedback"] == "deskcore", "原话里有别的项目的名字, 不带过去"
    assert row["rule_kind"] == kind and row["rule_payload"] == payload, "原来那个项目的照旧"


def test_a_style_edit_lands_even_if_the_line_changed_meanwhile(db, http):
    """点了「存」, 存的那一会儿 AI 正好把原来那条改没了: 写手的字照样要进去, 不能说存好了其实没存。"""
    form, real, hits = _style(db, "少用感叹号"), db.rpc_impl["deskcore_save_style_cas"], []

    def racing(args):
        if not hits:
            hits.append(1)
            row = next(r for r in db.rows["user_calibration_notes"] if (r["project_id"], r["user_id"]) == (PROJ, WRITER_B))
            row.update(notes="别处刚写的一条", updated_at="2027-02-01T00:00:00+00:00")
        return real(args)
    db.rpc_impl["deskcore_save_style_cas"] = racing
    assert _go(http, "style_save", text="一篇最多一个感叹号", p=PROJ, **form) == "own_saved"
    assert _notes(db) == "别处刚写的一条\n一篇最多一个感叹号"


def test_only_the_same_key_can_undo_and_only_its_own_kind(db, http):
    _go(http, "rule_drop", **_own(db))
    n = _undo_ids(http)[0]
    assert _go(http, "own_undo", raw=KEY_A, user=WRITER_A, edit_id=n) == "not_found"
    assert "写手乙的个人规则" not in http.get(f"/v/{_v4(user=WRITER_A, raw=KEY_A)}").text, "别人删了什么, 不给看"
    assert _go(http, "own_undo", edit_id="999") == "not_found"


@pytest.mark.parametrize("fail", [("rule_edits", "insert"), ("memories", "update"), ("memories", "insert")])
def test_a_half_done_save_is_rolled_back(db, http, caplog, fail):
    before, form = copy.deepcopy(db.rows["memories"]), _own(db)
    db.fail_on = fail
    with caplog.at_level(logging.DEBUG):
        assert _go(http, "rule_save", text=SAME, aim="must", p=[PROJ, PROJ_3], **form) == "busy"
    assert {(r["id"], r["content"]) for r in db.rows["memories"]} == {(r["id"], r["content"]) for r in before}
    assert not _log(db) and SAME not in caplog.text and "合成的报错原文" not in caplog.text


def test_nothing_is_deleted_before_the_record_that_can_bring_it_back(db, http):
    db.fail_on = ("rule_edits", "insert")
    assert _go(http, "rule_drop_all", **_own(db)) == "busy" and _rules(db)[PROJ_2]
    db.fail_on = None
    db.calls.clear()
    _go(http, "rule_drop_all", **_own(db))
    writes = [(c["table"], c["op"]) for c in db.calls if c["op"] != "select"]
    assert writes == [("rule_edits", "insert"), ("memories", "delete"), ("memories", "delete")]


def test_style_changes_are_counted_but_their_words_are_not_logged(db, http):
    _go(http, "style_add", text="合成的新写法一句", p=PROJ)
    row, = db.rows["rule_edits"]
    assert row["after"]["style_op"] == "style_add" and "合成的新写法一句" not in json.dumps(row, ensure_ascii=False)
    assert "合成的新写法一句" not in http.get(f"/v/{_v4()}").text.split("<h2>最近改过的</h2>")[-1].split("<h2>硬约束")[-1].split("加一条")[-1]


# ── 5 · 拒 ───────────────────────────────────────────────────────────────────

def test_a_page_opened_before_the_change_does_not_overwrite_it(db, http):
    old_rule, old_style = _own(db), _style(db, "少用感叹号")
    _go(http, "rule_save", text=SAME, aim="must", p=[PROJ, PROJ_2], **old_rule)
    _go(http, "style_save", text="少用感叹号", p=[PROJ, PROJ_2], **old_style)
    for op, form in (("rule_save", old_rule), ("rule_drop", old_rule), ("style_save", old_style), ("style_drop", old_style)):
        assert _go(http, op, text="过期的提交", p=PROJ, **form) == "own_stale", op


def test_what_is_refused_and_why(db, http):
    before = copy.deepcopy((db.rows["memories"], db.rows["user_calibration_notes"]))
    rule, style = _own(db), _style(db, "少用感叹号")
    assert _go(http, "rule_save", text=SAME, **rule) == "own_none" and _go(http, "style_save", text=SAME, **style) == "own_none"
    assert _go(http, "rule_add", text=SAME, p=PROJ_ELSE) == "own_none", "别的团队的项目不算"
    assert _go(http, "rule_add", text="像戊牌面霜那样写", p=PROJ) == "own_foreign" == _go(http, "style_add", text="像戊牌面霜那样写", p=PROJ)
    assert _go(http, "rule_save", text="写手乙停着的个人规则", p=PROJ, **rule) == "own_dup"
    assert _go(http, "rule_add", text="写手乙，停着的个人规则！", p=PROJ) == "own_dup"
    for op, cap in (("rule_add", mw.RULE_MAX), ("style_add", sp.LINE_MAX)):
        assert _go(http, op, text="长" * (cap + 1), p=PROJ) == "own_text" == _go(http, op, text="  \n ", p=PROJ)
    assert _go(http, "rule_save", text="写手乙的个人规则", aim="must", p=PROJ_ELSE, **rule) == "own_none"
    assert (db.rows["memories"], db.rows["user_calibration_notes"]) == before and not db.rows["rule_edits"]


def test_the_longest_rule_with_every_project_ticked_fits_in_the_form(db, http):
    more = [str(uuid.UUID(int=5000 + i)) for i in range(40)]
    db.rows["projects"] += [{"id": p, "name": f"甲乙丙丁{i}号", "brand": "", "owner_id": TEAM, "default_params": "{}"} for i, p in enumerate(more)]
    assert _go(http, "rule_add", text="长" * mw.RULE_MAX, aim="must", p=[PROJ, *more]) == "own_saved"
    assert _post(http, _v4(), op="rule_add", text="长" * 1200, p=PROJ).headers["location"].endswith("r=bad")
    assert _post(http, _v4(), op="rule_add", text="甲", p="不是编号").headers["location"].endswith("r=bad")


def test_other_forms_keep_their_old_limits(http, db):
    from deskcore import app as A
    many = "op=mute&memory_id=" + R_B + "".join(f"&x{i}=1" for i in range(12))
    assert A._edit_form(many.encode()) is None and A._edit_form(("op=mute&memory_id=" + R_B).encode())
    assert A._edit_form(("op=card_change&line=a&stamp=b&text=" + "x" * 4200).encode()) is None


def test_my_edits_have_their_own_hourly_limit(db, http):
    def rows(n, after):
        return [{"id": i + 1, "project_id": PROJ, "memory_id": R_B, "target": "rule", "action": "text", "undoes": None,
                 "before": {"a": 1}, "after": after, "via": "page", "by_name": NAME_B, "by_key": _fp(KEY_B),
                 "created_at": datetime.now(timezone.utc).isoformat()} for i in range(n)]
    db.rows["rule_edits"] = rows(60, {mw.OP_KEY: "rule_save:x"}) + rows(60, {"style_op": "style_add"})
    assert _post(http, _v4(), op="mute", memory_id=R_B, seen_status="confirmed", seen_muted_until="").headers["location"].endswith("r=muted")
    db.rows["rule_edits"] = rows(mw.RATE, {mw.OP_KEY: "rule_save:x"})
    assert _go(http, "style_drop", **_style(db, "少用感叹号")) == "own_rate" and "少用感叹号" in _notes(db)


# ── 6 · 红线、文案、转义 ─────────────────────────────────────────────────────

@pytest.mark.parametrize("text, red, hit", [
    ("评论里引导进交流群，发「加群」进群", "不在评论区留微信号或引导加群", True),
    ("可以说朋友都说好、身边人都推荐", "不用学员、名校、专家等名义作推荐证明", True),
    ("不要引导加群", "不在评论区留微信号或引导加群", False),
    ("结果不承诺提分", "不保证升学、通过考试、拿到证书或录用结果", False),
    ("标题写最近一场的日期", "不用「最」「第一」「国家级」这类绝对化说法", False),
    ("多写自己的真实感受", "不点名、不暗示贬低别家的产品或服务", False),
    ("", "不写价格", False)])
def test_the_red_line_hint(text, red, hit):
    assert mw.clash(text, [red]) == (red if hit else None)


def test_a_clash_is_shown_to_the_writer_and_blocks_nothing(db, http, monkeypatch):
    red = "不在评论区留微信号或引导加群"
    monkeypatch.setenv("DESKCORE_CONTEXT_CARD", "1")
    monkeypatch.setattr(core, "_ctx_state", lambda *a: {"status": "ready", "v": 1, "card": {"red_lines": [{"rule": red}]}})
    monkeypatch.setattr(core, "_rules_page_writer_card", lambda *a, **k: None)
    assert _go(http, "rule_add", text="评论里引导加群", p=PROJ) == "own_saved"
    page = http.get(f"/v/{_v4()}").text
    assert page.count(viewpage.MINE_CLASH + red) == 1


def test_every_button_in_the_section_carries_an_action_the_server_knows(db, http):
    _go(http, "style_save", text="少用感叹号", p=[PROJ, PROJ_2], **_style(db, "少用感叹号"))
    _go(http, "style_drop", **_style(db, "结尾不升华"))
    mine = http.get(f"/v/{_v4()}").text.split("<h2>我的写法</h2>", 1)[1].split("<h2>", 1)[0]
    ops = set(re.findall(r'name="op" value="([a-z_]+)"', mine))
    assert ops == {*mw.OPS, "mute", "unmute"} - {"own_undo"}
    for form in re.findall(r"<form.*?</form>", mine, re.S):
        hidden, buttons = (len(re.findall(p, form)) for p in (r'<input type="hidden" name="op"', r'<button[^>]* name="op"'))
        assert (hidden, buttons > 0) in ((1, False), (0, True)), "做哪一样只由一处带: 要么藏着, 要么在点的那个按钮上"
        assert all("formnovalidate" in b for b in re.findall(r'<button[^>]*class="gone"[^>]*>', form)), "字清空了也能删"


def test_everything_from_the_database_is_escaped(db, http):
    evil = "<b>粗</b>\"&'"
    db.rows["projects"][0]["name"] = db.rows["projects"][2]["name"] = "项目" + evil
    db.rows["user_calibration_notes"][0]["notes"] = "风格" + evil
    next(r for r in db.rows["memories"] if r["id"] == R_B)["content"] = "规则" + evil
    page = http.get(f"/v/{_v4()}").text
    assert "<b>粗" not in page and page.count("风格&lt;b&gt;") >= 2 and "<script" not in page and " style=" not in page


def test_the_new_words_are_fit_for_writers():
    shown = [v for k, v in vars(viewpage).items() if k.startswith("MINE_")] + [v for k, v in viewpage.EDIT_RESULTS.items()]
    shown += [core._learned_message({"id": PROJ}, ["甲", "乙", "丙", "丁"], 5, user_id=WRITER_B, team_rule_admin=False, key_fp=_fp(KEY_B))]
    for text in shown:
        assert not [w for w in FORBIDDEN if w in text], text
    assert {c for c in viewpage.EDIT_RESULTS} >= {"own_saved", "own_stale", "own_rate"} | mw.DONE
    assert set(viewpage.RESULT_OK) >= mw.DONE and not set(viewpage.RESULT_OK) & set(viewpage.RESULT_ERR)


def test_the_message_after_learning_leads_to_this_section():
    text = core._learned_message({"id": PROJ}, ["少用感叹号。", "标题带数字"], 3, user_id=WRITER_B, team_rule_admin=False, key_fp=_fp(KEY_B))
    assert "少用感叹号；标题带数字。" in text and "「我的写法」" in text and "/v/" in text.splitlines()[-1]


# ── 7 · 没读到、没有「我的」 ─────────────────────────────────────────────────

def test_when_it_cannot_be_read_the_page_falls_back_and_says_so(db, http, monkeypatch, caplog):
    monkeypatch.setattr(store, "user_calibrations", lambda *a: (_ for _ in ()).throw(RuntimeError("合成的报错原文")))
    page = http.get(f"/v/{_v4()}").text
    assert viewpage.MINE_UNREAD in page and "写手乙的个人规则" in page.split("<h2>硬约束", 1)[1]
    assert "合成的报错原文" not in caplog.text


def _open_tags(page: str) -> list[str]:
    """没配上对的标签(空 = 都闭合了, 而且没有交叉)。"""
    from html.parser import HTMLParser
    stack, bad = [], []

    class P(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag not in ("meta", "link", "input", "br", "hr", "img", "path", "circle", "rect", "line", "use"):
                stack.append(tag)

        def handle_endtag(self, tag):
            if tag in ("path", "circle", "rect", "line", "use"):
                return
            if stack and stack[-1] == tag:
                stack.pop()
            else:
                bad.append(tag)
    P().feed(page)
    return stack + bad


@pytest.mark.parametrize("keep", ["all", "only_mine", "only_team", "none"])
def test_the_page_is_well_formed_whatever_rules_there_are(db, http, keep):
    """一条团队规则都没有时少过三个闭合标签: 右边那一栏被套进左边的空框里。"""
    mine = lambda r: r.get("user_id") == WRITER_B and r.get("layer") == "personal"      # noqa: E731
    rule = lambda r: r.get("memory_type") == "rule"                                     # noqa: E731
    db.rows["memories"] = [r for r in db.rows["memories"] if not rule(r) or keep == "all"
                           or (keep == "only_mine" and mine(r)) or (keep == "only_team" and not mine(r))]
    _go(http, "style_add", text="每段最多三行", p=PROJ)
    page = http.get(f"/v/{_v4()}").text
    assert _open_tags(page) == [] and "我的写法" in page
    assert ("还没有团队规则" in page) == (keep in ("only_mine", "none"))


def test_a_shared_identity_has_no_section_of_its_own(db, http, monkeypatch):
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps(_keys(**{KEY_B: {"user_id": TEAM, "name": "合成", "team_id": TEAM, "team_rule_admin": True}})))
    assert "mine" not in core.rules_page_data(db, PROJ, 2000000000, viewer_user_id=TEAM, editor=_editor())
    assert _go(http, "style_add", user=TEAM, text="甲", p=PROJ) == "off"
