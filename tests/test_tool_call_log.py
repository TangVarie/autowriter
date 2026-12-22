"""每次工具调用留一行只有数的记录(2026-11-11, deskcore/calllog.py, docs/deskcore.md §3.8)。

走真的 REST(POST /tool/{name})和真的 MCP(_register_mcp / _wrap)那两条路, 工具也是真的。钉住:
  1. 一次调用落一行 ``batch_metrics``(``meta.mode = 'tool_call'``, ``batch_id`` 空), 数是对的: 查重的过 / 拒 / 定的信号,
     评论那一组几条、每样检查打回几条、过了几条、那一格几行、帖子怎么对上的;
  2. 这一行里一个字的稿子、评论、帖子、规则、回包都没有(请求和回包里现编的标记串哪儿都找不到, 整行没有一个汉字);
  3. 被拒的、真故障的调用也留一行(结局 + 异常类型), 回包和不留痕时一模一样;
  4. 写不进库不改回包, 只记一行限频的日志; 队列有上限, 满了就丢、不等;
  5. 开关关掉、get_protocol、认不出调用者的都不记;
  6. 读这张表的地方(历史页的 db.list_batch_metrics)看不到这些行。
全部是合成项目、合成品牌、现编的文字和测试里现编的钥匙。
"""
from __future__ import annotations

import json
import logging
import re
import threading

import anyio
import pytest

fastapi_testclient = pytest.importorskip("fastapi.testclient")
pytest.importorskip("mcp")

from mcp import types                                     # noqa: E402

import db                                                 # noqa: E402
import deskcore.app as A                                  # noqa: E402
from deskcore import calllog, core, store, tools          # noqa: E402
from deskcore.identity import Caller                      # noqa: E402
from tests.fakes import FakeClient, mask_draft_ids        # noqa: E402
from tests.test_comment_set_score import (                # noqa: E402
    BRAND, BRANDED, COL, PLAIN, _client as _comment_client, _judge, _view)
from tests.test_deskcore_judge_tools import wired         # noqa: E402,F401 — fixture
from tests.test_deskcore_score_and_comments import LINK, ME, NOTE  # noqa: E402
from tests.test_deskcore_commit_judge import PROJ         # noqa: E402

FAKE_KEY = "k-calllog-0123456789abcdefFAKE"               # 测试里现编的, 不是任何真钥匙
KEYS = json.dumps({FAKE_KEY: {"user_id": ME, "name": "示例写手甲"}}, ensure_ascii=False)
H = {"X-Deskcore-Key": FAKE_KEY}
PID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
CJK = re.compile(r"[㐀-鿿]")

# 现编的标记串: 请求里的(标题、正文、评论)和回包里的(判定服务给的修改建议), 都不许出现在落库的那一行里
REQ_MARK, REPLY_MARK, ASCII_MARK = "请求标记甲XQ7", "回包标记乙ZK9", "MARKER reply text with spaces"


@pytest.fixture()
def log(monkeypatch):
    """打开留痕(用例里默认关着, 见 conftest), 每条用例一个新的队列; 钥匙是现编的。"""
    monkeypatch.setenv(calllog.ENV_SWITCH, "1")
    monkeypatch.setenv("DESKCORE_KEYS", KEYS)
    calllog.reset()
    yield
    calllog.flush(5)
    calllog.reset()


def _rest():
    return fastapi_testclient.TestClient(A.app, raise_server_exceptions=False)


def _mcp_call(name: str, args: dict, *, user=ME, mcp=None):
    """走真的 _register_mcp / _wrap, 以 ``user`` 的身份经 MCP 的 tools/call 调一次, 回 CallToolResult。"""
    mcp = mcp or A._register_mcp()
    out: dict = {}

    async def run():
        token = A._caller.set(Caller(user))
        try:
            handler = mcp._mcp_server.request_handlers[types.CallToolRequest]
            req = types.CallToolRequest(method="tools/call", params=types.CallToolRequestParams(name=name, arguments=args))
            out["result"] = (await handler(req)).root
        finally:
            A._caller.reset(token)
    anyio.run(run)
    return out["result"]


def _rows(c) -> list[dict]:
    assert calllog.flush(5), "后台没在 5 秒内写完"
    return [r for r in c.rows.get("batch_metrics", []) if (r.get("meta") or {}).get("mode") == "tool_call"]


def _no_text(row: dict, *marks: str) -> str:
    """落库的那一行里没有任何现编的标记串, 也没有一个汉字。回那一行的 JSON 给调用方接着断言。"""
    blob = json.dumps(row, ensure_ascii=False)
    for mark in marks:
        assert mark and mark not in blob, f"落库的那一行里出现了文字: {mark!r}"
    assert not CJK.search(blob), "落库的那一行里有汉字"
    return blob


def _drafts_client() -> FakeClient:
    return FakeClient(rows={"projects": [{"id": PID, "name": "测试项目", "brand": "测试品", "owner_id": ME,
                                          "calibration_notes": "", "tactics": "[]", "custom_roles": []}],
                            "angle_ledger": [], "draft_fingerprints": []})


BODY_A = f"今天下班路上想到一件事, {REQ_MARK}的正文写的是一个完全虚构的故事, 讲的是等一封不会来的邮件。" * 3
BODY_B = "完全不一样的另一段文字, 说的是周末去爬山, 路上遇到一只很凶的鹅, 追了我半里地才停下来。" * 3
DRAFTS = [{"title": f"{REQ_MARK}标题一", "body": BODY_A}, {"title": "换了标题的第二篇", "body": BODY_A},
          {"title": "第三篇讲爬山", "body": BODY_B}]


