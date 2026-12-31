"""运营定的精品贴指标 → 写作台自动排(2026-12-31, TV D-311, deskcore/opsgoals.py, ``POST /ops/goals``, docs/deskcore.md §3.72)。

钉住:
  · 路由: 钥匙同 ``/ops/context``(没设 404、不对 401, 写手钥匙不行), 只认 POST; 有一条不对整份不收、手上那一份不动; 库读不了
    503、手上那一份也不动; 空的一份 = 全撤, 不读库; 日志只有个数;
  · 发牌: 没有指标的项目一个字不变、不多读库; 有指标、写手没说写哪种贴时排几张(最多三分之一, 不到 3 张不排, 不超过还差的);
    写手说了照写手的, 只在末尾提一句; 说了不要精品贴的一句都不提;
  · 写够没有: 发出去的和写作台写成的取大的; 同一个代号的几个项目合着算; 发了还没写的先占着两天; 数不成就不排;
  · 过了截止日、面板一天没再交: 当没有指标;
  · 打开项目那句话多一句, 不读库。
全是现编的项目和代号。
"""
from __future__ import annotations

import copy
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from deskcore import core, drawpolicy as dp, opsgoals as og, project_now, store
from tests import draw_v2_golden as G
from tests.fakes import FakeClient
from tests.test_draw_layers import ME, PID, _ledger_ly, _run

SIB, CODE = "p-demo-goal-sibling", "DEMOGOAL"


@pytest.fixture(autouse=True)
def _clean():
    og.reset()
    yield
    og.reset()


def _iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


def _day(days: int) -> str:
    return (og._today() + timedelta(days=days)).isoformat()


def _card(i, *, pid=PID, ly="J", ago=5.0, used=True, wrote=None):
    return {"id": f"row-{pid}-{i}", "project_id": pid, "angle_key": f"k-{pid}-{i}", "drawn_by": ME, "drawn_at": _iso(ago),
            "consumed_at": _iso(ago if wrote is None else wrote) if used else None, "consumed_version_id": f"v-{pid}-{i}" if used else None,
            "dims": {"_draw": {"v": 2, **({"ly": ly} if ly else {})}}}


def _goal(**over) -> dict:
    return {"code": CODE, "layer": "精品贴", "target": 10, "done": 0, "since": _day(-20), "due": _day(20), **over}


def _set(sb=None, ids=(PID,), **over) -> None:
    og.save(sb or FakeClient({"angle_ledger": []}), og.parse({"goals": [_goal(**over)]}), {CODE: set(ids)})


def _premium(out) -> int:
    return sum(1 for a in out["angles"] if a.get("layer") == "精品贴")


# ── 发牌 ─────────────────────────────────────────────────────────────

def test_without_a_goal_nothing_changes_and_nothing_extra_is_read(monkeypatch):
    before, w0 = _run(monkeypatch, n=6)
    _set(ids=("p-demo-somebody-else",))
    monkeypatch.setattr(store, "layer_cards_since", lambda *a, **k: pytest.fail("没有指标的项目不该多读库"))
    after, w1 = _run(monkeypatch, n=6)
    assert after == before and _ledger_ly(w1) == _ledger_ly(w0) == [None] * 6


@pytest.mark.parametrize("n,target,want,tail", [
    (10, 10, 3, "；3篇是精品贴，去掉产品那句帖子还成立才算；运营定了10篇精品贴，算上这批还差7篇。"),
    (5, 10, 1, "；1篇是精品贴，去掉产品那句帖子还成立才算；运营定了10篇精品贴，算上这批还差9篇。"),
    (10, 2, 2, "；2篇是精品贴，去掉产品那句帖子还成立才算；运营定的2篇精品贴，算上这批就够了。"),
    (2, 10, 0, "；运营定了10篇精品贴，还差10篇，这批没排，要写就说写几篇精品贴。"),
])
def test_an_unmet_goal_marks_at_most_a_third(monkeypatch, n, target, want, tail):
    _set(target=target)
    out, w = _run(monkeypatch, n=n)
    assert out["delivered"] == n and _premium(out) == want
    assert sorted(x for x in _ledger_ly(w) if x) == ["J"] * want
    assert out["batch_note"].endswith(tail)


@pytest.mark.parametrize("kw", [{"layer": "流量贴"}, {"layer": {"产品贴": 2}}, {"pin": {"方向": "流量贴"}}])
def test_the_writer_decides_and_is_only_told(monkeypatch, kw):
    plain, _ = _run(monkeypatch, n=6, **kw)
    _set()
    out, _ = _run(monkeypatch, n=6, **kw)
    assert out["angles"] == plain["angles"] and _premium(out) == 0
    assert out["batch_note"] == plain["batch_note"][:-1] + "；运营定了10篇精品贴，还差10篇，这批没排，要写就说写几篇精品贴。"


