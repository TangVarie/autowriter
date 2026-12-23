"""项目背景卡的存取(deskcore/store.py 末尾那一段)和负责人的四个命令(docs/deskcore.md §3.47, runbook §1.20)。

钉住:
  · 存资料: 一段 / 并进攒着的那一版 / 开新的一版带上一版的资料 / 同一段不再存 / 上限整段不收、一行不写 / 放不下先丢带过来的,
    丢了几段照实报(回执的 dropped、CLI 的输出);
  · 并发: 并进 pending 是比较并替换, 撞上了重读再来; 新开一版撞唯一索引重读再来; 几次都撞上报 ContextBusy;
  · 读: 最新的一版 ready(退掉的不算; 后面失败多少版都盖不住它, 那一行多带资料原文给调用方核出处)、攒着 / 整理中的、
    比 ready 新的失败那一版; 退版本; 计数;
  · 缺表(024 没跑)认得出, 别的错照旧上抛;
  · CLI: 资料文件在任何 git 工作树里就拒; 只打印段数和字数; 资料的标记串不出现在日志和输出里; 缺表说清楚、退出码 1;
  · 新加的这几个文件里没有登记过的真品牌、没有非合成的 UUID(仓库是公开的)。

全部是合成数据: 「栖木课堂」是虚构的品牌。
"""
from __future__ import annotations

import logging
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from deskcore import cli, context, core, priors, store
from tests.fakes import FakeClient
from tests.test_project_context_card import card

REPO = Path(__file__).resolve().parent.parent
PID = "cccccccc-0000-0000-0000-000000000001"
OTHER = "cccccccc-0000-0000-0000-000000000002"
ME = "11111111-1111-1111-1111-111111111111"
CANARY = "资料标记串乙CTXM"
T0 = datetime(2026, 12, 8, 7, 0, tzinfo=timezone.utc)


def _client(rows=None) -> FakeClient:
    return FakeClient(rows={"projects": [{"id": PID, "name": "栖木课堂-秋招", "brand": "栖木课堂", "owner_id": ME},
                                         {"id": OTHER, "name": "别的项目", "brand": "别的", "owner_id": ME}],
                            "project_context": list(rows or [])})


def _rows(c, pid=PID):
    return sorted((r for r in c.rows["project_context"] if r["project_id"] == pid), key=lambda r: r["version"])


