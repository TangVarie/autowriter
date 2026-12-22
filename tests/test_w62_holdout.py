"""W-62 ②(D-188): 北京日单号给、双号不给经验卡和已验证规律; 每批记下给了什么、连版本(docs/deskcore.md §3.44)。

钉的是:
  · 分组只看北京日期的「日」: 单号 give、双号 withhold、开关关着 off; 边界是 UTC 16:00, 31 号接 1 号连着两天都给;
  · 双号那天(馆员配好了): 照常向馆员发同一份请求(探索臂标记一样、照样登记成「正在跑的选卡」), 但一秒都不等, 交出去的是
    空的那一份 —— status 还是协议列的五种之一(empty), detail 一句「照常写」, 没有规律、投流那句、封面那句, 也不读 TV 的
    封面表; borrow_lessons 一样; 规则、P0 / P1、最近标题和单号那天一样;
  · 单号那天 / 开关关着: 回包和上线之前一字不差; 馆员没配: 照旧 not_configured;
  · 存档: 只在 lesson_exposure 里多 holdout / card_v / pattern_v / rules, 顶层键不多一个; 指标那一行记 withheld;
  · 组在调用开头定一次: 等选卡的时候过了北京 0 点, 回包和记下的组都还是开头那一组; 跨 0 点的两次调用并到同一次选卡上,
    谁也不取消谁、给的那一方照样拿到卡;
  · 双号那天选卡已经回来了(并到一次跑完的上)也照样换成空的那一份;
  · 跨北京 0 点的 12 小时里两组都有(不只看最后两次) → mixed; 双号那天接着单号那一场补借(carry)的, 规律条数照旧取大的;
    重启过、之后没再借 → null; 之后又借过、重启丢掉的那一段伸进另一组的日子 → mixed(同一天的不标); 底稿转正的 batch
    带着 holdout; 单号那天真的超时、到点时已过 0 点, 照样 WARNING;
  · 卡和规律的版本只跟内容走(馆员每次现写的批注、投流那句、外部卡天天变的数不算); 规则版本跟规则原文走, 原文不进库;
  · 飞轮分臂一点不动(W-31 的纠正 / 核对不了在双号那天照旧);
  · 没接 TV 的项目(D-188 补, 12-01; 文件末尾那一段): 单号双号都照常给, 组记 unmapped(曝光、留痕、check_rules 都是), 回包和
    开关关着一字不差; 接没接进程里记 10 分钟、读挂了不记; 认不出接没接照单双号; 重启不让它变成 mixed, 12 小时里接上了才 mixed;
    开关关着不问。接了 TV 的项目(上面那些用例的项目, TV_MAP)和原来一字不差;
  · 留痕里借卡那一块 {st, n, err}: 只有整数和固定的词, 出错的码不进回包; 曝光的 card_rel 和 cards / card_v 一一对上、不算进版本。

【被禁止的形态】(STEP 12 的 ② 那几条): 回包里出现协议之外的 status; flywheel_arm 被换成组名; batches.params 多出顶层键;
双号回包里有单号那天没有的键、或者带着卡和规律的 id; 回包里出现单号 / 双号 / 对照 / 留组 / holdout / withheld / w62;
本文件里出现 UUID 形状的串。

全部是合成数据(卡、规律、规则、调校笔记都是带记号的假文字)。
"""

from __future__ import annotations

import concurrent.futures as cf
import contextlib
import json
import logging
import pathlib
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

import config
import librarian_client as lib
from deskcore import calllog, core, priors, readernums, store, tools
from tests.fakes import FakeClient
from tests.test_flywheel_arm import ME, PID, _commit_out
from tests.test_mcp_surface_v1 import PINNED_PROTOCOL_VERSION
from tests.test_open_project_borrow_budget import _DeadPool

# 北京 2026-12-07 是单号(give), 12-08 是双号(withhold)
T_GIVE = datetime(2026, 12, 7, 2, tzinfo=timezone.utc)          # 北京 12-07 10:00
T_WITHHOLD = datetime(2026, 12, 8, 2, tzinfo=timezone.utc)      # 北京 12-08 10:00
STATUSES = {lib.BORROW_BORROWED, lib.BORROW_EMPTY, lib.BORROW_NOT_CONFIGURED, lib.BORROW_TIMEOUT, lib.BORROW_ERROR}
FORBIDDEN_WORDS = ("单号", "双号", "对照", "留组", "holdout", "withheld", "w62")
BODY = ("周末骑了一百公里, 第六十公里的时候腿开始发抖, 补给站的香蕉早就吃完了。"
        "后来在路边小卖部买了两根能量胶, 撑到终点才发现袋子里还剩一根没开。") * 2
TOPIC = {"draft_topic": "周末骑行补给"}

PAID_LINE = "注意: 这篇投过流, 数据不全是内容带来的, 借不借由你判断"
CARDS = [
    {"source_note_id": "fxcard-a", "hook_type": "反差", "structure": "三段", "why_it_worked": f"{PAID_LINE}。CARDMARK甲 开头一句反差",
     "transferable_tactic": "先抛结论", "excerpt": "示例摘录甲", "tier": "爆", "synthetic": False, "external": False,
     "paid_boost": True, "why_relevant": "同品类", "borrow_what": "钩子", "validated_hits": ["结尾问读者"]},
    {"source_note_id": "fxcard-b", "hook_type": "提问", "structure": "清单", "why_it_worked": "CARDMARK乙 提问开头",
     "transferable_tactic": "问读者", "excerpt": "示例摘录乙", "tier": "趴", "synthetic": False, "external": False,
     "paid_boost": False, "why_relevant": "同人群", "borrow_what": "结构", "validated_hits": []},
    {"source_note_id": "fxcard-c", "hook_type": "故事", "structure": "倒叙", "why_it_worked": "CARDMARK丙 倒叙",
     "transferable_tactic": "先给结局", "excerpt": "示例摘录丙", "tier": "爆", "synthetic": True, "external": False,
     "paid_boost": None, "why_relevant": "同场景", "borrow_what": "手法", "validated_hits": []},
]
PATTERNS = [{"id": "fxpat-a", "label": "PATMARK甲 结尾问读者", "instruction": "结尾留一个读者能直接回答的问题。",
             "evidence": "示例"},
            {"id": "fxpat-b", "label": "PATMARK乙 开头给数字", "instruction": "第一句带一个具体的数。", "evidence": "示例"}]
FIXTURE_IDS = ("fxcard", "fxpat", "CARDMARK", "PATMARK")
REAL_ARM = core.flywheel_arm
RULES = [
    {"id": "r62hard01", "content": "RULEMARK甲 正文不写示例绝对化用语", "severity": "hard"},
    {"id": "r62soft01", "content": "RULEMARK乙 语气轻松一点", "severity": "soft"},
    {"id": "r62soft02", "content": "RULEMARK丙 少用感叹号", "severity": "soft"},
]
CALIB = "CALIBMARK甲 段落短一点"


def _mem(r: dict) -> dict:
    return {"id": r["id"], "content": r["content"], "severity": r["severity"], "scope": "project", "project_id": PID,
            "user_id": ME, "status": "confirmed", "memory_type": "rule", "muted_until": None, "rule_kind": None,
            "rule_payload": None, "created_at": "2026-11-01T00:00:00+00:00", "frequency": 1, "applicability": None}


# 这个项目接了 TV(tv_project_map 有一行): 这一份用例钉的都是接了 TV 的项目的单双号(没接的另记 unmapped, 见文件末尾那一段)
TV_MAP = [{"tv_project_id": "FXTV_phase1", "project_id": PID, "ingest_target": True}]


def _client(*, rules=RULES, calibration=CALIB, **rows) -> FakeClient:
    c = FakeClient(rows={"projects": [{"id": PID, "name": "示例项目", "brand": "示例品", "owner_id": ME,
                                       "system_prompt": "你是示例文案", "calibration_notes": calibration,
                                       "tactics": "[]", "custom_roles": [], "default_params": "{}"}],
                         "memories": [_mem(r) for r in rules], "user_calibration_notes": [], "items": [],
                         "versions": [], "batches": [], "draft_fingerprints": [], "draft_snapshots": [],
                         "angle_ledger": [], "style_edits": [], "tv_project_map": [dict(m) for m in TV_MAP], **rows})
    c.rpc_impl["deskcore_commit_fingerprints"] = lambda args: [
        {"idx": i, "status": core.COMMIT_STATUS_INSERTED, "collided_with": None, "detail": None}
        for i in range(len(args.get("_rows") or []))]
    return c


class _Librarian:
    """替身馆员: 记下收到的 brief; ``wait`` 时等放行(``gate``, 最多 3 秒)才回。``state`` 是这次的结局。
    ``shelf``: TV 回包里的 external_shelf(aw#186, TV D-189; None = 老 TV 没说)。``err``: 出错时的 ASCII 码(12-01)。"""

    def __init__(self, *, state=lib.BORROW_BORROWED, cards=CARDS, patterns=PATTERNS, wait=False, raises=False,
                 shelf=None, err=None):
        self.state, self.cards, self.patterns, self.raises = state, list(cards), list(patterns), raises
        self.shelf, self.err = shelf, err
        self.gate, self.started = threading.Event(), threading.Event()
        self.briefs: list[dict] = []
        if not wait:
            self.gate.set()

    def __call__(self, brief, *, status=None):
        self.briefs.append(dict(brief))
        self.started.set()
        self.gate.wait(3)
        if self.raises:
            raise RuntimeError("示例馆员异常")
        cards = [dict(c) for c in self.cards] if self.state == lib.BORROW_BORROWED else []
        if status is not None:
            status.update({"state": self.state, "count": len(cards), "elapsed_ms": 5, "detail": "",
                           "patterns": [] if brief.get("explore") else [dict(p) for p in self.patterns]})
            if self.shelf is not None:
                status["external_shelf"] = self.shelf
            if self.err is not None:
                status["err"] = self.err                # librarian_client 出错时那个 ASCII 码(12-01)
        return cards