def test_the_writer_can_say_no_premium_posts(monkeypatch):
    plain, _ = _run(monkeypatch, n=6)
    _set()
    out, _ = _run(monkeypatch, n=6, layer={"精品贴": 0})
    assert out == plain
    out, _ = _run(monkeypatch, n=6, layer={"精品贴": 0, "流量贴": 2})
    assert "运营定了" not in out["batch_note"], "说了不要就不催, 别的贴型说没说都一样"


def test_saying_no_premium_posts_covers_a_repeated_premium_card_too(monkeypatch):
    rows = G.ledger_rows()
    rows[1]["dims"]["_draw"]["ly"] = "J"
    _set()
    for kw in ({"layer": {"精品贴": 0}}, {"layer": {"精品": 0, "产品贴": 1}}):
        out, w = _run(monkeypatch, n=6, ledger=copy.deepcopy(rows), repeat_of=[rows[1]["angle_key"]], **kw)
        assert out["delivered"] == 6 and _premium(out) == 0 and "J" not in _ledger_ly(w)[len(rows):]
    out, _ = _run(monkeypatch, n=6, ledger=copy.deepcopy(rows), repeat_of=[rows[1]["angle_key"]], layer={"产品贴": 1})
    assert _premium(out) == 1, "没说不要的, 照旧跟着原来那张卡"
    assert dp.refused_layers({"精品贴": 0, "精品": 2}) == set() == dp.refused_layers("精品贴")


def test_the_writer_asking_for_premium_posts_counts_toward_the_goal(monkeypatch):
    _set()
    out, _ = _run(monkeypatch, n=6, layer="精品贴")
    assert _premium(out) == 6 and out["batch_note"].endswith("都是精品贴，去掉产品那句帖子还成立才算；运营定了10篇精品贴，算上这批还差4篇。")


def test_the_v1_switch_marks_them_too(monkeypatch):
    _set()
    monkeypatch.setattr(core, "draw_policy", lambda: "v1")
    out, w = _run(monkeypatch, n=6)
    assert _premium(out) == 2 and _ledger_ly(w).count("J") == 2


# ── 写够没有 ───────────────────────────────────────────────────────────

def _left(rows, pid=PID, **over) -> int:
    sb = FakeClient({"angle_ledger": rows})
    _set(sb, ids=(PID, SIB), **over)
    assert og.cached(pid) == og.current(sb, pid)
    return og.cached(pid)["left"]


def test_left_takes_the_larger_of_published_and_written_here():
    rows = [_card(1), _card(2), _card(3, pid=SIB)]                          # 同一个代号的两个写作台项目合着算
    assert _left(rows, done=1) == 7 == _left(rows, pid=SIB, done=1)
    assert _left(rows, done=8) == 2 and _left(rows, done=None) == 7 and _left(rows, done=30) == 0


def test_two_codes_on_one_project_are_one_goal_whatever_the_order():
    a, b = _goal(code="AONE", target=1, done=1), _goal(code="BTEN", target=10, done=None, since=_day(-5), due=_day(40))
    third = "p-demo-goal-third"
    for goals in ([a, b], [b, a]):
        assert og.save(FakeClient({"angle_ledger": [_card(1, ago=9), _card(2, pid=SIB)]}), og.parse({"goals": goals}),
                       {"AONE": {PID}, "BTEN": {PID, SIB}}) == {"goals": 2, "matched": 2}
        assert og.cached(PID) == og.cached(SIB) == {"target": 11, "left": 9}, "只留先来的那条, 10 篇就没人写了"
    og.save(FakeClient({"angle_ledger": []}), og.parse({"goals": [a, b, _goal(code="CTWO", target=2, since=None, due=None)]}),
            {"AONE": {PID}, "BTEN": {SIB}, "CTWO": {PID, SIB, third}})
    assert og.cached(third) == og.cached(PID) == {"target": 13, "left": 12}, "第三条把前两条连到一起"


def test_what_counts_as_written_here():
    assert _left([_card(1, ly="P"), _card(2, ly=None), _card(3, pid="p-demo-other")]) == 10
    assert _left([_card(1, ago=25)]) == 10, "这一期开始之前写的不算"
    assert _left([_card(1, ago=25, wrote=1)]) == 9, "上一期抽的、这一期才写: 按哪天写成的算"
    assert _left([_card(1, ago=25)], since=None) == 9, "没设执行期: 数近 60 天"
    assert _left([_card(1, ago=1, used=False)]) == 9, "刚发出去、还没写的先占着"
    assert _left([_card(1, ago=3, used=False)]) == 10, "两天没写就不占了"


def test_cards_just_drawn_are_taken_off_even_when_more_is_published():
    held = [_card(i, ago=0.01, used=False) for i in range(1)]
    assert _left(held, done=9) == 0, "差的最后一篇已经发出去写了, 不再排"
    assert _left([_card(5), *held], done=4) == 5 and _left([_card(5), _card(6), *held], done=1) == 7


