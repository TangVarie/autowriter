"""Task F (autowriter): score_comments 纯本地检查显式标识、全路径非空状态与应接入范围只读清点。

覆盖:
  1. 已配置远端判定(ok): check_scope='full'、remote_judged=True, calllog v=1 既有字段零漂移;
  2. 未配置纯本地检查(not_configured): 区分 service_not_configured / project_not_mapped / project_local_only,
     明确标示「当前仅做纯本地检查」与 counts_as_pass=False, 绝不带 passed=True, 绝不自动发起付费远端请求,
     无工程命令或环境变量泄漏给写手; 预期接入(comment_judge_mode='remote')却未配时显式标 expected_remote=True;
  3. 消除全部缺失/空白状态路径:
     · 帖子未定位(resolved=false)返回并记录 judge_status='unresolved_post' 与评论条数 n(原为缺失 None);
     · 参数拒绝 / 权限拒绝 / 运行异常在留痕顶层记录确定性 meta.judge_status, comment_call_status 永不回空串;
     · 查帖子上下文非鉴权异常、线程占满、查帖超时、下游返回空/非法状态码、单条结果条数不符均降级为确定性非空状态;
  4. 243 次线上分布(118 ok / 123 not_configured / 2 旧版状态缺失)离线重放与只读范围清点(comment_judge_scope_report / tv-map list)。
全部使用合成项目、合成品牌与虚构文本。
"""
from __future__ import annotations

from datetime import datetime, timezone
import json

import pytest

import config
import judge_client
from deskcore import calllog, cli, core, store, tools
from tests.fakes import FakeClient
from tests.test_comment_set_score import BRAND, BRANDED, CFG, COL, PLAIN, _acts, _client as _set_client, _judge
from tests.test_deskcore_commit_judge import ME, OTHER_PROJ, PROJ
from tests.test_deskcore_judge_tools import _Resp, wired  # noqa: F401
from tests.test_deskcore_score_and_comments import LINK, NOTE, THREAD_OK, _tv_client
from tests.test_tool_call_log import CJK, H, KEYS, _mcp_call, _rest, _rows, log  # noqa: F401
from tests.test_writer_facing_text import _assert_writer_safe

P_MAPPED = "aaaaaaaa-0000-0000-0000-000000000011"
P_UNMAPPED = "aaaaaaaa-0000-0000-0000-000000000022"
P_LOCAL = "aaaaaaaa-0000-0000-0000-000000000033"
P_BROKEN_REMOTE = "aaaaaaaa-0000-0000-0000-000000000044"
P_ARCHIVED = "aaaaaaaa-0000-0000-0000-000000000055"
NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


def test_configured_ok_marks_full_scope_and_keeps_calllog_v1_exact_shape(wired):
    calls, reply = wired
    texts = PLAIN[:2]
    reply["fn"] = _judge(_acts(texts))
    c = _set_client()
    sink: dict = {}
    out = calllog.collecting(
        sink,
        lambda: core.score_comments(c, user_id=ME, link=LINK, comments=[{"text": t} for t in texts]),
    )
    assert len(calls) == 1
    assert out["judge_status"] == "ok"
    assert out["check_scope"] == "full" and out["remote_judged"] is True
    assert "not_configured_reason" not in out and "local_check" not in out
    _assert_writer_safe(out, "score_comments[ok]")

    row = calllog.build({
        "tool": "score_comments", "channel": "mcp", "user_id": ME,
        "args": {"link": LINK, "comments": [{"text": t} for t in texts]},
        "sink": sink, "elapsed_ms": 1200, "result": out,
    })
    assert row["meta"]["v"] == 1
    com = dict(row["meta"]["comments"])
    com.pop("checks")
    # judge_status='ok' 时不向 meta.comments 塞额外键, 保持与既有留痕及 TV check_desk_use_rate 完全兼容
    assert set(com) == {
        "resolved", "source", "post8", "n", "earlier", "no_slot",
        "existing", "judge_status", "passed", "passed_n", "needs_review", "delivery_lines",
    }
    assert calllog.comment_call_status(row["meta"]) == "ok"
    assert not CJK.search(json.dumps(row, ensure_ascii=False))


