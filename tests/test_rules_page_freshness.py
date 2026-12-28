"""规定页顶上「多久没更新」那一行(2026-12-11, docs/deskcore.md §3.54)。

钉住:
  1. 读库那一步(core.rules_page_data 的 ``freshness``): 团队规则最后新记取本项目、团队层、现在在用(生效中 / 方向不符)的
     规则里最晚的 created_at, 按北京日期(个人规则、所有项目通用的、试用的、停着的不算); 合并同一条规则不挪日子; 一条
     都没有是 None; 几天前按北京日算; 共享基线看项目行上的 calibration_notes(那一列不在就不给这一项); 背景卡看有没有一版
     ready(退掉的、攒着的、失败的不算), 读挂了 / 表没建 / 慢了 / 截止过了是 None, 日志里没有报错原文; 整个算挂了是
     ``{"error": True}``, 页面照出; 只读不写;
  2. 页面(12-22 重排, TV D-277): 页头右边只写缺的、旧的、没读到的 —— 过了 30 天没新记标黄(30 天整不标)、没有项目底稿、
     没读到的标黄, 都正常一个字不写; 整行收在页尾默认关着的「口径和怎么改」里, 读法同例句; 不带 ``freshness`` 的页面数据
     两处都不出; 字都转义; 新字过 FORBIDDEN;
  2a. 2026-12-13(WD-4): 本周方向原来写死「还没接上」, 现在只在这一页的团队规则里有一条在用的、以「评论区：本周方向」开头
     的规则时写「本周方向：见团队规则里「评论区：本周方向」那条」, 没有就不出这一段(不另读库); 背景卡进简报的开关关着时那一段写「背景卡：还没给写手
     打开」, 不写「有」, 开着照旧有 / 没有; 「共享基线」改叫「项目底稿（共享基线）」; 页面上哪里都没有「还没接上」; 12-22 起那条规则提到它那一块的第一条、
     底色不一样, 页头不再写「见哪条」;
  3. 别处一个字没动: 工具说明、MCP 入参、``protocol_version``, my_rules 的回包不多键;
  4. 路由: 页面照常 200 带这一行, 整个算挂了也 200、别的照出。
所有文本都是合成的。
"""
from __future__ import annotations

import hashlib
import html
import inspect
import json
import logging
import re
import time
from datetime import datetime, timezone

import pytest

import db as aw_db
from deskcore import core, store, tools, viewpage
from tests.fakes import FakeClient
from tests.test_mcp_surface_v1 import PINNED_PROTOCOL_VERSION, pinned_description
from tests.test_viewpage import _Doc
from tests.test_writer_facing_text import FORBIDDEN

ME = "44444444-4444-4444-8444-444444444444"
PROJ = "aaaaaaaa-0000-4000-8000-0000000000f1"           # 示例项目丁(产品向)
PROJ_ELSE = "aaaaaaaa-0000-4000-8000-0000000000f2"      # 同一个 owner 的另一个项目
EXP = 1_900_000_000
NOW = datetime(2026, 12, 11, 4, 0, tzinfo=timezone.utc)  # 北京 12-11 12:00
SECRET_DETAIL = "合成规则第九条的原文不该进日志"


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    monkeypatch.setattr(core, "_utcnow", lambda: NOW)
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)
    monkeypatch.delenv(core.CONTEXT_CARD_ENV, raising=False)         # 背景卡进简报的开关: 默认关, 不受机器上的环境变量影响


def _rule(i: int, created_at: str, **kw) -> dict:
    row = {"id": f"{i:08x}-2222-4222-8222-{i:012x}", "content": f"合成规则第{i}条", "severity": "soft",
           "scope": "project", "project_id": PROJ, "user_id": ME, "status": "confirmed", "memory_type": "rule",
           "muted_until": None, "rule_kind": None, "rule_payload": None, "created_at": created_at, "frequency": 1,
           "applicability": None, "embedding": [0.1], "source_feedback": "deskcore", "layer": "team"}
    row.update(kw)
    return row


def _db(rules=(), contexts=(), make=FakeClient, **project) -> FakeClient:
    proj = {"id": PROJ, "name": "示例项目丁-产品向", "owner_id": ME, "system_prompt": "示例总要求",
            "calibration_notes": "示例共享基线第一条"}
    proj.update(project)
    return make(rows={"projects": [proj, {"id": PROJ_ELSE, "name": "示例项目戊", "owner_id": ME}],
                      "memories": list(rules), "project_context": list(contexts)})


