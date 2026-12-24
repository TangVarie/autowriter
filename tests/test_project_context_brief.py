"""项目背景卡进简报、写手能贴资料(docs/deskcore.md §3.47「上线」那一段)。

钉住:
  · 没有卡(一版都没有 / 表还没建 / 开关关着): 简报和这一节之前一个字节都不差;
  · 有卡: stable = 注入防护那句 + 项目原来的 system_prompt + 渲染好的卡; 项目自己的规则 ≥ 10 条用精简版; counts.context;
    不合格的卡不进简报(fail closed; 出处不是那一版资料里的原文也算); 什么形状的怪卡都不会让 open_project 挂掉、
    project_context 读卡也不会; 读挂了简报照给;
  · 一个新项目带满一张卡的回包(按 JSON 字符数算)不到 8192, 卡整段落在头 4096 里(DSH 裁大结果留头 4096 + 尾 1024);
  · 发给馆员的: 只有空着的 system_prompt 那一格多一行词表里的词, 只给没接 TV 的项目(2027-02-08 之前), 接了 TV 的、认不出
    接没接的、原来有 system_prompt 的、品类是「其他」的、开关没开(默认关)的一个字节都不变; 卡上的事实、背景、调性一个字
    都不出去; 接没接 TV 看 W-62 那份备忘(_project_tv_ids), 和定组用的是同一个答案; open_project 和接着那次 borrow_lessons
    发出去的 brief 摘要一样; borrow_lessons 不为这一行读库(慢的库不会把它推过等待的上限);
  · 存档那一行指标里的 context {v, level}; 最近那次简报没带卡就没有;
  · project_context 工具: 存 / 重复 / 超长 400 / 存不上说清楚 / 只给方向也存 / 丢了上一版的几段照实说 / 读卡; 归属照常校验;
    资料原文不进日志、不进回包;
  · create_project 新建时带 context_next; 协议里写了什么时候调这个工具、落点都在。

全部是合成数据: 「栖木课堂」是虚构的品牌。
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone

import pydantic_core
import pytest

import config
import librarian_client as lib
import memory
from deskcore import context, core, priors, store, tools
from tests.fakes import FakeClient
from tests.test_mcp_surface_v1 import PINNED_PROTOCOL_VERSION
from tests.test_project_context_card import card

ME = "11111111-1111-1111-1111-111111111111"
STRANGER = "22222222-2222-2222-2222-222222222222"
PID = "cccccccc-0000-0000-0000-00000000000a"
CANARY = "卡面标记丙CTXB"
SYNTHETIC_PROMPT = "你是一个写文案的助手。"


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(core, "_ctx_memo", {})
    monkeypatch.setattr(core, "_project_tv_ids_memo", {})
    monkeypatch.setattr(core, "_ctx_shown", {})
    monkeypatch.setattr(core, "_ctx_missing_warned", {"warned": False})
    monkeypatch.setattr(core, "_borrowed_arms", {})
    monkeypatch.setattr(core, "_patterns_shown", {})
    monkeypatch.setattr(core, "_lessons_shown", {})
    monkeypatch.setattr(core, "_borrows_running", {})
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)
    monkeypatch.setattr(config, "RULE_COMPILE_AUTO", False)
    monkeypatch.setattr(core, "flywheel_arm", lambda pid, uid, **kw: "patterns")
    # 卡进简报的开关默认关(12-02, 影子试跑); 这里的用例大多要看它开着时的样子, 默认关着的单独测
    monkeypatch.setenv(core.CONTEXT_CARD_ENV, "1")
    # 给馆员那一行的开关默认关(前提是 TV 的成熟度 #4 上线, D-191); 这里的用例大多要看它开着时的样子, 关着的单独测
    monkeypatch.setenv(core.CONTEXT_LIBRARIAN_ENV, "1")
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


def _materials_for(c) -> str:
    """一份合成的「资料原文」: 卡上每条事实的出处都在里面(简报要核出处是不是资料原文)。"""
    quotes = [f.get("quote") for f in (c or {}).get("facts") or [] if isinstance(f, dict) and isinstance(f.get("quote"), str)]
    return "栖木课堂的资料。\n" + "\n".join(quotes)


def _ctx_row(version=1, status="ready", c=None, **kw):
    return {"id": f"ctx{version}", "project_id": PID, "version": version, "status": status,
            "card": c, "error_class": None, "created_at": "2026-12-08T06:00:00+00:00",
            "ready_at": "2026-12-08T07:00:00+00:00" if status == "ready" else None,
            "materials": kw.pop("materials", _materials_for(c if isinstance(c, dict) else None)), "parts": [], **kw}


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
    monkeypatch.setenv(core.CONTEXT_CARD_ENV, "1")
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


@pytest.mark.parametrize("path,value", [("tone.stance", ["stealth"]), ("audience.labels", [{"x": 1}]),
                                        ("facts", [{"id": "F1", "text": ["一"], "quote": {"q": 1}}]),
                                        ("category", ["教育"]), ("meta", {"version": [1]})])
def test_a_malformed_card_fails_closed_and_never_breaks_open_project(librarian, monkeypatch, path, value):
    """复审 12-01: tone.stance 是个列表、人群词是个 dict 时 validate 抛 TypeError, open_project 每次都挂(异常不进备忘),
    project_context 读卡回 500。现在只是这一版不合格。"""
    bad = card()
    node = bad
    keys = path.split(".")
    for k in keys[:-1]:
        node = node[k]
    node[keys[-1]] = value
    c = _client(ctx=[_ctx_row(1, "ready", bad, materials="栖木课堂的资料。")])
    out = _brief(c)
    assert out["counts"]["context"] == {"status": "invalid", "v": 1, "level": None}
    assert out["stable"] == memory._PROMPT_INJECTION_GUARD and "p0" in out
    assert not librarian.briefs[-1]["system_prompt"]
    monkeypatch.setattr(core, "sb", lambda: c)
    read = tools.project_context(PID, _user_id=ME)
    assert read["status"] == "invalid" and read["card"] is None and read["version"] == 1


def test_a_card_whose_quotes_are_not_in_its_materials_fails_closed(librarian, caplog, monkeypatch):
    caplog.set_level(logging.WARNING)
    c = _client(ctx=[_ctx_row(1, "ready", card(), materials="栖木课堂的资料：一对一课程共12节，每节60分钟。")])
    out = _brief(c)
    assert out["counts"]["context"] == {"status": "invalid", "v": 1, "level": None}
    assert "facts[2].quote:not_in_materials" in caplog.text and "栖木课堂的资料" not in caplog.text
    monkeypatch.setattr(core, "sb", lambda: c)
    assert tools.project_context(PID, _user_id=ME)["status"] == "invalid"


def test_an_unusable_row_is_invalid_not_an_error(librarian, monkeypatch):
    monkeypatch.setattr(store, "current_context", lambda sb, pid: {"ready": ["不是一行"], "open": None, "failed": None})
    out = _brief(_client())
    assert out["counts"]["context"] == {"status": "invalid", "v": None, "level": None}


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
    reads = [x for x in c.calls if x["table"] == "project_context" and ("eq", "status", "ready") in x["filters"]]
    assert len(reads) == 1
    c.rows["project_context"].append(_ctx_row(2, "ready", card()))
    clock[0] += core.CONTEXT_MEMO_TTL_SEC + 1
    assert _brief(c)["counts"]["context"]["v"] == 2, "新整理好的卡最多十分钟后进简报"


DSH_PRUNE_AT, DSH_HEAD, DSH_TAIL = 8192, 4096, 1024


def _wire(out) -> str:
    """回包在 MCP 线上的样子: FastMCP 把工具结果写成 indent=2 的 JSON(mcp 的 func_metadata 用的就是这一个调用)。"""
    return pydantic_core.to_json(out, fallback=str, indent=2).decode()


def _after_dsh(text: str) -> str:
    """DSH 把超过 8192 字的工具结果裁成头 4096 + 尾 1024(writing-desk.patch.yml)。"""
    return text if len(text) <= DSH_PRUNE_AT else text[:DSH_HEAD] + text[-DSH_TAIL:]


def _big_card() -> dict:
    facts = [{"id": f"F{i}", "text": "栖木课堂的课程安排写得很清楚的一条事实" + "甲" * 40,
              "quote": "栖木课堂的课程安排写得很清楚的一条事实" + "甲" * 40, "sayable": "yes"} for i in range(1, 9)]
    return card(facts=facts, background="背景句子写得比较长一点。" * 25, direction="方向句子写得比较长。" * 18)


def _lesson(i: int, why: int) -> dict:
    """一张合成的经验卡(形状同馆员回的; 生产里一张就上千字)。marker 用来看裁过之后它还在不在。"""
    return {"source_note_id": f"note-{i}", "title": f"第{i}张卡的标题" + "题" * 20, "hook_type": "反差",
            "structure": "三段", "why_it_worked": "为什么起量" + "因" * why, "transferable_tactic": "可借的打法" + "法" * 460,
            "borrow_what": "钩子", "why_relevant": "同品类", "excerpt": None, "marker": f"LESSON_MARK_{i}"}


def _open_with_lessons(monkeypatch, ctx, *, n: int = 5, why: int = 390, rules: int = 0) -> dict:
    def borrowed(brief, *, status=None):
        if status is not None:
            status.update({"state": lib.BORROW_BORROWED, "count": n, "elapsed_ms": 7, "detail": "", "patterns": []})
        return [_lesson(i, why) for i in range(1, n + 1)]
    monkeypatch.setattr(lib, "fetch_flywheel_lessons", borrowed)
    c = _client(ctx=ctx, rules=rules)
    monkeypatch.setattr(core, "sb", lambda: c)
    return tools.open_project(PID, _user_id=ME)


def test_a_new_project_reply_with_a_full_card_stays_under_the_pruner(librarian, monkeypatch):
    """一个新项目(没有规则、没有历史、没借到卡)带一张放满了的 full 卡: 线上的回包(indent=2)不到 8192, 卡整段落在头 4096 里,
    full 照给。"""
    big = _big_card()
    assert context.validate(big) == []
    c = _client(ctx=[_ctx_row(1, "ready", big)])
    monkeypatch.setattr(core, "sb", lambda: c)
    out = tools.open_project(PID, _user_id=ME)
    wire = _wire(out)
    rendered = context.render(big, context.FULL, version=1, built_at="2026-12-08T07:00:00+00:00")
    assert len(rendered) > 1000, "这张卡要接近 full 的上限才测得到东西"
    assert out["counts"]["context"]["level"] == "full" and out["stable"].endswith(rendered)
    assert len(wire) < DSH_PRUNE_AT, len(wire)
    tail = json.dumps(rendered, ensure_ascii=False)[1:-1][-60:]
    assert wire.index(tail) + len(tail) <= DSH_HEAD, "卡整段在头 4096 里"
    assert core._reply_wire_chars(out) == len(wire), "量的就是线上那一份(indent=2)"


def test_twelve_longest_red_lines_still_sit_in_the_head_of_a_pruned_reply(librarian, monkeypatch):
    """12-24 红线放到 12 条: 条条写到上限的卡约 1,700 字, 会话快满、长回包被裁的时候, 红线照样一条不少地留在头 4096 里。"""
    reds = [{"rule": f"第{'一二三四五六七八九十甲乙'[i]}条" + "规" * (context.RULE_MAX - 3), "basis": "client",
             "instead": "换" * context.INSTEAD_MAX} for i in range(context.RED_LINES_MAX)]
    big = dict(_big_card(), red_lines=reds)
    assert context.validate(big) == [], context.validate(big)
    out = _open_with_lessons(monkeypatch, [_ctx_row(1, "ready", big)], n=8)
    wire = _wire(out)
    assert len(wire) > DSH_PRUNE_AT, "回包要长到会被裁才测得到东西"
    head = _after_dsh(wire)[:DSH_HEAD]
    assert all(f"{r['rule']} → {r['instead']}" in head for r in reds)


def test_a_long_reply_takes_the_compact_card_so_nothing_is_pruned(librarian, monkeypatch):
    """复审 r2 12-01: 档位原来只看规则条数, 一条规则都没有的新项目借到几张长的经验卡, 回包本来就 7k 多(生产里一个 0 条规则的
    项目头一天 7.5k~8.7k), 再加 full 卡就过了 8192, DSH 把中间几张经验卡整段裁掉。现在回包拼完按线上的样子量, 放 full 太长就
    换成精简版: 回包不到 8192, 五张经验卡都看得见; 计数和存档指标记 compact。"""
    big = _big_card()
    real_fit = core.fit_context_card
    monkeypatch.setattr(core, "fit_context_card", lambda out, **kwargs: out)
    before = _open_with_lessons(monkeypatch, [_ctx_row(1, "ready", big)])
    assert before["counts"]["context"]["level"] == "full"
    assert len(_wire(before)) > DSH_PRUNE_AT, "这个场景里 full 卡会把回包推过裁剪线(不然测不到东西)"
    assert [i for i in range(1, 6) if f"LESSON_MARK_{i}" not in _after_dsh(_wire(before))], "裁过之后中间的卡没了"
    monkeypatch.setattr(core, "fit_context_card", real_fit)
    core._ctx_memo.clear()
    bare = _open_with_lessons(monkeypatch, [])
    assert len(_wire(bare)) < core.CONTEXT_FULL_REPLY_MAX < DSH_PRUNE_AT, "不带卡时放得下"
    core._ctx_memo.clear()
    out = _open_with_lessons(monkeypatch, [_ctx_row(1, "ready", big)])
    wire = _wire(out)
    assert out["counts"]["context"] == {"status": "ready", "v": 1, "level": "compact"}
    want = context.render(big, context.COMPACT, version=1, built_at="2026-12-08T07:00:00+00:00")
    assert out["stable"] == memory._PROMPT_INJECTION_GUARD + "\n\n" + want
    assert len(wire) <= DSH_PRUNE_AT, len(wire)
    assert all(f"LESSON_MARK_{i}" in _after_dsh(wire) for i in range(1, 6))
    assert core._ctx_meta(PID) == {"v": 1, "level": "compact"}, "存档指标记的是真给出去的那一档"
    assert list(out) == list(before), "键的顺序不变(desk_first 在最前, 封面那一栏在最后)"


def test_a_reply_that_fits_keeps_the_full_card(librarian, monkeypatch):
    out = _open_with_lessons(monkeypatch, [_ctx_row(1, "ready", _big_card())], why=200)
    assert out["counts"]["context"]["level"] == "full"
    assert core.CONTEXT_FULL_REPLY_MAX - 1000 < len(_wire(out)) <= core.CONTEXT_FULL_REPLY_MAX


def test_the_fit_only_swaps_the_card_it_can_match(librarian, monkeypatch):
    """换档从备忘里重新渲染那一版: 备忘已经是另一版了(并发的一次刚读到新的)、或者 stable 末尾对不上, 就照 full 给, 不换错;
    什么形状的回包都不抛。"""
    out = _open_with_lessons(monkeypatch, [_ctx_row(1, "ready", _big_card())], why=200)
    assert out["counts"]["context"]["level"] == "full"
    out["lessons"].append({"padding": "垫" * core.CONTEXT_FULL_REPLY_MAX})
    moved = json.loads(json.dumps(out, ensure_ascii=False))
    core._ctx_memo[PID] = (core.time.monotonic(), {**core._ctx_memo[PID][1], "v": 2})
    assert core.fit_context_card(moved)["counts"]["context"]["level"] == "full"
    core._ctx_memo.clear()
    _open_with_lessons(monkeypatch, [_ctx_row(1, "ready", _big_card())], why=200)
    odd = json.loads(json.dumps(out, ensure_ascii=False))
    odd["stable"] += "（后面又接了一段）"
    before = odd["stable"]
    fitted = core.fit_context_card(odd)
    assert fitted["stable"] == before and fitted["counts"]["context"]["level"] == "full"
    for weird in (None, [], {"counts": None}, {"counts": {"context": "ready"}}, {"counts": {"context": {"level": "full"}}}):
        assert core.fit_context_card(weird) is weird


def test_rule_heavy_projects_stay_compact_whatever_the_size(librarian, monkeypatch):
    out = _open_with_lessons(monkeypatch, [_ctx_row(1, "ready", _big_card())], n=0, rules=10)
    assert out["counts"]["context"]["level"] == "compact" and len(_wire(out)) < core.CONTEXT_FULL_REPLY_MAX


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


def test_the_line_is_off_by_default(librarian, monkeypatch):
    """前提是 TV 的成熟度计划 #4(别的客户的卡只给结构, D-191)已经上线, 写作台看不见 TV 那边: 默认不给, 负责人确认了再打开。"""
    monkeypatch.delenv(core.CONTEXT_LIBRARIAN_ENV)
    assert core.context_librarian_on() is False
    out = _brief(_client(ctx=[_ctx_row(1, "ready", card())]))
    assert out["counts"]["context"]["status"] == "ready", "卡照样进简报"
    assert not librarian.briefs[-1]["system_prompt"]


