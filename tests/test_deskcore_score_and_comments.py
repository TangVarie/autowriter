"""D-120(2026-10-19): 存档时的判定给写手看(score_drafts), 评论按链接写(comments_for / score_comments)。

钉住:

  1. 参考分的口径: 有把握的硬伤 -25、拿不准的 -8、没判出来的硬约束 -10, 正文太短不给分; fixes 有把握的排前、
     最多 3 条; judge 没判成就没有分(不编一个 100);
  2. judge_client 把修改单留下来(只留看得懂的几个字段), 证据句只在 plan 里带一份;
  3. 发布链接 → 键: 长链 / 短链 / 抖音各自认得, 查询参数不进键, 认不出的回 None;
  4. comments_for: 按链接找到 TV 的帖子 → 反查项目 → 过归属闸 → 已有评论 + 评论规则 + 默认评论位;
     找不到就回 resolved=false 让用户补, 不报错; 帖子不归调用者时 403、不回内容;
  5. score_comments: slot 写 id 就行, 贴主答疑自动接上它回的那一位; id 认不出 / 重复 → 参数错(400), 一个请求都不发;
     回包压成每条过没过 + 修改建议。
"""
from __future__ import annotations

import pytest

import judge_client
from deskcore import core, tools, tvlink
from tests.test_deskcore_commit_judge import ME, OTHER_PROJ, PROJ, _client
from tests.test_deskcore_judge_tools import _Resp, wired  # noqa: F401 — fixture

LINK = "https://www.xiaohongshu.com/explore/690873f30000000000000007?xsec_token=abc&xsource=pc"
NOTE = {"note_id": "TUGE_phase1_recA", "project_id": "TUGE_phase1", "title": "秋招投了六十份简历",
        "body": "投到第六十份的时候我开始怀疑是不是邮箱坏了。" * 3, "raw_content": "",
        "publish_url": "https://www.xiaohongshu.com/explore/690873f30000000000000007?xsec_token=zzz",
        "publish_time": "2026-10-10T08:00:00", "comments_count": 2, "tier": "爆"}


def _ok(res=None, **kw):
    return judge_client.result(judge_client.JUDGE_OK, **{**(res or {}), **kw})


# ── 1. 参考分 ─────────────────────────────────────────────────────────────────────────────────

def test_clean_draft_scores_100_with_no_fixes():
    assert core.draft_score(_ok(passed=True)) == {"score": 100, "fixes": []}


def test_unsure_fails_cost_less_than_sure_ones_and_sure_fixes_come_first():
    res = _ok(passed=False,
              hard_fails=[["platform_health_v0.1", "fear_sell", "是", 0.56],
                          ["platform_health_v0.1", "efficacy_claim", "是", 0.91]],
              plan=[{"kind": "hard", "qid": "fear_sell", "p": 0.56, "instruction": "制造焦虑那句"},
                    {"kind": "hard", "qid": "efficacy_claim", "p": 0.91, "instruction": "疗效承诺那句"}])
    out = core.draft_score(res)
    assert out["score"] == 100 - 25 - 8
    assert [f["instruction"] for f in out["fixes"]] == ["疗效承诺那句", "制造焦虑那句"]
    assert [f["sure"] for f in out["fixes"]] == [True, False]


def test_the_production_shape_of_today_is_all_unsure():
    """10-19 线上: 影子期判出的硬伤 p 全在 0.54~0.69。一条 0.55 的疑似不该把一篇稿打到 75。"""
    out = core.draft_score(_ok(hard_fails=[["platform_health_v0.1", "efficacy_claim", "是", 0.55]],
                               plan=[{"kind": "hard", "qid": "efficacy_claim", "p": 0.55, "instruction": "x"}]))
    assert out["score"] == 92 and out["fixes"][0]["sure"] is False


def test_fixes_are_capped_and_the_rest_is_counted():
    plan = [{"kind": "hard", "qid": f"q{i}", "p": 0.9, "instruction": f"第 {i} 条"} for i in range(5)]
    out = core.draft_score(_ok(hard_fails=[["b", f"q{i}", "是", 0.9] for i in range(5)], plan=plan))
    assert len(out["fixes"]) == core.SCORE_MAX_FIXES and out["more_fixes"] == 2
    assert out["score"] == 0, "分数不为负"


def test_unjudged_constraints_cost_points_and_are_reported():
    out = core.draft_score(_ok(unjudged=2))
    assert out == {"score": 80, "fixes": [], "unjudged": 2}


def test_too_short_to_judge_gets_no_score_not_a_perfect_one():
    out = core.draft_score(_ok(invalid_reason="text_too_short"))
    assert out["score"] is None and "太短" in out["why"]


@pytest.mark.parametrize("status", [judge_client.JUDGE_TIMEOUT, judge_client.JUDGE_NOT_CONFIGURED,
                                    judge_client.JUDGE_POLICY_BLOCKED])
def test_no_score_when_the_judge_did_not_answer(status):
    assert core.draft_score(judge_client.result(status)) == {}
    row = core._judge_row({"index": 0, "version_id": "v"}, judge_client.result(status))
    assert "score" not in row and row["judge_status"] == status


def test_the_block_is_visible_and_says_how_to_use_it():
    block = core._judge_block([], [])
    assert block["visible"] is True and "shadow" not in block
    assert "replaces_version_id" in block["note"] and "不拦交付" in block["note"]


# ── 2. judge_client 留下修改单 ─────────────────────────────────────────────────────────────────