def _fresh(db, **kw) -> dict:
    return core.rules_page_data(db, PROJ, EXP, **kw)["freshness"]


def _html(db, **kw) -> str:
    return viewpage.render_rules(core.rules_page_data(db, PROJ, EXP, **kw), "n0nce")


def _line(out: str) -> str:
    """那一整行的字(没有就是空串): 12-22 起收在页尾的「口径和怎么改」里(TV D-277)。"""
    m = re.search(r"<dd class=\"fresh\">(.*?)</dd>", out, re.S)
    return "".join(t for _tag, t in _Doc(m.group(0)).text) if m else ""


def _issues(out: str) -> list[tuple[str, bool]]:
    """页头右边那几格: (字, 标没标黄)。只写缺的、旧的、没读到的。"""
    head = out.split("</header>", 1)[0].split("<header", 1)[1]
    return [(html.unescape(t), cls == "stale") for cls, t in re.findall(r"<span class=\"(stale|lack)\">(.*?)</span>", head)]


def _stale(out: str) -> list[str]:
    return [t for t, amber in _issues(out) if amber]


# ── 1. 读库那一步 ─────────────────────────────────────────────────────────────────────────────────

def test_the_latest_active_team_rule_of_this_project_sets_the_date():
    db = _db([
        _rule(1, "2026-08-01T03:00:00+00:00"),
        _rule(2, "2026-09-06T17:30:00+00:00"),                                  # 北京 09-07 01:30
        _rule(3, "2026-12-01T03:00:00+00:00", layer="personal"),                # 个人规则不算
        _rule(4, "2026-12-02T03:00:00+00:00", scope="global", project_id=None),  # 所有项目通用的不算
        _rule(5, "2026-12-03T03:00:00+00:00", status="candidate"),              # 试用的不算
        _rule(6, "2026-12-04T03:00:00+00:00", muted_until="2099-01-01T00:00:00+00:00"),   # 停着的不算
        _rule(7, "2026-12-05T03:00:00+00:00", project_id=PROJ_ELSE),            # 别的项目的不算
    ])
    for viewer in (None, ME):                                                   # v2(只看团队)和带写手的页面一样
        got = _fresh(db, viewer_user_id=viewer)
        assert got == {"team_rule_last_added": "2026-09-07", "days_since": 95, "has_shared_baseline": True,
                       "has_background_card": False, "card_in_brief": False}, viewer
        assert "weekly_direction" not in got, "团队规则里没有「评论区：本周方向」那条: 不给这一项(12-13 前写死「还没接上」)"


def test_a_rule_for_the_other_direction_still_counts_and_an_expired_mute_counts_again():
    db = _db([_rule(1, "2026-10-01T03:00:00+00:00"),
              _rule(2, "2026-11-20T03:00:00+00:00", applicability="流量向"),      # 方向不符: 还在用
              _rule(3, "2026-11-25T03:00:00+00:00", muted_until="2026-12-01T00:00:00+00:00")])   # 停到昨天以前: 在用
    page = core.rules_page_data(db, PROJ, EXP)
    assert {r["content"]: r["state"] for r in page["rules"]}["合成规则第2条"] == "方向不符"
    assert page["freshness"]["team_rule_last_added"] == "2026-11-25" and page["freshness"]["days_since"] == 16


def test_merging_the_same_rule_again_does_not_move_the_date():
    db = _db([_rule(1, "2026-09-06T17:30:00+00:00", content="合成的团队规则：标题不写感叹号")])
    before = _fresh(db)
    merged = aw_db.upsert_memory(db, user_id=ME, scope="project", content="合成的团队规则：标题不写感叹号",
                                 source_feedback="deskcore", project_id=PROJ, force_confirmed=True, layer="team")
    assert merged["frequency"] == 2 and len(db.rows["memories"]) == 1, "是合并, 不是新记一条"
    assert _fresh(db) == before and before["team_rule_last_added"] == "2026-09-07"