LINE = "品类：教育；人群：学生党、年轻女性"


def test_the_line_follows_the_answer_the_borrow_layer_got(librarian, monkeypatch):
    """这一行只看借卡那一层拿到的接没接 TV(W-62 开关开着时就是定组的那个答案): 一行都没有才给, 接了 TV、不知道都不给;
    02-08 起接了 TV 的也给。不碰库。"""
    project = {"id": PID, "system_prompt": ""}
    core._ctx_memo[PID] = (core.time.monotonic(), {"status": "ready", "v": 1, "card": card()})
    in_window = datetime(2026, 12, 20, 6, tzinfo=timezone.utc)
    assert core._ctx_librarian_line(project, mapped=False, now=in_window) == LINE
    assert core._ctx_librarian_line(project, mapped=True, now=in_window) is None, "接了 TV"
    assert core._ctx_librarian_line(project, mapped=None, now=in_window) is None, "不知道"
    after = datetime(2027, 2, 7, 16, 0, tzinfo=timezone.utc)                  # 北京 02-08 00:00
    assert core._ctx_librarian_line(project, mapped=True, now=after) == LINE
    assert core._ctx_librarian_line({**project, "system_prompt": SYNTHETIC_PROMPT}, mapped=False, now=in_window) is None
    assert not hasattr(core, "_ctx_mapped") and not hasattr(core, "_ctx_mapped_memo"), "只有一份接没接 TV 的备忘"