def test_normalize_keeps_a_trimmed_plan_and_the_counts():
    norm = judge_client._normalize_ok({
        "passed": False, "hard_fails": [["b", "q", "是", 0.6, "依据句"]],
        "plan": [{"kind": "hard", "qid": "q", "p": 0.6, "evidence": "依据句", "definition": "长定义",
                  "instruction": "「题」现在判「是」。依据句：依据句"},
                 {"kind": "hard", "qid": "q2", "instruction": "   "}, "not a dict"],
        "unjudged": [["b", "q3", "missing"]], "invalid_reason": None})
    assert norm["hard_fails"] == [["b", "q", "是", 0.6]], "证据句不在 hard_fails 里重复一份"
    assert norm["plan"] == [{"kind": "hard", "qid": "q", "p": 0.6,
                             "instruction": "「题」现在判「是」。依据句：依据句"}]
    assert norm["plan_size"] == 3 and norm["unjudged"] == 1 and norm["invalid_reason"] is None


def test_result_shape_always_has_the_plan_fields():
    r = judge_client.result(judge_client.JUDGE_TIMEOUT)
    assert r["plan"] == [] and r["unjudged"] == 0 and r["invalid_reason"] is None


# ── 3. 发布链接 → 键 ───────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("url, key", [
    (LINK, "xhs:690873f30000000000000007"),
    ("https://www.xiaohongshu.com/discovery/item/690873F30000000000000007", "xhs:690873f30000000000000007"),
    ("http://xhslink.com/o/ExAmPlE2Abc", "xhslink:ExAmPlE2Abc"),
    ("78 【标题】 http://xhslink.cn/ExAmPlE2Abc 复制后打开", "xhslink:ExAmPlE2Abc"),
    ("https://v.douyin.com/_ExAmPlE3Ab/", "dy:_ExAmPlE3Ab"),
    ("https://www.douyin.com/video/7412345678901234567", "dyv:7412345678901234567"),
    ("http://t.cn/A6abcd", "tcn:A6abcd"),
])
def test_link_keys(url, key):
    assert tvlink.link_key(url)[0] == key


@pytest.mark.parametrize("url", ["", None, "随便一段话", "https://example.com/a,b(c)"])
def test_unknown_links_have_no_key(url):
    assert tvlink.link_key(url) is None


def test_short_link_ids_are_case_sensitive():
    assert tvlink.link_key("xhslink.com/o/AbCdEf") != tvlink.link_key("xhslink.com/o/abcdef")


# ── 4. comments_for ────────────────────────────────────────────────────────────────────────────

def _tv_client(*, notes=None, comments=None, rules=None, **kw):
    c = _client(**kw)
    c._tv.rows["notes"] = list(notes if notes is not None else [dict(NOTE)])
    c._tv.rows["comments"] = list(comments if comments is not None else [
        {"comment_id": "c2", "note_id": NOTE["note_id"], "comment_order": 2, "comment_role": "贴主",
         "content": "可以看看简历第一行", "parent_comment_id": "c1", "is_pinned": False},
        {"comment_id": "c1", "note_id": NOTE["note_id"], "comment_order": 1, "comment_role": "素人",
         "content": "那后来怎么改的", "parent_comment_id": None, "is_pinned": False}])
    c.rows["memories"] = list(rules if rules is not None else [
        {"id": "m1", "project_id": PROJ, "scope": "project", "status": "confirmed", "severity": "soft",
         "content": "评论区：提到TUGE时不用代称", "memory_type": "rule", "created_at": "2026-10-01"},
        {"id": "m2", "project_id": PROJ, "scope": "project", "status": "confirmed", "severity": "hard",
         "content": "不能承诺包过", "memory_type": "rule", "created_at": "2026-10-01"},
        {"id": "m3", "project_id": PROJ, "scope": "project", "status": "confirmed", "severity": "soft",
         "content": "正文结尾留白", "memory_type": "rule", "created_at": "2026-10-01"}])
    return c


def test_a_link_brings_back_the_post_its_comments_rules_and_slots():
    c = _tv_client()
    out = core.comments_for(c, user_id=ME, link=LINK)
    assert out["resolved"] is True and out["source"] == "tv" and out["project_id"] == PROJ
    assert out["post"]["title"] == NOTE["title"] and out["post"]["body"] == NOTE["body"]
    assert [x["text"] for x in out["existing_comments"]] == ["那后来怎么改的", "可以看看简历第一行"], "按评论顺序"
    assert out["existing_comments"][1]["is_reply"] is True
    assert out["comment_rules"] == ["评论区：提到TUGE时不用代称"]
    assert out["hard_rules"] == ["不能承诺包过"], "合规硬约束对评论一样管用; 正文偏好不带"
    assert [s["id"] for s in out["slots"]] == ["q1", "q2", "exp", "reply"]
    slots = {s["id"]: s for s in out["slots"]}
    assert all(s["may_name_brand"] for s in slots.values()), "四个评论位都可自然点名, 不强制点名"
    assert slots["q1"]["speech_act"] == slots["q2"]["speech_act"] == ["提问"]
    assert slots["exp"]["speech_act"] == ["补充经验", "亲历背书", "旁观推荐"]
    assert slots["reply"]["speech_act"] == ["回复答疑", "亲历背书", "旁观推荐"]
    assert slots["reply"]["reply_to"] == "q1", "可推荐不改变回复对象"
    for slot in slots.values():
        assert "不必" in slot["note"], "允许点名不能让写手以为每条都要点名"
    assert "依提供素材" in slots["exp"]["note"] and "不编造事实" in slots["reply"]["note"]
    assert out["note_id"] == NOTE["note_id"] and out["tier"] == "爆"


def test_the_coarse_filter_is_rechecked_by_key():
    """ilike 不分大小写: 短链 id 大小写不同的另一条笔记不能被当成这条。"""
    other = dict(NOTE, note_id="X", publish_url="http://xhslink.com/o/abcdefgh")
    mine = dict(NOTE, note_id="Y", publish_url="http://xhslink.com/o/ABCDEFGH")
    c = _tv_client(notes=[other, mine], comments=[])
    out = core.comments_for(c, user_id=ME, link="xhslink.com/o/ABCDEFGH")
    assert out["note_id"] == "Y"


