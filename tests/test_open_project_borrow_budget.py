"""``open_project`` 里的借阅只等 ``OPEN_PROJECT_BORROW_SEC``, 到点先交简报(TV 2026-10-08 审计 A-04)。

借阅在 open_project 的必经同步路径上, 原来直接等满 LIBRARIAN_TIMEOUT_SEC(60 秒); MCP
客户端只容忍 ~22 秒 —— 超过的不是"少几张卡", 是**整份简报连 P0 硬约束一起丢**, 协议
让模型停笔。TV 侧 ``flywheel_librarian_cache.select_ms`` 实测: 09-22 冷借 13 次里 12 次
超过 22 秒、6 次超过 60 秒; 那之后写作台周产量 175 → 16 → 0。

这里钉的【被禁止的形态】:
  · open_project 等馆员超过预算;
  · 预算的代码默认值 / 上限超出客户端容忍;
  · 到点之后把借阅线程取消(TV 那边选完会写缓存, 稍后 borrow_lessons 才拿得到);
  · borrow_lessons 工具也被这个预算截断(它有自己的等待上限 BORROW_LESSONS_WAIT_SEC, 比这个预算长;
    2026-11-11 之前它等满 LIBRARIAN_TIMEOUT_SEC, 见 tests/test_borrow_lessons_deadline.py)。

2026-10-30 发布收尾: 默认 10 → 15 秒(最近冷借 14~18 秒)。放得下是因为借阅实际等的是
min(OPEN_PROJECT_BORROW_SEC, 回包目标 20 秒 − 借阅之前已用 − 借阅之后的预留), 前面慢了借阅就少等;
到点时那句话叫模型动笔之前用同样的参数调一次 borrow_lessons, 不再是"稍后再调"。

2026-12-15 D-232 W1(现状): 默认 15 → 1.5 秒(config.OPEN_PROJECT_BORROW_SEC, 下限 0.5、上限 20), 回包目标 20 → 5 秒
(config.OPEN_PROJECT_RESPONSE_BUDGET_SEC, 范围 [3, 20])。权限闸一过就在后台起选卡、本地查库并行; 到点先交简报,
选卡线程照旧不取消, 动笔前 borrow_lessons 接棒。上面 10 → 15 秒那段是当时的数, 留作来历。
"""

from __future__ import annotations

import pathlib
import re
import threading
import time

import pytest

import config
import librarian_client as lib
from deskcore import core
from tests.test_deskcore_open_project_borrows import ME, PID, _card, _client


class _SlowLibrarian:
    def __init__(self, delay: float, cards=None):
        self.delay = delay
        self.cards = list(cards or [_card(1)])
        self.briefs: list[dict] = []
        self.finished = threading.Event()

    def __call__(self, brief, *, status=None):
        self.briefs.append(dict(brief))
        time.sleep(self.delay)
        if status is not None:
            status.update({"state": lib.BORROW_BORROWED, "count": len(self.cards),
                           "elapsed_ms": int(self.delay * 1000), "detail": ""})
        self.finished.set()
        return list(self.cards)


def test_open_project_returns_the_brief_within_budget_when_the_librarian_is_slow(monkeypatch, caplog):
    fake = _SlowLibrarian(delay=1.2)
    monkeypatch.setattr(lib, "fetch_flywheel_lessons", fake)
    monkeypatch.setattr(config, "OPEN_PROJECT_BORROW_SEC", 0.3)

    t0 = time.monotonic()
    b = core.build_writing_brief(_client(), PID, user_id=ME, brief={"draft_topic": "早八通勤"})
    elapsed = time.monotonic() - t0

    assert elapsed < 1.0, f"open_project 等了 {elapsed:.2f}s —— 预算 0.3s 没生效"
    assert "p0" in b and "stable" in b, "简报本体必须交出去"
    assert b["lessons"] == [] and b["counts"]["lessons"] == 0
    assert b["lessons_status"]["status"] == lib.BORROW_TIMEOUT
    assert "borrow_lessons" in b["lessons_status"]["detail"], "要告诉模型稍后怎么拿卡"
    assert any("budget" in r.getMessage() for r in caplog.records), "留痕: 日志里 grep 得到"

    # 借阅线程没被取消: 馆员那边会跑完(生产里 = TV 写缓存)
    assert fake.finished.wait(3.0), "到点之后借阅线程应该继续跑完, 不是被杀掉"
    assert len(fake.briefs) == 1