def test_an_answer_that_lands_after_the_timeout_does_not_give_the_line(librarian, monkeypatch):
    """复审 r2 12-01: aw#187 起接没接 TV 那一读限时(到点就是不知道, 照单双号定组), 后台那一读晚到也照样落进备忘。原来这一行
    另看一次备忘: 定组时还不知道、拼 brief 时备忘里已经是「没接」, 按单双号定了组的项目照样拿到这一行。现在用的是定组的
    那一个答案。同一个答案是「没接」时照给, 组是 unmapped。"""
    monkeypatch.setenv("DESKCORE_W62_HOLDOUT", "on")

    def late(client, project_id, **kw):                  # 这一次到点了; 后台那一读紧接着落进备忘: 一行都没有
        core._project_tv_ids_memo[str(project_id)] = (core.time.monotonic(), ())
        return None
    monkeypatch.setattr(core, "_project_mapped", late)
    c = _client(ctx=[_ctx_row(1, "ready", card())])
    _brief(c)
    assert core.lesson_exposure(PID, ME)["holdout"]["group"] in ("give", "withhold"), "按单双号定的组"
    assert not librarian.briefs[-1]["system_prompt"], "定组时不知道, 这一行就不给"
    monkeypatch.setattr(core, "_project_mapped", lambda client, project_id, **kw: False)
    _brief(c)
    assert core.lesson_exposure(PID, ME)["holdout"]["group"] == "unmapped"
    assert librarian.briefs[-1]["system_prompt"] == LINE


