"""deskcore/flywheel_outcomes.py — 飞轮业务结果 Cohort 统计(D-232 W6, 只读, 0 模型调用)。

发布有 ~5 天时间差, 拿当周新存稿直接算「发布回流率 / 客户改稿率」会失真:
  1. 当期交付质量面板(近 7 天新存稿, 无时间差): 正式存稿批数/篇数、查重单次调用通过率(含重写后复查, 见
     _check_drafts_tool_rows)、Jev 通用评分一次通过率、规则检查零硬伤(0 must_fix)一次通过率、带 replaces_version_id
     改稿返工率;
  2. 成熟窗口回流与客户修改率面板(默认 T-21 ~ T-7 存稿的成熟 Cohort, --lag-days 7): 关联 tv_note_links 与
     tv_edit_diffs, 输出已匹配发布篇数、原稿正文保留率中位数、轻度微调占比(<15%) vs 大幅重写占比(>=40%),
     并按「写作时是否有 ready 背景卡」与「活跃规则池规模(<=35 vs >35)」分组对照; W-62 两组(北京日单双号, 看
     params.lesson_exposure.holdout, 同 exposurereport.batch_class)只报各组批次数, 在 2027-02-08 冻结到期前绝不按组拆解
     业务效果; 更早的飞轮分臂(params.flywheel_arm, patterns / explore, D-116)不是 W-62, 另列批次数;
  3. 发布后 T+7 业务表现面板: 对已匹配且发布满 7 天的笔记, 汇总曝光(impressions)中位数、有效评论率与高表现档位
     (tier 爆 / 大爆)篇数。⚠️ 有效评论率的分子是 truth_vault.notes.comments_count, 即平台总评论数, 含我方铺评,
     不是读者评论(读者侧数据 1.0 没接)。

输出只有整数、比例、中位数、固定的分组词和短日期, 不含任何姓名、品牌、正文或规则原文。
"""

from __future__ import annotations

import difflib
import json
import logging
from datetime import datetime, timedelta, timezone

import db

from . import exposurereport
from . import fingerprint as fp
from . import store, tvlink

logger = logging.getLogger("deskcore.flywheel_outcomes")

CURRENT_WINDOW_DAYS = 7
MATURE_WINDOW_DAYS = 14
RULES_POOL_SPLIT = 35
LIGHT_EDIT_BELOW = 0.15
HEAVY_REWRITE_AT = 0.40
T7_MIN_AGE_DAYS = 7


def _ts(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        ts = db.parse_ts(value)
        if ts is None:
            return None
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    except Exception:                                   # noqa: BLE001
        return None


def _parse_obj(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            got = json.loads(raw)
        except ValueError:
            return {}
        return got if isinstance(got, dict) else {}
    return {}


def _pct(n, d):
    return round(n / d, 4) if d else None


def _median(values):
    xs = sorted(v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool))
    if not xs:
        return None
    mid = len(xs) // 2
    if len(xs) % 2:
        return round(float(xs[mid]), 4)
    return round((xs[mid - 1] + xs[mid]) / 2.0, 4)


def _int_or_none(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v)
    return None


def _fetch_batches(sb, start: datetime, end: datetime):
    try:
        rows = list(store._paged(lambda off, lim: (
            sb.table("batches").select("id, project_id, created_at, params")
              .gte("created_at", start.isoformat()).order("id").range(off, off + lim - 1))))
    except Exception as exc:                            # noqa: BLE001
        logger.warning("flywheel_outcomes: batches unreadable (%s)", type(exc).__name__)
        return None
    out = []
    for r in rows:
        ts = _ts(r.get("created_at"))
        if ts is not None and (ts < start or ts > end):
            continue
        params = _parse_obj(r.get("params"))
        if str(params.get("source") or "") == "ingest":
            continue
        bid = str(r.get("id") or "")
        pid = str(r.get("project_id") or "")
        if bid and pid:
            out.append({"id": bid, "project_id": pid, "params": params})
    return out


_FETCH_PAGE = 500


def _fetch_table_by_ids(sb, table: str, cols: str, key: str, ids, *, schema: str | None = None,
                        order_col: str = "id"):
    """按 key 分块 in_ 读表; 每块内部再按 order_col 翻页(Codex review P2: 100 个 batch × 20 篇会超过服务端
    1000 行上限, 单次 execute 会静默截断; 任何一块读挂了回 None, 调用方标读数失败而不是按残缺数据算)。
    翻页走 store._paged: 拿到空页才停、offset 按实收行数前进 —— 服务端 max-rows 比 _FETCH_PAGE 小时每页都是短页,
    按短页收工会静默少算(见 store._paged 的说明)。"""
    ids = sorted({str(i) for i in (ids or ()) if i})
    if not ids:
        return []
    rows = []
    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]

        def _q(off, lim, chunk=chunk):
            q = sb.schema(schema).table(table) if schema else sb.table(table)
            return q.select(cols).in_(key, chunk).order(order_col).range(off, off + lim - 1)
        try:
            rows.extend(store._paged(_q, page=_FETCH_PAGE))
        except Exception as exc:                        # noqa: BLE001
            logger.warning("flywheel_outcomes: %s.%s unreadable (%s)", schema or "autowriter", table,
                           type(exc).__name__)
            return None
    return rows


