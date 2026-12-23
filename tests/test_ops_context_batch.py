"""``GET /ops/context?codes=A,B,C``: 面板一次问几个代号的背景卡(2026-12-22, deskcore/app.py, docs/deskcore.md §3.55)。

面板打开时原来一个项目一个项目地问。钉住(两仓约定, linkcheck 照这个形状读):
  · 每一项的状态码和回包与单个问这个代号**逐字一样**(字节都一样); 问了几个就有几项; 单个问照旧;
  · 一个读挂了只有它自己那一项是 503, 回包也和单个问挂了时一样; 几个代号共用的那两次读挂了一次, 不连累后面的;
  · 门禁先走(没开 404、钥匙不对 401), 再看 codes: 不合规矩、超过 40 个、和 code 一起给 → 400;
  · 一次整批任何时候只占 _OPS_LIMITER 的一个额度, 读完一个就让一次; 太久了整个回 503, 不在面板走了以后接着占着。
"""
from __future__ import annotations

import threading

import anyio
import pytest

from deskcore import core, opsdoc
from tests.test_ops_context import NAMEMARK, NOW, OPS, P1, P2, P_OTHER, TOKEN, _client, _ctx
from tests.test_ops_context import http  # noqa: F401 — 夹具
from tests.test_project_context_card import card

BAD = {"error": "unavailable", "message": opsdoc.UNAVAILABLE_MSG}


@pytest.fixture()
def desk(http, monkeypatch):  # noqa: F811
    """test_ops_context 的那几个项目(DEMO 两个、DEMO2 一个), 各种状态的卡都有; 「近 30 天」照固定的那一刻算。"""
    tc, state = http
    state["client"] = _client([_ctx(P1, 1, "ready", card()), _ctx(P1, 2, "failed", error_class="timeout"),
                               _ctx(P2, 1, "building"), _ctx(P_OTHER, 1, "failed", error_class="budget")])
    real = getattr(opsdoc, "CommonReads", None)
    monkeypatch.setattr(opsdoc, "CommonReads", lambda now=None: real(NOW), raising=False)
    return tc, state


def _batch(tc, codes, **kw):
    return tc.get("/ops/context", params={"codes": codes}, headers=kw.get("headers", OPS))


@pytest.mark.parametrize("on", ["0", "1"])
def test_every_item_is_byte_for_byte_what_asking_for_one_code_gives(desk, monkeypatch, on):
    monkeypatch.setenv(core.CONTEXT_CARD_ENV, on)
    tc, _ = desk
    r = _batch(tc, "DEMO,DEMO2,NOPE")
    assert r.status_code == 200 and r.json()["ok"] is True and set(r.json()) == {"ok", "items"}
    assert list(r.json()["items"]) == ["DEMO", "DEMO2", "NOPE"], "问了几个就有几项"
    for code, item in r.json()["items"].items():
        one = tc.get("/ops/context", params={"code": code}, headers=OPS)
        assert item == {"http": one.status_code, "body": one.json()}
        assert f'"{code}":{{"http":{one.status_code},"body":'.encode() + one.content + b"}" in r.content, "字节都一样"
    demo = {p["name"]: p["card"] for p in r.json()["items"]["DEMO"]["body"]["projects"]}
    assert demo["示例项目B" + NAMEMARK]["status"] == "ready" and demo["示例项目A" + NAMEMARK]["status"] == "building"
    assert r.json()["items"]["NOPE"]["body"]["projects"] == [], "对不上的也有一项"


def test_repeats_are_asked_once_and_one_code_is_fine(desk):
    tc, _ = desk
    assert list(_batch(tc, "DEMO2,DEMO,DEMO2").json()["items"]) == ["DEMO2", "DEMO"]
    assert list(_batch(tc, "DEMO").json()["items"]) == ["DEMO"]


def test_the_two_common_reads_happen_once_for_the_whole_batch(desk):
    """对照表、近 30 天存过稿的项目: 一次问三个代号, 读的次数和问一个一样多。"""
    tc, state = desk

    def reads(ask) -> dict:
        state["client"].calls.clear()
        ask()
        tables = [c["table"] for c in state["client"].calls]
        return {t: tables.count(t) for t in ("tv_project_map", "batches", "projects")}

    one = reads(lambda: tc.get("/ops/context?code=DEMO", headers=OPS))
    assert reads(lambda: _batch(tc, "DEMO,DEMO2,NOPE")) == one and one["tv_project_map"] == 1