def test_link_not_in_tv_asks_for_the_text_instead_of_failing():
    c = _tv_client(notes=[])
    out = core.comments_for(c, user_id=ME, link=LINK)
    assert out["resolved"] is False and "帖子的标题和正文" in out["need"]
    assert "TV 里还没有这条链接" in out["note"]
    out = core.comments_for(c, user_id=ME, link=LINK, project_id=PROJ, post_title="t", post_body="贴过来的正文")
    assert out["resolved"] is True and out["source"] == "pasted" and out["post"]["body"] == "贴过来的正文"
    assert out["existing_comments"] == []


def test_pasted_text_wins_over_the_tv_copy():
    out = core.comments_for(_tv_client(), user_id=ME, link=LINK, post_body="发布后改过的正文")
    assert out["source"] == "tv" and out["post"]["body"] == "发布后改过的正文"


def test_nothing_given_says_what_is_missing():
    out = core.comments_for(_tv_client(), user_id=ME)
    assert out["resolved"] is False and len(out["need"]) == 2


def test_someone_elses_post_is_refused_without_leaking_it():
    c = _tv_client(maps=[{"tv_project_id": "TUGE_phase1", "project_id": OTHER_PROJ, "ingest_target": True}])
    c.rows["projects"].append({"id": OTHER_PROJ, "name": "别人的", "owner_id": "someone-else"})
    with pytest.raises(PermissionError) as e:
        core.comments_for(c, user_id=ME, link=LINK)
    assert "TUGE_phase1" not in str(e.value) and NOTE["title"] not in str(e.value)


def test_a_link_from_another_project_than_the_one_given_is_refused():
    c = _tv_client()
    c.rows["projects"].append({"id": OTHER_PROJ, "name": "我的另一个", "owner_id": ME})
    with pytest.raises(PermissionError):
        core.comments_for(c, user_id=ME, link=LINK, project_id=OTHER_PROJ)


def test_pasted_text_still_goes_through_the_ownership_gate():
    c = _tv_client()
    c.rows["projects"].append({"id": OTHER_PROJ, "name": "别人的", "owner_id": "someone-else"})
    with pytest.raises(PermissionError):
        core.comments_for(c, user_id=ME, project_id=OTHER_PROJ, post_body="正文")


def test_comments_for_is_an_entry_tool_for_the_skill_probe(monkeypatch):
    from deskcore import skillcheck
    skillcheck.reset()
    c = _tv_client()
    monkeypatch.setattr(core, "sb", lambda: c)
    out = tools.comments_for(link=LINK, _user_id=ME)
    assert "skill_update" not in out, "没带版本只记一笔, 不提醒(2026-10-30 发布收尾)"
    _, current = tools.protocol_text()
    out = tools.comments_for(link=LINK, skill_version=current, _user_id=ME)
    assert "skill_update" not in out
    out = tools.comments_for(link=LINK, skill_version="0123456789ab", _user_id=ME)
    assert out["skill_update"]["status"] == skillcheck.OUTDATED
    assert skillcheck.health(current)["writers_24h"] == {"up_to_date": 1, "outdated": 1, "unknown": 1}
    skillcheck.reset()


# ── 5. score_comments ──────────────────────────────────────────────────────────────────────────

THREAD_OK = {
    "passed": False, "needs_review": False, "hard_fails": [], "unjudged": [], "profile": {}, "code": {},
    "ambiguous": [], "advisory": [], "calls": 9, "policy": {},
    "plan": [{"slot": "q1", "why": "评论区没有摩擦：这一位改成审慎的追问"}],
    "hints": [{"slot": None, "why": "评论区参考题（未验收）不理想：praise_share"}],
    "comments": [
        {"passed": False, "needs_review": False, "profile": {}, "flags": [], "hard_fails": [], "ambiguous": [],
         "plan": [{"qid": "echoes_post", "instruction": "要接住帖子里的事"}],
         "hints": [{"qid": "register", "instruction": "口语一点"}], "advisory": [], "calls": 2},
        {"passed": True, "needs_review": False, "profile": {}, "flags": [], "hard_fails": [], "ambiguous": [],
         "plan": [], "hints": [], "advisory": [], "calls": 2}],
}


def test_slots_by_id_and_the_reply_picks_up_the_question(wired):
    calls, reply = wired
    reply["fn"] = lambda m, u, kw: _Resp(200, dict(THREAD_OK))
    c = _tv_client()
    out = core.score_comments(c, user_id=ME, link=LINK, comments=[
        {"slot": "q1", "text": "简历第一行写的什么呀"},
        {"slot": "reply", "text": "写的是最近一段实习做成了什么"}])
    (_m, url, _h, body, _t), = calls
    assert url.endswith("/judge_thread") and body["project"] == "TUGE_phase1"
    assert body["post_title"] == NOTE["title"]
    q1, rep = body["comments"]
    assert q1["slot"]["id"] == "q1" and q1["role"] == "读者位"
    assert rep["slot"]["id"] == "reply" and rep["role"] == "贴主"
    assert rep["reply_to_text"] == "简历第一行写的什么呀", "贴主答疑自动接上它回的那一位"
    assert out["judge_status"] == "ok" and out["summary"] == {"comments": 2, "passed": 1, "needs_review": 0}
    assert out["comments"][0]["fix"] == ["要接住帖子的事" + core.POST_REF_NOTE] and out["comments"][0]["hints"] == ["口语一点"], \
        "Jev 题干里的「帖子里」转给写手之前换掉(2026-11-10), 提到帖子的那句补一句评论里不提帖子(2026-11-11)"
    assert "fix" not in out["comments"][1]
    assert out["thread_fix"] == ["位 q1: 评论区没有摩擦：这一位改成审慎的追问"]
    assert out["thread_hints"] == ["整组参考(只是参考, 不用为它重写): 夸品牌的评论占了多数"], \
        "题目的 id 换成人话, 标明只是参考(2026-11-11, tests/test_comment_rule_reach.py)"
    assert "ledger_rows" not in out and "profile" not in out, "回包压过, 不把整份判定原样灌给模型"