@pytest.mark.parametrize("mode_kind", ["service_off", "project_unmapped", "project_local_only"])
def test_unconfigured_runs_are_explicitly_labeled_local_only_and_never_count_as_pass(wired, monkeypatch, mode_kind):
    calls, _ = wired
    c = _set_client()
    if mode_kind == "service_off":
        monkeypatch.setattr(config, "JUDGE_URL", "")
        want_reason = core.NC_REASON_SERVICE
    elif mode_kind == "project_unmapped":
        c.rows["tv_project_map"] = []
        want_reason = core.NC_REASON_PROJECT_UNMAPPED
    else:
        c.rows["projects"][0]["default_params"] = json.dumps({
            "comment_set": CFG,
            "comment_judge_mode": "local_only",
        })
        want_reason = core.NC_REASON_PROJECT_LOCAL_ONLY

    # 即使本地写法与短评全部合规, 也必须明确标示纯本地检查、绝不给 passed=True、绝不发远端付费请求
    clean_texts = [PLAIN[0], PLAIN[1], PLAIN[2], PLAIN[3], PLAIN[4]]
    sink: dict = {}
    out = calllog.collecting(
        sink,
        lambda: core.score_comments(
            c, user_id=ME, project_id=PROJ, post_title="合成标题", post_body="这是一段用于离线验证的合成正文。" * 3,
            comments=[{"text": t} for t in clean_texts],
        ),
    )
    assert calls == [], "未配置或纯本地模式下严禁发起任何远端 Jev 调用"
    assert out["judge_status"] == "not_configured"
    assert out["check_scope"] == "local_only"
    assert out["remote_judged"] is False
    assert out["not_configured_reason"] == want_reason
    assert "passed" not in out, "未配置严禁计为通过"
    assert "当前仅做纯本地检查" in out["detail"] and "不计为判定通过" in out["detail"]
    assert out["local_check"] == {
        "ran": True,
        "project_mix_checked": True,
        "neutral_checked": False,
        "comments": 5,
        "style_flagged": 0,
        "short_deficit": 0,
        "has_issues": False,
        "counts_as_pass": False,
    }
    assert out["delivery_column"]["lines"] == 5
    _assert_writer_safe(out, f"score_comments[{mode_kind}]")

    row = calllog.build({
        "tool": "score_comments", "channel": "rest", "user_id": ME,
        "args": {"project_id": PROJ, "comments": [{"text": t} for t in clean_texts]},
        "sink": sink, "elapsed_ms": 240, "result": out,
    })
    com = row["meta"]["comments"]
    assert com["judge_status"] == "not_configured"
    assert com["check_scope"] == "local_only"
    assert com["nc_reason"] == want_reason
    assert "passed" not in com
    assert calllog.comment_call_status(row["meta"]) == "not_configured"
    assert not CJK.search(json.dumps(row, ensure_ascii=False))


def test_local_only_still_surfaces_local_style_and_mix_issues_and_flags_expected_remote(wired):
    calls, _ = wired
    c = _set_client()
    c.rows["tv_project_map"] = []
    c.rows["projects"][0]["default_params"] = json.dumps({
        "comment_set": CFG,
        "comment_judge_mode": "remote",
    })
    # 4 条全部提品牌(上限 50% -> 超 2 条)、每条超过 15 字无短评(至少 1 条 -> 缺 1 条)、第 1 条带句号
    texts = [
        f"{BRAND}这套课程计划安排得确实挺细致的，每周都有复盘。",
        f"跟{BRAND}老师沟通之后我先把整个作品集目录重新改了一遍",
        f"之前听朋友也提过{BRAND}的练习册内容不少，需要每天坚持刷",
        f"上周刚试听完{BRAND}的第一节公开课，正在考虑接下来怎么排时间",
    ]
    sink: dict = {}
    out = calllog.collecting(
        sink,
        lambda: core.score_comments(
            c, user_id=ME, project_id=PROJ, post_title="合成标题", post_body="这是一段合成正文。" * 3,
            comments=[{"text": t} for t in texts],
        ),
    )
    assert calls == []
    assert out["judge_status"] == "not_configured"
    assert out["check_scope"] == "local_only" and out["remote_judged"] is False
    assert out["not_configured_reason"] == core.NC_REASON_PROJECT_UNMAPPED
    assert out["expected_remote"] is True
    assert "预期接入" in out["detail"] and "当前仅做纯本地检查" in out["detail"] and "不能算判定通过" in out["detail"]
    assert out["local_check"]["has_issues"] is True
    assert out["local_check"]["style_flagged"] == len(out["style_issues"]) == 3
    assert out["local_check"]["short_deficit"] == 1
    assert out["local_check"]["counts_as_pass"] is False
    assert out["style_issues"] and out["thread_fix"][0].startswith("整组代码查")
    _assert_writer_safe(out, "score_comments[expected_remote_unmapped]")

    row = calllog.build({
        "tool": "score_comments", "channel": "mcp", "user_id": ME,
        "args": {"project_id": PROJ, "comments": [{"text": t} for t in texts]},
        "sink": sink, "elapsed_ms": 280, "result": out,
    })
    assert row["meta"]["comments"]["expected_remote"] is True
    assert row["meta"]["comments"]["nc_reason"] == "project_not_mapped"
    assert not CJK.search(json.dumps(row, ensure_ascii=False))


