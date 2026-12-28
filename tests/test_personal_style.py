"""每个写手自己的文风(2026-12-28, docs/deskcore.md §3.68)。

钉住:
  1. 有自己身份的写手: open_project 不再带全项目混在一起的 edit_digest, 换成 style_learning; 共用一个身份的照旧;
  2. 自己名下发布前改过的稿子直接当材料: 只有自己的、改过的、水位之后的; 不到 3 篇不给; 学过的不再给;
  3. 写手自己写的、改过的几条, AI 改写或漏掉都会换回原话; 撤掉过的不加回来;
  4. 学到的每一条记得是哪几篇看出来的; 看不出规律也销得了账; 来历坏了、记不上都不影响笔记;
  5. 在对话里说要改: 新出现的算写手自己的, 自己的不见了会说;
  6. 评论改过也能学: 不记底稿, 「评论：」开头的只在写评论时带, 不进写笔记的简报。
所有文本都是合成的。
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from deskcore import core, store, styleprefs as sp, tools, tvlink
from tests.fakes import FakeClient

TEAM = "10000000-0000-4000-8000-000000000000"
A = "20000000-0000-4000-8000-00000000000a"
B = "20000000-0000-4000-8000-00000000000b"
PID = "30000000-0000-4000-8000-000000000001"
NOW = datetime(2026, 12, 28, 4, 0, tzinfo=timezone.utc)


def _diff(n: int, user=A, *, changed=True, version=None, **kw) -> dict:
    return {"note_id": f"n{n:02d}", "project_id": PID, "version_id": version or str(uuid.UUID(int=1000 + n)),
            "changed": changed, "diff_rev": tvlink.DIFF_REV, "title_changed": True, "draft_title": f"旧标题{n}",
            "published_title": f"新标题{n}", "removed_sentences": [f"总之这一段很重要{n}。"], "added_sentences": [],
            "edited_sentences": [["真的非常好用", "用着顺手"]], "computed_at": (NOW - timedelta(days=30 - n)).isoformat(),
            "versions": {"items": {"user_id": user}}, **kw}


def _client(*diffs, notes="", edits=(), meta=None) -> FakeClient:
    rev = {"n": 0}

    def bump() -> str:
        rev["n"] += 1
        return (NOW + timedelta(seconds=rev["n"])).isoformat()

    c = FakeClient(rows={"projects": [{"id": PID, "owner_id": TEAM, "name": "示例项目"}],
                         "tv_edit_diffs": list(diffs), "style_edits": [dict(e) for e in edits],
                         "user_calibration_notes": ([{"project_id": PID, "user_id": A, "notes": notes, "updated_at": bump()}]
                                                    if notes else []), "memories": []})
    if meta is not None:
        c.rows["memories"].append({**sp.identity(PID, A), "status": "candidate", "source_feedback": sp.PREFIX + "0",
                                   "content": json.dumps({**sp.empty(), **meta}, ensure_ascii=False)})

    def cas(args):
        rows = c.rows["user_calibration_notes"]
        row = next((r for r in rows if r["user_id"] == args["_user_id"]), None)
        if (row or {}).get("updated_at") != args["_expected_updated_at"]:
            return []
        fed = [e for e in c.rows["style_edits"] if e["id"] in args["_edit_ids"] and not e.get("distilled")]
        if len(fed) != len(set(args["_edit_ids"])):
            return []
        assert args["_notes"].strip()
        new = {"project_id": PID, "user_id": args["_user_id"], "notes": args["_notes"].strip(), "updated_at": bump()}
        if row:
            row.update(new)
        else:
            rows.append(new)
        for e in fed:
            e["distilled"] = True
        return [{"revision": new["updated_at"], "edits_absorbed": len(fed)}]
    c.rpc_impl["deskcore_save_style_cas"] = cas
    return c


def _task(c, user=A):
    return core.my_style(c, PID, user_id=user, team_id=TEAM).get("pending_distillation_task")


def _save(c, notes, task=None, **kw):
    if task:
        kw.update(edit_ids=task["edit_ids"], expected_revision=task["expected_revision"])
    return core.save_my_style(c, PID, notes, user_id=A, team_id=TEAM, **kw)


def _notes(c, user=A) -> str:
    return next((r["notes"] for r in c.rows["user_calibration_notes"] if r["user_id"] == user), "")


def _meta(c) -> dict:
    return sp.load(c, PID, A)[0]


# ── 1 · 开项目 ───────────────────────────────────────────────────────────────

def test_a_writer_with_their_own_identity_gets_their_own_learning_not_the_project_digest():
    c = _client(*[_diff(n) for n in range(1, 5)], *[_diff(n, B) for n in range(5, 7)])
    mine = core.open_edit_block(c, PID, user_id=A, team_id=TEAM)
    assert mine == {"waiting": 4, "task": core.STYLE_LEARNING_TASK}
    assert core.open_edit_block(c, PID, user_id=B, team_id=TEAM) is None, "两篇看不出规律"
    shared = core.open_edit_block(c, PID, user_id=TEAM)
    assert shared["changed"] == 6 and "ack_edit_digest" in shared["task"], "共用一个身份的照旧给全项目的摘要"


def test_open_project_names_the_block_after_what_it_is(monkeypatch):
    monkeypatch.setattr(core, "build_writing_brief", lambda *a, **k: {"project_id": PID})
    monkeypatch.setattr(core, "open_edit_block", lambda *a, **k: {"waiting": 3, "task": "x"})
    monkeypatch.setattr(core, "sb", lambda: _client())
    assert "edit_digest" not in tools.open_project(PID, _user_id=A, _team_id=TEAM)
    assert tools.open_project(PID, _user_id=A, _team_id=TEAM)["style_learning"]["waiting"] == 3
    assert "edit_digest" in tools.open_project(PID, _user_id=TEAM)


def test_the_task_tells_the_model_to_do_it_before_the_delivery_reply_and_pass_the_message_on():
    for must in ("不挡写稿", "发出交付那条回复之前", "my_style", "save_my_style", "message 就原样放在"):
        assert must in core.STYLE_LEARNING_TASK, must


# ── 2 · 材料 ─────────────────────────────────────────────────────────────────

def test_only_my_own_changed_drafts_are_the_material():
    c = _client(*[_diff(n) for n in range(1, 4)], _diff(4, B), _diff(5, changed=False), _diff(6, diff_rev=0))
    task = _task(c)
    assert task["edit_count"] == 3 and len(task["edit_ids"]) == 3 and task["existing_notes"] == ""
    assert "第 1 对" in task["edits"] and "《新标题3》" in task["edits"] and "旧标题1 → 新标题1" in task["edits"]
    assert "删掉：总之这一段很重要2。" in task["edits"] and "改写：真的非常好用 → 用着顺手" in task["edits"]
    assert "新标题4" not in task["edits"] and "新标题5" not in task["edits"] and "新标题6" not in task["edits"]
    assert _task(_client(_diff(1), _diff(2))) is None
    assert "pending_distillation_task" not in core.my_style(c, PID, user_id=B, team_id=TEAM)


def test_the_same_draft_under_two_tv_projects_counts_once_and_both_rows_are_passed():
    v = str(uuid.UUID(int=7))
    c = _client(_diff(1, version=v), _diff(2, version=v), _diff(3), _diff(4))
    task = _task(c)
    assert task["edit_count"] == 3
    _save(c, "少用总结句", task)
    assert _meta(c)["learned_through"] == c.rows["tv_edit_diffs"][3]["computed_at"]
    assert _task(c) is None


def test_what_was_learned_is_not_given_again_and_a_later_edit_is():
    c = _client(*[_diff(n) for n in range(1, 5)])
    out = _save(c, "少用总结句〔1、3〕\n标题写具体的数", _task(c))
    assert out["saved"] and out["edits_absorbed"] == 4 and _notes(c) == "少用总结句\n标题写具体的数"
    assert core.style_learning(c, PID, user_id=A, team_id=TEAM) is None and _task(c) is None
    c.rows["tv_edit_diffs"] += [_diff(n) for n in range(20, 23)]
    assert _task(c)["edit_count"] == 3


def test_a_long_backlog_is_learned_from_the_oldest_page_by_page():
    c = _client(*[_diff(n, removed_sentences=["长" * 200] * 4, added_sentences=["长" * 200] * 4) for n in range(1, 21)])
    first = _task(c)
    assert 1 < first["edit_count"] < 20 and first["more_pending"] == 20 - first["edit_count"]
    assert "新标题1》" in first["edits"] and "新标题20" not in first["edits"]
    whole = json.dumps({"pending_distillation_task": first}, ensure_ascii=False, indent=2)
    assert len(whole) <= core.DISTILL_RESULT_BUDGET_CHARS
    _save(c, "少用总结句", first)
    second = _task(c)
    assert not set(second["edit_ids"]) & set(first["edit_ids"])


def test_hand_fed_edits_and_published_ones_go_into_one_task():
    fed = {"id": str(uuid.UUID(int=1)), "project_id": PID, "user_id": A, "distilled": False, "created_at": NOW.isoformat(),
           "ai_title": "甲", "ai_body": "原", "my_title": "甲改", "my_body": "改", "note": ""}
    c = _client(*[_diff(n) for n in range(1, 4)], edits=[fed])
    task = _task(c)
    assert task["edit_ids"][0] == fed["id"] and task["edit_count"] == 4
    out = _save(c, "少用总结句〔1〕", task)
    assert out["edits_absorbed"] == 4 and c.rows["style_edits"][0]["distilled"] is True
    assert c.rpc_calls[-1][1]["_edit_ids"] == [fed["id"]], "库里那个函数只认 style_edits 里真有的"
    assert _meta(c)["lines"][sp.key("少用总结句")]["from"] == ["甲改"]


def test_record_edit_still_hands_back_only_the_pair_just_fed():
    c = _client(*[_diff(n) for n in range(1, 6)])
    out = core.record_edit(c, PID, user_id=A, team_id=TEAM, ai_title="甲", ai_body="原", my_title="甲", my_body="改")
    c.rows["style_edits"][0].setdefault("distilled", False)
    assert out["stored"] is True
    task = core.build_distillation_task(c, PID, user_id=A, team_id=TEAM)
    assert task["edit_count"] == 1


def test_a_failed_read_of_my_edits_is_not_nothing_to_learn(monkeypatch):
    c = _client(*[_diff(n) for n in range(1, 5)])
    task = _task(c)

    def boom(*a, **k):
        raise store.StyleEditsReadError("没读到")
    monkeypatch.setattr(store, "own_edit_diffs", boom)
    with pytest.raises(store.CalibrationReadError):
        _save(c, "少用总结句", task)
    assert _notes(c) == "" and "pending_distillation_task" not in core.my_style(c, PID, user_id=A, team_id=TEAM)


# ── 3 · 写手的几条动不了 ─────────────────────────────────────────────────────

ME = {"by": "me", "at": NOW.isoformat(), "from": []}


def test_a_line_the_writer_wrote_survives_being_dropped_or_reworded():
    mine = ["句子短一点，一句不超过二十个字", "结尾停在事情上，不升华"]
    meta = {"lines": {sp.key(x): ME for x in mine}}
    c = _client(*[_diff(n) for n in range(1, 4)], notes="\n".join([mine[0], "少用感叹号", mine[1]]), meta=meta)
    task = _task(c)
    assert task["keep_lines"] == mine
    out = _save(c, "句子写短，一句不超过十五个字\n少用感叹号\n标题带数字〔2〕", task)
    assert _notes(c).splitlines() == [mine[0], "少用感叹号", "标题带数字", mine[1]]
    assert out["kept_lines"] == mine and "换回" not in out["kept_note"]
    assert _meta(c)["lines"][sp.key(mine[0])]["by"] == "me" and sp.key("标题带数字") in _meta(c)["lines"]


def test_a_line_the_writer_removed_does_not_come_back():
    meta = {"removed": [{"text": "多用反问句开头", "at": NOW.isoformat()}]}
    c = _client(*[_diff(n) for n in range(1, 4)], notes="少用感叹号", meta=meta)
    task = _task(c)
    assert task["removed_lines"] == ["多用反问句开头"]
    out = _save(c, "少用感叹号\n多用反问句来开头\n标题带数字", task)
    assert _notes(c) == "少用感叹号\n标题带数字" and out["blocked_lines"] == ["多用反问句来开头"]


def test_only_removed_lines_coming_back_leaves_the_notes_as_they_were():
    c = _client(*[_diff(n) for n in range(1, 4)], notes="少用感叹号",
                meta={"removed": [{"text": "多用反问句开头", "at": NOW.isoformat()}]})
    _save(c, "多用反问句开头", _task(c))
    assert _notes(c) == "少用感叹号" and _task(c) is None


# ── 4 · 来历 ─────────────────────────────────────────────────────────────────

def test_each_new_line_remembers_which_drafts_it_came_from(monkeypatch):
    monkeypatch.setattr(core, "_utcnow", lambda: NOW)
    c = _client(*[_diff(n) for n in range(1, 4)], notes="少用感叹号")
    out = _save(c, "- 少用感叹号\n1. 标题带数字〔1、3〕\n2、结尾不总结〔99〕", _task(c))
    rows = {r["text"]: r for r in sp.rows(_notes(c), _meta(c), NOW + timedelta(days=1))}
    assert rows["标题带数字"]["from"] == ["新标题1", "新标题3"] and rows["标题带数字"]["new"]
    assert rows["结尾不总结"]["from"] == ["新标题1", "新标题2", "新标题3"], "标的编号对不上就记整批"
    assert rows["少用感叹号"]["by"] is None and not rows["少用感叹号"]["new"], "以前就有的不标"
    assert not any(r["new"] for r in sp.rows(_notes(c), _meta(c), NOW + timedelta(days=sp.NEW_DAYS + 1)))
    assert out["message"].startswith("从你最近 3 次改稿里学到 2 条写法")


def test_nothing_to_learn_still_clears_the_batch():
    c = _client(*[_diff(n) for n in range(1, 4)])
    out = _save(c, "", _task(c))
    assert out["saved"] and out["notes"] == "" and "message" not in out
    assert not c.rows["user_calibration_notes"] and not c.rpc_calls and _task(c) is None
    c = _client(*[_diff(n) for n in range(1, 4)], notes="少用感叹号")
    task = _task(c)
    with pytest.raises(ValueError, match="existing_notes"):
        _save(c, "", task)
    assert "message" not in _save(c, "少用感叹号", task) and _task(c) is None


def test_a_broken_or_unwritable_record_of_origins_never_costs_the_notes(monkeypatch, caplog):
    c = _client(*[_diff(n) for n in range(1, 4)], notes="少用感叹号", meta={})
    c.rows["memories"][0]["content"] = "{not json"
    assert _task(c)["edit_count"] == 3
    monkeypatch.setattr(sp, "update", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("写不进去")))
    assert _save(c, "少用感叹号\n标题带数字", _task(c))["saved"] and _notes(c).endswith("标题带数字")
    assert "写不进去" not in caplog.text and "标题带数字" not in caplog.text


def test_nothing_is_saved_while_the_record_of_origins_cannot_be_read(monkeypatch, caplog):
    """读不到来历 ≠ 没记过: 当成没记过的话, 写手自己的几条会被 AI 改掉, 撤掉的会被加回来。"""
    c = _client(*[_diff(n) for n in range(1, 4)], notes="少用感叹号\n标题带数字",
                meta={"lines": {sp.key("标题带数字"): ME}, "removed": [{"text": "多用反问句开头", "at": ""}]})
    task, before = _task(c), _notes(c)
    real = c._execute

    def down(q):
        if q.table_name == "memories" and q.op == "select":
            raise RuntimeError("合成的报错原文")
        return real(q)
    c._execute = down
    for call in (lambda: _save(c, "少用感叹号\n多用反问句开头", task), lambda: _save(c, "少用感叹号"),
                 lambda: core.build_distillation_task(c, PID, user_id=A, team_id=TEAM, published=True)):
        with pytest.raises(store.CalibrationReadError):
            call()
    assert "合成的报错原文" not in caplog.text
    c._execute = real
    assert _notes(c) == before and _task(c)["edit_count"] == 3


def test_the_writers_own_words_are_marked_before_they_are_saved(monkeypatch):
    c = _client(notes="少用感叹号", meta={})
    monkeypatch.setattr(sp, "update", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("写不进去")))
    with pytest.raises(store.CalibrationReadError, match="没有保存"):
        _save(c, "少用感叹号\n每段最多三行")
    assert _notes(c) == "少用感叹号"


def test_wording_replaced_in_chat_is_not_learned_back():
    c = _client(*[_diff(n) for n in range(1, 4)], notes="标题里不要使用感叹号\n每段最多三行", meta={})
    _save(c, "标题里可以使用感叹号\n每段最多三行")
    out = _save(c, "标题里可以使用感叹号\n每段最多三行\n标题里不要使用感叹号", _task(c))
    assert _notes(c) == "标题里可以使用感叹号\n每段最多三行" and out["blocked_lines"] == ["标题里不要使用感叹号"]
    assert sp.removed_rows(_notes(c), _meta(c)) == [], "是改掉的旧说法, 不是撤掉的: 页面上不列"


def test_a_refused_save_keeps_what_the_writer_removed():
    """带着旧版本来存, 没存成: 撤掉过的那条照样算撤掉的, AI 不许写回来。"""
    c = _client(*[_diff(n) for n in range(1, 4)], notes="少用感叹号\n多用反问句开头", meta={})
    _save(c, "少用感叹号")
    with pytest.raises(ValueError):
        _save(c, "少用感叹号\n多用反问句开头", expected_revision="2020-01-01T00:00:00+00:00")
    assert _notes(c) == "少用感叹号" and [r["text"] for r in sp.removed_rows(_notes(c), _meta(c))] == ["多用反问句开头"]
    task = _task(c)
    assert task["removed_lines"] == ["多用反问句开头"]
    assert _save(c, "少用感叹号\n多用反问句开头", task)["blocked_lines"] == ["多用反问句开头"] and _notes(c) == "少用感叹号"


def test_a_line_brought_back_is_in_use_again():
    c = _client(*[_diff(n) for n in range(1, 4)], notes="少用感叹号\n多用反问句开头", meta={})
    _save(c, "少用感叹号")
    _save(c, "少用感叹号\n多用反问句开头")
    assert sp.removed_rows(_notes(c), _meta(c)) == [] and "removed_lines" not in _task(c)
    assert "blocked_lines" not in _save(c, "少用感叹号\n多用反问句开头\n标题带数字", _task(c))
    assert _notes(c).splitlines() == ["少用感叹号", "多用反问句开头", "标题带数字"]


@pytest.mark.parametrize("learning", [True, False])
def test_a_line_added_while_another_save_finishes_keeps_its_protection(monkeypatch, learning):
    """笔记存完、来历还没写的那一会儿, 写手在页面上加了一条: 后写的来历不许把它抹掉。"""
    c = _client(*[_diff(n) for n in range(1, 4)], notes="少用感叹号", meta={})
    task, cas = _task(c) if learning else None, c.rpc_impl["deskcore_save_style_cas"]

    def then_the_writer_adds_one(args):
        got = cas(args)
        if got:
            notes, change = sp.put(_notes(c), None, "每段最多三行", datetime.now(timezone.utc))
            sp.update(c, PID, A, change)
            c.rows["user_calibration_notes"][0]["notes"] = notes
        return got
    c.rpc_impl["deskcore_save_style_cas"] = then_the_writer_adds_one
    assert _save(c, "少用感叹号\n标题带数字", task)["saved"]
    assert _notes(c).splitlines() == ["少用感叹号", "标题带数字", "每段最多三行"]
    by = {r["text"]: r["by"] for r in sp.rows(_notes(c), _meta(c), NOW)}
    assert by["每段最多三行"] == "me" and by["标题带数字"] == ("ai" if learning else "me")


def test_old_origins_are_cleared_but_fresh_ones_never():
    m = {**sp.empty(), "lines": {"old": {"by": "me", "at": (NOW - timedelta(days=2)).isoformat(timespec="seconds"), "from": []},
                                 "live": {"by": "me", "at": "", "from": []}, "just": {"by": "me", "at": NOW.isoformat(timespec="seconds"), "from": []}}}
    sp._tidy(m, {"live"}, NOW)
    assert set(m["lines"]) == {"live", "just"}


def test_origins_are_kept_apart_per_writer_and_project():
    ids = {sp.identity(p, u)["id"] for p in (PID, TEAM) for u in (A, B)}
    assert len(ids) == 4 and sp.identity(PID, A)["memory_type"] == "note" and sp.identity(PID, A)["layer"] == "personal"


def test_two_writes_at_once_both_land():
    c = _client(meta={})
    real, hits = c._execute, {"n": 0}

    def racing(q):
        if q.table_name == "memories" and q.op == "update" and hits["n"] == 0:
            hits["n"] += 1
            c.rows["memories"][0].update(source_feedback=sp.PREFIX + "other", content=json.dumps(
                {**sp.empty(), "removed": [{"text": "另一边撤的", "at": ""}]}, ensure_ascii=False))
        return real(q)
    c._execute = racing
    sp.update(c, PID, A, lambda m: m["lines"].update({"k": dict(ME)}))
    assert "k" in _meta(c)["lines"] and _meta(c)["removed"][0]["text"] == "另一边撤的"


# ── 5 · 在对话里说要改 ───────────────────────────────────────────────────────

def test_a_change_the_writer_asked_for_is_theirs_from_then_on():
    c = _client(*[_diff(n) for n in range(1, 4)], notes="少用感叹号\n多用反问句开头\n标题带数字",
                meta={"lines": {sp.key("标题带数字"): ME}})
    out = _save(c, "不用感叹号\n每段最多三行")
    meta = _meta(c)
    assert _notes(c) == "不用感叹号\n每段最多三行" and "note" in out and "message" not in out
    assert all(meta["lines"][sp.key(x)]["by"] == "me" for x in ("不用感叹号", "每段最多三行"))
    assert sorted(r["text"] for r in sp.removed_rows(_notes(c), meta)) == sorted(["多用反问句开头", "标题带数字"]), "改写的那条不算撤掉"
    assert {r["text"] for r in meta["removed"] if r.get("reworded")} == {"少用感叹号"}, "但旧说法记着, AI 不许写回来"
    assert out["dropped_lines"] == ["标题带数字"]
    assert _task(c)["keep_lines"] == ["不用感叹号", "每段最多三行"]


# ── 6 · 评论 ─────────────────────────────────────────────────────────────────

def test_an_edited_comment_is_learned_without_becoming_a_draft(monkeypatch):
    c = _client()
    seen = []
    monkeypatch.setattr(core, "_record_snapshots", lambda *a, **k: seen.append(a))
    out = core.record_edit(c, PID, user_id=A, team_id=TEAM, ai_comments=["这家店真不错", "求链接"],
                           my_comments=["去过两次，汤是真鲜", "求链接"])
    row = c.rows["style_edits"][0]
    assert out["stored"] and not seen and row["ai_body"] == "这家店真不错" and row["my_body"] == "去过两次，汤是真鲜"
    row.setdefault("distilled", False)
    task = _task(c)
    assert "AI 写的评论：\n这家店真不错" in task["edits"] and "〔评论〕" not in task["edits"]
    _save(c, "评论：说一个自己注意到的细节", task)
    assert _meta(c)["lines"][sp.key("评论：说一个自己注意到的细节")]["from"] == ["你改过的评论"]


@pytest.mark.parametrize("kw, stored", [
    ({"ai_comments": ["一样"], "my_comments": ["一样"]}, False),
    ({"ai_comments": "一样\n甲", "my_comments": "一样\n乙"}, True)])
def test_only_what_changed_in_the_comments_counts(kw, stored):
    c = _client()
    assert core.record_edit(c, PID, user_id=A, team_id=TEAM, **kw)["stored"] is stored
    assert len(c.rows["style_edits"]) == int(stored)


def test_comments_without_the_ai_version_are_refused():
    c = _client()
    with pytest.raises(ValueError, match="ai_comments"):
        core.record_edit(c, PID, user_id=A, team_id=TEAM, my_comments=["甲"])
    assert not c.rows["style_edits"]


def test_comment_lines_go_to_comments_and_stay_out_of_the_note_brief(monkeypatch):
    c = _client(notes="少用感叹号\n评论：别用反问\n评论区：说细节")
    assert core._my_comment_style(c, PID, user_id=A)["lines"] == ["别用反问", "说细节", "少用感叹号"]
    assert core._my_comment_style(c, PID, user_id=B) is None and core._my_comment_style(c, PID) is None
    assert sp.for_notes("少用感叹号\n评论：别用反问") == "少用感叹号"
    untouched = "少用感叹号\n\n  评论里常见的词也别用"
    assert sp.for_notes(untouched) == untouched
    monkeypatch.setattr(store, "shared_memories", lambda *a, **k: ([], []))
    monkeypatch.setattr(core, "_ctx_brief_block", lambda *a, **k: ("", {"status": "ready"}))
    lane = core._brief_lane_rules_ctx(c, {"id": PID}, PID, A, TEAM)
    assert lane[2] == "少用感叹号"


def test_comments_for_hands_the_writer_their_own_style(monkeypatch):
    c = _client(notes="评论：说一个细节\n少用感叹号")
    c.rows["projects"][0]["name"] = "示例项目"
    out = core.comments_for(c, user_id=A, team_id=TEAM, project_id=PID, post_title="标题", post_body="正文写了一段话")
    assert out["my_style"]["lines"] == ["说一个细节", "少用感叹号"] and "以它们为准" in out["my_style"]["note"]
    assert "my_style" not in core.comments_for(c, user_id=B, team_id=TEAM, project_id=PID, post_title="标题",
                                               post_body="正文写了一段话")