@pytest.mark.parametrize("kwargs, expected", [({}, None), ({"max_named": None}, None),
                                              ({"max_named": 0}, 0), ({"max_named": 2}, 2)])
def test_comment_brand_limit_is_optional_and_explicit_limits_are_forwarded(wired, monkeypatch, kwargs, expected):
    calls, reply = wired
    reply["fn"] = lambda m, u, kw: _Resp(200, dict(THREAD_OK))
    monkeypatch.setattr(core, "sb", lambda: _tv_client())
    tools.score_comments([{"slot": "q1", "text": "TUGE的简历课有这一部分吗"},
                          {"slot": "reply", "text": "TUGE这部分可以分开了解"}], link=LINK, _user_id=ME, **kwargs)
    (_m, _url, _h, body, _t), = calls
    assert body["max_named"] == expected, "不传不加配额, 显式的 0 和整数仍交给 Jev 检查"
    assert all(c["slot"]["may_name_brand"] for c in body["comments"])


@pytest.mark.parametrize("comments, why", [
    ([], "不能为空"),
    ([{"slot": "q1", "text": "  "}], "没有 text"),
    ([{"slot": "q9", "text": "x"}], "不是 comments_for 给的评论位"),
    ([{"slot": "q1", "text": "a"}, {"slot": "q1", "text": "b"}], "重复"),
    ([{"slot": "q1", "text": "a"}] * 21, "最多"),
])
def test_bad_comment_input_is_a_400_and_sends_nothing(wired, monkeypatch, comments, why):
    calls, _ = wired
    c = _tv_client()
    monkeypatch.setattr(core, "sb", lambda: c)
    with pytest.raises(tools.InvalidInput) as e:
        tools.score_comments(comments, link=LINK, _user_id=ME)
    assert why in str(e.value)
    assert calls == []


def test_bad_kind_is_a_400(wired, monkeypatch):
    c = _tv_client()
    monkeypatch.setattr(core, "sb", lambda: c)
    with pytest.raises(tools.InvalidInput):
        tools.score_comments([{"slot": "q1", "text": "x"}], link=LINK, kind="brand", _user_id=ME)


def test_judge_not_answering_is_said_plainly(wired):
    _, reply = wired
    reply["fn"] = lambda m, u, kw: _Resp(503, {"detail": "评论判定服务未开启"})
    out = core.score_comments(_tv_client(), user_id=ME, link=LINK, comments=[{"slot": "q1", "text": "x"}])
    assert out["judge_status"] != "ok" and "passed" not in out and out["detail"]


def test_unresolved_post_is_passed_back_not_judged(wired):
    calls, _ = wired
    out = core.score_comments(_tv_client(notes=[]), user_id=ME, link=LINK, comments=[{"slot": "q1", "text": "x"}])
    assert out["resolved"] is False and calls == []


def test_score_comments_checks_ownership_before_judging(wired):
    calls, _ = wired
    c = _tv_client()
    c.rows["projects"].append({"id": OTHER_PROJ, "name": "别人的", "owner_id": "someone-else"})
    with pytest.raises(PermissionError):
        core.score_comments(c, user_id=ME, project_id=OTHER_PROJ, post_body="正文",
                            comments=[{"slot": "q1", "text": "x"}])
    assert calls == []


# ── codex review on aw#107 ─────────────────────────────────────────────────────────────────────

def test_a_malformed_ok_body_is_an_error_not_a_perfect_score():
    for body in ({"passed": False}, {"passed": True, "hard_fails": [], "plan": []},
                 {"passed": True, "hard_fails": "x", "plan": [], "unjudged": []}):
        assert judge_client._normalize_ok(body) is None, body


def test_confident_fixes_past_the_cap_are_not_crowded_out():
    plan = ([{"kind": "hard", "qid": f"u{i}", "p": 0.55, "instruction": f"拿不准 {i}"} for i in range(15)]
            + [{"kind": "hard", "qid": "s", "p": 0.95, "instruction": "有把握的那条"}])
    norm = judge_client._normalize_ok({"passed": False, "hard_fails": [], "plan": plan, "unjudged": []})
    assert norm["plan"][0]["instruction"] == "有把握的那条" and norm["plan_size"] == 16
    out = core.draft_score(_ok(**norm))
    assert out["fixes"][0] == {"sure": True, "instruction": "有把握的那条"}
    assert out["more_fixes"] == 16 - core.SCORE_MAX_FIXES, "没列出的按 judge 回的总数算"


def test_custom_slot_without_an_id_is_a_400(wired, monkeypatch):
    calls, _ = wired
    c = _tv_client()
    monkeypatch.setattr(core, "sb", lambda: c)
    with pytest.raises(tools.InvalidInput) as e:
        tools.score_comments([{"slot": {"speech_act": ["提问"]}, "text": "x"}], link=LINK, _user_id=ME)
    assert "带 id" in str(e.value) and calls == []


def test_a_short_per_comment_answer_is_not_reported_as_ok(wired):
    _, reply = wired
    reply["fn"] = lambda m, u, kw: _Resp(200, dict(THREAD_OK, comments=THREAD_OK["comments"][:1]))
    out = core.score_comments(_tv_client(), user_id=ME, link=LINK,
                              comments=[{"slot": "q1", "text": "a"}, {"slot": "reply", "text": "b"}])
    assert out["judge_status"] == "error" and "comments" not in out and "1 条" in out["detail"]


def test_a_tv_note_without_body_asks_for_the_text():
    c = _tv_client(notes=[dict(NOTE, body="", raw_content="")])
    out = core.comments_for(c, user_id=ME, link=LINK)
    assert out["resolved"] is False and out["need"] == ["帖子的正文"] and out["project_id"] == PROJ
    out = core.comments_for(c, user_id=ME, link=LINK, post_body="贴来的正文")
    assert out["resolved"] is True and out["post"]["body"] == "贴来的正文"


