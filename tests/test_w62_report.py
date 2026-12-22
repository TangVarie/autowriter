"""W-62 ②③(D-188): ``lesson-exposure`` 末尾那一段「W-62 两组」(deskcore/exposurereport.py 的 w62 / format_w62, docs/deskcore.md §3.44)。

钉的是:
  · 批次的类: holdout 的组(give / withhold / off), 12 小时里两组都有的 mixed, exposure 是 null 的 unknown, 没有这个键或者
    没有 holdout 的 before; 曝光表里双号那组(withheld)和 mixed 不算进「一张卡都没拿到」;
  · 一天一行(北京日): 日期、星期、周一 / 周二到四 / 其他、单双号、那天的组;
  · 漏了: 双号那组(没混的)批次带了卡或规律、双号那组的 comments_for 给了读者数(开关关着那天给的不算); 混了的不算漏, 也不算
    单号带卡; 单号带卡只数卡(只带了规律的不算);
  · 人改了多少只认当前口径(DIFF_REV), 记到那一版所在批次的组; 发出去 / 起量照列, 标着不可比;
  · score_comments 每篇帖只取第一次(第一次在窗口外的整篇不进 —— 不只是往前多读的那 12 小时, 更早判过的也不进), 按同一篇帖
    前 12 小时里最近那次 comments_for 的组归(判之后的 comments_for 不算, 几次里取最近的那次), 没有就按它自己那一次(own);
  · check_rules 的必须改按调用那天归到那天的组; comments_for 按结局数帖;
  · 读不到的那一层是 None; 结果里没有小数、没有比率、没有 p 值;
  · 几个新的读法只回整数、布尔和 ASCII 的词, 只取计数列; 读挂了回 None、日志只有异常类型(批次那一读也是);
  · CLI: --since / --until 按北京日, 只读, 印出「W-62 两组」, JSON 里有 rep["w62"];
  · 没接 TV 的项目(D-188 补, 12-01): 批次类 unmapped, 单列(unmapped_batches / unmapped_with_cards), 不进漏了、单号带卡、
    人改了多少、发出去 / 起量; 它的 check_rules 单列(check_rules_unmapped); 那天只有它也算开关开着、照单双号; 曝光表里没拿到
    卡的照算「没拿到」; 原来的行一个数不变;
  · 单号那组、基础阶段的项目带了同品类卡的批次 x/n(外部卡不算, 没有关系标记的另数)和按 12-14 名单分层(--stages, 本地文件,
    读不了就不跑、不印 id)。

全部是合成数据(批次号、版本号、笔记号、帖子代号都是现编的短串, 记号 READERMARK甲 只是用来查它漏没漏出来)。
"""

from __future__ import annotations

import json
import logging
import pathlib
import re
from datetime import datetime, timedelta, timezone

import pytest

from deskcore import calllog, cli, exposurereport as er, store, tools, tvlink
from tests.fakes import FakeClient
from tests.test_mcp_surface_v1 import PINNED_PROTOCOL_VERSION

CN = timezone(timedelta(hours=8))
MARK = "READERMARK甲"
CUR = tvlink.DIFF_REV


def _bj(day: int, hh: int, mm: int = 0, month: int = 12, year: int = 2026) -> str:
    """北京时间 → UTC 的 ISO 串(和库里 created_at 一个样子)。"""
    return datetime(year, month, day, hh, mm, tzinfo=CN).astimezone(timezone.utc).isoformat()


def _exp(group, *, cards=(), patterns=(), mixed=False, day=None) -> dict:
    holdout = {"rev": 1, "group": group, "day": day}
    if mixed:
        holdout["mixed"] = True
    return {"cards": list(cards), "patterns": list(patterns), "borrows": 1,
            "latest": {"cards": len(cards), "patterns": len(patterns)}, "holdout": holdout}


def _batch(bid, day, hh, exposure, *, project="fxproj-a", arm="patterns", mm=0) -> dict:
    return {"id": bid, "project_id": project, "created_at": _bj(day, hh, mm), "exposure": exposure, "flywheel_arm": arm}


# 窗口: 北京 2026-12-07(周一, 单)~ 12-11(周五, 单)。12-07 give、12-08 withhold、12-09 give、12-10 开关关着、12-11 没人用
BATCHES = [
    _batch("b-give1", 7, 10, _exp("give", cards=["fxc1"], patterns=["fxp1"], day="2026-12-07")),
    _batch("b-give2", 7, 11, _exp("give", day="2026-12-07"), project="fxproj-b", arm="explore"),
    _batch("b-give3", 7, 12, _exp("give", day="2026-12-07"), project="fxproj-b", arm="explore"),
    _batch("b-wh1", 8, 10, _exp("withhold", day="2026-12-08")),
    _batch("b-wh-leak", 8, 11, _exp("withhold", cards=["fxc2"], day="2026-12-08")),
    _batch("b-wh-leak-pat", 8, 12, _exp("withhold", patterns=["fxp2"], day="2026-12-08")),
    _batch("b-mixed", 9, 0, _exp("give", cards=["fxc1"], mixed=True, day="2026-12-09"), mm=30),
    _batch("b-unknown", 9, 10, None),
    _batch("b-before", 9, 11, "absent"),
    _batch("b-before-dict", 9, 12, {"cards": ["fxc9"], "patterns": []}),
    _batch("b-off", 10, 10, _exp("off", cards=["fxc3"], day="2026-12-10")),
    _batch("b-outside", 6, 10, _exp("withhold", cards=["fxc4"], day="2026-12-06")),
]
VERSIONS = {"b-give1": ["v1", "v2"], "b-wh1": ["v3"], "b-mixed": ["v4"], "b-unknown": ["v5"]}
EDITS = {"v1": {"rev": CUR, "changed": True, "title_changed": False, "removed": 2, "added": 1, "edited": 3},
         "v2": {"rev": CUR - 1, "changed": True, "title_changed": True, "removed": 9, "added": 9, "edited": 9},
         "v3": {"rev": CUR, "changed": False, "title_changed": False, "removed": 0, "added": 0, "edited": 0},
         "v4": {"rev": CUR, "changed": True, "title_changed": False, "removed": 1, "added": 0, "edited": 0},
         "v5": {"rev": CUR, "changed": True, "title_changed": False, "removed": 5, "added": 5, "edited": 5}}
ADOPTION = {"by_version": {"v1": {"note_id": "t1"}, "v2": {"note_id": "t2"}, "v3": {"note_id": "t3"},
                           "v4": {"note_id": "t4"}, "v5": {"note_id": "t5"}}}
NOTES = {"t1": {"tier": "爆"}, "t2": {"tier": "趴"}, "t3": {"tier": "大爆"}, "t4": {"tier": "趴"}, "t5": {"tier": "爆"}}


def _cf(post8, at, g, rs) -> dict:
    return {"at": at, "tool": "comments_for",
            "meta": {"tool": "comments_for", "outcome": "ok", "comments": {"resolved": True, "post8": post8},
                     "w62": {"g": g, "rs": rs, "v": 1}}}


def _sc(post8, at, g, *, n, len_med, len_sum, emoji, ask, passed_n=None, fix=0, style_fix=0) -> dict:
    com = {"resolved": True, "post8": post8, "n": n, "checks": {"fix": fix, "style_fix": style_fix}}
    if passed_n is not None:
        com["passed_n"] = passed_n
    return {"at": at, "tool": "score_comments",
            "meta": {"tool": "score_comments", "outcome": "ok", "comments": com,
                     "w62": {"g": g, "v": 1, "n": n, "len_med": len_med, "len_sum": len_sum, "emoji": emoji, "ask": ask}}}


def _cr(at, must_fix) -> dict:
    return {"at": at, "tool": "check_rules", "meta": {"tool": "check_rules", "outcome": "ok",
                                                      "rules": {"status": "checked", "must_fix": must_fix}}}


CALLS = [
    _cf("fxpost05", _bj(6, 22), "withhold", "withheld"),               # 窗口前一晚(往前多读的 12 小时里)
    _sc("fxpost07", _bj(6, 20), "withhold", n=1, len_med=5, len_sum=5, emoji=0, ask=0),   # 这篇的第一次在窗口外
    _cf("fxpost08", _bj(7, 1), "give", "thin"),
    _cf("fxpost04", _bj(7, 1, 30), "give", "cold"),
    _sc("fxpost05", _bj(7, 8), "give", n=2, len_med=9, len_sum=18, emoji=0, ask=0, passed_n=2),
    _sc("fxpost07", _bj(7, 9), "give", n=9, len_med=99, len_sum=900, emoji=9, ask=9, passed_n=9),
    _cf("fxpost01", _bj(7, 10), "give", "given"),
    _cf("fxpost01", _bj(7, 10, 5), "give", "given"),
    _sc("fxpost01", _bj(7, 10, 10), "give", n=5, len_med=20, len_sum=110, emoji=1, ask=0, passed_n=4, fix=1),
    _sc("fxpost01", _bj(7, 11), "give", n=5, len_med=99, len_sum=999, emoji=5, ask=5, passed_n=0, fix=5),
    _sc("fxpost08", _bj(7, 14, 30), "give", n=6, len_med=30, len_sum=200, emoji=3, ask=2, passed_n=5, fix=2,
        style_fix=1),                                                   # 13.5 小时前那次 comments_for 不算: own
    _cr(_bj(7, 15), 2),
    _cr(_bj(8, 9), 1),
    _cf("fxpost03", _bj(8, 9), "withhold", "given"),                   # 漏: 双号那天给了读者数
    _cr(_bj(8, 10), 4),
    _sc("fxpost06", _bj(8, 15), "withhold", n=3, len_med=15, len_sum=40, emoji=0, ask=3, passed_n=3),
    _cf("fxpost02", _bj(8, 23, 30), "withhold", "withheld"),
    _sc("fxpost02", _bj(9, 0, 20), "give", n=4, len_med=12, len_sum=50, emoji=2, ask=1, style_fix=2),  # 跨了 0 点
    _cr(_bj(10, 10), 7),
]


def _rep(**kw):
    args = {"batches": BATCHES, "versions": VERSIONS, "edits": EDITS, "calls": CALLS, "since": "2026-12-07",
            "until": "2026-12-11", "adoption": ADOPTION, "notes": NOTES}
    args.update(kw)
    return er.w62(args.pop("batches"), args.pop("versions"), args.pop("edits"), args.pop("calls"), args.pop("since"),
                  args.pop("until"), **args)


def _day(rep, date):
    return next(r for r in rep["days"] if r["date"] == date)


# ── 批次的类 / 曝光表 ──────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("exposure, want", [
    ("absent", "before"), (None, "unknown"), ({"cards": ["x"]}, "before"),
    (_exp("give"), "give"), (_exp("withhold"), "withhold"), (_exp("off"), "off"),
    (_exp("give", mixed=True), "mixed"), (_exp("withhold", mixed=True), "mixed"),
    ({"cards": [], "holdout": {"rev": 1, "group": "elsewhere"}}, "unknown"),
])
def test_batch_class(exposure, want):
    assert er.batch_class(exposure) == want


def test_the_exposure_table_counts_withheld_and_mixed_apart_from_no_cards():
    rep = er.report(BATCHES)
    b = rep["batches"]
    assert b["withheld"] == 4 and b["mixed"] == 1, "窗口外那一批也在(曝光表不看北京日窗口)"
    # 一张卡都没拿到: 只算单号 / 开关关着 / W-62 之前的 —— 双号那组本来就不给, 混了的分不清
    assert b["no_cards"] == 2 and rep["no_cards"]["batches"] == 2
    assert b["known"] == b["total"] - b["unknown"] - b["before_feature"]
    cards = {r["id"]: r["batches"] for r in rep["cards"]}
    assert cards["fxc1"] == 2, "混了的批次照样是看到过这张卡"
    assert "双号那组没给卡的 4 个" in er.format_report(rep)


def test_no_cards_leaves_out_mixed_batches():
    rep = er.report([{"id": "b-mx", "project_id": "fxproj-a", "created_at": _bj(8, 0, 30),
                      "exposure": _exp("withhold", mixed=True, day="2026-12-08")}], days=7)
    assert rep["batches"]["mixed"] == 1 and rep["batches"]["no_cards"] == 0


# ── 一天一行 ────────────────────────────────────────────────────────────────────────────────────────────────

def test_one_row_per_beijing_day_with_weekday_stratum_and_parity():
    rep = _rep()
    assert [r["date"] for r in rep["days"]] == ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"]
    assert [(r["weekday"], r["stratum"], r["parity"]) for r in rep["days"]] == [
        ("Mon", "mon", "odd"), ("Tue", "tue_thu", "even"), ("Wed", "tue_thu", "odd"), ("Thu", "tue_thu", "even"),
        ("Fri", "other", "odd")]
    assert [r["group"] for r in rep["days"]] == ["give", "withhold", "give", "off", "none"]
    assert rep["totals"]["days"] == {"give": 2, "withhold": 1, "off": 1, "none": 1}
    assert rep["totals"]["days_by_stratum"]["give"] == {"mon": 1, "tue_thu": 1, "other": 0}
    assert rep["totals"]["days_by_stratum"]["withhold"] == {"mon": 0, "tue_thu": 1, "other": 0}