# ── 1. 查重: REST 和 MCP 各一次, 数一样 ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("channel", ["rest", "mcp"])
def test_check_drafts_leaves_one_counts_only_row(log, monkeypatch, channel):
    c = _drafts_client()
    monkeypatch.setattr(core, "sb", lambda: c)
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)
    args = {"project_id": PID, "drafts": DRAFTS}
    if channel == "rest":
        r = _rest().post("/tool/check_drafts", headers=H, json=args)
        assert r.status_code == 200, r.text
        result = r.json()["result"]
    else:
        res = _mcp_call("check_drafts", args)
        assert res.isError is False
        result = json.loads(res.content[0].text)
    assert result["summary"]["reject"] == 1 and result["results"][1]["decided_by"] == ["opening"]
    assert REQ_MARK in json.dumps(result, ensure_ascii=False), "回包里本来就有稿子的标题(用例的前提)"

    (row,) = _rows(c)
    assert row["batch_id"] is None and row["project_id"] == PID and row["user_id"] == ME
    assert row["counters"] == {} and row["injection"] == {}
    meta = row["meta"]
    assert meta["mode"] == "tool_call" and meta["v"] == calllog.VERSION
    assert (meta["tool"], meta["channel"], meta["outcome"], meta["items"]) == ("check_drafts", channel, "ok", 3)
    assert isinstance(meta["elapsed_ms"], int) and meta["elapsed_ms"] >= 0 and row["phase_ms"] == {"total": meta["elapsed_ms"]}
    assert meta["reply_chars"] == len(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    assert meta["check"] == {"total": 3, "pass": 2, "warn": 0, "reject": 1, "decided_by": {"reject": {"opening": 1}},
                             "semantic_degraded": True}
    assert "error_class" not in meta and "project8" not in meta
    _no_text(row, REQ_MARK, "标题", "测试项目", "测试品", FAKE_KEY)


def test_a_reference_leaves_only_numbers(log, monkeypatch):
    """2026-11-26 (§3.39): 带了参考原文的查重, 那一行多一块只有数的 reference(几段、算了几篇、几篇到线、最像的落在第几成);
    参考原文、第几段都不进来。不带参考原文的那一行没有这一块(上面那条用例的 meta.check 是整个比的)。"""
    from tests.test_check_drafts_reference import COPY, IMIT, REF, REF_MARK
    c = _drafts_client()
    monkeypatch.setattr(core, "sb", lambda: c)
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)
    r = _rest().post("/tool/check_drafts", headers=H, json={
        "project_id": PID, "drafts": [{"title": "带爸妈出国没网", "body": COPY}, {"title": "东京那段路", "body": IMIT}],
        "reference_text": [REF]})
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    overlap = result["results"][0]["reference_overlap"]
    assert result["results"][0]["decided_by"] == ["reference"] and overlap >= 0.6

    (row,) = _rows(c)
    assert row["meta"]["check"] == {"total": 2, "pass": 1, "warn": 1, "reject": 0,
                                    "decided_by": {"warn": {"reference": 1}}, "semantic_degraded": True,
                                    "reference": {"refs": 1, "checked": 2, "flagged": 1, "max_decile": int(overlap * 10)}}
    assert row["meta"]["items"] == 2, "条数还是稿子的篇数"
    _no_text(row, REF_MARK, "带爸妈出国", "四十分钟")


def test_an_over_limit_reference_leaves_numbers_and_skipped(log, monkeypatch):
    """复审: 超了上限的参考原文不拦查重, 这一行照常记判定, reference 那一块多一个 skipped, 还是只有数。"""
    from tests.test_check_drafts_reference import COPY, IMIT, REF, REF_MARK
    c = _drafts_client()
    monkeypatch.setattr(core, "sb", lambda: c)
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)
    r = _rest().post("/tool/check_drafts", headers=H, json={
        "project_id": PID, "drafts": [{"title": "带爸妈出国没网", "body": COPY}, {"title": "东京那段路", "body": IMIT}],
        "reference_text": [REF] * 4})
    assert r.status_code == 200, r.text
    (row,) = _rows(c)
    assert row["meta"]["outcome"] == "ok"
    assert row["meta"]["check"]["reference"] == {"refs": 4, "checked": 0, "flagged": 0, "skipped": True}
    assert (row["meta"]["check"]["pass"], row["meta"]["check"]["warn"]) == (2, 0), "判定是查重自己的"
    _no_text(row, REF_MARK, "带爸妈出国", "四十分钟")


# ── 2. 评论: comments_for(MCP) + score_comments(REST), 每样检查的条数 ────────────────────────────

def _comment_texts() -> list[str]:
    texts = list(BRANDED + PLAIN)                         # 12 条提品牌 + 8 条不提, 上限 50% → 超出 2 条
    texts[13] = f"同问价格。{REQ_MARK}"                   # 一个句号
    texts[14] = f"帖子里说的书单在哪{REQ_MARK}"           # 提了帖子
    return texts