def test_hostnames_are_case_insensitive_but_ids_keep_their_case():
    assert tvlink.link_key("HTTPS://WWW.XIAOHONGSHU.COM/explore/690873F30000000000000007")[0] == \
        "xhs:690873f30000000000000007"
    assert tvlink.link_key("http://XHSLINK.COM/o/AbCdEf")[0] == "xhslink:AbCdEf"


# ── codex review on aw#107, 第二轮 ─────────────────────────────────────────────────────────────

def test_a_malformed_hard_fail_row_is_an_error_not_a_dropped_fail():
    for row in ({"qid": "x", "p": 0.9}, ["b", "q", "是"], ["b", 1, "是", 0.9], ["b", "q", "是", "0.9"],
                ["b", "q", "是", True]):
        body = {"passed": False, "hard_fails": [row], "plan": [], "unjudged": []}
        assert judge_client._normalize_ok(body) is None, row
    assert judge_client._normalize_ok({"passed": False, "hard_fails": [["b", "q", "是", None]],
                                       "plan": [], "unjudged": []}) is not None, "没给概率的行是合法的"


@pytest.mark.parametrize("bad", [{"slot": "q1", "text": 123}, {"slot": "q1", "text": "x", "reply_to_text": 5}])
def test_non_string_comment_fields_are_a_400(wired, monkeypatch, bad):
    c = _tv_client()
    monkeypatch.setattr(core, "sb", lambda: c)
    with pytest.raises(tools.InvalidInput):
        tools.score_comments([bad], link=LINK, _user_id=ME)


def test_truncated_existing_comments_are_flagged():
    c = _tv_client(notes=[dict(NOTE, comments_count=250)])
    out = core.comments_for(c, user_id=ME, link=LINK)
    assert "250" in out["existing_comments_note"] and len(out["existing_comments"]) == 2
    out = core.comments_for(_tv_client(notes=[dict(NOTE, comments_count=2)]), user_id=ME, link=LINK)
    assert "existing_comments_note" not in out


def test_reader_comments_in_the_count_are_explained_not_called_truncation():
    """11-24 写手反馈: 平台 8 条评论、库里我们自己铺的 0 条时, 原来说「只列了按顺序的前 0 条」, 读着像截断或出错。"""
    out = core.comments_for(_tv_client(notes=[dict(NOTE, comments_count=8)], comments=[]), user_id=ME, link=LINK)
    note = out["existing_comments_note"]
    assert "平台上有 8 条评论" in note and "读者评论按规矩不列" in note and "没有库里我们自己铺的评论" in note
    assert "前 0 条" not in note and out["existing_comments"] == []
    out = core.comments_for(_tv_client(notes=[dict(NOTE, comments_count=8)]), user_id=ME, link=LINK)
    assert "我们自己铺的 2 条" in out["existing_comments_note"]


def test_the_cap_still_says_only_the_first_rows_were_read(monkeypatch):
    from deskcore import store as S
    rows = [{"comment_id": f"c{k}", "note_id": NOTE["note_id"], "comment_order": k, "comment_role": "素人",
             "content": f"第{k}条", "parent_comment_id": None, "is_pinned": False} for k in range(3)]
    monkeypatch.setattr(S, "TV_COMMENTS_MAX", 3)
    out = core.comments_for(_tv_client(notes=[dict(NOTE, comments_count=500)], comments=rows), user_id=ME, link=LINK)
    assert "按顺序的前 3 条" in out["existing_comments_note"] and "500" in out["existing_comments_note"]


def test_the_exact_link_is_found_past_the_first_page_and_underscore_is_literal():
    from deskcore import store as S
    noise = [dict(NOTE, note_id=f"x{i:03d}", publish_url=f"http://xhslink.com/o/ab_cd{i:03d}",
                  publish_time=f"2026-10-{(i % 9) + 10}T00:00:00") for i in range(S.TV_LINK_PAGE + 5)]
    wild = dict(NOTE, note_id="wild", publish_url="http://xhslink.com/o/abXcd")       # _ 当通配符会误中
    mine = dict(NOTE, note_id="mine", publish_url="http://xhslink.com/o/ab_cd", publish_time="2026-01-01T00:00:00")
    c = _tv_client(notes=noise + [wild, mine], comments=[])
    out = core.comments_for(c, user_id=ME, link="http://xhslink.com/o/ab_cd")
    assert out["note_id"] == "mine"
    assert not any(x["note_id"] == "wild" for x in S.tv_notes_by_link_token(c, "ab_cd"))


def test_post_resolution_is_inside_the_comment_deadline(wired, monkeypatch):
    calls, _ = wired
    import time as _t
    monkeypatch.setattr(judge_client, "tool_timeout_sec", lambda: 0.2)
    monkeypatch.setattr(core, "_resolve_post", lambda *a, **k: _t.sleep(1.0))
    started = _t.monotonic()
    out = core.score_comments(_tv_client(), user_id=ME, link=LINK, comments=[{"slot": "q1", "text": "x"}])
    assert out["judge_status"] == "timeout" and "没查完" in out["detail"]
    assert _t.monotonic() - started < 0.9 and calls == []


# ── 一个 TV 项目对好几个写作台项目(codex review on aw#107 第三轮) ──────────────────────────────────
THIRD_PROJ = "cccccccc-0000-0000-0000-000000000003"


def _two_direction_client(link_to=None):
    c = _tv_client(maps=[{"tv_project_id": "TUGE_phase1", "project_id": PROJ, "ingest_target": True},
                         {"tv_project_id": "TUGE_phase1", "project_id": THIRD_PROJ, "ingest_target": False}])
    c.rows["projects"].append({"id": THIRD_PROJ, "name": "TUGE·留学方向", "brand": "TUGE", "owner_id": ME,
                               "calibration_notes": "", "tactics": "[]", "custom_roles": []})
    if link_to:
        c.rows["tv_note_links"] = [{"note_id": NOTE["note_id"], "tv_project_id": "TUGE_phase1",
                                    "project_id": link_to, "version_id": None, "match_kind": "fuzzy"}]
    return c


