"""D-232 W5(score_drafts 并发内联规则检查 + 项目上下文缓存) 与 W6(flywheel-outcomes)。"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from deskcore import core, flywheel_outcomes, store
from tests.fakes import FakeClient
from tests.test_deskcore_commit_judge import BODY_A, BODY_B, ME, PROJ, _client, _embed


# ══════════════════════════════════════════════════════════════════════
# W5: 10 分钟进程内缓存 _judge_project_context
# ══════════════════════════════════════════════════════════════════════

def test_judge_project_context_is_cached_for_ten_minutes(monkeypatch):
    calls = {"maps": 0, "cats": 0}

    def maps(sb, pid):
        calls["maps"] += 1
        return [{"tv_project_id": "FXTV_1", "project_id": pid, "ingest_target": True}]

    def cats(sb, ids):
        calls["cats"] += 1
        return {"FXTV_1": "教育"}

    monkeypatch.setattr(store, "tv_projects_of", maps)
    monkeypatch.setattr(store, "tv_project_categories", cats)
    c = FakeClient()
    a = core._judge_project_context(c, PROJ)
    b = core._judge_project_context(FakeClient(), PROJ)
    assert a["project"] == "FXTV_1" and a["category"] == "教育"
    assert b == a and calls == {"maps": 1, "cats": 1}, "第二次命中 10 分钟缓存, 不再跨 schema 查库"
    # 缓存的是拷贝: 调用方改了不影响后面
    b["project"] = "x"
    assert core._judge_project_context(c, PROJ)["project"] == "FXTV_1"
    # 没映射的结果不缓存(负责人刚补 tv-map add 立刻生效)
    calls2 = {"maps": 0}
    monkeypatch.setattr(store, "tv_projects_of", lambda sb, pid: (calls2.__setitem__("maps", calls2["maps"] + 1) or []))
    other = "99999999-0000-4000-8000-000000000009"
    r1 = core._judge_project_context(c, other)
    r2 = core._judge_project_context(c, other)
    assert r1["project"] is None and r2["project"] is None and calls2["maps"] == 2


# ══════════════════════════════════════════════════════════════════════
# W5: score_drafts(commit_drafts) 内联规则检查
# ══════════════════════════════════════════════════════════════════════

def _stub_judge(monkeypatch):
    monkeypatch.setattr(core, "_judge_committed",
                        lambda *a, **k: core._judge_block([], [], detail="stub"))


def test_commit_attaches_inline_rules_check_when_both_finish_in_time(monkeypatch):
    _stub_judge(monkeypatch)
    monkeypatch.setattr(core, "_has_compiled_rules_for", lambda *a, **k: True)
    seen = {}

    def fake_check_rules(client, project_id, version_ids, *, user_id=None, team_id=None, tactic="", _deadline=None):
        seen.update(project_id=project_id, version_ids=list(version_ids), deadline=_deadline)
        core.calllog.note(w62={"g": "give"}, w62_at=1765310400)
        return {"project_id": project_id, "status": "checked", "summary": {"not_finished": 0, "must_fix": 0},
                "versions": [], "rules": {"pool": 1}, "next_step": "规则检查都守住了。", "rules_check_marker": True}
    monkeypatch.setattr(core, "check_rules", fake_check_rules)
    sent_rows = []
    monkeypatch.setattr(core.calllog, "submit_row", lambda row: sent_rows.append(row) or True)
    c = _client()
    out = core.commit_drafts(c, PROJ, [{"title": "甲", "body": BODY_A}], user_id=ME)
    rc = out["rules_check"]
    assert rc["status"] == "checked" and rc["rules_check_marker"] is True
    assert seen["project_id"] == PROJ and seen["version_ids"] == out["check_rules_version_ids"]
    assert seen["deadline"] is not None
    assert "rules_check" in out["next_step"] and "无需再单独调用 check_rules" in out["next_step"]
    assert "然后调一次 check_rules" not in out["next_step"]
    # Codex P1: 内联成功后补一条等价 check_rules 工具留痕(meta.rules + 同一场 W-62 归组), 交给后台写队列不阻塞回包
    assert len(sent_rows) == 1
    meta = sent_rows[0]["meta"]
    assert meta["tool"] == "check_rules" and meta.get("mode") in (None, "tool_call")
    assert meta["rules"]["status"] == "checked" and meta["rules"]["must_fix"] == 0
    assert meta["w62"] == {"g": "give"} and meta["w62_at"] == 1765310400 and meta.get("channel") == "inline"


def test_inline_rules_deadline_is_capped_by_overall_commit_budget(monkeypatch):
    _stub_judge(monkeypatch)
    monkeypatch.setattr(core, "_has_compiled_rules_for", lambda *a, **k: True)
    monkeypatch.setattr(core, "_ISOLATION_TIMEOUT_SEC", 16.0)      # 回包目标 20 秒只剩 4 秒(留给隔离 16 秒)
    seen = {}

    def fake_check_rules(*a, **k):
        seen["deadline"] = k.get("_deadline")
        return {"project_id": PROJ, "status": "checked", "summary": {"not_finished": 0}, "versions": [], "rules": {}}
    monkeypatch.setattr(core, "check_rules", fake_check_rules)
    t0 = __import__("time").monotonic()
    core.commit_drafts(_client(), PROJ, [{"title": "甲", "body": BODY_A}], user_id=ME)
    assert seen["deadline"] is not None and seen["deadline"] - t0 <= 4.5,         "内联检查的截止必须被整次回包预算扣掉跨项目隔离预留后截住, 不能另起 6.5 秒"


def test_commit_skips_rules_check_when_not_done_before_soft_deadline(monkeypatch):
    _stub_judge(monkeypatch)
    monkeypatch.setattr(core, "_has_compiled_rules_for", lambda *a, **k: True)
    monkeypatch.setattr(core, "INLINE_RULES_SOFT_DEADLINE_SEC", 0.2)

    def slow_check_rules(*a, **k):
        time.sleep(0.45)
        return {"status": "checked", "summary": {"not_finished": 0}}
    monkeypatch.setattr(core, "check_rules", slow_check_rules)
    c = _client()
    out = core.commit_drafts(c, PROJ, [{"title": "甲", "body": BODY_A}], user_id=ME)
    assert "rules_check" not in out, "软截止内没跑完不挂 rules_check, 不阻塞通用评分返回"
    assert "然后调一次 check_rules" in out["next_step"], "next_step 维持原样, 模型照旧单独调 check_rules 兜底"


def test_commit_skips_inline_rules_when_no_compiled_rules(monkeypatch):
    _stub_judge(monkeypatch)
    monkeypatch.setattr(core, "_has_compiled_rules_for", lambda *a, **k: False)
    called = []
    monkeypatch.setattr(core, "check_rules", lambda *a, **k: called.append(1) or {})
    c = _client()
    out = core.commit_drafts(c, PROJ, [{"title": "甲", "body": BODY_A}], user_id=ME)
    assert "rules_check" not in out and called == []
    assert "然后调一次 check_rules" in out["next_step"]


def test_commit_skips_inline_rules_when_more_than_one_wave(monkeypatch):
    """D-232 W5 修订(ROC1.0 审查): 篇数超过 CHECK_RULES_WORKERS(一波判不完)就不起内联 —— 5 篇起至少两波, 必然越过
    6.5 秒软截止, 在途的 Jev 照样计费、内联结果却整份丢弃, 随后单独调 check_rules 再付一次。资格查询和 check_rules 都不调,
    回包不挂 rules_check, next_step 保留单独调用的提示。"""
    from tests.test_check_rules import _synthetic_drafts
    _stub_judge(monkeypatch)
    probed, called = [], []
    monkeypatch.setattr(core, "_has_compiled_rules_for", lambda *a, **k: probed.append(1) or True)
    monkeypatch.setattr(core, "check_rules", lambda *a, **k: called.append(1) or {"status": "checked", "summary": {}})
    n = core.CHECK_RULES_WORKERS + 1
    c = _client()
    out = core.commit_drafts(c, PROJ, _synthetic_drafts(n), user_id=ME)
    assert out["written"] == n and len(out["check_rules_version_ids"]) == n
    assert called == [] and probed == [], "超过一波不起内联, 不发任何付费判定"
    assert "rules_check" not in out
    assert "然后调一次 check_rules" in out["next_step"]


def test_commit_still_inlines_a_full_single_wave(monkeypatch):
    """恰好一波(= CHECK_RULES_WORKERS 篇)仍内联, 原有 1~4 篇的行为不变。"""
    from tests.test_check_rules import _synthetic_drafts
    _stub_judge(monkeypatch)
    monkeypatch.setattr(core, "_has_compiled_rules_for", lambda *a, **k: True)
    seen = []

    def fake_check_rules(client, project_id, version_ids, **kw):
        seen.append(list(version_ids))
        return {"project_id": project_id, "status": "checked", "summary": {"not_finished": 0, "must_fix": 0},
                "versions": [], "rules": {}}
    monkeypatch.setattr(core, "check_rules", fake_check_rules)
    monkeypatch.setattr(core.calllog, "submit_row", lambda row: True)
    n = core.CHECK_RULES_WORKERS
    out = core.commit_drafts(_client(), PROJ, _synthetic_drafts(n), user_id=ME)
    assert len(seen) == 1 and seen[0] == out["check_rules_version_ids"] and len(seen[0]) == n
    assert out["rules_check"]["status"] == "checked"
    assert "无需再单独调用 check_rules" in out["next_step"]


# ══════════════════════════════════════════════════════════════════════
# W6: flywheel-outcomes Cohort 统计
# ══════════════════════════════════════════════════════════════════════

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
P1 = "11111111-0000-4000-8000-000000000001"
P2 = "22222222-0000-4000-8000-000000000002"
OWNER = "aaaaaaaa-0000-4000-8000-000000000009"


def _iso_days_ago(n: int) -> str:
    return (NOW - timedelta(days=n)).isoformat()


def _fw_client():
    def mem(pid, i, severity="soft"):
        return {"id": f"{pid}-m{i}", "project_id": pid, "scope": "project", "user_id": OWNER,
                "content": f"规则{i}", "severity": severity, "status": "confirmed", "memory_type": "rule",
                "rule_kind": None, "rule_payload": None, "muted_until": None, "frequency": 1}
    memories = [mem(P1, 0, "hard"), mem(P1, 1)] + [mem(P2, i) for i in range(36)]
    return FakeClient(rows={
        "projects": [
            {"id": P1, "name": "项目甲", "brand": "品牌甲", "owner_id": OWNER, "default_params": "{}"},
            {"id": P2, "name": "项目乙", "brand": "品牌乙", "owner_id": OWNER, "default_params": "{}"},
        ],
        "batches": [
            {"id": "b-cur1", "project_id": P1, "created_at": _iso_days_ago(2), "params": {}},
            {"id": "b-cur2", "project_id": P1, "created_at": _iso_days_ago(1), "params": {}},
            {"id": "b-cur-ing", "project_id": P1, "created_at": _iso_days_ago(1),
             "params": {"source": "ingest"}},
            {"id": "b-m1", "project_id": P1, "created_at": _iso_days_ago(10),
             "params": {"flywheel_arm": "patterns"}},
            {"id": "b-m2", "project_id": P2, "created_at": _iso_days_ago(8),
             "params": {"flywheel_arm": "explore"}},
            {"id": "b-m-old", "project_id": P1, "created_at": _iso_days_ago(40), "params": {}},
        ],
        "items": [
            {"id": "it-c1", "batch_id": "b-cur1"}, {"id": "it-c2", "batch_id": "b-cur2"},
            {"id": "it-ci", "batch_id": "b-cur-ing"},
            {"id": "it-m1", "batch_id": "b-m1"}, {"id": "it-m2", "batch_id": "b-m1"},
            {"id": "it-m3", "batch_id": "b-m2"},
            {"id": "it-old", "batch_id": "b-m-old"},
        ],
        "versions": [
            {"id": "v-c1", "item_id": "it-c1", "version_num": 1, "created_at": _iso_days_ago(2)},
            {"id": "v-c2", "item_id": "it-c2", "version_num": 2, "created_at": _iso_days_ago(1)},
            {"id": "v-ci", "item_id": "it-ci", "version_num": 1, "created_at": _iso_days_ago(1)},
            {"id": "v-m1", "item_id": "it-m1", "version_num": 1, "created_at": _iso_days_ago(10),
             "body": "甲" * 100},
            {"id": "v-m2", "item_id": "it-m2", "version_num": 1, "created_at": _iso_days_ago(10),
             "body": "甲" * 60 + "乙" * 40},
            {"id": "v-m3", "item_id": "it-m3", "version_num": 1, "created_at": _iso_days_ago(8),
             "body": "甲" * 100},
            {"id": "v-old", "item_id": "it-old", "version_num": 1, "created_at": _iso_days_ago(40)},
        ],
        "batch_metrics": [
            {"id": "cm1", "project_id": P1, "created_at": _iso_days_ago(2),
             "counters": {"written": 2, "rejected": 1},
             "meta": {"mode": "deskcore_commit", "batch_id": "b-cur1",
                      "judge": [{"status": "ok", "passed": True, "score": 100},
                                {"status": "ok", "passed": False, "score": 75}]}},
            {"id": "cm2", "project_id": P1, "created_at": _iso_days_ago(1),
             "counters": {"written": 1, "rejected": 0},
             "meta": {"mode": "deskcore_commit", "batch_id": "b-cur2",
                      "judge": [{"status": "ok", "passed": True, "score": 100}]}},
            {"id": "cd1", "project_id": P1, "created_at": _iso_days_ago(2),
             "meta": {"mode": "tool_call", "tool": "check_drafts",
                      "check": {"total": 4, "pass": 3, "warn": 1, "reject": 0}}},
            {"id": "cr1", "project_id": P1, "created_at": _iso_days_ago(2),
             "meta": {"mode": "tool_call", "tool": "check_rules", "rules": {"status": "checked", "must_fix": 0}}},
            {"id": "cr2", "project_id": P1, "created_at": _iso_days_ago(1),
             "meta": {"mode": "tool_call", "tool": "check_rules", "rules": {"status": "checked", "must_fix": 2}}},
            {"id": "cm-m1", "project_id": P1, "created_at": _iso_days_ago(10),
             "meta": {"mode": "deskcore_commit", "batch_id": "b-m1", "context": {"v": 2, "level": "full"}}},
            {"id": "cm-m2", "project_id": P2, "created_at": _iso_days_ago(8),
             "meta": {"mode": "deskcore_commit", "batch_id": "b-m2"}},
        ],
        "memories": memories,
        "tv_note_links": [
            {"note_id": "n1", "version_id": "v-m1", "project_id": P1},
            {"note_id": "n2", "version_id": "v-m2", "project_id": P1},
            {"note_id": "n3", "version_id": "v-m3", "project_id": P2},
            {"note_id": "n4", "version_id": "v-m1", "project_id": P1},
        ],
        "tv_edit_diffs": [
            {"note_id": "n1", "changed": True, "draft_chars": 100, "published_chars": 95,
             "removed_count": 1, "added_count": 1, "edited_count": 0,
             "removed_sentences": ["壹贰叁肆伍陆柒捌玖拾"], "edited_sentences": []},        # 保留 0.90 → 轻改
            {"note_id": "n2", "changed": True, "draft_chars": 100, "published_chars": 60,
             "removed_count": 1, "added_count": 1, "edited_count": 0,
             "removed_sentences": ["甲" * 40], "edited_sentences": []},                     # 保留 0.60 → 重写
            {"note_id": "n3", "changed": False, "draft_chars": 100, "published_chars": 100,
             "removed_count": 0, "added_count": 0, "edited_count": 0,
             "removed_sentences": [], "edited_sentences": []},                              # 保留 1.0 → 轻改
        ],
        "truth_vault.notes": [
            {"note_id": "n1", "publish_time": _iso_days_ago(10), "impressions": 100,
             "comments_count": 10, "tier": "爆", "raw_content": "甲" * 90},
            {"note_id": "n2", "publish_time": _iso_days_ago(9), "impressions": 200,
             "comments_count": 10, "tier": "趴", "raw_content": "甲" * 60 + "丙" * 40},
            {"note_id": "n3", "publish_time": _iso_days_ago(6), "impressions": 999,
             "comments_count": 50, "tier": "大爆", "raw_content": "甲" * 100},                                        # 未满 7 天, 不进 T+7
            {"note_id": "n4", "publish_time": _iso_days_ago(10), "comments_count": 90,
             "tier": "趴", "raw_content": "甲" * 100},                                 # 缺曝光: 评论不进有效评论率分子
        ],
    })


def test_flywheel_outcomes_three_panels():
    out = flywheel_outcomes.flywheel_outcomes(_fw_client(), days=28, lag_days=7, now=NOW)
    cur = out["current"]
    assert cur["formal_batches"] == 2 and cur["formal_drafts"] == 2, "ingest 批不算"
    assert cur["first_round_dedup"] == {"checked": 4, "passed": 3, "warn": 1, "rejected": 0, "rate": 0.75}
    assert cur["general_judge"] == {"scored": 3, "passed": 2, "rate": 0.6667}
    assert cur["rules_zero_must_fix"] == {"checked": 2, "zero_must_fix": 1, "rate": 0.5, "incomplete": 0}
    assert cur["rework"] == {"versions": 2, "reworked": 1, "rate": 0.5}
    mat = out["mature"]
    assert mat["batches"] == 2 and mat["drafts"] == 3 and mat["matched_notes"] == 4
    ds = mat["diff_stats"]
    assert ds["with_diff"] == 3 and ds["median_retention"] == 0.9
    assert ds["light_edit_share"] == round(2 / 3, 4) and ds["heavy_rewrite_share"] == round(1 / 3, 4)
    by_card = mat["by_context_card"]
    assert by_card["ready"]["matched_notes"] == 3 and by_card["ready"]["median_retention"] == 0.75
    assert by_card["ready"]["light_edit_share"] == 0.5 and by_card["ready"]["heavy_rewrite_share"] == 0.5
    assert by_card["none"]["matched_notes"] == 1 and by_card["none"]["median_retention"] == 1.0
    by_pool = mat["by_rules_pool"]
    assert by_pool["le_35"]["matched_notes"] == 3 and by_pool["gt_35"]["matched_notes"] == 1
    assert mat["experiment_sample_health"]["batches_with_arm"] == {"patterns": 1, "explore": 1, "unknown": 0}
    assert "by_arm" not in mat["experiment_sample_health"], "W-62 冻结期不按臂拆业务效果"
    t7 = out["t7"]
    assert t7["notes"] == 3, "发布未满 7 天的 n3 不算; 缺曝光的 n4 仍算一篇已发布笔记"
    assert t7["median_impressions"] == 150
    assert t7["effective_comment_rate"] == round(20 / 300, 4), "缺曝光那篇的 90 条评论不能只进分子"
    assert t7["comments_total"] == 110 and t7["high_tier_notes"] == 1 and t7["high_tier_share"] == round(1 / 3, 4)
    text = flywheel_outcomes.format_flywheel_outcomes(out)
    assert "当期交付质量" in text and "成熟窗口 Cohort" in text and "发布满 7 天表现" in text
    for word in ("项目甲", "项目乙", "品牌甲", "品牌乙"):
        assert word not in text
    assert out["errors"] == []


def test_flywheel_outcomes_survives_missing_tables():
    c = FakeClient(rows={"batches": [], "items": [], "versions": [], "batch_metrics": [],
                         "tv_note_links": [], "tv_edit_diffs": [], "truth_vault.notes": []})
    out = flywheel_outcomes.flywheel_outcomes(c, days=28, lag_days=7, now=NOW)
    assert out["current"]["formal_batches"] == 0 and out["mature"]["matched_notes"] == 0
    assert out["t7"]["notes"] == 0
    assert "缺少" not in json.dumps(out, ensure_ascii=False)


def test_flywheel_current_revision_on_old_batch_counts_as_draft_and_rework():
    c = _fw_client()
    c.rows["batches"].append({"id": "b-old2", "project_id": P1, "created_at": _iso_days_ago(20), "params": {}})
    c.rows["items"].append({"id": "it-r", "batch_id": "b-old2"})
    c.rows["versions"].append({"id": "v-r", "item_id": "it-r", "version_num": 2,
                               "created_at": _iso_days_ago(1)})
    out = flywheel_outcomes.flywheel_outcomes(c, days=28, lag_days=7, now=NOW)
    cur = out["current"]
    assert cur["formal_batches"] == 2, "老批次不算新批"
    assert cur["formal_drafts"] == 3, "今天对老批次的改稿版本要算当期新存稿"
    assert cur["rework"] == {"versions": 3, "reworked": 2, "rate": round(2 / 3, 4)}


def test_retention_uses_complete_texts_not_previews_or_lengths():
    """Codex P2: 600 字原稿删 250 字 → 保留率约 0.5833, 改动 41.67% 属大幅重写; 等长改写一半内容 → 保留率约 0.5 也是大幅重写,
    不能因为 draft_chars == published_chars 当成 100% 保留。"""
    row = {"draft_chars": 600, "published_chars": 350, "changed": True,
           "removed_count": 1, "removed_sentences": ["甲" * 80], "edited_sentences": []}
    r = flywheel_outcomes._retention_ratio(row, "甲" * 350 + "乙" * 250, "甲" * 350)
    assert abs(r - round(350 / 600, 4)) < 0.01
    assert (1.0 - r) >= flywheel_outcomes.HEAVY_REWRITE_AT
    same_len = {"draft_chars": 600, "published_chars": 600, "changed": True,
                "removed_count": 1, "removed_sentences": ["甲" * 80], "edited_sentences": []}
    r2 = flywheel_outcomes._retention_ratio(same_len, "甲" * 300 + "乙" * 300, "甲" * 300 + "丙" * 300)
    assert r2 == 0.5 and (1.0 - r2) >= flywheel_outcomes.HEAVY_REWRITE_AT
    assert flywheel_outcomes._retention_ratio(row, None, None) is None, "拿不到完整正文就不算, 不拿预览或长度顶替"


def test_incomplete_rule_checks_are_not_counted_as_zero_hard_violation_passes():
    c = FakeClient(rows={
        "batches": [], "items": [], "versions": [], "tv_note_links": [], "tv_edit_diffs": [],
        "truth_vault.notes": [], "memories": [],
        "batch_metrics": [
            {"id": "ok1", "project_id": P1, "created_at": _iso_days_ago(1),
             "meta": {"mode": "tool_call", "tool": "check_rules",
                      "rules": {"status": "checked", "must_fix": 0, "not_finished": 0}}},
            {"id": "inc", "project_id": P1, "created_at": _iso_days_ago(1),
             "meta": {"mode": "tool_call", "tool": "check_rules",
                      "rules": {"status": "checked", "must_fix": 0, "not_finished": 5}}},
        ],
    })
    out = flywheel_outcomes.flywheel_outcomes(c, days=28, lag_days=7, now=NOW)
    assert out["current"]["rules_zero_must_fix"] == {"checked": 1, "zero_must_fix": 1, "rate": 1.0, "incomplete": 1}


def test_retention_repeated_sentence_with_prepended_text_is_not_zero():
    """Codex P2: autojunk=True 会把 >=200 字里高频重复的字当垃圾; 原稿整段保留只是前面加了开头应保持 100%。"""
    base = "今天分享我的日常护肤体验坚持温和清洁保湿防晒让皮肤保持舒适状态" * 10
    row = {"changed": True, "removed_sentences": [], "edited_sentences": []}
    r = flywheel_outcomes._retention_ratio(row, base, "新增开头" + base)
    assert r == 1.0, r


def test_first_round_dedup_rate_uses_check_drafts_log_not_commit_success():
    """Codex P2: 一批 check_drafts 10 篇全拒、重写后才存进去, 首轮查重直接通过率应是 0, 不是 100%。"""
    c = FakeClient(rows={
        "batches": [], "items": [], "versions": [], "tv_note_links": [], "tv_edit_diffs": [],
        "truth_vault.notes": [], "memories": [],
        "batch_metrics": [
            {"id": "cd", "project_id": P1, "created_at": _iso_days_ago(1),
             "meta": {"mode": "tool_call", "tool": "check_drafts",
                      "check": {"total": 10, "pass": 0, "warn": 0, "reject": 10}}},
            {"id": "cm", "project_id": P1, "created_at": _iso_days_ago(1),
             "counters": {"written": 10, "rejected": 0},
             "meta": {"mode": "deskcore_commit", "batch_id": "b", "judge": []}},
        ],
    })
    out = flywheel_outcomes.flywheel_outcomes(c, days=28, lag_days=7, now=NOW)
    assert out["current"]["first_round_dedup"] == {"checked": 10, "passed": 0, "warn": 0, "rejected": 10,
                                                   "rate": 0.0}


def test_flywheel_outcomes_text_denominators_and_caliber_labels():
    """D-235: 查重那一行的分母是 checked(原来取不存在的 submitted, 永远打印 None), 口径写明含重写后复查;
    评论率写明是平台总评论数、含我方铺评; W-62 那一行不再拿 flywheel_arm 的计数冒充。"""
    out = flywheel_outcomes.flywheel_outcomes(_fw_client(), days=28, lag_days=7, now=NOW)
    text = flywheel_outcomes.format_flywheel_outcomes(out)
    assert "查重单次调用通过率（含重写后复查）：75.0%（3/4）" in text
    assert "/None" not in text
    assert "平台总评论数/曝光，含我方铺评" in text and "含我方铺评" in out["t7"]["comment_rate_note"]
    assert "W-62 各组批次数" in text and "旧飞轮分臂 flywheel_arm 批次数" in text
    assert "W-62 样本健康度" not in text


def test_flywheel_w62_sample_health_counts_holdout_groups_not_flywheel_arm():
    """W-62 的组看 lesson_exposure.holdout(同 exposurereport.batch_class), 不看 flywheel_arm(D-116 的旧分臂);
    只由 record_edit 转正的批次不算进 W-62(同 store.report_exposure_batches)。只数批次, 不按组拆效果。"""
    c = _fw_client()

    def _b(bid, params):
        return {"id": bid, "project_id": P1, "created_at": _iso_days_ago(9),
                "params": {"source": "deskcore", **params}}
    c.rows["batches"] += [
        _b("w-give1", {"flywheel_arm": "explore", "lesson_exposure": {"cards": [], "holdout": {"group": "give"}}}),
        _b("w-give2", {"lesson_exposure": {"holdout": {"group": "give"}}}),
        _b("w-hold", {"flywheel_arm": "patterns", "lesson_exposure": {"holdout": {"group": "withhold"}}}),
        _b("w-mixed", {"lesson_exposure": {"holdout": {"group": "give", "mixed": True}}}),
        _b("w-unmapped", {"lesson_exposure": {"holdout": {"group": "unmapped"}}}),
        _b("w-null", {"lesson_exposure": None}),
        _b("w-before", {}),
        _b("w-edit", {"via": "record_edit"}),
    ]
    out = flywheel_outcomes.flywheel_outcomes(c, days=28, lag_days=7, now=NOW)
    health = out["mature"]["experiment_sample_health"]
    assert health["batches_by_w62_group"] == {"give": 2, "withhold": 1, "mixed": 1, "off": 0, "unmapped": 1,
                                              "unknown": 1, "before": 1}
    assert health["batches_with_arm"] == {"patterns": 2, "explore": 2, "unknown": 6}
    assert "by_arm" not in health and "by_group" not in health, "W-62 冻结期不按组拆业务效果"
    text = flywheel_outcomes.format_flywheel_outcomes(out)
    assert "give 2 / withhold 1 / mixed 1 / off 0 / unmapped 1 / unknown 1 / before 1" in text


def test_fetch_table_by_ids_keeps_paging_past_server_max_rows_clamp():
    """服务端 max-rows 比 _FETCH_PAGE 小时每页都是短页: 按短页收工会静默少算, 要翻到空页才停(同 store._paged)。"""
    rows = [{"id": f"it-{i:02d}", "batch_id": "b1"} for i in range(7)]
    c = FakeClient(rows={"items": rows}, max_rows=3)
    got = flywheel_outcomes._fetch_table_by_ids(c, "items", "id, batch_id", "batch_id", ["b1"])
    assert sorted(r["id"] for r in got) == [r["id"] for r in rows]


@pytest.mark.parametrize("boom, drafts, err", [
    ("items", None, "mature_versions"),
    ("tv_note_links", 3, "tv_note_links"),
])
def test_flywheel_mature_read_failure_reports_none_not_zero(boom, drafts, err):
    """读挂了的篇数报 None(文本 n/a), 不报 0 —— 0 篇会被读成这段时间没人写稿, 和末尾「未伪造 0」自相矛盾。"""
    class _Boom(FakeClient):
        def _execute(self, q):
            if q.table_name == boom:
                raise RuntimeError("PostgREST 502")
            return super()._execute(q)
    out = flywheel_outcomes.flywheel_outcomes(_Boom(rows=_fw_client().rows), days=28, lag_days=7, now=NOW)
    mat = out["mature"]
    assert err in out["errors"]
    assert mat["drafts"] == drafts and mat["matched_notes"] is None
    text = flywheel_outcomes.format_flywheel_outcomes(out)
    line = next(ln for ln in text.splitlines() if ln.startswith("- 存稿批数"))
    assert "已匹配发布篇数：n/a" in line and "None" not in line


def test_inline_rules_success_keeps_unminted_warning_and_limits_scope(monkeypatch):
    from tests.test_deskcore_commit_judge import BODY_B
    _stub_judge(monkeypatch)
    monkeypatch.setattr(core, "_has_compiled_rules_for", lambda *a, **k: True)
    real_mint = store.mint_draft_identity

    def half_mint(sb, project_id, user_id, tactic, entries, **kw):
        ok = real_mint(sb, project_id, user_id, tactic, entries[:1], **kw)
        return {"batch_id": ok["batch_id"], "versions": ok["versions"],
                "error": "RuntimeError: 第二条 versions 插不进去"}
    monkeypatch.setattr(store, "mint_draft_identity", half_mint)
    monkeypatch.setattr(core, "check_rules",
                        lambda client, project_id, version_ids, **kw: {
                            "project_id": project_id, "status": "checked",
                            "summary": {"not_finished": 0, "must_fix": 0}, "versions": [], "rules": {}})
    c = _client()
    out = core.commit_drafts(c, PROJ, [{"title": "甲", "body": BODY_A},
                                       {"title": "乙", "body": BODY_B}], user_id=ME)
    assert out["written"] == 2 and len(out["version_ids"]) == 1 and out["rules_check"]
    nxt = out["next_step"]
    assert "无需再单独调用 check_rules" in nxt and "然后调一次 check_rules" not in nxt
    assert "另有 1 篇新稿底稿没建成" in nxt and "不能说这几篇守住了规则" in nxt, "内联成功不能删掉没建成底稿那些篇的提醒"