def test_year_end_parity_is_odd_twice_in_a_row():
    rep = er.w62([], {}, {}, [], "2026-12-31", "2027-01-01")
    assert [(r["date"], r["parity"]) for r in rep["days"]] == [("2026-12-31", "odd"), ("2027-01-01", "odd")]
    rep = er.w62([], {}, {}, [], "2027-02-28", "2027-03-01")
    assert [r["parity"] for r in rep["days"]] == ["even", "odd"]


def test_the_day_boundary_is_beijing_midnight():
    early = [_batch("x1", 7, 23, _exp("give", day="2026-12-07"), mm=59),     # 北京 12-07 23:59 = UTC 15:59
             _batch("x2", 8, 0, _exp("withhold", day="2026-12-08"))]         # 北京 12-08 00:00 = UTC 16:00
    rep = er.w62(early, {}, {}, [], "2026-12-07", "2026-12-08")
    assert _day(rep, "2026-12-07")["batches"]["give"] == 1 and _day(rep, "2026-12-08")["batches"]["withhold"] == 1


def test_batches_by_class_per_day_and_outside_the_window_left_out():
    rep = _rep()
    assert _day(rep, "2026-12-07")["batches"] == {"give": 3, "withhold": 0, "mixed": 0, "off": 0, "unmapped": 0,
                                                  "unknown": 0, "before": 0}
    assert _day(rep, "2026-12-08")["batches"]["withhold"] == 3
    assert _day(rep, "2026-12-09")["batches"] == {"give": 0, "withhold": 0, "mixed": 1, "off": 0, "unmapped": 0,
                                                  "unknown": 1, "before": 2}
    assert _day(rep, "2026-12-10")["batches"]["off"] == 1
    assert rep["totals"]["batches"] == {"give": 3, "withhold": 3, "mixed": 1, "off": 1, "unmapped": 0, "unknown": 1,
                                        "before": 2}


# ── 漏了 / 带卡 / 探索臂 ────────────────────────────────────────────────────────────────────────────────────────

def test_leaks_are_withhold_batches_with_cards_or_patterns_and_given_sentences_on_withhold_days():
    rep = _rep()
    assert _day(rep, "2026-12-08")["leaks"] == {"batches": 2, "comments": 1}
    assert _day(rep, "2026-12-09")["leaks"] == {"batches": 0, "comments": 0}, "混了的批次带着卡不算漏"
    assert rep["totals"]["leaks"] == {"batches": 2, "comments": 1}


def test_mixed_batches_are_neither_leaks_nor_give_with_cards():
    only_mixed = [_batch("m1", 8, 1, _exp("withhold", cards=["fxc1"], mixed=True, day="2026-12-08")),
                  _batch("m2", 7, 9, _exp("give", cards=["fxc1"], mixed=True, day="2026-12-07"))]
    rep = er.w62(only_mixed, {}, {}, [], "2026-12-07", "2026-12-08")
    t = rep["totals"]
    assert t["batches"]["mixed"] == 2 and t["leaks"]["batches"] == 0
    assert t["give_with_cards"] == 0 and t["give_batches"] == 0


def test_give_batches_with_cards_and_explore_project_days():
    rep = _rep()
    d7 = _day(rep, "2026-12-07")
    assert (d7["give_with_cards"], d7["give_batches"]) == (1, 3)
    assert d7["explore_project_days"] == 1, "同一个项目同一天两批探索臂算一个项目天"
    assert (rep["totals"]["give_with_cards"], rep["totals"]["give_batches"]) == (1, 3)


def test_a_given_sentence_is_a_leak_only_in_the_withhold_group():
    """开关关着(off)那天给了读者数是照常, 不是漏; 只有双号那组给了才算。"""
    calls = [_cf("fxpost31", _bj(8, 10), "off", "given"), _cf("fxpost32", _bj(8, 11), "give", "given")]
    rep = er.w62([], {}, {}, calls, "2026-12-07", "2026-12-09")
    assert rep["totals"]["leaks"]["comments"] == 0
    rep = er.w62([], {}, {}, calls + [_cf("fxpost33", _bj(8, 12), "withhold", "given")], "2026-12-07", "2026-12-09")
    assert rep["totals"]["leaks"]["comments"] == 1


def test_give_with_cards_counts_cards_not_patterns():
    only_patterns = [_batch("b-pat", 7, 10, _exp("give", patterns=["fxp1"], day="2026-12-07"))]
    rep = er.w62(only_patterns, {}, {}, [], "2026-12-07", "2026-12-07")
    assert (rep["totals"]["give_with_cards"], rep["totals"]["give_batches"]) == (0, 1)


# ── 人改了多少 / 发出去 / 起量 ─────────────────────────────────────────────────────────────────────────────────

def test_edits_count_only_the_current_diff_rev_and_go_to_the_batch_group():
    rep = _rep()
    assert _day(rep, "2026-12-07")["edits"]["give"] == {"pairs": 1, "changed": 1, "ops": 6}, "口径过时的那一对不算"
    assert _day(rep, "2026-12-08")["edits"]["withhold"] == {"pairs": 1, "changed": 0, "ops": 0}
    assert _day(rep, "2026-12-09")["edits"]["mixed"] == {"pairs": 1, "changed": 1, "ops": 1}
    assert set(rep["totals"]["edits"]) == {"give", "withhold", "mixed", "off"}, "不知道 / 之前的批次不进这一列"
    assert rep["diff_rev"] == CUR


def test_outcomes_are_listed_per_class_and_marked_not_comparable():
    rep = _rep()
    assert rep["outcomes_comparable"] is False
    out = rep["totals"]["outcomes"]
    assert out["give"] == {"posts": 2, "hits": 1} and out["withhold"] == {"posts": 1, "hits": 1}
    assert out["mixed"] == {"posts": 1, "hits": 0} and out["off"] == {"posts": 0, "hits": 0}
    assert "两组不可比" in er.format_w62(rep)


# ── 评论 ────────────────────────────────────────────────────────────────────────────────────────────────────

def test_comments_for_posts_by_state():
    rep = _rep()
    assert _day(rep, "2026-12-07")["comments_for"] == {"given": 1, "withheld": 0, "cold": 1, "thin": 1, "off": 0}
    assert _day(rep, "2026-12-08")["comments_for"] == {"given": 1, "withheld": 1, "cold": 0, "thin": 0, "off": 0}
    assert rep["totals"]["comments_for"] == {"given": 2, "withheld": 1, "cold": 1, "thin": 1, "off": 0}, "窗口外那一次不算"


def test_the_first_score_comments_per_post_goes_to_the_latest_comments_for_group_within_twelve_hours():
    rep = _rep()
    d7 = _day(rep, "2026-12-07")["score_comments"]
    # fxpost01: 第二次(len_med 99)不算; fxpost08: 13.5 小时前的 comments_for 不算, 按自己那一次(own)
    assert d7["give"] == {"posts": 2, "from_cf": 1, "own": 1, "n": 11, "len_med": 25, "len_sum": 310, "emoji": 4,
                          "ask": 2, "judged_n": 11, "passed_n": 9, "fix": 3, "style_fix": 1}
    # fxpost05: 自己记的是 give, 可前一晚 22:00 那次 comments_for 是 withhold —— 按 comments_for 归
    assert d7["withhold"]["posts"] == 1 and d7["withhold"]["from_cf"] == 1 and d7["withhold"]["len_med"] == 9
    # fxpost02: 12-09 00:20 判的(自己记 give), 50 分钟前 12-08 23:30 的 comments_for 是 withhold; 记在判的那天
    d9 = _day(rep, "2026-12-09")["score_comments"]
    assert d9 == {"withhold": {"posts": 1, "from_cf": 1, "own": 0, "n": 4, "len_med": 12, "len_sum": 50, "emoji": 2,
                               "ask": 1, "judged_n": 0, "passed_n": 0, "fix": 0, "style_fix": 2}}
    tot = rep["totals"]["score_comments"]
    assert tot["withhold"]["posts"] == 3 and tot["withhold"]["len_med"] == 12 and tot["withhold"]["own"] == 1
    assert tot["give"]["posts"] == 2
    assert "fxpost07" not in json.dumps(rep), "第一次在窗口外的那篇整篇不进(也不留帖子代号)"
    assert sum(c["posts"] for d in rep["days"] for c in (d["score_comments"] or {}).values()) == 5


def _scores(calls, **kw):
    return er.w62([], {}, {}, calls, "2026-12-07", "2026-12-09", **kw)["totals"]["score_comments"]


def test_a_comments_for_after_the_score_does_not_decide_its_group():
    calls = [_cf("fxpost41", _bj(7, 23, 40), "give", "given"),
             _sc("fxpost41", _bj(7, 23, 50), "give", n=1, len_med=5, len_sum=5, emoji=0, ask=0),
             _cf("fxpost41", _bj(8, 0, 10), "withhold", "withheld")]           # 判完之后才来的: 不算
    tot = _scores(calls)
    assert set(tot) == {"give"} and tot["give"]["from_cf"] == 1


def test_the_latest_comments_for_before_the_score_decides_its_group():
    calls = [_cf("fxpost42", _bj(7, 22), "give", "given"),
             _cf("fxpost42", _bj(8, 1), "withhold", "withheld"),
             _sc("fxpost42", _bj(8, 2), "withhold", n=1, len_med=5, len_sum=5, emoji=0, ask=0)]
    tot = _scores(calls)
    assert set(tot) == {"withhold"} and tot["withhold"]["from_cf"] == 1, "前 12 小时里两次, 取最近那次"


def test_a_post_scored_before_the_window_is_left_out_however_long_ago():
    """往前多读的 12 小时之外、更早就判过的帖(scored_before): 窗口里那一次是重判, 整篇不进。"""
    calls = [_sc("fxpost43", _bj(7, 10), "give", n=2, len_med=99, len_sum=22, emoji=0, ask=0),
             _sc("fxpost44", _bj(7, 11), "give", n=3, len_med=7, len_sum=21, emoji=0, ask=0)]
    assert _scores(calls)["give"]["posts"] == 2
    tot = _scores(calls, scored_before={"fxpost43"})
    assert tot["give"]["posts"] == 1 and tot["give"]["len_med"] == 7
    rep = er.w62([], {}, {}, calls, "2026-12-07", "2026-12-09", scored_before=None)
    assert rep["totals"]["score_comments"] is None and all(r["score_comments"] is None for r in rep["days"])
    assert rep["read"]["first_scores"] is False and rep["read"]["calls"] is True
    assert rep["totals"]["check_rules"] is not None, "只有「每篇帖第一次」那一列读不到"
    assert "读不到" in er.format_w62(rep)


def test_check_rules_must_fix_per_day_and_per_day_group():
    rep = _rep()
    assert _day(rep, "2026-12-07")["check_rules"] == {"calls": 1, "must_fix": 2}
    assert _day(rep, "2026-12-08")["check_rules"] == {"calls": 2, "must_fix": 5}
    cr = rep["totals"]["check_rules"]
    assert cr["give"] == {"calls": 1, "must_fix": 2} and cr["withhold"] == {"calls": 2, "must_fix": 5}
    assert cr["off"] == {"calls": 1, "must_fix": 7}


def _cr_g(at, must_fix, g) -> dict:
    """check_rules 的留痕行, 带它自己那一刻的组(Codex on aw#187 之后 core.check_rules 记 w62.g)。"""
    row = _cr(at, must_fix)
    row["meta"]["w62"] = {"g": g}
    return row


def test_a_project_day_with_only_check_rules_goes_to_its_own_group():
    """Codex on aw#187 (1): 12-08 那个项目只查了规则(没借卡、没写评论)。check_rules 自己记了组, 那天认得出是不给的那组,
    3 条必须改记在不给那一栏, 不在「没有记录」。"""
    rep = er.w62([], {}, {}, [_cr_g(_bj(8, 10), 3, "withhold")], "2026-12-07", "2026-12-08")
    d8 = _day(rep, "2026-12-08")
    assert d8["group"] == "withhold" and d8["g_seen"]["withhold"] == 1
    assert d8["check_rules"] == {"calls": 1, "must_fix": 3}
    cr = rep["totals"]["check_rules"]
    assert cr["withhold"] == {"calls": 1, "must_fix": 3}
    assert cr["none"] == {"calls": 0, "must_fix": 0} and cr["give"] == {"calls": 0, "must_fix": 0}
    assert rep["totals"]["days"]["withhold"] == 1 and rep["totals"]["days"]["none"] == 1, "12-07 什么都没有"
    assert "不给的日子 1 次 3 条" in er.format_w62(rep)


def test_a_check_rules_row_without_its_group_still_has_no_evidence():
    """修之前的那种行(没有 w62): 那天别的凭据也没有, 还是「没有记录」—— 不按单双号猜。上面那条用例就是靠 w62.g 才对的。"""
    rep = er.w62([], {}, {}, [_cr(_bj(8, 10), 3)], "2026-12-08", "2026-12-08")
    assert _day(rep, "2026-12-08")["group"] == "none"
    assert rep["totals"]["check_rules"]["none"] == {"calls": 1, "must_fix": 3}
    assert rep["totals"]["check_rules"]["withhold"] == {"calls": 0, "must_fix": 0}