def test_comment_tools_leave_rows_with_per_check_counts_and_no_text(log, monkeypatch, wired):
    _calls, reply = wired
    c = _comment_client()
    monkeypatch.setattr(core, "sb", lambda: c)
    texts = _comment_texts()
    views = [_view("旁观推荐" if BRAND in t else "提问") for t in texts]
    views[0]["plan"] = [{"qid": "detail_level", "instruction": f"{REPLY_MARK}: 补一个具体的情境"}]
    views[1]["hints"] = [{"qid": "register", "instruction": ASCII_MARK}]
    reply["fn"] = _judge(views, plan=[{"instruction": f"整组的建议{REPLY_MARK}"}])

    res = _mcp_call("comments_for", {"link": LINK, "skill_version": tools.protocol_text()[1]})
    assert res.isError is False and json.loads(res.content[0].text)["resolved"] is True
    earlier = [f"前面判过的第一条{REQ_MARK}", "前面判过的第二条"]
    r = _rest().post("/tool/score_comments", headers=H, json={
        "link": LINK, "comments": [{"text": t} for t in texts], "earlier_comments": earlier})
    assert r.status_code == 200, r.text
    out = r.json()["result"]
    assert out["judge_status"] == "ok" and out["passed"] is False and out["delivery_column"]["lines"] == 20
    assert REPLY_MARK in r.text and ASCII_MARK in r.text and REQ_MARK in r.text, "回包里本来就有这些字(用例的前提)"

    first, second = _rows(c)
    assert (first["meta"]["tool"], first["meta"]["channel"]) == ("comments_for", "mcp")
    assert first["project_id"] == second["project_id"] == PROJ
    assert first["meta"]["skill"] == "up_to_date", "入口工具这次报上来的 skill 版本只记这一个词"
    block = first["meta"]["comments"]
    assert block == {"resolved": True, "source": "tv", "post8": block["post8"], "existing": 2, "comment_rules": 1,
                     "hard_rules": 1, "has_set": True}
    assert re.fullmatch(r"[0-9a-f]{8}", block["post8"])

    meta = second["meta"]
    assert (meta["tool"], meta["channel"], meta["outcome"], meta["items"]) == ("score_comments", "rest", "ok", 20)
    assert meta["reply_chars"] == len(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
    got = meta["comments"]
    assert got["post8"] == block["post8"], "同一篇帖子两次调用是同一个 8 位代号(数「一篇帖子判了几次」用)"
    checks = got.pop("checks")
    assert got == {"resolved": True, "source": "tv", "post8": block["post8"], "n": 20, "earlier": 2, "no_slot": 20,
                   "existing": 2, "judge_status": "ok", "passed": False,
                   "passed_n": out["summary"]["passed"], "needs_review": 0, "delivery_lines": 20}
    rows = out["comments"]
    assert checks == {
        "fix": 1, "style_fix": sum(1 for x in rows if x.get("style_fix")),
        "thread_fix": len(out["thread_fix"]), "thread_hints": len(out.get("thread_hints") or []),
        "style": {"period": 1, "post_ref": 1},            # 写法底线: 一条句号、一条提了帖子
        # 提品牌 12 条、上限 10 条 → 超出 2 条; 那两条带标记串的和 earlier_comments 里的第一条说法重复 → 2 条
        "brand_over": 2, "repeats": 2, "endings_over": 0, "short_by": 0, "neutral_by": 0}
    assert checks["style_fix"] == 4, "两条写法底线(也是重复的那两条) + 两条提品牌超出"
    for row in (first, second):
        _no_text(row, REQ_MARK, REPLY_MARK, ASCII_MARK, "MARKER", BRAND, COL, NOTE["title"], NOTE["note_id"],
                 "xiaohongshu", FAKE_KEY, *texts, *earlier)


def test_the_w62_block_is_only_ints_and_ascii_words_and_the_row_version_stays_one(log, monkeypatch, wired):
    """W-62 ②③(docs/deskcore.md §3.44): core 记的 w62 那一块原样(过 _clean)进 meta.w62 —— 组名、读者数那一句的结局、
    几个整数; 评论那一块(上面那条用例钉死的形状)一个键不多。这一行的形状版本还是 1(TV 的用上率读数认 v=1)。"""
    from datetime import datetime, timezone

    from deskcore import readernums
    from tests.test_reader_numbers import MARK, OURS_MARK, _seed
    _calls, reply = wired
    monkeypatch.delenv(core.W62_HOLDOUT_ENV, raising=False)
    monkeypatch.delenv(readernums.ENV, raising=False)
    monkeypatch.setattr(core, "_utcnow", lambda: datetime(2026, 12, 7, 2, tzinfo=timezone.utc))   # 北京单号那天
    c = _comment_client()
    _seed(c)
    monkeypatch.setattr(core, "sb", lambda: c)
    texts = _comment_texts()
    reply["fn"] = _judge([_view("提问") for _ in texts])
    replies = [json.loads(_mcp_call("comments_for", {"link": LINK}).content[0].text) for _ in range(2)]
    assert "另外几个数" not in replies[0]["next_step"] and "另外几个数" in replies[1]["next_step"], "冷 → 给"
    r = _rest().post("/tool/score_comments", headers=H, json={"link": LINK, "comments": [{"text": t} for t in texts]})
    assert r.status_code == 200, r.text

    rows = _rows(c)
    assert [row["meta"]["tool"] for row in rows] == ["comments_for", "comments_for", "score_comments"]
    word = re.compile(r"[A-Za-z0-9_]{1,32}")
    for row in rows:
        w62 = row["meta"]["w62"]
        assert w62 and all(word.fullmatch(k) and (type(v) is int or (isinstance(v, str) and word.fullmatch(v)))
                           for k, v in w62.items()), w62
        assert row["meta"]["v"] == calllog.VERSION == 1
        assert "w62" not in row["meta"]["comments"], "评论那一块的形状不变"
        _no_text(row, MARK, OURS_MARK, "READERMARK", REQ_MARK, *texts)
    assert [row["meta"]["w62"]["rs"] for row in rows[:2]] == ["cold", "given"]
    assert rows[1]["meta"]["w62"]["r_n"] == 120 and rows[0]["meta"]["w62"] == {"g": "give", "rs": "cold", "v": 1}
    assert rows[2]["meta"]["w62"] == {"g": "give", "v": 1, **readernums.counts(texts)}


def test_an_unresolved_post_is_recorded_as_such(log, monkeypatch):
    c = _comment_client()
    c._tv.rows["notes"] = []
    monkeypatch.setattr(core, "sb", lambda: c)
    r = _rest().post("/tool/comments_for", headers=H, json={"link": LINK})
    assert r.status_code == 200 and r.json()["result"]["resolved"] is False
    (row,) = _rows(c)
    assert row["project_id"] is None, "帖子没对上项目: 那一列空着"
    assert row["meta"]["comments"] == {"resolved": False, "need": 2} and row["meta"]["skill"] == "unknown"
    _no_text(row, "xiaohongshu")


BOGUS = "deadbeef-dead-beef-dead-beefdeadbeef"             # 不是哪个项目的 id(抄错的、别人的)


@pytest.mark.parametrize("tool, extra", [("comments_for", {}), ("score_comments", {"comments": [{"text": "这个怎么买"}]})])
def test_an_unresolved_post_never_puts_the_callers_project_id_in_the_column(log, monkeypatch, wired, tool, extra):
    """2026-11-12 复审 TC-1: 帖子没对上时回的是一个普通的 200(resolved=false), 带来的 project_id 没过归属校验。原来照填进
    项目那一列: 抄错的 id 撞外键、整行写不进去(正是要数的那种调用), 别人的 id 则把这次调用记到了调用方打不开的项目下。"""
    c = _comment_client()
    c._tv.rows["notes"] = []
    monkeypatch.setattr(core, "sb", lambda: c)
    r = _rest().post(f"/tool/{tool}", headers=H, json={"link": LINK, "project_id": BOGUS, **extra})
    assert r.status_code == 200 and r.json()["result"]["resolved"] is False
    (row,) = _rows(c)
    assert row["project_id"] is None and row["meta"]["project8"] == BOGUS[:8]
    assert row["meta"]["outcome"] == "ok" and row["meta"]["comments"]["resolved"] is False


def test_a_post_lookup_that_never_ran_is_not_recorded_as_resolved(log, monkeypatch, wired):
    """评论线程占满(查帖子超时同一个形状): 帖子根本没查, 回包里没有 project_id、也没有 resolved。原来记成
    resolved=true、项目那一列填调用方带来的 id。"""
    c = _comment_client()
    monkeypatch.setattr(core, "sb", lambda: c)
    monkeypatch.setattr(core, "_bounded_submit", lambda *a, **k: None)
    r = _rest().post("/tool/score_comments", headers=H,
                     json={"link": LINK, "project_id": BOGUS, "comments": [{"text": "这个怎么买"}]})
    assert r.status_code == 200 and r.json()["result"]["judge_status"] == "timeout"
    (row,) = _rows(c)
    assert row["project_id"] is None and row["meta"]["project8"] == BOGUS[:8]
    block = row["meta"]["comments"]
    assert "resolved" not in block and "post8" not in block and block["judge_status"] == "timeout" and block["n"] == 1


def test_the_rounds_per_post_query_only_divides_calls_that_carry_a_post():
    """2026-11-12 复审 TC-2: 帖子没对上 / 没查成的 score_comments 也是 outcome = ok, 却没有 post8: 原来算进分子、不进分母,
    「一篇帖子判几轮」读高了。docs §3.8 那条查询的分子只数带 post8 的, 没带的另列一栏。"""
    from pathlib import Path
    doc = (Path(__file__).resolve().parent.parent / "docs" / "deskcore.md").read_text(encoding="utf-8")
    query = doc[doc.index("-- 评论(W-51)"):]
    query = query[:query.index(";")]
    assert "filter (where meta->>'outcome' = 'ok' and meta->'comments' ? 'post8')::numeric" in query
    assert "as no_post" in query
    assert "count(*) filter (where meta->>'outcome' = 'ok')::numeric" not in query


# ── 3. 被拒的、真故障的调用也留一行, 回包不变 ────────────────────────────────────────────────────

def test_a_refused_call_is_recorded_and_still_a_400(log, monkeypatch, wired):
    c = _comment_client()
    monkeypatch.setattr(core, "sb", lambda: c)
    body = {"link": LINK, "project_id": PROJ,
            "comments": [{"slot": "q1", "text": f"第一条{REQ_MARK}"}, {"slot": "q1", "text": "第二条"}]}
    r = _rest().post("/tool/score_comments", headers=H, json=body)
    assert r.status_code == 400 and "q1 重复了" in r.json()["detail"]
    (row,) = _rows(c)
    meta = row["meta"]
    assert (meta["outcome"], meta["error_class"], meta["items"]) == ("refused", "deskcore.tools.InvalidInput", 2)
    assert row["project_id"] is None and meta["project8"] == PROJ[:8], "没成的调用不填项目那一列, 只留前 8 位"
    assert "comments" not in meta and "reply_chars" not in meta
    _no_text(row, REQ_MARK, "重复")


@pytest.mark.parametrize("channel", ["rest", "mcp"])
def test_a_real_failure_is_recorded_without_its_message(log, monkeypatch, channel):
    c = _drafts_client()
    monkeypatch.setattr(core, "sb", lambda: c)

    def boom(project_id: str, drafts: list[dict], _user_id=None):
        raise RuntimeError(f"撞车: {drafts[0]['title']} {ASCII_MARK}")
    monkeypatch.setattr(tools, "TOOLS", {"check_drafts": (boom, True)})
    args = {"project_id": PID, "drafts": DRAFTS}
    if channel == "rest":
        r = _rest().post("/tool/check_drafts", headers=H, json=args)
        assert r.status_code == 500 and re.fullmatch(r"RuntimeError \(ref [0-9a-f]{8}\)", r.json()["detail"])
    else:
        res = _mcp_call("check_drafts", args)
        assert res.isError is True and re.search(r"RuntimeError \(ref [0-9a-f]{8}\)$", res.content[0].text)
    (row,) = _rows(c)
    meta = row["meta"]
    assert (meta["channel"], meta["outcome"], meta["error_class"], meta["items"]) == (channel, "failed", "RuntimeError", 3)
    assert row["project_id"] is None and meta["project8"] == PID[:8] and "check" not in meta
    _no_text(row, REQ_MARK, ASCII_MARK, "MARKER", "撞车")


def test_an_error_shaped_result_is_not_recorded_as_ok(log, monkeypatch):
    c = _drafts_client()
    monkeypatch.setattr(core, "sb", lambda: c)
    monkeypatch.setattr(tools, "TOOLS", {"my_rules": (lambda project_id, _user_id=None: {
        "error": f"RuntimeError: {ASCII_MARK}", "hint": "写稿可以继续"}, True)})
    assert _rest().post("/tool/my_rules", headers=H, json={"project_id": PID}).status_code == 200
    (row,) = _rows(c)
    assert row["meta"]["outcome"] == "error_result" and row["project_id"] is None and row["meta"]["project8"] == PID[:8]
    _no_text(row, ASCII_MARK, "MARKER")


# ── 4. 写不进库不改回包; 队列有上限 ──────────────────────────────────────────────────────────────

def test_a_store_failure_does_not_change_the_reply(log, monkeypatch, caplog):
    def call(c):
        monkeypatch.setattr(core, "sb", lambda: c)
        monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)
        r = _rest().post("/tool/check_drafts", headers=H, json={"project_id": PID, "drafts": DRAFTS})
        m = _mcp_call("check_drafts", {"project_id": PID, "drafts": DRAFTS})
        assert calllog.flush(5)
        return r.status_code, r.json(), m.isError, m.content[0].text

    monkeypatch.setenv(calllog.ENV_SWITCH, "0")
    baseline = call(_drafts_client())                     # 不留痕时的回包
    assert baseline[0] == 200 and calllog.stats()["written"] == 0

    monkeypatch.setenv(calllog.ENV_SWITCH, "1")
    broken = _drafts_client()
    real_table = broken.table

    def table(name):
        if name == "batch_metrics":
            raise RuntimeError(f"Failing row contains ({ASCII_MARK})")
        return real_table(name)
    broken.table = table
    with caplog.at_level(logging.INFO):
        assert mask_draft_ids(call(broken)) == mask_draft_ids(baseline), "留痕写不进库, 回包一个字都不变"
    assert calllog.stats() == {"written": 0, "dropped": 0, "failed": 2, "pending": 0, "queue_max": calllog.QUEUE_MAX}
    assert not broken.rows.get("batch_metrics")
    mine = [x for x in caplog.records if x.name == "deskcore.calllog"]
    assert len(mine) == 1 and mine[0].levelno == logging.WARNING, "两次都没写进去, 只记一行(限频)"
    assert "RuntimeError" in mine[0].getMessage()
    assert ASCII_MARK not in caplog.text and "Failing row" not in caplog.text, "驱动的报错原文不进日志"