def _batch_versions(sb, batches: list[dict]):
    batch_map = {b["id"]: b["project_id"] for b in batches}
    if not batch_map:
        return []
    items = _fetch_table_by_ids(sb, "items", "id, batch_id", "batch_id", list(batch_map), order_col="id")
    if items is None:
        return None
    item_batch = {}
    for it in items:
        iid, bid = str(it.get("id") or ""), str(it.get("batch_id") or "")
        if iid and bid:
            item_batch[iid] = bid
    versions = _fetch_table_by_ids(sb, "versions", "id, item_id, version_num, created_at", "item_id",
                                   list(item_batch), order_col="id")
    if versions is None:
        return None
    out = []
    for v in versions:
        iid = str(v.get("item_id") or "")
        bid = item_batch.get(iid)
        if not bid or bid not in batch_map:
            continue
        out.append({"id": str(v.get("id") or ""), "item_id": iid,
                    "version_num": _int_or_none(v.get("version_num")) or 1,
                    "batch_id": bid, "project_id": batch_map[bid]})
    return out


def _current_versions(sb, start: datetime, end: datetime):
    """近 7 天新存/改稿的版本本身(按 versions.created_at, Codex review P2): replaces_version_id 改稿是在旧 batch 的
    原 item 上加一版, 只按 batch.created_at 选会漏掉今天对老批次的改稿。返回与 _batch_versions 同形状(已排除 ingest
    批), 读挂了回 None。"""
    try:
        rows = list(store._paged(lambda off, lim: (
            sb.table("versions").select("id, item_id, version_num, created_at")
              .gte("created_at", start.isoformat()).order("id").range(off, off + lim - 1))))
    except Exception as exc:                            # noqa: BLE001
        logger.warning("flywheel_outcomes: current versions unreadable (%s)", type(exc).__name__)
        return None
    kept = []
    for v in rows:
        ts = _ts(v.get("created_at"))
        if ts is not None and (ts < start or ts > end):
            continue
        kept.append(v)
    item_ids = sorted({str(v.get("item_id") or "") for v in kept if v.get("item_id")})
    items = _fetch_table_by_ids(sb, "items", "id, batch_id", "id", item_ids, order_col="id") if item_ids else []
    if items is None:
        return None
    item_batch = {str(it.get("id")): str(it.get("batch_id")) for it in items
                  if it.get("id") and it.get("batch_id")}
    batch_ids = sorted(set(item_batch.values()))
    batches = (_fetch_table_by_ids(sb, "batches", "id, project_id, params", "id", batch_ids, order_col="id")
               if batch_ids else [])
    if batches is None:
        return None
    batch_info: dict[str, tuple[str, bool]] = {}
    for b in batches:
        bid = str(b.get("id") or "")
        pid = str(b.get("project_id") or "")
        params = _parse_obj(b.get("params"))
        ingest = str(params.get("source") or "") == "ingest"
        if bid and pid:
            batch_info[bid] = (pid, ingest)
    out = []
    for v in kept:
        iid = str(v.get("item_id") or "")
        bid = item_batch.get(iid)
        pid, ingest = batch_info.get(bid or "", ("", True))
        if not pid or ingest:
            continue
        out.append({"id": str(v.get("id") or ""), "item_id": iid,
                    "version_num": _int_or_none(v.get("version_num")) or 1,
                    "batch_id": bid, "project_id": pid})
    return out


