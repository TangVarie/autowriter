"""写手少跑一轮(2026-12-22, docs/deskcore.md §3.64): 查重时先把代码能算的报出来; 存档时可以只给 draft_id。

钉的是:
  · check_drafts 判完之后带上 ``rule_checks`` / ``draft_checks``(样子和 score_drafts 的一样), 只是提醒: 判定、篇数、写库一样不变;
  · 查重这一步拿不准的不提前报: 带方向的规则、要看话题 / 评论的「必须带」、规则编出来的代码检查(归 check_rules);
  · 没查出来、查的时候出错、开关关着: 回包和原来一个字不差;
  · 判 pass / warn 的每一行带 ``draft_id``, score_drafts 只给它就存进查过的那一版; 不给的照旧;
  · id 查不到、是别人的、标题对不上、后来又改过一版的: 整次不收, 一篇都没存。

所有示例文本都是合成的。
"""

from __future__ import annotations

import json
import logging

import pytest

import config
from deskcore import calllog, core, rulecheck, store, tools
from tests.fakes import mask_draft_ids
from tests.test_delivery import BLOCKS, ME, PROJ, _params_with, desk_client, distinct_drafts
from tests.test_delivery_revision import _embed
from tests.test_rulecheck import _rule
from tests.test_score_drafts_batch_checks import P, _drafts
from tests.test_writer_facing_text import _assert_writer_safe

OTHER = "99999999-9999-9999-9999-999999999999"
WRITER = "88888888-8888-8888-8888-888888888888"


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)
    monkeypatch.setattr(config, "JUDGE_URL", "")
    monkeypatch.delenv(core.EARLY_CHECKS_ENV, raising=False)


def _use(monkeypatch, c):
    monkeypatch.setattr(core, "sb", lambda: c)
    return c


def _stamp(c):
    """假库不会自己填 checked_at: 按写进去的先后补上(库里是 DEFAULT now())。"""
    for k, r in enumerate(c.rows.get("draft_snapshots", [])):
        r["checked_at"] = f"2026-12-22T00:00:{k:02d}+00:00"


# ══════════════════════════════════════════════════════════════════════
# 1 · 查重时先报
# ══════════════════════════════════════════════════════════════════════

def test_a_forbidden_word_and_a_repeat_are_reported_before_saving(monkeypatch):
    c = _use(monkeypatch, desk_client(memories=[
        _rule(1, "forbidden_word", {"words": ["示例禁词"]}),
        _rule(2, "max_len", {"where": "title", "max": 3}, severity="soft")]))
    drafts = _drafts(5, carriers={0, 1, 2})
    drafts[4]["body"] += "示例禁词"
    out = tools.check_drafts(PROJ, drafts, _user_id=ME)
    assert out["summary"]["pass"] == 5, "只是提醒, 判定一个不改"
    must = [h for h in out["rule_checks"] if h["severity"] == "hard"]
    assert [(h["index"], h["rule_id"]) for h in must] == [(4, "m-1")] and must[0]["what"].startswith("必须改")
    assert {h["index"] for h in out["rule_checks"] if h["severity"] == "soft"} == {0, 1, 2, 3, 4}
    assert [(r["index"], r["kind"]) for r in out["draft_checks"]] == [(2, "repeat")] and P in out["draft_checks"][0]["what"]
    now = core.EARLY_CHECKS_NEXT_STEP.format(idx="2、4", n=2)
    step = out["next_step"]
    assert step.startswith(now) and core.EARLY_SOFT_NEXT_STEP in step
    assert step.index(now) < step.index("还没存档"), "先改, 再说交给 score_drafts"
    _assert_writer_safe(out, "check_drafts 提前查")

    saved = core.commit_drafts(c, PROJ, drafts, user_id=ME)
    assert saved["rule_checks"] == out["rule_checks"] and saved["draft_checks"] == out["draft_checks"], "两步说的是同一件事"


