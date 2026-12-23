"""一份资料切出来的几段一次存进去(deskcore/store.py 的 insert_context_batch; docs/deskcore.md §3.55「存」)。

为什么有它: 一段一段调 insert_context_part 时, 和最新那一版一字不差的那段当重复直接回、在新开的一版里仍算「带过来的」,
同一次的后几段放不下时先把它挤掉。上一版 [A, B, C, D]、这一次切出 [A′, B, C, E], 一段一段存完是 [C, D, A′, E]。

钉住:
  · 上面那个例子存下来正好是 [A′, B, C, E]、全是这一次的、挤掉两段;
  · 第一段和上一版一样: 上一版 [A, B, C, D]、这一批 [A, B, X] → [D, A, B, X](只挤掉 C);
  · 全重复: 一个字不写, status 跟最新那一版(攒着写 queued); 整理失败的那一版不算, 再存算重试;
  · 全重复但方向新: 攒着的改方向(不开新版); 整理好的开新的一版, 这一批都是这一次的, 方向是新的;
  · 并进攒着的那一版: 别的几次贴的段原样留着(带过来的照旧是带过来的), 和这一批一样的那段换成这一批的、挪到后面;
    别的几次贴的段不挤, 这一批放不下就整批不收;
  · 批内重复只留第一次、空段跳过、超长段 / 空批 / 方向超长整批不收、一行不写; source、hints 的规矩同 insert_context_part;
  · 比较并替换没写上重读再来、只写一版; 次数用完 ContextBusy; 新开一版撞唯一索引重读、并进别人刚开的那一版;
    另一次只把带过来的段换成这一次贴的(资料一字不差、sha 不变), 读得早的这一次也写不上、重读(Codex 复审 12-11 的 P2);
  · 日志里只有版本号、段数、字数、sha 的前 8 位。

全部是合成数据: 项目号 ``p-demo-…``, 资料是虚构的示例句子。
"""
from __future__ import annotations

import copy
import logging
from datetime import datetime, timedelta, timezone

import pytest

from deskcore import store
from tests.fakes import FakeClient, FakeResponse

PID = "p-demo-1"
OTHER = "p-demo-2"
T0 = datetime(2026, 12, 12, 7, 0, tzinfo=timezone.utc)
EARLIER = T0 - timedelta(days=1)
SEP = store.CONTEXT_PART_SEP
MARK = "资料标记串BATCHMARK"


def _client(rows=None, cls=FakeClient, **kw) -> FakeClient:
    return cls(rows={"project_context": list(rows or [])}, **kw)


def _rows(c, pid=PID):
    return sorted((r for r in c.rows["project_context"] if r["project_id"] == pid), key=lambda r: r["version"])