def _commit_rows(sb, start: datetime, end: datetime):
    try:
        rows = list(store._paged(lambda off, lim: (
            sb.table("batch_metrics").select("id, project_id, created_at, counters, meta")
              .eq("meta->>mode", "deskcore_commit").gte("created_at", start.isoformat())
              .order("id").range(off, off + lim - 1))))
    except Exception as exc:                            # noqa: BLE001
        logger.warning("flywheel_outcomes: commit metrics unreadable (%s)", type(exc).__name__)
        return None
    out = []
    for r in rows:
        ts = _ts(r.get("created_at"))
        if ts is not None and (ts < start or ts > end):
            continue
        out.append({"project_id": str(r.get("project_id") or ""),
                    "counters": _parse_obj(r.get("counters")),
                    "meta": _parse_obj(r.get("meta"))})
    return out


def _check_rules_tool_rows(sb, start: datetime, end: datetime):
    try:
        rows = list(store._paged(lambda off, lim: (
            sb.table("batch_metrics").select("id, project_id, created_at, meta")
              .eq("meta->>mode", "tool_call").eq("meta->>tool", "check_rules")
              .gte("created_at", start.isoformat()).order("id").range(off, off + lim - 1))))
    except Exception as exc:                            # noqa: BLE001
        logger.warning("flywheel_outcomes: check_rules tool log unreadable (%s)", type(exc).__name__)
        return None
    out = []
    for r in rows:
        ts = _ts(r.get("created_at"))
        if ts is not None and (ts < start or ts > end):
            continue
        meta = _parse_obj(r.get("meta"))
        if not meta:
            continue
        out.append({"project_id": str(r.get("project_id") or ""), "meta": meta})
    return out


def _check_drafts_tool_rows(sb, start: datetime, end: datetime):
    """近窗口内 check_drafts 工具调用留痕(meta.mode='tool_call', meta.tool='check_drafts'), 取 meta.check 的
    total / pass / warn / reject 计数。查重通过率只看这里 —— 被拒后重写再存(甚至 100% 被拒)在 commit
    计数里看不出来(Codex review P2)。读挂了回 None。
    ⚠️ 口径: calllog 的 check 块不记轮次, 被拒后改写、再调一次 check_drafts 的那次复查也算进分子分母, 所以这是「查重单次
    调用通过率(含重写后复查)」, 比真正的首轮通过率偏高; 要首轮口径得让 calllog 记轮次(改留痕格式, 1.0 之后再做)。
    JSON 键 first_round_dedup 沿用旧名不改。"""
    try:
        rows = list(store._paged(lambda off, lim: (
            sb.table("batch_metrics").select("id, project_id, created_at, meta")
              .eq("meta->>mode", "tool_call").eq("meta->>tool", "check_drafts")
              .gte("created_at", start.isoformat()).order("id").range(off, off + lim - 1))))
    except Exception as exc:                            # noqa: BLE001
        logger.warning("flywheel_outcomes: check_drafts tool log unreadable (%s)", type(exc).__name__)
        return None
    out = []
    for r in rows:
        ts = _ts(r.get("created_at"))
        if ts is not None and (ts < start or ts > end):
            continue
        meta = _parse_obj(r.get("meta"))
        checker = meta.get("check") if isinstance(meta.get("check"), dict) else None
        if checker:
            out.append({"project_id": str(r.get("project_id") or ""), "check": checker})
    return out