def test_a_fast_borrow_is_unaffected_by_the_budget(monkeypatch):
    fake = _SlowLibrarian(delay=0.0, cards=[_card(1), _card(2)])
    monkeypatch.setattr(lib, "fetch_flywheel_lessons", fake)
    monkeypatch.setattr(config, "OPEN_PROJECT_BORROW_SEC", 2.0)
    b = core.build_writing_brief(_client(), PID, user_id=ME)
    assert b["lessons_status"]["status"] == lib.BORROW_BORROWED
    assert b["counts"]["lessons"] == 2


def test_borrow_lessons_tool_is_not_cut_short_by_the_open_project_budget(monkeypatch):
    """这个预算只管 open_project 这条必经路径。borrow_lessons 等的是它自己的上限(BORROW_LESSONS_WAIT_SEC, 默认 18 秒;
    2026-11-11 之前是等满 LIBRARIAN_TIMEOUT_SEC —— 客户端约 22 秒就断, 等不到), 比简报那次的预算长的选卡照样拿得到。"""
    fake = _SlowLibrarian(delay=0.5)
    monkeypatch.setattr(lib, "fetch_flywheel_lessons", fake)
    monkeypatch.setattr(config, "OPEN_PROJECT_BORROW_SEC", 0.1)
    monkeypatch.setattr(config, "BORROW_LESSONS_WAIT_SEC", 5.0)
    out = core.borrow_lessons(_client(), PID, user_id=ME, draft_topic="早八通勤")
    assert out["status"] == lib.BORROW_BORROWED and out["count"] == 1


class _DeadPool:
    """起不来的线程池: 构造或 submit 抛 (生产形态 RuntimeError: can't start new thread / 解释器关闭中)。"""

    def __init__(self, *a, fail_at: str = "submit", **k):
        if fail_at == "init":
            raise RuntimeError("can't start new thread")

    def submit(self, *a, **k):
        raise RuntimeError("can't start new thread")

    def shutdown(self, wait=False):
        pass


@pytest.mark.parametrize("fail_at", ["init", "submit"])
def test_a_thread_pool_that_cannot_start_degrades_to_borrow_error(monkeypatch, caplog, fail_at):
    """``_borrow_for_brief_bounded`` 的承诺和 ``_borrow_for_brief`` 一样是**绝不抛** —— 它在
    open_project 的必经路径上, 抛出去整份简报连 P0 硬约束一起丢 (codex review on #93)。
    线程池建不起来 / submit 失败时要按 BORROW_ERROR 回, 简报照交。"""
    fake = _SlowLibrarian(delay=0.0)
    monkeypatch.setattr(lib, "fetch_flywheel_lessons", fake)
    monkeypatch.setattr(core.cf, "ThreadPoolExecutor",
                        lambda *a, **k: _DeadPool(*a, fail_at=fail_at, **k))
    b = core.build_writing_brief(_client(), PID, user_id=ME, brief={"draft_topic": "早八通勤"})
    assert "p0" in b and "stable" in b, "简报本体必须交出去"
    assert b["lessons"] == [] and b["counts"]["lessons"] == 0
    assert b["lessons_status"]["status"] == lib.BORROW_ERROR
    assert "起不来" in b["lessons_status"]["detail"] and "RuntimeError" in b["lessons_status"]["detail"]
    assert fake.briefs == [], "线程都没起来, 馆员不该被调到"
    assert any("could not start" in r.getMessage() for r in caplog.records), "留痕: 日志里 grep 得到"


def _code_bounds() -> tuple[float, float, float]:
    """从源码里读【代码默认值 / 下限 / 上限】, 不读 env 解析后的值(见 test_librarian_timeout 的理由)。"""
    src = pathlib.Path(config.__file__).read_text(encoding="utf-8")
    m = re.search(r'_bounded_number\("OPEN_PROJECT_BORROW_SEC",\s*([0-9.]+),\s*([0-9.]+),\s*([0-9.]+)\)', src)
    assert m, "config.py 里 OPEN_PROJECT_BORROW_SEC 那行的写法变了 —— 同步改这条守卫"
    return float(m.group(1)), float(m.group(2)), float(m.group(3))


def test_the_budget_default_and_ceiling_stay_under_the_client_tolerance():
    """MCP 客户端实测容忍 ~22 秒(config.py LIBRARIAN_TIMEOUT_SEC 那段)。D-232 起 open_project 的同步等卡收到 1.5 秒:
    冷选卡不再让写手开场干等, 到点先交简报, 动笔前 borrow_lessons(18 秒上限)接棒。"""
    default, lo, hi = _code_bounds()
    assert hi <= 20, f"上限 {hi}s 已经贴到 ~22s 的客户端容忍 —— 超过它简报整份丢"
    assert default == 1.5, "D-232: open_project 同步等卡预算 15 → 1.5 秒"
    assert 0.5 <= lo < default, f"下限 {lo}s 要给环境变量热调留口子, 但别低于 0.5"