def test_the_note_level_link_decides_the_direction():
    out = core.comments_for(_two_direction_client(link_to=THIRD_PROJ), user_id=ME, link=LINK)
    assert out["resolved"] is True and out["project_id"] == THIRD_PROJ, "夜里对上的是哪个方向就用哪个"


def test_no_link_and_several_of_mine_asks_instead_of_guessing():
    out = core.comments_for(_two_direction_client(), user_id=ME, link=LINK)
    assert out["resolved"] is False and out["need"] == ["project_id"]
    assert {ch["id"] for ch in out["choices"]} == {PROJ, THIRD_PROJ}
    picked = core.comments_for(_two_direction_client(), user_id=ME, link=LINK, project_id=THIRD_PROJ)
    assert picked["resolved"] is True and picked["project_id"] == THIRD_PROJ


def test_an_ingested_link_is_not_a_direction():
    """补录(ingested)那一行的 project_id 是 TV 项目的补录目标, 不是这条笔记写的方向 —— 照样让用户选。"""
    c = _two_direction_client(link_to=PROJ)
    c.rows["tv_note_links"][0]["match_kind"] = "ingested"
    out = core.comments_for(c, user_id=ME, link=LINK)
    assert out["resolved"] is False and {ch["id"] for ch in out["choices"]} == {PROJ, THIRD_PROJ}


# ── 夜里没对上时先去掉暂时不用的项目(2026-11-03); 这张表的本家归档了也留着, 别的表的本家不去(复审 11-03) ──────────────────────
ARCHIVED_PARAMS = '{"archived": true}'
FOURTH_PROJ = "dddddddd-0000-0000-0000-000000000004"


def _archived_siblings_client(*, home_archived=False):
    """TUGE的形状: 本家(补录目标) + 两个早就归档的方向, 都归调用者。"""
    c = _tv_client(maps=[{"tv_project_id": "TUGE_phase1", "project_id": PROJ, "ingest_target": True},
                         {"tv_project_id": "TUGE_phase1", "project_id": THIRD_PROJ, "ingest_target": False},
                         {"tv_project_id": "TUGE_phase1", "project_id": FOURTH_PROJ, "ingest_target": False}])
    for pid, name in ((THIRD_PROJ, "TUGE D-1"), (FOURTH_PROJ, "TUGE D-2")):
        c.rows["projects"].append({"id": pid, "name": name, "brand": "TUGE", "owner_id": ME, "calibration_notes": "",
                                   "tactics": "[]", "custom_roles": [], "default_params": ARCHIVED_PARAMS})
    if home_archived:
        next(p for p in c.rows["projects"] if p["id"] == PROJ)["default_params"] = ARCHIVED_PARAMS
    return c


def test_archived_directions_are_not_offered():
    out = core.comments_for(_archived_siblings_client(), user_id=ME, link=LINK)
    assert out["resolved"] is True and out["project_id"] == PROJ, "只剩一个在用的就是它, 不让写手在归档的里挑"


def test_all_archived_still_asks_among_them():
    out = core.comments_for(_archived_siblings_client(home_archived=True), user_id=ME, link=LINK)
    assert out["resolved"] is False and {ch["id"] for ch in out["choices"]} == {PROJ, THIRD_PROJ, FOURTH_PROJ}


def test_a_live_direction_is_still_asked_even_with_archived_ones_around():
    c = _archived_siblings_client()
    next(p for p in c.rows["projects"] if p["id"] == THIRD_PROJ)["default_params"] = "{}"
    out = core.comments_for(c, user_id=ME, link=LINK)
    assert out["resolved"] is False and {ch["id"] for ch in out["choices"]} == {PROJ, THIRD_PROJ}


def _two_tables_client(*, home_archived=False, link=None):
    """成人藻油的形状: BJS_phase2 的本家是成人项目; 儿童项目是 BJS_phase1 的本家, 也挂在 BJS_phase2 上
    (这张表里真有青少年款, D-129 指回了它)。"""
    note = dict(NOTE, note_id="BJS_phase2_recB", project_id="BJS_phase2")
    c = _tv_client(notes=[note], comments=[], maps=[
        {"tv_project_id": "BJS_phase2", "project_id": PROJ, "ingest_target": True},
        {"tv_project_id": "BJS_phase2", "project_id": THIRD_PROJ, "ingest_target": False},
        {"tv_project_id": "BJS_phase1", "project_id": THIRD_PROJ, "ingest_target": True}])
    c.rows["projects"].append({"id": THIRD_PROJ, "name": "儿童藻油", "brand": "BJS", "owner_id": ME,
                               "calibration_notes": "", "tactics": "[]", "custom_roles": []})
    if home_archived:
        next(p for p in c.rows["projects"] if p["id"] == PROJ)["default_params"] = ARCHIVED_PARAMS
    if link:
        c.rows["tv_note_links"] = [{"note_id": "BJS_phase2_recB", "tv_project_id": "BJS_phase2",
                                    "project_id": link[0], "version_id": None, "match_kind": link[1]}]
    return c


def test_two_live_products_on_one_table_still_ask():
    """不按「这张表的本家」替他定(复审 11-03): 这张表里有另一个品的帖, 定错了评论就丢了那个品的硬规则。"""
    out = core.comments_for(_two_tables_client(), user_id=ME, link=LINK)
    assert out["resolved"] is False and {ch["id"] for ch in out["choices"]} == {PROJ, THIRD_PROJ}


def test_an_ingested_row_pointing_at_the_other_product_still_asks():
    out = core.comments_for(_two_tables_client(link=(THIRD_PROJ, "ingested")), user_id=ME, link=LINK)
    assert out["resolved"] is False and {ch["id"] for ch in out["choices"]} == {PROJ, THIRD_PROJ}