def test_nothing_found_means_the_reply_does_not_change(monkeypatch):
    drafts = _drafts(3)
    monkeypatch.setenv(core.EARLY_CHECKS_ENV, "0")
    _use(monkeypatch, desk_client(memories=[_rule(1, "forbidden_word", {"words": ["示例禁词"]})]))
    off = tools.check_drafts(PROJ, drafts, _user_id=ME)
    monkeypatch.setenv(core.EARLY_CHECKS_ENV, "1")
    _use(monkeypatch, desk_client(memories=[_rule(1, "forbidden_word", {"words": ["示例禁词"]})]))
    on = tools.check_drafts(PROJ, drafts, _user_id=ME)
    assert mask_draft_ids(json.dumps(on, ensure_ascii=False)) == mask_draft_ids(json.dumps(off, ensure_ascii=False))


def test_the_switch_turns_it_off(monkeypatch):
    monkeypatch.setenv(core.EARLY_CHECKS_ENV, "0")
    _use(monkeypatch, desk_client(memories=[_rule(1, "forbidden_word", {"words": ["示例禁词"]})]))
    d = _drafts(1)[0]
    out = tools.check_drafts(PROJ, [{**d, "body": d["body"] + "示例禁词"}], _user_id=ME)
    assert "rule_checks" not in out and "draft_checks" not in out and out["next_step"].startswith("这 1 篇还没存档")


@pytest.mark.parametrize("rule", [
    _rule(1, "forbidden_word", {"words": ["示例禁词"]}, applicability="流量向"),
    _rule(1, "forbidden_word", {"words": ["示例禁词"]}, applicability="产品向", severity="soft"),
    _rule(1, "required_phrase", {"any": ["示例话题"], "where": ["tags"]}),
    _rule(1, "required_phrase", {"any": ["示例话题"], "where": ["body", "comments"]}),
], ids=["traffic", "product", "tags", "body-or-comments"])
def test_what_this_step_cannot_tell_is_left_to_the_save(monkeypatch, rule):
    _use(monkeypatch, desk_client(memories=[rule]))
    d = _drafts(1)[0]
    out = tools.check_drafts(PROJ, [{**d, "body": d["body"] + "示例禁词"}], _user_id=ME)
    assert "rule_checks" not in out


def test_a_required_phrase_in_the_body_is_checked(monkeypatch):
    _use(monkeypatch, desk_client(memories=[_rule(1, "required_phrase", {"any": ["示例口播"], "where": ["body"]})]))
    out = tools.check_drafts(PROJ, _drafts(1), _user_id=ME)
    assert [h["rule_id"] for h in out["rule_checks"]] == ["m-1"]


def test_compiled_checks_stay_with_check_rules(monkeypatch):
    """规则编出来的代码检查(rule_compiles)归 check_rules: 提前报会让它的「必须改」变少, 那是对照实验在看的数。"""
    seen: list = []
    real = rulecheck.check
    monkeypatch.setattr(rulecheck, "check", lambda rules, *a, **kw: (seen.append([r["id"] for r in rules]), real(rules, *a, **kw))[1])
    c = _use(monkeypatch, desk_client(memories=[_rule(1, "forbidden_word", {"words": ["示例禁词"]}), _rule(2)]))
    c.rows["rule_compiles"] = [{"memory_id": "m-2", "compiled": {"kind": "code"}}]
    reads: list = []
    real_table = c.table
    c.table = lambda name: (reads.append(name), real_table(name))[1]
    tools.check_drafts(PROJ, _drafts(1), _user_id=ME)
    assert seen == [["m-1"]] and "rule_compiles" not in reads


def test_a_failure_here_only_costs_the_hint(monkeypatch, caplog):
    c = desk_client(memories=[_rule(1, "forbidden_word", {"words": ["示例禁词"]})])
    _use(monkeypatch, c)
    d = _drafts(1)[0]
    monkeypatch.setattr(rulecheck, "check", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("示例")))
    with caplog.at_level(logging.WARNING):
        out = tools.check_drafts(PROJ, [{**d, "body": d["body"] + "示例禁词"}], _user_id=ME)
    assert out["summary"]["pass"] == 1 and "rule_checks" not in out and "提前查规则和写法没查成" in caplog.text