def test_unresolved_post_emits_deterministic_status_and_comment_count_without_changing_comments_for(wired):
    calls, _ = wired
    c = _tv_client(notes=[])
    # 1. score_comments: 以前回包与 meta.comments 均缺 judge_status, meta.comments 也缺 n
    sink_sc: dict = {}
    out = calllog.collecting(
        sink_sc,
        lambda: core.score_comments(
            c, user_id=ME, link=LINK,
            comments=[{"slot": "q1", "text": "同问价格。"}, {"slot": "reply", "text": "看置顶说明"}],
        ),
    )
    assert calls == []
    assert out["resolved"] is False
    assert out["judge_status"] == "unresolved_post"
    assert out["check_scope"] == "local_style_only"
    assert out["remote_judged"] is False
    assert "passed" not in out
    assert out["local_check"] == {
        "ran": True,
        "project_mix_checked": False,
        "neutral_checked": False,
        "comments": 2,
        "style_flagged": 1,
        "short_deficit": 0,
        "has_issues": True,
        "counts_as_pass": False,
    }
    assert out["style_issues"][0]["index"] == 0
    _assert_writer_safe(out, "score_comments[unresolved_post]")

    row_sc = calllog.build({
        "tool": "score_comments", "channel": "mcp", "user_id": ME,
        "args": {"link": LINK, "comments": [{"slot": "q1", "text": "同问价格。"}, {"slot": "reply", "text": "看置顶说明"}]},
        "sink": sink_sc, "elapsed_ms": 15, "result": out,
    })
    assert row_sc["meta"]["comments"] == {
        "resolved": False,
        "need": 2,
        "n": 2,
        "earlier": 0,
        "no_slot": 0,
        "judge_status": "unresolved_post",
        "check_scope": "local_style_only",
    }
    assert calllog.comment_call_status(row_sc["meta"]) == "unresolved_post"

    # 2. comments_for: 保持原有未定位留痕契约不变
    out_cf = core.comments_for(c, user_id=ME, link=LINK)
    assert out_cf["resolved"] is False and "judge_status" not in out_cf
    row_cf = calllog.build({
        "tool": "comments_for", "channel": "mcp", "user_id": ME,
        "args": {"link": LINK}, "sink": {}, "elapsed_ms": 10, "result": out_cf,
    })
    assert row_cf["meta"]["comments"] == {"resolved": False, "need": 2}


def test_refused_and_failed_calls_always_yield_deterministic_non_empty_status_in_telemetry(log, monkeypatch, wired):
    c = _set_client()
    monkeypatch.setattr(core, "sb", lambda: c)
    # REST 400 参数拒绝(重复 slot): 保持 meta 不含 comments, 同时顶层带 meta.judge_status='refused'
    r = _rest().post("/tool/score_comments", headers=H, json={
        "link": LINK, "project_id": PROJ,
        "comments": [{"slot": "q1", "text": "第一条"}, {"slot": "q1", "text": "第二条"}],
    })
    assert r.status_code == 400
    # MCP 403 越权拒绝
    c.rows["projects"].append({"id": OTHER_PROJ, "name": "他人项目", "owner_id": "22222222-2222-2222-2222-222222222222"})
    res_mcp = _mcp_call("score_comments", {
        "project_id": OTHER_PROJ, "post_body": "他人项目的正文", "comments": [{"slot": "q1", "text": "第一条"}],
    })
    assert res_mcp.isError is True

    rows = _rows(c)
    assert len(rows) == 2
    for row in rows:
        meta = row["meta"]
        assert "comments" not in meta
        assert meta["outcome"] == "refused"
        assert meta["judge_status"] == "refused"
        assert calllog.comment_call_status(meta) == "refused"
        assert not CJK.search(json.dumps(row, ensure_ascii=False))