def test_with_the_w62_switch_off_the_mapping_read_stays_inside_the_borrow_wait(librarian, monkeypatch):
    """复审 r2 12-01: W-62 开关关着时 open_project 原来在借卡之前另读一次接没接 TV, 等的是那一读自己的 1 秒、不算在借卡那一份
    等待里。现在这一读在借卡那一层里、等的是那一份(这里 0.1 秒): 慢的库不把 open_project 往后推; 到点了这一次不给, 后台那一读
    落进备忘之后, 下一次给。borrow_lessons 只看备忘。"""
    import time as _time
    monkeypatch.setenv("DESKCORE_W62_HOLDOUT", "off")
    monkeypatch.setattr(config, "OPEN_PROJECT_BORROW_SEC", 0.1)
    real_map = store.tv_projects_of

    def slow_map(*a, **k):                              # 只慢借卡那一层投的那一读(简报别处也读这张表, 不归这里管)
        if core.threading.current_thread().name.startswith("tv-map-read"):
            _time.sleep(0.6)
        return real_map(*a, **k)
    monkeypatch.setattr(store, "tv_projects_of", slow_map)
    c = _client(ctx=[_ctx_row(1, "ready", card())])
    t0 = _time.monotonic()
    out = _brief(c)
    assert _time.monotonic() - t0 < 0.5, "接没接那一读不在借卡那一份等待外面"
    assert not librarian.briefs[-1]["system_prompt"], "到点了: 不知道, 不给"
    core._project_tv_ids_running[PID].result(timeout=5)  # 后台那一读跑完, 落进备忘
    _brief(c)
    assert librarian.briefs[-1]["system_prompt"] == LINE
    n = len([x for x in c.calls if x["table"] == "tv_project_map"])
    core.borrow_lessons(c, PID, user_id=ME, flywheel_arm=out["flywheel_arm"])
    assert librarian.briefs[-1]["system_prompt"] == LINE, "备忘里有: 和 open_project 那次发的一样"
    clock = [core.time.monotonic() + core._PROJECT_TV_IDS_TTL_SEC + 60]
    monkeypatch.setattr(core.time, "monotonic", lambda: clock[0])
    core.borrow_lessons(c, PID, user_id=ME, flywheel_arm=out["flywheel_arm"])
    assert not librarian.briefs[-1]["system_prompt"], "W-62 开关关着又过了 10 分钟: 不知道, 不给"
    assert len([x for x in c.calls if x["table"] == "tv_project_map"]) == n, "borrow_lessons 只看备忘, 不为这一行读库"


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