def test_a_batch_drawn_right_after_another_sees_it(monkeypatch):
    _set(target=2)
    first, _ = _run(monkeypatch, n=6)
    assert _premium(first) == 2
    held = [_card(i, ago=0.01, used=False) for i in range(2)]
    second, w = _run(monkeypatch, n=6, ledger=held)
    assert _premium(second) == 0 and "精品贴" not in second["batch_note"]


def test_a_repeated_premium_card_is_counted_once(monkeypatch):
    """点名重写的那张本来就是精品贴: 差几篇要在插它那一行之前数, 不然它先算进「写成的」, 排贴型和写末尾那句时又抵一次。"""
    rows = G.ledger_rows()
    old = rows[1]
    old["dims"]["_draw"]["ly"], old["drawn_at"] = "J", _iso(5)
    _set(FakeClient({"angle_ledger": [dict(old)]}), target=4)
    out, w = _run(monkeypatch, n=7, ledger=rows, repeat_of=[old["angle_key"]])
    assert _premium(out) == 2 and out["batch_note"].endswith("运营定了4篇精品贴，算上这批还差1篇。")
    for r in w.client.rows["angle_ledger"]:
        r["drawn_at"] = r.get("drawn_at") or _iso(0)
    assert og.current(w.client, PID) == {"target": 4, "left": 1}, "发完再数一次, 和刚才那句说的一样"


def test_the_count_does_not_stop_at_two_thousand():
    assert _left([_card(i) for i in range(2100)], target=2100) == 0


def test_two_writers_at_the_same_moment_do_not_both_take_the_last_one(monkeypatch):
    _set(target=1)
    _run(monkeypatch, n=1)                                                  # 只为把 _run 里那几样替身装上
    w, real = G._World([]), store.reserve_angles

    def slow(*a, **k):
        time.sleep(0.1)                                                     # 不排队的话, 这时另一批已经数过「还差 1 篇」了
        got = real(*a, **k)
        for r in w.client.rows["angle_ledger"]:
            r["drawn_at"] = _iso(0)
        return got

    monkeypatch.setattr(store, "reserve_angles", slow)
    with ThreadPoolExecutor(2) as pool:
        outs = [f.result() for f in [pool.submit(core.draw_angles, w.client, PID, 3, user_id=ME, seed=s) for s in (1, 2)]]
    assert sorted(_premium(o) for o in outs) == [0, 1] and [o["delivered"] for o in outs] == [3, 3]


def test_a_stuck_batch_does_not_hold_the_next_one_for_long(monkeypatch):
    _set()
    monkeypatch.setattr(og, "TURN_SEC", 0.01)
    with og.turn(PID):
        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(lambda: _premium(_run(monkeypatch, n=6)[0])).result(timeout=20) == 2
    assert og._turns[CODE].acquire(blocking=False), "用完放开"
    og._turns[CODE].release()


def test_when_the_count_fails_the_last_count_is_used_and_without_one_nothing_is_marked(monkeypatch):
    class Down(FakeClient):
        def _execute(self, q):
            raise RuntimeError("示例异常原文")

    _set(FakeClient({"angle_ledger": [_card(1)]}))
    assert og.current(Down({}), PID) == {"target": 10, "left": 9}
    _set(Down({}), target=12)
    assert og.cached(PID) == og.current(Down({}), PID) == {"target": 12, "left": 11}, "面板又交了一次、台账正好读不了"
    _set(Down({}), since=_day(-3))
    assert og.cached(PID) is None and og.current(Down({}), PID) is None, "换了起算日, 上次数的不能用"
    monkeypatch.setattr(store, "layer_cards_since", lambda *a, **k: None)
    out, _ = _run(monkeypatch, n=6)
    assert _premium(out) == 0 and "精品贴" not in out["batch_note"]


def test_a_failed_count_logs_no_project_and_no_raw_error(caplog):
    class Down(FakeClient):
        def _execute(self, q):
            raise RuntimeError("示例异常原文")

    with caplog.at_level(logging.DEBUG):
        assert store.layer_cards_since(Down({}), [PID], "J", _iso(9), _iso(2)) is None
    assert "RuntimeError" in caplog.text and "示例异常原文" not in caplog.text and PID not in caplog.text


def test_a_goal_past_its_due_day_or_not_refreshed_for_a_day_is_gone(monkeypatch):
    _set(due=_day(0))
    assert og.cached(PID)
    _set(due=_day(-1))
    assert og.cached(PID) is None
    _set(due=None)
    assert og.cached(PID)
    now = og._clock()
    monkeypatch.setattr(og, "_clock", lambda: now + og.TTL_SEC + 5)
    assert og.cached(PID) is None