def _response_code_bounds() -> tuple[float, float, float]:
    src = pathlib.Path(config.__file__).read_text(encoding="utf-8")
    m = re.search(r'_bounded_number\("OPEN_PROJECT_RESPONSE_BUDGET_SEC",\s*([0-9.]+),\s*([0-9.]+),\s*([0-9.]+)\)', src)
    assert m, "config.py 里 OPEN_PROJECT_RESPONSE_BUDGET_SEC 那行的写法变了 —— 同步改这条守卫"
    return float(m.group(1)), float(m.group(2)), float(m.group(3))


# ══════════════════════════════════════════════════════════════════════
# 2026-12-15 D-232 W1: 1.5 秒等卡 + 回包目标 5 秒(并行查库在目标内)
# ══════════════════════════════════════════════════════════════════════

def test_the_default_is_1_5s_and_the_arithmetic_leaves_room_for_the_other_steps():
    """账(config.py OPEN_PROJECT_BORROW_SEC 那段): 回包目标 5 秒 = 4 路并行查库(约 1 秒, 最多留 3 秒) + 借卡 1.5 +
    收尾预留 0.5。BORROW_LESSONS_WAIT_SEC 保持 18 秒不动, 极端慢选卡靠动笔前补借兜底。"""
    default, _, _ = _code_bounds()
    assert default == 1.5, "D-232: 1.5 秒"
    r_default, r_lo, r_hi = _response_code_bounds()
    assert r_default == 5.0 and (r_lo, r_hi) == (3.0, 20.0), "回包目标 5 秒, 范围 [3, 20]"
    assert config.OPEN_PROJECT_RESPONSE_BUDGET_SEC <= 20, "回包目标要给 ~22 秒的客户端容忍留余量"
    room = config.OPEN_PROJECT_RESPONSE_BUDGET_SEC - default - core.OPEN_PROJECT_TAIL_RESERVE_SEC
    assert room >= 2, f"并行查库这几步只剩 {room:g}s"
    assert core.OPEN_PROJECT_TAIL_RESERVE_SEC == 0.5, "借阅之后的库读已前置并行, 收尾只留 0.5 秒"
    assert config.BORROW_LESSONS_WAIT_SEC == 18.0, "动笔前补借的 18 秒兜底不动"


def test_the_borrow_only_gets_what_is_left_of_the_response_budget(monkeypatch):
    monkeypatch.setattr(config, "OPEN_PROJECT_BORROW_SEC", 1.5)
    monkeypatch.setattr(config, "OPEN_PROJECT_RESPONSE_BUDGET_SEC", 5.0)
    now = time.monotonic()
    assert core._brief_borrow_budget(None) == 1.5, "不是从简报来的就只看 OPEN_PROJECT_BORROW_SEC"
    assert core._brief_borrow_budget(now) == pytest.approx(1.5, abs=0.05), "1.5 秒封顶"
    left = 5.0 - 4.0 - core.OPEN_PROJECT_TAIL_RESERVE_SEC
    assert core._brief_borrow_budget(now - 4.0) == pytest.approx(left, abs=0.05), "回包目标只剩 1 秒: 借阅少等"
    assert core._brief_borrow_budget(now - 30.0) == 0.0, "前面已经用光: 一秒都不等, 不是负数"


def test_borrow_starts_at_t0_while_local_reads_are_still_running(monkeypatch):
    """D-232 W1: 借卡不再等本地查库串行跑完 —— T=0 就发出选卡; 即便 shared_memories 慢 0.6 秒, 馆员那边也早就被调到,
    整次 open_project 被 1.5 秒(这里 0.3 秒)的预算稳住, 借阅线程不取消。"""
    fake = _SlowLibrarian(delay=1.5)
    started: dict = {}

    def recording(brief, *, status=None):
        started["at"] = time.monotonic()
        return fake(brief, status=status)
    monkeypatch.setattr(lib, "fetch_flywheel_lessons", recording)
    monkeypatch.setattr(config, "OPEN_PROJECT_BORROW_SEC", 0.3)
    real = core.store.shared_memories

    def slow_rules(*a, **k):
        time.sleep(0.6)
        return real(*a, **k)
    monkeypatch.setattr(core.store, "shared_memories", slow_rules)

    t0 = time.monotonic()
    b = core.build_writing_brief(_client(), PID, user_id=ME, brief={"draft_topic": "早八通勤"})
    elapsed = time.monotonic() - t0
    assert "at" in started, "馆员应该被调到"
    assert started["at"] - t0 < 0.5, f"借卡在 T+{started['at'] - t0:.2f}s 才发出 —— 又被本地查库串行挡住了"
    assert elapsed < 1.1, f"open_project 用了 {elapsed:.2f}s —— 慢查库不该把借卡预算再叠上去"
    assert b["lessons_status"]["status"] == lib.BORROW_TIMEOUT and "p0" in b
    assert fake.finished.wait(3.0), "借阅线程照样跑完"