def test_borrow_lessons_never_reads_the_card_table(librarian, monkeypatch):
    """复审 12-01: borrow_lessons 原来在备忘过期时为这一行读两次库(卡、接没接 TV), 加在 BORROW_LESSONS_WAIT_SEC 外面。
    现在它不碰 project_context; 接没接 TV 由借卡那一层在等待里读(W-62 开关开着时本来就读), 卡用同一场 open_project
    读到的那份(12 小时内)。"""
    monkeypatch.setenv("DESKCORE_W62_HOLDOUT", "on")
    c = _client(ctx=[_ctx_row(1, "ready", card())])
    core.borrow_lessons(c, PID, user_id=ME)
    assert not [x for x in c.calls if x["table"] == "project_context"]
    assert not librarian.briefs[-1]["system_prompt"], "这个进程里还没开过这个项目: 不读库, 不给"
    clock = [core.time.monotonic()]
    monkeypatch.setattr(core.time, "monotonic", lambda: clock[0])
    out = _brief(c, tactic="试听")
    opened = librarian.briefs[-1]
    assert opened["system_prompt"]
    clock[0] += core.CONTEXT_MEMO_TTL_SEC + 60                  # 11 分钟以后才接着借: 两份备忘都过期了
    n = len([x for x in c.calls if x["table"] == "project_context"])
    core.borrow_lessons(c, PID, user_id=ME, flywheel_arm=out["flywheel_arm"], tactic="试听")
    assert len([x for x in c.calls if x["table"] == "project_context"]) == n, "不为这一行读卡"
    assert librarian.briefs[-1] == opened, "和 open_project 那次发的一样(接没接 TV 在借卡那一层的等待里重读了)"


