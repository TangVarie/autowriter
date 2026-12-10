"""借卡回包说清为什么没有外部参考卡(2026-11-30, TV D-189)。

11-30 LUMI那场(DSH): 品牌没登记进 TV 外部参考书架的品类, 借了两次都只有公司自己的卡。写手问「库里有外采的爆款经验卡
吗」, 模型答「目前库里没有外采的参考卡」—— 回包里没有一句说为什么, 它就自己下了结论。现在 TV 的 /librarian 回包带
``external_shelf``(registered / unregistered / off), librarian_client 透传, open_project / borrow_lessons 照它补一句:

  · unregistered / off 才有这句, registered、老 TV 没说、借卡超时都没有(那几种没外部卡就是这次没挑到, 和以前一样);
  · 机器那个词不往外给, 只给这句话; 这句话念给写手也不带工程指令;
  · TV 选卡降级(status=degraded)时书架照样说 —— 和选卡成不成无关。
"""

from __future__ import annotations

import pytest

import config
import librarian_client as lib
from deskcore import core, tools as T
from tests.test_deskcore_open_project_borrows import ME, PID, _card, _client
from tests.test_flywheel_arm import _Resp
from tests.test_writer_facing_text import _assert_writer_safe


class _ShelfLibrarian:
    """替身馆员: 回卡, 并照 ``shelf`` 填 external_shelf(None = 老 TV 没说)。"""

    def __init__(self, shelf, cards=None, state=lib.BORROW_BORROWED):
        self.shelf, self.cards, self.state = shelf, list([_card(1)] if cards is None else cards), state

    def __call__(self, brief, *, status=None):
        if status is not None:
            status.update({"state": self.state, "count": len(self.cards), "elapsed_ms": 5, "detail": ""})
            if self.shelf is not None:
                status["external_shelf"] = self.shelf
        return list(self.cards)


# ══════════════════════════════════════════════════════════════════════
# 1 · librarian_client 只认三个词, 降级时照样读
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("payload, want", [
    ({"selected": [], "status": "no_match", "external_shelf": "unregistered"}, "unregistered"),
    ({"selected": [], "status": "ok", "external_shelf": "registered"}, "registered"),
    ({"selected": [], "status": "no_match", "external_shelf": "off"}, "off"),
    ({"selected": [], "status": "degraded", "external_shelf": "unregistered"}, "unregistered"),   # 和选卡成不成无关
    ({"selected": [], "status": "ok"}, None),                                                     # 老 TV: 没有这个键
    ({"selected": [], "status": "ok", "external_shelf": "maybe"}, None),                          # 不认得的词当没说
    ({"selected": [], "status": "ok", "external_shelf": ["unregistered"]}, None),
])
def test_the_client_reads_the_shelf_state(monkeypatch, payload, want):
    import requests
    monkeypatch.setattr(config, "LIBRARIAN_URL", "https://example.invalid")
    monkeypatch.setattr(config, "LIBRARIAN_API_KEY", "k")
    monkeypatch.setattr(requests, "post", lambda *a, **k: _Resp(payload))
    st: dict = {}
    lib.fetch_flywheel_lessons({"project_id": "p", "consumer": "deskcore", "explore": False}, status=st)
    assert st.get("external_shelf") == want, st


def test_the_three_states_match_tv():
    """TV librarian/external.py 的 SHELF_REGISTERED / SHELF_UNREGISTERED / SHELF_OFF。改了那边, 这边一起改。"""
    assert lib.EXTERNAL_SHELF_STATES == ("registered", "unregistered", "off")
    assert set(core.EXTERNAL_SHELF_NOTES) == {lib.EXTERNAL_SHELF_UNREGISTERED, lib.EXTERNAL_SHELF_OFF}


# ══════════════════════════════════════════════════════════════════════
# 2 · open_project / borrow_lessons 补那句话
# ══════════════════════════════════════════════════════════════════════

def test_an_unregistered_brand_gets_the_note_in_the_brief_and_in_borrow_lessons(monkeypatch):
    monkeypatch.setattr(lib, "fetch_flywheel_lessons", _ShelfLibrarian("unregistered"))
    b = core.build_writing_brief(_client(), PID, user_id=ME, brief={"draft_topic": "出分季"})
    note = b["lessons_external_note"]
    assert note == core.EXTERNAL_SHELF_NOTES["unregistered"]
    assert "还没登记" in note and "不等于库里没有外部参考卡" in note and "没问就不用提" in note
    assert "external_shelf" not in b and "external_shelf" not in b["lessons_status"], "机器那个词不往外给"
    assert b["lessons"] and b["counts"]["lessons"] == 1, "卡照常"
    _assert_writer_safe(b, "open_project[unregistered]")

    out = core.borrow_lessons(_client(), PID, user_id=ME, draft_topic="出分季")
    assert out["external_note"] == note and "external_shelf" not in out
    _assert_writer_safe(out, "borrow_lessons[unregistered]")


def test_an_unreadable_shelf_says_so_differently(monkeypatch):
    monkeypatch.setattr(lib, "fetch_flywheel_lessons", _ShelfLibrarian("off"))
    out = core.borrow_lessons(_client(), PID, user_id=ME, draft_topic="出分季")
    assert out["external_note"] == core.EXTERNAL_SHELF_NOTES["off"]
    assert "也不等于这个项目没有" in out["external_note"]
    _assert_writer_safe(out, "borrow_lessons[off]")