_FAKES: list[_Librarian] = []


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    """每条用例: 开关恢复成生产的默认(开), 进程内存里的记录从空的开始, 臂固定成 patterns, 馆员算配好了。"""
    monkeypatch.delenv(core.W62_HOLDOUT_ENV, raising=False)
    monkeypatch.setattr(core, "_borrowed_arms", {})
    monkeypatch.setattr(core, "_patterns_shown", {})
    monkeypatch.setattr(core, "_lessons_shown", {})
    monkeypatch.setattr(core, "_ARMS_SINCE", datetime(2000, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(core, "flywheel_arm", lambda pid, uid, **kw: "patterns")
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)
    monkeypatch.setattr(lib, "configured", lambda: True)
    monkeypatch.setattr(config, "OPEN_PROJECT_BORROW_SEC", 5.0)
    monkeypatch.setattr(config, "BORROW_LESSONS_WAIT_SEC", 5.0)
    yield
    while _FAKES:
        _FAKES.pop().gate.set()                         # 等着放行的选卡线程放掉, 不留到下一条用例


def _librarian(monkeypatch, **kw) -> _Librarian:
    fake = _Librarian(**kw)
    _FAKES.append(fake)
    monkeypatch.setattr(lib, "fetch_flywheel_lessons", fake)
    return fake


def _at(monkeypatch, when: datetime) -> None:
    monkeypatch.setattr(core, "_utcnow", lambda: when)


class _InlinePool:
    """同 conftest 的那个: 发牌先验的预热投递就地跑完。"""

    def submit(self, fn, fut):
        if not fut.set_running_or_notify_cancel():
            return
        try:
            fut.set_result(fn())
        except BaseException as exc:                    # noqa: BLE001
            fut.set_exception(exc)

    def wait_idle(self, timeout: float = 10.0) -> bool:
        return True


def _reset_memory(monkeypatch) -> None:
    """同一条用例里比两次回包之前: 进程内存里的记录和发牌先验的缓存都回到空的(第一次的预热不让第二次的 project_now 变样)。"""
    for name in ("_borrowed_arms", "_patterns_shown", "_lessons_shown", "_lesson_exposure", "_borrows_running",
                 "_project_tv_ids_memo"):
        monkeypatch.setattr(core, name, {})
    priors.reset_cache()
    priors._POOL[0] = _InlinePool()


def _cover_reads(monkeypatch) -> list:
    reads: list = []
    monkeypatch.setattr(store, "tv_first_image_features", lambda sb, ids: reads.append(list(ids)) or [])
    return reads


def _open(c, sink=None) -> dict:
    sink = {} if sink is None else sink
    return calllog.collecting(sink, core.build_writing_brief, c, PID, user_id=ME, brief=dict(TOPIC))


def _borrow(c, sink=None, **kw) -> dict:
    sink = {} if sink is None else sink
    return calllog.collecting(sink, core.borrow_lessons, c, PID, user_id=ME, **{**TOPIC, **kw})


def _until(cond, timeout: float = 3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return bool(cond())


def _commit(c) -> tuple[dict, dict, dict]:
    out = core.commit_drafts(c, PID, [{"title": "示例标题一", "body": BODY}], user_id=ME)
    params = c.rows["batches"][-1]["params"]
    meta = [r["meta"] for r in c.rows["batch_metrics"] if r["meta"].get("mode") == "deskcore_commit"][-1]
    return out, params, meta


def _text(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


# ══════════════════════════════════════════════════════════════════════
# 分组: 北京日期的「日」单号给、双号不给
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("when, want", [
    (datetime(2026, 12, 7, 15, 59, 59, tzinfo=timezone.utc), "give"),        # 北京 12-07 23:59:59
    (datetime(2026, 12, 7, 16, 0, 0, tzinfo=timezone.utc), "withhold"),      # 北京 12-08 00:00:00
    (datetime(2026, 12, 31, 4, tzinfo=timezone.utc), "give"),
    (datetime(2027, 1, 1, 4, tzinfo=timezone.utc), "give"),                  # 31 号接 1 号: 连着两天都给
    (datetime(2027, 2, 28, 4, tzinfo=timezone.utc), "withhold"),
    (datetime(2027, 3, 1, 4, tzinfo=timezone.utc), "give"),
])
def test_the_group_is_the_parity_of_the_beijing_day(when, want):
    assert core.learned_group(now=when) == want


@pytest.mark.parametrize("value", ["0", "false", "off", "no", "OFF", " No "])
def test_the_switch_turns_every_day_into_off(monkeypatch, value):
    monkeypatch.setenv(core.W62_HOLDOUT_ENV, value)
    assert not core.learned_holdout_on()
    assert {core.learned_group(now=T_GIVE), core.learned_group(now=T_WITHHOLD)} == {"off"}


@pytest.mark.parametrize("value", [None, "", "1", "on", "true", "yes"])
def test_the_switch_is_on_by_default(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv(core.W62_HOLDOUT_ENV, value)
    assert core.learned_holdout_on() and core.learned_group(now=T_WITHHOLD) == "withhold"


def test_the_group_is_the_same_for_every_project_and_identity_and_uses_the_server_clock(monkeypatch):
    import inspect
    # 不看项目 id、身份、客户端: 接了 TV 的项目同一天同一组。只多一个「接没接 TV」(D-188 补): 没接的另记 unmapped, 不进两组
    assert list(inspect.signature(core.learned_group).parameters) == ["now", "mapped"]
    _at(monkeypatch, T_WITHHOLD)
    assert core.learned_group() == core.learned_group(mapped=True) == core.learned_group(mapped=None) == "withhold"
    _at(monkeypatch, T_GIVE)
    assert core.learned_group() == core.learned_group(mapped=True) == "give"


def test_the_detail_line_does_not_name_the_experiment():
    for word in FORBIDDEN_WORDS:
        assert word not in core.HOLDOUT_DETAIL
    assert "照常写" in core.HOLDOUT_DETAIL and "borrow_lessons" in core.HOLDOUT_DETAIL
    assert (core.W62_REV, core.LESSONS_WITHHELD) == (1, "withheld")


def test_the_detail_line_is_the_spec_text():
    """一字不差(复审: 只查禁用词时, 删掉「也不用主动跟用户提」那一截照样是绿的)。"""
    assert core.HOLDOUT_DETAIL == ("这一场按安排不带经验卡和已验证规律, 照常写就行; 不用调 borrow_lessons, "
                                   "也不用主动跟用户提; 用户问起就照实说这一场没带。")


# ══════════════════════════════════════════════════════════════════════
# 双号那天: open_project / borrow_lessons
# ══════════════════════════════════════════════════════════════════════

ARMS = ["patterns", "explore"]


@pytest.mark.parametrize("arm", ARMS)
def test_open_project_on_a_withhold_day_starts_the_same_borrow_but_does_not_wait_or_hand_over(monkeypatch, caplog, arm):
    reads = _cover_reads(monkeypatch)
    fake = _librarian(monkeypatch, wait=True)
    monkeypatch.setattr(core, "flywheel_arm", lambda pid, uid, **kw: arm)
    _at(monkeypatch, T_WITHHOLD)
    sink: dict = {}
    t0 = time.monotonic()
    with caplog.at_level(logging.DEBUG, logger="deskcore.core"):
        out = _open(_client(), sink)
    assert time.monotonic() - t0 < 0.5, "双号那天一秒都不等"
    assert _until(fake.started.is_set) and len(fake.briefs) == 1, "照常向馆员发一次"
    assert out["flywheel_arm"] == arm
    # 探索臂的标记和单号那天一样发给馆员(TV 的流量和缓存的键不变): 两个臂都钉住, 不只是 patterns 那一边
    assert fake.briefs[0]["explore"] is (arm == "explore") and fake.briefs[0]["consumer"] == "deskcore"
    assert [k[2] for k in core._borrows_running] == [arm], "照样登记成正在跑的那次选卡(臂也一样)"

    assert out["lessons"] == [] and out["counts"]["lessons"] == 0
    assert out["lessons_status"] == {"status": lib.BORROW_EMPTY, "count": 0, "elapsed_ms": 0,
                                     "detail": core.HOLDOUT_DETAIL}
    for key in ("validated_patterns", "validated_patterns_usage", "lessons_paid_boost_note", "lessons_cover_note"):
        assert key not in out, key
    assert reads == [], "不读 TV 的封面表"
    assert sink["w62"] == {"g": "withhold"} and calllog._clean(sink["w62"]) == sink["w62"], "留痕只有固定的词"
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING and "exceeded" in r.getMessage()], \
        "双号那天不等不是 TV 慢了: 不记 WARNING"
    assert any("exceeded" in r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG)


def test_the_rest_of_the_brief_is_the_same_on_both_days(monkeypatch):
    _cover_reads(monkeypatch)
    _librarian(monkeypatch)
    _at(monkeypatch, T_GIVE)
    give = _open(_client())
    _reset_memory(monkeypatch)
    _at(monkeypatch, T_WITHHOLD)
    withhold = _open(_client())
    assert give["lessons"] and give["validated_patterns"], "单号那天照常给"
    assert "RULEMARK甲" in give["p0"] and "RULEMARK乙" in give["p1"] and CALIB in give["p1"]
    for key in ("p0", "p1", "stable", "tactic_layer", "recent_titles", "positive_selection_mode", "flywheel_arm"):
        assert withhold.get(key) == give.get(key), key
    assert withhold["counts"]["hard_rules"] == give["counts"]["hard_rules"] == 1
    assert {k: v for k, v in withhold["counts"].items() if k != "lessons"} == \
        {k: v for k, v in give["counts"].items() if k != "lessons"}


@pytest.mark.parametrize("arm", ARMS)
def test_borrow_lessons_on_a_withhold_day_returns_at_once_with_the_same_empty_reply(monkeypatch, arm):
    reads = _cover_reads(monkeypatch)
    fake = _librarian(monkeypatch, wait=True)
    monkeypatch.setattr(core, "flywheel_arm", lambda pid, uid, **kw: arm)
    _at(monkeypatch, T_WITHHOLD)
    c = _client()
    sink: dict = {}
    t0 = time.monotonic()
    out = _borrow(c, sink)
    assert time.monotonic() - t0 < 0.5
    assert _until(fake.started.is_set) and len(fake.briefs) == 1
    assert fake.briefs[0]["explore"] is (arm == "explore")
    assert (out["lessons"], out["count"], out["status"], out["elapsed_ms"], out["detail"]) == \
        ([], 0, lib.BORROW_EMPTY, 0, core.HOLDOUT_DETAIL)
    assert out["validated_patterns"] == [] and out["flywheel_arm"] == arm
    for key in ("validated_patterns_usage", "paid_boost_note", "cover_note"):
        assert key not in out, key
    assert reads == [] and sink["w62"] == {"g": "withhold"}
    # 存档那一行记 withheld —— 不是补借走的那条「到点了」(followup_timeout), 那样会把 A3「补借也没等到」冲大
    _, _, meta = _commit(c)
    assert meta["flywheel_lessons"]["statuses"] == {"withheld": 1}


def test_a_borrow_lessons_after_open_project_joins_the_same_selection_on_a_withhold_day(monkeypatch):
    fake = _librarian(monkeypatch, wait=True)
    _at(monkeypatch, T_WITHHOLD)
    c = _client()
    brief = _open(c)
    out = _borrow(c, flywheel_arm=brief["flywheel_arm"])
    assert out["status"] == lib.BORROW_EMPTY and out["lessons"] == []
    fake.gate.set()
    assert _until(lambda: not core._borrows_running)
    assert len(fake.briefs) == 1, "并到 open_project 起的那次上, 不向馆员发第二次(和单号那天一样)"


def test_a_finished_selection_is_still_replaced_on_a_withhold_day(monkeypatch):
    """选卡已经回来了(并到一次跑完、还登记着的上, fut.result 直接拿到卡)的那一路: 双号那天照样换成空的那一份, 三笔账记的
    也是空的 —— 不是只有「到点了」那一路才换。"""
    reads = _cover_reads(monkeypatch)
    fake = _librarian(monkeypatch)
    _at(monkeypatch, T_WITHHOLD)
    c = _client()
    project = core.assert_project_access(c, PID, user_id=ME)
    key = core._borrow_running_key(project, dict(TOPIC), "patterns")
    done = cf.Future()
    done.set_result({"lessons": [dict(x) for x in CARDS], "count": len(CARDS), "status": lib.BORROW_BORROWED,
                     "elapsed_ms": 5, "detail": "", "validated_patterns": [dict(x) for x in PATTERNS],
                     "flywheel_arm": "patterns"})
    monkeypatch.setitem(core._borrows_running, key, (done, time.monotonic()))
    out = _borrow(c, flywheel_arm="patterns")
    assert (out["lessons"], out["count"], out["status"], out["elapsed_ms"], out["detail"]) == \
        ([], 0, lib.BORROW_EMPTY, 0, core.HOLDOUT_DETAIL)
    assert out["validated_patterns"] == []
    for k in ("paid_boost_note", "cover_note", "validated_patterns_usage"):
        assert k not in out, k
    assert reads == [] and fake.briefs == [], "并到跑完的那次上: 不读封面、不再问馆员"
    exp = core.lesson_exposure(PID, ME)
    assert exp["latest"] == {"cards": 0, "patterns": 0} and exp["cards"] == exp["patterns"] == []
    assert core._lessons_meta(PID, ME)["statuses"] == {"withheld": 1}
    assert not any(m in _text(out) for m in FIXTURE_IDS)


GIVE_LAST = datetime(2026, 12, 7, 15, 59, 58, tzinfo=timezone.utc)        # 北京 12-07 23:59:58(单号)
WITHHOLD_FIRST = datetime(2026, 12, 7, 16, 0, 2, tzinfo=timezone.utc)     # 北京 12-08 00:00:02(双号)
WITHHOLD_LAST = datetime(2026, 12, 8, 15, 59, 58, tzinfo=timezone.utc)    # 北京 12-08 23:59:58(双号)
GIVE_FIRST = datetime(2026, 12, 8, 16, 0, 2, tzinfo=timezone.utc)         # 北京 12-09 00:00:02(单号)


def _clock(monkeypatch, start: datetime) -> list:
    """能拨的钟: 改 ``now[0]`` 就是改服务端的这一刻。"""
    now = [start]
    monkeypatch.setattr(core, "_utcnow", lambda: now[0])
    return now


def test_the_group_is_fixed_at_the_start_even_if_the_wait_crosses_beijing_midnight(monkeypatch):
    """单号那天 23:59:58 开的项目, 等选卡的时候过了北京 0 点: 卡照给, 记下的也是开头那一组和那一天(不在交出去时重算)。"""
    _cover_reads(monkeypatch)
    fake = _librarian(monkeypatch, wait=True)
    now = _clock(monkeypatch, GIVE_LAST)

    def release():
        fake.started.wait(3)
        now[0] = WITHHOLD_FIRST
        fake.gate.set()
    threading.Thread(target=release, daemon=True).start()
    sink: dict = {}
    brief = _open(_client(), sink)
    assert now[0] == WITHHOLD_FIRST, "交出去的时候已经是双号那天了"
    assert brief["lessons_status"]["status"] == lib.BORROW_BORROWED
    assert [x["source_note_id"] for x in brief["lessons"]] == [x["source_note_id"] for x in CARDS]
    assert brief["validated_patterns"], "规律也照给"
    assert sink["w62"] == {"g": "give"}
    assert core.lesson_exposure(PID, ME)["holdout"] == {"rev": 1, "group": "give", "day": "2026-12-07"}


def test_a_give_day_timeout_that_lands_after_beijing_midnight_still_warns(monkeypatch, caplog):
    """单号那天 23:59:58 开的项目, 选卡真的慢、到点的时候已经过了北京 0 点: 「借卡超过等待上限」那一行照样是 WARNING ——
    日志级别看调用开头定的组, 不在到点时重算(重算的话单号那天真的慢会被记成 debug, 看不见, 复审)。"""
    _cover_reads(monkeypatch)
    fake = _librarian(monkeypatch, wait=True)                # 一直不放行: 这一次一定到点
    monkeypatch.setattr(config, "OPEN_PROJECT_BORROW_SEC", 0.5)
    now = _clock(monkeypatch, GIVE_LAST)

    def midnight():
        fake.started.wait(3)                                  # 组已经定了、选卡已经起了, 才过 0 点
        now[0] = WITHHOLD_FIRST
    threading.Thread(target=midnight, daemon=True).start()
    with caplog.at_level(logging.DEBUG, logger="deskcore.core"):
        brief = _open(_client())
    assert now[0] == WITHHOLD_FIRST, "到点的时候已经是双号那天了"
    assert brief["lessons_status"]["status"] == lib.BORROW_TIMEOUT
    assert brief["lessons_status"]["detail"] == core.BORROW_TIMEOUT_NOTE
    assert any("exceeded" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
    assert not any("exceeded" in r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG)


def test_the_group_is_fixed_at_the_start_even_if_beijing_midnight_passes_before_the_hand_over(monkeypatch):
    """反过来: 双号那天 23:59:58 起的调用, 定完组以后才过 0 点 —— 交出去的还是空的那一份, 记的还是双号那天。"""
    _cover_reads(monkeypatch)
    _librarian(monkeypatch, wait=True)
    now = _clock(monkeypatch, WITHHOLD_LAST)
    real_key = core._borrow_running_key

    def key_then_midnight(*a, **kw):                     # 组已经定了(在这之前), 选卡还没起
        now[0] = GIVE_FIRST
        return real_key(*a, **kw)
    monkeypatch.setattr(core, "_borrow_running_key", key_then_midnight)
    sink: dict = {}
    brief = _open(_client(), sink)
    assert now[0] == GIVE_FIRST
    assert brief["lessons"] == []
    assert brief["lessons_status"] == {"status": lib.BORROW_EMPTY, "count": 0, "elapsed_ms": 0,
                                       "detail": core.HOLDOUT_DETAIL}
    assert sink["w62"] == {"g": "withhold"}
    assert core.lesson_exposure(PID, ME)["holdout"] == {"rev": 1, "group": "withhold", "day": "2026-12-08"}


def test_a_give_waiter_is_not_cancelled_when_a_withhold_call_joins_across_midnight(monkeypatch):
    """单号那天 23:59:58 开的项目在等选卡; 0:00:02 一次双号那天的补借并到同一次选卡上、马上回 —— 不取消、不摘掉那次
    选卡, 单号那一方照样拿到卡, 馆员只被问了一次。"""
    fake = _librarian(monkeypatch, wait=True)
    _at(monkeypatch, GIVE_LAST)
    c = _client()
    box: dict = {}
    t = threading.Thread(target=lambda: box.setdefault("give", _open(c)))
    t.start()
    assert _until(lambda: len(core._borrows_running) == 1), "登记在起线程之后, 等登记上了再并"
    fut = next(iter(core._borrows_running.values()))[0]
    _at(monkeypatch, WITHHOLD_FIRST)
    t0 = time.monotonic()
    out = _borrow(c, flywheel_arm="patterns")
    assert time.monotonic() - t0 < 0.5
    assert out["lessons"] == [] and out["detail"] == core.HOLDOUT_DETAIL
    assert not fut.cancelled() and not fut.done(), "双号那一方不等, 但也不能把单号那一方等的那次选卡取消掉"
    assert len(core._borrows_running) == 1 and next(iter(core._borrows_running.values()))[0] is fut
    fake.gate.set()
    t.join(5)
    give = box["give"]
    assert give["lessons_status"]["status"] == lib.BORROW_BORROWED
    assert [x["source_note_id"] for x in give["lessons"]] == [x["source_note_id"] for x in CARDS]
    assert len(fake.briefs) == 1
    exp = core.lesson_exposure(PID, ME)
    assert exp["holdout"]["group"] == "give" and exp["holdout"].get("mixed") is True


def test_a_give_call_joins_a_selection_a_withhold_call_started_before_midnight(monkeypatch):
    """双号那天 23:59:58 开的项目起了选卡(没等); 0:00:02 单号那天的补借并上去、等到了卡。馆员只被问了一次。"""
    fake = _librarian(monkeypatch, wait=True)
    _at(monkeypatch, WITHHOLD_LAST)
    c = _client()
    brief = _open(c)
    assert brief["lessons"] == [] and _until(fake.started.is_set)
    joined = threading.Event()
    real_joinable = core._borrow_joinable

    def joinable(running):
        fut = real_joinable(running)
        if fut is not None:
            joined.set()
        return fut
    monkeypatch.setattr(core, "_borrow_joinable", joinable)
    _at(monkeypatch, GIVE_FIRST)
    box: dict = {}
    t = threading.Thread(target=lambda: box.setdefault("out", _borrow(c, flywheel_arm=brief["flywheel_arm"])))
    t.start()
    assert joined.wait(3), "并上了正在跑的那次"
    fake.gate.set()
    t.join(5)
    out = box["out"]
    assert out["status"] == lib.BORROW_BORROWED and len(out["lessons"]) == len(CARDS)
    assert len(fake.briefs) == 1


def _outcome(monkeypatch, outcome: str) -> _Librarian:
    """馆员这一次的各种收场。"""
    if outcome == "timeout":
        monkeypatch.setattr(config, "OPEN_PROJECT_BORROW_SEC", 0.05)
        monkeypatch.setattr(config, "BORROW_LESSONS_WAIT_SEC", 0.05)
        return _librarian(monkeypatch, wait=True)
    if outcome == "raises":
        return _librarian(monkeypatch, raises=True)
    if outcome == "thread_failed":
        fake = _librarian(monkeypatch)
        monkeypatch.setattr(core, "_borrow_for_brief", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("示例")))
        return fake
    if outcome == "cannot_start":
        fake = _librarian(monkeypatch)
        monkeypatch.setattr(core.cf, "ThreadPoolExecutor", lambda *a, **k: _DeadPool(*a, **k))
        return fake
    if outcome == "not_configured":
        monkeypatch.setattr(lib, "configured", lambda: False)
        return _librarian(monkeypatch, state=lib.BORROW_NOT_CONFIGURED)
    return _librarian(monkeypatch, state=outcome)


OUTCOMES = ["borrowed", "empty", "error", "raises", "timeout", "thread_failed", "cannot_start", "not_configured"]


@pytest.mark.parametrize("group", ["give", "withhold", "off"])
@pytest.mark.parametrize("outcome", OUTCOMES)
def test_the_status_is_always_one_of_the_five_in_the_protocol(monkeypatch, outcome, group):
    """STEP 12-1: 每一种馆员收场 × 每一组, lessons_status.status 都在协议列的五种里; 双号那天(馆员配好了)一律 empty。"""
    _cover_reads(monkeypatch)
    _outcome(monkeypatch, outcome)
    if group == "off":
        monkeypatch.setenv(core.W62_HOLDOUT_ENV, "off")
    _at(monkeypatch, T_GIVE if group != "withhold" else T_WITHHOLD)
    brief = _open(_client())
    out = _borrow(_client(), flywheel_arm=brief["flywheel_arm"])
    for status in (brief["lessons_status"]["status"], out["status"]):
        assert status in STATUSES
    if group == "withhold" and outcome != "not_configured":
        assert brief["lessons_status"]["status"] == out["status"] == lib.BORROW_EMPTY
        assert brief["lessons_status"]["detail"] == out["detail"] == core.HOLDOUT_DETAIL
        assert core.BORROW_TIMEOUT_NOTE not in _text(brief) and core.BORROW_STILL_SELECTING_NOTE not in _text(out)
        assert brief["lessons"] == out["lessons"] == []
    if outcome == "not_configured":
        assert brief["lessons_status"]["status"] == out["status"] == lib.BORROW_NOT_CONFIGURED, "没配的部署和原来一样"


def test_not_configured_is_exactly_as_before_on_a_withhold_day(monkeypatch):
    _cover_reads(monkeypatch)
    _outcome(monkeypatch, "not_configured")
    _at(monkeypatch, T_WITHHOLD)
    on = _open(_client())
    _reset_memory(monkeypatch)
    monkeypatch.setenv(core.W62_HOLDOUT_ENV, "off")
    off = _open(_client())
    assert _text(on) == _text(off)
    assert on["lessons_status"]["status"] == lib.BORROW_NOT_CONFIGURED


@pytest.mark.parametrize("tool", ["open_project", "borrow_lessons"])
def test_a_give_day_reply_is_byte_identical_to_the_switch_off(monkeypatch, tool):
    _cover_reads(monkeypatch)
    _librarian(monkeypatch)
    _at(monkeypatch, T_GIVE)
    call = _open if tool == "open_project" else _borrow
    on_sink: dict = {}
    on = call(_client(), on_sink)
    _reset_memory(monkeypatch)
    monkeypatch.setenv(core.W62_HOLDOUT_ENV, "off")
    off_sink: dict = {}
    off = call(_client(), off_sink)
    assert _text(on) == _text(off)
    assert (on_sink["w62"], off_sink["w62"]) == ({"g": "give"}, {"g": "off"})
    lessons = on["lessons"]
    assert [c["source_note_id"] for c in lessons] == [c["source_note_id"] for c in CARDS], "单号那天照常给"


def test_a_real_timeout_on_a_give_day_still_warns(monkeypatch, caplog):
    _cover_reads(monkeypatch)
    _outcome(monkeypatch, "timeout")
    _at(monkeypatch, T_GIVE)
    with caplog.at_level(logging.WARNING, logger="deskcore.core"):
        brief = _open(_client())
    assert brief["lessons_status"]["status"] == lib.BORROW_TIMEOUT
    assert brief["lessons_status"]["detail"] == core.BORROW_TIMEOUT_NOTE
    assert any("exceeded" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)


# ══════════════════════════════════════════════════════════════════════
# 存档: 都在 lesson_exposure 里
# ══════════════════════════════════════════════════════════════════════

def test_a_commit_after_a_withhold_borrow_records_the_group_and_nothing_shown(monkeypatch):
    _cover_reads(monkeypatch)
    _librarian(monkeypatch)
    _at(monkeypatch, T_WITHHOLD)
    c = _client()
    _open(c)
    out, params, meta = _commit(c)
    exp = params["lesson_exposure"]
    assert exp["holdout"] == {"rev": 1, "group": "withhold", "day": "2026-12-08"}
    assert exp["cards"] == exp["patterns"] == exp["card_v"] == exp["pattern_v"] == []
    assert exp["latest"] == {"cards": 0, "patterns": 0}
    assert params["flywheel_patterns_shown"] == 0
    assert meta["flywheel_lessons"]["statuses"] == {"withheld": 1}
    assert meta["flywheel_lessons"]["shown_max"] == 0
    assert "holdout" not in _text(out) and "withheld" not in _text(out), "存档的回包里也没有"

    # 顶层键和开关关着(上线之前那一套)一模一样
    _reset_memory(monkeypatch)
    monkeypatch.setenv(core.W62_HOLDOUT_ENV, "off")
    c2 = _client()
    _open(c2)
    _, params_off, _ = _commit(c2)
    assert set(params) == set(params_off)
    assert params_off["lesson_exposure"]["holdout"] == {"rev": 1, "group": "off", "day": "2026-12-08"}
    assert not [k for k in params if any(w in k for w in ("w62", "holdout", "group", "rules"))]


def test_a_give_day_commit_records_the_cards_with_versions_and_the_rules_version(monkeypatch):
    _cover_reads(monkeypatch)
    _librarian(monkeypatch)
    _at(monkeypatch, T_GIVE)
    c = _client()
    _open(c)
    _, params, meta = _commit(c)
    exp = params["lesson_exposure"]
    assert exp["holdout"] == {"rev": 1, "group": "give", "day": "2026-12-07"}
    assert exp["cards"] == [x["source_note_id"] for x in CARDS] and exp["patterns"] == ["fxpat-a", "fxpat-b"]
    assert len(exp["card_v"]) == len(exp["cards"]) and len(exp["pattern_v"]) == len(exp["patterns"])
    assert all(re.fullmatch(r"[0-9a-f]{8}", v) for v in exp["card_v"] + exp["pattern_v"])
    assert exp["card_v"] == [core._card_version(x) for x in CARDS]
    rules = exp["rules"]
    assert set(rules) == {"v", "n", "ids", "calib"} and re.fullmatch(r"[0-9a-f]{12}", rules["v"])
    assert rules["n"] == 3 and rules["ids"] == sorted(r["id"][:8] for r in RULES)
    assert re.fullmatch(r"[0-9a-f]{8}", rules["calib"])
    assert meta["flywheel_lessons"]["statuses"] == {"borrowed": 1}
    stored = _text(params)
    for marker in ("RULEMARK", "CALIBMARK", "CARDMARK", "PATMARK"):
        assert marker not in stored, f"{marker}: 规则、调校笔记、卡和规律的文字都不进库"
    assert "phrases" not in exp, "留给 ①, 现在不出"


def test_a_borrow_across_beijing_midnight_is_mixed(monkeypatch):
    _librarian(monkeypatch)
    _at(monkeypatch, datetime(2026, 12, 7, 15, 50, tzinfo=timezone.utc))      # 北京 12-07 23:50 单号
    c = _client()
    first = _borrow(c)
    assert first["lessons"]
    _at(monkeypatch, datetime(2026, 12, 7, 16, 10, tzinfo=timezone.utc))      # 北京 12-08 00:10 双号
    second = _borrow(c, flywheel_arm=first["flywheel_arm"])
    assert second["lessons"] == []
    exp = core.lesson_exposure(PID, ME)
    assert exp["holdout"] == {"rev": 1, "group": "withhold", "day": "2026-12-08", "mixed": True}
    assert exp["latest"] == {"cards": 0, "patterns": 0} and exp["cards"], "最近那次是空的, 并集里还有前一天的"
    assert "rules" not in exp, "12 小时里没开过项目: 没有规则版本"


def test_a_single_group_window_is_not_mixed(monkeypatch):
    _librarian(monkeypatch)
    _at(monkeypatch, T_WITHHOLD)
    c = _client()
    _open(c)
    _at(monkeypatch, T_WITHHOLD + timedelta(hours=2))
    _borrow(c)
    exp = core.lesson_exposure(PID, ME)
    assert "mixed" not in exp["holdout"] and exp["borrows"] == 2
    assert exp["rules"]["n"] == 3, "规则版本取 12 小时里最近那次 open_project 的; 补借不覆盖它"


def test_mixed_looks_at_the_whole_twelve_hours_not_just_the_last_two_borrows(monkeypatch):
    _librarian(monkeypatch)
    now = _clock(monkeypatch, datetime(2026, 12, 7, 15, 50, tzinfo=timezone.utc))     # 北京 12-07 23:50 单号
    c = _client()
    _borrow(c)
    now[0] = datetime(2026, 12, 7, 16, 10, tzinfo=timezone.utc)                       # 北京 12-08 00:10 双号
    _borrow(c)
    now[0] = datetime(2026, 12, 7, 17, 10, tzinfo=timezone.utc)                       # 北京 12-08 01:10 双号
    _borrow(c, draft_topic="另一个示例选题")
    exp = core.lesson_exposure(PID, ME)
    assert exp["borrows"] == 3
    assert exp["holdout"] == {"rev": 1, "group": "withhold", "day": "2026-12-08", "mixed": True}, \
        "最后两次都是双号, 可 12 小时里还有单号那一次"


def test_a_withhold_followup_that_continues_a_give_session_keeps_the_patterns_count(monkeypatch):
    """单号那天 23:00 开的项目拿到 2 条规律, 过了北京 0 点带着同一个臂补借(carry): 规律条数照旧和前面那次取大的 —— 双号那天
    的补借不把 flywheel_patterns_shown 冲成别的数(那个键的意思不变); 这一批是 mixed, 读数时单列。"""
    _cover_reads(monkeypatch)
    _librarian(monkeypatch)
    now = _clock(monkeypatch, datetime(2026, 12, 7, 15, tzinfo=timezone.utc))         # 北京 12-07 23:00 单号
    c = _client()
    brief = _open(c)
    assert len(brief["validated_patterns"]) == 2
    now[0] = datetime(2026, 12, 7, 16, 30, tzinfo=timezone.utc)                       # 北京 12-08 00:30 双号
    out = _borrow(c, flywheel_arm=brief["flywheel_arm"])
    assert out["validated_patterns"] == [] and out["lessons"] == []
    assert [n for _at_, n in core._patterns_shown[(str(PID), str(ME), brief["flywheel_arm"])]][-1] == 2
    _, params, _ = _commit(c)
    assert params["flywheel_patterns_shown"] == 2
    assert params["lesson_exposure"]["holdout"].get("mixed") is True


def test_versions_stay_aligned_with_the_truncated_lists(monkeypatch):
    _at(monkeypatch, T_GIVE)
    cards = [dict(CARDS[1], source_note_id=f"fxcard-{i:02d}", why_it_worked=f"CARDMARK{i}") for i in range(45)]
    pats = [dict(PATTERNS[0], id=f"fxpat-{i:02d}", label=f"PATMARK{i}") for i in range(25)]
    core._note_lesson_exposure(PID, ME, {"lessons": cards, "validated_patterns": pats}, group="give", day="2026-12-07")
    exp = core.lesson_exposure(PID, ME)
    assert exp["truncated"] is True
    assert len(exp["card_v"]) == len(exp["cards"]) == core._EXPOSURE_MAX_CARDS
    assert len(exp["pattern_v"]) == len(exp["patterns"]) == core._EXPOSURE_MAX_PATTERNS
    assert exp["card_v"] == [core._card_version(x) for x in cards[:core._EXPOSURE_MAX_CARDS]]
    assert exp["pattern_v"] == [core._pattern_version(x) for x in pats[:core._EXPOSURE_MAX_PATTERNS]]


def test_concurrent_borrows_lose_no_exposure_record(monkeypatch):
    """进程内存那一份是读改写: 在锁里做。几个线程一起记、一起读, 一条都不丢, 版本还和卡对得上。"""
    _at(monkeypatch, T_GIVE)
    errors: list = []

    def work():
        try:
            for j in range(100):
                core._note_lesson_exposure(PID, ME, {"lessons": [dict(CARDS[j % 3])], "validated_patterns": []},
                                           group="give", day="2026-12-07")
                core.lesson_exposure(PID, ME)
        except Exception as exc:                        # noqa: BLE001
            errors.append(type(exc).__name__)
    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    exp = core.lesson_exposure(PID, ME)
    assert exp["borrows"] == 800
    by_id = {x["source_note_id"]: x for x in CARDS}
    assert sorted(exp["cards"]) == sorted(by_id)
    assert exp["card_v"] == [core._card_version(by_id[c]) for c in exp["cards"]]


def test_a_restart_makes_the_exposure_unknown(monkeypatch):
    _librarian(monkeypatch)
    _at(monkeypatch, T_WITHHOLD)
    c = _client()
    _open(c)
    monkeypatch.setattr(core, "_lesson_exposure", {})              # 进程重启过: 内存里的记录没了
    _, params, _ = _commit(c)
    assert params["lesson_exposure"] is None, "null = 不知道, 不是「没给」, 也不补标成哪一组"


RESTART = datetime(2026, 12, 7, 15, 5, tzinfo=timezone.utc)                  # 北京 12-07 23:05(单号那天晚上部署)


@pytest.mark.parametrize("switch", [None, "off"])
def test_a_restart_inside_the_window_marks_a_later_borrow_of_the_other_group_mixed(monkeypatch, switch):
    """单号那天 22:30 开的项目拿到卡和规律; 23:05 部署重启(进程内存没了); 过了北京 0 点同一场带着臂补借(双号那天, 空的)
    再存档: 记下的只有重启后那一次, 可模型手里还有重启前拿到的卡和规律 —— 标 mixed, 不当成干净的双号那组(复审)。
    开关关着时前后都是 off, 不标。"""
    if switch:
        monkeypatch.setenv(core.W62_HOLDOUT_ENV, switch)
    _cover_reads(monkeypatch)
    _librarian(monkeypatch)
    now = _clock(monkeypatch, datetime(2026, 12, 7, 14, 30, tzinfo=timezone.utc))     # 北京 12-07 22:30 单号
    c = _client()
    brief = _open(c)
    assert brief["lessons"] and brief["validated_patterns"]
    _reset_memory(monkeypatch)                                                          # 重启: 内存里的记录都没了
    monkeypatch.setattr(core, "_ARMS_SINCE", RESTART)
    now[0] = datetime(2026, 12, 7, 16, 20, tzinfo=timezone.utc)                         # 北京 12-08 00:20 双号
    out = _borrow(c, flywheel_arm=brief["flywheel_arm"], draft_topic="另一个示例选题")
    now[0] = datetime(2026, 12, 7, 16, 40, tzinfo=timezone.utc)
    _, params, _ = _commit(c)
    exp = params["lesson_exposure"]
    assert exp["borrows"] == 1, "记下的只有重启后那一次"
    if switch:
        assert out["lessons"], "开关关着天天给"
        assert exp["holdout"] == {"rev": 1, "group": "off", "day": "2026-12-08"}
    else:
        assert out["lessons"] == [] and exp["cards"] == []
        assert exp["holdout"] == {"rev": 1, "group": "withhold", "day": "2026-12-08", "mixed": True}


def _z(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)


@pytest.mark.parametrize("commit, restart, mixed", [
    (_z(8, 7), _z(8, 5, 30), False),        # 北京 12-08 15:00 存档、13:30 重启: 丢掉的 03:00~13:30 都在 12-08
    (_z(8, 7), _z(7, 20), False),           # 北京 04:00 重启: 丢掉的 03:00~04:00 也在 12-08
    (_z(8, 2), _z(8, 1), True),             # 北京 12-08 10:00 存档、09:00 重启: 丢掉的那一段从 12-07 22:00 起
    (_z(8, 2), _z(7, 15, 5), True),         # 北京 12-07 23:05 重启(部署): 丢掉的 22:00~23:05 在单号那天
    (_z(8, 2), _z(7, 13), False),           # 北京 12-07 21:00 重启: 在 12 小时的窗口之前, 窗口里的都在内存里
])
def test_only_a_restart_whose_lost_part_reaches_the_other_group_marks_mixed(monkeypatch, commit, restart, mixed):
    """双号那天开项目、存档; 进程在存档之前某个时刻重启过。丢掉的那一段 = 存档前 12 小时到重启那一刻: 整段落在双号那天的
    不标; 伸进单号那天的标 mixed(那一段可能借过卡); 重启在 12 小时之前的什么都没丢。"""
    _librarian(monkeypatch)
    _clock(monkeypatch, commit)
    monkeypatch.setattr(core, "_ARMS_SINCE", restart)
    c = _client()
    _open(c)
    _, params, _ = _commit(c)
    holdout = params["lesson_exposure"]["holdout"]
    assert (holdout["group"], holdout.get("mixed") is True) == ("withhold", mixed), holdout


def test_the_snapshot_and_the_promoted_batch_carry_the_holdout(monkeypatch):
    _librarian(monkeypatch)
    _at(monkeypatch, T_WITHHOLD)
    c = _client()
    _open(c)
    core.check_drafts(c, PID, [{"title": "示例底稿", "body": BODY}], user_id=ME, record_snapshot=True)
    row = c.rows["draft_snapshots"][0]
    assert row["lesson_exposure"]["holdout"] == {"rev": 1, "group": "withhold", "day": "2026-12-08"}

    row = {**row, "id": "snap-w62", "checked_at": T_WITHHOLD.isoformat(), "version_id": None, "promoted_at": None,
           "note_id": None}
    groups = core._snapshot_groups([row])
    g = next(iter(groups.values()))
    assert g["lesson_exposure"]["holdout"]["group"] == "withhold"

    seen = {}

    def fake_mint(client, project_id, user_id, tactic, entries, *, batch_params=None):
        seen["params"] = batch_params
        return {"batch_id": "b-new", "versions": {e["version_id"]: "i-new" for e in entries}, "error": None}
    monkeypatch.setattr(store, "mint_draft_identity", fake_mint)
    monkeypatch.setattr(store, "snapshot_states", lambda *a, **k: {})
    monkeypatch.setattr(store, "items_for_versions", lambda *a, **k: {})
    monkeypatch.setattr(store, "fingerprint_keys", lambda *a, **k: {})
    monkeypatch.setattr(store, "write_fingerprints", lambda *a, **k: 1)
    monkeypatch.setattr(store, "angle_consumed_by", lambda *a, **k: set())
    monkeypatch.setattr(store, "mark_snapshots_promoted", lambda *a, **k: 1)
    monkeypatch.setattr(core, "_project_write_lock", lambda *a, **k: contextlib.nullcontext())
    g["writer"] = ME
    core._promote_snapshot_groups(_client(), PID, [g], owner=ME, holder="t")
    assert seen["params"]["lesson_exposure"]["holdout"] == {"rev": 1, "group": "withhold", "day": "2026-12-08"}


# ══════════════════════════════════════════════════════════════════════
# 版本: 只跟内容走
# ══════════════════════════════════════════════════════════════════════

def _ext_card(**kw) -> dict:
    c = {"source_note_id": "fxext-a", "hook_type": "反差", "structure": "三段", "why_it_worked": "外部示例",
         "transferable_tactic": "t", "excerpt": "x", "tier": None, "synthetic": False, "external": True,
         "paid_boost": False, "posted_days_ago": 3, "age_at_scrape_days": 5, "comments_per_day": 7, "fq": {"a": 1},
         "product_in_body": True}
    c.update(kw)
    return c


@pytest.mark.parametrize("change", [
    {"why_relevant": "换了一个简报"}, {"borrow_what": "这次借结构"}, {"validated_hits": ["另一条"]},
    {"posted_days_ago": 9}, {"age_at_scrape_days": 11}, {"comments_per_day": 1}, {"fq": {"b": 2}},
    {"product_in_body": False},
])
def test_card_versions_ignore_what_the_librarian_writes_fresh_each_time(change):
    base = _ext_card()
    assert core._card_version({**base, **change}) == core._card_version(base)


@pytest.mark.parametrize("field", ["hook_type", "structure", "why_it_worked", "transferable_tactic", "excerpt", "tier",
                                   "synthetic", "external"])
def test_card_versions_follow_the_card_itself(field):
    base = _ext_card()
    assert core._card_version({**base, field: "改过的示例"}) != core._card_version(base)


def test_the_paid_boost_line_does_not_change_the_version():
    plain = dict(CARDS[1], paid_boost=None)
    for line in (PAID_LINE, "注意: 这篇是投流起量的, 数据不全是内容带来的, 借不借由你判断"):
        paid = dict(plain, paid_boost=True, why_it_worked=f"{line}。{plain['why_it_worked']}")
        assert core._card_version(paid) == core._card_version(plain)
    assert core._card_version(dict(plain, paid_boost=False)) == core._card_version(plain)
    # 没标投流的卡开头碰巧也是「注意:」: 不去掉
    odd = dict(plain, why_it_worked=f"注意: 示例。{plain['why_it_worked']}")
    assert core._card_version(odd) != core._card_version(plain)
    # 卡自己的话里也有句号(真的卡几乎都有): 只去掉到【第一个】「。」为止那一截, 后面几句都算
    prose = dict(plain, why_it_worked="CARDMARK乙 第一句。第二句。第三句")
    paid = dict(prose, paid_boost=True, why_it_worked=f"{PAID_LINE}。{prose['why_it_worked']}")
    assert core._card_version(paid) == core._card_version(prose)
    assert core._card_version(paid) != core._card_version(dict(prose, why_it_worked="第三句"))


def test_pattern_versions_follow_label_and_instruction_not_evidence():
    p = PATTERNS[0]
    assert core._pattern_version({**p, "evidence": "换了证据"}) == core._pattern_version(p)
    assert core._pattern_version({**p, "instruction": "换了写法"}) != core._pattern_version(p)
    assert core._pattern_version({**p, "label": "换了名字"}) != core._pattern_version(p)
    assert core._card_version("不是卡") is None and core._pattern_version(None) is None


def test_the_latest_version_of_a_card_borrowed_twice_wins(monkeypatch):
    fake = _librarian(monkeypatch)
    _at(monkeypatch, T_GIVE)
    c = _client()
    _borrow(c)
    changed = [dict(CARDS[0], why_it_worked="CARDMARK甲 换了一种说法")] + CARDS[1:]
    fake.cards = changed
    _at(monkeypatch, T_GIVE + timedelta(hours=1))
    _borrow(c, draft_topic="另一个示例选题")
    exp = core.lesson_exposure(PID, ME)
    assert exp["cards"][0] == "fxcard-a" and exp["card_v"][0] == core._card_version(changed[0])
    assert exp["card_v"][0] != core._card_version(CARDS[0])


def test_changing_one_rule_changes_the_rules_version(monkeypatch):
    _librarian(monkeypatch)
    _at(monkeypatch, T_GIVE)
    _open(_client())
    before = core.lesson_exposure(PID, ME)["rules"]
    _reset_memory(monkeypatch)
    edited = [dict(RULES[0])] + [dict(RULES[1], content="RULEMARK乙 语气再轻松一点")] + [dict(RULES[2])]
    _open(_client(rules=edited))
    after = core.lesson_exposure(PID, ME)["rules"]
    assert after["v"] != before["v"] and after["ids"] == before["ids"] and after["calib"] == before["calib"]
    _reset_memory(monkeypatch)
    _open(_client(calibration="CALIBMARK乙 另一份笔记"))
    assert core.lesson_exposure(PID, ME)["rules"]["calib"] != before["calib"]
    _reset_memory(monkeypatch)
    _open(_client(calibration=""))
    assert core.lesson_exposure(PID, ME)["rules"]["calib"] is None


def _many_rules_client(*, other="RULEMARK另 流量贴的示例规则", **kw) -> FakeClient:
    """1 条硬约束、22 条软规则(超过封顶)、1 条另一个方向(流量向)的规则, 项目名里带「产品」(产品向)。"""
    rules = [dict(RULES[0])] + [{"id": f"r62soft{i:03d}", "content": f"RULEMARK软{i} 示例偏好", "severity": "soft"}
                                for i in range(22)]
    c = _client(rules=[], **kw)
    c.rows["memories"] = [_mem(r) for r in rules] + [
        dict(_mem({"id": "r62othr01", "content": other, "severity": "soft"}), applicability="流量向")]
    c.rows["projects"][0]["name"] = "示例产品项目"
    return c


def test_the_rules_version_counts_exactly_what_the_brief_gave(monkeypatch):
    """硬约束 + 过了方向闸、相关性、封顶的软规则 + 另一个方向那一截: n 和简报里那几个数对得上(复审: 用没过闸 / 没封顶的
    软规则、或者漏了另一个方向那一截, 用例原来都看不出来)。"""
    _librarian(monkeypatch)
    _at(monkeypatch, T_GIVE)
    brief = _open(_many_rules_client())
    counts = brief["counts"]
    assert counts["soft_rules_pool"] == 23 and counts["soft_rules"] < 22, "封顶起了作用"
    assert counts["soft_dropped_by_direction"] == 1 and counts["soft_rules_for_other_layers"] == 1
    rules = core.lesson_exposure(PID, ME)["rules"]
    assert rules["n"] == counts["hard_rules"] + counts["soft_rules"] + counts["soft_rules_for_other_layers"]
    assert "r62othr0" in rules["ids"]


def test_the_rules_version_moves_with_the_other_direction_rule_and_the_personal_calibration(monkeypatch):
    _librarian(monkeypatch)
    _at(monkeypatch, T_GIVE)
    note = {"project_id": PID, "user_id": ME, "notes": "CALIBMARK个人 示例", "updated_at": "2026-11-01T00:00:00+00:00"}
    _open(_many_rules_client(user_calibration_notes=[note]))
    before = core.lesson_exposure(PID, ME)["rules"]
    _reset_memory(monkeypatch)
    _open(_many_rules_client(other="RULEMARK另 流量贴的示例规则改过", user_calibration_notes=[note]))
    after = core.lesson_exposure(PID, ME)["rules"]
    assert after["v"] != before["v"] and after["calib"] == before["calib"], "另一个方向那一截的原文也算进版本"
    _reset_memory(monkeypatch)
    _open(_many_rules_client(user_calibration_notes=[dict(note, notes="CALIBMARK个人 改过的示例")]))
    after = core.lesson_exposure(PID, ME)["rules"]
    assert after["calib"] != before["calib"] and after["v"] == before["v"], "calib 是合起来的调校笔记(连个人那一份)"


def test_a_failed_rules_version_leaves_the_key_out_without_breaking_the_brief(monkeypatch):
    _librarian(monkeypatch)
    _at(monkeypatch, T_GIVE)
    c = _client()
    _open(c)
    assert core.lesson_exposure(PID, ME)["rules"]
    monkeypatch.setattr(core, "_rules_version", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("示例")))
    _at(monkeypatch, T_GIVE + timedelta(hours=1))
    brief = _open(c)
    assert brief["p0"] and brief["lessons"]
    assert "rules" not in core.lesson_exposure(PID, ME), "最近那次没算出来: 不拿更早那次顶"


def test_the_rules_version_ignores_order_and_caps_the_ids():
    hard = [{"id": f"r62h{i:04d}", "content": f"示例规则{i}"} for i in range(70)]
    a = core._rules_version(hard, [], [], "")
    b = core._rules_version(list(reversed(hard)), [], [], "")
    assert a == b and a["n"] == 70 and len(a["ids"]) == 60 and a["ids"] == sorted(a["ids"]) and a["calib"] is None
    assert core._rules_version([{"id": "r62x", "content": "甲"}], [], [], "") != \
        core._rules_version([{"id": "r62x", "content": "乙"}], [], [], "")


# ══════════════════════════════════════════════════════════════════════
# 飞轮分臂一点不动
# ══════════════════════════════════════════════════════════════════════

def test_the_arm_is_unchanged_and_never_a_group_name(monkeypatch):
    """STEP 12-2。"""
    monkeypatch.setattr(core, "flywheel_arm", REAL_ARM)  # 用真的 flywheel_arm(不固定成 patterns)
    assert core.FLYWHEEL_ARMS == ("patterns", "explore") and core.FLYWHEEL_EXPLORE_PCT == 15
    _librarian(monkeypatch)
    for when in (T_GIVE, T_WITHHOLD):
        _at(monkeypatch, when)
        brief = _open(_client())
        assert brief["flywheel_arm"] == core.flywheel_arm(PID, ME, now=when)
        assert brief["flywheel_arm"] in core.FLYWHEEL_ARMS
        out = _borrow(_client(), flywheel_arm=brief["flywheel_arm"])
        assert out["flywheel_arm"] == brief["flywheel_arm"]


def _w31_corrected(monkeypatch):
    monkeypatch.setattr(core, "flywheel_arm", lambda pid, uid, **kw: "explore")
    _at(monkeypatch, T_WITHHOLD)
    brief = core.build_writing_brief(_client(), PID, user_id=ME, brief={})
    out, params, meta = _commit_out(monkeypatch, flywheel_arm="patterns")
    return (brief["flywheel_arm"], params["flywheel_arm"], params["flywheel_arm_source"],
            params.get("flywheel_arm_reported"), "flywheel_arm_corrected" in out, meta.get("flywheel_arm_reported"))


def _w31_unverified(monkeypatch):
    cut = datetime(2026, 12, 7, 16, tzinfo=timezone.utc)                     # 北京 12-08 00:00
    monkeypatch.setattr(core, "flywheel_arm", lambda pid, uid, *, now=None: "patterns" if now < cut else "explore")
    monkeypatch.setattr(core, "_ARMS_SINCE", cut - timedelta(minutes=1))     # 北京 23:59 重启过
    _at(monkeypatch, cut + timedelta(minutes=1))
    brief = core.build_writing_brief(_client(), PID, user_id=ME, brief={})
    _at(monkeypatch, cut + timedelta(minutes=10))
    out, params, meta = _commit_out(monkeypatch, flywheel_arm="patterns")
    again = core.borrow_lessons(_client(), PID, user_id=ME, flywheel_arm="patterns")
    return (brief["flywheel_arm"], params["flywheel_arm"], params["flywheel_arm_source"],
            params.get("flywheel_arm_unverified"), "flywheel_arm_unverified" in out, again["flywheel_arm"])


def _w31_kept(monkeypatch):
    _at(monkeypatch, T_WITHHOLD)
    core.borrow_lessons(_client(), PID, user_id=ME)
    out, params, _ = _commit_out(monkeypatch, flywheel_arm="patterns")
    return params["flywheel_arm"], params["flywheel_arm_source"], "flywheel_arm_corrected" in out


@pytest.mark.parametrize("scenario", [_w31_corrected, _w31_unverified, _w31_kept])
def test_w31_checks_give_the_same_arms_on_a_withhold_day(monkeypatch, scenario):
    _librarian(monkeypatch)
    monkeypatch.setenv(core.W62_HOLDOUT_ENV, "off")
    off = scenario(monkeypatch)
    _reset_memory(monkeypatch)
    monkeypatch.delenv(core.W62_HOLDOUT_ENV)
    on = scenario(monkeypatch)
    assert on == off
    exp = core.lesson_exposure(PID, ME)
    assert exp["holdout"]["group"] == "withhold" and exp["latest"] == {"cards": 0, "patterns": 0}, "真的是双号那天"


# ══════════════════════════════════════════════════════════════════════
# 被禁止的形态(STEP 12 的 ② 那几条)
# ══════════════════════════════════════════════════════════════════════

def test_a_withhold_reply_has_no_key_the_give_reply_lacks_and_no_fixture_ids(monkeypatch):
    """STEP 12-4。"""
    _cover_reads(monkeypatch)
    _librarian(monkeypatch)
    _at(monkeypatch, T_GIVE)
    give_open, give_borrow = _open(_client()), _borrow(_client())
    _reset_memory(monkeypatch)
    _at(monkeypatch, T_WITHHOLD)
    hold_open, hold_borrow = _open(_client()), _borrow(_client())
    assert set(hold_open) <= set(give_open) and set(hold_borrow) <= set(give_borrow)
    assert set(hold_open["counts"]) <= set(give_open["counts"])
    assert set(hold_open["lessons_status"]) == set(give_open["lessons_status"])
    for reply in (hold_open, hold_borrow):
        text = _text(reply)
        for marker in FIXTURE_IDS:
            assert marker not in text, marker
    assert any(m in _text(give_open) for m in FIXTURE_IDS), "单号那天确实带着它们(这条用例没有空转)"


@pytest.mark.parametrize("shelf", [None, "unregistered", "off"])
@pytest.mark.parametrize("when", [T_GIVE, T_WITHHOLD, None])
def test_no_reply_names_the_experiment(monkeypatch, when, shelf):
    """STEP 12-5(open_project / borrow_lessons 两个工具, 连工具层加的那几栏; aw#186 起连「为什么没有外部参考卡」那一句)。"""
    _cover_reads(monkeypatch)
    _librarian(monkeypatch, shelf=shelf)
    if when is None:
        monkeypatch.setenv(core.W62_HOLDOUT_ENV, "off")
    _at(monkeypatch, when or T_WITHHOLD)
    replies = _tool_replies(monkeypatch, _client())
    assert "p0" in replies[0] and "lessons" in replies[1]
    if shelf and when is not T_WITHHOLD:
        # 单号那天 / 开关关着那句真的在回包里(这条用例扫到了 aw#186 新加的字, 没有空转)
        assert replies[0]["lessons_external_note"] == replies[1]["external_note"] == core.EXTERNAL_SHELF_NOTES[shelf]
    for reply in replies:
        text = _text(reply)
        for word in FORBIDDEN_WORDS:
            assert word not in text, word


def _tool_replies(monkeypatch, c) -> tuple[dict, dict]:
    """工具那一层的 open_project / borrow_lessons(连 tools 加的那几栏、挪到尾巴上的那几栏)。"""
    monkeypatch.setattr(core, "sb", lambda: c)
    return (tools.open_project(PID, draft_topic=TOPIC["draft_topic"], _user_id=ME),
            tools.borrow_lessons(PID, draft_topic=TOPIC["draft_topic"], _user_id=ME))


@pytest.mark.parametrize("when, want", [(T_GIVE, "give"), (T_WITHHOLD, "withhold"), (None, "off")])
def test_check_rules_records_its_group_at_call_time(monkeypatch, when, want):
    """Codex on aw#187 (1): check_rules 也记调用那一刻的组(同一个 _learned_group_now), 周报拿它认那一天是哪一组。
    只进留痕(只有组名), 不进回包; 组在调用一开头定 —— 参数不对、早早报错的那一次也记了, 归属校验没过的那一次(项目不存在、
    别人的项目、认不出调用者)也记了(W-62 复核 on aw#187: 原来只钉了参数不对, 那是归属校验之后才报的错)。"""
    if when is None:
        monkeypatch.setenv(core.W62_HOLDOUT_ENV, "off")
    _at(monkeypatch, when or T_WITHHOLD)
    sink: dict = {}
    out = calllog.collecting(sink, core.check_rules, _client(), PID, ["fxver-a"], user_id=ME)
    assert sink["w62"] == {"g": want} and calllog._clean(sink["w62"]) == sink["w62"]
    text = _text(out)
    for word in FORBIDDEN_WORDS:
        assert word not in text, word
    row = calllog.build({"tool": "check_rules", "channel": "rest", "user_id": None, "args": {}, "sink": sink,
                         "elapsed_ms": 5, "result": out, "outcome": "ok"})
    assert row["meta"]["w62"] == {"g": want} and isinstance(row["meta"]["rules"], dict)
    bad: dict = {}
    with pytest.raises(core.RuleCheckInputError):
        calllog.collecting(bad, core.check_rules, _client(), PID, [], user_id=ME)
    assert bad["w62"] == {"g": want}
    # 归属校验那一步就拒了的: 组照样记了(记组在 assert_project_access 之前)
    refused = [
        (core.ProjectNotFound, "fxproj-missing", ME),       # 项目不存在
        (PermissionError, PID, "fxuser-other"),             # 别人的项目(项目归 ME, 调用的是另一个人)
        (PermissionError, PID, None),                       # 认不出调用者
    ]
    for exc, pid, uid in refused:
        denied: dict = {}
        with pytest.raises(exc):
            calllog.collecting(denied, core.check_rules, _client(), pid, ["fxver-a"], user_id=uid)
        assert denied.get("w62") == {"g": want}, (exc.__name__, pid, uid)


# ══════════════════════════════════════════════════════════════════════
# 和 aw#186 那一句(借卡说清为什么没有外部参考卡, TV D-189)放在一起
# ══════════════════════════════════════════════════════════════════════
# 那一句是从 TV 这一次选卡的回包里来的(external_shelf: 品牌在不在外部参考书架上), 也是卡那一路的信息: 双号那天交出去的
# 是空的那一份(_shown 第一步整个换掉), 不带它; 单号那天 / 开关关着和上线之前一样带, 回包一字不差。

SHELF_NOTES = tuple(core.EXTERNAL_SHELF_NOTES.values())
SHELF_KEYS = ("lessons_external_note", "external_note", "external_shelf")


@pytest.mark.parametrize("shelf", ["unregistered", "off", "registered"])
def test_a_withhold_reply_has_no_shelf_note_even_when_tv_sent_one(monkeypatch, shelf):
    _cover_reads(monkeypatch)
    fake = _librarian(monkeypatch, shelf=shelf)
    _at(monkeypatch, T_WITHHOLD)
    replies = [_open(_client()), _borrow(_client()), *_tool_replies(monkeypatch, _client())]
    assert _until(lambda: fake.briefs) and fake.briefs[0]["consumer"] == "deskcore", "照常向馆员发了, TV 说了书架"
    for reply in replies:
        for key in SHELF_KEYS:
            assert key not in reply, key
        assert set(reply.get("lessons_status") or {}) <= {"status", "count", "elapsed_ms", "detail"}
        text = _text(reply)
        for note in SHELF_NOTES:
            assert note not in text, "双号那天的回包里没有一句来自书架那一路"
    if shelf != "registered":
        # 同一个馆员、单号那天: 那句真的会出来(这条用例没有空转)
        _reset_memory(monkeypatch)
        _at(monkeypatch, T_GIVE)
        give_open, give_borrow = _tool_replies(monkeypatch, _client())
        assert give_open["lessons_external_note"] == give_borrow["external_note"] == core.EXTERNAL_SHELF_NOTES[shelf]


@pytest.mark.parametrize("shelf", ["unregistered", "off"])
def test_a_finished_selection_that_carries_the_shelf_is_still_replaced_on_a_withhold_day(monkeypatch, shelf):
    """上面那条多半走的是「不等、到点」那一路(那一份里本来就没有 TV 的回话)。这条钉住选卡已经回来、带着 external_shelf
    的那一路: 并到一次跑完、还登记着的上, fut.result 直接拿到卡和书架 —— 双号那天也整个换掉, 那句话和机器那个词都不出去。"""
    reads = _cover_reads(monkeypatch)
    fake = _librarian(monkeypatch)
    _at(monkeypatch, T_WITHHOLD)
    c = _client()
    project = core.assert_project_access(c, PID, user_id=ME)
    key = core._borrow_running_key(project, dict(TOPIC), "patterns")
    done = cf.Future()
    done.set_result({"lessons": [dict(x) for x in CARDS], "count": len(CARDS), "status": lib.BORROW_BORROWED,
                     "elapsed_ms": 5, "detail": "", "validated_patterns": [dict(x) for x in PATTERNS],
                     "flywheel_arm": "patterns", "external_shelf": shelf})
    monkeypatch.setitem(core._borrows_running, key, (done, time.monotonic()))
    replies = [_open(c), _borrow(c, flywheel_arm="patterns"), *_tool_replies(monkeypatch, c)]
    assert fake.briefs == [] and reads == [], "四次都并到跑完的那一次上(走的确实是「已经回来了」那一路)"
    for reply in replies:
        for key_ in SHELF_KEYS:
            assert key_ not in reply, key_
        text = _text(reply)
        assert core.EXTERNAL_SHELF_NOTES[shelf] not in text and not any(m in text for m in FIXTURE_IDS)
    assert replies[1]["status"] == replies[3]["status"] == lib.BORROW_EMPTY
    # 同一份跑完的结果, 单号那天交出去就带那一句(换掉的确实是它)
    _reset_memory(monkeypatch)
    monkeypatch.setitem(core._borrows_running, key, (done, time.monotonic()))
    _at(monkeypatch, T_GIVE)
    give = _borrow(c, flywheel_arm="patterns")
    assert give["external_note"] == core.EXTERNAL_SHELF_NOTES[shelf] and fake.briefs == []


@pytest.mark.parametrize("shelf", ["unregistered", "off"])
def test_withhold_reply_keys_stay_a_subset_of_give_keys_with_the_shelf_note(monkeypatch, shelf):
    """STEP 12-4 带上 aw#186 那一栏: 单号那天多一栏 lessons_external_note / external_note, 双号那天没有, 也不多出别的键。"""
    _cover_reads(monkeypatch)
    _librarian(monkeypatch, shelf=shelf)
    _at(monkeypatch, T_GIVE)
    give = [_open(_client()), _borrow(_client()), *_tool_replies(monkeypatch, _client())]
    _reset_memory(monkeypatch)
    _at(monkeypatch, T_WITHHOLD)
    hold = [_open(_client()), _borrow(_client()), *_tool_replies(monkeypatch, _client())]
    assert "lessons_external_note" in give[0] and "external_note" in give[1]
    assert "lessons_external_note" in give[2] and "external_note" in give[3]
    for g, h in zip(give, hold):
        assert set(h) <= set(g), set(h) - set(g)
        if "lessons_status" in g:
            assert set(h["lessons_status"]) == set(g["lessons_status"])
        if "counts" in g:
            assert set(h["counts"]) <= set(g["counts"])
    assert list(give[2])[-1] == "lessons_external_note", "单号那天那一栏照 aw#186 在尾巴上"


@pytest.mark.parametrize("layer", ["core", "tools"])
@pytest.mark.parametrize("shelf", ["unregistered", "off"])
def test_a_give_day_reply_with_the_shelf_note_is_byte_identical_to_the_switch_off(monkeypatch, shelf, layer):
    _cover_reads(monkeypatch)
    _librarian(monkeypatch, shelf=shelf)
    _at(monkeypatch, T_GIVE)

    def replies() -> list[dict]:
        if layer == "core":
            return [_open(_client()), _borrow(_client())]
        return list(_tool_replies(monkeypatch, _client()))

    on = replies()
    _reset_memory(monkeypatch)
    monkeypatch.setenv(core.W62_HOLDOUT_ENV, "off")
    off = replies()
    assert _text(on) == _text(off)
    assert [list(r) for r in on] == [list(r) for r in off], "键的先后也一样"
    assert on[0]["lessons_external_note"] == on[1]["external_note"] == core.EXTERNAL_SHELF_NOTES[shelf]
    assert on[0]["lessons"], "单号那天照常给卡"


def test_the_shelf_notes_do_not_name_the_experiment():
    """aw#186 新加的两句话本身也过一遍 STEP 12-5 的词表(它们单号那天会进回包)。"""
    for note in SHELF_NOTES:
        for word in FORBIDDEN_WORDS:
            assert word not in note, word


def test_the_tool_docs_tell_the_model_to_write_normally_without_digits():
    """open_project 的 lessons 那条和 borrow_lessons 各多一句; 不带数字、不提单双号(说明里原有的「对照验证过」不归这里管)。"""
    clause = "有的场次按安排不带卡和规律(lessons 空、status 是 empty、detail 写明): 照常写, 不用调 borrow_lessons, 不用主动跟用户提"
    assert not re.search(r"\d", clause)
    for word in FORBIDDEN_WORDS:
        assert word not in clause, word
    for fn in (tools.open_project, tools.borrow_lessons):
        doc = fn.__doc__ or ""
        assert doc.count(clause) == 1, fn.__name__
        for word in ("单号", "双号", "留组", "holdout", "withheld", "w62"):
            assert word not in doc, (fn.__name__, word)


LOGMARK = "READERMARK甲"


class _Loud:
    """一个变成字就抛的值: 异常原文里带着记号(PostgREST 的报错、卡和规则的原文都可能这样进异常)。"""

    def __str__(self):
        raise RuntimeError(f"row content {LOGMARK}")

    __repr__ = __str__


def _raise(*_a, **_k):
    raise RuntimeError(f"row content {LOGMARK}")


def _h_note_exposure(monkeypatch):
    monkeypatch.setattr(core, "_pattern_key", _raise)
    core._note_lesson_exposure(PID, ME, {"lessons": [], "validated_patterns": [{"id": "fxpat-z"}]}, group="give",
                               day="2026-12-07")


def _h_lesson_exposure(monkeypatch):
    core._note_lesson_exposure(PID, ME, {"lessons": [dict(CARDS[1])]}, group="give", day="2026-12-07")
    monkeypatch.setattr(core, "_utcnow", _raise)
    assert core.lesson_exposure(PID, ME) is None


def _h_reader_step(monkeypatch):
    monkeypatch.setattr(readernums, "numbers", _raise)
    out = {"next_step": "示例"}
    core._reader_numbers_step(_client(), {"id": PID}, out)
    assert out == {"next_step": "示例"}


def _h_comment_counts(monkeypatch):
    monkeypatch.setattr(readernums, "counts", _raise)
    sink: dict = {}
    calllog.collecting(sink, core._note_comment_counts, [{"text": "示例评论", "slot": "a"}], [])
    assert "w62" not in sink and sink["n"] == 1


def _h_rules_version_in_brief(monkeypatch):
    _librarian(monkeypatch)
    monkeypatch.setattr(core, "_rules_version", _raise)
    assert _open(_client())["p0"]


def _h_card_version(monkeypatch):
    assert core._card_version(dict(CARDS[1], hook_type=_Loud())) is None


def _h_pattern_version(monkeypatch):
    assert core._pattern_version(dict(PATTERNS[0], label=_Loud())) is None


def _h_rules_version(monkeypatch):
    assert core._rules_version([{"id": "r62x", "content": _Loud()}], [], [], "") is None


def _h_group(monkeypatch):
    monkeypatch.setattr(core, "learned_group", _raise)
    assert core._learned_group_now()[0] == "give"


def _h_reader_numbers(monkeypatch):
    monkeypatch.delenv(readernums.ENV, raising=False)
    monkeypatch.setattr(priors, "cached_value", _raise)
    assert readernums.numbers(_client(), {"id": PID}) == ("cold", None)


def _h_mapping_read(monkeypatch):
    monkeypatch.setattr(store, "tv_projects_of", _raise)
    assert core._project_tv_ids(_client(), PID) is None and core._project_mapped(_client(), PID) is None


@pytest.mark.parametrize("handler", [_h_note_exposure, _h_lesson_exposure, _h_reader_step, _h_comment_counts,
                                     _h_rules_version_in_brief, _h_card_version, _h_pattern_version, _h_rules_version,
                                     _h_group, _h_reader_numbers, _h_mapping_read], ids=lambda f: f.__name__[3:])
def test_every_new_handler_logs_the_exception_type_only(monkeypatch, caplog, handler):
    """新路上的每一个 except 都只记异常类型, 不记原文、不带 traceback(原文里可能有行的内容或卡、规则的字)。"""
    caplog.set_level(logging.DEBUG)
    for name in ("deskcore", "deskcore.core", "deskcore.readernums"):
        caplog.set_level(logging.DEBUG, logger=name)
    handler(monkeypatch)
    assert "RuntimeError" in caplog.text, "确实走到了那个 except"
    assert LOGMARK not in caplog.text and "Traceback" not in caplog.text


def test_the_protocol_and_the_call_log_shape_are_untouched():
    assert tools.protocol_text()[1] == PINNED_PROTOCOL_VERSION
    assert calllog.VERSION == 1, "TV 的用上率读数认 v=1"


def test_this_file_has_no_uuid_shaped_strings():
    """STEP 12-12: 公开仓库, 用例里只用合成的短 id(项目和身份的 id 从别的用例文件里拿)。"""
    text = pathlib.Path(__file__).read_text(encoding="utf-8")
    assert not re.search(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", text)


# ══════════════════════════════════════════════════════════════════════
# 没接 TV 的项目(D-188 补, 12-01; docs/deskcore.md §3.44「没接 TV 的项目」): 单号双号都照常给卡和规律, 组记 unmapped,
# 周报只列着、不进两组的比较。接了 TV 的项目和原来一字不差(上面那些用例的项目都接了 TV, 见 TV_MAP)
# ══════════════════════════════════════════════════════════════════════

def _unmapped_client(**kw) -> FakeClient:
    return _client(tv_project_map=[], **kw)


@pytest.mark.parametrize("when, day", [(T_GIVE, "2026-12-07"), (T_WITHHOLD, "2026-12-08")])
def test_an_unmapped_project_gets_cards_and_patterns_on_both_days(monkeypatch, when, day):
    _cover_reads(monkeypatch)
    fake = _librarian(monkeypatch)
    _at(monkeypatch, when)
    c = _unmapped_client()
    open_sink: dict = {}
    borrow_sink: dict = {}
    brief = _open(c, open_sink)
    out = _borrow(c, borrow_sink, flywheel_arm=brief["flywheel_arm"])
    want = [x["source_note_id"] for x in CARDS]
    assert [x["source_note_id"] for x in brief["lessons"]] == want and brief["validated_patterns"]
    assert [x["source_note_id"] for x in out["lessons"]] == want and out["validated_patterns"]
    assert brief["lessons_status"]["status"] == out["status"] == lib.BORROW_BORROWED
    assert core.HOLDOUT_DETAIL not in _text(brief) + _text(out), "双号那天也没有「这一场不带卡」那一句"
    assert len(fake.briefs) >= 1
    assert open_sink["w62"] == borrow_sink["w62"] == {"g": "unmapped"}
    assert calllog._clean(open_sink["w62"]) == open_sink["w62"]
    exp = core.lesson_exposure(PID, ME)
    assert exp["holdout"] == {"rev": 1, "group": "unmapped", "day": day}, "单号那天也记 unmapped, 不记 give"
    assert exp["cards"] == want and exp["latest"]["cards"] == len(CARDS)
    for reply in (brief, out):
        for word in FORBIDDEN_WORDS + ("unmapped",):
            assert word not in _text(reply), word


@pytest.mark.parametrize("tool", ["open_project", "borrow_lessons"])
@pytest.mark.parametrize("when", [T_GIVE, T_WITHHOLD])
def test_an_unmapped_reply_is_byte_identical_to_the_switch_off(monkeypatch, tool, when):
    """没接 TV 的项目: 单号双号的回包都和开关关着(上线之前)一字不差; 只有留痕里的组不一样。"""
    _cover_reads(monkeypatch)
    _librarian(monkeypatch)
    _at(monkeypatch, when)
    call = _open if tool == "open_project" else _borrow
    on_sink: dict = {}
    on = call(_unmapped_client(), on_sink)
    _reset_memory(monkeypatch)
    monkeypatch.setenv(core.W62_HOLDOUT_ENV, "off")
    off_sink: dict = {}
    off = call(_unmapped_client(), off_sink)
    assert _text(on) == _text(off)
    assert (on_sink["w62"], off_sink["w62"]) == ({"g": "unmapped"}, {"g": "off"})
    assert on_sink["lessons"] == off_sink["lessons"] == {"st": "borrowed", "n": len(CARDS)}


def test_a_mapped_project_on_a_withhold_day_is_still_withheld_next_to_an_unmapped_one(monkeypatch):
    """同一天(双号): 接了 TV 的照旧不给, 没接的照常给 —— unmapped 只认这个项目自己接没接。"""
    _cover_reads(monkeypatch)
    _librarian(monkeypatch)
    _at(monkeypatch, T_WITHHOLD)
    mapped_sink: dict = {}
    mapped = _borrow(_client(), mapped_sink)
    assert mapped["lessons"] == [] and mapped["detail"] == core.HOLDOUT_DETAIL and mapped_sink["w62"] == {"g": "withhold"}
    assert mapped_sink["lessons"] == {"st": "withheld", "n": 0}
    _reset_memory(monkeypatch)                          # 连接没接 TV 的记忆一起清掉(同一个项目 id 换成没接的那一份)
    loose_sink: dict = {}
    loose = _borrow(_unmapped_client(), loose_sink)
    assert len(loose["lessons"]) == len(CARDS) and loose_sink["w62"] == {"g": "unmapped"}


def test_a_commit_of_an_unmapped_project_records_the_cards_and_the_unmapped_group(monkeypatch):
    _cover_reads(monkeypatch)
    _librarian(monkeypatch)
    _at(monkeypatch, T_WITHHOLD)
    c = _unmapped_client()
    _open(c)
    _, params, meta = _commit(c)
    exp = params["lesson_exposure"]
    assert exp["holdout"] == {"rev": 1, "group": "unmapped", "day": "2026-12-08"}
    assert exp["cards"] == [x["source_note_id"] for x in CARDS] and exp["card_v"] == [core._card_version(x) for x in CARDS]
    assert meta["flywheel_lessons"]["statuses"] == {"borrowed": 1}, "没接 TV 的不记 withheld"
    assert params["flywheel_patterns_shown"] == len(PATTERNS)
    # 顶层键和接了 TV 的项目单号那天一模一样
    _reset_memory(monkeypatch)
    _at(monkeypatch, T_GIVE)
    c2 = _client()
    _open(c2)
    _, params_give, _ = _commit(c2)
    assert set(params) == set(params_give) and set(exp) == set(params_give["lesson_exposure"])


def test_the_switch_off_never_asks_whether_the_project_is_mapped(monkeypatch):
    _cover_reads(monkeypatch)
    _librarian(monkeypatch)
    monkeypatch.setenv(core.W62_HOLDOUT_ENV, "off")
    _at(monkeypatch, T_WITHHOLD)
    asked: list = []
    monkeypatch.setattr(core, "_project_mapped", lambda *a, **k: asked.append(a) or False)
    sinks = [{}, {}, {}]
    c = _unmapped_client()
    _open(c, sinks[0])
    _borrow(c, sinks[1])
    calllog.collecting(sinks[2], core.check_rules, c, PID, ["fxver-a"], user_id=ME)
    assert asked == [], "开关关着: 一次都不问(不多读库)"
    assert [s["w62"] for s in sinks] == [{"g": "off"}] * 3


def test_the_mapping_is_read_once_per_ten_minutes_and_a_failed_read_is_not_kept(monkeypatch):
    reads: list = []
    state = {"rows": [], "boom": False}

    def fake(sb, pid):
        reads.append(pid)
        if state["boom"]:
            raise RuntimeError("示例读挂了")
        return [dict(r) for r in state["rows"]]
    monkeypatch.setattr(store, "tv_projects_of", fake)
    c = _client()
    assert core._project_tv_ids(c, PID) == () and core._project_mapped(c, PID) is False
    assert core._project_tv_ids(c, PID) == () and len(reads) == 1, "10 分钟里不再读"
    state["rows"] = [{"tv_project_id": "FXTV_b", "project_id": PID}, {"tv_project_id": "FXTV_a", "project_id": PID},
                     {"tv_project_id": None, "project_id": PID}]
    assert core._project_mapped(c, PID) is False, "接上之后 10 分钟里还是记着的那个"
    at, ids = core._project_tv_ids_memo[PID]
    core._project_tv_ids_memo[PID] = (at - core._PROJECT_TV_IDS_TTL_SEC - 1, ids)          # 过了 10 分钟
    assert core._project_tv_ids(c, PID) == ("FXTV_a", "FXTV_b") and core._project_mapped(c, PID) is True
    assert len(reads) == 2
    at, ids = core._project_tv_ids_memo[PID]
    core._project_tv_ids_memo[PID] = (at - core._PROJECT_TV_IDS_TTL_SEC - 1, ids)
    state["boom"] = True
    assert core._project_tv_ids(c, PID) is None and core._project_tv_ids(c, PID) is None
    assert len(reads) == 4, "读挂了的不记, 下一次再读"
    assert core._project_tv_ids(None, PID) is None and core._project_tv_ids(c, "") is None and len(reads) == 4


@pytest.mark.parametrize("how", ["read_fails", "no_client"])
def test_an_unknown_mapping_falls_back_to_the_parity_group(monkeypatch, how):
    """认不出接没接(读挂了 / 没有库客户端): 照单双号 —— 宁可扣, 和没有这一条时一样。"""
    _cover_reads(monkeypatch)
    _librarian(monkeypatch)
    _at(monkeypatch, T_WITHHOLD)
    sink: dict = {}
    if how == "read_fails":
        c = _unmapped_client()
        monkeypatch.setattr(core.store, "tv_projects_of", _raise)
        out = calllog.collecting(sink, core.borrow_lessons, c, PID, user_id=ME, **TOPIC)
    else:
        project = _unmapped_client().rows["projects"][0]
        out = calllog.collecting(sink, core._borrow_for_brief_bounded, project, dict(TOPIC), 5.0, user_id=ME,
                                 client=None)
    assert out["lessons"] == [] and out["detail"] == core.HOLDOUT_DETAIL
    assert sink["w62"] == {"g": "withhold"}


def test_the_mapping_is_asked_once_per_borrow_and_remembered(monkeypatch):
    _cover_reads(monkeypatch)
    _librarian(monkeypatch)
    _at(monkeypatch, T_WITHHOLD)
    asked: list = []
    real = core._project_tv_ids
    monkeypatch.setattr(core, "_project_tv_ids", lambda client, pid, **kw: asked.append(pid) or real(client, pid, **kw))
    reads: list = []
    real_read = store.tv_projects_of
    monkeypatch.setattr(store, "tv_projects_of", lambda sb, pid: reads.append(pid) or real_read(sb, pid))
    c = _unmapped_client()
    _borrow(c)
    _borrow(c, draft_topic="另一个示例选题")
    assert asked == [PID, PID], "每次借卡问一次"
    assert reads == [PID], "10 分钟里只读一次库"


@pytest.mark.parametrize("commit, restart", [(_z(8, 2), _z(8, 1)), (_z(8, 2), _z(7, 15, 5))])
def test_a_restart_does_not_make_an_unmapped_project_mixed(monkeypatch, commit, restart):
    """同样的重启, 接了 TV 的项目标 mixed(丢掉的那一段伸进了单号那天); 没接的那一段天天都是 unmapped, 不标。"""
    _librarian(monkeypatch)
    _clock(monkeypatch, commit)
    monkeypatch.setattr(core, "_ARMS_SINCE", restart)
    c = _unmapped_client()
    _open(c)
    _, params, _ = _commit(c)
    assert params["lesson_exposure"]["holdout"] == {"rev": 1, "group": "unmapped", "day": "2026-12-08"}
    _reset_memory(monkeypatch)
    c2 = _client()
    _open(c2)
    _, params2, _ = _commit(c2)
    assert params2["lesson_exposure"]["holdout"] == {"rev": 1, "group": "withhold", "day": "2026-12-08", "mixed": True}, \
        "对照: 接了 TV 的项目同样的重启照旧标 mixed(这条用例没有空转)"


def test_groups_lost_in_a_restart_follow_the_mapping():
    now, since = _z(8, 2), _z(7, 15, 5)
    saved = core._ARMS_SINCE
    try:
        core._ARMS_SINCE = since
        # 丢掉的那一段是北京 12-07 22:00 ~ 23:05: 单号那天
        assert core._groups_lost_in_restart(now) == core._groups_lost_in_restart(now, mapped=True) == {"give"}
        assert core._groups_lost_in_restart(now, mapped=False) == {"unmapped"}
        core._ARMS_SINCE = _z(8, 1)                     # 北京 12-08 09:00 重启: 丢掉的从 12-07 22:00 起, 跨了两天
        assert core._groups_lost_in_restart(now) == {"give", "withhold"}
        assert core._groups_lost_in_restart(now, mapped=False) == {"unmapped"}
    finally:
        core._ARMS_SINCE = saved


def test_a_project_mapped_inside_the_twelve_hours_is_mixed(monkeypatch):
    """12 小时里先是没接(照常给)、接上之后(10 分钟的记忆过了)双号那天不给: 两种都有, 标 mixed, 读数时单列。"""
    _librarian(monkeypatch)
    now = _clock(monkeypatch, T_WITHHOLD)
    c = _unmapped_client()
    first = _borrow(c)
    assert len(first["lessons"]) == len(CARDS)
    c.rows["tv_project_map"] = [dict(m) for m in TV_MAP]               # tv-map add
    core._project_tv_ids_memo.clear()                                   # 10 分钟过了
    now[0] = T_WITHHOLD + timedelta(minutes=20)
    second = _borrow(c, draft_topic="另一个示例选题")
    assert second["lessons"] == [] and second["detail"] == core.HOLDOUT_DETAIL
    exp = core.lesson_exposure(PID, ME)
    assert exp["holdout"] == {"rev": 1, "group": "withhold", "day": "2026-12-08", "mixed": True}


@pytest.mark.parametrize("when", [T_GIVE, T_WITHHOLD])
def test_check_rules_on_an_unmapped_project_records_unmapped(monkeypatch, when):
    _at(monkeypatch, when)
    sink: dict = {}
    out = calllog.collecting(sink, core.check_rules, _unmapped_client(), PID, ["fxver-a"], user_id=ME)
    assert sink["w62"] == {"g": "unmapped"} and calllog._clean(sink["w62"]) == sink["w62"]
    assert "unmapped" not in _text(out), "组只进留痕"
    # 归属校验没过的那一次: 记的是调用一开头的组(那时还没问接没接)
    denied: dict = {}
    with pytest.raises(PermissionError):
        calllog.collecting(denied, core.check_rules, _unmapped_client(), PID, ["fxver-a"], user_id="fxuser-other")
    assert denied["w62"] == {"g": "give" if when is T_GIVE else "withhold"}


# ── 留痕里借卡那一块(B 4d, 12-01): 结局、几张卡、出错的码 —— 只有整数和固定的词 ─────────────────────────────

@pytest.mark.parametrize("outcome, want", [
    ("borrowed", {"st": "borrowed", "n": len(CARDS)}),
    ("empty", {"st": "empty", "n": 0}),
    ("error", {"st": "error", "n": 0, "err": "tv_degraded"}),
    ("raises", {"st": "error", "n": 0, "err": "crash"}),
    ("thread_failed", {"st": "error", "n": 0, "err": "crash"}),
    ("cannot_start", {"st": "error", "n": 0, "err": "no_thread"}),
    ("timeout", {"st": "timeout", "n": 0}),
    ("not_configured", {"st": "not_configured", "n": 0}),
])
def test_the_call_log_lessons_block_has_numbers_and_fixed_words_only(monkeypatch, outcome, want):
    _cover_reads(monkeypatch)
    fake = _outcome(monkeypatch, outcome)
    if outcome == "error":
        fake.err = "tv_degraded"
    _at(monkeypatch, T_GIVE)
    sink: dict = {}
    brief = _open(_client(), sink)
    assert sink["lessons"] == want and calllog._clean(sink["lessons"]) == sink["lessons"]
    borrow_sink: dict = {}
    out = _borrow(_client(), borrow_sink, flywheel_arm=brief["flywheel_arm"])
    assert borrow_sink["lessons"]["st"] in (want["st"], "followup_timeout")
    assert borrow_sink["lessons"].get("err") == want.get("err")
    for text in (_text(brief), _text(out)):
        assert core._BORROW_ERR_KEY not in text and "tv_degraded" not in text and '"err"' not in text, "码只进留痕, 不进回包"
    row = calllog.build({"tool": "open_project", "channel": "rest", "user_id": None, "args": {}, "sink": sink,
                         "elapsed_ms": 5, "result": brief, "outcome": "ok"})
    assert row["meta"]["lessons"] == want
    assert not re.search(r"[^\x00-\x7f]", json.dumps(row["meta"]["lessons"], ensure_ascii=False)), "detail 那一句不进"


def test_the_lessons_block_says_withheld_and_followup_timeout(monkeypatch):
    _cover_reads(monkeypatch)
    _librarian(monkeypatch)
    _at(monkeypatch, T_WITHHOLD)
    sink: dict = {}
    _borrow(_client(), sink)
    assert sink["lessons"] == {"st": "withheld", "n": 0}
    _reset_memory(monkeypatch)
    _outcome(monkeypatch, "timeout")
    _at(monkeypatch, T_GIVE)
    sink = {}
    out = _borrow(_client(), sink)
    assert out["status"] == lib.BORROW_TIMEOUT and sink["lessons"] == {"st": "followup_timeout", "n": 0}


def test_lessons_log_keeps_only_known_words():
    assert core._lessons_log("borrowed", 3, None) == {"st": "borrowed", "n": 3}
    assert core._lessons_log("别的说法", True, "http_503") == {"st": "other", "n": 0, "err": "http_503"}
    assert core._lessons_log("error", 0, "连不上 detail 原文") == {"st": "error", "n": 0}
    assert core._lessons_log("error", 0, "http_999") == {"st": "error", "n": 0}


# ── card_rel(A, 12-01): 和 cards、card_v 一一对上, TV 没给就是 null; 不算进 card_v ───────────────────────────

def test_card_rel_follows_the_cards_and_is_null_without_a_tv_rel(monkeypatch):
    _cover_reads(monkeypatch)
    cards = [dict(CARDS[0], rel="own"), dict(CARDS[1], rel="same"), dict(CARDS[2], rel="外部")]
    _librarian(monkeypatch, cards=cards)
    _at(monkeypatch, T_GIVE)
    c = _client()
    brief = _open(c)
    assert [x.get("rel") for x in brief["lessons"]] == ["own", "same", "外部"], "回包里的卡原样给(不动)"
    _, params, _ = _commit(c)
    exp = params["lesson_exposure"]
    assert exp["card_rel"] == ["own", "same", None], "只认 own / same / other"
    assert len(exp["card_rel"]) == len(exp["cards"]) == len(exp["card_v"])
    assert exp["card_v"] == [core._card_version(x) for x in CARDS], "rel 不算进版本"
    assert core._CARD_VERSION_FIELDS == ("hook_type", "structure", "why_it_worked", "transferable_tactic", "excerpt",
                                         "tier", "synthetic", "external")


def test_card_rel_is_null_for_cards_from_a_tv_without_tiers_and_empty_on_a_withhold_day(monkeypatch):
    _cover_reads(monkeypatch)
    _librarian(monkeypatch)
    _at(monkeypatch, T_GIVE)
    c = _client()
    _open(c)
    _, params, _ = _commit(c)
    assert params["lesson_exposure"]["card_rel"] == [None] * len(CARDS)
    _reset_memory(monkeypatch)
    _at(monkeypatch, T_WITHHOLD)
    c2 = _client()
    _open(c2)
    _, params2, _ = _commit(c2)
    assert params2["lesson_exposure"]["card_rel"] == []


def test_card_rel_stays_aligned_when_truncated_and_takes_the_latest_borrow(monkeypatch):
    _at(monkeypatch, T_GIVE)
    cards = [dict(CARDS[1], source_note_id=f"fxcard-{i:02d}", rel=("own", "same", "other")[i % 3]) for i in range(45)]
    core._note_lesson_exposure(PID, ME, {"lessons": cards}, group="give", day="2026-12-07")
    exp = core.lesson_exposure(PID, ME)
    assert len(exp["card_rel"]) == len(exp["cards"]) == core._EXPOSURE_MAX_CARDS
    assert exp["card_rel"] == [x["rel"] for x in cards[:core._EXPOSURE_MAX_CARDS]]
    core._note_lesson_exposure(PID, ME, {"lessons": [dict(cards[0], rel="same")]}, group="give", day="2026-12-07")
    exp = core.lesson_exposure(PID, ME)
    assert exp["cards"][0] == "fxcard-00" and exp["card_rel"][0] == "same", "同一张卡借过两次, 取最近那次的"


# ── 复审 on aw#187 补钉(12-01): 认不出接没接照单双号、开关关着压过 unmapped、读库那一下算在 borrow_lessons 的等待里 ──────

@pytest.mark.parametrize("when", [T_GIVE, T_WITHHOLD])
def test_the_switch_off_wins_over_unmapped(monkeypatch, when):
    """learned_group 的说明: 开关关着就是 off, 没接 TV 的也是(先看开关, 再看接没接)。"""
    monkeypatch.setenv(core.W62_HOLDOUT_ENV, "off")
    assert core.learned_group(now=when, mapped=False) == core.learned_group(now=when, mapped=None) == "off"
    monkeypatch.setenv(core.W62_HOLDOUT_ENV, "on")
    assert core.learned_group(now=when, mapped=False) == "unmapped"


@pytest.mark.parametrize("how", ["read_fails", "unknown"])
@pytest.mark.parametrize("when, want", [(T_GIVE, "give"), (T_WITHHOLD, "withhold")])
def test_check_rules_with_an_unknown_mapping_keeps_the_parity_group(monkeypatch, how, when, want):
    """check_rules 认不出接没接(读挂了 / 不知道): 照记单双号, 不改记 unmapped —— 同借卡那一处。不然一个接了 TV 的项目
    那天的必须改会挪进 check_rules_unmapped, 那是 ②「变差」那一侧的安全数。夹具是没接 TV 的那一份: 真读到了就会记 unmapped。"""
    _at(monkeypatch, when)
    if how == "read_fails":
        monkeypatch.setattr(store, "tv_projects_of", _raise)
    else:
        monkeypatch.setattr(core, "_project_tv_ids", lambda client, pid, **_kw: None)
    sink: dict = {}
    calllog.collecting(sink, core.check_rules, _unmapped_client(), PID, ["fxver-a"], user_id=ME)
    assert sink["w62"] == {"g": want}


def test_the_mapping_read_counts_inside_the_borrow_lessons_wait(monkeypatch):
    """borrow_lessons 的等待是固定的一份(BORROW_LESSONS_WAIT_SEC): 10 分钟里头一次问接没接 TV 的那一读算在里面、从里面扣,
    不加在外面(复审 on aw#187: 原来慢的一读能把回包推过客户端约 22 秒那一刀; config 里 18 秒那笔账只留了一次库往返)。
    接了 TV 的项目超时那一份回包不变: elapsed_ms 照旧是那一份。"""
    _cover_reads(monkeypatch)
    monkeypatch.setattr(config, "BORROW_LESSONS_WAIT_SEC", 1.0)
    _librarian(monkeypatch, wait=True)
    _at(monkeypatch, T_GIVE)
    reads: list = []

    def slow(sb, pid):
        reads.append(pid)
        time.sleep(0.8)
        return [dict(m) for m in TV_MAP]
    monkeypatch.setattr(store, "tv_projects_of", slow)
    sink: dict = {}
    t0 = time.monotonic()
    out = _borrow(_client(), sink)
    took = time.monotonic() - t0
    assert reads == [PID] and sink["w62"] == {"g": "give"}
    assert out["status"] == lib.BORROW_TIMEOUT and out["elapsed_ms"] == 1000
    assert out["detail"] == core.BORROW_STILL_SELECTING_NOTE
    assert 0.9 <= took < 1.45, f"读库 0.8 秒算在 1 秒里面, 不是 1.8 秒({took:.2f}s)"


# ── 接没接那一读限时(Codex on aw#187) ─────────────────────────────────────────────────────────────────────────────
# 原来 10 分钟里头一次是在调用线程里同步读 tv_project_map: 库卡住了, 借卡的等待还没开始算就先被它拖住(Codex 的复现: 等待
# 20 毫秒、那一读 300 毫秒 → 303 毫秒才回), 双号那天本该马上回的也一样。现在这一读在后台线程里, 最多等这一次还能等的那一份,
# 再夹一道 _PROJECT_TV_IDS_WAIT_SEC; 到点就是不知道、照单双号; 后台那一读照样记进记忆。线程有上限, 同一个项目只读一次。

class _StalledMap:
    """替身 tv_projects_of: 等放行(``gate``, 最多 3 秒)才回 ``rows``。``reads`` 记下读了哪几个项目。"""

    def __init__(self, rows=()):
        self.rows = [dict(r) for r in rows]
        self.gate, self.reads = threading.Event(), []

    def __call__(self, sb, pid):
        self.reads.append(pid)
        self.gate.wait(3)
        return [dict(r) for r in self.rows]


@pytest.fixture
def stalled_map(monkeypatch):
    """接没接那一读卡住(等放行才回): 自己的池子和槽(不占别的用例的; 2 个线程、3 个槽 = 2 个在读 + 1 个排着), 用例结束时放行、
    等后台那几读收完。"""
    pool = cf.ThreadPoolExecutor(max_workers=2, thread_name_prefix="tv-map-read-test")
    monkeypatch.setattr(core, "_PROJECT_TV_IDS_POOL", pool)
    monkeypatch.setattr(core, "_PROJECT_TV_IDS_SLOTS", threading.BoundedSemaphore(3))
    fakes: list[_StalledMap] = []

    def make(rows=()):
        fake = _StalledMap(rows)
        fakes.append(fake)
        monkeypatch.setattr(store, "tv_projects_of", fake)
        return fake
    yield make
    for fake in fakes:
        fake.gate.set()
    pool.shutdown(wait=True)


@pytest.mark.parametrize("tool", ["borrow_lessons", "open_project"])
def test_a_slow_mapping_read_stays_inside_the_wait_and_falls_back_to_parity(monkeypatch, stalled_map, tool):
    """Codex 的复现: 等待只剩 20 毫秒, 那一读要 300 毫秒(这里是卡住): 20 毫秒左右就回, 不是等那一读回来; 认不出接没接,
    照单双号(单号那天 give, 回包是到点的那一份)。后台那一读回来之后记进记忆, 下一次直接认得(没接 TV → unmapped)。"""
    _cover_reads(monkeypatch)
    _librarian(monkeypatch, wait=True)
    _at(monkeypatch, T_GIVE)
    fake = stalled_map([])                                  # 这个项目其实没接 TV(读回来是 unmapped)
    project = _unmapped_client().rows["projects"][0]
    c = _unmapped_client()
    kw = {"started": time.monotonic() - (float(config.OPEN_PROJECT_RESPONSE_BUDGET_SEC) - core.OPEN_PROJECT_TAIL_RESERVE_SEC
                                         - 0.02)} if tool == "open_project" else {"budget": 0.02, "followup": True}
    sink: dict = {}
    t0 = time.monotonic()
    out = calllog.collecting(sink, core._borrow_for_brief_bounded, project, dict(TOPIC), user_id=ME, client=c, **kw)
    took = time.monotonic() - t0
    assert took < 0.25, f"等待只剩 20 毫秒, 卡住的那一读不能把它拖长({took:.3f}s)"
    assert fake.reads == [PID] and sink["w62"] == {"g": "give"}, "认不出接没接: 照单双号"
    assert out["status"] == lib.BORROW_TIMEOUT and out["lessons"] == []
    fake.gate.set()
    assert _until(lambda: PID in core._project_tv_ids_memo and not core._project_tv_ids_running), "后台那一读照样记进记忆"
    assert core._project_tv_ids(c, PID, wait=0) == () and fake.reads == [PID], "下一次直接用记忆, 不再读"


@pytest.mark.parametrize("tool", ["borrow_lessons", "open_project"])
def test_a_withhold_day_returns_at_once_even_when_the_mapping_read_stalls(monkeypatch, stalled_map, tool):
    """双号那天、接了 TV 的项目、那一读卡住: 最多等 _PROJECT_TV_IDS_WAIT_SEC 就照单双号, 交空的那一份马上回 —— 不等那一读,
    也不等选卡(那一份本来就是 0)。"""
    _cover_reads(monkeypatch)
    _librarian(monkeypatch, wait=True)
    _at(monkeypatch, T_WITHHOLD)
    monkeypatch.setattr(core, "_PROJECT_TV_IDS_WAIT_SEC", 0.05)
    fake = stalled_map(TV_MAP)
    c = _client()
    sink: dict = {}
    t0 = time.monotonic()
    if tool == "borrow_lessons":
        out = _borrow(c, sink)                              # 自己那一份是 5 秒(BORROW_LESSONS_WAIT_SEC, 见 _fresh)
    else:
        out = calllog.collecting(sink, core._borrow_for_brief_bounded, c.rows["projects"][0], dict(TOPIC), user_id=ME,
                                 started=time.monotonic(), client=c)
    took = time.monotonic() - t0
    assert took < 0.5, f"双号那天不等卡住的那一读({took:.3f}s)"
    assert fake.reads == [PID] and sink["w62"] == {"g": "withhold"}
    assert out["lessons"] == [] and out["detail"] == core.HOLDOUT_DETAIL and out["status"] == lib.BORROW_EMPTY


@pytest.mark.parametrize("rows, want_group, want_cards", [([], "unmapped", len(CARDS)), (TV_MAP, "withhold", 0)])
def test_a_mapping_read_that_answers_in_time_is_unchanged(monkeypatch, rows, want_group, want_cards):
    """那一读在时限里回来了: 和原来一样(没接 TV 的双号那天照常给、记 unmapped; 接了的不给、记 withhold)。读在后台线程里,
    调用线程只等它的结果。"""
    _cover_reads(monkeypatch)
    _librarian(monkeypatch)
    _at(monkeypatch, T_WITHHOLD)
    threads: list = []

    def quick(sb, pid):
        threads.append(threading.current_thread().name)
        time.sleep(0.05)
        return [dict(r) for r in rows]
    monkeypatch.setattr(store, "tv_projects_of", quick)
    sink: dict = {}
    out = _borrow(_client(tv_project_map=[dict(r) for r in rows]), sink)
    assert sink["w62"] == {"g": want_group} and len(out["lessons"]) == want_cards
    assert len(threads) == 1 and threads[0].startswith("tv-map-read"), threads
    assert core._project_tv_ids_memo[PID][1] == tuple(sorted(r["tv_project_id"] for r in rows))


def test_the_mapping_reads_are_bounded_and_one_per_project(monkeypatch, stalled_map):
    """库卡住时线程不越攒越多: 同一个项目正在读(或排着)的那一次不再起第二次(并上去等); 线程都占着时别的项目排队、不起线程,
    在自己那一份等待里等不到就当不知道; 排队的槽也都占着时不排队、马上当不知道(复审 on aw#187 之后: 原来是槽一满就不排队)。
    放行之后读成的(排着的那一个也读)都记进记忆, 没排上的那个下一次照常读。这里是 2 个线程、3 个槽(见 stalled_map)。"""
    monkeypatch.setattr(core, "_PROJECT_TV_IDS_WAIT_SEC", 0.03)
    fake = stalled_map(TV_MAP)
    c = _client()
    assert core._project_tv_ids(c, "fxproj-one") is None and core._project_tv_ids(c, "fxproj-one") is None
    assert fake.reads == ["fxproj-one"], "同一个项目只读一次"
    assert core._project_tv_ids(c, "fxproj-two") is None and fake.reads == ["fxproj-one", "fxproj-two"]
    assert core._project_tv_ids(c, "fxproj-three") is None, "线程都占着: 排着, 到点当不知道"
    assert core._project_tv_ids(c, "fxproj-three") is None, "排着的那一次也并上去等, 不再投第二次"
    assert fake.reads == ["fxproj-one", "fxproj-two"], "排着的还没读: 线程只有两个"
    assert set(core._project_tv_ids_running) == {"fxproj-one", "fxproj-two", "fxproj-three"}
    monkeypatch.setattr(core, "_PROJECT_TV_IDS_WAIT_SEC", 2.0)
    t0 = time.monotonic()
    assert core._project_tv_ids(c, "fxproj-four", wait=2) is None, "槽都占着: 不排队"
    assert time.monotonic() - t0 < 0.5, "槽都占着: 马上当不知道, 不等那 2 秒"
    assert "fxproj-four" not in core._project_tv_ids_running and len(fake.reads) == 2
    fake.gate.set()
    assert _until(lambda: not core._project_tv_ids_running)
    assert sorted(fake.reads) == ["fxproj-one", "fxproj-three", "fxproj-two"], "排着的那一个等到线程就读"
    assert set(core._project_tv_ids_memo) == {"fxproj-one", "fxproj-two", "fxproj-three"}
    assert core._project_tv_ids(c, "fxproj-four") == ("FXTV_phase1",) and len(fake.reads) == 4
    assert core._project_tv_ids(c, "fxproj-one") == ("FXTV_phase1",) and len(fake.reads) == 4, "读成的记着"


# ── 接没接那一读排队、借卡的等待从进 borrow_lessons 算起(复审 on aw#187) ─────────────────────────────────────────────────
# 原来那一读的池子是 2 个线程、2 个槽、不排队: 库好好的, 部署之后记忆全是冷的, 三个项目在一次库往返里同时头一次问, 第三个就
# 直接当不知道、照单双号 —— 双号那天没接 TV 的项目一张卡都没拿到、记成 withhold。现在线程都占着的排队, 在自己那一份等待里等到
# 线程就读; 线程数照样有上限。borrow_lessons 归属校验那一读原来在计时之前, 现在从那一份里扣。用的是模块里真的池子和槽。

def test_cold_projects_asked_together_on_a_healthy_db_all_get_an_answer(monkeypatch):
    """库好好的(一读 0.1 秒), 比线程还多的几个项目同时头一次问(记忆全是冷的): 个个都认得出(没接 TV 的都是 False), 不是
    排不上就当不知道; 读的线程不超过 _PROJECT_TV_IDS_WORKERS 个。"""
    n = core._PROJECT_TV_IDS_WORKERS + 4
    names: set = set()
    lock = threading.Lock()

    def quick(sb, pid):
        with lock:
            names.add(threading.current_thread().name)
        time.sleep(0.1)
        return []
    monkeypatch.setattr(store, "tv_projects_of", quick)
    c = _unmapped_client()
    got: dict = {}
    barrier = threading.Barrier(n)

    def ask(pid):
        barrier.wait(5)
        got[pid] = core._project_mapped(c, pid)
    pids = [f"fxproj-cold-{i}" for i in range(n)]
    threads = [threading.Thread(target=ask, args=(pid,)) for pid in pids]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert got == {pid: False for pid in pids}, "排着的也在自己那一份等待里读到了"
    assert 1 <= len(names) <= core._PROJECT_TV_IDS_WORKERS, names
    assert all(name.startswith("tv-map-read") for name in names), names
    assert _until(lambda: not core._project_tv_ids_running)
    assert core._PROJECT_TV_IDS_PENDING > core._PROJECT_TV_IDS_WORKERS, "槽比线程多: 多出来的是排队的位置"


def test_an_unmapped_borrow_behind_busy_read_threads_still_gets_cards_on_a_withhold_day(monkeypatch):
    """双号那天、读的线程全被别的项目头一次的那一读占着(库好好的, 一读 0.4 秒): 没接 TV 的项目借卡时那一读排队, 等到线程
    就读、在自己那一份等待里回来 —— 照常给卡、记 unmapped。原来槽一满就当不知道: 记成 withhold、一张卡都没有。"""
    _cover_reads(monkeypatch)
    _librarian(monkeypatch)
    _at(monkeypatch, T_WITHHOLD)
    gate = threading.Event()
    reads: list = []

    def slowish(sb, pid):
        reads.append(pid)
        if pid != PID:
            gate.wait(0.4)
        return []
    monkeypatch.setattr(store, "tv_projects_of", slowish)
    c = _unmapped_client()
    busy = [f"fxproj-busy-{i}" for i in range(core._PROJECT_TV_IDS_WORKERS)]
    for pid in busy:
        assert core._project_tv_ids(c, pid, wait=0) is None         # 读起来了, 不等
    assert _until(lambda: set(busy) <= set(reads)), "线程都占着"
    sink: dict = {}
    try:
        out = _borrow(c, sink)
    finally:
        gate.set()
    assert sink["w62"] == {"g": "unmapped"} and len(out["lessons"]) == len(CARDS), (sink.get("w62"), out["status"])
    assert out["status"] == lib.BORROW_BORROWED and reads.count(PID) == 1
    assert _until(lambda: not core._project_tv_ids_running), "别的项目那几读也收完, 不留到下一条用例"


def test_the_access_check_counts_inside_the_borrow_lessons_wait(monkeypatch):
    """borrow_lessons 那一份等待(BORROW_LESSONS_WAIT_SEC)从进这个工具算起: 归属校验那一读(同步读库)原来在计时之前, 库慢的
    时候整次回包是那一读加上整整一份。现在从那一份里扣: 1 秒的一份、归属校验 0.6 秒, 1 秒左右就回(原来 1.6 秒)。到点那一份
    回包不变, elapsed_ms 照旧是那一份。"""
    _cover_reads(monkeypatch)
    monkeypatch.setattr(config, "BORROW_LESSONS_WAIT_SEC", 1.0)
    _librarian(monkeypatch, wait=True)
    _at(monkeypatch, T_GIVE)
    real = store.project_row
    rows: list = []

    def slow_row(sb, pid):
        rows.append(pid)
        time.sleep(0.6)
        return real(sb, pid)
    monkeypatch.setattr(store, "project_row", slow_row)
    sink: dict = {}
    t0 = time.monotonic()
    out = _borrow(_client(), sink)
    took = time.monotonic() - t0
    assert rows == [PID] and sink["w62"] == {"g": "give"}
    assert out["status"] == lib.BORROW_TIMEOUT and out["elapsed_ms"] == 1000
    assert out["detail"] == core.BORROW_STILL_SELECTING_NOTE
    assert 0.9 <= took < 1.45, f"归属校验 0.6 秒算在 1 秒里面, 不是 1.6 秒({took:.2f}s)"


@pytest.mark.parametrize("when", [T_GIVE, T_WITHHOLD])
def test_a_borrow_stamps_the_moment_its_group_was_fixed(monkeypatch, when):
    """借卡那一处记组的同时记下组定下来的那一刻(w62_at, UTC epoch 秒; 复审 on aw#187), calllog 写成 meta.w62_at。组本身和
    原来一样。"""
    _cover_reads(monkeypatch)
    _librarian(monkeypatch)
    _at(monkeypatch, when)
    sink: dict = {}
    _borrow(_client(), sink)
    assert sink["w62"] == {"g": "give" if when == T_GIVE else "withhold"}
    assert sink["w62_at"] == int(when.timestamp())
    row = calllog.build({"tool": "borrow_lessons", "channel": "rest", "user_id": None, "args": {}, "sink": sink,
                         "elapsed_ms": 5, "result": {}, "outcome": "ok"})
    assert row["meta"]["w62_at"] == int(when.timestamp()) and row["meta"]["w62"] == sink["w62"]