def test_days_are_counted_on_beijing_dates():
    # 北京 12-10 23:59 录的 → 1 天前; 北京 12-11 00:01 录的 → 今天
    assert _fresh(_db([_rule(1, "2026-12-10T15:59:00+00:00")]))["days_since"] == 1
    got = _fresh(_db([_rule(1, "2026-12-10T16:01:00+00:00")]))
    assert got["team_rule_last_added"] == "2026-12-11" and got["days_since"] == 0
    # 时钟偏了、录入时刻在「现在」之后: 不出负数
    assert _fresh(_db([_rule(1, "2026-12-12T03:00:00+00:00")]))["days_since"] == 0
    # 解析不了的那条不算, 不出错
    assert _fresh(_db([_rule(1, "不是时间"), _rule(2, "2026-11-11T03:00:00+00:00")]))["days_since"] == 30


def test_no_active_team_rule_means_none():
    for rules in ([], [_rule(1, "2026-12-01T03:00:00+00:00", layer="personal"),
                       _rule(2, "2026-12-01T03:00:00+00:00", status="candidate")]):
        got = _fresh(_db(rules), viewer_user_id=ME)
        assert got["team_rule_last_added"] is None and got["days_since"] is None


def test_the_shared_baseline_is_the_projects_calibration_notes():
    assert _fresh(_db())["has_shared_baseline"] is True
    for empty in ("", "   \n ", None):
        assert _fresh(_db(calibration_notes=empty))["has_shared_baseline"] is False
    db = _db()
    db.rows["projects"][0].pop("calibration_notes")
    got = _fresh(db)
    assert "has_shared_baseline" not in got, "项目行上没有这一列就不给, 不编一个"
    assert "共享基线" not in _line(_html(db)) and "项目底稿" not in _line(_html(db))


def test_the_background_card_counts_only_a_ready_version():
    ready = {"id": "cccccccc-0000-4000-8000-000000000001", "project_id": PROJ, "version": 2, "status": "ready"}
    others = [{"id": f"cccccccc-0000-4000-8000-00000000001{k}", "project_id": PROJ, "version": k, "status": s}
              for k, s in enumerate(("retired", "pending", "building", "failed"))]
    elsewhere = dict(ready, id="cccccccc-0000-4000-8000-000000000099", project_id=PROJ_ELSE)
    assert _fresh(_db(contexts=[ready] + others))["has_background_card"] is True
    assert _fresh(_db(contexts=others + [elsewhere]))["has_background_card"] is False
    db = _db(contexts=[ready])
    assert store.context_ready_exists(db, PROJ) is True
    (call,) = [c for c in db.calls if c["table"] == "project_context"]
    assert call["op"] == "select" and call["cols"] == "id", "只取 id, 不碰卡和资料"
    assert call["filters"] == [("eq", "project_id", PROJ), ("eq", "status", "ready")] and call["range"] == (0, 0)


def _raise(message: str, code: str | None = None):
    def boom(*_a, **_k):
        exc = RuntimeError(message)
        if code:
            exc.code = code
        raise exc
    return boom


@pytest.mark.parametrize("message,code,why", [
    ("PGRST205 Could not find the table 'autowriter.project_context' in the schema cache", "PGRST205", "表还没建"),
    (f"permission denied DETAIL: Failing row contains ({SECRET_DETAIL})", "42501", "读失败"),
    (f"connection reset while reading {SECRET_DETAIL}", None, "读失败"),
])
def test_a_failed_card_read_is_none_and_the_log_has_no_detail(monkeypatch, caplog, message, code, why):
    monkeypatch.setenv(core.CONTEXT_CARD_ENV, "1")                  # 开关开着才写有 / 没有 / 这次没读到(WD-4)
    monkeypatch.setattr(store, "context_row", _raise(message, code))
    db = _db([_rule(1, "2026-09-06T17:30:00+00:00")])
    with caplog.at_level(logging.WARNING):
        page = core.rules_page_data(db, PROJ, EXP)
    assert page["freshness"]["has_background_card"] is None
    assert page["freshness"]["team_rule_last_added"] == "2026-09-07", "别的几样照给"
    assert [r["content"] for r in page["rules"]] == ["合成规则第1条"], "页面照出"
    logs = [r.getMessage() for r in caplog.records if "背景卡" in r.getMessage()]
    assert len(logs) == 1 and why in logs[0] and f"project={PROJ[:8]}" in logs[0]
    assert all(SECRET_DETAIL not in r.getMessage() and PROJ not in r.getMessage() for r in caplog.records)
    out = viewpage.render_rules(page, "n")
    assert "背景卡：这次没读到" in _line(out) and ("背景卡这次没读到", True) in _issues(out)