def test_the_four_local_read_lanes_run_concurrently_and_digest_is_inline(monkeypatch):
    """D-232 W1: 4 路只读查库(规则/案例池/历史防撞/改动摘要)并行; MCP 工具层改传 _inline_edit_digest=True 时
    edit_digest 随简报一次带回, 不在这之后再串行查第二次。"""
    active = {"now": 0, "max": 0}
    lock = threading.Lock()

    def slow(fn):
        def wrapped(*a, **k):
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            try:
                time.sleep(0.15)
                return fn(*a, **k)
            finally:
                with lock:
                    active["now"] -= 1
        return wrapped

    import deskcore.store as store_mod
    monkeypatch.setattr(store_mod, "shared_memories", slow(store_mod.shared_memories))
    monkeypatch.setattr(store_mod, "labeled_examples", slow(store_mod.labeled_examples))
    monkeypatch.setattr(store_mod, "angle_debt", slow(store_mod.angle_debt))
    monkeypatch.setattr(core, "edit_digest", lambda *a, **k: {"message": "改动摘要", "task": "归纳"})
    # edit_digest 本身直接换成了不睡的函数, 包一层 sleep 保证第 4 路也同时在场
    real_edit = core.edit_digest
    monkeypatch.setattr(core, "edit_digest", slow(real_edit))
    monkeypatch.setattr(lib, "fetch_flywheel_lessons", _SlowLibrarian(delay=0.0))

    tok = core._BRIEF_INLINE_EDIT.set(True)
    try:
        b = core.build_writing_brief(_client(), PID, user_id=ME, brief={"draft_topic": "早八通勤"})
    finally:
        core._BRIEF_INLINE_EDIT.reset(tok)
    assert active["max"] >= 3, f"4 路只读查库没有并行起来(max 同时 {active['max']} 路)"
    assert b["edit_digest"] == {"message": "改动摘要", "task": "归纳"}
    assert b.pop("_inline_edit_digest_done", False) is True

    # tools.open_project 走 inline 路径: edit_digest 只查一次
    calls = {"n": 0}

    def counting_edit(*a, **k):
        calls["n"] += 1
        return {"message": "改动摘要", "task": "归纳"}
    monkeypatch.setattr(core, "edit_digest", counting_edit)
    c = _client()
    monkeypatch.setattr(core, "sb", lambda: c)
    from deskcore import tools as T
    out = T.open_project(PID, _user_id=ME)
    assert out["edit_digest"] == {"message": "改动摘要", "task": "归纳"} and calls["n"] == 1
    assert "_inline_edit_digest_done" not in out


def test_each_parallel_read_lane_runs_in_its_own_copy_of_the_callers_context(monkeypatch):
    """D-234: 4 路并行读和借卡线程(_launch_brief_borrow)一样带调用方 contextvars 的副本 —— calllog 的收数 sink 在每一路里
    都拿得到(原来直接 submit, 线程里是空上下文, 以后在这几路里记的 calllog.note 会悄悄丢)。每路各一份副本: 一路里改了
    ContextVar 不串到别的路, 也不回到调用方; 共用一份的话两路同时进入会抛 RuntimeError。"""
    import contextvars

    from deskcore import calllog
    probe = contextvars.ContextVar("test_brief_lane_probe", default=None)
    seen: dict = {}

    def lane(name, ret):
        def fn(*a, **k):
            seen[name] = (calllog.active(), probe.get())
            probe.set(name)
            calllog.note(**{f"lane_{name}": True})
            time.sleep(0.05)                            # 让 4 路同时在场
            return ret
        return fn
    monkeypatch.setattr(core, "_brief_lane_rules_ctx", lane("rules", ("规则",)))
    monkeypatch.setattr(core, "_brief_lane_examples", lane("examples", ("案例",)))
    monkeypatch.setattr(core, "_brief_lane_history", lane("history", ("历史",)))
    monkeypatch.setattr(core, "_brief_lane_edit_digest", lane("digest", {"message": "改动摘要"}))
    sink: dict = {}
    tok = probe.set("caller")
    try:
        out = calllog.collecting(sink, core._read_brief_lanes, None, {"id": PID}, PID, ME, ME, {},
                                 want_edit_digest=True)
        assert probe.get() == "caller", "线程里改的 ContextVar 回到了调用方"
    finally:
        probe.reset(tok)
    assert out == (("规则",), ("案例",), ("历史",), {"message": "改动摘要"})
    names = ("rules", "examples", "history", "digest")
    assert seen == {n: (True, "caller") for n in names}, seen
    assert sink == {f"lane_{n}": True for n in names}