def test_the_queue_is_bounded_and_a_full_queue_drops_instead_of_waiting(log, monkeypatch):
    calllog.reset(maxsize=3)
    gate, entered, written = threading.Event(), threading.Event(), []

    def slow_store(row):
        entered.set()
        assert gate.wait(10)
        written.append(row)
    monkeypatch.setattr(calllog, "_store", slow_store)
    monkeypatch.setattr(tools, "TOOLS", {"my_rules": (lambda project_id, _user_id=None: {"rules": []}, True)})
    client = _rest()
    try:
        replies = []
        for k in range(12):                               # 后台卡在第一行上: 这 12 次调用照样马上回
            replies.append(client.post("/tool/my_rules", headers=H, json={"project_id": PID}))
            if k == 0:
                assert entered.wait(5)
        assert all(r.status_code == 200 and r.json() == {"result": {"rules": []}} for r in replies)
        stats = calllog.stats()
        assert stats["pending"] == 3 == stats["queue_max"], "队列里最多等 3 项"
        assert stats["dropped"] == 12 - 1 - 3, "第一行在后台手里, 3 项在队列里, 其余 8 项丢掉"
        assert calllog.flush(0.05) is False, "写不完就不等了"
    finally:
        gate.set()
    assert calllog.flush(5)
    assert len(written) == 4 and calllog.stats()["written"] == 4 and calllog.stats()["dropped"] == 8