class _SlowCard(FakeClient):
    """读 project_context 那一次卡 ``delay`` 秒(在工作线程里)。"""

    def __init__(self, *, delay: float = 1.0, **kw):
        super().__init__(**kw)
        self.delay = delay

    def _execute(self, q):
        if q.table_name == "project_context":
            time.sleep(self.delay)
        return super()._execute(q)


def test_a_slow_card_read_is_dropped_at_the_budget(monkeypatch, caplog):
    monkeypatch.setattr(core, "RULES_PAGE_FRESH_BUDGET_SEC", 0.2)
    db = _db([_rule(1, "2026-09-06T17:30:00+00:00")], make=lambda **kw: _SlowCard(delay=1.0, **kw))
    t0 = time.monotonic()
    with caplog.at_level(logging.WARNING):
        page = core.rules_page_data(db, PROJ, EXP)
    assert time.monotonic() - t0 < 0.9, "到点就不等"
    assert page["freshness"]["has_background_card"] is None
    assert any("背景卡那一读到点没读完" in r.getMessage() for r in caplog.records)
    assert page["rules"][0]["use"]["next"] in ("carried", "unread"), "「用没用上」照常往下走"
    time.sleep(1.1)                                         # 放下的那个线程收场


def test_no_card_read_once_the_page_deadline_has_passed():
    db = _db([_rule(1, "2026-09-06T17:30:00+00:00")])
    page = core.rules_page_data(db, PROJ, EXP, deadline=time.monotonic() - 1)
    assert page["freshness"]["has_background_card"] is None
    assert page["freshness"]["team_rule_last_added"] == "2026-09-07", "不用另读的几样照给"
    assert not [c for c in db.calls if c["table"] == "project_context"], "截止已过就不发"


def test_a_total_failure_is_an_error_flag_and_the_page_still_renders(monkeypatch, caplog):
    monkeypatch.setattr(core, "_rules_page_last_added", _raise(f"boom {SECRET_DETAIL}"))
    db = _db([_rule(1, "2026-09-06T17:30:00+00:00")])
    with caplog.at_level(logging.WARNING):
        page = core.rules_page_data(db, PROJ, EXP)
    assert page["freshness"] == {"error": True}
    assert [r["content"] for r in page["rules"]] == ["合成规则第1条"] and page["baseline"]["chars"] == 5
    assert all(SECRET_DETAIL not in r.getMessage() for r in caplog.records)
    out = viewpage.render_rules(page, "n")
    assert _line(out) == viewpage.FRESH_ERROR and _issues(out) == [(viewpage.FRESH_ERROR, True)]
    words = "".join(t for tag, t in _Doc(out).text if tag not in ("style", "title"))
    for must in ("硬约束—", "软规则1", "合成规则第1条", "这个项目没有交付模板", "项目总要求"):
        assert must in words, must


def test_the_page_still_only_reads():
    db = _db([_rule(1, "2026-09-06T17:30:00+00:00")], contexts=[
        {"id": "cccccccc-0000-4000-8000-000000000001", "project_id": PROJ, "version": 1, "status": "ready"}])
    core.rules_page_data(db, PROJ, EXP, viewer_user_id=ME)
    assert {c["op"] for c in db.calls} == {"select"} and not db.rpc_calls
    assert sum(1 for c in db.calls if c["table"] == "project_context") == 1, "背景卡只多读这一次"


# ── 2. 页面 ──────────────────────────────────────────────────────────────────────────────────────

def test_the_line_reads_like_the_example_and_the_header_says_only_what_is_off():
    out = _html(_db([_rule(1, "2026-09-06T17:30:00+00:00")]))
    assert _line(out) == "团队规则最后新记：约 09-07（95 天前） · 项目底稿（共享基线）：有 · 背景卡：还没给写手打开"
    assert _issues(out) == [("团队规则 95 天没新记", True)], "过了 30 天标黄; 有底稿、有总要求的不写"
    assert "还没接上" not in out
    assert out.index("<details class=\"more\">") < out.index("<dd class=\"fresh\">"), "整行在页尾"
    css = out.split("<style", 1)[1].split("</style>", 1)[0]
    assert "\n.stale{" in css and "--warn-bg" in css and "--warn:" in css