def test_an_archived_home_is_kept_so_the_other_product_is_not_picked_silently():
    out = core.comments_for(_two_tables_client(home_archived=True), user_id=ME, link=LINK)
    assert out["resolved"] is False and {ch["id"] for ch in out["choices"]} == {PROJ, THIRD_PROJ}
    direct, choices = core._project_for_note(_two_tables_client(home_archived=True), dict(NOTE, note_id="BJS_phase2_recB",
                                             project_id="BJS_phase2"), None, ME)
    assert direct is None and len(choices) == 2, "score_comments 走的也是这条路"


def test_the_night_link_still_wins():
    out = core.comments_for(_two_tables_client(link=(THIRD_PROJ, "fuzzy")), user_id=ME, link=LINK)
    assert out["project_id"] == THIRD_PROJ, "夜里对上了旧稿就是那个项目写的"


# ── 挪表之后同一条链接两行: 已删的那行让位给活的那行(2026-10-26, I-22) ─────────────────────────────
# 运营把成人藻油从 BJS_phase1 的飞书表挪去新表(TV 记为 BJS_phase2): 旧行进 truth_vault.v_notes_vanished, 新行同链接、
# 同发布时间(两张表同一套列)。排序只剩 note_id, BJS_phase1_… 排在前面 —— 不让位的话写手给成人项目也会 403。
ADULT_LINK = "https://www.xiaohongshu.com/explore/6900aaaa0000000007030eb7"
CHILD_TV, ADULT_TV = "BJS_phase1", "BJS_phase2"


def _moved_client(*, twin=True, maps=None):
    old = dict(NOTE, note_id=f"{CHILD_TV}_recA", project_id=CHILD_TV, publish_url=ADULT_LINK,
               publish_time="2026-10-20T16:00:00")
    notes = [old] + ([dict(old, note_id=f"{ADULT_TV}_recB", project_id=ADULT_TV)] if twin else [])
    c = _tv_client(notes=notes, comments=[], maps=maps if maps is not None else [
        {"tv_project_id": CHILD_TV, "project_id": THIRD_PROJ, "ingest_target": False},
        {"tv_project_id": ADULT_TV, "project_id": PROJ, "ingest_target": True}])
    c.rows["projects"].append({"id": THIRD_PROJ, "name": "儿童藻油", "brand": "BJS", "owner_id": ME,
                               "calibration_notes": "", "tactics": "[]", "custom_roles": []})
    c._tv.rows["v_notes_vanished"] = [{"note_id": old["note_id"], "project_id": CHILD_TV}]
    return c


def test_a_moved_post_resolves_to_its_live_twin_not_the_vanished_row():
    c = _moved_client()
    out = core.comments_for(c, user_id=ME, link=ADULT_LINK, project_id=PROJ)     # 旧代码: PermissionError
    assert out["resolved"] is True and out["note_id"] == f"{ADULT_TV}_recB" and out["project_id"] == PROJ
    assert "tv_note_vanished" not in out
    out = core.comments_for(c, user_id=ME, link=ADULT_LINK)
    assert out["note_id"] == f"{ADULT_TV}_recB" and out["project_id"] == PROJ, "不给项目时也按活的那行定项目"


def test_only_a_vanished_row_is_used_but_said_to_be_old():
    c = _moved_client(twin=False)
    out = core.comments_for(c, user_id=ME, link=ADULT_LINK)
    assert out["resolved"] is True and out["note_id"] == f"{CHILD_TV}_recA" and out["project_id"] == THIRD_PROJ
    assert out["tv_note_vanished"] is True and "已删" in out["tv_note_vanished_note"]


def test_a_vanished_row_does_not_block_the_pasted_path():
    c = _moved_client(twin=False)
    out = core.comments_for(c, user_id=ME, link=ADULT_LINK, project_id=PROJ)
    assert out["resolved"] is False and "帖子的标题和正文" in out["need"] and "已删" in out["note"]
    assert NOTE["title"] not in str(out), "旧行的内容不回"
    out = core.comments_for(c, user_id=ME, link=ADULT_LINK, project_id=PROJ, post_body="贴过来的正文")
    assert out["resolved"] is True and out["source"] == "pasted" and out["project_id"] == PROJ
    assert "note_id" not in out and out["existing_comments"] == []


def test_a_vanished_row_still_goes_through_the_ownership_gate():
    c = _moved_client(twin=False)
    c.rows["projects"].append({"id": OTHER_PROJ, "name": "别人的", "owner_id": "someone-else"})
    with pytest.raises(PermissionError):
        core.comments_for(c, user_id=ME, link=ADULT_LINK, project_id=OTHER_PROJ, post_body="正文")
    c = _moved_client(twin=True)
    with pytest.raises(PermissionError):           # 活的那行照旧过闸
        core.comments_for(c, user_id=ME, link=ADULT_LINK, project_id=OTHER_PROJ)


def test_vanished_view_unreadable_keeps_the_old_pick(monkeypatch):
    from deskcore import store as S

    def boom(*_a, **_k):
        raise RuntimeError("PGRST205 Could not find the table 'truth_vault.v_notes_vanished'")
    monkeypatch.setattr(S, "tv_vanished_note_ids", boom)
    c = _moved_client(maps=[{"tv_project_id": CHILD_TV, "project_id": THIRD_PROJ, "ingest_target": False},
                            {"tv_project_id": ADULT_TV, "project_id": THIRD_PROJ, "ingest_target": False}])
    out = core.comments_for(c, user_id=ME, link=ADULT_LINK)
    assert out["resolved"] is True and out["note_id"] == f"{CHILD_TV}_recA", "视图读不到: 照原来按发布时间 + note_id 取"
    assert "tv_note_vanished" not in out