def test_shutdown_waits_briefly_for_the_rows_still_queued(log, monkeypatch):
    """进程退出(app 的 lifespan 收尾)时尽力把队列里剩下的写完: 这一行还在后台手里, 收尾等它写完再走。"""
    import time
    written = []

    def slow_store(row):
        time.sleep(0.3)
        written.append(row)
    monkeypatch.setattr(calllog, "_store", slow_store)
    monkeypatch.setattr(A, "_mcp", None)

    async def lifespan():
        async with A._lifespan(A.app):
            assert calllog.submit(tool="my_rules", channel="rest", user_id=ME, args={}, sink={}, elapsed_ms=3,
                                  result={"rules": []}) is True
            assert written == []
    anyio.run(lifespan)
    assert len(written) == 1 and written[0]["meta"]["tool"] == "my_rules"


# ── 5. 不记的几种 ────────────────────────────────────────────────────────────────────────────────

def test_the_switch_get_protocol_and_unknown_callers_are_not_recorded(log, monkeypatch):
    c = _drafts_client()
    monkeypatch.setattr(core, "sb", lambda: c)
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)
    client = _rest()
    assert client.post("/tool/get_protocol", headers=H, json={}).status_code == 200
    assert _mcp_call("get_protocol", {}).isError is False
    # 认不出调用者(batch_metrics.user_id 是非空的 uuid 列, 不编一个填进去): 工具自己报 403, 不留痕
    assert _mcp_call("check_drafts", {"project_id": PID, "drafts": DRAFTS}, user=None).isError is True
    assert _mcp_call("check_drafts", {"project_id": PID, "drafts": DRAFTS}, user="not-a-uuid").isError is True
    monkeypatch.setenv(calllog.ENV_SWITCH, "0")
    assert client.post("/tool/check_drafts", headers=H, json={"project_id": PID, "drafts": DRAFTS}).status_code == 200
    assert _rows(c) == [] and calllog.stats()["written"] == 0
    for off in ("0", "false", "OFF", "no"):
        monkeypatch.setenv(calllog.ENV_SWITCH, off)
        assert calllog.enabled() is False
    monkeypatch.delenv(calllog.ENV_SWITCH)
    assert calllog.enabled() is True, "默认开"


def test_note_is_a_no_op_outside_a_recorded_call():
    assert calllog.active() is False
    calllog.note(n=3)                                     # CLI、用例直接调 core: 没人在收, 什么都不做
    sink: dict = {}
    assert calllog.collecting(sink, lambda: (calllog.active(), calllog.note(n=3))[0]) is True
    assert sink == {"n": 3} and calllog.active() is False


# ── 6. 最后一道筛 + 落库的函数 + 读的地方 ────────────────────────────────────────────────────────

def test_clean_keeps_only_numbers_booleans_and_known_words():
    dirty = {"n": 3, "ok": True, "word": "deskcore.tools.InvalidInput code=57014", "id8": "0a1b2c3d",
             "text": "一段评论的文字", "spaced": "two words", "punct": "a,b", "list": ["x", 1], "float": 0.5, "none": None,
             "中文键": 1, "nested": {"kind": 2, "text": "不行", "deep": {"a": {"b": {"c": {"d": 1}}}}}, "long": "x" * 81}
    assert calllog._clean(dirty) == {"n": 3, "ok": True, "word": "deskcore.tools.InvalidInput code=57014",
                                     "id8": "0a1b2c3d", "nested": {"kind": 2}}