@pytest.mark.parametrize("shelf", ["registered", None])
def test_a_registered_brand_or_an_old_tv_gets_no_note(monkeypatch, shelf):
    monkeypatch.setattr(lib, "fetch_flywheel_lessons", _ShelfLibrarian(shelf))
    b = core.build_writing_brief(_client(), PID, user_id=ME, brief={"draft_topic": "出分季"})
    assert "lessons_external_note" not in b and "external_shelf" not in b
    out = core.borrow_lessons(_client(), PID, user_id=ME, draft_topic="出分季")
    assert "external_note" not in out and "external_shelf" not in out


def test_a_timed_out_borrow_has_no_note(monkeypatch):
    """到点没等到的那一份里没有 TV 的回话, 不猜。"""
    monkeypatch.setattr(config, "BORROW_LESSONS_WAIT_SEC", 0.05)
    import threading
    gate = threading.Event()

    def slow(brief, *, status=None):
        gate.wait(2)
        if status is not None:
            status.update({"state": lib.BORROW_BORROWED, "count": 0, "elapsed_ms": 1, "detail": "",
                           "external_shelf": "unregistered"})
        return []
    monkeypatch.setattr(lib, "fetch_flywheel_lessons", slow)
    try:
        out = core.borrow_lessons(_client(), PID, user_id=ME, draft_topic="出分季-超时")
        assert out["status"] == lib.BORROW_TIMEOUT and "external_note" not in out, out
    finally:
        gate.set()


def test_the_tool_docs_tell_the_model_what_the_note_is_for():
    assert "lessons_external_note" in T.open_project.__doc__
    assert "external_note" in T.borrow_lessons.__doc__ and "库里没有外部卡" in T.borrow_lessons.__doc__


@pytest.mark.parametrize("shelf", ["unregistered", "off"])
@pytest.mark.parametrize("state", [lib.BORROW_EMPTY, lib.BORROW_ERROR])
def test_the_note_survives_an_empty_or_failed_borrow(monkeypatch, shelf, state):
    """模型最容易说「库里没有外部卡」的正是一张卡都没借到的时候(这次没匹配上 / TV 降级): 那句照样有。"""
    monkeypatch.setattr(lib, "fetch_flywheel_lessons", _ShelfLibrarian(shelf, cards=[], state=state))
    b = core.build_writing_brief(_client(), PID, user_id=ME, brief={"draft_topic": "出分季"})
    assert b["lessons"] == [] and b["lessons_external_note"] == core.EXTERNAL_SHELF_NOTES[shelf]
    out = core.borrow_lessons(_client(), PID, user_id=ME, draft_topic="出分季")
    assert out["status"] == state and out["external_note"] == core.EXTERNAL_SHELF_NOTES[shelf]


def test_a_reused_status_dict_does_not_keep_last_times_shelf(monkeypatch):
    """同一个 status dict 传两次: 第二次超时了, 上一次 TV 说的 unregistered 不能留着(不然超时那次也带那句)。"""
    import requests
    monkeypatch.setattr(config, "LIBRARIAN_URL", "https://example.invalid")
    monkeypatch.setattr(config, "LIBRARIAN_API_KEY", "k")
    monkeypatch.setattr(requests, "post", lambda *a, **k: _Resp({"selected": [], "status": "ok",
                                                                 "external_shelf": "unregistered"}))
    st: dict = {}
    brief = {"project_id": "p", "consumer": "deskcore", "explore": False}
    lib.fetch_flywheel_lessons(brief, status=st)
    assert st["external_shelf"] == "unregistered"

    def boom(*a, **k):
        raise requests.Timeout("synthetic")
    monkeypatch.setattr(requests, "post", boom)
    lib.fetch_flywheel_lessons(brief, status=st)
    assert st["state"] == lib.BORROW_TIMEOUT and "external_shelf" not in st, st


def test_the_brief_keeps_the_note_in_the_tail_that_survives_trimming(monkeypatch):
    """DSH 把大的工具结果裁成头 4096 + 尾 1024 个字符(§3.36): 紧跟在 lessons 后面的那句会被裁掉。放到尾巴上(封面那一栏
    之前), 一份比裁剪线长得多的简报裁完那句还在。"""
    from tests.test_cover_note import TAIL, THRESHOLD, _trimmed, _wire
    c = _client()
    monkeypatch.setattr(lib, "fetch_flywheel_lessons", _ShelfLibrarian("unregistered"))
    b = core.build_writing_brief(c, PID, user_id=ME)
    assert list(b)[-1] == "lessons_external_note", list(b)[-4:]
    monkeypatch.setattr(core, "sb", lambda: c)
    real = core.build_writing_brief
    monkeypatch.setattr(core, "build_writing_brief", lambda cl, pid, **kw: {"规则": "规" * 9000, **real(cl, pid, **kw)})
    monkeypatch.setattr(core, "edit_digest", lambda *a, **k: {"message": "改动摘要", "task": "归纳"})
    out = T.open_project(PID, skill_version="0123456789ab", _user_id=ME)
    assert "edit_digest" in out and "skill_update" in out and list(out)[-1] == "lessons_external_note", list(out)[-4:]
    note = core.EXTERNAL_SHELF_NOTES["unregistered"]
    for wire in _wire(out):
        assert len(wire) > THRESHOLD + 2000
        assert note in _trimmed(wire)[-TAIL:]