def test_one_failed_read_only_costs_its_own_item(desk, monkeypatch):
    tc, _ = desk
    real = opsdoc.card_view

    def flaky(sb, code, *a, **kw):
        if code == "DEMO2":
            raise RuntimeError("connection reset")
        return real(sb, code, *a, **kw)

    monkeypatch.setattr(opsdoc, "card_view", flaky)
    items = _batch(tc, "DEMO,DEMO2,NOPE").json()["items"]
    assert items["DEMO2"] == {"http": 503, "body": BAD}
    one = tc.get("/ops/context?code=DEMO2", headers=OPS)
    assert (one.status_code, one.json()) == (503, BAD), "单个问挂了时也是这个"
    assert items["DEMO"]["http"] == items["NOPE"]["http"] == 200


@pytest.mark.parametrize("table", ["tv_project_map", "batches"])
def test_a_common_read_that_fails_once_is_read_again_for_the_next_code(desk, monkeypatch, table):
    tc, state = desk
    real, left = state["client"]._execute, [1]

    def once(q):
        if q.table_name == table and left[0]:
            left[0] -= 1
            raise RuntimeError("timeout")
        return real(q)

    monkeypatch.setattr(state["client"], "_execute", once)
    items = _batch(tc, "DEMO,DEMO2").json()["items"]
    assert items["DEMO"] == {"http": 503, "body": BAD}
    assert items["DEMO2"]["http"] == 200 and len(items["DEMO2"]["body"]["projects"]) == 1


@pytest.mark.parametrize("codes", ["", ",", "DEMO,", ",DEMO", "DEMO,,DEMO2", "demo", "DEMO, DEMO2", "DEMO-1", "示例", "ＤＥＭＯ",
                                   "A" * 33, "DEMO;DEMO2", ",".join(f"C{i}" for i in range(41))])
def test_bad_codes_are_a_400(desk, codes):
    tc, state = desk
    r = _batch(tc, codes)
    assert r.status_code == 400 and r.json() == {"error": "bad_request", "message": opsdoc.BAD_CODES_MSG}
    assert state["client"].calls == [], "一个都不读"


def test_forty_codes_are_fine_and_repeats_do_not_count(desk):
    tc, _ = desk
    forty = [f"C{i}" for i in range(39)] + ["A" * 32]
    r = _batch(tc, ",".join(forty + forty))
    assert r.status_code == 200 and list(r.json()["items"]) == forty


def test_code_and_codes_together_are_a_400(desk):
    tc, _ = desk
    for q in ("code=DEMO&codes=DEMO", "codes=DEMO,DEMO2&code="):
        assert tc.get("/ops/context?" + q, headers=OPS).status_code == 400, q


def test_the_gate_comes_before_the_codes(desk, monkeypatch):
    tc, _ = desk
    for codes in ("DEMO", "不合规矩"):
        r = _batch(tc, codes, headers={"Authorization": "Bearer wrong-" + "z" * 40})
        assert r.status_code == 401 and set(r.json()) == {"detail"}
    monkeypatch.delenv(opsdoc.OPS_TOKEN_ENV)
    for codes in ("DEMO", "不合规矩"):
        r = _batch(tc, codes)
        assert r.status_code == 404 and r.json() == {"detail": "Not Found"}


def test_a_batch_that_takes_too_long_is_a_503_for_the_whole_answer(desk, monkeypatch, caplog):
    """到点了就整个 503(面板改成一个一个问), 不拿没读过的代号充数, 也不接着读。"""
    import deskcore.app as A
    tc, _ = desk
    clock, seen, real = [100.0], [], opsdoc.card_view

    def slow(sb, code, *a, **kw):
        seen.append(code)
        clock[0] += 3.0
        return real(sb, code, *a, **kw)

    monkeypatch.setattr(opsdoc, "card_view", slow)
    monkeypatch.setattr(A, "time", type("T", (), {"monotonic": staticmethod(lambda: clock[0])}))
    r = _batch(tc, "DEMO,DEMO2,NOPE")
    assert r.status_code == 503 and r.json() == BAD and seen == ["DEMO", "DEMO2"]
    assert "batch ran out of time (2 of 3 codes read)" in caplog.text and TOKEN not in caplog.text
    assert A._OPS_BATCH_BUDGET_SEC <= 5.0, "面板那头 5 秒就不等了"