def test_build_never_copies_text_even_if_core_notes_some():
    job = {"tool": "score_comments", "channel": "mcp", "user_id": ME, "elapsed_ms": 12.7,
           "args": {"project_id": PROJ, "comments": [{"text": REQ_MARK}], "post_body": REQ_MARK},
           "sink": {"n": 1, "source": REQ_MARK, "style": {"period": 1, REQ_MARK: 2}, "post8": "0a1b2c3d", "skill": ASCII_MARK},
           "result": {"judge_status": f"{REPLY_MARK}", "project_id": PROJ, "passed": "yes",
                      "summary": {"comments": 1, "passed": REPLY_MARK, "needs_review": 0},
                      "comments": [{"index": 0, "fix": [REPLY_MARK]}], "thread_fix": [REPLY_MARK],
                      "delivery_column": {"column": REPLY_MARK, "text": REQ_MARK, "lines": 1}}}
    row = calllog.build(job)
    assert row["project_id"] == PROJ and row["user_id"] == ME and row["phase_ms"] == {"total": 12}
    assert row["meta"]["comments"] == {"resolved": True, "post8": "0a1b2c3d", "n": 1, "needs_review": 0, "delivery_lines": 1,
                                       "checks": {"fix": 1, "style_fix": 0, "thread_fix": 1, "thread_hints": 0,
                                                  "style": {"period": 1}}}
    _no_text(row, REQ_MARK, REPLY_MARK, ASCII_MARK)


def test_the_store_function_always_stamps_the_mode():
    c = FakeClient()
    store.insert_tool_call_metrics(c, project_id=None, user_id=ME, phase_ms={"total": 1}, counters={},
                                   meta={"tool": "check_drafts", "mode": "deskcore_commit"})
    (row,) = c.rows["batch_metrics"]
    assert row["meta"]["mode"] == store.TOOL_CALL_MODE == calllog.MODE == "tool_call"
    assert row["batch_id"] is None and row["project_id"] is None and row["injection"] == {}


def test_the_history_page_reader_only_sees_rows_with_a_batch_id():
    """历史页读最近 N 条再按 batch_id 挂到批次上: 写作台的两种行(batch_id 都是 NULL)不在库里筛掉的话, 一天几十上百行的
    调用留痕会把真正的批次指标挤出最近 N 条。"""
    rows = [{"id": f"gen-{k}", "batch_id": f"b-{k}", "project_id": PID, "user_id": ME, "meta": {"mode": "queue"},
             "created_at": f"2026-08-1{k}T00:00:00+00:00"} for k in range(2)]
    rows += [{"id": "commit-1", "batch_id": None, "project_id": PID, "user_id": ME, "meta": {"mode": "deskcore_commit"},
              "created_at": "2026-11-10T00:00:00+00:00"}]
    rows += [{"id": f"call-{k}", "batch_id": None, "project_id": PID, "user_id": ME, "meta": {"mode": "tool_call"},
              "created_at": f"2026-11-11T00:{k:02d}:00+00:00"} for k in range(60)]
    c = FakeClient(rows={"batch_metrics": rows})
    got = db.list_batch_metrics(c, PID, limit=50, user_id=ME)
    assert [r["id"] for r in got] == ["gen-1", "gen-0"]
    (call,) = c.calls
    assert ("isnot", "batch_id", "null") in call["filters"], "筛在库里做, 不是读回来再丢"


def test_the_lessons_block_keeps_only_ints_and_ascii_words():
    """借卡那两个工具的 lessons 块(2026-12-01, docs/deskcore.md §3.44 末尾): 结局、几张卡、出错的 ASCII 码原样进 meta.lessons;
    混进来的文字(detail 那一句、中文)被 _clean 筛掉; 没记就没有这个键。行的形状版本还是 1。"""
    sink = {"lessons": {"st": "error", "n": 0, "err": "http_503", "detail": "馆员回了 503 这一句原文", "x": 1.5}}
    row = calllog.build({"tool": "borrow_lessons", "channel": "mcp", "user_id": None, "args": {}, "sink": sink,
                         "elapsed_ms": 9, "result": {"lessons": [], "status": "error"}, "outcome": "ok"})
    assert row["meta"]["lessons"] == {"st": "error", "n": 0, "err": "http_503"}
    assert "原文" not in json.dumps(row, ensure_ascii=False)
    plain = calllog.build({"tool": "open_project", "channel": "rest", "user_id": None, "args": {}, "sink": {},
                           "elapsed_ms": 9, "result": {}, "outcome": "ok"})
    assert "lessons" not in plain["meta"] and plain["meta"]["v"] == calllog.VERSION == 1


# ── 7. 没做成的不混在 ok 里(2026-12-22): not_done / part_done ─────────────────────────────────────

def _gap(row) -> tuple:
    return row["meta"]["outcome"], row["meta"].get("not_done"), row["meta"].get("part_done")


def test_a_save_that_stored_nothing_can_be_told_from_one_that_did(log, monkeypatch):
    """真的存三次: 存进去了、一批里有一篇被拒、整批都被拒。三次回的都是 200、outcome 都是 ok。"""
    c = _drafts_client()
    monkeypatch.setattr(core, "sb", lambda: c)
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)
    for drafts in ([DRAFTS[2]], DRAFTS[:2], [DRAFTS[0]]):
        assert _rest().post("/tool/score_drafts", headers=H, json={"project_id": PID, "drafts": drafts}).status_code == 200
    first, some, none = _rows(c)
    assert _gap(first) == ("ok", None, "judge_not_configured"), "存了, 参考分一篇都没判回来(测试里没接判定服务)"
    assert _gap(some) == ("ok", None, "some_rejected")
    assert _gap(none) == ("ok", "nothing_written", None)
    for row in (first, some, none):
        _no_text(row, REQ_MARK)


def test_other_tools_that_reply_normally_without_doing_it(log, monkeypatch):
    """都是真的工具: 判定服务没接、手改稿和原稿一样没入库、项目重名没新建。"""
    c = _drafts_client()
    monkeypatch.setattr(core, "sb", lambda: c)
    monkeypatch.delenv("JUDGE_API_URL", raising=False)
    same = {"ai_title": "一样", "ai_body": BODY_A, "my_title": "一样", "my_body": BODY_A}
    for tool, args in (("judge_draft", {"project_id": PID, "title": "标题", "body": BODY_A}),
                       ("record_edit", {"project_id": PID, **same}),
                       ("create_project", {"name": "测试项目", "brand": "测试品"})):
        r = _rest().post(f"/tool/{tool}", headers=H, json=args)
        assert r.status_code == 200, (tool, r.text)
    assert [(r["meta"]["tool"], *_gap(r)) for r in _rows(c)] == [
        ("judge_draft", "ok", "not_configured", None), ("record_edit", "ok", "not_stored", None),
        ("create_project", "ok", "already_exists", None)]