def _retention_ratio(row: dict, draft_body=None, published_body=None):
    """一条 tv_edit_diffs + 完整正文 → 原稿正文保留率(0~1) 或 None。

    Codex review P2: 句子明细只存前 80 字预览、按字数比也不代表内容保留(等长改写会被误判成未改)。
    这里只用完整原稿 / 发布正文(versions.body 与 truth_vault.notes.raw_content 解析后的正文), 归一化后按
    SequenceMatcher(autojunk=False, 不把高频字当垃圾 — 重复句式不会被误判成零保留) 的匹配字符数 / 原稿字数算真正
    留下来的原稿内容; 拿不到完整正文就不算(不拿预览或长度顶替)。"""
    if not isinstance(draft_body, str) or not isinstance(published_body, str):
        return None
    a = fp.normalize(tvlink.strip_hashtags(draft_body))
    b = fp.normalize(tvlink.strip_hashtags(published_body))
    if not a:
        return None
    if a == b:
        return 1.0
    try:
        sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
        matched = sum(block.size for block in sm.get_matching_blocks())
        return round(max(0.0, min(1.0, matched / float(len(a)))), 4)
    except Exception:                                   # noqa: BLE001 — 算不出来不算, 不猜
        return None


def _diff_stats(rows: list[dict], bodies: dict[str, tuple[str, str]] | None = None):
    retentions = []
    for row in rows:
        nid = str(row.get("note_id") or "")
        draft_body, published_body = (bodies or {}).get(nid, (None, None))
        r = _retention_ratio(row, draft_body, published_body)
        if r is not None:
            retentions.append(r)
    n = len(retentions)
    if not n:
        return {"with_diff": 0, "median_retention": None, "light_edit_share": None,
                "heavy_rewrite_share": None, "light_edit_count": 0, "heavy_rewrite_count": 0}
    light = sum(1 for r in retentions if (1.0 - r) < LIGHT_EDIT_BELOW)
    heavy = sum(1 for r in retentions if (1.0 - r) >= HEAVY_REWRITE_AT)
    return {"with_diff": n, "median_retention": _median(retentions),
            "light_edit_share": _pct(light, n), "heavy_rewrite_share": _pct(heavy, n),
            "light_edit_count": light, "heavy_rewrite_count": heavy}