def test_context_lookup_exception_pool_full_timeout_and_blank_downstream_status_never_emit_blank_status(
    wired, monkeypatch
):
    _calls, reply = wired
    c = _set_client()

    # 1. _score_context 非鉴权查库故障 -> 降级为 judge_status='error' + 本地单条检查(不泄异常消息, 不出空状态)
    orig_by_link = store.tv_notes_by_link_token
    monkeypatch.setattr(
        store, "tv_notes_by_link_token",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("sensitive-db-host:5432 timeout")),
    )
    out_err = core.score_comments(c, user_id=ME, link=LINK, comments=[{"slot": "q1", "text": "求问。"}])
    assert out_err["judge_status"] == "error"
    assert out_err["check_scope"] == "local_style_only" and out_err["remote_judged"] is False
    assert "sensitive-db-host" not in json.dumps(out_err, ensure_ascii=False)
    assert out_err["style_issues"][0]["index"] == 0
    _assert_writer_safe(out_err, "score_comments[context_db_error]")
    monkeypatch.setattr(store, "tv_notes_by_link_token", orig_by_link)

    # 2. 归属拒绝与项目不存在仍然正常上抛, 不被误吞成 200
    c.rows["projects"].append({"id": OTHER_PROJ, "name": "他人项目", "owner_id": "22222222-2222-2222-2222-222222222222"})
    with pytest.raises(PermissionError):
        core.score_comments(c, user_id=ME, project_id=OTHER_PROJ, post_body="正文", comments=[{"text": "同问"}])
    with pytest.raises(core.ProjectNotFound):
        core.score_comments(c, user_id=ME, project_id="ffffffff-ffff-ffff-ffff-ffffffffffff",
                            post_body="正文", comments=[{"text": "同问"}])

    # 3. 评论线程池占满 -> judge_status='timeout', check_scope='local_style_only'
    orig_submit = core._bounded_submit
    monkeypatch.setattr(core, "_bounded_submit", lambda *a, **k: None)
    out_busy = core.score_comments(c, user_id=ME, link=LINK, comments=[{"slot": "q1", "text": "同问"}])
    assert out_busy["judge_status"] == "timeout"
    assert out_busy["check_scope"] == "local_style_only" and out_busy["remote_judged"] is False
    assert out_busy["local_check"]["counts_as_pass"] is False
    _assert_writer_safe(out_busy, "score_comments[pool_busy]")
    monkeypatch.setattr(core, "_bounded_submit", orig_submit)

    # 4. 下游返回空白 / None / 未知 judge_status -> 归一为 'error'
    orig_judge_tool = judge_client.judge_comment_tool
    for bad_status in (None, "", "   ", "mystery_state"):
        monkeypatch.setattr(judge_client, "judge_comment_tool", lambda *a, _s=bad_status, **k: {"judge_status": _s, "detail": ""})
        out_bad = core.score_comments(_set_client(), user_id=ME, link=LINK, comments=[{"slot": "q1", "text": "同问"}])
        assert out_bad["judge_status"] == "error"
        assert out_bad["check_scope"] == "local_only" and out_bad["remote_judged"] is False
        assert out_bad["detail"]
        _assert_writer_safe(out_bad, f"score_comments[bad_status={bad_status!r}]")
    monkeypatch.setattr(judge_client, "judge_comment_tool", orig_judge_tool)

    # 5. 单条评论返回条数不匹配 -> judge_status='error', check_scope='local_only'
    reply["fn"] = lambda m, u, kw: _Resp(200, dict(THREAD_OK, comments=THREAD_OK["comments"][:1]))
    out_short = core.score_comments(
        _set_client(), user_id=ME, link=LINK,
        comments=[{"slot": "q1", "text": "第一条"}, {"slot": "reply", "text": "第二条"}],
    )
    assert out_short["judge_status"] == "error"
    assert out_short["check_scope"] == "local_only" and out_short["remote_judged"] is False
    assert out_short["local_check"]["counts_as_pass"] is False

    # 6. calllog.build 兜底: 即使外部直接构造了 judge_status=None / "" / 纯空白 的回包, 留痕也不留空状态;
    # 非 _WORD 字符串被 _clean 过滤后 comment_call_status 同样确定性兜底为非空状态
    for raw in (None, "", "   "):
        built = calllog.build({
            "tool": "score_comments", "channel": "mcp", "user_id": ME,
            "args": {"comments": [{"text": "a"}]}, "sink": {"n": 1}, "elapsed_ms": 5,
            "result": {"judge_status": raw, "project_id": PROJ},
        })
        assert built["meta"]["comments"]["judge_status"] == "unknown_status"
        assert calllog.comment_call_status(built["meta"]) == "unknown_status"
        built_unres = calllog.build({
            "tool": "score_comments", "channel": "mcp", "user_id": ME,
            "args": {"comments": [{"text": "a"}]}, "sink": {"n": 1}, "elapsed_ms": 5,
            "result": {"resolved": False, "need": ["link"], "judge_status": raw},
        })
        assert built_unres["meta"]["comments"]["judge_status"] == "unresolved_post"
        assert calllog.comment_call_status(built_unres["meta"]) == "unresolved_post"