def test_a_comment_set_whose_thread_part_was_not_judged_says_so(log, monkeypatch, wired):
    """单条都判回来了、整组那几道参考题没判成(thread_judged = false): 判稿状态还是 ok, 记一句只做成一部分。"""
    _calls, reply = wired
    c = _comment_client()
    monkeypatch.setattr(core, "sb", lambda: c)
    for thread in ({"thread_judged": False, "hints": [{"slot": None, "why": f"{REPLY_MARK}这次没判成"}]}, {"thread_judged": True}):
        reply["fn"] = _judge([_view("提问") for _ in PLAIN[:2]], **thread)
        r = _rest().post("/tool/score_comments", headers=H, json={"link": LINK, "comments": [{"text": t} for t in PLAIN[:2]]})
        assert r.status_code == 200
    unjudged, judged = _rows(c)
    assert _gap(unjudged) == ("ok", None, "thread_not_judged") and _gap(judged) == ("ok", None, None)
    assert unjudged["meta"]["comments"]["judge_status"] == "ok"
    _no_text(unjudged, REPLY_MARK)


@pytest.mark.parametrize("tool, args, res, sink, want", [
    ("score_drafts", {}, {"written": 2, "rejected": [], "judge": {"summary": {"ok": 1, "timeout": 1}}}, {}, ("ok", None, None)),
    ("score_drafts", {}, {"written": 2, "rejected": [], "judge": {"summary": {"timeout": 2, "error": 1}}}, {}, ("ok", None, "judge_timeout")),
    ("commit_drafts", {}, {"written": 2, "rejected": [], "identity_warning": "字"}, {}, ("ok", None, "no_identity")),
    ("score_drafts", {}, {"written": 2, "replace_warning": "字"}, {}, ("ok", None, "not_replaced")),
    ("score_drafts", {}, {"written": 2, "rpc_warning": "字"}, {}, ("ok", None, "bad_receipt")),
    ("score_comments", {}, {"judge_status": "timeout"}, {}, ("ok", "timeout", None)),
    ("score_comments", {}, {"judge_status": "ok"}, {}, ("ok", None, None)),
    ("score_comments", {}, {"judge_status": "not_configured"}, {}, ("ok", "not_configured", None)),
    ("score_comments", {}, {"judge_status": "not_configured"}, {"nc_reason": "project_local_only"}, ("ok", None, None)),
    ("score_comments", {}, {"judge_status": "ok"}, {"thread_judged": False}, ("ok", None, "thread_not_judged")),
    ("score_comments", {}, {"judge_status": "error", "resolved": False}, {}, ("ok", "unresolved_post", None)),
    ("comments_for", {}, {"resolved": False, "need": ["帖子正文"]}, {}, ("ok", "unresolved_post", None)),
    ("comments_for", {}, {"resolved": True, "project_id": PID}, {}, ("ok", None, None)),
    ("list_banks", {}, {"judge_status": "unavailable"}, {}, ("ok", "unavailable", None)),
    ("repair_plan_for", {}, {"judge_status": "ok"}, {}, ("ok", None, None)),
    ("project_context", {}, {"status": "not_stored"}, {}, ("ok", "not_stored", None)),
    ("project_context", {}, {"status": "failed"}, {}, ("ok", None, None)),       # 读到了: 那张卡以前没整理成, 不是这次没做成
    ("domain_knowledge", {}, {"status": "unavailable"}, {}, ("ok", "unavailable", None)),
    ("ingest_published", {}, {"minted": 3, "fingerprinted": 3}, {}, ("ok", None, None)),
    ("ingest_published", {}, {"minted": 3, "fingerprinted": 1, "fingerprint_error": "字"}, {}, ("ok", None, "no_fingerprint")),
    ("ingest_published", {}, {"minted": 3, "fingerprinted": 0, "fingerprint_error": "字"}, {}, ("ok", "no_fingerprint", None)),
    ("ingest_published", {}, {"minted": 2, "fingerprinted": 2, "identity_error": "字"}, {}, ("ok", None, "no_identity")),
    ("ingest_published", {}, {"to_write": 3, "minted": 0, "fingerprinted": 0, "dry_run": True}, {}, ("ok", "dry_run", None)),
    ("ingest_published", {}, {"minted": 0, "fingerprinted": 0, "dry_run": False}, {}, ("ok", None, None)),     # 都补过了, 没有要补的
    ("record_edit", {}, {"stored": True, "distillation_status": "pending"}, {}, ("ok", None, "not_distilled")),
    ("draw_angles", {"n": 5}, {"requested": 5, "delivered": 0}, {}, ("ok", "none_delivered", None)),
    ("draw_angles", {"n": 5}, {"requested": 5, "delivered": 3}, {}, ("ok", None, "fewer_delivered")),
    ("draw_angles", {"n": 5}, {"error": "layer_invalid", "requested": 5, "delivered": 0}, {}, ("error_result", "layer_invalid", None)),
    ("reembed_my_rules", {}, {"updated": 0, "remaining": 4, "warning": "字"}, {}, ("ok", "none_updated", None)),
    ("save_my_style", {"edit_ids": ["a", "b"]}, {"saved": True, "edits_absorbed": 1, "warning": "字"}, {},
     ("ok", None, "some_not_absorbed")),
    ("save_my_style", {"edit_ids": ["a", "a"]}, {"saved": True, "edits_absorbed": 1}, {}, ("ok", None, None)),   # 同一条传了两遍
    ("save_my_style", {}, {"saved": True, "edits_absorbed": 0}, {}, ("ok", None, None)),
    ("export_to_feishu", {}, {"ok": False, "status": "not_open", "error": "not_open"}, {}, ("error_result", "not_open", None)),
    ("export_to_feishu", {}, {"ok": True, "status": "exported", "cover_not_written": 2}, {}, ("ok", None, "no_cover")),
    ("export_to_feishu", {}, {"ok": True, "status": "exported"}, {}, ("ok", None, None)),
    ("export_to_feishu", {}, {"ok": True, "status": "dry_run", "created": 0, "would_create": 3, "writer_not_written": 3}, {},
     ("ok", "dry_run", None)),
    ("export_to_feishu", {}, {"ok": True, "status": "dry_run", "created": 0, "would_create": 3}, {}, ("ok", "dry_run", None)),
    ("my_rules", {}, {"error": "RuntimeError (ref 0a1b2c3d)"}, {}, ("error_result", None, None)),
])
def test_what_was_not_done_is_one_fixed_word_and_the_outcome_stays_as_it_was(tool, args, res, sink, want):
    row = calllog.build({"tool": tool, "channel": "mcp", "user_id": ME, "elapsed_ms": 1, "args": args, "sink": sink,
                         "result": res})
    assert _gap(row) == want
    assert row["meta"]["v"] == 1 and not CJK.search(json.dumps(row, ensure_ascii=False))


