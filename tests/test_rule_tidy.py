"""AI 整理规则(2026-12-28, docs/deskcore.md §3.69; deskcore/tidy.py): 重复的、打架的、一直带不上的, 问正在写的这位写手。

钉住:
  1. 只挑, 不改库; 只挑这位写手自己改得了的, 全是别人的、管理员的不挑; 一次最多三处, 一条规则只出现一次;
  2. 像不像看向量, 没有向量的不比; 最像的在前; 看过说要留着的不再挑, 改过字的重新算;
  3. 每位写手、每个项目隔两周一次, 写内容和写评论各算各的; 没挑出来的也记日子; 全队共用一个身份的没有;
  4. 随 open_project / comments_for 带, 和「有改稿等着学」一次只来一件; 出错不影响写稿, 日志里没有规则原文;
  5. 说法: 交付之后再问, 用户点头才改, 不找负责人。
所有文本都是合成的。
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

import pytest

from deskcore import core, sharing, store, styleprefs as sp, tidy, tools
from tests.test_my_writing import db                                                                                 # noqa: F401
from tests.test_rules_page_edit import KEY_B, PROJ, R_A, R_G_TEAM, TEAM, WRITER_A, WRITER_B, _fp, _rid, _rule, env    # noqa: F401
from tests.test_writer_facing_text import FORBIDDEN

NOW = datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc)
OLD = (NOW - timedelta(days=61)).isoformat()


def _at(cos: float) -> list[float]:
    """和 [1, 0] 的余弦正好是 ``cos`` 的一个向量。"""
    return [cos, math.sqrt(max(0.0, 1 - cos * cos))]


def _r(i: int, text: str, vec=None, **kw) -> dict:
    return _rule(_rid(i), text, embedding=vec, **{"created_at": NOW.isoformat(), **kw})


def _find(rows, left_out=(), *, uid=WRITER_B, kept=()):
    return tidy.find(rows, list(left_out), can=lambda r: sharing.can_manage(r, uid, TEAM, False), kept=kept, now=NOW)


def _pairs(items) -> list[tuple]:
    return [(x["kind"], *(r["content"] for r in x["rules"])) for x in items]


# ── 1、2 · 挑哪几处 ──────────────────────────────────────────────────────────

def test_near_duplicates_come_closest_first_and_never_without_vectors():
    rows = [_r(1, "甲", [1.0, 0.0]), _r(2, "甲的近亲", _at(0.90)), _r(3, "甲的双胞胎", _at(0.99)), _r(4, "没有向量"), _r(5, "没有向量"),
            _r(6, "别的事", [0.0, 1.0])]
    items = _find(rows)
    assert _pairs(items) == [(tidy.ALIKE_KIND, "甲", "甲的双胞胎")], "一条规则只出现一次"
    assert items[0]["rules"][0] == {"memory_id": _rid(1), "content": "甲", "must": False, "can_change": True}
    assert not _find([rows[0], _r(7, "差一点", _at(0.87))])
    assert not _find([rows[0], _r(8, "坏向量", [float("nan"), 1.0]), _r(9, "维度不同", [1.0, 0.0, 0.0])])


def test_the_same_words_for_two_directions_are_not_duplicates():
    a, b = _r(1, "结尾收住", [1.0, 0.0], applicability="产品向"), _r(2, "结尾收住", [1.0, 0.0], applicability="流量向")
    assert not _find([a, b]), "各管一边, 收掉一条那边就没有了"
    assert _find([a, {**b, "applicability": "产品向"}])


def test_at_most_three_places_at_a_time():
    rows = [_r(10 * i + j, f"第 {i} 对 {j}", [1.0 if k == i else 0.0 for k in range(6)]) for i in range(6) for j in range(2)]
    assert len(_find(rows)) == tidy.ITEMS_MAX == 3


def test_only_places_this_writer_can_do_something_about():
    v = [1.0, 0.0]
    hard, shared_by_a = _r(1, "团队硬约束", v, severity="hard"), _r(2, "写手甲分享的", v, user_id=WRITER_A)
    assert not _find([hard, shared_by_a]), "两条都不归这位写手: 不挑"
    mine = _r(3, "自己的一条", v, layer="personal", user_id=WRITER_B)
    (item,) = _find([hard, mine])
    assert [(r["must"], r["can_change"]) for r in item["rules"]] == [(True, False), (False, True)], "只有自己那条能动"


def test_contradicting_limits_are_a_clash():
    def cap(i, lo, hi, **kw):
        return _r(i, f"正文 {lo} 到 {hi} 字", rule_kind="max_len", rule_payload={"min": lo, "max": hi, "where": "body"}, **kw)
    items = _find([cap(1, 100, 200), cap(2, 400, 600)])
    assert [x["kind"] for x in items] == [tidy.CLASH_KIND] and len(items[0]["rules"]) == 2


def test_only_old_rules_that_still_do_not_fit_are_called_stale():
    old, new = _r(1, "两个月前记的", created_at=OLD), _r(2, "刚记的")
    assert _pairs(_find([old, new], [old, new])) == [(tidy.STALE_KIND, "两个月前记的")]
    assert not _find([old, new]), "带得上的不管记了多久都不挑"


def test_what_the_writer_kept_is_not_asked_again_until_its_words_change():
    a, b = _r(1, "甲", [1.0, 0.0]), _r(2, "甲的双胞胎", _at(0.99))
    assert _find([a, b], kept={tidy.mark(a): ""}) and not _find([a, b], kept={tidy.mark(a): "", tidy.mark(b): ""})
    kept = {tidy.mark(a): "", tidy.mark(b): ""}
    assert _find([a, {**b, "content": "改过的字"}], kept=kept)


# ── 3 · 隔多久一次 ───────────────────────────────────────────────────────────

@pytest.fixture()
def twins(db, monkeypatch):                                                                                          # noqa: F811
    """库里放两条一样的(写手乙自己的), 时钟钉住。"""
    for r in db.rows["memories"]:
        r["embedding"] = None                                                 # 假库里那几条的向量都一样, 不算
    db.rows["memories"] += [_r(61, "结尾停在事情上", [1.0, 0.0], layer="personal", user_id=WRITER_B),
                            _r(62, "结尾停在事情上，不升华", _at(0.97), layer="personal", user_id=WRITER_B),
                            _r(63, "评论里不发表情", [1.0, 0.0], layer="personal", user_id=WRITER_B),
                            _r(64, "评论里别发表情", _at(0.97), layer="personal", user_id=WRITER_B)]
    db.now = NOW
    monkeypatch.setattr(core, "_utcnow", lambda: db.now)
    return db


def _tidy(db, uid=WRITER_B, **kw):                                                                                   # noqa: F811
    return core.rule_tidy(db, PROJ, user_id=uid, team_id=TEAM, **kw)


def test_once_every_two_weeks_and_posts_and_comments_apart(twins):
    rules = [r for r in twins.rows["memories"] if r.get("memory_type") == "rule"]
    before = [dict(r) for r in rules]
    got = _tidy(twins)
    assert _pairs(got["items"]) == [(tidy.ALIKE_KIND, "结尾停在事情上", "结尾停在事情上，不升华")], "只管评论的不在写内容这边问"
    assert _tidy(twins) is None
    assert _pairs(_tidy(twins, comments=True)["items"]) == [(tidy.ALIKE_KIND, "评论里不发表情", "评论里别发表情")]
    twins.now = NOW + timedelta(days=tidy.EVERY_DAYS - 1)
    assert _tidy(twins) is None
    twins.now = NOW + timedelta(days=tidy.EVERY_DAYS)
    assert _tidy(twins)["items"]
    assert [r for r in twins.rows["memories"] if r.get("memory_type") == "rule"] == before and not twins.rows["rule_edits"], "只挑不改"


def test_the_day_is_noted_even_when_nothing_was_found(twins, monkeypatch):
    assert _tidy(twins, uid=WRITER_A) is None
    monkeypatch.setattr(store, "shared_memories", lambda *a, **k: pytest.fail("两周内不该再读一遍规则"))
    assert _tidy(twins, uid=WRITER_A) is None


def test_keep_in_chat_means_it_is_not_asked_again(twins):
    for i in (61, 62):
        got = core.set_rule_state(twins, _rid(i), "keep", user_id=WRITER_B, team_id=TEAM, team_rule_admin=False, by_name="乙", by_key=_fp(KEY_B))
        assert got == {"memory_id": _rid(i), "action": "keep", "project_id": PROJ}
    assert _tidy(twins) is None and len(sp.load(twins, PROJ, WRITER_B)[0]["kept"]) == 2
    with pytest.raises(ValueError, match="不在这个项目"):                    # 别人私有的: 有没有都不说
        core.set_rule_state(twins, R_A, "keep", user_id=WRITER_B, team_id=TEAM, team_rule_admin=False)
    with pytest.raises(ValueError, match="project_id"):
        core.set_rule_state(twins, R_G_TEAM, "keep", user_id=WRITER_B, team_id=TEAM, team_rule_admin=False)


def test_a_team_sharing_one_identity_is_never_asked(twins, monkeypatch):
    monkeypatch.setattr(sp, "load", lambda *a: pytest.fail("不该多读这一次"))
    assert _tidy(twins, uid=TEAM) is None


# ── 4 · 随哪一步带 ───────────────────────────────────────────────────────────

def _open(db, monkeypatch, uid=WRITER_B):                                                                            # noqa: F811
    monkeypatch.setattr(core, "sb", lambda: db)
    return tools.open_project(PROJ, _user_id=uid, _team_id=TEAM)


def test_open_project_carries_it_once_and_after_the_learning(twins, monkeypatch):
    monkeypatch.setattr(core, "style_learning", lambda *a, **k: {"waiting": 3, "task": "学"})
    out = _open(twins, monkeypatch)
    assert out["style_learning"]["waiting"] == 3 and "rule_tidy" not in out, "一次只给一件"
    monkeypatch.setattr(core, "style_learning", lambda *a, **k: None)
    out = _open(twins, monkeypatch)
    assert out["rule_tidy"]["items"] and out["rule_tidy"]["task"] == tidy.TASK and "style_learning" not in out
    assert "rule_tidy" not in _open(twins, monkeypatch)


def test_a_failure_here_never_costs_the_brief(twins, monkeypatch, caplog):
    monkeypatch.setattr(core, "style_learning", lambda *a, **k: None)
    monkeypatch.setattr(tidy, "find", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("结尾停在事情上")))
    out = _open(twins, monkeypatch)
    assert out["project_id"] == PROJ and "rule_tidy" not in out
    assert "rule tidy skipped (RuntimeError" in caplog.text and "结尾停在事情上" not in caplog.text


def test_comments_for_carries_its_own(twins, monkeypatch):
    monkeypatch.setattr(core, "sb", lambda: twins)
    reply = {"resolved": True, "project_id": PROJ, "comment_rules": ["评论里不发表情"]}
    monkeypatch.setattr(core, "comments_for", lambda *a, **k: dict(reply))
    ask = lambda: tools.comments_for(project_id=PROJ, _user_id=WRITER_B, _team_id=TEAM)                      # noqa: E731
    assert _pairs(ask()["rule_tidy"]["items"]) == [(tidy.ALIKE_KIND, "评论里不发表情", "评论里别发表情")]
    assert "rule_tidy" not in ask()
    reply.update(resolved=False)
    twins.now = NOW + timedelta(days=30)
    assert "rule_tidy" not in ask(), "没认出是哪个项目时不问"


# ── 5 · 说法 ─────────────────────────────────────────────────────────────────

def test_the_model_is_told_to_ask_the_writer_after_delivery():
    for must in ("交付之后", "用户点了头才改", "先看原文判断", "retire", "keep", "project_id", "不用找负责人", "不追问"):
        assert must in tidy.TASK, must
    assert not [w for w in FORBIDDEN if w in tidy.TASK]
    assert "rule_tidy" in tools.open_project.__doc__ and "rule_tidy" in tools.comments_for.__doc__
    assert '"keep"' in tools.set_rule_state.__doc__