def test_mapped_timeout_project_is_included_in_expected_remote_degraded(capsys, monkeypatch):
    """已关联项目若仅出现 judge_status='timeout'(或其它远端未完成状态), 必须被列入 expected_remote_degraded 并在 tv-map list 可见。"""
    ts = "2026-12-10T08:00:00+00:00"
    client = FakeClient(rows={
        "projects": [
            {"id": P_MAPPED, "name": "合成项目-连续超时", "brand": "合成品T", "default_params": "{}"},
        ],
        "tv_project_map": [
            {"tv_project_id": "SYNTH_timeout", "project_id": P_MAPPED, "ingest_target": False, "note": ""},
        ],
        "batches": [],
        "batch_metrics": [{
            "id": "to-1", "project_id": P_MAPPED, "created_at": ts,
            "meta": {"mode": "tool_call", "v": 1, "tool": "score_comments", "outcome": "ok",
                     "comments": {"resolved": True, "post8": "p0000001", "n": 4, "judge_status": "timeout"}},
        }],
    })
    rep = core.comment_judge_scope_report(client, days=7, now=NOW)
    assert rep["by_status"] == {"timeout": 1}
    assert rep["legacy_reclassified_calls"] == 0
    assert [p["project_id"] for p in rep["expected_remote_degraded"]] == [P_MAPPED]
    assert rep["expected_remote_degraded"][0]["statuses"] == {"timeout": 1}

    monkeypatch.setattr(core, "projects_missing_judge", lambda sb: [])
    real_rep = core.comment_judge_scope_report
    monkeypatch.setattr(core, "comment_judge_scope_report", lambda sb: real_rep(sb, days=7, now=NOW))

    class Args:
        action = "list"
        tv_project = None
        project = None
        ingest_target = False
        note = ""

    assert cli._tv_map(core, client, Args()) == 0
    printed = capsys.readouterr().out
    assert "[预期接入却失效] 合成项目-连续超时" in printed and "timeout" in printed