def test_slow_reads_do_not_push_borrow_lessons_past_its_wait(librarian, monkeypatch):
    """复审 12-01 的那个量法: 卡和接没接 TV 两次读各慢 1 秒, 等待上限 0.1 秒。原来 borrow_lessons 要 2 秒多(两次读都加在
    等待外面); 现在只剩 W-62 那一读(aw#187: 算在等待里), 1 秒出头。"""
    import time as _time
    monkeypatch.setenv("DESKCORE_W62_HOLDOUT", "on")
    monkeypatch.setattr(config, "BORROW_LESSONS_WAIT_SEC", 0.1)
    real_cur, real_map = store.current_context, store.tv_projects_of

    def slow_cur(*a, **k):
        _time.sleep(1.0)
        return real_cur(*a, **k)

    def slow_map(*a, **k):
        _time.sleep(1.0)
        return real_map(*a, **k)
    monkeypatch.setattr(store, "current_context", slow_cur)
    monkeypatch.setattr(store, "tv_projects_of", slow_map)
    c = _client(ctx=[_ctx_row(1, "ready", card())])
    t0 = _time.monotonic()
    core.borrow_lessons(c, PID, user_id=ME)
    assert _time.monotonic() - t0 < 1.8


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


@pytest.mark.parametrize("how", ["retired", "invalid", "switch_off"])
def test_commit_meta_is_cleared_when_the_latest_brief_carried_no_card(librarian, monkeypatch, how):
    """复审 12-01: 原来只在带了卡时记, 从不清; 退掉那一版之后 12 小时里存的批次还记着带过卡。"""
    c = _client(ctx=[_ctx_row(1, "ready", card())])
    _brief(c)
    assert core._ctx_meta(PID) == {"v": 1, "level": "full"}
    core._ctx_memo.clear()
    if how == "retired":
        c.rows["project_context"][0]["status"] = "retired"
    elif how == "invalid":
        c.rows["project_context"][0]["card"] = card(category={"tv": "宠物", "basis": "model"})
    else:
        monkeypatch.setenv(core.CONTEXT_CARD_ENV, "0")
    out = _brief(c)
    assert "context" not in out["counts"] or out["counts"]["context"]["level"] is None
    assert core._ctx_meta(PID) is None and "context" not in core._commit_side_meta(PID, ME, None)