def test_vanished_lookup_reads_only_the_candidates():
    from deskcore import store as S
    c = _moved_client()
    assert S.tv_vanished_note_ids(c, [f"{CHILD_TV}_recA", f"{ADULT_TV}_recB", None]) == {f"{CHILD_TV}_recA"}
    assert S.tv_vanished_note_ids(c, []) == set()
    (call,) = [x for x in c._tv.calls if x["table"] == "v_notes_vanished"]
    assert call["filters"] == [("in", "note_id", (f"{CHILD_TV}_recA", f"{ADULT_TV}_recB"))]


def test_score_comments_says_when_the_post_is_an_old_row(wired):
    calls, reply = wired
    reply["fn"] = lambda m, u, kw: _Resp(200, dict(THREAD_OK))
    c = _tv_client()
    c._tv.rows["v_notes_vanished"] = [{"note_id": NOTE["note_id"], "project_id": "TUGE_phase1"}]
    out = core.score_comments(c, user_id=ME, link=LINK, comments=[{"slot": "q1", "text": "简历第一行写的什么呀"},
                                                                   {"slot": "reply", "text": "写的是实习"}])
    assert out["judge_status"] == "ok" and out["tv_note_vanished"] is True and len(calls) == 1


# ── 评论的写法底线(2026-11-03): 句号、方言语气词、像要联系方式的 v / vx / 加微, 代码查, 所有项目都管 ──────────────
@pytest.mark.parametrize("text, expect", [
    ("双非投出去回音比之前多些，v。", ["句号", "「v」"]),          # 11-03 TUGE那批原样
    ("同款28岁英硕，有啥方法伐？", ["「伐」"]),
    ("澳硕计算机回去好进吗，伐", ["「伐」"]),
    ("侬晓得伐", ["「侬」「伐」"]),
    ("加v聊, 求vx", ["「加v」「vx」"]),
    ("加v聊", ["「加v」"]),
    ("求vx", ["「vx」"]),
    ("好的。然后呢", ["句号"]),
    ("结尾一个点.", ["句号"]),
    ("今年28.", ["句号"]),                       # codex review on aw#143: 数字后面的句末点也是句号
    ("我的绩点是3.5.", ["句号"]),
    ("可以加微吗", ["「加微」"]),
    ("加个微信聊", ["「加个微信」"]),
])
def test_style_issues_are_found(text, expect):
    issues = core.comment_style_issues(text)
    assert len(issues) == len(expect), issues
    for want, got in zip(expect, issues):
        assert want in got


@pytest.mark.parametrize("text", [
    "V计划和TUGE哪个好", "步伐太快了", "砍伐", "我也是...", "涨了3.5个点", "问下 HC 多不多", "vlog做得好",
    "阿拉伯语专业能投吗", "真滴有用吗", "简历第一行写的什么呀", "",
    "还需要额外添加微量元素吗", "这个会不会影响老师的威信", "增加微调的空间",   # codex review on aw#143: 常用词不算
    "迪卡侬那款也行", "吴侬软语", "阿拉巴马", "阿拉比卡豆", "Liquid I.V.好喝吗",   # 复审 aw#143: 品牌 / 地名 / 缩写不算
])
def test_style_leaves_ordinary_text_alone(text):
    assert core.comment_style_issues(text) == []


def test_comments_for_hands_out_the_style_lines():
    out = core.comments_for(_tv_client(), user_id=ME, link=LINK)
    assert out["style"] == list(core.COMMENT_STYLE_LINES) and "style" in out["next_step"]


def test_a_style_problem_fails_the_comment_even_when_the_judge_passes_it(wired):
    calls, reply = wired
    ok = {"passed": True, "needs_review": False, "profile": {}, "flags": [], "hard_fails": [], "ambiguous": [],
          "plan": [], "hints": [], "advisory": [], "calls": 2}
    reply["fn"] = lambda m, u, kw: _Resp(200, {**THREAD_OK, "passed": True, "plan": [], "hints": [],
                                                "comments": [dict(ok), dict(ok)]})
    out = core.score_comments(_tv_client(), user_id=ME, link=LINK, comments=[
        {"slot": "q1", "text": "简历第一行写的什么呀，v。"},
        {"slot": "reply", "text": "写的是最近一段实习做成了什么"}])
    first, second = out["comments"]
    assert first["passed"] is False and len(first["style_fix"]) == 2
    assert second["passed"] is True and "style_fix" not in second
    assert out["passed"] is False and out["summary"]["passed"] == 1
    assert out["style_next_step"] == core.COMMENT_STYLE_NEXT_STEP
    assert body_text(calls) == ["简历第一行写的什么呀，v。", "写的是最近一段实习做成了什么"], "照原样送去判, 不偷偷改"


def body_text(calls):
    (_m, _url, _h, body, _t), = calls
    return [c["text"] for c in body["comments"]]


def test_style_problems_still_come_back_when_the_judge_did_not_answer(wired):
    _, reply = wired
    reply["fn"] = lambda m, u, kw: _Resp(503, {"detail": "评论判定服务未开启"})
    out = core.score_comments(_tv_client(), user_id=ME, link=LINK, comments=[{"slot": "q1", "text": "有啥方法伐？"}])
    assert out["judge_status"] != "ok" and "passed" not in out
    assert out["style_issues"] == [{"index": 0, "slot": "q1", "style_fix": [core.comment_style_issues("有啥方法伐？")[0]]}]


def test_clean_comments_carry_no_style_keys(wired):
    _, reply = wired
    reply["fn"] = lambda m, u, kw: _Resp(200, dict(THREAD_OK))
    out = core.score_comments(_tv_client(), user_id=ME, link=LINK, comments=[
        {"slot": "q1", "text": "简历第一行写的什么呀"}, {"slot": "reply", "text": "写的是最近一段实习做成了什么"}])
    assert "style_next_step" not in out and all("style_fix" not in r for r in out["comments"])
