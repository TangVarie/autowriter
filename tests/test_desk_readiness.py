"""D-232 W3/W4: 活跃写稿项目齐套巡检 desk-readiness + open_project 缺卡 nudge_ops。"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from deskcore import core, feishuexport
from tests.fakes import FakeClient

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
P1 = "11111111-0000-4000-8000-000000000001"
P2 = "22222222-0000-4000-8000-000000000002"
P3 = "33333333-0000-4000-8000-000000000003"
P4 = "44444444-0000-4000-8000-000000000004"
OWNER = "aaaaaaaa-0000-4000-8000-000000000009"
TARGET = {"app_token": "bascSECRETTOKEN", "table_id": "tblSECRETTABLE", "content_column": "笔记"}


def _memories(pid: str, n_hard: int, n_soft: int, start: int = 1):
    rows = []
    for i in range(n_hard):
        rows.append({"id": f"{pid}-h{i}", "project_id": pid, "scope": "project", "user_id": OWNER,
                     "content": f"硬规则{i}", "severity": "hard", "status": "confirmed", "memory_type": "rule",
                     "rule_kind": None, "rule_payload": None, "muted_until": None, "frequency": 1})
    for i in range(n_soft):
        rows.append({"id": f"{pid}-s{i}", "project_id": pid, "scope": "project", "user_id": OWNER,
                     "content": f"软规则{i}", "severity": "soft", "status": "confirmed", "memory_type": "rule",
                     "rule_kind": None, "rule_payload": None, "muted_until": None, "frequency": 1})
    return rows


def _client():
    return FakeClient(rows={
        "projects": [
            {"id": P1, "name": "示例项目一", "brand": "示例牌甲", "owner_id": OWNER,
             "default_params": json.dumps({"feishu_export": TARGET})},
            {"id": P2, "name": "示例项目二", "brand": "示例牌乙", "owner_id": OWNER, "default_params": "{}"},
            {"id": P3, "name": "野生活跃项目", "brand": "示例牌丙", "owner_id": OWNER, "default_params": "{}"},
            {"id": P4, "name": "归档项目", "brand": "示例牌丁", "owner_id": OWNER,
             "default_params": json.dumps({"archived": True})},
            {"id": "55555555-0000-4000-8000-000000000005", "name": "沉睡项目", "brand": "示例牌戊",
             "owner_id": OWNER, "default_params": "{}"},
        ],
        "tv_project_map": [
            {"tv_project_id": "LUMI_phase1", "project_id": P1, "ingest_target": True, "note": ""},
            {"tv_project_id": "LKN_phase1", "project_id": P2, "ingest_target": True, "note": ""},
        ],
        "batches": [
            {"id": "b1", "project_id": P1, "created_at": "2026-12-14T00:00:00+00:00",
             "params": {"source": "deskcore"}},
            {"id": "b1-ing", "project_id": P1, "created_at": "2026-12-14T01:00:00+00:00",
             "params": {"source": "ingest"}},
            {"id": "b2", "project_id": P2, "created_at": "2026-12-12T00:00:00+00:00", "params": {}},
            {"id": "b3", "project_id": P2, "created_at": "2026-12-11T00:00:00+00:00", "params": {}},
            {"id": "b4", "project_id": P3, "created_at": "2026-12-10T00:00:00+00:00", "params": {}},
            {"id": "b5", "project_id": P4, "created_at": "2026-12-14T00:00:00+00:00", "params": {}},
            {"id": "b-old", "project_id": P2, "created_at": "2026-10-01T00:00:00+00:00", "params": {}},
        ],
        "versions": [
            {"id": "v1", "item_id": "it1", "created_at": "2026-12-14T00:00:00+00:00"},
            {"id": "v2", "item_id": "it2", "created_at": "2026-12-14T00:00:00+00:00"},
            {"id": "v3", "item_id": "it3", "created_at": "2026-12-12T00:00:00+00:00"},
            {"id": "v4", "item_id": "it4", "created_at": "2026-12-11T00:00:00+00:00"},
            {"id": "v5", "item_id": "it5", "created_at": "2026-12-10T00:00:00+00:00"},
            {"id": "v-ing", "item_id": "it6", "created_at": "2026-12-14T01:00:00+00:00"},
        ],
        "items": [
            {"id": "it1", "batch_id": "b1"}, {"id": "it2", "batch_id": "b1"},
            {"id": "it3", "batch_id": "b2"}, {"id": "it4", "batch_id": "b3"},
            {"id": "it5", "batch_id": "b4"}, {"id": "it6", "batch_id": "b1-ing"},
        ],
        "project_context": [
            {"id": "c1", "project_id": P1, "version": 2, "status": "ready", "card": {"version": 2},
             "error_class": None, "created_at": "2026-12-01T00:00:00+00:00",
             "ready_at": "2026-12-01T00:00:00+00:00"},
            {"id": "c3", "project_id": P3, "version": 1, "status": "failed", "card": None,
             "error_class": "parse", "created_at": "2026-12-01T00:00:00+00:00", "ready_at": None},
        ],
        "batch_metrics": [
            {"id": "m1", "project_id": P3, "created_at": "2026-12-13T00:00:00+00:00",
             "meta": {"mode": "tool_call", "tool": "open_project"}},
            {"id": "m2", "project_id": P2, "created_at": "2026-12-13T00:00:00+00:00",
             "meta": {"mode": "tool_call", "tool": "check_rules"}},
        ],
        "memories": _memories(P1, 2, 1) + _memories(P2, 1, 40),
    })


def test_desk_readiness_lists_active_projects_unmapped_context_and_export_gaps():
    c = _client()
    out = feishuexport.desk_readiness(c, days=14, now=NOW)
    assert all(call["op"] == "select" for call in c.calls), "只读"
    got = {p["project_id_short"]: p for p in out["projects"]}
    assert set(got) == {"11111111", "22222222", "33333333"}, "含未入映射的野生活跃项目; 归档与沉睡项目不列"
    p1, p2, p3 = got["11111111"], got["22222222"], got["33333333"]
    assert p1["tv_project_code"] == "LUMI" and p1["tv_mapped"] is True
    assert p1["context_status"] == "ready" and p1["context_version"] == 2
    assert p1["export_configured"] is True and p1["needs_context"] is False and p1["needs_export"] is False
    assert p1["batches_14d"] == 1 and p1["drafts_14d"] == 2, "ingest 批不算"
    assert p1["rules_hard"] == 2 and p1["rules_soft"] == 1 and p1["slimming_warning"] is False
    assert p2["context_status"] == "none" and p2["needs_context"] is True
    assert p2["export_configured"] is False and p2["needs_export"] is True
    assert p2["batches_14d"] == 2 and p2["drafts_14d"] == 2
    assert p2["rules_total"] == 41 and p2["slimming_warning"] is True
    assert p3["tv_project_code"] == "UNMAPPED"
    assert p3["opened_14d"] is True and p3["context_status"] == "failed" and p3["needs_export"] is True
    s = out["summary"]
    assert s["active_projects"] == 3 and s["context_ready"] == 1 and s["context_missing"] == 2
    assert s["export_configured"] == 1 and s["export_missing"] == 2 and s["unmapped_projects"] == 1
    assert out["unmapped_project_ids"] == ["33333333"]
    assert out["missing_context_ids"] == ["22222222", "33333333"] or set(out["missing_context_ids"]) == {"22222222", "33333333"}
    assert out["missing_export_ids"] == sorted(out["missing_export_ids"], key=lambda x: out["missing_export_ids"].index(x))
    assert set(out["missing_export_ids"]) == {"22222222", "33333333"}
    assert out["slimming_project_ids"] == ["22222222"]
    assert out["skipped_archived"] == 1


def test_desk_readiness_text_is_desensitized_no_brand_or_full_target():
    c = _client()
    out = feishuexport.desk_readiness(c, days=14, now=NOW)
    text = feishuexport.format_desk_readiness(out)
    for secret in ("示例牌甲", "示例牌乙", "示例牌丙", "野生活跃项目", "示例项目一", P1, P2, P3,
                   "bascSECRETTOKEN", "tblSECRETTABLE"):
        assert secret not in text, secret
    assert "LUMI" in text and "UNMAPPED" in text and "背景卡 ready v2" in text
    assert "≥30 建议瘦身" in text and "需补背景卡" in text and "需配导出" in text
    assert "规则数口径：" in text and "不含其他写手的个人规则" in text


def test_desk_readiness_slimming_line_is_the_same_as_rule_audit():
    """「建议瘦身」只有一条线: 和 rule-audit / 规定页同一个 ruleaudit.SLIM_THRESHOLD(≥ 30), 不再另设 > 40(ROC1.0 审查)。
    规则数的口径(团队层 + owner 个人层)写进输出。"""
    from deskcore import ruleaudit
    assert feishuexport.DESK_READINESS_SLIM_RULES == ruleaudit.SLIM_THRESHOLD == 30
    c = _client()
    c.rows["memories"] = _memories(P1, 10, 20) + _memories(P2, 10, 19)
    out = feishuexport.desk_readiness(c, days=14, now=NOW)
    got = {p["project_id_short"]: p for p in out["projects"]}
    assert got["11111111"]["rules_total"] == 30 and got["11111111"]["slimming_warning"] is True, "30 条就是该瘦身"
    assert got["22222222"]["rules_total"] == 29 and got["22222222"]["slimming_warning"] is False
    assert out["slimming_project_ids"] == ["11111111"]
    assert out["rules_scope"] == "team+owner_personal" and "不含其他写手的个人规则" in out["rules_scope_note"]


def test_open_project_marks_nudge_ops_when_two_recent_batches_have_no_ready_card(monkeypatch):
    import config
    import librarian_client as lib
    monkeypatch.setenv("DESKCORE_CONTEXT_CARD", "1")
    monkeypatch.setenv("DESKCORE_CONTEXT_LIBRARIAN", "0")
    monkeypatch.setattr(core, "_ctx_memo", {})
    monkeypatch.setattr(core, "_ctx_shown", {})
    monkeypatch.setattr(core, "_ctx_missing_warned", {"warned": False})
    monkeypatch.setattr(lib, "fetch_flywheel_lessons",
                        lambda brief, *, status=None: (status.update({"state": lib.BORROW_EMPTY, "count": 0,
                                                                      "elapsed_ms": 1, "detail": ""}) or []))
    # open_project 按真实时间数「近 14 天」, 这里钉在 NOW: 不钉的话, 12-25 起两批里旧的那批出了窗口, 这条就红
    count = core.store.recent_batch_count
    monkeypatch.setattr(core.store, "recent_batch_count", lambda sb, pid, *, days: count(sb, pid, days=days, now=NOW))
    c = _client()
    b = core.build_writing_brief(c, P2, user_id=OWNER, team_id=OWNER)
    assert b["counts"]["context"]["status"] == "none" and b["counts"]["context"].get("nudge_ops") is True
    # 只有 1 批 / 已归档项目不标
    c1 = FakeClient(rows={**c.rows, "batches": [{"id": "bx", "project_id": P1, "created_at": "2026-12-14T00:00:00+00:00",
                                                   "params": {"source": "deskcore"}}]})
    monkeypatch.setattr(core, "_ctx_memo", {})
    b1 = core.build_writing_brief(c1, P1, user_id=OWNER, team_id=OWNER)
    assert "context" not in b1["counts"] or not b1["counts"]["context"].get("nudge_ops")