def test_it_stays_read_only(monkeypatch):
    c = _use(monkeypatch, desk_client(memories=[_rule(1, "forbidden_word", {"words": ["示例禁词"]})]))
    d = _drafts(1)[0]
    tools.check_drafts(PROJ, [{**d, "body": d["body"] + "示例禁词"}], _user_id=ME)
    assert len(c.rows["draft_snapshots"]) == 1, "只有原来就记的那一行底稿"
    for t in ("draft_fingerprints", "versions", "items", "batches", "batch_metrics"):
        assert not c.rows.get(t), t


def test_a_rejected_draft_does_not_count_as_a_repeat_and_a_revision_is_not_told_twice(monkeypatch):
    c = _use(monkeypatch, desk_client())
    old = _drafts(1, carriers={0}, seed=9)[0]
    core.commit_drafts(c, PROJ, [old], user_id=ME)
    vid = c.rows["versions"][0]["id"]
    _embed(c)
    fresh = _drafts(4, carriers={0, 1, 2}, seed=3)
    out = tools.check_drafts(PROJ, [{**old, "title": "换了个标题"}] + fresh, _user_id=ME)
    assert out["results"][0]["status"] == "reject" and [r["index"] for r in out["draft_checks"]] == [3]
    again = tools.check_drafts(PROJ, [{**old, "body": old["body"] + "<br>", "replaces_version_id": vid}], _user_id=ME)
    assert again["summary"]["pass"] == 1, again["results"]
    assert "draft_checks" not in again, "改过重存的不在这一步再叫改"


def test_with_a_template_the_checked_text_is_the_delivered_one(monkeypatch):
    c = _use(monkeypatch, desk_client(default_params=_params_with(BLOCKS), memories=[
        _rule(1, "forbidden_word", {"words": ["示例禁词"], "where": ["body"]})]))
    d = _drafts(1)[0]
    draft = {**d, "body": d["body"] + "\n#示例禁词"}
    out = tools.check_drafts(PROJ, [draft], _user_id=ME)
    assert "rule_checks" not in out and "rule_checks" not in core.commit_drafts(c, PROJ, [draft], user_id=ME)


def test_a_marker_left_in_the_body_is_reported_even_with_a_template(monkeypatch):
    """有模板的项目, 【标题】【正文】存档时由 delivery.problems 报; 查重这一步没拼 delivery, 得在 draft_checks 里报。"""
    c = _use(monkeypatch, desk_client(default_params=_params_with(BLOCKS)))
    d = _drafts(1)[0]
    draft = {**d, "body": "【正文】" + d["body"]}
    out = tools.check_drafts(PROJ, [draft], _user_id=ME)
    assert [(r["index"], r["kind"]) for r in out["draft_checks"]] == [(0, "label")] and "【正文】" in out["draft_checks"][0]["what"]
    saved = core.commit_drafts(c, PROJ, [draft], user_id=ME)
    assert "draft_checks" not in saved and "【正文】" in json.dumps(saved["delivery"]["problems"], ensure_ascii=False), "存档那步不说两遍"


def test_team_rules_count_when_the_writer_is_not_the_team(monkeypatch):
    c = _use(monkeypatch, desk_client(memories=[
        _rule(1, "forbidden_word", {"words": ["示例禁词"]}, scope="global", project_id=None, user_id=ME)]))
    d = _drafts(1)[0]
    out = tools.check_drafts(PROJ, [{**d, "body": d["body"] + "示例禁词"}], _user_id=WRITER, _team_id=ME)
    assert [h["rule_id"] for h in out["rule_checks"]] == ["m-1"]
    assert c.rows["draft_snapshots"][0]["user_id"] == WRITER


# ══════════════════════════════════════════════════════════════════════
# 2 · 只给 draft_id
# ══════════════════════════════════════════════════════════════════════

def _checked(monkeypatch, n=2, **kw):
    c = _use(monkeypatch, desk_client(**kw))
    drafts = [{**d, "angle_key": f"示例{i}|角度|收尾"} for i, d in enumerate(distinct_drafts(n))]
    out = tools.check_drafts(PROJ, drafts, _user_id=ME)
    _stamp(c)
    return c, drafts, [r["draft_id"] for r in out["results"]]