def test_a_healthy_project_has_an_empty_corner(monkeypatch):
    monkeypatch.setenv(core.CONTEXT_CARD_ENV, "1")
    ready = {"id": "cccccccc-0000-4000-8000-000000000001", "project_id": PROJ, "version": 2, "status": "ready"}
    out = _html(_db([_rule(1, "2026-12-10T03:00:00+00:00")], contexts=[ready]))
    assert _issues(out) == [] and "团队规则最后新记：约 12-10（1 天前）" in _line(out)


def test_thirty_days_is_not_yellow_and_thirty_one_is():
    assert _stale(_html(_db([_rule(1, "2026-11-11T03:00:00+00:00")]))) == []                      # 30 天
    assert _stale(_html(_db([_rule(1, "2026-11-10T03:00:00+00:00")]))) == ["团队规则 31 天没新记"]
    assert "（今天）" in _line(_html(_db([_rule(1, "2026-12-11T01:00:00+00:00")])))


def test_no_rules_says_so_and_nothing_is_yellow():
    out = _html(_db(calibration_notes=""))
    assert _line(out) == "团队规则最后新记：还没有 · 项目底稿（共享基线）：没有 · 背景卡：还没给写手打开"
    assert _issues(out) == [("没有项目底稿", False)], "一条规则都没有的, 下面那一块自己说了, 这里不再说一遍"
    # 只有个人规则: 这时才在页头说还没有团队规则
    only_mine = _html(_db([_rule(1, "2026-12-01T03:00:00+00:00", layer="personal")]), viewer_user_id=ME)
    assert _issues(only_mine) == [("还没有团队规则", False)]


def test_the_line_from_page_data_alone():
    """viewpage 只看 ``freshness`` 那几样: 不是今年的写全日期; 天数不对就不说几天前、不标黄; 日期读不出来照实说。"""
    def line(**fresh):
        page = {"project": "示例项目丁", "expires_at": EXP, "rules": [], "tags": None, "comments": [],
                "baseline": {"chars": 0}, "freshness": fresh}
        out = viewpage.render_rules(page, "n")
        return _line(out), _stale(out)
    assert line(team_rule_last_added="2025-12-20", days_since=356, has_background_card=True) == (
        "团队规则最后新记：约 2025-12-20（356 天前） · 背景卡：有", ["团队规则 356 天没新记"])
    assert line(team_rule_last_added="2026-09-07", days_since=None) == (
        "团队规则最后新记：约 2026-09-07 · 背景卡：这次没读到", ["背景卡这次没读到"])
    assert line(team_rule_last_added="2026-09-07", days_since=True, has_background_card=True)[1] == []
    got = line(team_rule_last_added="不是日期", days_since=3, has_background_card=True)
    assert got[0].startswith("团队规则最后新记：这次没读到") and got[1] == ["团队规则哪天新记的, 这次没读到"]
    assert line(error=True) == (viewpage.FRESH_ERROR, [viewpage.FRESH_ERROR])
    assert line(has_background_card=["怪值"], has_shared_baseline="怪值")[0] == (
        "团队规则最后新记：还没有 · 项目底稿（共享基线）：这次没读到 · 背景卡：这次没读到")
    # 开关(WD-4): 明说关着(False)才写「还没给写手打开」, 卡有没有、读没读到都一样; 开着、没有这一项、怪值照旧有 / 没有
    for card in (True, False, None):
        assert line(has_background_card=card, card_in_brief=False)[0] == "团队规则最后新记：还没有 · 背景卡：还没给写手打开"
    assert line(has_background_card=True, card_in_brief=True)[0] == "团队规则最后新记：还没有 · 背景卡：有"
    assert line(has_background_card=False, card_in_brief=True)[0] == "团队规则最后新记：还没有 · 背景卡：没有"
    assert line(has_background_card=True, card_in_brief="怪值")[0] == "团队规则最后新记：还没有 · 背景卡：有"