# ══════════════════════════════════════════════════════════════════════
# project_context 工具
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture
def tool_client(monkeypatch):
    c = _client()
    monkeypatch.setattr(core, "sb", lambda: c)
    return c


def test_card_switch_is_off_by_default_and_the_tool_says_the_card_is_on_trial(monkeypatch, tool_client):
    """12-02: 卡进简报的开关默认关(影子试跑: 三省六部照样整理, 负责人先过目)。关着时资料照存, 回给写手的话照实说卡要过一阵才带。"""
    monkeypatch.delenv(core.CONTEXT_CARD_ENV)
    assert core.context_card_on() is False
    out = tools.project_context(PID, materials="栖木课堂的课程资料。", _user_id=ME)
    assert out["status"] == "queued" and len(tool_client.rows["project_context"]) == 1
    assert out["note"].endswith(core.CONTEXT_TRIAL_TAIL)
    monkeypatch.setenv(core.CONTEXT_CARD_ENV, "1")
    out = tools.project_context(PID, materials="栖木课堂的第二段资料。", _user_id=ME)
    assert core.CONTEXT_TRIAL_TAIL not in out["note"]


def test_default_off_brief_is_byte_identical_even_with_a_ready_card(monkeypatch):
    monkeypatch.setenv(core.CONTEXT_CARD_ENV, "0")
    want = _strip_volatile(_brief(_client(system_prompt=SYNTHETIC_PROMPT)))
    monkeypatch.delenv(core.CONTEXT_CARD_ENV)
    core._ctx_memo.clear()
    got = _strip_volatile(_brief(_client(system_prompt=SYNTHETIC_PROMPT, ctx=[_ctx_row(1, "ready", card())])))
    assert got == want and "context" not in got["counts"]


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


def test_tool_writes_the_category_hint_from_the_brand_table(tool_client, monkeypatch):
    """品牌表认得的项目, 存资料时写品类线索(024 的 hints 列, 12-02 D-193 补); 认不出的不写。"""
    tools.project_context(PID, materials="栖木课堂的课程资料。", _user_id=ME)
    assert not tool_client.rows["project_context"][0].get("hints")
    monkeypatch.setitem(priors.EXT_CATEGORY_BY_PROJECT, "求职留学", ("栖木课堂",))
    tools.project_context(PID, materials="栖木课堂的第二段资料。", _user_id=ME)
    [row] = tool_client.rows["project_context"]
    assert row["hints"] == {"tv": "教育", "basis": "brand"}