def _text(n: int, mark: str = "") -> str:
    return (mark + "这是一段关于栖木课堂的资料。" * (n // 14 + 1))[:n]


# ══════════════════════════════════════════════════════════════════════
# 存资料
# ══════════════════════════════════════════════════════════════════════

def test_first_part_opens_a_pending_version_and_stores_the_text_verbatim():
    c = _client()
    r = store.insert_context_part(c, PID, "  " + CANARY + "第一段资料\n第二行  ", direction=" 先讲适合谁 ", now=T0)
    n = len(CANARY + "第一段资料\n第二行")
    assert r == {"version": 1, "part": 1, "parts": 1, "received_chars": n,
                 "total_chars": n, "carried": 0, "status": "queued", "duplicate": False, "dropped": 0,
                 "new_direction": False}
    [row] = _rows(c)
    assert row["status"] == "pending" and row["version"] == 1
    assert row["materials"] == CANARY + "第一段资料\n第二行", "只去首尾空白, 中间一个字不改"
    assert row["direction"] == "先讲适合谁"
    assert row["parts"] == [{"sha": store._sha256(row["materials"]), "at": "2026-12-08T07:00:00+00:00", "src": "tool",
                             "chars": len(row["materials"]), "offset": 0, "carried": False,
                             "card_fit": context.CARD_FIT}], "每一段写上卡的预算规矩: 三省六部看到才把事实全留在卡上"
    assert row["claimable_at"] == (T0 + timedelta(seconds=store.CONTEXT_DEBOUNCE_SEC)).isoformat()
    assert row["materials_sha"] == store._sha256(row["materials"])


def test_parts_within_the_debounce_merge_into_the_same_version_by_compare_and_swap():
    c = _client()
    store.insert_context_part(c, PID, "第一段", now=T0)
    old_sha = _rows(c)[0]["materials_sha"]
    r = store.insert_context_part(c, PID, "第二段", now=T0 + timedelta(seconds=30), source="cli")
    assert (r["version"], r["part"], r["parts"], r["carried"]) == (1, 2, 2, 0)
    [row] = _rows(c)
    assert row["materials"] == "第一段" + store.CONTEXT_PART_SEP + "第二段"
    assert [(p["offset"], p["chars"], p["src"]) for p in row["parts"]] == [(0, 3, "tool"), (5, 3, "cli")]
    assert row["claimable_at"] == (T0 + timedelta(seconds=30 + store.CONTEXT_DEBOUNCE_SEC)).isoformat(), \
        "每进来一段, 整理往后推 90 秒"
    upd = [x for x in c.calls if x["op"] == "update"][-1]
    assert ("eq", "materials_sha", old_sha) in upd["filters"] and ("eq", "status", "pending") in upd["filters"], \
        "并进去是比较并替换: 资料没变、还在攒着才写"


HINT = {"tv": "教育", "basis": "brand"}


def test_hints_are_written_on_a_new_version_and_on_a_merge_and_never_wiped():
    """品类线索(024 的 hints 列, 12-02 D-193 补): 开新的一版、并进攒着的那一版都写上; 没给线索时不抹掉已有的。"""
    c = _client()
    store.insert_context_part(c, PID, "第一段", now=T0, hints=HINT)
    assert _rows(c)[0]["hints"] == HINT
    store.insert_context_part(c, PID, "第二段", now=T0 + timedelta(seconds=30))
    assert _rows(c)[0]["hints"] == HINT, "没给线索的那一段不抹掉已有的"
    upd = [x for x in c.calls if x["op"] == "update"][-1]
    assert "hints" not in upd["payload"], "None 不写这一列"
    store.insert_context_part(c, PID, "第三段", now=T0 + timedelta(seconds=60), hints={"tv": "保健品", "basis": "brand"})
    assert _rows(c)[0]["hints"] == {"tv": "保健品", "basis": "brand"}
    other = _client()
    store.insert_context_part(other, PID, "第一段", now=T0, hints={})
    assert "hints" not in _rows(other)[0] or _rows(other)[0]["hints"] is None, "空的线索当没有"


def test_the_same_part_is_not_stored_twice():
    c = _client()
    store.insert_context_part(c, PID, "同一份资料", now=T0)
    before = [dict(r) for r in c.rows["project_context"]]
    r = store.insert_context_part(c, PID, "  同一份资料 ", now=T0 + timedelta(seconds=5))
    assert r["duplicate"] is True and r["version"] == 1 and r["status"] == "queued" and r["part"] is None
    assert c.rows["project_context"] == before, "重复的一段一个字都不写"
    for status in ("building", "ready"):
        c.rows["project_context"][0]["status"] = status
        r = store.insert_context_part(c, PID, "同一份资料", now=T0 + timedelta(minutes=10))
        assert r["duplicate"] is True and r["status"] == status and len(c.rows["project_context"]) == 1, \
            "整理中 / 整理好的那一版里已经有这一段: 换个对话再贴一遍, 不再花一次整理的钱"


def test_the_same_part_with_a_new_direction_updates_the_pending_version():
    """复审 r2 12-01: 资料重复就回 duplicate、方向没写 —— 写手先贴资料、用户再补一句策略方向、模型把资料连方向再交一次,
    方向悄悄丢了。那一版还攒着: 资料不动, 方向改进去(比较并替换), 整理往后推 90 秒。同一个方向再来一次才是真的重复。"""
    c = _client()
    store.insert_context_part(c, PID, "同一份资料", now=T0)
    old_sha = _rows(c)[0]["materials_sha"]
    r = store.insert_context_part(c, PID, "同一份资料", direction=" 先讲适合谁 ", now=T0 + timedelta(seconds=40))
    assert (r["duplicate"], r["new_direction"], r["status"], r["version"], r["part"]) == (True, True, "queued", 1, None)
    [row] = _rows(c)
    assert row["direction"] == "先讲适合谁" and row["materials"] == "同一份资料" and len(row["parts"]) == 1
    assert row["claimable_at"] == (T0 + timedelta(seconds=40 + store.CONTEXT_DEBOUNCE_SEC)).isoformat()
    upd = [x for x in c.calls if x["op"] == "update"][-1]
    assert ("eq", "materials_sha", old_sha) in upd["filters"] and ("eq", "status", "pending") in upd["filters"]
    before = [dict(x) for x in c.rows["project_context"]]
    r = store.insert_context_part(c, PID, "同一份资料", direction="先讲适合谁", now=T0 + timedelta(seconds=50))
    assert (r["duplicate"], r["new_direction"]) == (True, False) and c.rows["project_context"] == before


@pytest.mark.parametrize("status", ["building", "ready"])
def test_the_same_part_with_a_new_direction_opens_a_new_version_once_built(status):
    """那一版已经在整理 / 整理好了: 开新的一版, 方向当一段存、同时记进 direction(同只给方向那一路), 上一版的资料照样带上。"""
    c = _client()
    store.insert_context_part(c, PID, "同一份资料", direction="原来的方向", now=T0)
    c.rows["project_context"][0]["status"] = status
    r = store.insert_context_part(c, PID, "同一份资料", direction="先讲适合谁", now=T0 + timedelta(minutes=10))
    assert (r["duplicate"], r["new_direction"], r["status"], r["version"], r["part"], r["carried"]) == \
        (True, True, "queued", 2, 1, 1)
    v1, v2 = _rows(c)
    assert v1["status"] == status and v1["direction"] == "原来的方向", "上一版原样留着"
    assert v2["status"] == "pending" and v2["direction"] == "先讲适合谁"
    assert v2["materials"] == "同一份资料" + store.CONTEXT_PART_SEP + "先讲适合谁"
    assert [p["carried"] for p in v2["parts"]] == [True, False]
    r = store.insert_context_part(c, PID, "同一份资料", direction="先讲适合谁", now=T0 + timedelta(minutes=11))
    assert (r["duplicate"], r["new_direction"], r["version"]) == (True, False, 2) and len(_rows(c)) == 2


def test_a_repost_after_a_failed_build_is_a_retry():
    c = _client()
    store.insert_context_part(c, PID, "同一份资料", now=T0)
    c.rows["project_context"][0]["status"] = "failed"
    r = store.insert_context_part(c, PID, "同一份资料", now=T0 + timedelta(minutes=10))
    assert r["duplicate"] is False and r["version"] == 2
    v2 = _rows(c)[-1]
    assert v2["materials"] == "同一份资料" and [p["carried"] for p in v2["parts"]] == [False], \
        "失败那一版里和这一段一样的那段不再带, 新的一版里只有一份"
    assert v2["status"] == "pending"


def test_a_new_version_carries_the_previous_materials_and_its_direction():
    c = _client()
    store.insert_context_part(c, PID, "原来的资料", direction="原来的方向", now=T0)
    c.rows["project_context"][0]["status"] = "ready"
    r = store.insert_context_part(c, PID, "补充的一段", now=T0 + timedelta(days=1))
    assert (r["version"], r["part"], r["parts"], r["carried"]) == (2, 1, 2, 1)
    v1, v2 = _rows(c)
    assert v1["status"] == "ready", "上一版原样留着"
    assert v2["materials"] == "原来的资料" + store.CONTEXT_PART_SEP + "补充的一段"
    assert [p["carried"] for p in v2["parts"]] == [True, False]
    assert v2["direction"] == "原来的方向", "没给新方向就沿用上一版的"
    assert v2["parts"][0]["sha"] == v1["parts"][0]["sha"] and v2["parts"][0]["at"] == v1["parts"][0]["at"]


def test_retired_versions_are_not_carried_and_the_version_number_keeps_growing():
    c = _client()
    store.insert_context_part(c, PID, "第一版的资料", now=T0)
    c.rows["project_context"][0]["status"] = "retired"
    r = store.insert_context_part(c, PID, "新的资料", now=T0 + timedelta(days=1))
    assert r["version"] == 2 and r["carried"] == 0
    assert _rows(c)[-1]["materials"] == "新的资料"


def test_limits_reject_the_whole_part_and_write_nothing():
    c = _client()
    with pytest.raises(store.ContextInputError) as e:
        store.insert_context_part(c, PID, _text(store.CONTEXT_PART_MAX_CHARS + 1, CANARY), now=T0)
    assert "12000" in str(e.value) and CANARY not in str(e.value)
    with pytest.raises(store.ContextInputError):
        store.insert_context_part(c, PID, "   \n ", now=T0)
    with pytest.raises(store.ContextInputError):
        store.insert_context_part(c, PID, "资料", direction="方" * (store.CONTEXT_DIRECTION_MAX_CHARS + 1), now=T0)
    assert c.rows["project_context"] == [] and not [x for x in c.calls if x["op"] in ("insert", "update")]
    store.insert_context_part(c, PID, _text(store.CONTEXT_PART_MAX_CHARS), now=T0)    # 正好 12000: 收
    for i in range(3):
        store.insert_context_part(c, PID, _text(9000 + i), now=T0)                     # 合计 39000 + 分隔
    before = [dict(r) for r in c.rows["project_context"]]
    with pytest.raises(store.ContextInputError) as e:
        store.insert_context_part(c, PID, "第五段", now=T0)
    assert "4 段" in str(e.value)
    assert c.rows["project_context"] == before


def test_total_chars_cap_drops_carried_parts_first_and_never_this_paste():
    c = _client()
    for i in range(3):
        store.insert_context_part(c, PID, _text(12000 - i), now=T0)
    c.rows["project_context"][0]["status"] = "ready"
    r = store.insert_context_part(c, PID, _text(9000, "新"), now=T0 + timedelta(days=1))
    v2 = _rows(c)[-1]
    assert len(v2["materials"]) <= store.CONTEXT_MATERIALS_MAX_CHARS
    assert [p["carried"] for p in v2["parts"]] == [True, True, False], "最早带过来的那一段先丢"
    assert v2["materials"].endswith(_text(9000, "新")) and r["carried"] == 2
    assert r["dropped"] == 1, "丢了上一版最早的那一段: 回执照实报(复审 12-01: 原来不说, 那一段可能正是客户的禁用说法)"
    assert [p["sha"] for p in v2["parts"][:2]] == [p["sha"] for p in _rows(c)[0]["parts"][1:]]
    assert context_parts_roundtrip(v2)


def test_a_full_pending_version_drops_carried_parts_and_says_so(caplog):
    caplog.set_level(logging.INFO)
    c = _client()
    for i in range(4):
        store.insert_context_part(c, PID, _text(9000 + i, CANARY), now=T0)
    c.rows["project_context"][0]["status"] = "ready"
    r = store.insert_context_part(c, PID, "短的一段补充", now=T0 + timedelta(days=1))
    assert (r["version"], r["parts"], r["carried"], r["dropped"]) == (2, 4, 3, 1)
    r = store.insert_context_part(c, PID, "又一段补充", now=T0 + timedelta(days=1, seconds=10))
    assert (r["version"], r["parts"], r["carried"], r["dropped"]) == (2, 4, 2, 1), "并进攒着的那一版时丢的也照实报"
    assert "dropped=1" in caplog.text and CANARY not in caplog.text


def context_parts_roundtrip(row) -> bool:
    """存下来的每一段按记录切回来, 和 sha 对得上。"""
    return len(store._context_parts(row)) == len(row["parts"])


def test_a_corrupted_part_record_is_not_carried():
    row = {"materials": "甲段" + store.CONTEXT_PART_SEP + "乙段", "parts": [
        {"sha": store._sha256("甲段"), "chars": 2, "offset": 0},
        {"sha": store._sha256("丙段"), "chars": 2, "offset": 4},          # sha 对不上
        {"sha": store._sha256("乙段"), "chars": 9, "offset": 4},          # 越界
    ]}
    assert [t for _m, t in store._context_parts(row)] == ["甲段"]
    assert store._context_parts(None) == [] and store._context_parts({"materials": "x", "parts": "坏的"}) == []


class _RacyClient(FakeClient):
    """第一次 update 回 0 行(像是别人刚并进去一段 / worker 刚领走), 之后照常。"""

    def __init__(self, *a, lose: int = 1, **kw):
        super().__init__(*a, **kw)
        self.lose = lose

    def _execute(self, q):
        if q.op == "update" and q.table_name == "project_context" and self.lose > 0:
            self.lose -= 1
            self.calls.append({"table": q.table_name, "op": "update-lost"})
            from tests.fakes import FakeResponse
            return FakeResponse([])
        return super()._execute(q)


def test_a_lost_compare_and_swap_is_retried_and_three_losses_are_busy():
    c = _RacyClient(rows=_client().rows)
    store.insert_context_part(c, PID, "第一段", now=T0)
    r = store.insert_context_part(c, PID, "第二段", now=T0)
    assert r["part"] == 2 and [x["op"] for x in c.calls].count("update-lost") == 1
    c.lose = store.CONTEXT_RETRIES
    with pytest.raises(store.ContextBusy):
        store.insert_context_part(c, PID, "第三段", now=T0)
    assert "第三段" not in _rows(c)[0]["materials"]


class _UniqueClashClient(FakeClient):
    """第一次 insert 撞唯一索引: 就在这时别人开了同一个项目的那一版(行已经在库里了)。"""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.clashed = False

    def _execute(self, q):
        if q.op == "insert" and q.table_name == "project_context" and not self.clashed:
            self.clashed = True
            other = dict(q.payload, materials="别人先贴的", parts=[{"sha": store._sha256("别人先贴的"), "chars": 5,
                                                                    "offset": 0, "carried": False}],
                         materials_sha=store._sha256("别人先贴的"), id="row-other")
            self.rows["project_context"].append(other)
            raise RuntimeError('{"code":"23505","message":"duplicate key value violates unique constraint '
                               '\\"project_context_one_pending\\""}')
        return super()._execute(q)


def test_a_unique_clash_on_insert_rereads_and_merges():
    c = _UniqueClashClient(rows=_client().rows)
    r = store.insert_context_part(c, PID, "我贴的", now=T0)
    [row] = _rows(c)
    assert row["materials"] == "别人先贴的" + store.CONTEXT_PART_SEP + "我贴的" and r["part"] == 2


def test_other_insert_errors_are_raised():
    class Broken(FakeClient):
        def _execute(self, q):
            if q.op == "insert":
                raise RuntimeError("connection reset")
            return super()._execute(q)
    with pytest.raises(RuntimeError, match="connection reset"):
        store.insert_context_part(Broken(rows=_client().rows), PID, "资料", now=T0)


# ══════════════════════════════════════════════════════════════════════
# 读 / 退 / 计数
# ══════════════════════════════════════════════════════════════════════

def _row(version, status, **kw):
    return {"id": f"r{version}", "project_id": kw.pop("pid", PID), "version": version, "status": status,
            "materials": "", "parts": [], "card": kw.pop("card", None), "error_class": kw.pop("error_class", None),
            "created_at": f"2026-12-0{version}T00:00:00+00:00", "ready_at": kw.pop("ready_at", None), **kw}


def test_current_context_picks_latest_ready_open_and_newer_failure():
    c = _client([_row(1, "ready", card=card()), _row(2, "retired", card=card()), _row(3, "failed", error_class="budget"),
                 _row(4, "pending"), _row(1, "ready", pid=OTHER)])
    cur = store.current_context(c, PID)
    assert cur["ready"]["version"] == 1 and cur["open"]["version"] == 4 and cur["failed"]["version"] == 3
    ready_sel, other_sel = [x for x in c.calls if x["table"] == "project_context"][-2:]
    assert "materials" in ready_sel["cols"] and ("eq", "status", "ready") in ready_sel["filters"], \
        "整理好的那一行多带资料原文: 调用方拿它核出处"
    assert "materials" not in other_sel["cols"], "别的几行不带资料原文"
    c2 = _client([_row(1, "failed"), _row(2, "ready", card=card())])
    assert store.current_context(c2, PID) == {"ready": store.current_context(c2, PID)["ready"], "open": None,
                                              "failed": None}, "比 ready 旧的失败不算"
    assert store.current_context(_client(), PID) == {"ready": None, "open": None, "failed": None}


def test_many_newer_failures_never_hide_the_ready_card():
    """复审 12-01: 原来只读最新的 8 行, 整理好的 v1 后面连着失败 8 版(余额用完 / 月上限 / 内容过滤, 每贴一次开一版),
    ready 就读不到了, 简报丢了一张好好的卡。"""
    c = _client([_row(1, "ready", card=card())] + [_row(v, "failed", error_class="budget") for v in range(2, 12)])
    cur = store.current_context(c, PID)
    assert cur["ready"]["version"] == 1 and cur["failed"]["version"] == 11 and cur["open"] is None


def test_retire_is_a_compare_and_swap_and_never_deletes():
    c = _client([_row(1, "ready", card=card()), _row(2, "ready", card=card())])
    assert store.retire_context(c, PID, 2, now=T0) == {"version": 2, "was": "ready"}
    assert store.current_context(c, PID)["ready"]["version"] == 1, "退掉之后回到上一版"
    assert store.retire_context(c, PID, 2) is None, "已经退掉的不再退"
    assert store.retire_context(c, PID, 9) is None
    assert len(c.rows["project_context"]) == 2 and not [x for x in c.calls if x["op"] == "delete"]
    upd = [x for x in c.calls if x["op"] == "update"][-1]
    assert ("eq", "status", "ready") in upd["filters"]


def test_counts_are_numbers_only():
    c = _client([_row(1, "ready", card=card()), _row(2, "pending"), _row(1, "ready", pid=OTHER),
                 _row(2, "failed", pid=OTHER, error_class="content_filter")])
    out = store.context_counts(c)
    assert out == {"rows": 4, "by_status": {"pending": 1, "building": 0, "ready": 2, "failed": 1, "retired": 0},
                   "projects_ready": 2}


def test_missing_table_is_recognised_and_nothing_else_is():
    assert store.context_table_missing(RuntimeError(
        "{'code': 'PGRST205', 'message': \"Could not find the table 'autowriter.project_context' in the schema cache\"}"))
    assert store.context_table_missing(RuntimeError('relation "autowriter.project_context" does not exist'))
    assert not store.context_table_missing(RuntimeError("PGRST205 Could not find the table 'autowriter.draft_snapshots'"))
    assert not store.context_table_missing(RuntimeError("permission denied for table project_context"))


def test_store_logs_carry_no_material_text(caplog):
    caplog.set_level(logging.DEBUG)
    c = _client()
    store.insert_context_part(c, PID, CANARY + "第一段", now=T0)
    store.insert_context_part(c, PID, CANARY + "第一段", now=T0)
    c.rows["project_context"][0]["status"] = "ready"
    store.insert_context_part(c, PID, CANARY + "第二段", now=T0)
    store.retire_context(c, PID, 1)
    store.current_context(c, PID)
    store.context_counts(c)
    assert caplog.records and CANARY not in caplog.text


# ══════════════════════════════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture
def cli_client(monkeypatch):
    c = _client()
    monkeypatch.setattr(core, "sb", lambda: c)
    return c


def _outside(tmp_path_factory, text: str, name: str = "资料.txt") -> Path:
    d = tmp_path_factory.mktemp("outside")
    p = d / name
    p.write_text(text, encoding="utf-8")
    return p


def test_submit_refuses_a_file_inside_this_repo(cli_client, capsys):
    p = REPO / "tests" / "_ctx_tmp_资料.txt"
    p.write_text(CANARY + "资料", encoding="utf-8")
    try:
        assert cli.main(["context-submit", "--project", PID, "--file", str(p)]) == 1
    finally:
        p.unlink()
    out = capsys.readouterr().out
    assert "git 工作树里" in out and CANARY not in out
    assert cli_client.rows["project_context"] == []


def test_submit_refuses_a_file_inside_any_git_work_tree(cli_client, capsys, tmp_path):
    repo = tmp_path / "另一个仓"
    repo.mkdir()
    if subprocess.run(["git", "init", "-q", str(repo)], capture_output=True).returncode:
        pytest.skip("这台机器上 git init 不了")
    p = repo / "sub" / "资料.txt"
    p.parent.mkdir()
    p.write_text("资料", encoding="utf-8")
    assert cli.main(["context-submit", "--project", PID, "--file", str(p)]) == 1
    assert "git 工作树里" in capsys.readouterr().out
    d = tmp_path / "不在仓里"
    d.mkdir()
    (d / "方向.txt").write_text("方向", encoding="utf-8")
    ok = d / "资料.txt"
    ok.write_text("资料", encoding="utf-8")
    assert cli.main(["context-submit", "--project", PID, "--file", str(ok), "--direction-file", str(p)]) == 1, \
        "方向文件也一样拒"
    assert cli_client.rows["project_context"] == []


def test_submit_prints_only_numbers_and_splits_long_files(cli_client, capsys, tmp_path_factory, caplog):
    caplog.set_level(logging.DEBUG)
    body = "\n".join(CANARY + f"第{i}行资料。" + "字" * 200 for i in range(100))   # 约 2.2 万字: 切成两段
    p = _outside(tmp_path_factory, body)
    d = _outside(tmp_path_factory, "先讲适合谁", "方向.txt")
    assert cli.main(["context-submit", "--project", PID, "--file", str(p), "--direction-file", str(d)]) == 0
    out = capsys.readouterr().out
    assert CANARY not in out and CANARY not in caplog.text
    assert "v1: 本次一起存入 2 段" in out and "90 秒" in out
    [row] = cli_client.rows["project_context"]
    assert len(row["parts"]) == 2 and all(p_["src"] == "cli" for p_ in row["parts"])
    assert all(p_["chars"] <= store.CONTEXT_PART_MAX_CHARS for p_ in row["parts"])
    assert row["materials"].replace(store.CONTEXT_PART_SEP, "\n") == body, "只在换行处切开, 一个字不改"
    assert row["direction"] == "先讲适合谁"
    assert cli.main(["context-submit", "--project", PID, "--file", str(p)]) == 0
    assert "已经在这一版里了" in capsys.readouterr().out and len(cli_client.rows["project_context"]) == 1


def test_submit_writes_the_category_hint_from_the_brand_table(cli_client, capsys, tmp_path_factory, monkeypatch):
    """品牌表认得的项目, context-submit 也写品类线索(和工具同一个口径: priors.context_category_hint)。"""
    monkeypatch.setitem(priors.EXT_CATEGORY_BY_PROJECT, "求职留学", ("栖木课堂",))
    p = _outside(tmp_path_factory, "栖木课堂的课程资料。")
    assert cli.main(["context-submit", "--project", PID, "--file", str(p)]) == 0
    [row] = cli_client.rows["project_context"]
    assert row["hints"] == {"tv": "教育", "basis": "brand"}
    q = _outside(tmp_path_factory, "别的项目的资料。")
    assert cli.main(["context-submit", "--project", OTHER, "--file", str(q)]) == 0
    assert not _rows(cli_client, OTHER)[0].get("hints"), "认不出的项目不写线索"


def test_submit_keeps_a_new_direction_for_materials_it_already_has(cli_client, capsys, tmp_path_factory):
    """同一份资料文件带一个新的 --direction-file 再跑一次: 资料不再存, 方向记下(复审 r2 12-01: 原来只说「已经在这一版里了」)。"""
    p = _outside(tmp_path_factory, CANARY + "资料")
    assert cli.main(["context-submit", "--project", PID, "--file", str(p)]) == 0
    capsys.readouterr()
    d = _outside(tmp_path_factory, "先讲适合谁", "方向.txt")
    assert cli.main(["context-submit", "--project", PID, "--file", str(p), "--direction-file", str(d)]) == 0
    out = capsys.readouterr().out
    assert "策略方向(5 字)记下了" in out and CANARY not in out
    [row] = cli_client.rows["project_context"]
    assert row["direction"] == "先讲适合谁"


def test_submit_says_when_carried_parts_were_dropped(cli_client, capsys, tmp_path_factory):
    for i in range(4):
        store.insert_context_part(cli_client, PID, _text(9000 + i, CANARY), now=T0)
    cli_client.rows["project_context"][0]["status"] = "ready"
    p = _outside(tmp_path_factory, "补充的一段资料")
    assert cli.main(["context-submit", "--project", PID, "--file", str(p)]) == 0
    out = capsys.readouterr().out
    assert "最早的 1 段这一版没带上" in out and CANARY not in out


def test_submit_refuses_oversized_files_unknown_projects_and_says_when_the_table_is_missing(
        cli_client, capsys, tmp_path_factory, monkeypatch):
    big = _outside(tmp_path_factory, "\n".join("字" * 11000 for _ in range(5)))
    assert cli.main(["context-submit", "--project", PID, "--file", str(big)]) == 1
    assert "一个字都没存" in capsys.readouterr().out and cli_client.rows["project_context"] == []
    ok = _outside(tmp_path_factory, "资料")
    assert cli.main(["context-submit", "--project", "cccccccc-0000-0000-0000-00000000000f", "--file", str(ok)]) == 1
    assert "项目不存在" in capsys.readouterr().out
    assert cli.main(["context-submit", "--project", PID, "--file", str(ok) + ".不在"]) == 1

    def missing(*a, **k):
        raise RuntimeError("PGRST205 Could not find the table 'autowriter.project_context' in the schema cache")
    monkeypatch.setattr(store, "insert_context_batch", missing)
    monkeypatch.setattr(store, "list_contexts", missing)
    monkeypatch.setattr(store, "context_row", missing)
    monkeypatch.setattr(store, "retire_context", missing)
    for argv in (["context-submit", "--project", PID, "--file", str(ok)], ["context-list"],
                 ["context-show", "--project", PID], ["context-retire", "--project", PID, "--version", "1"]):
        assert cli.main(argv) == 1, argv
        assert "024_project_context.sql" in capsys.readouterr().out


MATERIALS = "栖木课堂的资料：一对一课程共12节，每节60分钟。所有新学员可以免费试听一次。"


def test_show_list_and_retire(cli_client, capsys):
    good = card(background="栖木课堂是一家虚构的机构。" + CANARY)
    bad = card(category={"tv": "宠物", "basis": "model"}, background=CANARY)
    cli_client.rows["project_context"] = [
        _row(1, "ready", card=good, ready_at="2026-12-08T07:00:00+00:00", materials=MATERIALS,
             parts=[{"sha": "x", "chars": 900, "offset": 0}]),
        _row(2, "ready", card=bad, materials=MATERIALS), _row(3, "pending")]
    assert cli.main(["context-show", "--project", PID, "--version", "1", "--level", "full"]) == 0
    out = capsys.readouterr().out
    assert "v1  ready  品类 教育(model)" in out and "项目背景卡 v1（12-08" in out and CANARY in out, \
        "context-show 只打到屏幕上, 给负责人看全卡"
    assert cli.main(["context-show", "--project", PID]) == 0
    out = capsys.readouterr().out
    assert "不合格" in out and "category.tv:not_in_vocab" in out and CANARY not in out, "不合格的卡不渲染"
    assert cli.main(["context-list"]) == 0
    out = capsys.readouterr().out
    assert "ready 2" in out and "pending 1" in out and "1 段 900 字" in out and "卡不合格" in out
    assert CANARY not in out, "清单里没有卡上的字"
    assert cli.main(["context-retire", "--project", PID, "--version", "2"]) == 0
    assert "退掉了(原来是 ready)" in capsys.readouterr().out
    assert cli.main(["context-retire", "--project", PID, "--version", "2"]) == 1
    assert cli.main(["context-show", "--project", PID, "--version", "7"]) == 1
    assert cli.main(["context-show", "--project", OTHER]) == 1
    # 出处不是这一版资料里的原文: context-show 照简报的口径判不合格(资料原文只拿来核, 不打印)
    cli_client.rows["project_context"] = [_row(1, "ready", card=good, materials="栖木课堂的资料：一对一课程共12节。")]
    assert cli.main(["context-show", "--project", PID]) == 0
    out = capsys.readouterr().out
    assert "不合格" in out and "facts[1].quote:not_in_materials" in out and "栖木课堂的资料" not in out


def test_chunks_split_on_newlines_and_hard_split_overlong_lines():
    assert cli._context_chunks("甲\n乙\n丙", 3) == ["甲\n乙", "丙"]
    assert cli._context_chunks("一" * 7, 3) == ["一一一", "一一一", "一"]
    assert cli._context_chunks("  \n\n ", 3) == []
    # 只在 \n 处分开: 回车、行分隔符一类留在原文里(复审 12-01: 原来 splitlines 把它们都换成了 \n)
    assert cli._context_chunks("甲\r\n乙", 100) == ["甲\r\n乙"]
    assert cli._context_chunks("甲\u2028乙\x0c丙", 100) == ["甲\u2028乙\x0c丙"]


# ══════════════════════════════════════════════════════════════════════
# 公开仓: 新加的文件里没有真品牌、没有非合成的 UUID
# ══════════════════════════════════════════════════════════════════════

CONTEXT_FILES = ("deskcore/context.py", "migrations/024_project_context.sql", "tests/test_project_context_card.py",
                 "tests/test_project_context_store.py", "tests/test_project_context_brief.py")
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


@pytest.mark.parametrize("rel", CONTEXT_FILES)
def test_context_files_carry_no_registered_brand_and_no_real_uuid(rel):
    text = (REPO / rel).read_text(encoding="utf-8")
    low = text.lower()
    hits = [b for b in priors.registered_brands() if b and b in low]
    assert not hits, f"{rel} 里出现了登记过的真品牌: 背景卡的例子只用虚构的品牌"
    for u in _UUID.findall(text):
        assert len(set(u.replace("-", "").lower())) <= 3, f"{rel} 里有一个不像合成的 UUID(前 8 位 {u[:8]})"


def test_the_guard_itself_catches_a_brand_and_a_uuid():
    brands = priors.registered_brands()
    assert brands, "品牌表空了, 上面那条守不住东西"
    import uuid
    assert len(set(str(uuid.uuid4()).replace("-", ""))) > 3, "随机的 UUID 认得出不是合成的"

def test_cli_batch_protects_repeated_first_part(cli_client, tmp_path_factory, monkeypatch):
    first = "甲" * store.CONTEXT_PART_MAX_CHARS
    for part in [first, "乙", "丙", "丁"]:
        store.insert_context_part(cli_client, PID, part, now=T0)
    cli_client.rows["project_context"][0]["status"] = "ready"
    p = _outside(tmp_path_factory, first + "\n新增的末段")
    monkeypatch.setattr(store, "insert_context_part", lambda *a, **kw: pytest.fail("不能分次写同一份文件"))
    assert cli.main(["context-submit", "--project", PID, "--file", str(p)]) == 0
    latest = max(_rows(cli_client, PID), key=lambda row: row["version"])
    assert first in latest["materials"] and "新增的末段" in latest["materials"]
    assert sum(not part["carried"] for part in latest["parts"]) == 2