def test_the_direction_text_is_escaped():
    """第 11 步以后这一格会放策略写的字: 现在就转义。"""
    page = {"project": "示例项目丁", "rules": [], "freshness": {
        "team_rule_last_added": None, "days_since": None, "has_background_card": False,
        "weekly_direction": "<script>alert(1)</script>"}}
    out = viewpage.render_rules(page, "n")
    assert "<script>alert(1)</script>" not in out and "本周方向：<script>alert(1)</script>" in _line(out)
    assert ("本周方向：<script>alert(1)</script>", False) in _issues(out), "不在规则里的方向: 页头照数据写出来"
    assert not _Doc(out).named("script")


def test_page_data_without_freshness_has_no_line_and_no_extra_css():
    page = core.rules_page_data(_db([_rule(1, "2026-09-06T17:30:00+00:00")]), PROJ, EXP)
    page.pop("freshness")
    out = viewpage.render_rules(page, "n")
    assert "class=\"fresh\"" not in out and _issues(out) == []


def test_the_v4_page_shows_the_line_too():
    page = core.rules_page_data(_db([_rule(1, "2026-09-06T17:30:00+00:00")]), PROJ, EXP)
    page["edit"] = {"result": None, "mute_until": "2027-03-11T04:00:00+00:00"}
    page["recent"] = {"unread": False, "rows": []}
    out = viewpage.render_rules(page, "n")
    assert _line(out).startswith("团队规则最后新记：约 09-07") and viewpage._RULES_EDIT_CSS in out
    assert ("团队规则 95 天没新记", True) in _issues(out)


def test_new_words_pass_the_forbidden_list():
    words = [viewpage.FRESH_LAST, viewpage.FRESH_NONE, viewpage.FRESH_TODAY, viewpage.FRESH_BASELINE,
             viewpage.FRESH_CARD, viewpage.FRESH_CARD_OFF, viewpage.FRESH_DIRECTION, viewpage.FRESH_UNREAD,
             viewpage.FRESH_ERROR, core.RULES_PAGE_WEEKLY_DIRECTION, *core.RULES_PAGE_WEEKLY_RULE_HEADS]
    for t in words:
        assert not [f for f in FORBIDDEN if f in t], t
        assert not re.search(r"(?<!其)[他她]", t), t
        assert "期" not in t and not [f for f in ("SQL", "RPC", "project_context", "calibration") if f in t], t


# ── 2a. 2026-12-13(WD-4): 本周方向、背景卡的开关 ───────────────────────────────────────────────────────

WEEKLY = "评论区：本周方向：示例方向第一条, 评论多聊使用场景"
READY = {"id": "cccccccc-0000-4000-8000-000000000001", "project_id": PROJ, "version": 2, "status": "ready"}


def test_weekly_direction_points_to_the_team_rule_only_when_there_is_one():
    plain = _db([_rule(1, "2026-09-06T17:30:00+00:00")])
    assert "weekly_direction" not in _fresh(plain)
    out = _html(plain)
    assert "本周方向" not in _line(out) and "还没接上" not in out, "没有那条就不出这一段"
    db = _db([_rule(1, "2026-09-06T17:30:00+00:00"), _rule(2, "2026-12-01T03:00:00+00:00", content=WEEKLY)])
    for viewer in (None, ME):                                                   # v2(只看团队)和带写手的页面一样
        assert _fresh(db, viewer_user_id=viewer)["weekly_direction"] == core.RULES_PAGE_WEEKLY_DIRECTION, viewer
        out = _html(db, viewer_user_id=viewer)
        assert _line(out).endswith(" · 本周方向：" + core.RULES_PAGE_WEEKLY_DIRECTION) and "还没接上" not in out
        assert "本周方向" not in "".join(t for t, _amber in _issues(out)), "页头不写「见哪条」"
        first = out.split("<article class=\"", 2)
        assert first[1].startswith("rule week\"") and WEEKLY in first[1] and "rule week" not in first[2], "提到第一条、底色不一样"
    # 开头有空白的、半角冒号的、方向不符(还在用)的、所有项目通用的团队规则也认
    for content, kw in ((" \n" + WEEKLY, {}), ("评论区:本周方向：示例方向第二条", {}), (WEEKLY, {"applicability": "流量向"}),
                        (WEEKLY, {"scope": "global", "project_id": None})):
        got = _fresh(_db([_rule(2, "2026-12-01T03:00:00+00:00", content=content, **kw)]))
        assert got["weekly_direction"] == core.RULES_PAGE_WEEKLY_DIRECTION, (content, kw)


