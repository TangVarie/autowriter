"""Task G（《执行手册》按业务任务整链计时与离线配对重放契约）纯函数单元测试。

验证点：
  1. 可轮换不可逆任务代号：同周期同授权同项目稳定串联，跨周期或淘汰旧盐后彻底失联，不含任何原始标识；
  2. 脱敏契约与角色隔离：剥离正文、完整 UUID、飞书长标识、URL 与密钥前缀；public_demo 与运营实测严格分离；
  3. 分母与截尾规则：失败和超时进入分母，未完成单列并输出截至窗口末尾的右截尾时长；无关联时禁加两个中位数；
  4. 五条业务链（写作交付、运营双宽保存、巡查与入库、各币种单位实扣、成熟结果分轨）护栏齐全；
  5. 收益比较与 P2 放行线：>=30 对冷暖分列、按项目或北京日成组重采样置信区间、输出等价优先、组合版净变化入账。
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from deskcore import taskbaseline as tb


def test_module_is_pure_stdlib_and_reads_no_env_vars():
    """遵守 D-153 与只读隔离：模块不读取任何环境变量、不发起网络或数据库调用。"""
    src_path = Path(inspect.getsourcefile(tb))
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    env_refs = [
        ast.unparse(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr in ("environ", "getenv")
    ]
    assert env_refs == []
    banned_imports = {"os", "socket", "urllib", "httpx", "requests", "supabase", "anthropic"}
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported.isdisjoint(banned_imports)


def test_rotating_task_id_stability_rotation_and_irreversibility():
    ring = tb.EphemeralSaltRing(max_epochs=2)
    tid_a1 = tb.rotating_task_id(
        auth_scope="writer_role_alpha",
        project_scope="ANSHEN_phase1",
        rotation_epoch="2026-12-13",
        task_seq=1,
        ring=ring,
    )
    tid_a2 = tb.rotating_task_id(
        auth_scope="writer_role_alpha",
        project_scope="ANSHEN_phase1",
        rotation_epoch="2026-12-13",
        task_seq=1,
        ring=ring,
    )
    assert tb.is_valid_task_id(tid_a1)
    assert tid_a1 == tid_a2
    assert "ANSHEN" not in tid_a1 and "alpha" not in tid_a1

    # 不同授权主体、不同项目、不同轮换周期必须产生互不相同的代号
    tid_other_auth = tb.rotating_task_id(
        auth_scope="writer_role_beta",
        project_scope="ANSHEN_phase1",
        rotation_epoch="2026-12-13",
        task_seq=1,
        ring=ring,
    )
    tid_next_day = tb.rotating_task_id(
        auth_scope="writer_role_alpha",
        project_scope="ANSHEN_phase1",
        rotation_epoch="2026-12-14",
        task_seq=1,
        ring=ring,
    )
    assert len({tid_a1, tid_other_auth, tid_next_day}) == 3

    # 主动轮换销毁旧周期盐后，旧周期同输入亦不可复现原代号
    assert ring.rotate_out("2026-12-13") is True
    tid_after_purge = tb.rotating_task_id(
        auth_scope="writer_role_alpha",
        project_scope="ANSHEN_phase1",
        rotation_epoch="2026-12-13",
        task_seq=1,
        ring=ring,
    )
    assert tid_after_purge != tid_a1

    # 容量淘汰：max_epochs=2，当前队列为 (2026-12-14, 2026-12-13)，写入第 3 个周期自动逐出最早的 2026-12-14
    tb.rotating_task_id(auth_scope="u", project_scope="p", rotation_epoch="2026-12-15", ring=ring)
    assert ring.active_epochs() == ("2026-12-13", "2026-12-15")

    with pytest.raises(ValueError):
        tb.rotating_task_id(auth_scope="", project_scope="p", rotation_epoch="2026-12-13")
    with pytest.raises(ValueError):
        tb.rotating_task_id(auth_scope="u", project_scope="p", rotation_epoch="2026-12-13", salt="short")


def test_sanitize_meta_strips_prose_uuids_feishu_ids_and_secrets():
    # 动态构造待拦截样本，确保测试源码自身亦不含任何字面量 UUID 或飞书令牌
    synthetic_uuid = "-".join(["1" * 8, "2" * 4, "3" * 4, "4" * 4, "5" * 12])
    synthetic_app = "bas" + "cn" + "A1B2C3D4E5F6"
    synthetic_tbl = "tbl" + "Z9Y8X7W6V5U4"
    synthetic_rec = "rec" + "M1N2O3P4Q5R6"
    synthetic_key = "sk-" + "secretkeyvalue12345"

    dirty = {
        "ok_code": "ANSHEN_phase1",
        "ok_count": 12,
        "ok_flag": True,
        "draft_body": "这是一段不该进入统计日志的原稿正文。",
        "raw_uuid": synthetic_uuid,
        "feishu_app": synthetic_app,
        "feishu_tbl": synthetic_tbl,
        "feishu_rec": synthetic_rec,
        "api_secret": synthetic_key,
        "endpoint_url": "https://internal.invalid/path",
        "中文键": 99,
    }
    cleaned = tb.sanitize_meta(dirty)
    assert cleaned == {
        "ok_code": "ANSHEN_phase1",
        "ok_count": 12,
        "ok_flag": True,
    }


def test_dsh_8192_truncation_hard_rule_survival():
    short_reply = "P0_HARD_RULE_A\n常规简报\nRISK_GUARD_B"
    res_short = tb.check_dsh_truncation(short_reply, ["P0_HARD_RULE_A", "RISK_GUARD_B"])
    assert res_short["over_8192"] is False
    assert res_short["hard_rule_survival_rate"] == 1.0

    # 头尾保留区内的硬规则 100% 存活，落在中间被裁区域则准确检出缺失
    long_safe = "P0_HARD_RULE_A\n" + ("x" * 9000) + "\nRISK_GUARD_TAIL"
    res_safe = tb.check_dsh_truncation(long_safe, ["P0_HARD_RULE_A", "RISK_GUARD_TAIL"])
    assert res_safe["over_8192"] is True
    assert res_safe["hard_rule_survival_rate"] == 1.0

    long_dropped = ("x" * 5000) + "MIDDLE_HARD_RULE" + ("y" * 5000)
    res_dropped = tb.check_dsh_truncation(long_dropped, ["MIDDLE_HARD_RULE"])
    assert res_dropped["over_8192"] is True
    assert res_dropped["hard_rule_survival_rate"] == 0.0


def test_unlinked_tools_forbid_adding_medians_and_keep_censored_separate():
    rows = [
        {"tool": "open_project", "role_domain": "writer", "status": "ok", "duration_ms": 5800, "censored": False},
        {"tool": "open_project", "role_domain": "writer", "status": "timeout", "duration_ms": 18200, "censored": False},
        {"tool": "open_project", "role_domain": "writer", "status": "unfinished", "duration_ms": 25000, "censored": True},
        {"tool": "commit_drafts", "role_domain": "writer", "status": "ok", "duration_ms": 5400, "censored": False},
        # 公开演示流量必须从业务分母剔除
        {"tool": "open_project", "role_domain": "public_demo", "status": "ok", "duration_ms": 100, "censored": False},
    ]
    summary = tb.summarize_unlinked_tools(rows)
    assert summary["linked"] is False
    assert summary["can_sum_medians"] is False
    assert summary["public_demo_excluded"] == 1
    # timeout 进入分母（denominator_n == 2），unfinished 单列并报截尾时长
    op = summary["tools"]["open_project"]
    assert op["denominator_n"] == 2
    assert op["ok_n"] == 1 and op["timeout_n"] == 1
    assert op["unfinished_n"] == 1
    assert op["unfinished_censored_ms"]["p50"] == 25000.0

    with pytest.raises(ValueError, match="禁止将各工具中位数直接相加"):
        tb.sum_tool_medians_guard(
            {k: v["duration_ms"] for k, v in summary["tools"].items()},
            linked=False,
        )


def test_chain1_writing_delivery_includes_failures_censored_and_w62_guardrails():
    salt = "unit_test_fixed_salt_16b"
    t1 = tb.rotating_task_id(auth_scope="w1", project_scope="P01", rotation_epoch="2026-12-13", task_seq=1, salt=salt)
    t2 = tb.rotating_task_id(auth_scope="w1", project_scope="P01", rotation_epoch="2026-12-13", task_seq=2, salt=salt)
    t3 = tb.rotating_task_id(auth_scope="w1", project_scope="P02", rotation_epoch="2026-12-13", task_seq=3, salt=salt)
    t_demo = tb.rotating_task_id(auth_scope="demo", project_scope="P01", rotation_epoch="2026-12-13", task_seq=9, salt=salt)

    base_ts = 1765598400000  # 2026-12-13T12:00:00+08:00
    ev_ok = tb.build_task_event(
        task_id=t1, chain="writing_delivery", version="cb26df1", client_type="dsh_plugin",
        role_domain="writer", cache_state="cold", started_at_ms=base_ts, completed_at_ms=base_ts + 11500,
        status="ok", upstream_attempts=3, experiment_arm="exploit", w62_group="give",
        project_cluster="P01",
        metrics={"borrow_status": "borrowed", "cards_shown": 4, "followup_borrow": False,
                 "over_8192": True, "hard_rule_intact": True, "rule_missed": 0, "adopted": True},
    )
    ev_timeout = tb.build_task_event(
        task_id=t2, chain="writing_delivery", version="cb26df1", client_type="dsh_plugin",
        role_domain="writer", cache_state="warm", started_at_ms=base_ts, completed_at_ms=base_ts + 18900,
        status="timeout", upstream_attempts=2, experiment_arm="exploit", w62_group="withhold",
        project_cluster="P01",
        metrics={"borrow_status": "timeout", "cards_shown": 0, "followup_borrow": True,
                 "over_8192": False, "hard_rule_intact": True, "rule_missed": 1, "adopted": False},
    )
    ev_unfinished = tb.build_task_event(
        task_id=t3, chain="writing_delivery", version="cb26df1", client_type="workbuddy",
        role_domain="writer", cache_state="cold", started_at_ms=base_ts, window_end_ms=base_ts + 45000,
        status="unfinished", upstream_attempts=1, experiment_arm="explore", w62_group="give",
        project_cluster="P02",
        metrics={"borrow_status": "borrowed", "cards_shown": 3},
    )
    ev_demo = tb.build_task_event(
        task_id=t_demo, chain="writing_delivery", version="cb26df1", client_type="dsh_plugin",
        role_domain="public_demo", cache_state="warm", started_at_ms=base_ts, completed_at_ms=base_ts + 50,
    )

    rep = tb.summarize_writing_chain([ev_ok, ev_timeout, ev_unfinished, ev_demo])
    assert rep["public_demo_excluded"] == 1
    assert rep["denominator_total"] == 3
    assert rep["completed_or_failed_n"] == 2
    assert rep["ok_n"] == 1 and rep["failed_or_timeout_n"] == 1
    assert rep["unfinished_n"] == 1
    assert rep["unfinished_censored_ms"]["p50"] == 45000.0
    assert rep["guardrails"]["followup_borrow_n"] == 1
    assert rep["guardrails"]["explicit_timeout_n"] == 1
    assert rep["guardrails"]["over_8192_n"] == 1
    assert rep["guardrails"]["hard_rule_survival_rate"] == 1.0
    assert rep["guardrails"]["rule_leak_n"] == 1
    assert rep["guardrails"]["adopted_n"] == 1
    assert rep["guardrails"]["w62_group_breakdown"] == {"give": 2, "withhold": 1}
    assert rep["p95_online_promotion_ready"] is False


def test_chains_2_3_4_5_guardrails_and_dedup():
    salt = "unit_test_fixed_salt_16b"
    base_ts = 1765598400000
    # 链 2: 桌面 1366 与窄屏 390 分列
    ops_events = [
        tb.build_task_event(
            task_id=tb.rotating_task_id(auth_scope="o1", project_scope="P01", rotation_epoch="d1", task_seq=vp, salt=salt),
            chain="ops_dual_save", version="05f258d", client_type=vp, role_domain="ops",
            cache_state="cold", started_at_ms=base_ts, completed_at_ms=base_ts + (320 if vp == "desktop_1366" else 390),
            metrics={"refill_count": 1, "duplicate_submits": 0, "cross_project_leaks": 0,
                     "stale_version_seen": 1, "max_long_task_ms": 104},
        )
        for vp in ("desktop_1366", "mobile_390")
    ]
    ops_rep = tb.summarize_ops_chain(ops_events)
    assert set(ops_rep["by_viewport"].keys()) == {"desktop_1366", "mobile_390"}
    assert ops_rep["by_viewport"]["desktop_1366"]["refill_count"] == 1
    assert ops_rep["by_viewport"]["mobile_390"]["stale_version_seen"] == 1

    # 链 3: 巡查与入库三段计时 + 残缺表与积压护栏
    patrol_ev = tb.build_task_event(
        task_id=tb.rotating_task_id(auth_scope="p1", project_scope="P01", rotation_epoch="d1", task_seq=1, salt=salt),
        chain="patrol_ingest", version="05f258d", client_type="server_job", role_domain="patrol",
        cache_state="cold", started_at_ms=base_ts, completed_at_ms=base_ts + 1200,
        data_valid_at_ms=base_ts + 1150,
        metrics={
            "due_to_valid_obs_ms": 3600000,
            "pub_to_first_seen_ms": 7200000,
            "todo_to_annotated_ms": 1806000,
            "oldest_wait_hours": 32.0,
            "incomplete_tables": 1,
            "channel_faults": 1,
            "gone_posts": 2,
            "checked_posts": 100,
            "version_consistent": True,
            "retries": 3,
            "backlog_stage": "feature_pass",
            "backlog_items": 24,
        },
    )
    patrol_rep = tb.summarize_patrol_ingest_chain([patrol_ev])
    assert patrol_rep["subchains_ms"]["todo_to_annotated_ms"]["p50"] == 1806000.0
    assert patrol_rep["guardrails"]["oldest_wait_hours"] == 32.0
    assert patrol_rep["guardrails"]["incomplete_tables_n"] == 1
    assert patrol_rep["guardrails"]["invalidation_rate"] == 0.02

    # 链 4: 费用分币种独立按业务产出归一、明确免单不计实扣、共享账户余额差只计一次、同笔禁重复分摊
    ledger = [
        {"entry_id": "jev_free_64", "currency": "USD", "cost_class": "explicit_free",
         "outcome_bucket": "unallocated", "upstream_attempts": 64, "amount_minor": 0,
         "shared_account_delta_key": "tikhub_w50", "shared_delta_minor": 0},
        {"entry_id": "lc_obs_1", "currency": "CNY", "cost_class": "confirmed_spend",
         "outcome_bucket": "valid_observations", "upstream_attempts": 693, "amount_minor": 498960,
         "shared_account_delta_key": "tikhub_cny_w50", "shared_delta_minor": 550000},
        {"entry_id": "jev_ext_cny", "currency": "CNY", "cost_class": "unknown_pending",
         "outcome_bucket": "unallocated", "upstream_attempts": 3, "amount_minor": 2160,
         "shared_account_delta_key": "tikhub_cny_w50", "shared_delta_minor": 550000},
        {"entry_id": "jev_comments_1", "currency": "USD", "cost_class": "confirmed_spend",
         "outcome_bucket": "completed_comment_groups", "upstream_attempts": 118, "amount_minor": 23600},
    ]
    spend_rep = tb.summarize_spend_chain(
        ledger,
        adopted_drafts=20,
        valid_observations=693,
        completed_comment_groups=118,
        unallocated_cloud_minor={"CNY": 1000000},
    )
    assert spend_rep["explicit_free_attempts_by_currency"]["USD"] == 64
    assert spend_rep["confirmed_spend_minor_by_bucket"]["unallocated"].get("USD", 0) == 0
    # 共享账户余额差 55.00 元在 LC 与 Jev 两处出现，去重后只计一次 550000
    assert spend_rep["shared_vendor_balance_delta_minor_deduped"]["CNY"] == 550000
    assert spend_rep["unit_confirmed_cost_major"]["valid_observations"]["CNY"] == 0.072
    assert spend_rep["unit_confirmed_cost_major"]["completed_comment_groups"]["USD"] == 0.02

    with pytest.raises(ValueError, match="禁止重复分摊"):
        tb.summarize_spend_chain(
            [ledger[1], ledger[1]],
            adopted_drafts=1, valid_observations=1, completed_comment_groups=1,
        )

    # 链 5: 流量与产品承接分轨，蓝词只作代理信号
    outcomes = [
        {"goal_track": "traffic", "adopted": True, "published": True, "paid_boost": True,
         "mature_window": True, "hit_tier": True, "blue_word_hit": True, "edited": True},
        {"goal_track": "conversion", "adopted": True, "published": True, "paid_boost": False,
         "mature_window": True, "verified_inquiry": True, "blue_word_hit": True, "withdrawn": False},
        {"goal_track": "traffic", "role_domain": "public_demo", "adopted": True, "published": True, "mature_window": True},
    ]
    out_rep = tb.summarize_outcome_chain(outcomes)
    assert out_rep["public_demo_excluded"] == 1
    assert out_rep["by_goal_track"]["traffic"]["mature_hit_n"] == 1
    assert out_rep["by_goal_track"]["traffic"]["verified_inquiry_n"] is None
    assert out_rep["by_goal_track"]["conversion"]["verified_inquiry_n"] == 1
    assert out_rep["by_goal_track"]["conversion"]["blue_word_proxy"]["proxy_only"] is True


def test_paired_replays_30_pairs_cluster_bootstrap_and_p2_gates():
    # 构造 36 对（6 项目 × 6 天）冷/暖配对重放：候选 P95 稳定优化 > 20%，输出完全一致
    base_evs = []
    cand_evs = []
    for idx in range(36):
        proj = f"P0{(idx % 6) + 1}"
        day = f"2026-12-{(idx // 6) + 7:02d}"
        for cs, b_ms, c_ms in (("cold", 100.0 + (idx % 6) * 5.0, 68.0 + (idx % 6) * 3.0),
                               ("warm", 40.0 + (idx % 6) * 2.0, 26.0 + (idx % 6) * 1.2)):
            pair_id = f"pair_{idx:02d}"
            base_evs.append({
                "pair_id": pair_id, "cache_state": cs, "project_cluster": proj, "beijing_day": day,
                "duration_ms": b_ms, "output_digest": f"sha_{pair_id}", "cost_class": "none", "amount_minor": 0,
            })
            cand_evs.append({
                "pair_id": pair_id, "cache_state": cs, "project_cluster": proj, "beijing_day": day,
                "duration_ms": c_ms, "output_digest": f"sha_{pair_id}", "cost_class": "none", "amount_minor": 0,
            })

    good = tb.compare_paired_replays(base_evs, cand_evs, cluster_key="project_cluster")
    assert good["meets_min_30_pairs"] is True
    assert good["output_parity"] is True
    assert good["decision"] == "eligible_for_scoped_review"
    assert good["by_cache"]["cold"]["p95"]["stable_improvement"] is True

    # 反例 1: 任一输出摘要不一致 → 立即停止
    broken_cand = [dict(e) for e in cand_evs]
    broken_cand[0]["output_digest"] = "sha_drifted"
    bad_parity = tb.compare_paired_replays(base_evs, broken_cand)
    assert bad_parity["output_parity"] is False
    assert bad_parity["decision"] == "stop_correctness_mismatch"

    # 反例 2: 无关路径 P95 恶化 > 5% → 暂停排查
    regressed = tb.compare_paired_replays(
        base_evs, cand_evs, unrelated_p95_rel_changes={"/board": 0.062},
    )
    assert regressed["decision"] == "pause_unrelated_regression"

    # 反例 3: 配对数不足 30 对 → 样本不足维持原状
    short_b = [e for e in base_evs if int(e["pair_id"].split("_")[1]) < 15]
    short_c = [e for e in cand_evs if int(e["pair_id"].split("_")[1]) < 15]
    short_rep = tb.compare_paired_replays(short_b, short_c)
    assert short_rep["meets_min_30_pairs"] is False
    assert short_rep["decision"] == "insufficient_sample_keep_baseline"

    # 窗口结构与组合版净变化入账
    win_short = tb.check_beijing_window(
        [f"2026-12-{d:02d}" for d in range(6, 13)],
        [f"2026-12-{d:02d}" for d in range(13, 20)],
        comparable_tasks_n=35,
    )
    assert win_short["full_7_beijing_days"] is True
    assert win_short["same_weekday_structure"] is True
    assert win_short["p95_promotion_eligible"] is False
    assert win_short["action_if_ineligible"] == "extend_window_and_report_ci"

    prog = tb.evaluate_variant_progression(
        baseline_total=411.36,
        single_factor_totals={"reuse_posts": 165.75, "reuse_reminder": 12.21},
        combined_total=11.80,
    )
    assert prog["booked_net_delta"] == round(11.80 - 411.36, 4)
    assert prog["overlap_adjustment"] != 0.0


def test_stitch_deskcore_writing_tasks_reuses_batch_metrics_and_handles_ambiguity():
    t0 = 1765598400  # 2026-12-13 12:00:00+08:00 (epoch sec)
    rows = [
        # 1. 无歧义完整会话：open_project(超时) → borrow_lessons(补借成功) → deskcore_commit(采用) → check_rules
        {
            "user_id": "writer_alpha", "project_id": "PROJ_A",
            "phase_ms": {"total": 17600},
            "meta": {
                "mode": "tool_call", "tool": "open_project", "called_at": t0, "outcome": "ok",
                "reply_chars": 10500, "client_mark": {"app": "dsh_plugin"},
                "w62": {"g": "give"}, "lessons": {"st": "timeout", "n": 0},
            },
        },
        {
            "user_id": "writer_alpha", "project_id": "PROJ_A",
            "phase_ms": {"total": 3800},
            "meta": {
                "mode": "tool_call", "tool": "borrow_lessons", "called_at": t0 + 25, "outcome": "ok",
                "lessons": {"st": "borrowed", "n": 4},
            },
        },
        {
            "user_id": "writer_alpha", "project_id": "PROJ_A",
            "phase_ms": {"total": 5400}, "counters": {"written": 2},
            "meta": {"mode": "deskcore_commit", "called_at": t0 + 180, "batch_id": "batch_01", "flywheel_arm": "exploit"},
        },
        {
            "user_id": "writer_alpha", "project_id": "PROJ_A",
            "phase_ms": {"total": 1600},
            "meta": {"mode": "tool_call", "tool": "check_rules", "called_at": t0 + 190, "rules": {"must_fix": 0, "unjudged": 0}},
        },
        # 2. 未完成右截尾会话：open_project 后直至窗口结束未提交（且模拟 12 月 9 日前无 lessons 字段的旧留痕行）
        {
            "user_id": "writer_beta", "project_id": "PROJ_B",
            "phase_ms": {"total": 5200},
            "meta": {"mode": "tool_call", "tool": "open_project", "called_at": t0 + 100, "outcome": "ok", "reply_chars": 6000},
        },
        # 3. 同身份同项目并发重开（无 task_id 消歧）：拒绝强行拼接，自动退回按工具独立统计
        {
            "user_id": "shared_team", "project_id": "PROJ_C",
            "phase_ms": {"total": 5000},
            "meta": {"mode": "tool_call", "tool": "open_project", "called_at": t0 + 10, "outcome": "ok"},
        },
        {
            "user_id": "shared_team", "project_id": "PROJ_C",
            "phase_ms": {"total": 6000},
            "meta": {"mode": "tool_call", "tool": "open_project", "called_at": t0 + 20, "outcome": "ok"},
        },
    ]

    out = tb.stitch_deskcore_writing_tasks(
        rows,
        window_end_ms=(t0 + 600) * 1000,
        adopted_batch_ids={"batch_01"},
        version="cb26df1",
        salt="fixed_stitch_test_salt",
    )
    assert out["ambiguous_scope_count"] == 1
    chain = out["stitched_chain"]
    assert chain is not None
    assert chain["denominator_total"] == 2
    assert chain["ok_n"] == 1
    assert chain["unfinished_n"] == 1
    assert chain["unfinished_censored_ms"]["p50"] == 500000.0
    assert chain["guardrails"]["followup_borrow_n"] == 1
    assert chain["guardrails"]["missing_borrow_status_n"] == 1
    assert chain["guardrails"]["adopted_n"] == 1
    assert chain["guardrails"]["cards_exposed_tasks_n"] == 1
    assert out["unlinked_fallback"]["can_sum_medians"] is False
    assert out["unlinked_fallback"]["tools"]["open_project"]["denominator_n"] == 2


def test_explicit_task_id_resolves_concurrent_same_scope_sessions():
    salt = "explicit_tid_test_salt_16b"
    tid_1 = tb.rotating_task_id(auth_scope="team", project_scope="PROJ_C", rotation_epoch="2026-12-13", task_seq=1, salt=salt)
    tid_2 = tb.rotating_task_id(auth_scope="team", project_scope="PROJ_C", rotation_epoch="2026-12-13", task_seq=2, salt=salt)
    t0 = 1765598400
    rows = [
        {"user_id": "team", "project_id": "PROJ_C", "phase_ms": {"total": 4100},
         "meta": {"mode": "tool_call", "tool": "open_project", "called_at": t0, "task_id": tid_1,
                  "w62": {"g": "withhold"}, "lessons": {"st": "withheld", "n": 0}}},
        {"user_id": "team", "project_id": "PROJ_C", "phase_ms": {"total": 5200},
         "meta": {"mode": "tool_call", "tool": "open_project", "called_at": t0 + 5, "task_id": tid_2,
                  "w62": {"g": "withhold"}, "lessons": {"st": "withheld", "n": 0}}},
        {"user_id": "team", "project_id": "PROJ_C", "phase_ms": {"total": 3100}, "counters": {"written": 1},
         "meta": {"mode": "deskcore_commit", "called_at": t0 + 30, "task_id": tid_2, "batch_id": "b2"}},
        {"user_id": "team", "project_id": "PROJ_C", "phase_ms": {"total": 3300}, "counters": {"written": 1},
         "meta": {"mode": "deskcore_commit", "called_at": t0 + 40, "task_id": tid_1, "batch_id": "b1"}},
    ]
    out = tb.stitch_deskcore_writing_tasks(rows, window_end_ms=(t0 + 100) * 1000, adopted_batch_ids={"b1", "b2"})
    assert out["ambiguous_scope_count"] == 0
    assert out["stitched_chain"]["ok_n"] == 2
    assert out["stitched_chain"]["guardrails"]["adopted_n"] == 2


def test_unstable_ci_keeps_baseline_while_cost_drop_allows_scoped_review():
    # 场景 A: 均值微降但项目间方差极大（置信区间跨 0）→ 维持原状 keep_baseline
    base_noisy, cand_noisy = [], []
    for idx in range(36):
        proj = f"P0{(idx % 6) + 1}"
        day = f"2026-12-{(idx // 6) + 7:02d}"
        # 3 个项目变快、3 个项目变慢，成组重采样跨 0
        delta = -35.0 if (idx % 2 == 0) else 30.0
        for cs in ("cold", "warm"):
            pid = f"n_{idx:02d}"
            base_noisy.append({"pair_id": pid, "cache_state": cs, "project_cluster": proj, "beijing_day": day,
                               "duration_ms": 100.0, "output_digest": pid, "cost_class": "none", "amount_minor": 0})
            cand_noisy.append({"pair_id": pid, "cache_state": cs, "project_cluster": proj, "beijing_day": day,
                               "duration_ms": 100.0 + delta, "output_digest": pid, "cost_class": "none", "amount_minor": 0})
    noisy_rep = tb.compare_paired_replays(base_noisy, cand_noisy, cluster_key="beijing_day")
    assert noisy_rep["decision"] == "keep_baseline"

    # 场景 B: 耗时不变（P95 降幅 0%），但已确认实扣成本下降 >= 10% 且输出完全一致 → eligible_for_scoped_review
    base_cost, cand_cost = [], []
    for idx in range(36):
        proj = f"P0{(idx % 6) + 1}"
        day = f"2026-12-{(idx // 6) + 7:02d}"
        for cs in ("cold", "warm"):
            pid = f"c_{idx:02d}"
            base_cost.append({"pair_id": pid, "cache_state": cs, "project_cluster": proj, "beijing_day": day,
                              "duration_ms": 80.0, "output_digest": pid, "cost_class": "confirmed_spend", "amount_minor": 1000})
            cand_cost.append({"pair_id": pid, "cache_state": cs, "project_cluster": proj, "beijing_day": day,
                              "duration_ms": 80.0, "output_digest": pid, "cost_class": "confirmed_spend", "amount_minor": 850})
    cost_rep = tb.compare_paired_replays(base_cost, cand_cost)
    assert cost_rep["confirmed_cost_minor"]["rel_change"] == -0.15
    assert cost_rep["decision"] == "eligible_for_scoped_review"


def test_paired_replays_reject_missing_digests_and_withhold_pending_costs():
    # 反例 A: 双方均省略或留空 output_digest 时，即使耗时下降 > 30% 也必须拒绝判定等价
    base_no_dg, cand_no_dg = [], []
    for idx in range(36):
        proj = f"P0{(idx % 6) + 1}"
        day = f"2026-12-{(idx // 6) + 7:02d}"
        for cs in ("cold", "warm"):
            pid = f"nd_{idx:02d}"
            base_no_dg.append({"pair_id": pid, "cache_state": cs, "project_cluster": proj, "beijing_day": day,
                               "duration_ms": 100.0})
            cand_no_dg.append({"pair_id": pid, "cache_state": cs, "project_cluster": proj, "beijing_day": day,
                               "duration_ms": 60.0})
    no_dg_rep = tb.compare_paired_replays(base_no_dg, cand_no_dg)
    assert no_dg_rep["output_parity"] is False
    assert len(no_dg_rep["missing_digest_pairs"]) == 72
    assert no_dg_rep["decision"] == "stop_correctness_mismatch"

    # 反例 B: 基线为 confirmed_spend 而候选为 unknown_pending（待核）时，不得当成零花费节省放行
    base_conf, cand_pend = [], []
    for idx in range(36):
        proj = f"P0{(idx % 6) + 1}"
        day = f"2026-12-{(idx // 6) + 7:02d}"
        for cs in ("cold", "warm"):
            pid = f"pc_{idx:02d}"
            base_conf.append({"pair_id": pid, "cache_state": cs, "project_cluster": proj, "beijing_day": day,
                              "duration_ms": 80.0, "output_digest": pid,
                              "cost_class": "confirmed_spend", "currency": "CNY", "amount_minor": 1000})
            cand_pend.append({"pair_id": pid, "cache_state": cs, "project_cluster": proj, "beijing_day": day,
                              "duration_ms": 80.0, "output_digest": pid,
                              "cost_class": "unknown_pending", "currency": "CNY", "amount_minor": 1000})
    pend_rep = tb.compare_paired_replays(base_conf, cand_pend)
    assert pend_rep["output_parity"] is True
    assert pend_rep["cost_complete"] is False
    assert pend_rep["confirmed_cost_minor"]["rel_change"] is None
    assert pend_rep["pending_cost_minor"]["candidate_pending_n"] == 72
    assert pend_rep["decision"] == "keep_baseline"

    # 反例 C: 跨币种混入或 none 携带非零金额亦视为费用口径不完整
    cand_usd = [dict(e, cost_class="confirmed_spend", currency="USD", amount_minor=500) for e in cand_pend]
    mixed_cur_rep = tb.compare_paired_replays(base_conf, cand_usd)
    assert mixed_cur_rep["cost_complete"] is False
    assert mixed_cur_rep["decision"] == "keep_baseline"


def test_check_beijing_window_requires_candidate_continuity():
    baseline_7 = [f"2026-12-{d:02d}" for d in range(7, 14)]
    scattered_same_weekdays = [
        "2026-12-14",  # Mon
        "2026-12-22",  # Tue
        "2026-12-30",  # Wed
        "2027-01-07",  # Thu
        "2027-01-15",  # Fri
        "2027-01-23",  # Sat
        "2027-01-31",  # Sun
    ]
    bad_win = tb.check_beijing_window(baseline_7, scattered_same_weekdays, comparable_tasks_n=120)
    assert bad_win["same_weekday_structure"] is True
    assert bad_win["baseline_contiguous_7_days"] is True
    assert bad_win["candidate_contiguous_7_days"] is False
    assert bad_win["full_7_beijing_days"] is False
    assert bad_win["p95_promotion_eligible"] is False
    assert bad_win["action_if_ineligible"] == "extend_window_and_report_ci"

    good_win = tb.check_beijing_window(
        baseline_7,
        [f"2026-12-{d:02d}" for d in range(14, 21)],
        comparable_tasks_n=120,
    )
    assert good_win["full_7_beijing_days"] is True
    assert good_win["p95_promotion_eligible"] is True


def test_stitch_normalizes_created_at_and_reconciles_commit_telemetry_pairs():
    # 模拟真实 batch_metrics 行：
    #   · open_project 走 calllog (meta.called_at = 1765598400 = 2026-12-13T04:00:00Z)
    #   · deskcore_commit 仅带行级 created_at（无 meta.called_at、无 started_at_ms）
    #   · 同时在场景 2 提供对应的 calllog commit_drafts 行（counters 为空且整秒 called_at 早于 created_at - total）
    t0 = 1797134400  # 2026-12-13T04:00:00Z
    rows_only_detail = [
        {
            "user_id": "writer_real_1", "project_id": "PROJ_R1",
            "phase_ms": {"total": 4200},
            "created_at": "2026-12-13T04:00:04.500000+00:00",
            "meta": {
                "mode": "tool_call", "tool": "open_project", "called_at": t0, "outcome": "ok",
                "w62": {"g": "give"}, "lessons": {"st": "borrowed", "n": 3},
            },
        },
        {
            "user_id": "writer_real_1", "project_id": "PROJ_R1",
            "phase_ms": {"total": 5412, "dedup": 900, "commit": 3100, "judge": 1412},
            "counters": {"drafts": 2, "written": 2, "rejected": 0},
            "created_at": "2026-12-13 04:03:05.412+00",
            "meta": {
                "mode": "deskcore_commit", "batch_id": "batch_real_1", "flywheel_arm": "exploit",
                "flywheel_lessons": {"borrows": 1, "shown": 3, "shown_max": 3, "status": "borrowed"},
            },
        },
    ]
    out_detail = tb.stitch_deskcore_writing_tasks(
        rows_only_detail,
        window_end_ms=(t0 + 600) * 1000,
        adopted_batch_ids={"batch_real_1"},
        version="cb26df1",
        salt="real_schema_test_salt_16b",
    )
    assert out_detail["stitched_chain"]["ok_n"] == 1
    assert out_detail["stitched_chain"]["unfinished_n"] == 0
    assert out_detail["stitched_chain"]["guardrails"]["adopted_n"] == 1
    assert out_detail["stitched_events"][0]["duration_ms"] == 185412

    # 场景 2: 同时给出 calllog 的 commit_drafts 行（counters={}、called_at=t0+180）与 deskcore_commit 明细行
    rows_paired = [
        rows_only_detail[0],
        {
            "user_id": "writer_real_1", "project_id": "PROJ_R1",
            "phase_ms": {"total": 5430},
            "counters": {},
            "created_at": "2026-12-13T04:03:05.500Z",
            "meta": {
                "mode": "tool_call", "tool": "commit_drafts", "called_at": t0 + 180,
                "outcome": "ok", "elapsed_ms": 5430,
            },
        },
        rows_only_detail[1],
    ]
    out_paired = tb.stitch_deskcore_writing_tasks(
        rows_paired,
        window_end_ms=(t0 + 600) * 1000,
        adopted_batch_ids={"batch_real_1"},
        version="cb26df1",
        salt="real_schema_test_salt_16b",
    )
    ev = out_paired["stitched_events"][0]
    assert ev["status"] == "ok"
    assert ev["upstream_attempts"] == 2  # open_project + 单次合并后的 commit_drafts，不重复计数
    assert ev["metrics"]["adopted"] is True
    assert ev["experiment_arm"] == "exploit"


def test_cost_savings_gate_requires_cluster_bootstrap_stability():
    # 1 个项目成本从 10,000 降至 0，其余 5 个项目从 100 升至 200：总成本大幅下降但按项目成组重采样跨 0（ci_high > 0）→ keep_baseline
    base_skew, cand_skew = [], []
    for idx in range(36):
        p_num = (idx % 6) + 1
        proj = f"P0{p_num}"
        day = f"2026-12-{(idx // 6) + 7:02d}"
        b_amt = 10000 if p_num == 1 else 100
        c_amt = 0 if p_num == 1 else 200
        for cs in ("cold", "warm"):
            pid = f"sk_{idx:02d}"
            base_skew.append({"pair_id": pid, "cache_state": cs, "project_cluster": proj, "beijing_day": day,
                              "duration_ms": 80.0, "output_digest": pid,
                              "cost_class": "confirmed_spend", "currency": "CNY", "amount_minor": b_amt})
            cand_skew.append({"pair_id": pid, "cache_state": cs, "project_cluster": proj, "beijing_day": day,
                              "duration_ms": 80.0, "output_digest": pid,
                              "cost_class": "confirmed_spend", "currency": "CNY", "amount_minor": c_amt})
    rep = tb.compare_paired_replays(base_skew, cand_skew, cluster_key="project_cluster")
    assert rep["confirmed_cost_minor"]["rel_change"] < -0.10
    assert rep["confirmed_cost_minor"]["stable_improvement"] is False
    assert rep["confirmed_cost_minor"]["ci_high"] >= 0.0
    assert rep["decision"] == "keep_baseline"


def test_stitch_excludes_unrelated_post_commit_calls_and_expires_ambiguous_scopes():
    t0 = 1797134400  # Day 1: 2026-12-13T04:00:00Z
    day2 = t0 + 24 * 3600  # Day 2 (+24h > 12h max_session_gap_ms)
    rows = [
        # 场景 A: open_project(0s) -> commit_drafts(30s, 耗时 1s) -> my_rules(3600s, 耗时 1s)
        # 无关工具 my_rules 不得把交稿完成耗时从 31s 拉长到 3601s
        {
            "user_id": "writer_u1", "project_id": "PROJ_X",
            "phase_ms": {"total": 2000},
            "meta": {"mode": "tool_call", "tool": "open_project", "called_at": t0, "outcome": "ok",
                     "lessons": {"st": "borrowed", "n": 2}},
        },
        {
            "user_id": "writer_u1", "project_id": "PROJ_X",
            "phase_ms": {"total": 1000}, "counters": {"written": 1},
            "meta": {"mode": "deskcore_commit", "called_at": t0 + 30, "batch_id": "bx1"},
        },
        {
            "user_id": "writer_u1", "project_id": "PROJ_X",
            "phase_ms": {"total": 1000},
            "meta": {"mode": "tool_call", "tool": "my_rules", "called_at": t0 + 3600, "outcome": "ok"},
        },
        # 场景 B: Day 1 同一身份同一项目出现并发重开歧义，但 Day 2 (>12h) 独立开项目并交稿必须正常恢复串联
        {
            "user_id": "shared_team", "project_id": "PROJ_Y",
            "phase_ms": {"total": 3000},
            "meta": {"mode": "tool_call", "tool": "open_project", "called_at": t0 + 10, "outcome": "ok"},
        },
        {
            "user_id": "shared_team", "project_id": "PROJ_Y",
            "phase_ms": {"total": 3500},
            "meta": {"mode": "tool_call", "tool": "open_project", "called_at": t0 + 20, "outcome": "ok"},
        },
        {
            "user_id": "shared_team", "project_id": "PROJ_Y",
            "phase_ms": {"total": 4000},
            "meta": {"mode": "tool_call", "tool": "open_project", "called_at": day2, "outcome": "ok",
                     "lessons": {"st": "borrowed", "n": 3}},
        },
        {
            "user_id": "shared_team", "project_id": "PROJ_Y",
            "phase_ms": {"total": 2500}, "counters": {"written": 2},
            "meta": {"mode": "deskcore_commit", "called_at": day2 + 60, "batch_id": "by2"},
        },
    ]
    out = tb.stitch_deskcore_writing_tasks(
        rows,
        window_end_ms=(day2 + 600) * 1000,
        adopted_batch_ids={"bx1", "by2"},
        version="cb26df1",
        salt="round2_codex_test_salt_16",
    )
    assert out["ambiguous_scope_count"] == 1
    assert out["stitched_chain"]["ok_n"] == 2
    by_dur = sorted(ev["duration_ms"] for ev in out["stitched_events"])
    assert by_dur == [31000, 62500]  # 绝非 3,601,000 ms，且 Day 2 的 62,500 ms 成功串联
    assert out["unlinked_fallback"]["tools"]["my_rules"]["denominator_n"] == 1
    assert out["unlinked_fallback"]["tools"]["open_project"]["denominator_n"] == 2