def flywheel_outcomes(sb, *, days: int = 28, lag_days: int = 7, now: datetime | None = None) -> dict:
    """只读 Cohort 统计主入口(见模块头)。任何一块读挂了只少那一块并记 error/warning, 不抛。"""
    days = max(1, int(days))
    lag_days = max(0, int(lag_days))
    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)

    current_days = min(CURRENT_WINDOW_DAYS, days)
    cur_start = now_dt - timedelta(days=current_days)
    mature_end = now_dt - timedelta(days=lag_days)
    mature_start = mature_end - timedelta(days=MATURE_WINDOW_DAYS)
    errors: list[str] = []

    # ── 一、当期交付质量(近 7 天新存稿, 无时间差) ─────────────────────────────
    cur_batches = _fetch_batches(sb, cur_start, now_dt)
    cur_versions = _current_versions(sb, cur_start, now_dt)
    commits = _commit_rows(sb, cur_start, now_dt)
    rule_logs = _check_rules_tool_rows(sb, cur_start, now_dt)
    check_logs = _check_drafts_tool_rows(sb, cur_start, now_dt)
    if cur_batches is None:
        errors.append("batches")
    if cur_versions is None:
        errors.append("versions")
    if commits is None:
        errors.append("commits")
    if rule_logs is None:
        errors.append("rules_log")
    if check_logs is None:
        errors.append("check_drafts_log")

    dedup_checked = dedup_passed = dedup_warn = dedup_rejected = 0
    for r in check_logs or []:
        checker = r.get("check") or {}
        total = _int_or_none(checker.get("total"))
        passed_n = _int_or_none(checker.get("pass"))
        if total is None or passed_n is None:
            continue
        dedup_checked += total
        dedup_passed += passed_n
        dedup_warn += _int_or_none(checker.get("warn")) or 0
        dedup_rejected += _int_or_none(checker.get("reject")) or 0
    judge_scored = judge_passed = 0
    for c in commits or []:
        meta = c.get("meta") or {}
        revised_known = "revised_version_ids" in meta
        revised_ids = {str(x) for x in (meta.get("revised_version_ids") or []) if x} if revised_known else set()
        # Codex review P2: 带 replaces_version_id 的改稿版本也会进判定; 首轮质量率要剔掉它们的评分。
        # 老指标行没有 revised_version_ids、只有 revised_item_ids: 分不清哪几篇是改稿, 整行不计(宁少不误)。
        skip_old_revisions = (not revised_known) and bool(meta.get("revised_item_ids"))
        for j in meta.get("judge") or []:
            if not isinstance(j, dict) or j.get("status") != "ok":
                continue
            if j.get("score") is None and j.get("passed") is None:
                continue
            vid = str(j.get("version_id") or "")
            if skip_old_revisions or (vid and vid in revised_ids):
                continue
            judge_scored += 1
            if j.get("passed") is True:
                judge_passed += 1
    rule_checked = rule_zero = rule_incomplete = 0
    for r in rule_logs or []:
        block = (r.get("meta") or {}).get("rules")
        if not isinstance(block, dict) or block.get("status") != "checked":
            continue
        must = _int_or_none(block.get("must_fix"))
        if must is None:
            continue
        # Codex review P2: 规则题没判完(not_finished>0)的 check 不算查过, 不能把「没查出来违规」当零硬伤通过。
        if (_int_or_none(block.get("not_finished")) or 0) > 0:
            rule_incomplete += 1
            continue
        rule_checked += 1
        if must == 0:
            rule_zero += 1
    rework_versions = sum(1 for v in (cur_versions or []) if v["version_num"] > 1)
    current = {
        "window_days": current_days, "since": cur_start.isoformat(), "until": now_dt.isoformat(),
        "formal_batches": len(cur_batches) if cur_batches is not None else None,
        "formal_drafts": len(cur_versions) if cur_versions is not None else None,
        # 键名沿用 first_round_dedup, 实际是「查重单次调用通过率(含重写后复查)」, 见 _check_drafts_tool_rows
        "first_round_dedup": {"checked": dedup_checked, "passed": dedup_passed, "warn": dedup_warn,
                              "rejected": dedup_rejected, "rate": _pct(dedup_passed, dedup_checked)},
        "general_judge": {"scored": judge_scored, "passed": judge_passed,
                          "rate": _pct(judge_passed, judge_scored)},
        "rules_zero_must_fix": {"checked": rule_checked, "zero_must_fix": rule_zero,
                                "rate": _pct(rule_zero, rule_checked), "incomplete": rule_incomplete},
        "rework": {"versions": len(cur_versions) if cur_versions is not None else None,
                   "reworked": rework_versions if cur_versions is not None else None,
                   "rate": _pct(rework_versions, len(cur_versions or [])) if cur_versions is not None else None},
    }

    # ── 二、成熟窗口 Cohort(默认 T-21 ~ T-7) ──────────────────────────────────
    mat_batches = _fetch_batches(sb, mature_start, mature_end)
    mat_versions = _batch_versions(sb, mat_batches) if mat_batches is not None else None
    if mat_batches is None:
        errors.append("mature_batches")
    if mat_versions is None:
        errors.append("mature_versions")
    # 读挂了的那几个数报 None(格式化成 n/a), 不报 0: 计算照旧用 [], 但「0 篇」会被读成这段时间没人写稿
    mat_versions_read = mat_versions is not None
    mat_versions = mat_versions or []
    mat_batch_ids = {b["id"] for b in (mat_batches or [])}
    ver_batch = {v["id"]: v for v in mat_versions}
    links = _fetch_table_by_ids(sb, "tv_note_links", "note_id, version_id, project_id", "version_id",
                                list(ver_batch), order_col="note_id") if ver_batch else []
    links_read = links is not None
    if links is None:
        errors.append("tv_note_links")
        links = []
    note_info: dict[str, dict] = {}
    for link in links:
        nid, vid = str(link.get("note_id") or ""), str(link.get("version_id") or "")
        if not nid or vid not in ver_batch or nid in note_info:
            continue
        note_info[nid] = {"version_id": vid, "batch_id": ver_batch[vid]["batch_id"],
                          "project_id": ver_batch[vid]["project_id"]}
    note_ids = sorted(note_info)
    diffs = _fetch_table_by_ids(
        sb, "tv_edit_diffs",
        "note_id, changed, title_changed, draft_chars, published_chars, removed_count, added_count, edited_count, "
        "removed_sentences, edited_sentences", "note_id", note_ids, order_col="note_id") if note_ids else []
    if diffs is None:
        errors.append("tv_edit_diffs")
        diffs = []
    diff_by_note = {str(d.get("note_id") or ""): d for d in diffs if d.get("note_id")}
    all_diff_rows = [diff_by_note[n] for n in note_ids if n in diff_by_note]

    # Codex review P2: 保留率按完整正文算 —— 原稿正文取 versions.body, 发布正文取 truth_vault.notes.raw_content;
    # 拿不到完整正文的篇不算(不拿截断预览或长度差顶替)。
    tv_notes = _fetch_table_by_ids(
        sb, "notes", "note_id, raw_content, publish_time, impressions, comments_count, tier", "note_id", note_ids,
        schema="truth_vault", order_col="note_id") if note_ids else []
    if tv_notes is None:
        errors.append("truth_vault.notes")
        tv_notes = []
    tv_raw = {str(n.get("note_id") or ""): n.get("raw_content") for n in tv_notes if n.get("note_id")}
    ver_ids = sorted(ver_batch)
    ver_rows = _fetch_table_by_ids(sb, "versions", "id, body", "id", ver_ids, order_col="id") if ver_ids else []
    if ver_rows is None:
        errors.append("versions_body")
        ver_rows = []
    ver_body = {str(v.get("id") or ""): v.get("body") for v in ver_rows if v.get("id")}
    note_bodies: dict[str, tuple[str, str]] = {}
    for nid in note_ids:
        vid = note_info[nid]["version_id"]
        draft_body = ver_body.get(vid)
        raw = tv_raw.get(nid)
        if isinstance(draft_body, str) and isinstance(raw, str):
            _, pub_body = tvlink.parse_raw(raw)
            note_bodies[nid] = (draft_body, pub_body)

    # 分组 1: 写作时是否有 ready 背景卡(批次的 commit 指标 meta.context; 找不到记 unknown)
    batch_card_group: dict[str, str] = {}
    mat_commits = _commit_rows(sb, mature_start, mature_end)
    if mat_commits is None:
        errors.append("mature_commits")
    else:
        for c in mat_commits:
            meta = c.get("meta") or {}
            bid = str(meta.get("batch_id") or "")
            if not bid or bid not in mat_batch_ids:
                continue
            ctx = meta.get("context")
            batch_card_group[bid] = "ready" if isinstance(ctx, dict) and ctx else "none"
    for b in mat_batches or []:
        batch_card_group.setdefault(b["id"], "unknown")

    # 分组 2: 活跃规则池规模(<=35 / >35; 用当前项目池作近似; 读不到记 unknown)
    project_pool_group: dict[str, str] = {}
    for pid in sorted({b["project_id"] for b in (mat_batches or [])}):
        try:
            proj = store.project_row(sb, pid) or {}
            owner = str(proj.get("owner_id") or "")
            if not owner:
                project_pool_group[pid] = "unknown"
                continue
            hard, soft = store.shared_memories(sb, pid, owner, team_id=owner, vectors=False)
            project_pool_group[pid] = "le_35" if (len(hard) + len(soft)) <= RULES_POOL_SPLIT else "gt_35"
        except Exception:                               # noqa: BLE001
            project_pool_group[pid] = "unknown"

    def _group_rows(group_of):
        buckets: dict[str, dict] = {}
        for nid in note_ids:
            info = note_info[nid]
            g = group_of(info)
            slot = buckets.setdefault(g, {"matched": 0, "rows": []})
            slot["matched"] += 1
            if nid in diff_by_note:
                slot["rows"].append(diff_by_note[nid])
        return {g: {"matched_notes": v["matched"], **_diff_stats(v["rows"], note_bodies)}
                for g, v in sorted(buckets.items())}

    by_card = _group_rows(lambda info: batch_card_group.get(info["batch_id"], "unknown"))
    by_pool = _group_rows(lambda info: project_pool_group.get(info["project_id"], "unknown"))
    # W-62 冻结期(至 2027-02-08): 只数各组批次数, 不按组拆业务效果。组看 params.lesson_exposure.holdout, 同
    # exposurereport.batch_class(lesson-exposure / W-62 周报的口径); 批次范围同 store.report_exposure_batches: 只数写作台建的,
    # 只由 record_edit 转正的(人写的字, 故意不记 lesson_exposure)不算。只读计数, 不碰分组和借卡。
    w62_counts = {c: 0 for c in exposurereport.W62_CLASSES}
    # 更早的飞轮分臂(params.flywheel_arm, patterns / explore, D-116)不是 W-62, 另列批次数
    arm_counts = {"patterns": 0, "explore": 0, "unknown": 0}
    for b in mat_batches or []:
        params = b.get("params") or {}
        arm = str(params.get("flywheel_arm") or "").lower()
        arm_counts[arm if arm in ("patterns", "explore") else "unknown"] += 1
        if params.get("source") == "deskcore" and params.get("via") != "record_edit":
            w62_counts[exposurereport.batch_class(params.get(store.SNAPSHOT_EXPOSURE_COL, "absent"))] += 1
    mature = {
        "lag_days": lag_days, "window_days": MATURE_WINDOW_DAYS,
        "since": mature_start.isoformat(), "until": mature_end.isoformat(),
        "batches": len(mat_batches) if mat_batches is not None else None,
        "drafts": len(mat_versions) if mat_versions_read else None,
        "matched_notes": len(note_ids) if (mat_versions_read and links_read) else None,
        "diff_stats": _diff_stats(all_diff_rows, note_bodies),
        "by_context_card": by_card,
        "by_rules_pool": by_pool,
        "experiment_sample_health": {"note": ("W-62 冻结至 2027-02-08, 只报各组批次数不按组拆效果; batches_with_arm 是"
                                              "更早的飞轮分臂(flywheel_arm, D-116), 不是 W-62"),
                                     "batches_by_w62_group": w62_counts,
                                     "batches_with_arm": arm_counts},
    }

    # ── 三、发布后 T+7 业务表现 ────────────────────────────────────────────────
    t7_cut = now_dt - timedelta(days=T7_MIN_AGE_DAYS)
    t7_notes = []
    for n in tv_notes:
        pt = _ts(n.get("publish_time"))
        if pt is None or pt > t7_cut:
            continue
        t7_notes.append(n)
    # Codex review P2: 有效评论率的分子分母必须同一批有可用曝光的笔记; 缺曝光的篇评论不计入这个比率
    paired = []
    for n in t7_notes:
        imp = _int_or_none(n.get("impressions"))
        if imp is None or imp < 0:
            continue
        cc = max(0, _int_or_none(n.get("comments_count")) or 0)
        paired.append((imp, cc))
    impressions = [imp for imp, _cc in paired]
    comments_paired = sum(cc for _imp, cc in paired)
    comments_total = sum(max(0, _int_or_none(n.get("comments_count")) or 0) for n in t7_notes)
    impressions_total = sum(impressions)
    high_tier = sum(1 for n in t7_notes if str(n.get("tier") or "") in store.HIT_TIERS)
    t7 = {
        "min_age_days": T7_MIN_AGE_DAYS,
        "notes": len(t7_notes),
        "notes_with_exposure": len(impressions),
        "median_impressions": _median(impressions),
        "effective_comment_rate": _pct(comments_paired, impressions_total) if impressions_total else None,
        "comment_rate_note": "分子是 truth_vault.notes.comments_count(平台总评论数, 含我方铺评), 不是读者评论",
        "comments_total": comments_total,
        "high_tier_notes": high_tier,
        "high_tier_share": _pct(high_tier, len(t7_notes)),
        "high_tier_labels": sorted(store.HIT_TIERS),
    }
    return {"days": days, "lag_days": lag_days, "as_of": now_dt.isoformat(), "errors": sorted(set(errors)),
            "current": current, "mature": mature, "t7": t7}