# ── 8. 参数写错、没调到工具就被挡下的也留一行(2026-12-22): 只有参数名和错在哪 ────────────────────

@pytest.mark.parametrize("args, want", [
    ({"project_id": PID}, {"drafts": "missing"}),
    ({"project_id": PID, "drafts": [f"{REQ_MARK} 一整篇正文直接当字符串传", ASCII_MARK]}, {"drafts": "dict_type"}),
    ({"project_id": 7, "drafts": DRAFTS, "reference_text": [{REQ_MARK: ASCII_MARK}]},
     {"project_id": "string_type", "reference_text": "string_type"}),
])
def test_an_mcp_call_stopped_by_argument_checks_leaves_one_row(log, monkeypatch, args, want):
    c = _drafts_client()
    monkeypatch.setattr(core, "sb", lambda: c)
    monkeypatch.setattr(core, "check_drafts", lambda *a, **k: pytest.fail("参数没过, 不该调到工具"))
    assert _mcp_call("check_drafts", args).isError is True
    (row,) = _rows(c)
    meta = row["meta"]
    assert meta["bad_args"] == want
    assert (meta["tool"], meta["channel"], meta["outcome"], meta["error_class"]) == (
        "check_drafts", "mcp", "refused", "deskcore.tools.InvalidInput")
    assert row["project_id"] is None and row["user_id"] == ME
    _no_text(row, REQ_MARK, ASCII_MARK, "MARKER")


def test_a_rest_call_with_wrong_argument_names_says_which(log, monkeypatch):
    c = _drafts_client()
    monkeypatch.setattr(core, "sb", lambda: c)
    r = _rest().post("/tool/check_drafts", headers=H, json={"project_id": PID, "MARKER": "x"})
    assert r.status_code == 400
    (row,) = _rows(c)
    assert row["meta"]["outcome"] == "refused"
    assert row["meta"]["bad_args"] == {"drafts": "missing", "other": "unexpected"}, "不认识的参数名是调用方给的, 不记"
    _no_text(row, "MARKER")


def test_a_good_call_has_no_bad_args(log, monkeypatch):
    c = _drafts_client()
    monkeypatch.setattr(core, "sb", lambda: c)
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)
    assert _mcp_call("check_drafts", {"project_id": PID, "drafts": DRAFTS}).isError is False
    (row,) = _rows(c)
    assert "bad_args" not in row["meta"] and _gap(row) == ("ok", None, None)


# ── 写手那头等不及先断开(12-22 复审: 工作流图曾经以为这种会留 interrupted) ──────────────────────────────────────

@pytest.mark.parametrize("channel", ["rest", "mcp"])
def test_a_caller_that_hangs_up_does_not_stop_the_tool_and_the_row_says_ok(log, monkeypatch, channel):
    """请求发完就断开, 工具还在跑: 服务端照样跑完, 留的不是 interrupted。库里因此分不出「写手等到了」和「写手早走了」, 只看得出
    那次用了很久(docs/deskcore.md §3.65)。升级 starlette / mcp 之后这里红了, 就是断开会取消调用了: 那一段说明、032 里的注释要跟着改。"""
    gone, seen = threading.Event(), []

    def slow(_user_id=None):
        assert gone.wait(10), "那头没断开"
        return {"projects": []}
    monkeypatch.setitem(tools.TOOLS, "list_projects", (slow, True))
    monkeypatch.setattr(calllog, "submit", lambda **kw: seen.append((kw["tool"], kw["channel"], kw["outcome"], kw["error_class"])))
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_projects", "arguments": {}}}
    path, raw = ("/tool/list_projects", b"{}") if channel == "rest" else ("/", json.dumps(call).encode())     # 挂到 /mcp 之后里面看到的是 /
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http", "path": path,
             "raw_path": path.encode(), "query_string": b"", "root_path": "", "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 80),
             "headers": [(b"host", b"127.0.0.1"), (b"x-deskcore-key", FAKE_KEY.encode()), (b"content-type", b"application/json"),
                         (b"accept", b"application/json, text/event-stream"), (b"content-length", str(len(raw)).encode())]}

    async def run():
        asked = iter([{"type": "http.request", "body": raw, "more_body": False}])

        async def receive():
            return next(asked, {"type": "http.disconnect"})             # 请求体之后就是断开

        async def send(_message):
            pass

        async def let_go():
            await anyio.sleep(0.3)                                      # 工具已经在跑、那头已经断了, 再让它跑完
            gone.set()
        async with anyio.create_task_group() as tg:
            tg.start_soon(let_go)
            if channel == "rest":
                await A.app(scope, receive, send)
            else:                                                       # A.app 里那一个只能起一次, 这里另起一个一样的
                mcp = A._register_mcp()
                inner, token = mcp.streamable_http_app(), A._caller.set(Caller(ME))
                try:
                    async with mcp.session_manager.run():
                        await inner(scope, receive, send)
                finally:
                    A._caller.reset(token)
    anyio.run(run)
    assert seen == [("list_projects", channel, None, None)]