# ── 打开项目那句话 ─────────────────────────────────────────────────────────

def test_the_opening_message_gets_one_more_sentence():
    prof = {"stage": "none"}
    plain = project_now.build(prof, None, name="示例项目")["message"]
    assert project_now.build(prof, None, name="示例项目", goal={"target": 10, "left": 0})["message"] == plain
    got = project_now.build(prof, None, name="示例项目", goal={"target": 10, "left": 7})["message"]
    assert got == plain + "运营给这个项目定了10篇精品贴，还差7篇，不说写哪种贴的话，每批会自动带上几篇。"


# ── 路由 ─────────────────────────────────────────────────────────────

TOKEN, WRITER = "demo-goals-token-" + "x" * 30, "k-demo-goals-writer"
OPS = {"Authorization": "Bearer " + TOKEN}


@pytest.fixture()
def http(monkeypatch):
    testclient = pytest.importorskip("fastapi.testclient")
    pytest.importorskip("mcp")
    import deskcore.app as A
    from deskcore import opsdoc
    sb = FakeClient({"angle_ledger": [_card(1)], "tv_project_map": [
        {"tv_project_id": "demogoal_phase1", "project_id": PID, "ingest_target": True, "note": None},
        {"tv_project_id": "DEMOGOAL_phase2", "project_id": SIB, "ingest_target": True, "note": None}]})
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps({WRITER: {"user_id": "22222222-2222-2222-2222-222222222222", "name": "示例写手"}}))
    monkeypatch.setenv(opsdoc.OPS_TOKEN_ENV, TOKEN)
    monkeypatch.setattr(A, "_view_client", lambda: sb)
    tc = testclient.TestClient(A.app, raise_server_exceptions=False)
    return SimpleNamespace(sb=sb, tc=tc, post=lambda goals: tc.post("/ops/goals", headers=OPS, json={"goals": goals}))


def test_the_route_replaces_the_whole_set(http, caplog):
    with caplog.at_level(logging.INFO, logger="deskcore.opsgoals"):
        r = http.post([_goal(), _goal(code="NOBODY")])
    assert r.status_code == 200 and r.json() == {"goals": 2, "matched": 1}
    assert og.cached(PID) == og.cached(SIB) == {"target": 10, "left": 9}
    assert [x.getMessage() for x in caplog.records] == ["ops goals goals=2 matched=1"]
    http.sb.calls.clear()
    assert http.post([]).json() == {"goals": 0, "matched": 0}
    assert og.cached(PID) is None and http.sb.calls == []


def test_the_route_needs_the_ops_token(http, monkeypatch):
    from deskcore import opsdoc
    for headers in ({}, {"Authorization": "Bearer wrong-" + "z" * 40}, {"X-Deskcore-Key": WRITER}):
        assert http.tc.post("/ops/goals", headers=headers, json={"goals": []}).status_code == 401
    assert "reason" in http.tc.get("/ops/goals", headers=OPS).json(), "别的动词要过写手钥匙那一层"
    monkeypatch.delenv(opsdoc.OPS_TOKEN_ENV)
    assert http.post([]).status_code == 404


@pytest.mark.parametrize("bad", [
    {"code": "demo"}, {"code": None}, {"layer": "产品贴"}, {"layer": "随便"}, {"target": 0}, {"target": "10"}, {"target": True},
    {"target": 1.5}, {"done": -1}, {"since": "2026-13-01"}, {"due": "明天"}, {"due": 20261231}])
def test_one_bad_goal_refuses_the_whole_set_and_keeps_the_old_one(http, bad):
    assert http.post([_goal()]).status_code == 200
    r = http.post([_goal(code="OTHER"), _goal(**bad)])
    assert r.status_code == 400 and r.json()["error"] == "bad_request"
    assert og.cached(PID) == {"target": 10, "left": 9}


def test_other_bad_bodies(http):
    for body in ([], {"goals": {}}, {"goals": [1]}, {"goals": [_goal(), _goal()]}, {"goals": [_goal(code=f"D{i}") for i in range(101)]}):
        assert http.tc.post("/ops/goals", headers=OPS, json=body).status_code == 400
    assert http.tc.post("/ops/goals", headers=OPS, content=b"{nope").status_code == 400
    assert http.tc.post("/ops/goals", headers=OPS, content=b"x" * (og.BODY_MAX_BYTES + 1)).status_code == 413


def test_a_database_failure_is_a_503_and_keeps_the_old_set(http, monkeypatch, caplog):
    assert http.post([_goal()]).status_code == 200
    monkeypatch.setattr(store, "tv_project_map", lambda sb: (_ for _ in ()).throw(RuntimeError("示例异常原文")))
    r = http.post([_goal(target=99)])
    assert r.status_code == 503 and "示例异常原文" not in r.text + caplog.text
    assert og.cached(PID) == {"target": 10, "left": 9}