def test_the_timeout_note_says_call_borrow_lessons_once_before_drafting_with_the_same_arguments(monkeypatch):
    from tests.test_writer_facing_text import FORBIDDEN
    fake = _SlowLibrarian(delay=0.6)
    monkeypatch.setattr(lib, "fetch_flywheel_lessons", fake)
    monkeypatch.setattr(config, "OPEN_PROJECT_BORROW_SEC", 0.1)
    b = core.build_writing_brief(_client(), PID, user_id=ME, brief={"draft_topic": "早八通勤"})
    note = b["lessons_status"]["detail"]
    assert b["lessons_status"]["status"] == lib.BORROW_TIMEOUT and note == core.BORROW_TIMEOUT_NOTE
    assert "动笔之前调一次 borrow_lessons" in note and "参数和这次 open_project 一样" in note
    for arg in ("tactic", "draft_topic", "key_messages", "target_audience", "tone", "extra_instructions",
                "flywheel_arm"):
        assert arg in note, arg
    assert "只调这一次" in note and "照常写" in note
    assert "稍后" not in note, "不再是「稍后再调」—— 模型多半就不调了"
    assert "TV" not in note and "LLM" not in note
    assert not [f for f in FORBIDDEN if f in note]
    fake.finished.wait(3.0)


def test_tool_docs_say_what_to_do_on_a_borrow_timeout():
    from deskcore import tools as T
    op = T.open_project.__doc__ or ""
    assert "是 timeout 时" in op and "动笔之前调一次 borrow_lessons" in op and "只调这一次" in op
    bl = T.borrow_lessons.__doc__ or ""
    assert "lessons_status.status 是 timeout 时" in bl and "动笔之前" in bl and "只调这一次" in bl


def test_borrow_lessons_with_the_same_arguments_sends_the_same_brief_as_open_project(monkeypatch):
    """"同样的参数"要真能对上那次在后台选好的卡: 馆员的缓存键含 extra_instructions, 所以 borrow_lessons 也得能传它。
    open_project 那次和 borrow_lessons 这次发给馆员的 brief 一模一样(同一个臂)。"""
    from deskcore import tools as T
    from tests.test_deskcore_open_project_borrows import _Librarian
    fake = _Librarian(cards=[_card(1)])
    monkeypatch.setattr(lib, "fetch_flywheel_lessons", fake)
    c = _client()
    monkeypatch.setattr(core, "sb", lambda: c)
    args = {"tactic": "场景种草", "draft_topic": "早八通勤", "key_messages": "省时", "target_audience": "上班族",
            "tone": "轻松", "extra_instructions": "别用问句"}
    b = core.build_writing_brief(c, PID, user_id=ME, brief=args)
    out = T.borrow_lessons(PID, flywheel_arm=b["flywheel_arm"], _user_id=ME, **args)
    assert out["status"] == lib.BORROW_BORROWED
    assert len(fake.briefs) == 2 and fake.briefs[0] == fake.briefs[1]
    assert fake.briefs[1]["extra_instructions"] == "别用问句"


def test_env_override_is_clamped_not_trusted(monkeypatch):
    """部署时能调, 但调不出客户端容忍之外; 写坏了退回默认, 别让 import 炸掉主服务。"""
    import importlib
    try:
        monkeypatch.setenv("OPEN_PROJECT_BORROW_SEC", "500")
        assert importlib.reload(config).OPEN_PROJECT_BORROW_SEC <= 20
        monkeypatch.setenv("OPEN_PROJECT_BORROW_SEC", "nan")
        assert importlib.reload(config).OPEN_PROJECT_BORROW_SEC == _code_bounds()[0]
        monkeypatch.setenv("OPEN_PROJECT_BORROW_SEC", "6")
        assert importlib.reload(config).OPEN_PROJECT_BORROW_SEC == 6.0
    finally:
        monkeypatch.delenv("OPEN_PROJECT_BORROW_SEC", raising=False)
        importlib.reload(config)