def test_tool_stores_a_direction_given_on_its_own(tool_client):
    """复审 12-01: 只给了 direction 时原来走成「读卡」, 方向悄悄丢了。现在方向当一段资料存, 同时记进 direction。"""
    out = tools.project_context(PID, direction="先讲适合谁，再讲方法", _user_id=ME)
    assert out["status"] == "queued" and out["received_chars"] == 10 and "策略方向收到10字" in out["note"]
    [row] = tool_client.rows["project_context"]
    assert row["materials"] == "先讲适合谁，再讲方法" and row["direction"] == "先讲适合谁，再讲方法"
    out = tools.project_context(PID, materials="栖木课堂的课程资料。", _user_id=ME)
    assert out["part"] == 2 and len(tool_client.rows["project_context"]) == 1, "并进同一版"


@pytest.mark.parametrize("status", ["pending", "ready"])
def test_tool_keeps_a_new_direction_sent_with_materials_it_already_has(tool_client, status):
    """复审 r2 12-01: 模型先交了资料, 用户再补一句策略方向, 模型把资料连方向再交一次 —— 原来回「之前已经收到过了…不用再贴」,
    方向丢了。现在资料不再存, 方向记下: 还攒着的那一版改进去, 整理好的就开新的一版。"""
    tools.project_context(PID, materials="栖木课堂的课程资料。", _user_id=ME)
    tool_client.rows["project_context"][0]["status"] = status
    out = tools.project_context(PID, materials="栖木课堂的课程资料。", direction="先讲适合谁，再讲方法", _user_id=ME)
    assert out["status"] == "queued" and out["duplicate"] is True and out["direction_chars"] == 10
    assert "策略方向（10字）记下了" in out["note"] and "不用再贴" in out["note"]
    newest = max(tool_client.rows["project_context"], key=lambda r: r["version"])
    assert newest["status"] == "pending" and newest["direction"] == "先讲适合谁，再讲方法"
    assert newest["version"] == (1 if status == "pending" else 2)
    again = tools.project_context(PID, materials="栖木课堂的课程资料。", direction="先讲适合谁，再讲方法", _user_id=ME)
    assert again["status"] == "duplicate", "同一个方向再来一次才是真的重复"


def test_tool_says_when_carried_parts_were_dropped(tool_client):
    for i in range(4):
        store.insert_context_part(tool_client, PID, f"第{i}段" + CANARY + "资" * 9000, source="tool")
    tool_client.rows["project_context"][0]["status"] = "ready"
    out = tools.project_context(PID, materials="补充的一段资料", _user_id=ME)
    assert out["status"] == "queued" and out["version"] == 2 and out["dropped_parts"] == 1
    assert "最早的 1 段这一版没带上" in out["note"] and "record_rule" in out["note"]
    assert CANARY not in json.dumps(out, ensure_ascii=False)
    out = tools.project_context(PID, materials="再补充一段", _user_id=ME)
    assert out["dropped_parts"] == 1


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
# 协议里的落点
# ══════════════════════════════════════════════════════════════════════

def test_the_protocol_says_when_to_call_it():
    assert tools.protocol_text()[1] == PINNED_PROTOCOL_VERSION
    assert "project_context" in tools.TOOLS and tools.TOOLS["project_context"] == (tools.project_context, True)
    # 2026-12-22(§3.64): 原来只写在工具说明里, 现在协议「零、先找到要写的项目」里也写了什么时候调
    assert "**用户贴来这个项目的 brief、产品资料、策略方向 → `project_context`**" in tools.get_protocol()["protocol"]
    doc = tools.project_context.__doc__
    assert "原样贴" in doc and "≤12000 字一段, 最多 4 段" in doc
    assert "project_context" in tools.CONTEXT_NEXT and "12000" in tools.CONTEXT_NEXT
    assert "project_context" in tools.record_rule.__doc__ and "project_context" in tools.open_project.__doc__
    assert "_safe(" not in __import__("inspect").getsource(tools.project_context), "写: 不包 _safe"