@pytest.mark.parametrize("tool", [tools.score_drafts, tools.commit_drafts])
def test_saving_by_id_stores_exactly_what_was_checked(monkeypatch, tool):
    c, drafts, ids = _checked(monkeypatch)
    assert ids == [r["id"] for r in c.rows["draft_snapshots"]]
    out = tool(PROJ, [{"draft_id": ids[0], "title": drafts[0]["title"]}, {"draft_id": ids[1]}], _user_id=ME)
    assert out["written"] == 2
    assert [(v["title"], v["body"]) for v in c.rows["versions"]] == [(d["title"], d["body"]) for d in drafts]
    assert [r["angle_key"] for r in c.rows["draft_fingerprints"]] == [d["angle_key"] for d in drafts], "角度也照查重那次的"


def test_the_reply_is_the_same_as_sending_the_text(monkeypatch):
    c, drafts, ids = _checked(monkeypatch, default_params=_params_with(BLOCKS))
    by_id = tools.score_drafts(PROJ, [{"draft_id": i, "tags": ["话题甲"]} for i in ids], _user_id=ME)
    _use(monkeypatch, desk_client(default_params=_params_with(BLOCKS)))
    by_text = tools.score_drafts(PROJ, [{**d, "tags": ["话题甲"]} for d in drafts], _user_id=ME)
    assert by_id["delivery"] == by_text["delivery"] and by_id["written"] == by_text["written"] == 2


def test_a_mixed_batch_and_the_old_way_still_work(monkeypatch):
    c, drafts, ids = _checked(monkeypatch)
    reads: list = []
    real = store.draft_snapshots_by_id
    monkeypatch.setattr(store, "draft_snapshots_by_id", lambda *a: (reads.append(a[3]), real(*a))[1])
    out = tools.score_drafts(PROJ, [{"draft_id": ids[0]}, {**drafts[1], "body": drafts[1]["body"] + "改了", "draft_id": ids[1]}],
                             _user_id=ME)
    assert out["written"] == 2 and reads == [[ids[0]]]
    assert c.rows["versions"][1]["body"].endswith("改了"), "给了正文的以正文为准"
    fresh = distinct_drafts(1, seed=7)
    tools.score_drafts(PROJ, fresh, _user_id=ME)
    assert len(reads) == 1, "没用 draft_id 的一次多余的查询都没有"


def test_a_rejected_or_unrecorded_draft_gets_no_id(monkeypatch):
    c, drafts, ids = _checked(monkeypatch)
    core.commit_drafts(c, PROJ, drafts[:1], user_id=ME)
    out = tools.check_drafts(PROJ, [{**drafts[0], "title": "换了个标题"}, distinct_drafts(1, seed=5)[0]], _user_id=ME)
    assert out["results"][0]["status"] == "reject" and "draft_id" not in out["results"][0] and out["results"][1]["draft_id"]
    monkeypatch.setattr(store, "insert_draft_snapshots", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("示例")))
    assert "draft_id" not in tools.check_drafts(PROJ, distinct_drafts(1, seed=6), _user_id=ME)["results"][0]


def _refused(monkeypatch, c, drafts, *words, user=ME):
    before = json.dumps(c.rows, ensure_ascii=False, default=str)
    with pytest.raises(tools.InvalidInput) as exc:
        tools.score_drafts(PROJ, drafts, _user_id=user)
    for w in (*words, "一篇都没存"):
        assert w in str(exc.value)
    assert json.dumps(c.rows, ensure_ascii=False, default=str) == before, "一个字都没写"
    _assert_writer_safe({"error": str(exc.value)}, "draft_id 的报错")


def test_ids_that_cannot_be_used_stop_the_whole_call(monkeypatch):
    c, drafts, ids = _checked(monkeypatch)
    _refused(monkeypatch, c, [{"draft_id": ids[0]}, {"draft_id": "不是编号"}], "index 是 1", "传全")
    _refused(monkeypatch, c, [{"draft_id": "cccccccc-0000-0000-0000-00000000000c"}, {"draft_id": ids[1]}], "index 是 0")
    _refused(monkeypatch, c, [{"draft_id": ids[0], "title": "改过的标题"}], "标题", "check_drafts")
    for key, val in (("user_id", OTHER), ("project_id", OTHER), ("status", "reject"), ("status", "gate_error"),
                     ("status", "writer_edit")):
        row = c.rows["draft_snapshots"][0]
        keep, row[key] = row[key], val
        _refused(monkeypatch, c, [{"draft_id": ids[0]}], "找不到")
        row[key] = keep
    assert tools.score_drafts(PROJ, [{"draft_id": i} for i in ids], _user_id=ME)["written"] == 2