def format_flywheel_outcomes(result: dict) -> str:
    cur, mat, t7 = result.get("current") or {}, result.get("mature") or {}, result.get("t7") or {}

    def _r(v):
        return "n/a" if v is None else f"{v * 100:.1f}%"

    def _n(v):
        return "n/a" if v is None else v

    lines = [f"== 飞轮业务结果 Cohort 统计（只读，0 调用；截至 {str(result.get('as_of') or '')[:10]}）==",
             "",
             f"[一、当期交付质量（近 {cur.get('window_days')} 天新存稿，无时间差）]",
             f"- 正式存稿：{_n(cur.get('formal_batches'))} 批 / {_n(cur.get('formal_drafts'))} 篇",
             f"- 查重单次调用通过率（含重写后复查）：{_r((cur.get('first_round_dedup') or {}).get('rate'))}"
             f"（{ (cur.get('first_round_dedup') or {}).get('passed') }/{ (cur.get('first_round_dedup') or {}).get('checked') }）",
             f"- Jev 通用评分一次通过率：{_r((cur.get('general_judge') or {}).get('rate'))}"
             f"（{ (cur.get('general_judge') or {}).get('passed') }/{ (cur.get('general_judge') or {}).get('scored') }）",
             f"- 规则检查零硬伤（0 must_fix）一次通过率：{_r((cur.get('rules_zero_must_fix') or {}).get('rate'))}"
             f"（{ (cur.get('rules_zero_must_fix') or {}).get('zero_must_fix') }/{ (cur.get('rules_zero_must_fix') or {}).get('checked') }；"
             f"未判完不计 { (cur.get('rules_zero_must_fix') or {}).get('incomplete', 0) }）",
             f"- replaces_version_id 改稿返工率：{_r((cur.get('rework') or {}).get('rate'))}"
             f"（{ (cur.get('rework') or {}).get('reworked') }/{ (cur.get('rework') or {}).get('versions') }）",
             "",
             f"[二、成熟窗口 Cohort（距今 {mat.get('lag_days')}~{int(mat.get('lag_days') or 0) + int(mat.get('window_days') or 0)} 天存稿）]",
             f"- 存稿批数 / 篇数：{_n(mat.get('batches'))} / {_n(mat.get('drafts'))}；已匹配发布篇数：{_n(mat.get('matched_notes'))}",
             f"- 已算差异篇数：{(mat.get('diff_stats') or {}).get('with_diff')}；原稿正文保留率中位数：{(mat.get('diff_stats') or {}).get('median_retention')}",
             f"- 轻度微调占比（改动 <15%）：{_r((mat.get('diff_stats') or {}).get('light_edit_share'))}；"
             f"大幅重写占比（改动 >=40%）：{_r((mat.get('diff_stats') or {}).get('heavy_rewrite_share'))}"]
    for title, key in (("按写作时背景卡分组", "by_context_card"), ("按活跃规则池规模分组", "by_rules_pool")):
        groups = mat.get(key) or {}
        lines.append(f"  · {title}：")
        if not groups:
            lines.append("    （本窗口没有已算差异的匹配稿）")
        for g, st in groups.items():
            lines.append(f"    - {g}: 匹配 {st.get('matched_notes')} 篇，保留率中位 {st.get('median_retention')}，"
                         f"轻度 {_r(st.get('light_edit_share'))}，重写 {_r(st.get('heavy_rewrite_share'))}")
    health = mat.get("experiment_sample_health") or {}
    w62 = health.get("batches_by_w62_group") or {}
    arm = health.get("batches_with_arm") or {}
    lines.append("  · W-62 各组批次数（冻结至 2027-02-08，只报样本量，不按组拆效果）："
                 + (" / ".join(f"{g} {n}" for g, n in w62.items()) or "n/a"))
    lines.append("  · 旧飞轮分臂 flywheel_arm 批次数（D-116 的 patterns / explore，不是 W-62）："
                 + (" / ".join(f"{a} {n}" for a, n in arm.items()) or "n/a"))
    lines += ["",
              f"[三、发布满 {t7.get('min_age_days')} 天表现]",
              f"- 笔记数：{t7.get('notes')}（有曝光数 {t7.get('notes_with_exposure')}）；曝光中位数：{t7.get('median_impressions')}",
              f"- 有效评论率（平台总评论数/曝光，含我方铺评，不是读者评论）：{_r(t7.get('effective_comment_rate'))}；"
              f"高表现档位（{'/'.join(t7.get('high_tier_labels') or [])}）篇数：{t7.get('high_tier_notes')}"]
    if result.get("errors"):
        lines.append("")
        lines.append("部分读数失败（未伪造 0）：" + "、".join(result["errors"]))
    return "\n".join(lines)