@pytest.mark.parametrize("day, g, want", [(7, "give", "give"), (8, "withhold", "withhold"), (9, "off", "off")])
def test_check_rules_alone_sets_the_day_group(day, g, want):
    rep = er.w62([], {}, {}, [_cr_g(_bj(day, 9), 2, g)], f"2026-12-{day:02d}", f"2026-12-{day:02d}")
    assert _day(rep, f"2026-12-{day:02d}")["group"] == want
    assert rep["totals"]["check_rules"][want] == {"calls": 1, "must_fix": 2}


def test_phrases_are_not_wired_yet():
    rep = _rep()
    assert rep["phrases"] is None and rep["phrases_note"] == "用词清单还没接上"
    assert all(r["phrases"] is None for r in rep["days"])
    assert "用词清单还没接上" in er.format_w62(rep)


# ── 读不到的那一层 ────────────────────────────────────────────────────────────────────────────────────────────

def test_unreadable_layers_are_none_not_zero():
    rep = _rep(versions=None)
    assert rep["totals"]["edits"] is None and rep["totals"]["outcomes"]["give"] == {"posts": None, "hits": None}
    assert all(r["edits"] is None for r in rep["days"])
    rep = _rep(edits=None)
    assert rep["totals"]["edits"] is None and rep["totals"]["outcomes"]["give"]["posts"] == 2
    rep = _rep(notes=None)
    assert rep["totals"]["outcomes"]["give"] == {"posts": 2, "hits": None}
    rep = _rep(adoption=None)
    assert rep["totals"]["outcomes"]["give"] == {"posts": None, "hits": None}
    rep = _rep(calls=None)
    t = rep["totals"]
    assert t["check_rules"] is None and t["comments_for"] is None and t["score_comments"] is None
    assert t["leaks"] == {"batches": 2, "comments": None}
    d8 = _day(rep, "2026-12-08")
    assert d8["check_rules"] is None and d8["comments_for"] is None and d8["score_comments"] is None
    assert d8["group"] == "withhold", "读不到留痕时那天的组按批次的 holdout 认"
    assert rep["read"] == {"edits": True, "calls": False, "first_scores": False, "published": True, "hits": True,
                           "calls_truncated": False, "batches_truncated": False}
    text = er.format_w62(rep)
    assert "读不到" in text


# ── 只有计数: 没有小数、比率、p 值 ─────────────────────────────────────────────────────────────────────────────