@pytest.mark.parametrize("kw", [
    {"layer": "personal"},                                               # 个人规则不算
    {"status": "candidate"},                                             # 试用的不算
    {"muted_until": "2099-01-01T00:00:00+00:00"},                        # 停着的不算
    {"content": "示例规则：评论区：本周方向不在开头的不算"},
    {"content": "评论区：本周热点"},                                       # 开头不一样的不算
    {"project_id": PROJ_ELSE},                                           # 别的项目的不算
])
def test_weekly_direction_is_left_out_for_rules_that_do_not_count(kw):
    row = _rule(2, "2026-12-01T03:00:00+00:00", content=WEEKLY)
    row.update(kw)
    db = _db([row])
    for viewer in (None, ME):
        assert "weekly_direction" not in _fresh(db, viewer_user_id=viewer), (kw, viewer)
        out = _html(db, viewer_user_id=viewer)
        assert "本周方向" not in _line(out) and "还没接上" not in out


def test_a_direction_kept_on_the_card_is_not_announced_in_the_header():
    page = {"project": "示例项目丁", "rules": [], "freshness": {
        "team_rule_last_added": None, "days_since": None, "has_background_card": True,
        "weekly_direction": core.RULES_PAGE_WEEKLY_CARD_DIRECTION}}
    out = viewpage.render_rules(page, "n")
    assert viewpage.WEEKLY_IN_CARD == core.RULES_PAGE_WEEKLY_CARD_DIRECTION
    assert _issues(out) == [] and _line(out).endswith(" · 本周方向：" + viewpage.WEEKLY_CARD_NOT_HERE)
    assert "见本页" not in out, "只读的页面上没有背景卡, 别让人在这一页上找"


def test_the_page_and_the_ledger_agree_on_which_rule_is_the_weekly_one():
    assert viewpage.WEEKLY_RULE_HEADS == core.RULES_PAGE_WEEKLY_RULE_HEADS, "viewpage 不 import core, 开头两边各写一份"


def test_weekly_direction_needs_no_extra_read():
    plain = _db([_rule(1, "2026-09-06T17:30:00+00:00"), _rule(2, "2026-12-01T03:00:00+00:00")])
    weekly = _db([_rule(1, "2026-09-06T17:30:00+00:00"), _rule(2, "2026-12-01T03:00:00+00:00", content=WEEKLY)])
    assert "weekly_direction" not in _fresh(plain) and _fresh(weekly)["weekly_direction"] == core.RULES_PAGE_WEEKLY_DIRECTION
    shape = lambda db: [(c["table"], c["op"]) for c in db.calls]          # noqa: E731
    assert shape(plain) == shape(weekly) and {op for _t, op in shape(weekly)} == {"select"}, "用的是本来就读到的那份台账"


def test_with_the_card_switch_off_the_card_part_says_it_is_not_open_to_writers_yet(monkeypatch):
    assert core.context_card_on() is False
    for contexts in ([READY], []):
        db = _db([_rule(1, "2026-09-06T17:30:00+00:00")], contexts=contexts)
        got = _fresh(db)
        assert got["card_in_brief"] is False and got["has_background_card"] is bool(contexts), "卡照样读, 只是页面不写有"
        line = _line(_html(db))
        assert line.endswith(" · 背景卡：还没给写手打开"), line
        assert "背景卡：有" not in line and "背景卡：没有" not in line
    for off in ("0", "off", "false", "no"):                               # 开关怎么关都一样
        monkeypatch.setenv(core.CONTEXT_CARD_ENV, off)
        assert _line(_html(_db(contexts=[READY]))).endswith(" · 背景卡：还没给写手打开"), off
    monkeypatch.setenv(core.CONTEXT_CARD_ENV, "1")
    got = _fresh(_db(contexts=[READY]))
    assert got["card_in_brief"] is True and got["has_background_card"] is True
    assert _line(_html(_db(contexts=[READY]))).endswith(" · 背景卡：有")
    assert _line(_html(_db())).endswith(" · 背景卡：没有")


# ── 3. 别处一个字没动 ─────────────────────────────────────────────────────────────────────────────