def _in_the_loop(monkeypatch, total, ask):
    """在同一个事件循环里开着写作台, 跑 ``ask(client, limiter)``: 要看回包之后额度还占没占着, 请求和看的人得在一处。"""
    import httpx

    import deskcore.app as A
    monkeypatch.setattr(A, "_OPS_BATCH_BUDGET_SEC", 0.3)

    async def main():
        limiter = anyio.CapacityLimiter(total)
        monkeypatch.setattr(A, "_OPS_LIMITER", limiter)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=A.app), base_url="http://desk.example") as tc:
            with anyio.fail_after(8):
                await ask(tc, limiter)

    anyio.run(main)


def test_one_slow_read_does_not_hold_the_answer_and_keeps_its_slot(desk, monkeypatch):
    """一个代号自己就读过了点: 到点就回 503, 不等它; 它还在读, 额度就还占着, 读完才还。"""
    import deskcore.app as A
    let_go, seen, real = threading.Event(), [], opsdoc.card_view

    def stuck(sb, code, *a, **kw):
        seen.append(code)
        let_go.wait(10)
        return real(sb, code, *a, **kw)

    monkeypatch.setattr(opsdoc, "card_view", stuck)

    async def ask(tc, limiter):
        try:
            r = await tc.get("/ops/context?codes=DEMO,DEMO2", headers=OPS)
            assert r.status_code == 503 and r.json() == BAD
            assert limiter.borrowed_tokens == 1, "还在读的那一次照占一个额度"
        finally:
            let_go.set()
        while limiter.borrowed_tokens or A._ops_left_behind:
            await anyio.sleep(0.01)
        assert seen == ["DEMO"]

    _in_the_loop(monkeypatch, 2, ask)


def test_waiting_for_a_slot_counts_too(desk, monkeypatch):
    """额度都给别人占着: 排队排过了点也是 503, 而且一个都没去读, 之后也不会再冒出来读。"""
    seen = []
    monkeypatch.setattr(opsdoc, "card_view", lambda sb, code, *a, **kw: seen.append(code))

    async def ask(tc, limiter):
        await limiter.acquire_on_behalf_of("别人")
        r = await tc.get("/ops/context?codes=DEMO,DEMO2", headers=OPS)
        assert r.status_code == 503 and r.json() == BAD
        limiter.release_on_behalf_of("别人")
        await anyio.sleep(0.1)
        assert seen == [] and limiter.borrowed_tokens == 0

    _in_the_loop(monkeypatch, 1, ask)


def test_a_batch_holds_one_slot_at_a_time_and_lets_others_in_between(desk, monkeypatch):
    """额度只有一个的时候也插得进来: 整批读完第一个代号就还一次, 后来的那个请求排在第二个代号前面。"""
    import httpx

    import deskcore.app as A
    order, held = [], []
    go = threading.Event()
    real_view, real_codes = opsdoc.card_view, opsdoc.ops_codes

    def view(sb, code, *a, **kw):
        held.append(A._OPS_LIMITER.borrowed_tokens)
        if not order:
            assert go.wait(10)
        order.append(code)
        return real_view(sb, code, *a, **kw)

    def codes(sb, *a, **kw):
        order.append("别的请求")
        return real_codes(sb, NOW)

    monkeypatch.setattr(opsdoc, "card_view", view)
    monkeypatch.setattr(opsdoc, "ops_codes", codes)

    async def main():
        monkeypatch.setattr(A, "_OPS_LIMITER", anyio.CapacityLimiter(1))
        got = {}
        transport = httpx.ASGITransport(app=A.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://desk.example") as tc:
            async def ask(name, path):
                got[name] = (await tc.get(path, headers=OPS)).status_code

            async with anyio.create_task_group() as tg:
                tg.start_soon(ask, "整批", "/ops/context?codes=DEMO,DEMO2")
                with anyio.fail_after(10):
                    while not held:
                        await anyio.sleep(0.01)
                    tg.start_soon(ask, "别的", "/ops/codes")
                    while not A._OPS_LIMITER.statistics().tasks_waiting:
                        await anyio.sleep(0.01)
                go.set()
        return got

    assert anyio.run(main) == {"整批": 200, "别的": 200}
    assert order == ["DEMO", "别的请求", "DEMO2"] and held == [1, 1]