@pytest.mark.parametrize("later", [{"title": None}, {"title": "换过的标题"}], ids=["same-title", "same-angle"])
def test_an_older_version_of_a_rewritten_draft_is_refused(monkeypatch, later):
    c, drafts, ids = _checked(monkeypatch)
    v2 = {**drafts[0], "title": later["title"] or drafts[0]["title"], "body": distinct_drafts(1, seed=8)[0]["body"]}
    new = tools.check_drafts(PROJ, [v2], _user_id=ME)["results"][0]["draft_id"]
    _stamp(c)
    _refused(monkeypatch, c, [{"draft_id": ids[1]}, {"draft_id": ids[0]}], "index 是 1", "又查过不一样的一稿")
    assert tools.score_drafts(PROJ, [{"draft_id": new}, {"draft_id": ids[1]}], _user_id=ME)["written"] == 2
    assert c.rows["versions"][0]["body"] == v2["body"]


def test_the_newest_id_is_good_even_next_to_an_older_draft(monkeypatch):
    c, drafts, ids = _checked(monkeypatch)
    v2 = {**drafts[1], "body": distinct_drafts(1, seed=8)[0]["body"]}
    new = tools.check_drafts(PROJ, [v2], _user_id=ME)["results"][0]["draft_id"]
    _stamp(c)
    assert tools.score_drafts(PROJ, [{"draft_id": ids[0]}, {"draft_id": new}], _user_id=ME)["written"] == 2


def test_rechecking_the_same_text_does_not_retire_the_first_id(monkeypatch):
    c, drafts, ids = _checked(monkeypatch)
    tools.check_drafts(PROJ, drafts, _user_id=ME)
    _stamp(c)
    assert tools.score_drafts(PROJ, [{"draft_id": i} for i in ids], _user_id=ME)["written"] == 2


def test_a_revision_buried_under_hundreds_of_later_checks_still_counts(monkeypatch):
    """改过的那一稿后面又查了几百篇别的: 旧的 draft_id 照样存不进去(原来只看最近 500 行, 正好把改过的那一稿截掉)。"""
    c, drafts, ids = _checked(monkeypatch, n=1)
    tools.check_drafts(PROJ, [{**distinct_drafts(1, seed=5)[0], "title": drafts[0]["title"]}], _user_id=ME)
    _stamp(c)
    last = c.rows["draft_snapshots"][-1]
    c.rows["draft_snapshots"] += [{**last, "id": f"dddddddd-0000-0000-0000-{i:012d}", "title": f"别的稿子 {i}", "angle_key": f"别的角度 {i}",
                                   "checked_at": f"2099-01-01T00:{i // 60:02d}:{i % 60:02d}+00:00"} for i in range(1200)]
    with pytest.raises(core.DraftIdError, match="分不清要存的是哪一稿"):
        core.fill_drafts_by_id(c, PROJ, [{"draft_id": ids[0]}], user_id=ME)


def test_the_save_still_runs_the_full_gate(monkeypatch):
    c, drafts, ids = _checked(monkeypatch, n=1)
    core.commit_drafts(c, PROJ, [{**drafts[0], "angle_key": None}], user_id=ME)     # 别处先存了同一篇
    out = tools.score_drafts(PROJ, [{"draft_id": ids[0]}], _user_id=ME)
    assert out["written"] == 0 and len(out["rejected"]) == 1


def test_only_the_owner_can_use_it(monkeypatch):
    c, drafts, ids = _checked(monkeypatch)
    with pytest.raises(PermissionError):
        tools.score_drafts(PROJ, [{"draft_id": ids[0]}], _user_id=OTHER)