def _leaves(obj, path=""):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _leaves(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _leaves(v, f"{path}[{i}]")
    else:
        yield path, obj


def _keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _keys(v)


def test_no_floats_ratios_or_p_values_anywhere():
    for rep in (_rep(), _rep(calls=None), _rep(versions=None), _same_rep(), _same_rep(edits=None)):
        for path, v in _leaves(rep):
            assert v is None or isinstance(v, (bool, int, str)), path
        assert not [k for k in _keys(rep) if re.search(r"ratio|rate|share|pct|percent|p_?val|signif|lift", k, re.I)]
        text = er.format_w62(rep).replace("§3.44", "")
        assert "%" not in text and not re.search(r"\bp\s*[=<>]", text) and not re.search(r"\d\.\d", text)
        json.dumps(rep)                                 # 能原样进 --json


def test_the_text_lists_the_days_after_leading_days_without_records():
    rep = _rep(since="2026-12-01")
    text = er.format_w62(rep)
    # 12-06 那天有留痕(窗口外那几次评论这回在窗口里), 所以从 12-06 起逐日列
    assert "W-62 两组" in text and "2026-12-01 ~ 2026-12-05 这 5 天没有 W-62 的记录" in text
    assert "2026-12-06 Sun 双" in text
    assert "2026-12-07 Mon 单" in text and "2026-12-11 Fri 单" in text
    # 12-06 那一批(双号、带着卡)这回也在窗口里: 漏的批次是 3 个
    assert "漏了(都该是 0): 双号那组的批次带了卡或规律 3 个; 双号那天 comments_for 给了读者数 1 次" in text


# ── 窗口 ────────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_window_is_beijing_days_inclusive():
    win = er.window(days=90, since="2026-12-14", until="2026-12-27")
    assert win["explicit"] is True
    assert win["since_ts"] == "2026-12-13T16:00:00+00:00" and win["until_ts"] == "2026-12-27T16:00:00+00:00"
    assert win["calls_since_ts"] == "2026-12-13T04:00:00+00:00", "往前多读 12 小时, 给评论归组"
    now = datetime(2026, 12, 9, 3, tzinfo=timezone.utc)
    win = er.window(days=7, now=now)
    assert win["explicit"] is False and win["until"].isoformat() == "2026-12-09"
    assert win["since"].isoformat() == "2026-12-03", "--days 那段里第一天不完整, 从下一个整天算"
    win = er.window(days=7, until="2026-12-27", now=now)
    assert (win["since"].isoformat(), win["until"].isoformat()) == ("2026-12-21", "2026-12-27")


@pytest.mark.parametrize("since, until", [("2026-12-28", "2026-12-27"), ("12/14", None), ("2026-13-01", None)])
def test_a_bad_window_raises(since, until):
    with pytest.raises(ValueError):
        er.window(days=7, since=since, until=until)


# ── 几个新的读法 ───────────────────────────────────────────────────────────────────────────────────────────────

class _Boom:
    """哪一步都抛, 报错原文里带着记号(PostgREST 的报错会带行的内容)。"""

    def table(self, _name):
        raise RuntimeError(f"row content {MARK}")

    def schema(self, _name):
        return self


def test_report_edit_diffs_takes_only_count_columns_and_one_pair_per_version():
    sb = FakeClient(rows={"tv_edit_diffs": [
        {"note_id": "t2", "version_id": "v1", "diff_rev": CUR, "changed": True, "title_changed": False,
         "removed_count": 9, "added_count": 9, "edited_count": 9, "draft_title": MARK, "added_sentences": [MARK]},
        {"note_id": "t1", "version_id": "v1", "diff_rev": CUR, "changed": True, "title_changed": True,
         "removed_count": 2, "added_count": 1, "edited_count": 3, "draft_title": MARK, "removed_sentences": [MARK],
         "edited_sentences": [[MARK, MARK]]},
        {"note_id": "t3", "version_id": "v3", "diff_rev": CUR - 1, "changed": False, "title_changed": False,
         "removed_count": 0, "added_count": 0, "edited_count": 0},
        {"note_id": "t9", "version_id": "v9", "diff_rev": CUR, "changed": True, "title_changed": False,
         "removed_count": 1, "added_count": 1, "edited_count": 1}]})
    out = store.report_edit_diffs(sb, ["v1", "v3", "v-none"])
    assert out == {"v1": {"rev": CUR, "changed": True, "title_changed": True, "removed": 2, "added": 1, "edited": 3},
                   "v3": {"rev": CUR - 1, "changed": False, "title_changed": False, "removed": 0, "added": 0,
                          "edited": 0}}, "一版对上两条笔记取 note_id 排在前面的那条"
    for path, v in _leaves(out):
        assert isinstance(v, (bool, int)), path
    cols = " ".join(c["cols"] for c in sb.calls if c["table"] == "tv_edit_diffs")
    assert "title" not in cols.replace("title_changed", "") and "sentences" not in cols
    assert not [c for c in sb.calls if c["op"] != "select"]
    assert store.report_edit_diffs(sb, []) == {}


def test_report_edit_diffs_failure_is_none_and_logs_the_type_only(caplog):
    caplog.set_level(logging.DEBUG)
    assert store.report_edit_diffs(_Boom(), ["v1"]) is None
    assert "RuntimeError" in caplog.text and MARK not in caplog.text


def _metric(at, meta, *, project=None) -> dict:
    return {"id": f"m-{at}", "created_at": at, "project_id": project, "meta": meta}


def test_report_tool_calls_filters_and_keeps_only_ints_and_words():
    rows = [
        _metric(_bj(7, 10), {"mode": "tool_call", "v": 1, "tool": "score_comments", "outcome": "ok", "elapsed_ms": 9,
                             "client_mark": {"app": "fxapp"}, "project8": "abcd1234",
                             "comments": {"post8": "fxpost01", "source": MARK, "n": 2, "checks": {"fix": 1}},
                             "w62": {"g": "give", "v": 1, "n": 2, "len_med": 7, "note": MARK, "x": 1.5}}),
        _metric(_bj(7, 11), {"mode": "deskcore_commit", "tool": "score_comments"}),
        _metric(_bj(7, 12), {"mode": "tool_call", "tool": "open_project", "w62": {"g": "give"}}),
        _metric(_bj(5, 12), {"mode": "tool_call", "tool": "check_rules", "rules": {"must_fix": 1}}),
        _metric(_bj(7, 13), {"mode": "tool_call", "tool": "check_rules", "rules": {"must_fix": 3, "status": MARK}}),
    ]
    sb = FakeClient(rows={"batch_metrics": rows})
    out, truncated = store.report_tool_calls(sb, _bj(6, 0), _bj(8, 0), er.W62_TOOLS)
    assert truncated is False
    assert [c["tool"] for c in out] == ["score_comments", "check_rules"]
    first = out[0]["meta"]
    assert set(first) == {"tool", "outcome", "comments", "w62"}, "只留那几块: 客户端、项目代号、耗时都不要"
    assert first["w62"] == {"g": "give", "v": 1, "n": 2, "len_med": 7}
    assert first["comments"] == {"post8": "fxpost01", "n": 2, "checks": {"fix": 1}}
    assert out[1]["meta"]["rules"] == {"must_fix": 3}
    assert MARK not in json.dumps(out, ensure_ascii=False)
    for path, v in _leaves([c["meta"] for c in out]):
        assert isinstance(v, (bool, int)) or (isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_.]+", v)), path
    call = next(c for c in sb.calls if c["table"] == "batch_metrics")
    assert call["cols"] == "id, created_at, meta"
    assert not [c for c in sb.calls if c["op"] != "select"]
    assert store.report_tool_calls(sb, _bj(6, 0), _bj(8, 0), []) == ([], False)


def test_report_tool_calls_failure_is_none_and_logs_the_type_only(caplog):
    caplog.set_level(logging.DEBUG)
    assert store.report_tool_calls(_Boom(), _bj(6, 0), _bj(8, 0), er.W62_TOOLS) is None
    assert "RuntimeError" in caplog.text and MARK not in caplog.text


def _calls_rows(n: int, *, post8: str = "fxpost01", day: int = 7) -> list[dict]:
    """``n`` 行 score_comments 的留痕, 一分钟一行(北京 ``day`` 号 0 点起), id 各不相同。"""
    start = datetime(2026, 12, day, tzinfo=CN)
    return [{"id": f"m-{i:06d}", "project_id": None,
             "created_at": (start + timedelta(minutes=i)).astimezone(timezone.utc).isoformat(),
             "meta": {"mode": "tool_call", "tool": "score_comments", "comments": {"post8": post8, "n": 1},
                      "w62": {"g": "give", "v": 1, "n": 1}}} for i in range(n)]


def test_report_tool_calls_reads_the_whole_window_past_the_old_cap():
    """Codex on aw#187 (2): 原来 2 万行就停、回最早的那一段, 当成读全了。现在翻到窗口读完: 2 万多行一行不少, 不标没读全。"""
    rows = _calls_rows(20_050, day=1)
    sb = FakeClient(rows={"batch_metrics": rows})
    out, truncated = store.report_tool_calls(sb, _bj(1, 0), _bj(20, 0), er.W62_TOOLS)
    assert truncated is False and len(out) == 20_050
    assert out[-1]["at"] == rows[-1]["created_at"], "最后几天的也在"
    assert store.REPORT_TOOL_CALL_CEILING > 20_000


def test_report_tool_calls_pages_through_a_clamping_server():
    """PostgREST 的 max-rows 把每一页都钳短: 照样翻到底(同 _paged 的终止判据)。"""
    rows = _calls_rows(23)
    sb = FakeClient(rows={"batch_metrics": rows}, max_rows=4)
    out, truncated = store.report_tool_calls(sb, _bj(6, 0), _bj(9, 0), er.W62_TOOLS, ceiling=100)
    assert truncated is False and [c["at"] for c in out] == [r["created_at"] for r in rows]


@pytest.mark.parametrize("n, ceiling, truncated", [(9, 5, True), (6, 5, True), (5, 5, False), (4, 5, False)])
def test_report_tool_calls_says_when_the_ceiling_is_hit(caplog, n, ceiling, truncated):
    """窗口里的行比安全上限多: 回最早的 ``ceiling`` 行, ``truncated`` 是 True(多要一行来判断, 正好拿满不算超)。"""
    caplog.set_level(logging.DEBUG)
    rows = _calls_rows(n)
    sb = FakeClient(rows={"batch_metrics": rows}, max_rows=2)
    out, got = store.report_tool_calls(sb, _bj(6, 0), _bj(9, 0), er.W62_TOOLS, ceiling=ceiling)
    assert got is truncated
    assert [c["at"] for c in out] == [r["created_at"] for r in rows[:min(n, ceiling)]]
    assert ("safety ceiling" in caplog.text) is truncated
    assert MARK not in caplog.text
    fetched = sum(1 for c in sb.calls if c["table"] == "batch_metrics")
    assert fetched <= -(-(ceiling + 1) // 2) + 1, "不越过上限再多读"


def test_report_scored_posts_before_reads_past_the_old_cap_and_stops_when_all_are_found():
    rows = _calls_rows(30, post8="fxpost61", day=1) + _calls_rows(3, post8="fxpost62", day=3)
    for i, r in enumerate(rows):
        r["id"] = f"m-{i:06d}"
    sb = FakeClient(rows={"batch_metrics": rows}, max_rows=4)
    assert store.report_scored_posts_before(sb, ["fxpost61", "fxpost62"], _bj(7, 0), ceiling=40) == \
        {"fxpost61", "fxpost62"}
    sb2 = FakeClient(rows={"batch_metrics": rows}, max_rows=4)
    assert store.report_scored_posts_before(sb2, ["fxpost61"], _bj(7, 0), ceiling=40) == {"fxpost61"}
    assert sum(1 for c in sb2.calls if c["table"] == "batch_metrics") == 1, "找到了就不再往下读"


def test_report_scored_posts_before_is_none_when_the_ceiling_leaves_a_post_unknown(caplog):
    """读到上限还有行、又有没找到的那篇: 认不全, 回 None(同读不到) —— 不把它当成「之前没判过」。"""
    caplog.set_level(logging.DEBUG)
    rows = _calls_rows(12, post8="fxpost61", day=1) + _calls_rows(1, post8="fxpost62", day=3)
    for i, r in enumerate(rows):
        r["id"] = f"m-{i:06d}"
    sb = FakeClient(rows={"batch_metrics": rows}, max_rows=4)
    assert store.report_scored_posts_before(sb, ["fxpost61", "fxpost62"], _bj(7, 0), ceiling=8) is None
    assert "safety ceiling" in caplog.text
    sb = FakeClient(rows={"batch_metrics": rows}, max_rows=4)
    assert store.report_scored_posts_before(sb, ["fxpost61", "fxpost63"], _bj(7, 0), ceiling=40) == {"fxpost61"}, \
        "读完了没找到就是没判过"


@pytest.mark.parametrize("n, ceiling, want", [(7, 8, {"fxpost61"}), (8, 8, {"fxpost61"}), (9, 8, None)])
def test_report_scored_posts_before_exactly_full_is_not_over_the_ceiling(caplog, n, ceiling, want):
    """一段里更早的行正好 ``ceiling`` 行、读完了, 有一篇(fxpost63)没找到: 那就是之前没判过, 回找到的那几篇, 不是 None。
    多一行(``ceiling + 1``)才算读不全(W-62 复核 on aw#187: 原来只有超过的那一头, 正好拿满的这一头没钉)。"""
    caplog.set_level(logging.DEBUG)
    rows = _calls_rows(n, post8="fxpost61", day=1)
    sb = FakeClient(rows={"batch_metrics": rows}, max_rows=4)
    assert store.report_scored_posts_before(sb, ["fxpost61", "fxpost63"], _bj(7, 0), ceiling=ceiling) == want
    assert ("safety ceiling" in caplog.text) is (want is None)


def test_a_truncated_call_read_marks_the_call_layers_incomplete():
    """Codex on aw#187 (2): 没读全的调用留痕不当读全 —— check_rules / comments_for / score_comments 和评论那个「漏了」都是
    None, read 里标着 calls_truncated; 读到的那一段照样拿来认那天是哪一组。"""
    partial = [c for c in CALLS if c["at"] < _bj(8, 0)]
    rep = _rep(calls=partial, calls_truncated=True)
    t = rep["totals"]
    assert t["check_rules"] is None and t["comments_for"] is None and t["score_comments"] is None
    assert t["leaks"] == {"batches": 2, "comments": None}, "批次的漏照算(不靠调用)"
    assert rep["read"]["calls"] is False and rep["read"]["first_scores"] is False
    assert rep["read"]["calls_truncated"] is True
    for r in rep["days"]:
        assert r["check_rules"] is None and r["comments_for"] is None and r["score_comments"] is None
        assert r["leaks"]["comments"] is None
    assert _day(rep, "2026-12-07")["g_seen"]["give"] >= 1, "读到的那一段照样是组的凭据"
    # 那天没有批次、凭据只有读到的那一行调用(W-62 复核 on aw#187: 上面 12-07 本来就有批次的凭据, 不靠调用也对)
    for day, g in ((7, "give"), (8, "withhold"), (9, "off")):
        date = f"2026-12-{day:02d}"
        only = er.w62([], {}, {}, [_cr_g(_bj(day, 10), 3, g)], date, date, calls_truncated=True)
        assert only["read"]["calls_truncated"] is True and only["totals"]["check_rules"] is None
        d = _day(only, date)
        assert d["group"] == g and d["g_seen"][g] == 1, (date, g)
        assert only["totals"]["days"][g] == 1 and only["totals"]["days"]["none"] == 0, (date, g)
    text = er.format_w62(rep)
    assert er.CALLS_TRUNCATED_LINE in text and "不全" in text
    assert "check_rules 必须改(按调用那天的组): 不全" in text and "comments_for(按帖): 不全" in text
    full = _rep()
    assert full["read"]["calls_truncated"] is False and er.CALLS_TRUNCATED_LINE not in er.format_w62(full)
    unread = er.format_w62(_rep(calls=None))
    assert er.CALLS_TRUNCATED_LINE not in unread and "check_rules 必须改(按调用那天的组): 读不到" in unread, \
        "读不到的还是写读不到"
    assert "必须改(按调用那天的组): 不全" not in unread


def test_report_scored_posts_before_filters_in_the_database_and_returns_only_post8s():
    rows = [
        _metric(_bj(1, 10), {"mode": "tool_call", "tool": "score_comments", "comments": {"post8": "fxpost51"}}),
        _metric(_bj(6, 23), {"mode": "tool_call", "tool": "score_comments", "comments": {"post8": "fxpost52"}}),
        _metric(_bj(1, 10), {"mode": "tool_call", "tool": "comments_for", "comments": {"post8": "fxpost53"}}),
        _metric(_bj(7, 10), {"mode": "tool_call", "tool": "score_comments", "comments": {"post8": "fxpost54"}}),
        _metric(_bj(1, 10), {"mode": "tool_call", "tool": "score_comments", "comments": {"post8": "fxpost55"}},
                project="fxproj-other"),
    ]
    sb = FakeClient(rows={"batch_metrics": rows})
    want = ["fxpost51", "fxpost52", "fxpost53", "fxpost54", "fxpost55", MARK]
    assert store.report_scored_posts_before(sb, want, _bj(7, 0)) == {"fxpost51", "fxpost52", "fxpost55"}
    call = next(c for c in sb.calls if c["table"] == "batch_metrics")
    assert ("lt", "created_at", _bj(7, 0)) in call["filters"]
    assert ("eq", "meta->>tool", "score_comments") in call["filters"]
    (ins,) = [f for f in call["filters"] if f[0] == "in"]
    assert ins[1] == "meta->comments->>post8" and MARK not in ins[2], "只认 ASCII 的词"
    assert not [c for c in sb.calls if c["op"] != "select"]
    assert store.report_scored_posts_before(sb, want, _bj(7, 0), "fxproj-other") == {"fxpost55"}, "同 report_tool_calls"
    assert store.report_scored_posts_before(sb, [], _bj(7, 0)) == set()


def test_report_scored_posts_before_failure_is_none_and_logs_the_type_only(caplog):
    caplog.set_level(logging.DEBUG)
    assert store.report_scored_posts_before(_Boom(), ["fxpost51"], _bj(7, 0)) is None
    assert "RuntimeError" in caplog.text and MARK not in caplog.text


def test_report_exposure_batches_failure_logs_the_type_only(caplog):
    """周报的窗口也走这一读(那个 except 原来记异常原文)。"""
    caplog.set_level(logging.DEBUG)
    win = er.window(days=7, since="2026-12-07", until="2026-12-13")
    assert store.report_exposure_batches(_Boom(), 7, since=win["since_ts"], until=win["until_ts"]) is None
    assert store.report_exposure_batches(_Boom(), 7) is None
    assert "RuntimeError" in caplog.text and MARK not in caplog.text


def test_the_call_log_rows_as_written_feed_the_readout():
    """calllog.build 真写出来的那一行(comments_for / score_comments)原样读回来, 归组和计数对得上。"""
    def meta(tool, result, sink):
        row = calllog.build({"tool": tool, "channel": "rest", "user_id": None, "args": {}, "sink": sink,
                             "elapsed_ms": 5, "result": result, "outcome": "ok"})
        return {**row["meta"], "mode": "tool_call"}

    cf = meta("comments_for", {"resolved": True, "existing_comments": [], "comment_rules": [], "hard_rules": []},
              {"source": "tv", "post8": "fxpostzz", "w62": {"g": "withhold", "rs": "withheld", "v": 1, "r_n": 140,
                                                            "r_len": 18, "r_emoji": 25, "r_ask": 7}})
    sc = meta("score_comments",
              {"judge_status": "ok", "passed": False, "summary": {"passed": 2, "needs_review": 0},
               "comments": [{"fix": "改一下"}, {"style_fix": "写法"}, {}]},
              {"source": "tv", "post8": "fxpostzz", "n": 3,
               "w62": {"g": "give", "v": 1, "n": 3, "len_med": 14, "len_sum": 45, "emoji": 1, "ask": 1}})
    sb = FakeClient(rows={"batch_metrics": [_metric(_bj(8, 23, 50), cf), _metric(_bj(9, 0, 5), sc)]})
    calls, truncated = store.report_tool_calls(sb, _bj(8, 0), _bj(10, 0), er.W62_TOOLS)
    assert truncated is False
    rep = er.w62([], {}, {}, calls, "2026-12-08", "2026-12-09")
    assert _day(rep, "2026-12-08")["comments_for"]["withheld"] == 1
    assert _day(rep, "2026-12-09")["score_comments"] == {"withhold": {
        "posts": 1, "from_cf": 1, "own": 0, "n": 3, "len_med": 14, "len_sum": 45, "emoji": 1, "ask": 1, "judged_n": 3,
        "passed_n": 2, "fix": 1, "style_fix": 1}}
    assert calllog.VERSION == 1


def test_exposure_batches_carry_the_arm_and_honour_the_window():
    rows = [{"id": "b1", "project_id": "p", "created_at": _bj(7, 10),
             "params": {"source": "deskcore", "flywheel_arm": "explore", "lesson_exposure": _exp("give")}},
            {"id": "b2", "project_id": "p", "created_at": _bj(8, 10),
             "params": {"source": "deskcore", "flywheel_arm": None}},
            {"id": "b3", "project_id": "p", "created_at": _bj(12, 10),
             "params": {"source": "deskcore", "flywheel_arm": "patterns"}}]
    sb = FakeClient(rows={"batches": rows})
    out, truncated = store.report_exposure_batches(sb, 1, since=_bj(7, 0), until=_bj(9, 0))
    assert truncated is False
    assert [(b["id"], b["flywheel_arm"]) for b in out] == [("b1", "explore"), ("b2", None)]
    call = next(c for c in sb.calls if c["table"] == "batches")
    assert ("gte", "created_at", _bj(7, 0)) in call["filters"] and ("lt", "created_at", _bj(9, 0)) in call["filters"]


# ── 批次那一读也不静默截断(W-62 复核 on aw#187: 原来 _paged(hard_cap=5000) 到 5000 个就停、回最早的那一段) ──────────

def _batch_rows(n: int, *, day: int = 7, group: str = "give") -> list[dict]:
    """``n`` 个写作台批次, 一分钟一个(北京 ``day`` 号 0 点起), id 各不相同。"""
    start = datetime(2026, 12, day, tzinfo=CN)
    return [{"id": f"b-{i:06d}", "project_id": "fxproj-a",
             "created_at": (start + timedelta(minutes=i)).astimezone(timezone.utc).isoformat(),
             "params": {"source": "deskcore", "flywheel_arm": "patterns",
                        "lesson_exposure": _exp(group, day=f"2026-12-{day:02d}")}} for i in range(n)]


def test_report_exposure_batches_reads_the_whole_window_past_the_old_cap():
    rows = _batch_rows(5050)
    sb = FakeClient(rows={"batches": rows})
    out, truncated = store.report_exposure_batches(sb, 1, since=_bj(7, 0), until=_bj(20, 0))
    assert truncated is False and len(out) == 5050
    assert out[-1]["id"] == rows[-1]["id"], "最后几天的也在"
    assert store.REPORT_EXPOSURE_BATCH_CEILING > 5000


@pytest.mark.parametrize("n, ceiling, truncated", [(9, 5, True), (6, 5, True), (5, 5, False), (4, 5, False)])
def test_report_exposure_batches_says_when_the_ceiling_is_hit(caplog, n, ceiling, truncated):
    """窗口里的批次比安全上限多: 回最早的 ``ceiling`` 个, ``truncated`` 是 True(多要一行来判断, 正好拿满不算超); 服务端把每一页
    都钳短也照样翻到上限。"""
    caplog.set_level(logging.DEBUG)
    rows = _batch_rows(n)
    sb = FakeClient(rows={"batches": rows}, max_rows=2)
    out, got = store.report_exposure_batches(sb, 1, None, ceiling, since=_bj(7, 0), until=_bj(9, 0))
    assert got is truncated
    assert [b["id"] for b in out] == [r["id"] for r in rows[:min(n, ceiling)]]
    assert ("safety ceiling" in caplog.text) is truncated
    fetched = sum(1 for c in sb.calls if c["table"] == "batches")
    assert fetched <= -(-(ceiling + 1) // 2) + 1, "不越过上限再多读"


def test_a_truncated_batch_read_marks_the_exposure_table_incomplete():
    rep = er.report(BATCHES, versions=VERSIONS, adoption=ADOPTION, notes=NOTES, days=7, batches_truncated=True)
    assert rep["batches_truncated"] is True
    assert rep["batches"] == {k: None for k in er.BATCH_COUNTS}
    assert rep["cards"] is None and rep["patterns"] is None and rep["no_cards"] is None
    assert rep["outcomes_read"] == {"published": False, "hits": False}
    text = er.format_report(rep)
    assert er.BATCHES_TRUNCATED_LINE in text and "写作台的批次: 不全" in text
    full = er.report(BATCHES, versions=VERSIONS, adoption=ADOPTION, notes=NOTES, days=7)
    assert full["batches_truncated"] is False and full["batches"]["total"] == len(BATCHES)
    assert er.BATCHES_TRUNCATED_LINE not in er.format_report(full)


def test_a_truncated_batch_read_marks_the_batch_layers_incomplete():
    """批次没读全: 靠批次算的几层(批次各几个、漏了的批次、单号带卡、探索臂、人改了多少、发出去 / 起量)都是 None, 写「不全」;
    靠调用算的照常; 读到的那几批照样是「那天是哪一组」的凭据。"""
    partial = [b for b in BATCHES if b["created_at"] < _bj(8, 0)]
    rep = _rep(batches=partial, batches_truncated=True)
    t = rep["totals"]
    assert t["batches"] is None and t["leaks"] == {"batches": None, "comments": 1}
    assert t["give_with_cards"] is None and t["give_batches"] is None and t["explore_project_days"] is None
    assert t["edits"] is None and t["outcomes"] == {c: {"posts": None, "hits": None} for c in er.W62_OUTCOME_CLASSES}
    assert t["check_rules"] is not None and t["comments_for"] is not None and t["score_comments"] is not None
    assert rep["read"] == {"edits": False, "calls": True, "first_scores": True, "published": False, "hits": False,
                           "calls_truncated": False, "batches_truncated": True}
    for r in rep["days"]:
        assert r["batches"] is None and r["leaks"]["batches"] is None and r["edits"] is None
        assert r["give_with_cards"] is None and r["give_batches"] is None and r["explore_project_days"] is None
        assert r["outcomes"] == {c: {"posts": None, "hits": None} for c in er.W62_OUTCOME_CLASSES}
    text = er.format_w62(rep)
    assert er.BATCHES_TRUNCATED_LINE in text and er.CALLS_TRUNCATED_LINE not in text
    assert "批次: 不全" in text and "单号那组带了卡的批次: 不全" in text and f"口径 {CUR}): 不全" in text
    assert "探索臂的项目天: 不全" in text and "给 不全 篇、起量 不全" in text
    # 那天的凭据只有读到的那一批(没有调用)
    for day, g in ((7, "give"), (8, "withhold"), (9, "off")):
        date = f"2026-12-{day:02d}"
        only = er.w62([_batch("b-only", day, 10, _exp(g, day=date))], {}, {}, [], date, date, batches_truncated=True)
        assert _day(only, date)["group"] == g and only["totals"]["days"][g] == 1, (date, g)
    full = _rep()
    assert full["read"]["batches_truncated"] is False and er.BATCHES_TRUNCATED_LINE not in er.format_w62(full)
    unread = er.format_w62(_rep(versions=None))
    assert er.BATCHES_TRUNCATED_LINE not in unread and f"口径 {CUR}): 读不到" in unread, "读不到的还是写读不到"


# ── CLI ─────────────────────────────────────────────────────────────────────────────────────────────────────

def _cli_client() -> FakeClient:
    def params(exp, arm="patterns"):
        return {"source": "deskcore", "flywheel_arm": arm, "lesson_exposure": exp}
    return FakeClient(rows={
        "batches": [
            {"id": "b-g", "project_id": "fxproj-a", "created_at": _bj(7, 10),
             "params": params(_exp("give", cards=["fxc1"], day="2026-12-07"))},
            {"id": "b-w", "project_id": "fxproj-a", "created_at": _bj(8, 10),
             "params": params(_exp("withhold", day="2026-12-08"), arm="explore")},
            {"id": "b-early", "project_id": "fxproj-a", "created_at": _bj(6, 10),
             "params": params(_exp("withhold", cards=["fxc9"], day="2026-12-06"))}],
        "items": [{"id": "i-g", "batch_id": "b-g"}, {"id": "i-w", "batch_id": "b-w"}],
        "versions": [{"id": "v-g", "item_id": "i-g", "title": MARK, "body": MARK},
                     {"id": "v-w", "item_id": "i-w", "title": MARK, "body": MARK}],
        "tv_note_links": [{"note_id": "t-g", "version_id": "v-g", "match_kind": "body_exact"},
                          {"note_id": "t-w", "version_id": "v-w", "match_kind": "edited"}],
        "tv_edit_diffs": [
            {"note_id": "t-g", "version_id": "v-g", "diff_rev": CUR, "changed": True, "title_changed": False,
             "draft_chars": 300, "published_chars": 280, "removed_count": 1, "added_count": 2, "edited_count": 0,
             "draft_title": MARK, "removed_sentences": [MARK]},
            {"note_id": "t-w", "version_id": "v-w", "diff_rev": CUR, "changed": False, "title_changed": False,
             "draft_chars": 300, "published_chars": 300, "removed_count": 0, "added_count": 0, "edited_count": 0}],
        "truth_vault.notes": [{"note_id": "t-g", "tier": "爆", "raw_content": MARK},
                              {"note_id": "t-w", "tier": "趴", "raw_content": MARK}],
        "batch_metrics": [
            _metric(_bj(7, 9), {"mode": "tool_call", "tool": "check_rules", "rules": {"must_fix": 3}}),
            _metric(_bj(8, 9), {"mode": "tool_call", "tool": "comments_for", "comments": {"post8": "fxpost01",
                                                                                         "source": MARK},
                                "w62": {"g": "withhold", "rs": "withheld", "v": 1}}),
            _metric(_bj(8, 9, 30), {"mode": "tool_call", "tool": "score_comments",
                                    "comments": {"post8": "fxpost01", "passed_n": 2, "checks": {"fix": 0}},
                                    "w62": {"g": "withhold", "v": 1, "n": 2, "len_med": 11, "len_sum": 22,
                                            "emoji": 0, "ask": 1}})]})


class _Args:
    days, project, json, since, until = 90, None, True, "2026-12-07", "2026-12-08"


def test_cli_prints_the_two_group_section_read_only(capsys):
    c = _cli_client()
    assert cli._lesson_exposure(c, _Args) == 0
    out = capsys.readouterr().out
    rep = json.loads(out[out.index("{"):])
    w = rep["w62"]
    assert (w["since"], w["until"]) == ("2026-12-07", "2026-12-08")
    assert rep["window"] == {"since": "2026-12-07", "until": "2026-12-08"}
    assert rep["batches"]["total"] == 2, "窗口前一天那一批不在"
    assert w["totals"]["batches"]["give"] == 1 and w["totals"]["batches"]["withhold"] == 1
    assert w["totals"]["edits"]["give"] == {"pairs": 1, "changed": 1, "ops": 3}
    assert w["totals"]["outcomes"]["give"] == {"posts": 1, "hits": 1}
    assert w["totals"]["check_rules"]["give"] == {"calls": 1, "must_fix": 3}
    assert w["totals"]["score_comments"]["withhold"]["len_med"] == 11
    assert w["totals"]["explore_project_days"] == 1
    assert not [x for x in c.calls if x["op"] != "select"], "只读"
    batch_call = next(x for x in c.calls if x["table"] == "batches")
    assert ("gte", "created_at", "2026-12-06T16:00:00+00:00") in batch_call["filters"]
    assert ("lt", "created_at", "2026-12-08T16:00:00+00:00") in batch_call["filters"]
    calls_call = next(x for x in c.calls if x["table"] == "batch_metrics")
    assert ("gte", "created_at", "2026-12-06T04:00:00+00:00") in calls_call["filters"]
    assert MARK not in out

    _Args.json = False
    try:
        assert cli._lesson_exposure(c, _Args) == 0
    finally:
        _Args.json = True
    text = capsys.readouterr().out
    assert "经验卡曝光(北京日 2026-12-07 ~ 2026-12-08" in text and "W-62 两组" in text and MARK not in text


def test_cli_leaves_out_a_post_first_scored_long_before_the_window(capsys):
    """那篇帖第一次判是在窗口前两天(往前多读的 12 小时之外), 窗口里那一次是重判: 整篇不进。"""
    sc = {"mode": "tool_call", "tool": "score_comments", "comments": {"post8": "fxpostB1", "checks": {}},
          "w62": {"g": "withhold", "v": 1, "n": 2, "len_med": 11, "len_sum": 22, "emoji": 0, "ask": 0}}
    rescore = dict(sc, w62=dict(sc["w62"], g="give", len_med=99))
    fresh = dict(sc, comments={"post8": "fxpostB2", "checks": {}}, w62=dict(sc["w62"], g="give", len_med=7))
    c = FakeClient(rows={"batches": [], "batch_metrics": [
        _metric(_bj(5, 10), sc), _metric(_bj(7, 10), rescore), _metric(_bj(7, 11), fresh)]})
    assert cli._lesson_exposure(c, _Args) == 0
    out = capsys.readouterr().out
    rep = json.loads(out[out.index("{"):])
    tot = rep["w62"]["totals"]["score_comments"]
    assert set(tot) == {"give"} and tot["give"]["posts"] == 1 and tot["give"]["len_med"] == 7
    earlier = [x for x in c.calls if x["table"] == "batch_metrics" and ("lt", "created_at", "2026-12-06T16:00:00+00:00")
               in x["filters"]]
    assert earlier, "窗口里判过的那几篇, 再往前查有没有判过"
    assert not [x for x in c.calls if x["op"] != "select"]


def test_cli_says_when_the_earlier_scores_are_unreadable(monkeypatch, capsys):
    monkeypatch.setattr(store, "report_scored_posts_before", lambda *a, **k: None)
    assert cli._lesson_exposure(_cli_client(), _Args) == 0
    out = capsys.readouterr().out
    assert "更早的 score_comments 留痕读不到" in out
    rep = json.loads(out[out.index("{"):])
    assert rep["w62"]["totals"]["score_comments"] is None and rep["w62"]["totals"]["check_rules"] is not None


def test_cli_says_which_layer_was_unreadable(monkeypatch, capsys):
    monkeypatch.setattr(store, "report_tool_calls", lambda *a, **k: None)
    monkeypatch.setattr(store, "report_edit_diffs", lambda *a, **k: None)
    assert cli._lesson_exposure(_cli_client(), _Args) == 0
    out = capsys.readouterr().out
    assert "调用留痕读不到" in out and "tv_edit_diffs 读不到" in out
    rep = json.loads(out[out.index("{"):])
    assert rep["w62"]["totals"]["edits"] is None and rep["w62"]["totals"]["score_comments"] is None


def _cli_client_over() -> FakeClient:
    """``_cli_client`` 再加一行更晚的 check_rules(12-08 11:00): 上限 3 时 score_comments 那一行在读到的那一段里, 后面还有。"""
    c = _cli_client()
    c.rows["batch_metrics"].append(_metric(_bj(8, 11), {"mode": "tool_call", "tool": "check_rules",
                                                        "rules": {"must_fix": 1}, "w62": {"g": "withhold"}}))
    return c


def test_cli_marks_the_call_layers_incomplete_when_the_ceiling_is_hit(monkeypatch, capsys):
    """Codex on aw#187 (2): 调用留痕超过安全上限 → 印一句没读全; JSON 里那几层是 None、read 里标着; 不再往前查「更早判过」。
    读到的那一段里就有一行 score_comments(W-62 复核 on aw#187: 原来上限 2 时它不在读到的那一段里, 当成读全也不会往前查,
    「不再往前查」那一句是空转的)。"""
    monkeypatch.setattr(store, "REPORT_TOOL_CALL_CEILING", 3)
    real, got = store.report_tool_calls, []

    def spy(*a, **k):
        got.append(real(*a, **k))
        return got[-1]
    monkeypatch.setattr(store, "report_tool_calls", spy)
    c = _cli_client_over()
    assert cli._lesson_exposure(c, _Args) == 0
    out = capsys.readouterr().out
    assert "调用留痕超过 3 行的安全上限, 没读全" in out
    ((read_rows, truncated),) = got
    assert truncated is True and [r["tool"] for r in read_rows] == ["check_rules", "comments_for", "score_comments"], \
        "读到的那一段里有 score_comments(帖 fxpost01), 当成读全的话会拿它往前查"
    rep = json.loads(out[out.index("{"):])
    w = rep["w62"]
    assert w["read"]["calls_truncated"] is True and w["read"]["calls"] is False and w["read"]["first_scores"] is False
    t = w["totals"]
    assert t["check_rules"] is None and t["comments_for"] is None and t["score_comments"] is None
    assert t["leaks"]["comments"] is None
    assert t["edits"] is not None and t["batches"]["give"] == 1, "别的几层照常"
    earlier = [x for x in c.calls if x["table"] == "batch_metrics" and ("lt", "created_at", "2026-12-06T16:00:00+00:00")
               in x["filters"]]
    assert not earlier, "没读全就不查更早判过没有"
    assert not [x for x in c.calls if x["op"] != "select"]

    _Args.json = False
    try:
        assert cli._lesson_exposure(_cli_client_over(), _Args) == 0
    finally:
        _Args.json = True
    text = capsys.readouterr().out
    assert er.CALLS_TRUNCATED_LINE in text and "不全" in text and MARK not in text

    # 对照: 同一个上限、正好三行(没有那一行更晚的)是读全了 —— 照常往前查那篇帖之前判过没有(上面那个「不查」不是空转)
    full = _cli_client()
    assert cli._lesson_exposure(full, _Args) == 0
    out = capsys.readouterr().out
    assert "安全上限" not in out and json.loads(out[out.index("{"):])["w62"]["read"]["calls_truncated"] is False
    assert [x for x in full.calls if x["table"] == "batch_metrics"
            and ("lt", "created_at", "2026-12-06T16:00:00+00:00") in x["filters"]]


@pytest.mark.parametrize("ceiling, truncated", [(1, True), (2, False)])
def test_cli_marks_the_batch_layers_incomplete_when_the_ceiling_is_hit(monkeypatch, capsys, ceiling, truncated):
    """批次超过安全上限(窗口里两批: 12-07 的给、12-08 的不给) → 印一句没读全; 曝光表和 W-62 两组里靠批次算的那几层是 None、
    标着; 往下那几读(版本、对上 TV、笔记、改稿差异)不读了; 调用留痕那几层照常。正好两批不算超。"""
    monkeypatch.setattr(store, "REPORT_EXPOSURE_BATCH_CEILING", ceiling)
    c = _cli_client()
    assert cli._lesson_exposure(c, _Args) == 0
    out = capsys.readouterr().out
    assert (f"批次超过 {ceiling} 个的安全上限, 没读全" in out) is truncated
    rep = json.loads(out[out.index("{"):])
    w = rep["w62"]
    assert rep["batches_truncated"] is truncated and w["read"]["batches_truncated"] is truncated
    assert w["totals"]["check_rules"]["give"] == {"calls": 1, "must_fix": 3}, "调用那几层照常"
    assert _day(w, "2026-12-07")["group"] == "give", "读到的那一批照样认得出组"
    downstream = [x for x in c.calls if x["table"] in ("items", "versions", "tv_note_links", "tv_edit_diffs",
                                                         "truth_vault.notes")]
    if truncated:
        assert rep["batches"] == {k: None for k in er.BATCH_COUNTS} and rep["cards"] is None
        assert w["totals"]["batches"] is None and w["totals"]["edits"] is None
        assert w["totals"]["outcomes"]["give"] == {"posts": None, "hits": None}
        assert not downstream, "没读全就不往下读"
    else:
        assert rep["batches"]["total"] == 2 and w["totals"]["batches"]["withhold"] == 1
        assert w["totals"]["edits"]["give"] == {"pairs": 1, "changed": 1, "ops": 3} and downstream
    assert not [x for x in c.calls if x["op"] != "select"]

    _Args.json = False
    try:
        assert cli._lesson_exposure(_cli_client(), _Args) == 0
    finally:
        _Args.json = True
    text = capsys.readouterr().out
    assert text.count(er.BATCHES_TRUNCATED_LINE) == (2 if truncated else 0), "曝光表和 W-62 两组各一句"
    assert MARK not in text


def test_cli_reads_the_whole_window_when_it_fits(capsys):
    assert cli._lesson_exposure(_cli_client(), _Args) == 0
    out = capsys.readouterr().out
    assert "安全上限" not in out
    rep = json.loads(out[out.index("{"):])
    assert rep["w62"]["read"]["calls_truncated"] is False and rep["w62"]["read"]["calls"] is True
    assert rep["batches_truncated"] is False and rep["w62"]["read"]["batches_truncated"] is False


@pytest.mark.parametrize("since, until", [("12/07", None), ("2026-12-09", "2026-12-08")])
def test_cli_rejects_a_bad_window(capsys, since, until):
    class Bad(_Args):
        pass
    Bad.since, Bad.until = since, until
    assert cli._lesson_exposure(_cli_client(), Bad) == 2
    assert "YYYY-MM-DD" in capsys.readouterr().out


def test_cli_without_a_window_keeps_the_days_query():
    c = FakeClient(rows={"batches": [], "batch_metrics": []})

    class Old:
        days, project, json = 30, None, True
    assert cli._lesson_exposure(c, Old) == 0
    batch_call = next(x for x in c.calls if x["table"] == "batches")
    assert not [f for f in batch_call["filters"] if f[0] == "lt"], "不给窗口时批次那一读和原来一样"


def test_cli_parser_takes_since_and_until(monkeypatch):
    import config
    from deskcore import core
    seen = {}

    def fake(sb, args):
        seen.update(since=args.since, until=args.until, days=args.days)
        return 0
    monkeypatch.setattr(cli, "_lesson_exposure", fake)
    monkeypatch.setattr(core, "sb", lambda: None)
    monkeypatch.setattr(config, "RULE_COMPILE_AUTO", config.RULE_COMPILE_AUTO)   # main 会把它关掉; 用例完了还原
    assert cli.main(["lesson-exposure", "--since", "2026-12-14", "--until", "2026-12-27"]) == 0
    assert seen == {"since": "2026-12-14", "until": "2026-12-27", "days": 90}


# ── 没接 TV 的项目(D-188 补, 12-01): 单列, 不进两组的比较 ─────────────────────────────────────────────────────

def _cr_g2(at, must_fix, g) -> dict:
    row = _cr(at, must_fix)
    row["meta"]["w62"] = {"g": g}
    return row


UNMAPPED_BATCHES = [
    _batch("u-1", 8, 10, _exp("unmapped", cards=["fxc5"], patterns=["fxp5"], day="2026-12-08"), project="fxproj-u"),
    _batch("u-2", 8, 11, _exp("unmapped", day="2026-12-08"), project="fxproj-u"),
    _batch("u-3", 9, 10, _exp("unmapped", cards=["fxc5"], day="2026-12-09"), project="fxproj-u"),
]


def test_batch_class_knows_unmapped():
    assert er.batch_class(_exp("unmapped")) == "unmapped"
    assert er.batch_class(_exp("unmapped", mixed=True)) == "mixed", "接上的那 12 小时里两种都有: 照旧是 mixed"
    assert "unmapped" in er.W62_GROUPS and "unmapped" in er.W62_CLASSES
    assert "unmapped" not in er.W62_OUTCOME_CLASSES and "unmapped" not in er.DAY_GROUPS


def test_unmapped_batches_are_listed_apart_and_never_leaks_or_give():
    edits = {"vu1": {"rev": CUR, "changed": True, "title_changed": False, "removed": 4, "added": 4, "edited": 4}}
    rep = er.w62(UNMAPPED_BATCHES, {"u-1": ["vu1"]}, edits, [], "2026-12-08", "2026-12-09",
                 adoption={"by_version": {"vu1": {"note_id": "tu1"}}}, notes={"tu1": {"tier": "爆"}})
    d8, d9 = _day(rep, "2026-12-08"), _day(rep, "2026-12-09")
    assert d8["group"] == "withhold" and d9["group"] == "give", "那天只有没接 TV 的批次: 开关开着, 照单双号"
    assert d8["batches"]["unmapped"] == 2 and d8["batches"]["withhold"] == 0
    assert d8["leaks"]["batches"] == 0, "双号那天带着卡和规律, 不是漏"
    assert (d8["unmapped_with_cards"], d8["unmapped_batches"]) == (1, 2)
    assert (d9["give_with_cards"], d9["give_batches"]) == (0, 0), "单号那天也不算进单号那组"
    t = rep["totals"]
    assert (t["unmapped_with_cards"], t["unmapped_batches"]) == (2, 3) and t["batches"]["unmapped"] == 3
    assert t["leaks"]["batches"] == 0 and (t["give_with_cards"], t["give_batches"]) == (0, 0)
    assert set(t["edits"]) == {"give", "withhold", "mixed", "off"} and all(v["pairs"] == 0 for v in t["edits"].values())
    assert all(v == {"posts": 0, "hits": 0} for v in t["outcomes"].values()), "发出去 / 起量也不进"
    text = er.format_w62(rep)
    assert "没接 TV 的项目(不分组, 单双号都照常给, 只列着不比): 批次 3 个、其中带了卡的 2 个" in text
    assert "没接TV(不分组) 3" in text


def test_check_rules_of_an_unmapped_project_go_to_their_own_cell():
    calls = [_cr_g2(_bj(8, 10), 3, "unmapped"), _cr_g2(_bj(8, 11), 1, "withhold")]
    rep = er.w62([], {}, {}, calls, "2026-12-08", "2026-12-08")
    d8 = _day(rep, "2026-12-08")
    assert d8["group"] == "withhold"
    assert d8["check_rules"] == {"calls": 1, "must_fix": 1} and d8["check_rules_unmapped"] == {"calls": 1, "must_fix": 3}
    assert rep["totals"]["check_rules"]["withhold"] == {"calls": 1, "must_fix": 1}
    assert rep["totals"]["check_rules_unmapped"] == {"calls": 1, "must_fix": 3}
    only = er.w62([], {}, {}, calls[:1], "2026-12-08", "2026-12-08")
    assert _day(only, "2026-12-08")["group"] == "withhold", "只有没接 TV 的那一次: 也说明那天开关开着"
    cr = only["totals"]["check_rules"]
    assert cr["withhold"] == cr["none"] == {"calls": 0, "must_fix": 0}, "不归到那天的组, 也不进「没有记录」"
    text = er.format_w62(only)
    assert "check_rules 1 次 3 条必须改" in text and "不给的日子 0 次 0 条" in text
    assert er.w62([], {}, {}, None, "2026-12-08", "2026-12-08")["totals"]["check_rules_unmapped"] is None


def test_the_exposure_table_counts_unmapped_batches_without_cards_as_no_cards():
    rep = er.report(UNMAPPED_BATCHES)
    assert rep["batches"]["unmapped"] == 3 and rep["batches"]["no_cards"] == 1 and rep["no_cards"]["batches"] == 1
    assert "没接 TV 的项目天天照常给, 它的 3 个照算" in er.format_report(rep)


def test_old_rows_read_exactly_as_before():
    """12-01 之前的行(没有 unmapped、没有 card_rel): 原来那几栏的数一个不变, 新的几栏是 0。"""
    rep = _rep()
    t = rep["totals"]
    assert t["batches"] == {"give": 3, "withhold": 3, "mixed": 1, "off": 1, "unmapped": 0, "unknown": 1, "before": 2}
    assert t["leaks"] == {"batches": 2, "comments": 1} and (t["give_with_cards"], t["give_batches"]) == (1, 3)
    assert (t["unmapped_batches"], t["unmapped_with_cards"]) == (0, 0)
    assert t["check_rules_unmapped"] == {"calls": 0, "must_fix": 0}
    assert t["base_same"] is None and t["by_stage"] is None, "没给名单"
    assert er.STAGES_MISSING_LINE in er.format_w62(rep)


# ── 单号那组、基础阶段的项目带了同品类卡的批次 x/n, 按 12-14 名单分层(D-188 补, 12-01) ────────────────────────

BASE8, OWN8 = "a1b2c3d4", "e5f6a7b8"                  # 合成的项目 id 前 8 位


def _exp_rel(group, cards, rels, day, **kw) -> dict:
    e = _exp(group, cards=cards, day=day, **kw)
    e["card_rel"] = list(rels)
    return e


SAME_BATCHES = [
    _batch("s-1", 7, 10, _exp_rel("give", ["fxs1", "fxs2"], ["same", "other"], "2026-12-07"), project=BASE8),
    _batch("s-2", 7, 11, _exp_rel("give", ["ext:fxe1"], ["same"], "2026-12-07"), project=BASE8),    # 外部卡不算
    _batch("s-3", 7, 12, _exp_rel("give", ["fxs3"], [None], "2026-12-07"), project=BASE8),          # 没有关系标记
    _batch("s-4", 7, 13, _exp("give", cards=["fxs4"], day="2026-12-07"), project=BASE8),             # 12-01 之前的行
    _batch("s-5", 7, 14, _exp("give", day="2026-12-07"), project=BASE8 + "ffff"),                    # 没拿到卡
    _batch("s-6", 8, 10, _exp_rel("withhold", [], [], "2026-12-08"), project=BASE8),
    _batch("s-7", 7, 15, _exp_rel("give", ["fxs7"], ["same"], "2026-12-07"), project=OWN8),
    _batch("s-8", 7, 16, _exp_rel("give", ["fxs8"], ["same"], "2026-12-07"), project="fxproj-z"),
    _batch("s-9", 7, 17, _exp_rel("unmapped", ["fxs9"], ["same"], "2026-12-07"), project=BASE8),
    _batch("s-10", 7, 18, _exp_rel("give", ["fxs10"], ["same"], "2026-12-07", mixed=True), project=BASE8),
]
SAME_VERSIONS = {"s-1": ["vs1"], "s-6": ["vs6"], "s-7": ["vs7"]}
SAME_EDITS = {"vs1": {"rev": CUR, "changed": True, "title_changed": False, "removed": 1, "added": 1, "edited": 0},
              "vs6": {"rev": CUR, "changed": False, "title_changed": False, "removed": 0, "added": 0, "edited": 0},
              "vs7": {"rev": CUR, "changed": True, "title_changed": True, "removed": 0, "added": 3, "edited": 0}}


def _same_rep(*, edits=SAME_EDITS, **kw):
    return er.w62(SAME_BATCHES, SAME_VERSIONS, edits, [], "2026-12-07", "2026-12-08",
                  stages=er.load_stages({"base": [BASE8], "own": [OWN8.upper()]}), **kw)


def test_base_stage_give_batches_with_a_same_category_card():
    rep = _same_rep()
    want = {"x": 1, "n": 5, "no_rel": 2}
    assert _day(rep, "2026-12-07")["base_same"] == want and rep["totals"]["base_same"] == want
    assert _day(rep, "2026-12-08")["base_same"] == {"x": 0, "n": 0, "no_rel": 0}, "双号那组不数"
    text = er.format_w62(rep)
    assert ("单号那组、基础阶段的项目带了至少一张同品类卡的批次(外部参考卡不算; 名单是 12-14 那一份): 1/5"
            "(有卡、卡上一个关系标记都没有的 2 个)") in text


def test_the_stage_split_counts_batches_cards_and_edits_per_stage():
    by = _same_rep()["totals"]["by_stage"]
    assert set(by) == {"base", "own", "unlisted"}
    base = by["base"]
    assert base["batches"]["give"] == 5 and base["batches"]["withhold"] == 1
    assert base["batches"]["unmapped"] == 1 and base["batches"]["mixed"] == 1
    assert (base["give_with_cards"], base["give_with_same"], base["give_batches"]) == (4, 1, 5), "外部卡也是卡"
    assert base["edits"]["give"] == {"pairs": 1, "changed": 1, "ops": 2}
    assert base["edits"]["withhold"] == {"pairs": 1, "changed": 0, "ops": 0}
    own = by["own"]
    assert (own["give_with_cards"], own["give_with_same"], own["give_batches"]) == (1, 1, 1)
    assert own["edits"]["give"] == {"pairs": 1, "changed": 1, "ops": 3}
    assert by["unlisted"]["give_batches"] == 1 and by["unlisted"]["batches"]["give"] == 1
    assert _same_rep(edits=None)["totals"]["by_stage"]["base"]["edits"] is None
    text = er.format_w62(_same_rep())
    assert "按 12-14 的项目阶段分层: 基础阶段: 批次 5/1/1(给/不给/混), 单号带卡 4/5、带同品类卡 1" in text
    assert "名单外: " in text and "fxproj" not in text and BASE8 not in text


def test_the_stage_split_is_none_when_the_batches_are_truncated():
    rep = _same_rep(batches_truncated=True)
    assert rep["totals"]["base_same"] is None and rep["totals"]["by_stage"] is None
    assert all(r["base_same"] is None for r in rep["days"])
    assert "基础阶段的项目带了同品类卡的批次: 不全" in er.format_w62(rep)


def test_load_stages_takes_ids_or_prefixes():
    assert er.load_stages({"base": [BASE8 + "ffff", BASE8.upper()], "own": [OWN8]}) == {BASE8: "base", OWN8: "own"}
    assert er.load_stages({}) == {} and er.load_stages({"own": []}) == {}
    assert er.stage_of(BASE8 + "0000", {BASE8: "base"}) == "base" and er.stage_of("fxproj-z", {BASE8: "base"}) == "unlisted"


@pytest.mark.parametrize("bad", [[], {"base": BASE8}, {"base": ["zzzzzzzz"]}, {"base": [7]}, {"later": []},
                                 {"base": [BASE8], "own": [BASE8.upper()]}, {"base": ["a1b2"]}])
def test_load_stages_rejects_bad_lists_without_echoing_ids(bad):
    with pytest.raises(ValueError) as e:
        er.load_stages(bad)
    assert BASE8 not in str(e.value).lower()


def test_cli_reads_a_local_stage_list(tmp_path, capsys):
    c = _cli_client()
    for b in c.rows["batches"]:
        b["project_id"] = BASE8
    path = tmp_path / "stages.json"
    path.write_text(json.dumps({"base": [BASE8]}), encoding="utf-8")

    class Args(_Args):
        stages = str(path)
    assert cli._lesson_exposure(c, Args) == 0
    out = capsys.readouterr().out
    w = json.loads(out[out.index("{"):])["w62"]
    assert w["totals"]["base_same"] == {"x": 0, "n": 1, "no_rel": 1}
    assert w["totals"]["by_stage"]["base"]["give_batches"] == 1 and w["totals"]["by_stage"]["own"]["give_batches"] == 0
    assert BASE8 not in out, "名单里的 id 不印出来"
    assert not [x for x in c.calls if x["op"] != "select"], "只读"


@pytest.mark.parametrize("content", ["不是 JSON", json.dumps({"base": ["zzzzzzzz"]}), None])
def test_cli_refuses_a_bad_stage_list(tmp_path, capsys, content):
    path = tmp_path / "stages.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")

    class Args(_Args):
        stages = str(path)
    c = _cli_client()
    assert cli._lesson_exposure(c, Args) == 2
    out = capsys.readouterr().out
    assert "--stages 那份名单读不了" in out and "zzzzzzzz" not in out
    assert not c.calls, "名单读不了就不读库"


def test_the_protocol_and_the_call_log_version_are_untouched():
    assert tools.protocol_text()[1] == PINNED_PROTOCOL_VERSION
    assert calllog.VERSION == 1


def test_this_file_has_no_uuid_shaped_strings():
    text = pathlib.Path(__file__).read_text(encoding="utf-8")
    assert not re.search(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", text)


def test_same_cat_reads_each_relation():
    """同品类 = card_rel 是 same、不是外部卡; no_rel = 有卡、一个关系标记都没有(own / same / other 都算标记)。"""
    def sc(cards, rels):
        return er._same_cat({"cards": cards, "card_rel": rels})
    assert sc(["fxa", "fxb"], ["other", "other"]) == (False, False), "只有别的品类的卡: 有关系标记, 不算 no_rel"
    assert sc(["fxa"], ["own"]) == (False, False)
    assert sc(["fxa", "fxb"], ["other", "same"]) == (True, False)
    assert sc(["ext:fxe"], ["same"]) == (False, False), "外部卡不算同品类"
    assert sc(["fxa"], [None]) == sc(["fxa", "fxb"], ["外部"]) == (False, True)
    assert sc([], []) == (False, False), "没卡不算 no_rel"
    assert er._same_cat({"cards": ["fxa"]}) == (False, True), "12-01 之前的行(没有 card_rel)"


# ── 调用留痕按调用的那一刻归(Codex on aw#187, 12-01) ─────────────────────────────────────────────────────────────
# 一行留痕的 created_at 是后台把它写进库的那一刻(回包之后): 北京 23:59:59 的一次 check_rules 记了 give, 0 点之后才写进库,
# 原来就落进第二天(双号那天)。calllog 现在在 meta 里记 called_at(调用开始那一刻, epoch 秒), 周报的窗口和按天归都按它;
# 没有它的旧行照旧按 created_at。

def _epoch(day: int, hh: int, mm: int = 0, ss: int = 0) -> int:
    """北京时间 → UTC 的 epoch 秒(called_at 的样子)。"""
    return int(datetime(2026, 12, day, hh, mm, ss, tzinfo=CN).timestamp())


def _logged(tool: str, sink: dict, result: dict, *, called_at, created_at: str) -> dict:
    """calllog.build 真写出来的那一行, 带着调用开始的那一刻(``called_at``)和写进库的那一刻(``created_at``)。"""
    row = calllog.build({"tool": tool, "channel": "rest", "user_id": None, "args": {}, "sink": sink, "elapsed_ms": 900,
                         "result": result, "outcome": "ok", "called_at": called_at})
    return {"id": f"m-{created_at}", "created_at": created_at, "project_id": None,
            "meta": {**row["meta"], "mode": "tool_call"}}


RULES_OUT = {"status": "checked", "summary": {"must_fix": 3}}


def test_submit_stamps_the_moment_the_call_started(monkeypatch):
    """submit 交过来那一刻就算好调用开始的那一刻(墙上的钟减去耗时, epoch 秒往下取整), build 写进 meta.called_at —— 只是
    一个整数, 过 _clean。没交、交的不是正整数: 没有这个键(旧行的样子)。行的形状版本还是 1。"""
    from tests.test_flywheel_arm import ME
    monkeypatch.setenv(calllog.ENV_SWITCH, "1")
    calllog.reset()
    written: list = []
    monkeypatch.setattr(calllog, "_store", written.append)
    monkeypatch.setattr(calllog, "_wall", lambda: _epoch(8, 0) + 0.7)          # 北京 12-08 00:00:00.7 交过来
    try:
        assert calllog.submit(tool="check_rules", channel="rest", user_id=ME, args={}, sink={"w62": {"g": "give"}},
                              elapsed_ms=1500, result=RULES_OUT) is True
        assert calllog.flush(5)
    finally:
        calllog.reset()
    (row,) = written
    assert row["meta"]["called_at"] == _epoch(7, 23, 59, 59), "1.5 秒之前开始的: 北京 12-07 23:59:59"
    assert row["meta"]["w62"] == {"g": "give"} and row["meta"]["v"] == calllog.VERSION == 1
    assert calllog._clean(row["meta"]) == row["meta"]
    base = {"tool": "check_rules", "channel": "rest", "user_id": None, "args": {}, "sink": {}, "elapsed_ms": 9,
            "result": {}, "outcome": "ok"}
    assert "called_at" not in calllog.build(base)["meta"]
    for bad in (None, "1765123199", True, 0, -5, 2e12):
        assert "called_at" not in calllog.build({**base, "called_at": bad})["meta"], bad


def test_a_call_just_before_midnight_written_after_it_counts_on_its_own_day():
    """Codex 的例子: 北京 12-07(单号)23:59:59 的一次 check_rules 记了 give, 0 点之后才写进库。按调用的那一刻归: 必须改记在
    12-07 给的那一组, 12-08 什么都没有。对照: 同一行没有 called_at(旧行)照旧按写进库的那一刻, 落进 12-08 不给的那一组。"""
    row = _logged("check_rules", {"w62": {"g": "give"}}, RULES_OUT, called_at=_epoch(7, 23, 59, 59),
                  created_at=_bj(8, 0, 1))
    calls, truncated = store.report_tool_calls(FakeClient(rows={"batch_metrics": [row]}), _bj(7, 0), _bj(9, 0),
                                               er.W62_TOOLS)
    assert truncated is False and [c["at"] for c in calls] == ["2026-12-07T15:59:59+00:00"]
    rep = er.w62([], {}, {}, calls, "2026-12-07", "2026-12-08")
    d7, d8 = _day(rep, "2026-12-07"), _day(rep, "2026-12-08")
    assert d7["group"] == "give" and d7["g_seen"]["give"] == 1 and d7["check_rules"] == {"calls": 1, "must_fix": 3}
    assert d8["group"] == "none" and d8["check_rules"] == {"calls": 0, "must_fix": 0}
    assert rep["totals"]["check_rules"]["give"] == {"calls": 1, "must_fix": 3}
    assert rep["totals"]["check_rules"]["withhold"] == {"calls": 0, "must_fix": 0}

    old = {**row, "meta": {k: v for k, v in row["meta"].items() if k != "called_at"}}
    calls, _ = store.report_tool_calls(FakeClient(rows={"batch_metrics": [old]}), _bj(7, 0), _bj(9, 0), er.W62_TOOLS)
    assert [c["at"] for c in calls] == [_bj(8, 0, 1)]
    rep = er.w62([], {}, {}, calls, "2026-12-07", "2026-12-08")
    assert _day(rep, "2026-12-08")["check_rules"] == {"calls": 1, "must_fix": 3}
    assert rep["totals"]["check_rules"]["withhold"] == {"calls": 1, "must_fix": 3}, "旧行: 原来那个错, 只剩它们"


def test_a_delayed_insert_is_read_back_and_counted_by_when_the_call_started():
    """后台写得晚: 调用在窗口最后一天、写进库已过窗口末尾的, 库里多读的那一段(REPORT_CALL_INSERT_SLACK)把它读回来、按调用
    的那一刻归进窗口; 调用在窗口开头之前、写进库落在窗口里的不收; 调用在窗口末尾之后的不收; 调用之后超过那一段才写进库的
    读不到(同原来)。"""
    give, withhold = {"w62": {"g": "give"}}, {"w62": {"g": "withhold"}}
    rows = [
        _logged("check_rules", give, RULES_OUT, called_at=_epoch(6, 23, 59, 30), created_at=_bj(7, 0, 1)),
        _logged("check_rules", withhold, {"status": "checked", "summary": {"must_fix": 2}},
                called_at=_epoch(8, 23, 50), created_at=_bj(9, 0, 20)),
        _logged("check_rules", give, RULES_OUT, called_at=_epoch(9, 0, 5), created_at=_bj(9, 0, 30)),
        _logged("check_rules", withhold, RULES_OUT, called_at=_epoch(8, 22), created_at=_bj(9, 1, 30)),
    ]
    sb = FakeClient(rows={"batch_metrics": rows})
    calls, truncated = store.report_tool_calls(sb, _bj(7, 0), _bj(9, 0), er.W62_TOOLS)
    assert truncated is False and [c["at"] for c in calls] == ["2026-12-08T15:50:00+00:00"]
    call = next(c for c in sb.calls if c["table"] == "batch_metrics")
    assert ("gte", "created_at", _bj(7, 0)) in call["filters"], "写进库不会早于调用: 下头不多读"
    assert ("lt", "created_at", _bj(9, 1)) in call["filters"], "上头多读一小时"
    assert store.REPORT_CALL_INSERT_SLACK == timedelta(hours=1)
    rep = er.w62([], {}, {}, calls, "2026-12-07", "2026-12-08")
    assert _day(rep, "2026-12-08")["check_rules"] == {"calls": 1, "must_fix": 2}
    assert _day(rep, "2026-12-07")["check_rules"] == {"calls": 0, "must_fix": 0}


def test_old_rows_without_the_call_moment_read_exactly_as_before():
    """12-01 之前写的行没有 called_at(或者认不出的): at 是原样的 created_at, 窗口照旧是 [since, until) —— 库里多读的那一段
    里的旧行不收。和新行混着读, 各按各的。"""
    rows = [
        _metric(_bj(8, 23, 59), {"mode": "tool_call", "tool": "check_rules", "rules": {"must_fix": 1}}),
        _metric(_bj(8, 23, 58), {"mode": "tool_call", "tool": "check_rules", "rules": {"must_fix": 4},
                                 "called_at": "1765123199"}),
        _metric(_bj(9, 0, 30), {"mode": "tool_call", "tool": "check_rules", "rules": {"must_fix": 5}}),
        _logged("check_rules", {"w62": {"g": "withhold"}}, RULES_OUT, called_at=_epoch(8, 23, 59, 50),
                created_at=_bj(9, 0, 2)),
    ]
    sb = FakeClient(rows={"batch_metrics": rows})
    calls, truncated = store.report_tool_calls(sb, _bj(7, 0), _bj(9, 0), er.W62_TOOLS)
    assert truncated is False
    assert [c["at"] for c in calls] == [_bj(8, 23, 58), _bj(8, 23, 59), "2026-12-08T15:59:50+00:00"]
    assert [c["meta"]["rules"]["must_fix"] for c in calls] == [4, 1, 3]
    assert all(set(c["meta"]) <= {"tool", "outcome", "w62", "comments", "rules"} for c in calls), "meta 只留那几块"
    rep = er.w62([], {}, {}, calls, "2026-12-07", "2026-12-08")
    assert _day(rep, "2026-12-08")["check_rules"] == {"calls": 3, "must_fix": 8}


# ── 按组定下来的那一刻归(复审 on aw#187) ──────────────────────────────────────────────────────────────────────────
# called_at 是调用开始的那一刻; comments_for 的组却在调用最后一步(_reader_numbers_step)才定, check_rules 的也晚一次线程池的
# 转手。跨了北京 0 点两头就不是同一天: 23:59:58 开始、0 点之后定组的 comments_for 记的是第二天的组, 按 called_at 归就把它
# 那一句「没给」放进单号那天。记了组的几处同时记下那一刻(w62_at, calllog 写成 meta.w62_at), 周报有它就先按它。往下取整:
# 北京 0 点是 UTC 的整秒, 23:59:59.6 还在它自己那天(四舍五入会推进第二天)。

def test_called_at_floors_a_start_in_the_last_half_second_before_midnight(monkeypatch):
    """北京 12-08 00:00:00.4 交过来、耗时 800 毫秒: 调用是 12-07 23:59:59.6 开始的, called_at 记 23:59:59, 归 12-07 给的那一组。
    四舍五入会记成 00:00:00、推进 12-08(另一组) —— 上面那条用例的 23:59:59.2 两种取法一样, 钉不住。"""
    monkeypatch.setattr(calllog, "_wall", lambda: _epoch(8, 0) + 0.4)
    called_at = calllog._called_at(800)
    assert called_at == _epoch(7, 23, 59, 59)
    row = _logged("check_rules", {"w62": {"g": "give"}}, RULES_OUT, called_at=called_at, created_at=_bj(8, 0, 1))
    calls, _ = store.report_tool_calls(FakeClient(rows={"batch_metrics": [row]}), _bj(7, 0), _bj(9, 0), er.W62_TOOLS)
    rep = er.w62([], {}, {}, calls, "2026-12-07", "2026-12-08")
    assert _day(rep, "2026-12-07")["check_rules"] == {"calls": 1, "must_fix": 3}
    assert _day(rep, "2026-12-08")["check_rules"] == {"calls": 0, "must_fix": 0}


def test_the_group_stamp_floors_too():
    """core._w62_at: 组定下来那一刻的 epoch 秒, 往下取整(23:59:59.6 → 23:59:59, 还是 12-07); 认不出的回 None。"""
    from deskcore import core
    at = datetime(2026, 12, 7, 23, 59, 59, 600000, tzinfo=CN)
    assert core._w62_at(at) == _epoch(7, 23, 59, 59)
    assert core._w62_at(datetime(2026, 12, 8, 0, 0, 0, tzinfo=CN)) == _epoch(8, 0)
    assert core._w62_at(None) is None


def test_build_writes_the_group_stamp_only_next_to_a_group():
    """calllog.build: sink 里有 w62 又有正整数的 w62_at 才写 meta.w62_at(一个整数, 过 _clean); 没有 w62、或者 w62_at 不是
    正整数的都不写。"""
    base = {"tool": "comments_for", "channel": "rest", "user_id": None, "args": {}, "elapsed_ms": 9, "result": {},
            "outcome": "ok"}
    stamp = _epoch(8, 0, 0, 1)
    meta = calllog.build({**base, "sink": {"w62": {"g": "withhold"}, "w62_at": stamp}})["meta"]
    assert meta["w62_at"] == stamp and meta["w62"] == {"g": "withhold"} and calllog._clean(meta) == meta
    assert "w62_at" not in calllog.build({**base, "sink": {"w62_at": stamp}})["meta"], "没有组就没有那一刻"
    for bad in (None, str(stamp), True, 0, -5, 2e12):
        assert "w62_at" not in calllog.build({**base, "sink": {"w62": {"g": "give"}, "w62_at": bad}})["meta"], bad


def _comments_for_row(monkeypatch, fixed_bj: datetime, started_bj: datetime, created_at: str, post8: str) -> dict:
    """真的 _reader_numbers_step(读者数是 ok 的那一份)在 ``fixed_bj`` 那一刻定组; 调用是 ``started_bj`` 开始的(calllog 按交过来
    那一刻减耗时倒推); 0 点之后才写进库(``created_at``)。回 calllog.build 真写出来的那一行。"""
    from deskcore import core, readernums
    nums = {"reader": {"n": 40, "len": 9, "emoji": 3, "ask": 2}}
    monkeypatch.setattr(readernums, "numbers", lambda client, project: ("ok", nums))
    monkeypatch.setattr(core, "_utcnow", lambda: fixed_bj.astimezone(timezone.utc))
    sink: dict = {"source": "tv", "post8": post8}
    out = {"next_step": "照常写。", "resolved": True}
    calllog.collecting(sink, core._reader_numbers_step, None, {"id": "fxproj-cf"}, out)
    handed = fixed_bj.timestamp() + 0.25                                  # 回包定下来就交(0.25 秒: 浮点里是准的)
    monkeypatch.setattr(calllog, "_wall", lambda: handed)
    called_at = calllog._called_at(int(round((handed - started_bj.timestamp()) * 1000)))
    assert called_at == int(started_bj.timestamp())
    assert sink["w62_at"] == int(fixed_bj.timestamp() // 1)
    return _logged("comments_for", sink, out, called_at=called_at, created_at=created_at)


def test_comments_for_counts_on_the_day_its_group_was_fixed(monkeypatch):
    """复审 on aw#187: 12-07(单号)23:59:58 开始、读者数那一步在 12-08(双号)00:00:01 才跑的 comments_for 记 withhold / withheld,
    按组定下来那一刻归 12-08 —— 12-07 那一行没有「没给」, 给的那天也不多一个双号的凭据。反过来那种(12-08 23:59:58 开始、
    12-09 00:00:01 定组, give / given)归 12-09, 不把「给了」放进双号那天那一行。对照: 同样的行去掉 w62_at, 按调用开始那一刻
    归, 就是原来那个错。窗口末尾也按它: 窗口到 12-08 时, 12-09 才定组的那一次不收。"""
    from deskcore import core
    monkeypatch.delenv(core.W62_HOLDOUT_ENV, raising=False)
    a = _comments_for_row(monkeypatch, datetime(2026, 12, 8, 0, 0, 1, tzinfo=CN),
                          datetime(2026, 12, 7, 23, 59, 58, tzinfo=CN), _bj(8, 0, 1), "fxpost71")
    b = _comments_for_row(monkeypatch, datetime(2026, 12, 9, 0, 0, 1, tzinfo=CN),
                          datetime(2026, 12, 8, 23, 59, 58, tzinfo=CN), _bj(9, 0, 1), "fxpost72")
    assert a["meta"]["w62"]["g"] == "withhold" and a["meta"]["w62"]["rs"] == "withheld"
    assert b["meta"]["w62"]["g"] == "give" and b["meta"]["w62"]["rs"] == "given"
    calls, truncated = store.report_tool_calls(FakeClient(rows={"batch_metrics": [a, b]}), _bj(7, 0), _bj(10, 0),
                                               er.W62_TOOLS)
    assert truncated is False
    assert [c["at"] for c in calls] == ["2026-12-07T16:00:01+00:00", "2026-12-08T16:00:01+00:00"]
    rep = er.w62([], {}, {}, calls, "2026-12-07", "2026-12-09")
    d7, d8, d9 = (_day(rep, f"2026-12-0{d}") for d in (7, 8, 9))
    assert d7["comments_for"]["withheld"] == 0 and d7["g_seen"]["withhold"] == 0 and d7["group"] == "none"
    assert d8["comments_for"]["withheld"] == 1 and d8["comments_for"]["given"] == 0 and d8["group"] == "withhold"
    assert d9["comments_for"]["given"] == 1 and d9["group"] == "give"
    assert rep["totals"]["leaks"]["comments"] == 0

    old = [{**r, "meta": {k: v for k, v in r["meta"].items() if k != "w62_at"}} for r in (a, b)]
    calls, _ = store.report_tool_calls(FakeClient(rows={"batch_metrics": old}), _bj(7, 0), _bj(10, 0), er.W62_TOOLS)
    assert [c["at"] for c in calls] == ["2026-12-07T15:59:58+00:00", "2026-12-08T15:59:58+00:00"]
    rep = er.w62([], {}, {}, calls, "2026-12-07", "2026-12-09")
    assert _day(rep, "2026-12-07")["comments_for"]["withheld"] == 1, "按调用开始那一刻: 原来那个错"
    assert _day(rep, "2026-12-08")["comments_for"]["given"] == 1

    sb = FakeClient(rows={"batch_metrics": [a, b]})
    calls, _ = store.report_tool_calls(sb, _bj(7, 0), _bj(9, 0), er.W62_TOOLS)
    assert [c["at"] for c in calls] == ["2026-12-07T16:00:01+00:00"], "12-09 才定组的那一次不在到 12-08 的窗口里"


def test_score_comments_stamps_the_moment_it_fixed_its_group(monkeypatch):
    """score_comments 记组(调用开头那一步, _note_comment_counts)的同时记下那一刻; 组和那几个数和原来一样。"""
    from deskcore import core
    monkeypatch.delenv(core.W62_HOLDOUT_ENV, raising=False)
    at = datetime(2026, 12, 7, 23, 59, 59, 700000, tzinfo=CN)
    monkeypatch.setattr(core, "_utcnow", lambda: at.astimezone(timezone.utc))
    sink: dict = {}
    calllog.collecting(sink, core._note_comment_counts, [{"text": "示例评论一句", "slot": "s1"}], [])
    assert sink["w62"]["g"] == "give" and sink["w62"]["n"] == 1
    assert sink["w62_at"] == _epoch(7, 23, 59, 59)