# b3f3f78(这一步开始前)MCP 入参的 sha256; 之后新加的工具不比。工具说明的文字 2026-12-22(§3.64)整份压短过, 从那以后只在
# tests/golden/mcp_surface_v1.json 里钉一份, 这里不另抄。2026-12-28(§3.68)重钉过一次: 只有 record_edit 变了, 而且只放宽 ——
# 原来必填的四段正文可以不给(只记评论时), 多 ai_comments / my_comments 两个可选的; 老插件照原来那样调还是对的。
# 同一天(§3.69)又一次: 只有 set_rule_state 多一个可选的 project_id。
_MCP_SCHEMAS_SHA256 = "9a5a8dd91a682e1d959918b4637f52364af581e5c41cde7af160455b3fca4ccf"


_LATER_TOOLS = ("domain_knowledge",)


def test_tool_descriptions_and_protocol_version_match_the_snapshot():
    for name, (fn, _who) in tools.TOOLS.items():
        sha = hashlib.sha256(inspect.cleandoc(fn.__doc__ or "").encode("utf-8")).hexdigest()
        assert sha == pinned_description(name), name
    assert tools.protocol_text()[1] == PINNED_PROTOCOL_VERSION


def test_the_mcp_input_schemas_did_not_change():
    anyio = pytest.importorskip("anyio")
    pytest.importorskip("fastapi")
    pytest.importorskip("mcp")
    import deskcore.app as A
    assert A._mcp is not None
    listed = anyio.run(A._mcp.list_tools)
    blob = json.dumps({t.name: t.inputSchema for t in listed if t.name not in _LATER_TOOLS}, sort_keys=True,
                      ensure_ascii=False)
    assert hashlib.sha256(blob.encode("utf-8")).hexdigest() == _MCP_SCHEMAS_SHA256
    assert all(t.description == tools.TOOLS[t.name][0].__doc__.strip() for t in listed)


def test_my_rules_reply_has_no_new_keys():
    out = core.my_rules(_db([_rule(1, "2026-09-06T17:30:00+00:00")]), PROJ, user_id=ME)
    assert "freshness" not in out and not any("freshness" in r for r in out["rules"])
    assert set(out) <= {"project_id", "project_name", "project_direction", "rules", "counts", "actions", "state_note",
                        "note_missing_embedding", "page", "page_next_step"}


# ── 4. 路由 ──────────────────────────────────────────────────────────────────────────────────────

def test_the_route_shows_the_line_and_a_total_failure_still_answers_200(monkeypatch):
    testclient = pytest.importorskip("fastapi.testclient")
    import deskcore.app as A
    deadline = time.monotonic() + 5                        # 别的用例故意留在后台的读先等它退
    while A._view_inflight and time.monotonic() < deadline:
        time.sleep(0.02)
    secret = "xianbian-de-xinxian-miyao-0005"              # 现编的
    monkeypatch.setenv("DESKCORE_VIEW_SECRET", secret)
    monkeypatch.setenv("DESKCORE_PUBLIC_URL", "https://desk.example.com")
    monkeypatch.delenv("DESKCORE_VIEW_PAGE", raising=False)
    monkeypatch.delenv("RAILWAY_PUBLIC_DOMAIN", raising=False)
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps({"k-shili-xinxian-0123456789FAKE": {"user_id": ME, "name": "示例写手"}},
                                                   ensure_ascii=False))
    db = _db([_rule(1, "2026-09-06T17:30:00+00:00")])
    monkeypatch.setattr(A, "_view_client", lambda: db)
    http = testclient.TestClient(A.app, raise_server_exceptions=False)
    token = viewpage.make_rules_token(PROJ, int(time.time()) + 3600, viewpage.derive_key(secret))
    r = http.get(f"/v/{token}")
    assert r.status_code == 200 and _line(r.text).startswith("团队规则最后新记：约 09-07（95 天前）")
    assert "背景卡：还没给写手打开" in _line(r.text) and "还没接上" not in r.text
    assert {c["op"] for c in db.calls} == {"select"}
    monkeypatch.setattr(core, "_rules_page_last_added", _raise("boom"))
    r = http.get(f"/v/{token}")
    assert r.status_code == 200 and _line(r.text) == viewpage.FRESH_ERROR and "合成规则第1条" in r.text

