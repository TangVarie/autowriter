"""comments_for 带项目背景卡上的策略方向和红线(``project_card``, core._ctx_comment_block, docs/deskcore.md §3.55)。

钉住:
  · 开关(DESKCORE_CONTEXT_CARD)关着、没有整理好的卡(攒着 / 整理中 / 失败 / 退掉的)→ 回包没有 ``project_card``,
    其余一个字不变;
  · 有整理好的卡 → ``{version, direction, red_lines, note}``; 红线是「不能说的 → 换成」(没有换成就只写不能说的), 最多 8 条;
    方向和红线都空 → 没有这个键; 卡读挂了、出了意外 → 没有这个键, comments_for 照常(日志只有异常类型);
  · 不碰 next_step: 读者数那一句(W-62 ③)仍然是 next_step 的最后一句; 单号双号都给(算项目的配置, 不是要比的那一臂);
  · 回包里没有 FORBIDDEN_WORDS; 协议版本是快照里那一版; comments_for 的工具说明里写了 project_card。

全部是合成数据: 卡是 tests/test_project_context_card.py 那张虚构品牌的卡; 写作台项目和身份的 id 从别的用例文件里拿,
本文件里没有 UUID 样子的串。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import pytest

from deskcore import calllog, core, readernums, store, tools
from tests.test_deskcore_commit_judge import PROJ
from tests.test_deskcore_score_and_comments import LINK, ME
from tests.test_mcp_surface_v1 import PINNED_PROTOCOL_VERSION
from tests.test_project_context_card import card
from tests.test_reader_numbers import HEAD, _client as _reader_client, _warm

T_GIVE = datetime(2026, 12, 7, 2, tzinfo=timezone.utc)          # 北京 12-07 10:00, 单号
T_WITHHOLD = datetime(2026, 12, 8, 2, tzinfo=timezone.utc)      # 北京 12-08 10:00, 双号
FORBIDDEN_WORDS = ("单号", "双号", "对照", "留组", "holdout", "withheld", "w62")
CARD_MARK = "卡上方向标记CARDMARK"


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    """W-62 两个开关恢复成生产的默认(开), 钟定在单号那天; 背景卡开关开着; 卡的备忘从空的开始。"""
    monkeypatch.delenv(core.W62_HOLDOUT_ENV, raising=False)
    monkeypatch.delenv(readernums.ENV, raising=False)
    monkeypatch.setattr(core, "_utcnow", lambda: T_GIVE)
    monkeypatch.setattr(store, "_TV_COMMENT_SOURCE_MISSING_AT", 0.0)
    monkeypatch.setattr(core, "_ctx_memo", {})
    monkeypatch.setenv(core.CONTEXT_CARD_ENV, "1")
    yield


def _materials_for(c) -> str:
    quotes = [f["quote"] for f in (c or {}).get("facts") or []]
    return "示例资料。\n" + "\n".join(quotes)


def _ctx_row(version=1, status="ready", c=None, **kw) -> dict:
    return {"id": f"ctx-demo-{version}", "project_id": PROJ, "version": version, "status": status, "card": c,
            "error_class": None, "created_at": "2026-12-06T06:00:00+00:00",
            "ready_at": "2026-12-06T07:00:00+00:00" if status == "ready" else None,
            "materials": kw.pop("materials", _materials_for(c)), "parts": [], **kw}


def _warmed(rows=()):
    c, _ = _reader_client()
    c.rows["project_context"] = list(rows)
    _warm(c)                                            # 读者数的缓存建好: 之后每次 next_step 都以那一句结尾
    core._ctx_memo.clear()
    return c


def _call(c, **kw) -> dict:
    core._ctx_memo.clear()
    sink: dict = {}
    return calllog.collecting(sink, core.comments_for, c, user_id=ME, **(kw or {"link": LINK}))


def _without_card(out: dict) -> dict:
    return {k: v for k, v in out.items() if k != "project_card"}


def test_a_ready_card_gives_direction_and_red_lines_and_nothing_else_changes(monkeypatch):
    c = _warmed([_ctx_row(1, "ready", card(direction="先讲适合谁，再讲方法。" + CARD_MARK))])
    out = _call(c)
    assert out["project_card"] == {
        "version": 1,
        "direction": "先讲适合谁，再讲方法。" + CARD_MARK,
        "red_lines": ["不承诺包过、包录取 → 讲方法和过程", "不点名贬低别的机构 → 只讲自己的做法"],
        "note": core.COMMENT_CARD_NOTE,
    }
    monkeypatch.setenv(core.CONTEXT_CARD_ENV, "0")
    off = _call(c)
    assert "project_card" not in off
    assert _without_card(out) == off, "只多一个键, 别的一个字不变"
    assert HEAD in out["next_step"] and out["next_step"].endswith("不用念给用户听。"), "读者数那一句仍然是最后一句"
    assert CARD_MARK not in out["next_step"], "不碰 next_step"


@pytest.mark.parametrize("rows", [
    [],
    [_ctx_row(1, "pending")],
    [_ctx_row(1, "building")],
    [_ctx_row(1, "failed", error_class="budget")],
    [_ctx_row(1, "retired", card())],
    [_ctx_row(1, "ready", card(), materials="资料里没有卡上的出处")],     # 怪卡(出处不是资料原文)= invalid
])
def test_no_ready_card_means_no_key_and_the_same_reply(monkeypatch, rows):
    c = _warmed(rows)
    out = _call(c)
    assert "project_card" not in out
    monkeypatch.setenv(core.CONTEXT_CARD_ENV, "0")
    assert _call(c) == out


def test_switch_off_does_not_even_read_the_card(monkeypatch):
    c = _warmed([_ctx_row(1, "ready", card())])
    monkeypatch.setenv(core.CONTEXT_CARD_ENV, "0")
    before = len([x for x in c.calls if x["table"] == "project_context"])
    out = _call(c)
    assert "project_card" not in out
    assert len([x for x in c.calls if x["table"] == "project_context"]) == before, "开关关着一次库都不为卡读"


def test_the_card_is_given_on_either_day(monkeypatch):
    c = _warmed([_ctx_row(1, "ready", card())])
    give = _call(c)
    monkeypatch.setattr(core, "_utcnow", lambda: T_WITHHOLD)
    withhold = _call(c)
    assert give["project_card"] == withhold["project_card"], "算项目的配置, 哪一天都一样给"
    assert HEAD not in withhold["next_step"], "读者数那一句照旧按组(这一条不归这里管, 只确认没被带歪)"


def test_a_pasted_post_on_an_unmapped_project_also_gets_the_card():
    c = _warmed([_ctx_row(1, "ready", card())])
    c.rows["tv_project_map"] = []
    out = _call(c, project_id=PROJ, post_body="示例正文" * 20)
    assert out["resolved"] is True and out["project_card"]["version"] == 1


def _state(card_body, status="ready", v=3):
    return lambda client, pid: {"status": status, "v": v, "card": card_body, "ready_at": "2026-12-06T07:00:00+00:00"}


def test_red_lines_without_instead_and_the_cap(monkeypatch):
    reds = [{"rule": f"不说第{i}件事", "instead": ("换成第%d种说法" % i) if i % 2 else ""} for i in range(12)]
    reds.insert(1, {"rule": "   ", "instead": "没有规矩的不算"})
    reds.insert(2, "不是对象的不算")
    monkeypatch.setattr(core, "_ctx_state", _state({"direction": "  先讲\n适合谁  ", "red_lines": reds}))
    block = core._ctx_comment_block(object(), PROJ)
    assert block["version"] == 3 and block["direction"] == "先讲 适合谁"
    assert block["red_lines"] == ["不说第0件事", "不说第1件事 → 换成第1种说法", "不说第2件事", "不说第3件事 → 换成第3种说法",
                                  "不说第4件事", "不说第5件事 → 换成第5种说法", "不说第6件事", "不说第7件事 → 换成第7种说法"]
    assert len(block["red_lines"]) == core.COMMENT_CARD_RED_LINES_MAX == 8


def test_direction_only_or_red_lines_only_still_count(monkeypatch):
    monkeypatch.setattr(core, "_ctx_state", _state({"direction": "只有方向", "red_lines": []}))
    assert core._ctx_comment_block(object(), PROJ)["red_lines"] == []
    monkeypatch.setattr(core, "_ctx_state", _state({"direction": "", "red_lines": [{"rule": "只有红线"}]}))
    block = core._ctx_comment_block(object(), PROJ)
    assert block["direction"] == "" and block["red_lines"] == ["只有红线"]


@pytest.mark.parametrize("state", [
    _state({"direction": "", "red_lines": []}),
    _state({"direction": "  ", "red_lines": [{"rule": " ", "instead": "x"}]}),
    _state({"direction": "有方向"}, status="invalid"),
    _state({"direction": "有方向"}, status="unavailable"),
    _state("不是对象的卡"),
    lambda client, pid: None,
])
def test_empty_cards_and_other_states_give_nothing(monkeypatch, state):
    monkeypatch.setattr(core, "_ctx_state", state)
    assert core._ctx_comment_block(object(), PROJ) is None


def test_an_empty_card_has_no_key_in_the_reply():
    c = _warmed([_ctx_row(1, "ready", card(direction="", red_lines=[]))])
    assert core._ctx_state(c, PROJ)["status"] == "ready", "卡本身是合格的"
    assert "project_card" not in _call(c)


def test_a_failed_read_does_not_break_comments_for(monkeypatch, caplog):
    c = _warmed([_ctx_row(1, "ready", card())])
    base = _call(c)
    caplog.set_level(logging.DEBUG)

    def boom(*a, **k):
        raise RuntimeError("connection reset " + CARD_MARK)

    monkeypatch.setattr(store, "current_context", boom)
    out = _call(c)
    assert "project_card" not in out and _without_card(base) == out
    monkeypatch.setattr(core, "_ctx_state", boom)
    out = _call(c)
    assert "project_card" not in out and _without_card(base) == out
    assert "comments_for project card skipped (RuntimeError)" in caplog.text
    assert CARD_MARK not in caplog.text, "只记异常类型"


def test_no_forbidden_words_and_the_protocol_does_not_move():
    c = _warmed([_ctx_row(1, "ready", card())])
    out = _call(c)
    text = json.dumps(out, ensure_ascii=False)
    for word in FORBIDDEN_WORDS:
        assert word not in text
        assert word not in core.COMMENT_CARD_NOTE
    assert tools.protocol_text()[1] == PINNED_PROTOCOL_VERSION


def test_the_tool_description_says_when_project_card_is_there():
    doc = tools.TOOLS["comments_for"][0].__doc__ or ""
    assert "project_card" in doc
    line = next(x for x in doc.splitlines() if "project_card" in x)
    for word in FORBIDDEN_WORDS:
        assert word not in line