def test_online_243_distribution_replay_and_scope_audit_report(capsys, monkeypatch):
    """离线重放 118 ok(5 次整组通过) + 123 not_configured + 2 旧版缺失状态 = 243 次调用:
    验证零空白状态、未配置 0 次计入通过, 以及预期纯本地 / 待核实未关联 / 预期接入却失效三类项目单列。"""
    ts = "2026-12-10T08:00:00+00:00"
    metrics = []
    # 118 次 ok(其中 5 次 passed=True) -> P_MAPPED
    for i in range(118):
        metrics.append({
            "id": f"ok-{i}", "project_id": P_MAPPED, "created_at": ts,
            "meta": {"mode": "tool_call", "v": 1, "tool": "score_comments", "outcome": "ok",
                     "comments": {"resolved": True, "post8": f"p{i % 42:07d}", "n": 14,
                                  "judge_status": "ok", "passed": i < 5}},
        })
    # 123 次 not_configured: 80 次在待核实未关联项目 P_UNMAPPED, 30 次在预期纯本地项目 P_LOCAL,
    # 10 次在预期接入却失效项目 P_BROKEN_REMOTE, 3 次在已归档项目 P_ARCHIVED
    splits = [(P_UNMAPPED, 80), (P_LOCAL, 30), (P_BROKEN_REMOTE, 10), (P_ARCHIVED, 3)]
    idx = 0
    for pid, count in splits:
        for _ in range(count):
            metrics.append({
                "id": f"nc-{idx}", "project_id": pid, "created_at": ts,
                "meta": {"mode": "tool_call", "v": 1, "tool": "score_comments", "outcome": "ok",
                         "comments": {"resolved": True, "post8": f"u{idx % 32:07d}", "n": 16,
                                      "judge_status": "not_configured", "check_scope": "local_only"}},
            })
            idx += 1
    assert idx == 123
    # 2 次旧版缺失 judge_status 的历史留痕: 1 次 refused(无 comments 块), 1 次旧版 resolved=False(无 judge_status)
    metrics.append({
        "id": "miss-1", "project_id": None, "created_at": ts,
        "meta": {"mode": "tool_call", "v": 1, "tool": "score_comments", "outcome": "refused",
                 "error_class": "deskcore.tools.InvalidInput"},
    })
    metrics.append({
        "id": "miss-2", "project_id": None, "created_at": ts,
        "meta": {"mode": "tool_call", "v": 1, "tool": "score_comments", "outcome": "ok",
                 "comments": {"resolved": False, "need": 2}},
    })
    assert len(metrics) == 243

    client = FakeClient(rows={
        "projects": [
            {"id": P_MAPPED, "name": "合成项目-已接入", "brand": "合成品A", "default_params": "{}"},
            {"id": P_UNMAPPED, "name": "合成项目-待核范围", "brand": "合成品B", "default_params": "{}"},
            {"id": P_LOCAL, "name": "合成项目-纯本地", "brand": "合成品C",
             "default_params": json.dumps({"comment_judge_mode": "local_only"})},
            {"id": P_BROKEN_REMOTE, "name": "合成项目-应接未通", "brand": "合成品D",
             "default_params": json.dumps({"comment_judge_mode": "remote"})},
            {"id": P_ARCHIVED, "name": "合成项目-已归档", "brand": "合成品E",
             "default_params": json.dumps({"archived": True})},
        ],
        "tv_project_map": [
            {"tv_project_id": "SYNTH_phase1", "project_id": P_MAPPED, "ingest_target": True, "note": ""},
        ],
        "batches": [],
        "batch_metrics": metrics,
    })

    rep = core.comment_judge_scope_report(client, days=7, now=NOW)
    assert rep["total_calls"] == 243
    assert rep["blank_status_calls"] == 0
    assert "" not in rep["by_status"] and None not in rep["by_status"]
    assert rep["by_status"] == {
        "not_configured": 123,
        "ok": 118,
        "refused": 1,
        "unresolved_post": 1,
    }
    assert rep["remote_judged_calls"] == 118
    assert rep["remote_passed_calls"] == 5, "123 次未配置一次都不能计入通过"
    assert rep["local_only_calls"] == 123
    assert rep["legacy_reclassified_calls"] == 2
    assert [p["project_id"] for p in rep["expected_local_only"]] == [P_LOCAL]
    assert [p["project_id"] for p in rep["unmapped_active"]] == [P_UNMAPPED]
    assert [p["project_id"] for p in rep["expected_remote_degraded"]] == [P_BROKEN_REMOTE]

    # CLI tv-map list 只读输出三类单列结果
    monkeypatch.setattr(core, "projects_missing_judge", lambda sb: core.projects_missing_judge(sb, now=NOW)
                        if False else [])
    real_rep = core.comment_judge_scope_report
    monkeypatch.setattr(core, "comment_judge_scope_report", lambda sb: real_rep(sb, days=7, now=NOW))

    class Args:
        action = "list"
        tv_project = None
        project = None
        ingest_target = False
        note = ""

    assert cli._tv_map(core, client, Args()) == 0
    printed = capsys.readouterr().out
    assert "共 243 次" in printed and "纯本地检查(未配置, 不计通过) 123 次" in printed
    assert "[预期接入却失效] 合成项目-应接未通" in printed
    assert "[待核实应接入范围·当前纯本地检查] 合成项目-待核范围" in printed
    assert "[预期纯本地检查] 合成项目-纯本地" in printed
    assert "合成项目-已归档" not in printed
