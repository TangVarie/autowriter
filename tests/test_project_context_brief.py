"""项目背景卡进简报、写手能贴资料(docs/deskcore.md §3.45「上线」那一段)。

钉住:
  · 没有卡(一版都没有 / 表还没建 / 开关关着): 简报和这一节之前一个字节都不差;
  · 有卡: stable = 注入防护那句 + 项目原来的 system_prompt + 渲染好的卡; 项目自己的规则 ≥ 10 条用精简版; counts.context;
    不合格的卡不进简报(fail closed); 读挂了简报照给;
  · 一个新项目带满一张卡的回包(按 JSON 字符数算)不到 8192, 卡整段落在头 4096 里(DSH 裁大结果留头 4096 + 尾 1024);
  · 发给馆员的: 只有空着的 system_prompt 那一格多一行词表里的词, 只给没接 TV 的项目(2027-02-08 之前), 接了 TV 的、认不出
    接没接的、原来有 system_prompt 的、品类是「其他」的一个字节都不变; 卡上的事实、背景、调性一个字都不出去;
    open_project 和接着那次 borrow_lessons 发出去的 brief 摘要一样;
  · 存档那一行指标里的 context {v, level};
  · project_context 工具: 存 / 重复 / 超长 400 / 存不上说清楚 / 读卡; 归属照常校验; 资料原文不进日志、不进回包;
  · create_project 新建时带 context_next; 协议版本不动(00ff79b30fcc), 工具在 OUTSIDE_PROTOCOL 里、落点都在。

全部是合成数据: 「栖木课堂」是虚构的品牌。
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone

import pytest

import config
import librarian_client as lib
import memory
from deskcore import context, core, store, tools
from tests.fakes import FakeClient
from tests.test_project_context_card import card

ME = "11111111-1111-1111-1111-111111111111"
STRANGER = "22222222-2222-2222-2222-222222222222"
PID = "cccccccc-0000-0000-0000-00000000000a"
CANARY = "卡面标记丙CTXB"
SYNTHETIC_PROMPT = "你是一个写文案的助手。"


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(core, "_ctx_memo", {})
    monkeypatch.setattr(core, "_ctx_mapped_memo", {})
    monkeypatch.setattr(core, "_ctx_shown", {})
    monkeypatch.setattr(core, "_ctx_missing_warned", {"warned": False})
    monkeypatch.setattr(core, "_borrowed_arms", {})
    monkeypatch.setattr(core, "_patterns_shown", {})
    monkeypatch.setattr(core, "_lessons_shown", {})
    monkeypatch.setattr(core, "_borrows_running", {})
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)
    monkeypatch.setattr(config, "RULE_COMPILE_AUTO", False)
    monkeypatch.setattr(core, "flywheel_arm", lambda pid, uid, **kw: "patterns")
    monkeypatch.delenv(core.CONTEXT_CARD_ENV, raising=False)
    monkeypatch.delenv(core.CONTEXT_LIBRARIAN_ENV, raising=False)
    monkeypatch.setattr(core, "_utcnow", lambda: datetime(2026, 12, 20, 6, tzinfo=timezone.utc))
    # 发牌先验的预热会在两次简报之间把 project_now 从 warming 变成 ok(带时刻): 这里比的是卡, 不让它掺进来
    monkeypatch.setattr(core.priors, "warm", lambda *a, **k: None)
    monkeypatch.setattr(core.project_now, "warm_desk", lambda *a, **k: None)


class _Librarian:
    def __init__(self):
        self.briefs: list[dict] = []

    def __call__(self, brief, *, status=None):
        self.briefs.append(json.loads(json.dumps(brief, ensure_ascii=False, default=str)))
        if status is not None:
            status.update({"state": lib.BORROW_EMPTY, "count": 0, "elapsed_ms": 3, "detail": "", "patterns": []})
        return []


@pytest.fixture
def librarian(monkeypatch):
    fake = _Librarian()
    monkeypatch.setattr(lib, "fetch_flywheel_lessons", fake)
    return fake


def _rule(i: int, scope: str = "project") -> dict:
    return {"id": f"m{i:03d}", "project_id": PID, "user_id": ME, "content": f"第{i}条写法偏好", "severity": "soft",
            "scope": scope, "status": "confirmed", "memory_type": None, "created_at": f"2026-11-{(i % 28) + 1:02d}",
            "frequency": 1, "applicability": None, "rule_kind": None, "rule_payload": None, "muted_until": None}


def _ctx_row(version=1, status="ready", c=None, **kw):
    return {"id": f"ctx{version}", "project_id": PID, "version": version, "status": status,
            "card": c, "error_class": None, "created_at": "2026-12-08T06:00:00+00:00",
            "ready_at": "2026-12-08T07:00:00+00:00" if status == "ready" else None, "materials": "", "parts": [],
            **kw}


def _client(*, ctx=(), rules=0, system_prompt="", mapped=False, tables=None) -> FakeClient:
    rows = {"projects": [{"id": PID, "name": "栖木课堂-秋招", "brand": "栖木课堂", "owner_id": ME,
                          "system_prompt": system_prompt, "calibration_notes": "", "tactics": "[]",
                          "default_params": "{}"}],
            "memories": [_rule(i) for i in range(rules)], "user_calibration_notes": [], "items": [], "versions": [],
            "batches": [], "draft_fingerprints": [], "angle_ledger": [], "style_edits": [],
            "project_context": list(ctx),
            "tv_project_map": [{"tv_project_id": "TV_SAMPLE_1", "project_id": PID, "ingest_target": True}] if mapped
            else []}
    rows.update(tables or {})
    return FakeClient(rows=rows)


def _brief(c, **kw) -> dict:
    return core.build_writing_brief(c, PID, user_id=ME, brief=kw or {})


def _strip_volatile(out: dict) -> dict:
    out = json.loads(json.dumps(out, ensure_ascii=False, default=str))
    out.get("lessons_status", {}).pop("elapsed_ms", None)
    return out


# ══════════════════════════════════════════════════════════════════════
# 没有卡: 一个字节都不差
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("how", ["no_rows", "table_missing", "switch_off", "only_retired"])
def test_without_a_card_the_brief_is_byte_identical(monkeypatch, librarian, how):
    monkeypatch.setenv(core.CONTEXT_CARD_ENV, "0")
    baseline = _strip_volatile(_brief(_client(system_prompt=SYNTHETIC_PROMPT)))
    assert "context" not in baseline["counts"]
    assert baseline["stable"] == memory._PROMPT_INJECTION_GUARD + "\n\n" + SYNTHETIC_PROMPT
    monkeypatch.delenv(core.CONTEXT_CARD_ENV)
    core._ctx_memo.clear()
    if how == "no_rows":
        c = _client(system_prompt=SYNTHETIC_PROMPT)
    elif how == "only_retired":
        c = _client(system_prompt=SYNTHETIC_PROMPT, ctx=[_ctx_row(1, "retired", card())])
    elif how == "switch_off":
        monkeypatch.setenv(core.CONTEXT_CARD_ENV, "off")
        c = _client(system_prompt=SYNTHETIC_PROMPT, ctx=[_ctx_row(1, "ready", card())])
    else:
        class Missing(FakeClient):
            def _execute(self, q):
                if q.table_name == "project_context":
                    raise RuntimeError("PGRST205 Could not find the table 'autowriter.project_context' in the schema cache")
                return super()._execute(q)
        c = Missing(rows=_client(system_prompt=SYNTHETIC_PROMPT).rows)
    assert json.dumps(_strip_volatile(_brief(c)), ensure_ascii=False, sort_keys=False) == \
        json.dumps(baseline, ensure_ascii=False, sort_keys=False)
    assert librarian.briefs[0] == librarian.briefs[-1], "发给馆员的也一样"


def test_a_missing_table_warns_once(librarian, caplog):
    class Missing(FakeClient):
        def _execute(self, q):
            if q.table_name == "project_context":
                raise RuntimeError("PGRST205 Could not find the table 'autowriter.project_context' in the schema cache")
            return super()._execute(q)
    caplog.set_level(logging.WARNING)
    c = Missing(rows=_client().rows)
    _brief(c)
    core._ctx_memo.clear()
    _brief(c)
    assert caplog.text.count("024_project_context") == 1


# ══════════════════════════════════════════════════════════════════════
# 有卡
# ══════════════════════════════════════════════════════════════════════

def test_a_ready_card_rides_in_stable_after_the_guard_and_the_legacy_prompt(librarian):
    c = _client(system_prompt=SYNTHETIC_PROMPT, ctx=[_ctx_row(2, "ready", card())])
    out = _brief(c)
    want = context.render(card(), context.FULL, version=2, built_at="2026-12-08T07:00:00+00:00")
    assert out["stable"] == memory._PROMPT_INJECTION_GUARD + "\n\n" + SYNTHETIC_PROMPT + "\n\n" + want
    assert out["counts"]["context"] == {"status": "ready", "v": 2, "level": "full"}
    assert out["p0"] == "" and "项目背景卡" not in (out["p1"] or ""), "卡只在 stable 里"


def test_a_desk_project_with_an_empty_prompt_gets_guard_then_card(librarian):
    out = _brief(_client(ctx=[_ctx_row(1, "ready", card())]))
    assert out["stable"].startswith(memory._PROMPT_INJECTION_GUARD + "\n\n项目背景卡 v1（12-08")


def test_ten_project_rules_switch_to_the_compact_card(librarian):
    nine = _brief(_client(ctx=[_ctx_row(1, "ready", card())], rules=9))
    assert nine["counts"]["context"]["level"] == "full"
    core._ctx_memo.clear()
    c = _client(ctx=[_ctx_row(1, "ready", card())], rules=10)
    c.rows["memories"].append(_rule(99, scope="global"))
    out = _brief(c)
    assert out["counts"]["context"] == {"status": "ready", "v": 1, "level": "compact"}
    want = context.render(card(), context.COMPACT, version=1, built_at="2026-12-08T07:00:00+00:00")
    assert out["stable"].endswith(want) and len(want) <= context.CAPS[context.COMPACT]
    assert "【背景】" not in out["stable"]


def test_global_rules_do_not_count_towards_compact(librarian):
    c = _client(ctx=[_ctx_row(1, "ready", card())], rules=9)
    c.rows["memories"] += [_rule(100 + i, scope="global") for i in range(5)]
    assert _brief(c)["counts"]["context"]["level"] == "full"


def test_an_invalid_card_fails_closed(librarian, caplog):
    caplog.set_level(logging.WARNING)
    bad = card(category={"tv": "宠物", "basis": "model"}, background=CANARY)
    out = _brief(_client(ctx=[_ctx_row(3, "ready", bad), _ctx_row(2, "ready", card())]))
    assert out["counts"]["context"] == {"status": "invalid", "v": 3, "level": None}
    assert out["stable"] == memory._PROMPT_INJECTION_GUARD, "不合格的那一版不渲染, 也不悄悄退回上一版(退版本是负责人的事)"
    assert CANARY not in caplog.text and "category.tv:not_in_vocab" in caplog.text
    assert "system_prompt" in librarian.briefs[-1] and not librarian.briefs[-1]["system_prompt"]


def test_pending_failed_and_unreadable_states_are_counted_without_a_card(librarian, monkeypatch):
    out = _brief(_client(ctx=[_ctx_row(1, "pending")]))
    assert out["counts"]["context"] == {"status": "pending", "v": None, "level": None}
    core._ctx_memo.clear()
    out = _brief(_client(ctx=[_ctx_row(1, "failed", error_class="budget")]))
    assert out["counts"]["context"] == {"status": "failed", "v": None, "level": None}
    core._ctx_memo.clear()
    out = _brief(_client(ctx=[_ctx_row(1, "ready", card()), _ctx_row(2, "building")]))
    assert out["counts"]["context"] == {"status": "ready", "v": 1, "level": "full"}, "新的一版在整理时照用旧的"

    def boom(*a, **k):
        raise RuntimeError("connection reset")
    monkeypatch.setattr(store, "current_context", boom)
    core._ctx_memo.clear()
    out = _brief(_client(ctx=[_ctx_row(1, "ready", card())]))
    assert out["counts"]["context"] == {"status": "unavailable", "v": None, "level": None}
    assert out["stable"] == memory._PROMPT_INJECTION_GUARD and out["p0"] == "", "读挂了简报照给"


def test_the_card_is_read_once_per_ten_minutes(librarian, monkeypatch):
    c = _client(ctx=[_ctx_row(1, "ready", card())])
    clock = [1000.0]
    monkeypatch.setattr(core.time, "monotonic", lambda: clock[0])
    _brief(c)
    _brief(c)
    reads = [x for x in c.calls if x["table"] == "project_context"]
    assert len(reads) == 1
    c.rows["project_context"].append(_ctx_row(2, "ready", card()))
    clock[0] += core.CONTEXT_MEMO_TTL_SEC + 1
    assert _brief(c)["counts"]["context"]["v"] == 2, "新整理好的卡最多十分钟后进简报"


def test_a_new_project_reply_with_a_full_card_stays_under_the_pruner(librarian, monkeypatch):
    """DSH 把超过 8192 字的工具结果裁成头 4096 + 尾 1024(writing-desk.patch.yml)。一个新项目(没有规则、没有历史)
    带一张放满了的 full 卡, 回包不到 8192, 卡整段落在头 4096 里。按 JSON 文本的字符数算(和 DSH 一样)。"""
    facts = [{"id": f"F{i}", "text": "栖木课堂的课程安排写得很清楚的一条事实" + "甲" * 40,
              "quote": "栖木课堂的课程安排写得很清楚的一条事实" + "甲" * 40, "sayable": "yes"} for i in range(1, 9)]
    big = card(facts=facts, background="背景句子写得比较长一点。" * 25, direction="方向句子写得比较长。" * 18)
    assert context.validate(big) == []
    c = _client(ctx=[_ctx_row(1, "ready", big)])
    monkeypatch.setattr(core, "sb", lambda: c)
    out = tools.open_project(PID, _user_id=ME)
    text = json.dumps(out, ensure_ascii=False)
    rendered = context.render(big, context.FULL, version=1, built_at="2026-12-08T07:00:00+00:00")
    assert len(rendered) > 1000, "这张卡要接近 full 的上限才测得到东西"
    assert len(text) < 8192, len(text)
    tail = json.dumps(rendered, ensure_ascii=False)[1:-1][-60:]
    assert text.index(tail) + len(tail) <= 4096, "卡整段在头 4096 里"


# ══════════════════════════════════════════════════════════════════════
# 给馆员的那一行
# ══════════════════════════════════════════════════════════════════════

def _canary_card() -> dict:
    c = card(background="栖木课堂" + CANARY + "是一家虚构的机构。", distinct=CANARY)
    c["facts"][2]["text"] = CANARY + "试听"
    c["facts"][2]["quote"] = CANARY + "试听"
    c["tone"]["voice"] = CANARY
    return c


def test_an_unmapped_desk_project_sends_one_vocabulary_line_and_nothing_else(librarian):
    out = _brief(_client(ctx=[_ctx_row(1, "ready", _canary_card())]))
    sent = librarian.briefs[-1]
    assert sent["system_prompt"] == "品类：教育；人群：学生党、年轻女性"
    words = sent["system_prompt"].replace("品类：", " ").replace("；人群：", " ").replace("、", " ").split()
    assert set(words) <= set(context.CATEGORIES) | set(context.AUDIENCES)
    assert CANARY not in json.dumps(librarian.briefs, ensure_ascii=False), "卡上的事实、背景、调性一个字都不出去"
    assert CANARY in out["stable"], "卡本身照样进简报(只是不出去)"


def _sent_without_line(**kw) -> dict:
    return {k: v for k, v in kw.items()}


@pytest.mark.parametrize("case", ["mapped", "mapping_unknown", "legacy_prompt", "category_other", "line_off",
                                  "card_off", "no_card"])
def test_everyone_else_sends_exactly_what_they_sent_before(librarian, monkeypatch, case):
    kw = {"ctx": [_ctx_row(1, "ready", card())]}
    if case == "mapped":
        kw["mapped"] = True
    elif case == "legacy_prompt":
        kw["system_prompt"] = SYNTHETIC_PROMPT
    elif case == "category_other":
        kw["ctx"] = [_ctx_row(1, "ready", card(category={"tv": "其他", "basis": "model"}))]
    elif case == "line_off":
        monkeypatch.setenv(core.CONTEXT_LIBRARIAN_ENV, "0")
    elif case == "card_off":
        monkeypatch.setenv(core.CONTEXT_CARD_ENV, "0")
    elif case == "no_card":
        kw["ctx"] = []
    c = _client(**kw)
    if case == "mapping_unknown":
        real = store.tv_projects_of

        def boom(sb, pid):
            raise RuntimeError("read timeout")
        monkeypatch.setattr(store, "tv_projects_of", boom)
    _brief(c)
    with_ctx = librarian.briefs[-1]
    # 同一个项目, 一张卡都没有、什么开关都不动: 那就是这一节之前发的样子
    monkeypatch.setenv(core.CONTEXT_CARD_ENV, "0")
    core._ctx_memo.clear()
    _brief(_client(**{k: v for k, v in kw.items() if k != "ctx"}))
    assert with_ctx == librarian.briefs[-1], case
    expected = SYNTHETIC_PROMPT if case == "legacy_prompt" else ""
    assert (with_ctx["system_prompt"] or "") == expected
    if case == "mapping_unknown":
        monkeypatch.setattr(store, "tv_projects_of", real)


def test_after_the_w62_window_mapped_projects_get_the_line_too(librarian, monkeypatch):
    monkeypatch.setattr(core, "_utcnow", lambda: datetime(2027, 2, 7, 15, 59, tzinfo=timezone.utc))   # 北京 02-07 23:59
    _brief(_client(ctx=[_ctx_row(1, "ready", card())], mapped=True))
    assert not librarian.briefs[-1]["system_prompt"]
    monkeypatch.setattr(core, "_utcnow", lambda: datetime(2027, 2, 7, 16, 0, tzinfo=timezone.utc))    # 北京 02-08 00:00
    core._ctx_memo.clear()
    _brief(_client(ctx=[_ctx_row(1, "ready", card())], mapped=True))
    assert librarian.briefs[-1]["system_prompt"] == "品类：教育；人群：学生党、年轻女性"


def test_the_mapping_read_happens_only_when_the_line_is_possible(librarian):
    def maps(c):
        return len([x for x in c.calls if x["table"] == "tv_project_map"])
    base = _client()
    _brief(base)
    n0 = maps(base)                                      # 简报别处本来就有的读(和卡无关)
    c = _client(ctx=[_ctx_row(1, "ready", card(category={"tv": "其他", "basis": "model"}))])
    _brief(c)
    assert maps(c) == n0, "给不出那一行(品类是「其他」)就不为它读接没接 TV"
    core._ctx_memo.clear()
    c = _client(ctx=[_ctx_row(1, "ready", card())])
    _brief(c)
    _brief(c)
    assert maps(c) == 2 * n0 + 1, "接没接 TV 只多读一次, 也记 10 分钟"


def test_open_project_and_the_follow_up_borrow_send_the_same_brief(librarian):
    c = _client(ctx=[_ctx_row(1, "ready", card())])
    out = _brief(c, tactic="试听", draft_topic="第一次试听")
    core.borrow_lessons(c, PID, user_id=ME, flywheel_arm=out["flywheel_arm"], tactic="试听", draft_topic="第一次试听")
    first, second = librarian.briefs[-2], librarian.briefs[-1]

    def digest(b):
        return hashlib.sha256(json.dumps(b, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    assert digest(first) == digest(second) and first["system_prompt"]
    project = store.project_row(c, PID)
    assert core._borrow_running_key(project, {"tactic": "试听", "draft_topic": "第一次试听"}, "patterns") == \
        core._borrow_running_key(project, {"tactic": "试听", "draft_topic": "第一次试听"}, "patterns")


def test_borrow_lessons_alone_reads_the_card_itself(librarian):
    c = _client(ctx=[_ctx_row(1, "ready", card())])
    core.borrow_lessons(c, PID, user_id=ME)
    assert librarian.briefs[-1]["system_prompt"] == "品类：教育；人群：学生党、年轻女性"


# ══════════════════════════════════════════════════════════════════════
# 存档那一行指标
# ══════════════════════════════════════════════════════════════════════

def test_commit_meta_records_which_card_the_brief_carried(librarian, monkeypatch):
    assert core._commit_side_meta(PID, ME, None).get("context") is None
    _brief(_client(ctx=[_ctx_row(4, "ready", card())], rules=12))
    assert core._commit_side_meta(PID, ME, None)["context"] == {"v": 4, "level": "compact"}
    clock = core.time.monotonic() + core.CONTEXT_SHOWN_TTL_SEC + 1
    monkeypatch.setattr(core.time, "monotonic", lambda: clock)
    assert "context" not in core._commit_side_meta(PID, ME, None), "12 小时以前的不算"


# ══════════════════════════════════════════════════════════════════════
# project_context 工具
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture
def tool_client(monkeypatch):
    c = _client()
    monkeypatch.setattr(core, "sb", lambda: c)
    return c


def test_tool_stores_a_paste_and_answers_with_numbers_only(tool_client, caplog):
    caplog.set_level(logging.DEBUG)
    text = CANARY + "栖木课堂的课程资料。" * 20
    out = tools.project_context(PID, materials=text, direction="先讲适合谁", _user_id=ME)
    assert out == {"status": "queued", "received_chars": len(text), "part": 1, "version": 1,
                   "note": f"资料收到{len(text)}字，背景卡几分钟后整理好，以后打开这个项目会带上；这一场照你贴的资料写。"}
    [row] = tool_client.rows["project_context"]
    assert row["materials"] == text and row["direction"] == "先讲适合谁" and row["parts"][0]["src"] == "tool"
    again = tools.project_context(PID, materials=text, _user_id=ME)
    assert again["status"] == "duplicate" and again["duplicate"] is True and len(tool_client.rows["project_context"]) == 1
    assert CANARY not in caplog.text and CANARY not in json.dumps([out, again], ensure_ascii=False)


def test_tool_rejects_an_overlong_part_as_input(tool_client):
    with pytest.raises(tools.InvalidInput) as e:
        tools.project_context(PID, materials="字" * 12001, _user_id=ME)
    assert "12000" in str(e.value) and tool_client.rows["project_context"] == []


def test_tool_says_not_stored_when_the_table_is_missing_or_busy(tool_client, monkeypatch):
    def missing(*a, **k):
        raise RuntimeError("PGRST205 Could not find the table 'autowriter.project_context' in the schema cache")
    monkeypatch.setattr(store, "insert_context_part", missing)
    out = tools.project_context(PID, materials="资料", _user_id=ME)
    assert out["status"] == "not_stored" and "不影响写稿" in out["note"] and "不用重试" in out["note"]

    def busy(*a, **k):
        raise store.ContextBusy("撞上了")
    monkeypatch.setattr(store, "insert_context_part", busy)
    out = tools.project_context(PID, materials="资料", _user_id=ME)
    assert out["status"] == "not_stored" and "再交一次" in out["note"]

    def other(*a, **k):
        raise RuntimeError("connection reset")
    monkeypatch.setattr(store, "insert_context_part", other)
    with pytest.raises(RuntimeError):
        tools.project_context(PID, materials="资料", _user_id=ME)


def test_tool_checks_ownership_and_identity(tool_client):
    with pytest.raises(PermissionError):
        tools.project_context(PID, materials="资料", _user_id=STRANGER)
    with pytest.raises(PermissionError):
        tools.project_context(PID, _user_id=None)
    with pytest.raises(core.ProjectNotFound):
        tools.project_context("cccccccc-0000-0000-0000-0000000000ff", _user_id=ME)
    assert tool_client.rows["project_context"] == []


def test_tool_read_shows_the_card_or_says_where_it_is(tool_client):
    out = tools.project_context(PID, _user_id=ME)
    assert out["status"] == "none" and out["card"] is None and "project_context" in out["note"]
    tool_client.rows["project_context"] = [_ctx_row(1, "pending")]
    assert tools.project_context(PID, _user_id=ME)["status"] == "pending"
    tool_client.rows["project_context"] = [_ctx_row(1, "ready", card()), _ctx_row(2, "building")]
    out = tools.project_context(PID, _user_id=ME)
    assert out["status"] == "ready" and out["version"] == 1
    assert out["card"] == context.render(card(), context.SHOW, version=1, built_at="2026-12-08T07:00:00+00:00")
    assert out["gaps"] == ["价格", "老师的资历"] and "第1版" in out["note"] and "新的一版正在整理" in out["note"]
    tool_client.rows["project_context"] = [_ctx_row(1, "ready", card(category={"tv": "宠物", "basis": "model"}))]
    out = tools.project_context(PID, _user_id=ME)
    assert out["status"] == "invalid" and out["card"] is None
    tool_client.rows["project_context"] = [_ctx_row(1, "failed", error_class="budget")]
    assert tools.project_context(PID, _user_id=ME)["status"] == "failed"


def test_create_project_asks_once_for_materials_only_when_it_created_one(monkeypatch):
    c = FakeClient(rows={"projects": []})
    monkeypatch.setattr(core, "sb", lambda: c)
    monkeypatch.setattr(core, "judge_setup_notice", lambda *a, **k: None, raising=False)
    out = tools.create_project("栖木课堂-春招", brand="栖木课堂", _user_id=ME)
    assert out["created"] is True and out["context_next"] == tools.CONTEXT_NEXT
    again = tools.create_project("栖木课堂-春招", brand="栖木课堂", _user_id=ME)
    assert again["created"] is False and "context_next" not in again


# ══════════════════════════════════════════════════════════════════════
# 协议不动
# ══════════════════════════════════════════════════════════════════════

def test_protocol_version_is_unchanged_and_the_tool_lives_outside_it():
    from tests.test_protocol_tool import OUTSIDE_PROTOCOL
    assert tools.protocol_text()[1] == "00ff79b30fcc"
    assert "project_context" in tools.TOOLS and tools.TOOLS["project_context"] == (tools.project_context, True)
    assert "project_context" in OUTSIDE_PROTOCOL and "`project_context`" not in tools.get_protocol()["protocol"]
    doc = tools.project_context.__doc__
    assert "原样贴" in doc and "≤12000 字一段, 最多 4 段" in doc
    assert "project_context" in tools.CONTEXT_NEXT and "12000" in tools.CONTEXT_NEXT
    assert "project_context" in tools.record_rule.__doc__ and "project_context" in tools.open_project.__doc__
    assert "_safe(" not in __import__("inspect").getsource(tools.project_context), "写: 不包 _safe"