def test_someone_elses_later_check_does_not_retire_my_id(monkeypatch):
    c = _use(monkeypatch, desk_client())
    mine = distinct_drafts(1)[0]
    my_id = tools.check_drafts(PROJ, [mine], _user_id=WRITER, _team_id=ME)["results"][0]["draft_id"]
    tools.check_drafts(PROJ, [{**distinct_drafts(1, seed=8)[0], "title": mine["title"]}], _user_id=ME, _team_id=ME)
    _stamp(c)
    out = tools.score_drafts(PROJ, [{"draft_id": my_id}], _user_id=WRITER, _team_id=ME)
    assert out["written"] == 1 and c.rows["versions"][0]["body"] == mine["body"]


def test_two_untitled_drafts_are_not_taken_for_one(monkeypatch):
    c = _use(monkeypatch, desk_client())
    a, b = ({**d, "title": ""} for d in distinct_drafts(2))
    first = tools.check_drafts(PROJ, [a], _user_id=ME)["results"][0].get("draft_id")
    tools.check_drafts(PROJ, [b], _user_id=ME)
    _stamp(c)
    assert core.fill_drafts_by_id(c, PROJ, [{"draft_id": first}], user_id=ME)[0]["body"] == a["body"]


@pytest.mark.parametrize("tool", [tools.score_drafts, tools.commit_drafts])
def test_the_reply_says_which_text_was_saved(monkeypatch, tool):
    c, drafts, ids = _checked(monkeypatch)
    out = tool(PROJ, [{"draft_id": ids[0]}, drafts[1]], _user_id=ME)
    assert out["saved_text"] == [{"index": 0, "title": drafts[0]["title"], "opening": drafts[0]["body"][:20],
                                  "chars": len(drafts[0]["body"])}], "传了全文的那篇不用核对"
    assert core.SAVED_BY_ID_NEXT_STEP in out["next_step"]
    _assert_writer_safe(out, "按 id 存档的回包")
    old = tool(PROJ, distinct_drafts(1, seed=7), _user_id=ME)
    assert "saved_text" not in old and core.SAVED_BY_ID_NEXT_STEP not in (old.get("next_step") or "")


def test_a_draft_refused_at_the_save_is_not_listed_as_saved(monkeypatch):
    c, drafts, ids = _checked(monkeypatch)
    core.commit_drafts(c, PROJ, [{**drafts[0], "angle_key": None}], user_id=ME)     # 别处先存了同一篇
    out = tools.score_drafts(PROJ, [{"draft_id": i} for i in ids], _user_id=ME)
    assert out["written"] == 1 and [r["index"] for r in out["saved_text"]] == [1]


def test_the_two_counts_reach_the_call_log():
    """上线后靠这两个数看用没用上: 提前报了几条、几篇是只给 id 存的。"""
    base = {"channel": "rest", "user_id": None, "outcome": "ok", "elapsed_ms": 1, "called_at": None}
    early = {"must": 1, "suggest": 2, "style": 3, "ms": 4}
    row = calllog.build({**base, "tool": "check_drafts", "args": {"project_id": PROJ, "drafts": [{"title": "示例"}]},
                         "sink": {"early": early}, "result": {"summary": {"total": 1, "pass": 1}, "results": []}})
    assert row["meta"]["check"]["early"] == early
    row = calllog.build({**base, "tool": "score_drafts", "sink": {}, "result": {"written": 3},
                         "args": {"project_id": PROJ, "drafts": [{"draft_id": "a"}, {"draft_id": "b", "body": "示例"}, {"body": "示例"}]}})
    assert row["meta"]["by_id"] == 1


def test_the_early_count_is_noted_by_the_tool(monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(calllog, "note", lambda **kw: seen.update(kw))
    _use(monkeypatch, desk_client(memories=[_rule(1, "forbidden_word", {"words": ["示例禁词"]})]))
    d = _drafts(1)[0]
    tools.check_drafts(PROJ, [{**d, "body": d["body"] + "示例禁词"}], _user_id=ME)
    assert {k: seen["early"][k] for k in ("must", "suggest", "style")} == {"must": 1, "suggest": 0, "style": 0}
