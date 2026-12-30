"""运营面板首页工作流图要的数: ``GET /ops/flow``(2026-12-22, deskcore/flowinfo.py, migrations/032、033, docs/deskcore.md §3.65)。

钉住:
  1. 鉴权同 ``/ops/…`` 那几个: 没设钥匙 404、钥匙不对 401(写手钥匙也不行); 只认 GET; 不进调用留痕;
  2. 只有写明的键能出门, 值只许是数、真假、时刻: 库里多回了项目名、代号、异常原文, 回包和日志里都没有;
  3. 借卡那段恰好三个键(W-62), 写手工具那段没有借卡的工具 —— 函数的原文里也一样;
  4. 两部分各存各的(170 / 900 秒), 有旧的马上回旧的、后台换新; 没有的一起读、合计最多等 10 秒; 同一部分同一时刻只读一趟;
     读挂了 30 秒内不再读; 一部分读不到照样 200, 两部分都读不到 503, 函数还没建是 not_ready;
  5. 等的线程用自己的额度, 不占传文件、查代号那两个;
  6. 写手插件来取协议(REST、MCP 两条路)记一下时刻, 别的工具、curl、Claude Code、没取成的都不记。
每一段的数对不对, 在真 PostgreSQL 上核(tests/sql_parity_check.py 的 _check_flow_signals)。全是现编的数和名字。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

fastapi_testclient = pytest.importorskip("fastapi.testclient")
pytest.importorskip("mcp")

import deskcore.app as A                                   # noqa: E402
from deskcore import calllog, flowinfo, opsdoc             # noqa: E402
from tests.test_client_mark_http import INIT, MCP_H, _call, _post, log, mcp  # noqa: E402,F401 — 夹具

TOKEN = "demo-flow-token-" + "x" * 30
WRITER = "k-demo-flow-writer"
OPS = {"Authorization": "Bearer " + TOKEN}
H = {"X-Deskcore-Key": WRITER}
WHEN = "2026-12-22T09:50:00.123456+00:00"
NAME, CODE, SECRET = "示例项目NAMEMARK", "DEMOCODEMARK", "sk-demo-SECRETMARK"
MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
SQL = (MIGRATIONS / "033_flow_signals_counting.sql").read_text(encoding="utf-8")               # flow_signals 最后改在这里
SNAPSHOT_SQL = (MIGRATIONS / "032_flow_signals.sql").read_text(encoding="utf-8")               # flow_snapshot 还是 032 那一份


def _filled(shape, leaf=3):
    """照 SHAPE 填满一份: 每个键都有, 值是个数(写明了只许几个词的填其中一个)。"""
    if isinstance(shape, dict):
        return {k: _filled(v, leaf) for k, v in shape.items()}
    return sorted(shape)[0] if isinstance(shape, frozenset) else leaf


class _Missing(Exception):
    """PostgREST 找不到函数时的样子(带 code, 原文里有函数名)。"""
    code = "PGRST202"

    def __str__(self):
        return "Could not find the function autowriter.flow_signals(_part) in the schema cache"


class _TooSlow(Exception):
    code = "57014"


class _DB:
    """假库: 每一部分回什么(一份数, 或者一个要抛的异常)、读了几次; ``hold`` 里的那部分读到放行为止。"""

    def __init__(self):
        self.out = {p: _filled(flowinfo.SHAPE[p]) for p in flowinfo.TTL}
        self.calls: list[str] = []
        self.hold: dict[str, threading.Event] = {}

    def rpc(self, name, args):
        assert name == "flow_signals" and set(args) == {"_part"}
        part = args["_part"]

        def execute():
            self.calls.append(part)
            if part in self.hold:
                assert self.hold[part].wait(10), "测试没放行"
            got = self.out[part]
            if isinstance(got, Exception):
                raise got
            return SimpleNamespace(data=got)
        return SimpleNamespace(execute=execute)


@pytest.fixture()
def flow(monkeypatch):
    db = _DB()
    now = {"t": 1000.0}
    flowinfo.reset()
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps({WRITER: {"user_id": "22222222-2222-2222-2222-222222222222", "name": "示例写手"}}))
    monkeypatch.setenv(opsdoc.OPS_TOKEN_ENV, TOKEN)
    monkeypatch.setattr(A, "_view_client", lambda: db)
    monkeypatch.setattr(flowinfo, "_clock", lambda: now["t"] + time.monotonic() * 1e-9)
    yield SimpleNamespace(db=db, now=now, tc=fastapi_testclient.TestClient(A.app, raise_server_exceptions=False))
    for gate in db.hold.values():
        gate.set()
    _settled()
    flowinfo.reset()


def _settled() -> None:
    """后台那几趟都跑完。"""
    for part in flowinfo._parts.values():
        if (running := part.running) is not None:
            assert running.wait(10)


def _get(flow, **kw):
    return flow.tc.get("/ops/flow", headers=OPS, **kw)


# ── 1. 鉴权、动词、留痕 ─────────────────────────────────────────────────────────────────────────────────

def test_it_is_404_until_a_long_enough_token_is_set(flow, monkeypatch):
    for value in ("", "short", "y" * 31):
        monkeypatch.setenv(opsdoc.OPS_TOKEN_ENV, value)
        r = _get(flow)
        assert r.status_code == 404 and r.json() == {"detail": "Not Found"}
    assert flow.db.calls == []


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong-" + "z" * 40}, {"Authorization": "Bearer " + WRITER}, H])
def test_a_wrong_token_or_a_writer_key_is_a_401_and_reads_nothing(flow, headers):
    r = flow.tc.get("/ops/flow", headers=headers)
    assert r.status_code == 401 and "DESKCORE_OPS_TOKEN" in r.json()["detail"]
    assert TOKEN not in r.text and flow.db.calls == []


def test_only_that_get_skips_the_writer_key_layer(flow):
    for method, path in (("POST", "/ops/flow"), ("PUT", "/ops/flow"), ("DELETE", "/ops/flow"), ("GET", "/ops/flow/"), ("GET", "/ops/flowx")):
        r = flow.tc.request(method, path, headers=OPS)
        assert r.status_code == 401 and "reason" in r.json(), f"{method} {path} 要过写手钥匙那一层"
    assert flow.db.calls == []


def test_it_is_not_a_tool_call_and_leaves_no_call_log(flow, monkeypatch):
    monkeypatch.setattr(calllog, "submit", lambda **kw: pytest.fail("问工作流图的数不是写手的调用"))
    assert _get(flow).status_code == 200


# ── 2 / 3. 哪些键能出门 ─────────────────────────────────────────────────────────────────────────────────

def test_the_reply_has_exactly_the_agreed_keys(flow):
    r = _get(flow)
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"v", "desk", "tv", "errors", "proc"} and body["v"] == 1 and body["errors"] == {}
    for part, sections in flowinfo.SHAPE.items():
        at = body[part].pop("at")
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", at)
        assert body[part] == flow.db.out[part], "写明的键一个不少"
        assert set(body[part]) == set(sections)
    assert set(body["proc"]) == {"started_at", "commit", "last_plugin_at", "log"}
    assert set(body["proc"]["log"]) == {"written", "dropped", "failed", "pending", "queue_max"}
    assert body["proc"]["commit"] == A.BUILD_COMMIT and body["proc"]["last_plugin_at"] is None


def test_borrow_is_exactly_three_numbers_and_no_borrow_tool_is_ever_named(flow):
    """W-62: 库里就算多回了时刻、总次数、按天按项目的数, 也走不出这道门。"""
    flow.db.out["desk"]["borrow"] = {"recent_ok": True, "bad_streak": 0, "none_streak": 2, "last_ok": WHEN, "n": 40, "withheld": 7,
                                     "by_day": {"2026-12-21": 3}, "by_project": {CODE: 1}}
    flow.db.out["desk"]["tools"]["borrow_lessons"] = {"last_at": WHEN, "bad_streak": 0}
    r = _get(flow)
    assert r.json()["desk"]["borrow"] == {"recent_ok": True, "bad_streak": 0, "none_streak": 2}
    assert set(r.json()["desk"]["tools"]) == {"open_project", "draw_angles", "check_drafts", "score_drafts", "check_rules", "comments_for", "score_comments"}
    assert "borrow_lessons" not in r.text and "withheld" not in r.text and WHEN not in r.text


def test_names_codes_and_free_text_never_leave(flow, caplog):
    caplog.set_level(logging.DEBUG)
    desk, tv = flow.db.out["desk"], flow.db.out["tv"]
    desk["wiring"]["names"] = [NAME]                        # 多出来的键
    desk["draw"]["last_at"] = NAME                          # 该是时刻的地方混进了字
    desk["links"]["nightly_run"] = {"at": WHEN, "state": CODE, "ended_at": None, "crashed": {CODE: "x"}}
    desk["knowledge"] = {"err": "42P01", "msg": "relation " + SECRET}
    desk["compile"] = {"err": SECRET}                       # 不是五位码的 err 也不带
    tv["intake"]["undeclared_cols"] = [NAME]
    tv["snapshot"] = NAME
    tv[CODE] = {"n": 1}
    r = _get(flow)
    assert r.status_code == 200
    d, t = r.json()["desk"], r.json()["tv"]
    assert d["wiring"] == {"active_7d": 3, "active_14d": 3, "unwired_7d": 3, "unwired_14d": 3}
    assert d["draw"] == {"last_at": None, "n": 3, "live": 3, "snap": 3, "none": 3}
    assert d["links"]["nightly_run"] == {"at": WHEN, "state": None, "ended_at": None}
    assert d["knowledge"] == {"err": "42P01"} and d["compile"] == {}
    assert t["intake"]["undeclared_cols"] is None and t["snapshot"] is None and CODE not in t
    for mark in (NAME, CODE, SECRET, TOKEN):
        assert mark not in r.text and mark not in caplog.text


@pytest.mark.parametrize("ok", ["2026-12-21", "2026-12-22T09:50:00", WHEN, "2026-12-22T09:50:00Z", 0, 1.5, True, False, None])
def test_what_a_value_may_be(ok):
    assert flowinfo.clean(None, ok) == ok


@pytest.mark.parametrize("bad", ["", "三天前", "2026-12-22 示例", "2026-12-22T09:50:00 DEMO", "failed", float("nan"), float("inf"), [1], {"n": 1}])
def test_what_a_value_may_not_be(bad):
    assert flowinfo.clean(None, bad) is None


def _sections(part: str) -> dict[str, str]:
    """函数里这一部分的每一段: 名字 → 那一段的 SQL。"""
    body = SQL.split(f"IF _part = '{part}' THEN", 1)[1].split("END IF;", 1)[0]
    out = {}
    for chunk in body.split("\n    BEGIN  -- ")[1:]:
        for name in re.findall(r"'(\w+)', jsonb_build_object\('err', SQLSTATE\)", chunk):
            out[name] = re.sub(r"--[^\n]*", "", chunk)
    if "snapshot" in out:                                   # 这一段的数在它调的那个小函数里
        out["snapshot"] += SNAPSHOT_SQL.split("FUNCTION autowriter.flow_snapshot()", 1)[1].split("\n$$;", 1)[0]
    return out


@pytest.mark.parametrize("part", ["desk", "tv"])
def test_the_white_list_and_the_function_name_the_same_sections_and_keys(part):
    sections = _sections(part)
    assert set(sections) == set(flowinfo.SHAPE[part])

    def keys(shape):
        return {k for k in shape} | {x for v in shape.values() if isinstance(v, dict) for x in keys(v)} if isinstance(shape, dict) else set()
    for name, chunk in sections.items():
        missing = [k for k in keys(flowinfo.SHAPE[part][name]) if f"'{k}'" not in chunk]
        assert not missing, f"{part}.{name}: 白名单里有、函数里没有 {missing}"


def test_033_only_recounts_five_numbers():
    """033 换的是数法: 键一个没多、一个没少, 别的段(尤其借卡那段, W-62)和 032 逐字一样。"""
    def body(text):
        return text.split("CREATE OR REPLACE FUNCTION autowriter.flow_signals(_part text)", 1)[1].split("\n$$;", 1)[0]

    def chunks(text):
        return {c.split(":", 1)[0]: c for c in body(text).split("\n    BEGIN  -- ")[1:]}
    old, new = chunks(SNAPSHOT_SQL), chunks(SQL)
    assert list(old) == list(new)
    assert {k for k in old if old[k] != new[k]} == {"embed", "links", "knowledge", "intake"}
    assert old["borrow"] == new["borrow"]


def test_the_function_itself_gives_borrow_three_keys_and_drops_the_withheld_first():
    chunk = _sections("desk")["borrow"]
    given = chunk.split("SELECT jsonb_build_object(", 1)[1].split("INTO v", 1)[0]
    assert re.findall(r"'(\w+)', ", given) == ["recent_ok", "bad_streak", "none_streak"]
    assert "coalesce(b.meta->'lessons'->>'st', 'withheld') <> 'withheld'" in chunk.split("f AS (", 1)[0], "第一步就去掉"
    assert "borrow_lessons" not in _sections("desk")["tools"]


# ── 4. 什么时候读库 ─────────────────────────────────────────────────────────────────────────────────────

def test_each_part_is_kept_for_its_own_time(flow):
    _get(flow)
    assert sorted(flow.db.calls) == ["desk", "tv"]
    flow.now["t"] += 169
    _get(flow)
    _settled()
    assert sorted(flow.db.calls) == ["desk", "tv"], "170 秒之内不再读"
    flow.now["t"] += 2
    _get(flow)
    _settled()
    assert sorted(flow.db.calls) == ["desk", "desk", "tv"], "写作台那部分 170 秒换一次, TV 那部分 900 秒"
    flow.now["t"] += 730
    _get(flow)
    _settled()
    assert flow.db.calls.count("tv") == 2


def test_a_panel_that_asks_every_three_minutes_gets_a_new_desk_reading_every_time(flow):
    """面板 180 秒问一次, 而一份数从读完那一刻起算。存得和问的一样久, 就隔一次才换新, 拿到手的数隔一次就旧 6 分钟。"""
    _get(flow)
    for n in range(2, 6):
        flow.now["t"] += 180 - 1                            # 上一趟读了 1 秒才完
        _get(flow)
        _settled()
        assert flow.db.calls.count("desk") == n


def test_an_old_reading_comes_back_at_once_with_its_own_time_while_a_new_one_is_read(flow, monkeypatch):
    stamps = iter([1_700_000_000.0] * 2 + [1_700_000_900.0] * 9)
    monkeypatch.setattr(flowinfo, "time", SimpleNamespace(time=lambda: next(stamps), strftime=time.strftime, gmtime=time.gmtime))
    old = _get(flow).json()
    flow.now["t"] += 1000
    flow.db.out["desk"] = _filled(flowinfo.SHAPE["desk"], 9)
    flow.db.hold = {"desk": threading.Event(), "tv": threading.Event()}
    for _ in range(3):
        got = _get(flow).json()                             # 库还卡着, 回的是旧的
        assert got["desk"] == old["desk"] and got["desk"]["at"] == "2023-11-14T22:13:20Z"
    for gate in flow.db.hold.values():
        gate.set()
    _settled()
    assert sorted(flow.db.calls) == ["desk", "desk", "tv", "tv"], "三个请求只起了一趟"
    new = _get(flow).json()["desk"]
    assert new["embed"]["n"] == 9 and new["at"] == "2023-11-14T22:28:20Z"


def test_the_first_time_both_parts_are_read_side_by_side(flow):
    together = threading.Barrier(2, timeout=5)
    flow.db.hold = {p: SimpleNamespace(wait=lambda _s: together.wait() is not None, set=lambda: None) for p in ("desk", "tv")}
    r = _get(flow)                                          # 一个等一个地读, 这里两边都等不齐
    assert r.status_code == 200 and r.json()["errors"] == {}


def test_a_slow_part_is_null_after_the_wait_and_is_there_next_time(flow, monkeypatch):
    monkeypatch.setattr(flowinfo, "_clock", time.monotonic)
    monkeypatch.setattr(flowinfo, "FIRST_WAIT", 0.4)
    flow.db.hold = {"tv": threading.Event()}
    t0 = time.monotonic()
    r = _get(flow)
    assert 0.3 < time.monotonic() - t0 < 3
    assert r.status_code == 200 and r.json()["tv"] is None and r.json()["errors"] == {"tv": "timeout"} and r.json()["desk"]
    flow.db.hold["tv"].set()
    _settled()
    assert _get(flow).json()["tv"]["features"]["notes_30d"] == 3 and flow.db.calls.count("tv") == 1, "没人等的那一趟没白跑"


def test_the_wait_is_ten_seconds_in_all_even_when_queued(flow, monkeypatch):
    assert flowinfo.FIRST_WAIT == 10.0
    monkeypatch.setattr(flowinfo, "_clock", time.monotonic)
    monkeypatch.setattr(flowinfo, "FIRST_WAIT", 0.4)
    flow.db.hold = {"desk": threading.Event(), "tv": threading.Event()}

    async def main():
        full = anyio.CapacityLimiter(1)
        monkeypatch.setattr(A, "_FLOW_LIMITER", full)
        await full.acquire_on_behalf_of("占着的那个")
        t0 = time.monotonic()
        r = await A.ops_flow(SimpleNamespace(headers={"authorization": OPS["Authorization"]}))
        return r.status_code, time.monotonic() - t0
    status, took = anyio.run(main)
    assert status == 503 and took < 3, "两部分加上排队, 合计就等这么久"


def test_a_waiting_thread_gives_up_after_the_same_ten_seconds(flow, monkeypatch):
    """请求走了, 等的那个线程不能接着一部分一部分地各等一遍, 不然两个额度会被走掉的请求占住。"""
    monkeypatch.setattr(flowinfo, "_clock", time.monotonic)
    monkeypatch.setattr(flowinfo, "FIRST_WAIT", 0.4)
    flow.db.hold = {"desk": threading.Event(), "tv": threading.Event()}
    flowinfo.refresh(A._view_client)
    t0 = time.monotonic()
    flowinfo.wait()
    assert 0.3 < time.monotonic() - t0 < 0.7, "两部分合计 0.4 秒, 不是各 0.4 秒"


def test_a_failure_is_not_retried_for_thirty_seconds(flow):
    flow.db.out["tv"] = RuntimeError("x")
    assert _get(flow).json()["errors"] == {"tv": "unavailable"}
    flow.now["t"] += 29
    assert _get(flow).json()["errors"] == {"tv": "unavailable"}
    assert flow.db.calls.count("tv") == 1
    flow.db.out["tv"] = _filled(flowinfo.SHAPE["tv"])
    flow.now["t"] += 2
    r = _get(flow).json()
    assert r["errors"] == {} and r["tv"]["features"]["last_at"] == 3 and flow.db.calls.count("tv") == 2


def test_a_failed_refresh_keeps_the_old_reading(flow):
    old = _get(flow).json()["desk"]
    flow.db.out["desk"] = RuntimeError("x")
    flow.now["t"] += 200
    _get(flow)
    _settled()
    r = _get(flow).json()
    assert r["desk"] == old and r["errors"] == {}, "旧的带着自己的时刻, 新不新由面板算"


@pytest.mark.parametrize("exc, word", [(_Missing(), "not_ready"), (_TooSlow("x"), "timeout"), (TimeoutError(), "timeout"),
                                       (type("ReadTimeout", (Exception,), {})("x"), "timeout"), (RuntimeError("connection refused"), "unavailable")])
def test_one_part_failing_is_still_a_200_with_one_word(flow, exc, word):
    flow.db.out["tv"] = exc
    r = _get(flow)
    assert r.status_code == 200 and r.json()["tv"] is None and r.json()["errors"] == {"tv": word} and r.json()["desk"]["at"]


def test_an_answer_of_another_shape_counts_as_unread(flow):
    for got in ([], "x", None, {}, {"unknown": 1}):
        flowinfo.reset()
        flow.db.out["desk"] = got
        assert _get(flow).json()["errors"] == {"desk": "unavailable"}, repr(got)


def test_both_parts_failing_is_a_503(flow):
    flow.db.out = {"desk": RuntimeError("x"), "tv": _TooSlow("x")}
    r = _get(flow)
    assert r.status_code == 503 and r.json() == {"error": "unavailable", "message": "现在读不到，等一会儿再看"}


def test_the_function_not_being_there_yet_is_a_503_not_ready(flow):
    flow.db.out = {"desk": _Missing(), "tv": _Missing()}
    r = _get(flow)
    assert r.status_code == 503 and r.json() == {"error": "not_ready", "message": "这部分数还没接上"}
    assert "flow_signals" not in r.text


def test_failures_say_nothing_of_the_exception(flow, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    flow.db.out["desk"] = RuntimeError(f"Failing row contains ({NAME}, {CODE}) key={SECRET}")
    r = _get(flow)
    flowinfo.reset()

    def boom():
        raise RuntimeError("no client " + SECRET)
    monkeypatch.setattr(A, "_view_client", boom)
    r2 = _get(flow)
    assert r2.status_code == 503
    for mark in (NAME, CODE, SECRET, TOKEN, "Failing row", "no client"):
        assert mark not in r.text and mark not in r2.text and mark not in caplog.text
    assert "ops flow: desk failed unavailable (RuntimeError)" in caplog.text


# ── 5. 线程额度 ─────────────────────────────────────────────────────────────────────────────────────────

def test_it_waits_in_its_own_slots_not_in_those_of_the_other_ops_routes(flow):
    assert A._FLOW_LIMITER is not A._OPS_LIMITER and A._FLOW_LIMITER.total_tokens == 2
    seen = []

    def until_someone_waits(_s):
        for _ in range(300):
            if A._FLOW_LIMITER.borrowed_tokens or A._OPS_LIMITER.borrowed_tokens:
                seen.append((A._FLOW_LIMITER.borrowed_tokens, A._OPS_LIMITER.borrowed_tokens))
                break
            time.sleep(0.01)
        return True
    flow.db.hold = {"desk": SimpleNamespace(wait=until_someone_waits, set=lambda: None)}
    assert _get(flow).status_code == 200
    assert seen == [(1, 0)]


# ── 6. 写手插件来没来过 ─────────────────────────────────────────────────────────────────────────────────

def _seen(flow):
    return _get(flow).json()["proc"]["last_plugin_at"]


def test_the_plugin_fetching_the_protocol_over_rest_is_noted(flow):
    r = flow.tc.post("/tool/get_protocol", headers={**H, "User-Agent": "node"}, json={})
    assert r.status_code == 200 and r.json()["result"]["protocol"]
    at = _seen(flow)
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", at) and at >= flowinfo.proc("x")["started_at"]


@pytest.mark.parametrize("tool, headers", [
    ("get_protocol", {"User-Agent": "curl/8.5.0"}), ("get_protocol", {"User-Agent": "python-httpx/0.27"}), ("get_protocol", {"User-Agent": "claude-code/9.9.9"}),
    ("get_protocol", {"User-Agent": "node", "Origin": "https://example.invalid"}), ("list_banks", {"User-Agent": "node"})])
def test_scripts_the_owner_and_other_tools_are_not_the_plugin(flow, tool, headers):
    flow.tc.post(f"/tool/{tool}", headers={**H, **headers}, json={})
    assert _seen(flow) is None


def test_a_fetch_that_failed_is_not_noted(flow, monkeypatch):
    monkeypatch.setattr(A, "_call_tool", lambda name, args: (_ for _ in ()).throw(RuntimeError("x")))
    assert flow.tc.post("/tool/get_protocol", headers={**H, "User-Agent": "node"}, json={}).status_code == 500
    assert flow.tc.post("/tool/get_protocol", headers={"X-Deskcore-Key": "k-wrong-key-000", "User-Agent": "node"}, json={}).status_code == 401
    assert _seen(flow) is None


@pytest.mark.parametrize("ua, noted", [("node", True), ("WorkBuddy/1.2", True), ("claude-code/9.9.9", False)])
def test_the_same_over_mcp(flow, mcp, ua, noted):           # noqa: F811
    client, _ = mcp
    out = _post(client, _call("get_protocol", {}), **{"User-Agent": ua})
    assert out["result"]["isError"] is False
    assert (_seen(flow) is not None) is noted


def test_workbuddy_calling_itself_deskcore_still_counts(flow, mcp):     # noqa: F811
    client, _ = mcp
    hello = {**INIT, "params": {**INIT["params"], "clientInfo": {"name": "deskcore", "version": "1"}}}
    ua = {"User-Agent": "Mozilla/5.0 Electron/30", "Origin": "https://example.invalid"}
    _post(client, hello, **ua)
    _post(client, _call("get_protocol", {}), **ua)
    assert _seen(flow) is not None