def _part(mark: str, n: int = 9500) -> str:
    """n 个字的一段示例资料, 以 ``mark`` 开头(每段不一样)。"""
    return (mark + "这是一段示例资料，讲课程怎么排、适合谁。" * (n // 19 + 1))[:n]


A, B, C, D, E, X = (_part(m) for m in ("甲段", "乙段", "丙段", "丁段", "戊段", "新段"))
A2 = "【方向文件 2026-12-12｜周会纪要.md｜先讲适合谁】\n\n" + A[:9400]      # A′: 第一段带了新的抬头


def _sha(text: str) -> str:
    return store._sha256(text)


def _shas(row) -> list[str]:
    return [p["sha"] for p in row["parts"]]


def _seed_ready(c, texts, pid=PID, direction=""):
    """上一版: ``texts`` 一段一段存进一版(工具那一路), 标成整理好的。"""
    for t in texts:
        store.insert_context_part(c, pid, t, direction=direction, now=EARLIER)
    for r in c.rows["project_context"]:
        if r["project_id"] == pid:
            r["status"] = "ready"


def _writes(c) -> list[dict]:
    return [x for x in c.calls if x["op"] in ("insert", "update", "upsert", "delete")]


# ══════════════════════════════════════════════════════════════════════
# 这一批的段都算这一次贴的
# ══════════════════════════════════════════════════════════════════════

def test_the_reported_example_keeps_every_part_of_this_batch():
    """上一版(整理好的)[A, B, C, D], 这一次 [A′, B, C, E]: 新的一版正好是 [A′, B, C, E], 全是这一次的, 挤掉 A 和 D。"""
    c = _client()
    _seed_ready(c, [A, B, C, D], direction="原来的方向")
    r = store.insert_context_batch(c, PID, [A2, B, C, E], source="ops", now=T0)
    v1, v2 = _rows(c)
    assert v1["status"] == "ready" and _shas(v1) == [_sha(t) for t in (A, B, C, D)], "上一版原样留着"
    assert v2["status"] == "pending" and v2["version"] == 2
    assert _shas(v2) == [_sha(t) for t in (A2, B, C, E)], "这一次的四段一段不少, 顺序照原样"
    assert [p["carried"] for p in v2["parts"]] == [False] * 4 and {p["src"] for p in v2["parts"]} == {"ops"}
    assert _sha(D) not in _shas(v2), "过时的 D 不留"
    assert v2["materials"] == SEP.join([A2, B, C, E]) and len(store._context_parts(v2)) == 4
    assert {p["at"] for p in v2["parts"]} == {T0.isoformat(timespec="seconds")}, "B、C 也记这一次的时间"
    assert v2["direction"] == "原来的方向", "没给方向就沿用上一版的"
    assert r == {"version": 2, "parts": 4, "total_chars": len(v2["materials"]), "carried": 0, "status": "queued",
                 "duplicate": False, "dropped": 2, "stored": 4}


def test_a_first_part_equal_to_the_last_version_is_not_squeezed_out():
    """第一段和上一版的一段一字不差(同一天、同文件名、同说明、开头没改): 上一版 [A, B, C, D]、这一批 [A, B, X]
    → [D, A, B, X], 只挤掉 C。"""
    c = _client()
    _seed_ready(c, [A, B, C, D])
    r = store.insert_context_batch(c, PID, [A, B, X], source="ops", now=T0)
    v2 = _rows(c)[-1]
    assert _shas(v2) == [_sha(t) for t in (D, A, B, X)]
    assert [p["carried"] for p in v2["parts"]] == [True, False, False, False]
    assert v2["parts"][0]["at"] == EARLIER.isoformat(timespec="seconds"), "带过来的那段原样带着它原来的记录"
    assert all(p["at"] == T0.isoformat(timespec="seconds") and p["src"] == "ops" for p in v2["parts"][1:])
    assert (r["version"], r["parts"], r["carried"], r["dropped"], r["stored"], r["duplicate"]) == (2, 4, 1, 1, 3, False)


# ══════════════════════════════════════════════════════════════════════
# 全重复 / 方向
# ══════════════════════════════════════════════════════════════════════

def test_the_same_batch_again_writes_nothing(caplog):
    caplog.set_level(logging.INFO)
    c = _client()
    store.insert_context_batch(c, PID, [A, B], direction="先讲适合谁", source="ops", now=T0)
    before, n = copy.deepcopy(c.rows["project_context"]), len(_writes(c))
    r = store.insert_context_batch(c, PID, ["  " + A + "\n", B], now=T0 + timedelta(seconds=30))
    [row] = _rows(c)
    assert r == {"version": 1, "parts": 2, "total_chars": len(row["materials"]), "carried": 0, "status": "queued",
                 "duplicate": True, "dropped": 0}
    store.insert_context_batch(c, PID, [B], direction=" 先讲适合谁 ", now=T0 + timedelta(seconds=40))
    assert c.rows["project_context"] == before and len(_writes(c)) == n, "一个字都不写(方向一样、只交其中一段也是)"
    for status in ("building", "ready"):
        c.rows["project_context"][0]["status"] = status
        before = copy.deepcopy(c.rows["project_context"])
        r = store.insert_context_batch(c, PID, [A, B], source="ops", now=T0 + timedelta(minutes=10))
        assert r["duplicate"] is True and r["status"] == status and r["version"] == 1
        assert c.rows["project_context"] == before and len(_writes(c)) == n
    assert "context batch duplicate (project=%s version=1 parts=2 sha=%s,%s)" % (PID, _sha(A)[:8], _sha(B)[:8]) \
        in caplog.text


def test_a_batch_after_a_failed_build_is_a_retry():
    c = _client()
    store.insert_context_batch(c, PID, [A, B], now=T0)
    c.rows["project_context"][0]["status"] = "failed"
    r = store.insert_context_batch(c, PID, [A, B], now=T0 + timedelta(minutes=10))
    assert r["duplicate"] is False and r["version"] == 2
    v2 = _rows(c)[-1]
    assert _shas(v2) == [_sha(A), _sha(B)] and [p["carried"] for p in v2["parts"]] == [False, False], \
        "失败那一版里和这一批一样的段不再带, 新的一版里只有一份"


def test_the_same_batch_with_a_new_direction_updates_the_pending_version():
    c = _client()
    store.insert_context_batch(c, PID, [A, B], direction="原来的方向", now=T0)
    old_sha = _rows(c)[0]["materials_sha"]
    r = store.insert_context_batch(c, PID, [A, B], direction=" 先讲适合谁 ", now=T0 + timedelta(seconds=40))
    [row] = _rows(c)
    assert (r["version"], r["duplicate"], r["status"], r["dropped"], r["stored"]) == (1, False, "queued", 0, 2)
    assert row["direction"] == "先讲适合谁" and _shas(row) == [_sha(A), _sha(B)], "不开新版, 改方向"
    assert row["claimable_at"] == (T0 + timedelta(seconds=40 + store.CONTEXT_DEBOUNCE_SEC)).isoformat()
    upd = [x for x in c.calls if x["op"] == "update"][-1]
    assert ("eq", "materials_sha", old_sha) in upd["filters"] and ("eq", "status", "pending") in upd["filters"]


def test_the_same_batch_with_a_new_direction_opens_a_new_version_once_built():
    c = _client()
    store.insert_context_batch(c, PID, [A, B], direction="原来的方向", now=T0)
    c.rows["project_context"][0]["status"] = "ready"
    r = store.insert_context_batch(c, PID, [A, B], direction="先讲适合谁", now=T0 + timedelta(minutes=10))
    v1, v2 = _rows(c)
    assert v1["status"] == "ready" and v1["direction"] == "原来的方向", "上一版原样留着"
    assert v2["status"] == "pending" and v2["direction"] == "先讲适合谁"
    assert _shas(v2) == [_sha(A), _sha(B)] and [p["carried"] for p in v2["parts"]] == [False, False]
    assert (r["version"], r["duplicate"], r["carried"], r["dropped"]) == (2, False, 0, 0)


# ══════════════════════════════════════════════════════════════════════
# 并进攒着的那一版
# ══════════════════════════════════════════════════════════════════════

P, Q, R = (_part(m, 3000) for m in ("别的一次", "这一次一", "这一次二"))


def test_a_batch_merges_into_the_pending_version_after_the_other_parts():
    c = _client()
    store.insert_context_part(c, PID, P, now=T0)                  # 别的一次贴的, 还攒着
    old_sha = _rows(c)[0]["materials_sha"]
    r = store.insert_context_batch(c, PID, [Q, R], source="ops", now=T0 + timedelta(seconds=20))
    [row] = _rows(c)
    assert _shas(row) == [_sha(P), _sha(Q), _sha(R)] and [p["carried"] for p in row["parts"]] == [False] * 3
    assert row["parts"][0]["src"] == "tool" and row["parts"][0]["at"] == T0.isoformat(timespec="seconds"), \
        "别的一次贴的那段原样留着"
    assert (r["version"], r["parts"], r["stored"], r["duplicate"]) == (1, 3, 2, False)
    upd = [x for x in c.calls if x["op"] == "update"][-1]
    assert ("eq", "materials_sha", old_sha) in upd["filters"], "并进去是比较并替换"


def test_a_panel_file_is_ready_to_build_at_once_but_pasted_parts_still_wait():
    """面板传的文件一次就是一整份: 不再白等 90 秒(2026-12-22)。那一版里还攒着对话 / CLI 刚贴的段、或者后来又贴进来一段,
    照旧等 90 秒凑齐; 从上一版带过来的段不算「刚贴的」。"""
    wait = timedelta(seconds=store.CONTEXT_DEBOUNCE_SEC)
    c = _client()
    store.insert_context_batch(c, PID, [P, Q], source="ops", now=T0)
    assert _rows(c)[0]["claimable_at"] == T0.isoformat(), "只有面板传的这一份: 马上能整理"
    t1 = T0 + timedelta(seconds=20)
    store.insert_context_part(c, PID, R, now=t1)                  # 还没轮到整理, 对话里又贴了一段
    assert _rows(c)[0]["claimable_at"] == (t1 + wait).isoformat(), "多段粘贴照旧等"
    t2 = T0 + timedelta(seconds=30)
    store.insert_context_batch(c, PID, [A], source="ops", now=t2)
    assert len(_rows(c)) == 1 and _rows(c)[0]["claimable_at"] == (t2 + wait).isoformat(), "里面有刚贴的段: 照旧等"

    c = _client()
    store.insert_context_part(c, PID, P, now=T0)
    _rows(c)[0]["status"] = "ready"
    store.insert_context_batch(c, PID, [Q], source="ops", now=t1)
    new = _rows(c)[-1]
    assert [p["carried"] for p in new["parts"]] == [True, False] and new["claimable_at"] == t1.isoformat(), \
        "上一版带过来的贴的段不算刚贴的"
    c = _client()
    store.insert_context_batch(c, PID, [P], source="cli", now=T0)
    assert _rows(c)[0]["claimable_at"] == (T0 + wait).isoformat(), "只有面板的文件才不等"


def test_a_part_already_pending_is_replaced_by_this_batch_and_moved_back():
    c = _client()
    store.insert_context_part(c, PID, Q, now=T0)
    store.insert_context_part(c, PID, P, now=T0 + timedelta(seconds=5))
    store.insert_context_batch(c, PID, [Q, R], source="ops", now=T0 + timedelta(seconds=20))
    [row] = _rows(c)
    assert _shas(row) == [_sha(P), _sha(Q), _sha(R)], "和这一批一样的那段挪到后面, 只留一份"
    assert row["parts"][1]["src"] == "ops" and row["parts"][1]["at"] == (T0 + timedelta(seconds=20)).isoformat(
        timespec="seconds"), "换成这一批的那份"


def test_carried_parts_in_the_pending_version_stay_carried_and_are_squeezed_first():
    c = _client()
    _seed_ready(c, [A, B, C])                                     # 上一版三段
    store.insert_context_part(c, PID, P, now=T0)                  # 别的一次: 开了 v2 = [A, B, C 带过来的, P]
    assert [p["carried"] for p in _rows(c)[-1]["parts"]] == [True, True, True, False]
    r = store.insert_context_batch(c, PID, [Q, R], source="ops", now=T0 + timedelta(seconds=20))
    v1, v2 = _rows(c)
    assert _shas(v2) == [_sha(t) for t in (C, P, Q, R)], "六段放不下: 挤掉最早带过来的 A、B, 别的一次贴的 P 不挤"
    assert [p["carried"] for p in v2["parts"]] == [True, False, False, False]
    assert (r["version"], r["parts"], r["carried"], r["dropped"], r["stored"]) == (2, 4, 1, 2, 2)


def test_parts_only_carried_into_the_pending_version_are_not_a_duplicate():
    c = _client()
    _seed_ready(c, [A, B, C])                                     # 上一版三段
    store.insert_context_part(c, PID, P, now=T0)                  # 别的一次: 开了 v2 = [A, B, C 带过来的, P]
    r = store.insert_context_batch(c, PID, [A, B], source="ops", now=T0 + timedelta(seconds=20))
    assert r["duplicate"] is False, "A、B 在攒着的那一版里只是带过来的, 不算这一批已经存下了"
    v1, v2 = _rows(c)
    assert _shas(v2) == [_sha(t) for t in (C, P, A, B)]
    assert [p["carried"] for p in v2["parts"]] == [True, False, False, False], "A、B 换成这一次的, 不会再被先挤掉"
    again = store.insert_context_batch(c, PID, [A, B], source="ops", now=T0 + timedelta(seconds=30))
    assert again["duplicate"] is True, "换成这一次的以后再存一次才是重复"


def test_other_fresh_pending_parts_are_never_squeezed_out():
    c = _client()
    store.insert_context_part(c, PID, _part("别的一次", 12000), now=T0)
    before = copy.deepcopy(c.rows["project_context"])
    with pytest.raises(store.ContextInputError):
        store.insert_context_batch(c, PID, [_part("这一次一", 12000), _part("这一次二", 12000),
                                            _part("这一次三", 12000)], now=T0 + timedelta(seconds=20))
    assert c.rows["project_context"] == before, "放不下就整批不收, 一行不写"


# ══════════════════════════════════════════════════════════════════════
# 收不收
# ══════════════════════════════════════════════════════════════════════

def test_repeats_and_blank_parts_in_the_batch():
    c = _client()
    r = store.insert_context_batch(c, PID, [Q, "  ", " " + Q + " ", "\n\t", None, R, Q], now=T0)
    [row] = _rows(c)
    assert _shas(row) == [_sha(Q), _sha(R)], "空段跳过, 批内一字不差的只留第一次出现的"
    assert row["materials"] == Q + SEP + R and r["stored"] == 2 and r["parts"] == 2


@pytest.mark.parametrize("texts", [[], ["", "   ", "\n"], None])
def test_an_empty_batch_is_refused(texts):
    c = _client()
    with pytest.raises(store.ContextInputError) as e:
        store.insert_context_batch(c, PID, texts, now=T0)
    assert str(e.value) == "资料是空的, 没有存。"
    assert c.calls == [], "一个请求都不发"


def test_an_overlong_part_refuses_the_whole_batch():
    c = _client()
    with pytest.raises(store.ContextInputError) as e:
        store.insert_context_batch(c, PID, [Q, "", MARK + "长" * store.CONTEXT_PART_MAX_CHARS], now=T0)
    msg = str(e.value)
    assert "第 3 段" in msg and str(store.CONTEXT_PART_MAX_CHARS) in msg and MARK not in msg
    assert c.calls == [] and c.rows["project_context"] == [], "前面那段也不存"
    store.insert_context_batch(c, PID, ["长" * store.CONTEXT_PART_MAX_CHARS], now=T0)   # 正好 12000: 收
    assert len(_rows(c)) == 1


def test_an_overlong_direction_refuses_the_whole_batch():
    c = _client()
    with pytest.raises(store.ContextInputError) as e:
        store.insert_context_batch(c, PID, [Q], direction="方" * (store.CONTEXT_DIRECTION_MAX_CHARS + 1), now=T0)
    assert str(store.CONTEXT_DIRECTION_MAX_CHARS) in str(e.value) and c.calls == []


def test_a_batch_that_cannot_fit_by_itself_writes_nothing():
    c = _client()
    _seed_ready(c, [A])
    before, n = copy.deepcopy(c.rows["project_context"]), len(_writes(c))
    with pytest.raises(store.ContextInputError) as e:
        store.insert_context_batch(c, PID, [_part(f"第{i}段", 3000) for i in range(5)], now=T0)
    assert "4 段" in str(e.value), "五段: 挤掉带过来的 A 也放不下, 这一批自己就超了"
    assert c.rows["project_context"] == before and len(_writes(c)) == n


def test_source_and_hints_follow_the_single_part_rules():
    c = _client()
    store.insert_context_batch(c, PID, [Q], source="别的来源", now=T0, hints={"tv": "教育", "basis": "brand"})
    [row] = _rows(c)
    assert row["parts"][0]["src"] == "tool", "不认识的来源记 tool"
    assert row["hints"] == {"tv": "教育", "basis": "brand"}
    store.insert_context_batch(c, PID, [R], source="ops", now=T0 + timedelta(seconds=5))
    assert _rows(c)[0]["hints"] == {"tv": "教育", "basis": "brand"}, "没给线索的那一次不抹掉已有的"
    assert "hints" not in [x for x in c.calls if x["op"] == "update"][-1]["payload"]
    other = _client()
    store.insert_context_batch(other, PID, [Q], now=T0, hints={})
    assert _rows(other)[0].get("hints") is None, "空的线索当没有"
    assert _rows(c, OTHER) == [], "别的项目一行不写"


# ══════════════════════════════════════════════════════════════════════
# 并发
# ══════════════════════════════════════════════════════════════════════

class _LoseUpdates(FakeClient):
    """前 ``lose`` 次 update 回 0 行(像是别人刚并进去一段 / worker 刚领走), 之后照常。"""

    def __init__(self, *a, lose: int = 0, **kw):
        super().__init__(*a, **kw)
        self.lose = lose

    def _execute(self, q):
        if q.op == "update" and q.table_name == "project_context" and self.lose > 0:
            self.lose -= 1
            self.calls.append({"table": q.table_name, "op": "update-lost"})
            return FakeResponse([])
        return super()._execute(q)


def _reads(c) -> int:
    return sum(1 for x in c.calls if x.get("op") == "select" and x.get("cols") == store._CONTEXT_SRC_COLS)


def test_a_lost_compare_and_swap_rereads_and_writes_once():
    c = _client(cls=_LoseUpdates)
    store.insert_context_part(c, PID, P, now=T0)
    c.lose, reads = 1, _reads(c)
    r = store.insert_context_batch(c, PID, [Q, R], source="ops", now=T0 + timedelta(seconds=20))
    ops = [x["op"] for x in c.calls]
    assert ops.count("update-lost") == 1 and ops.count("update") == 1 and _reads(c) - reads == 2, "重读一次, 写一次"
    [row] = _rows(c)
    assert _shas(row) == [_sha(P), _sha(Q), _sha(R)] and (r["version"], r["parts"]) == (1, 3), "只写了一版"


def test_three_lost_compare_and_swaps_are_busy_and_write_nothing():
    c = _client(cls=_LoseUpdates)
    store.insert_context_part(c, PID, P, now=T0)
    before = copy.deepcopy(c.rows["project_context"])
    c.lose = store.CONTEXT_RETRIES
    with pytest.raises(store.ContextBusy):
        store.insert_context_batch(c, PID, [Q, R], now=T0 + timedelta(seconds=20))
    assert c.rows["project_context"] == before


class _AnotherUploadFirst(FakeClient):
    """第一次改 project_context 之前, 先让另一次贴(``other``)整个跑完 —— 这一次手里读到的那份已经旧了。"""

    other = None

    def _execute(self, q):
        if q.op == "update" and q.table_name == "project_context" and self.other:
            run, self.other = self.other, None
            run()
        return super()._execute(q)


def test_a_stale_writer_rereads_after_another_upload_only_promoted_carried_parts():
    """攒着的 [A, B, C 带过来的, X]; 这一次 [Y] 读完、还没写, 另一次 [A, B, C, X] 把四段都换成这一次贴的 —— 资料一字不差、
    materials_sha 不变。只比 sha 的话这一次照样写得上, 把 A 当带过来的挤掉(另一次已经回了「存下了」)。现在 updated_at
    变了, 这一次写不上、重读: 四段都是贴过的、不挤, 放不下就整批不收, A、B、C、X 都在。"""
    y = _part("又一段")
    c = _client(cls=_AnotherUploadFirst)
    _seed_ready(c, [A, B, C])
    store.insert_context_part(c, PID, X, now=T0)                          # v2 = [A, B, C 带过来的, X]
    c.other = lambda: store.insert_context_batch(c, PID, [A, B, C, X], source="ops", now=T0 + timedelta(seconds=30))
    with pytest.raises(store.ContextInputError):
        store.insert_context_batch(c, PID, [y], source="ops", now=T0 + timedelta(seconds=20))
    v2 = _rows(c)[-1]
    assert _shas(v2) == [_sha(t) for t in (A, B, C, X)], "另一次存下的四段一段不少"
    assert [p["carried"] for p in v2["parts"]] == [False] * 4
    assert v2["updated_at"] == (T0 + timedelta(seconds=30)).isoformat(), "留下的是另一次写的那一下"


class _UniqueClash(FakeClient):
    """第一次 insert 撞唯一索引: 就在这时别人开了同一个项目的那一版(行已经在库里了)。"""

    clashed = False

    def _execute(self, q):
        if q.op == "insert" and q.table_name == "project_context" and not self.clashed:
            self.clashed = True
            self.rows["project_context"].append(dict(
                q.payload, id="row-other", materials=P, materials_sha=_sha(P),
                parts=[{"sha": _sha(P), "at": "2026-12-12T06:59:00+00:00", "src": "tool", "chars": len(P),
                        "offset": 0, "carried": False}]))
            raise RuntimeError('{"code":"23505","message":"duplicate key value violates unique constraint '
                               '\\"project_context_one_pending\\""}')
        return super()._execute(q)


def test_a_unique_clash_on_insert_rereads_and_merges_into_the_other_version():
    c = _client(cls=_UniqueClash)
    r = store.insert_context_batch(c, PID, [Q, R], source="ops", now=T0)
    [row] = _rows(c)
    assert _shas(row) == [_sha(P), _sha(Q), _sha(R)] and r["version"] == 1 and r["stored"] == 2


def test_other_insert_errors_are_raised():
    class Broken(FakeClient):
        def _execute(self, q):
            if q.op == "insert":
                raise RuntimeError("connection reset")
            return super()._execute(q)

    with pytest.raises(RuntimeError, match="connection reset"):
        store.insert_context_batch(_client(cls=Broken), PID, [Q], now=T0)


# ══════════════════════════════════════════════════════════════════════
# 日志
# ══════════════════════════════════════════════════════════════════════

def test_the_log_line_has_numbers_and_sha_prefixes_only(caplog):
    caplog.set_level(logging.INFO)
    c = _client()
    _seed_ready(c, [A, B, C, D])
    q, r = MARK + Q, MARK + R
    store.insert_context_batch(c, PID, [q, r], source="ops", now=T0)
    want = (f"context batch stored (project={PID} version=2 parts=2/4 chars={len(q) + len(r)} "
            f"total={len(_rows(c)[-1]['materials'])} dropped=2 sha={_sha(q)[:8]},{_sha(r)[:8]})")
    assert want in [x.getMessage() for x in caplog.records if x.name == "deskcore.store"]
    assert MARK not in caplog.text
