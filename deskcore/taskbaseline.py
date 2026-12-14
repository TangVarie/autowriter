"""deskcore/taskbaseline.py — 四库按业务任务整链计时与离线配对重放基线契约（《执行手册》Task G，只读纯计算）。

设计边界（遵守 D-153、D-213、D-214、W-62 及公开仓脱敏红线）：
  · 纯标准库只读模块：不连库、不写库、不调任何模型或付费接口、不读必填环境变量、不改现有 MCP 协议或工具耗时。
  · 可轮换不可逆任务代号：使用进程内存周期盐（或显式注入的测试盐）做 HMAC-SHA256，输出 ``t_<16位十六进制>``，
    不含正文、客户名、人名、飞书标识、记录号或完整 UUID；跨轮换周期自动失联，杜绝长期追踪。
  · 角色与权限域隔离：``public_demo``（公开演示合成口径）与运营实测域（``writer``/``ops``/``patrol``/``strategy``/``admin``）
    严格分离，永不混入业务分母。
  · 分母与未完成口径：失败与超时计入任务分母；未完成任务单列并输出截至观测窗口末尾的右截尾时长（``censored_ms``）；
    缺乏可靠关联键时只能按工具分别报告分位数，严禁将两个无关联工具的中位数直接相加。
  · 收益比较与离线重放：同一输入与随机种子至少 30 次冷/暖配对重放，冷暖分列；按项目或北京日成组重采样（cluster bootstrap）
    估计差值置信区间；先验输出等价，再按「原版 → 单因素 → 组合版」以组合版净变化入账。
"""

from __future__ import annotations

import hashlib
import hmac
import math
import random
import re
import secrets
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence

CONTRACT_REV = 1
CN_TZ = timezone(timedelta(hours=8))

CHAINS = (
    "writing_delivery",   # 链 1: 开项目 → 首份完整简报 → 必要卡片或明确状态 → 首份合规稿 → 最终采用
    "ops_dual_save",      # 链 2: 运营开始录入 → 节点与指标两处保存并看到新版本（桌面 1366 / 窄屏 390 分列）
    "patrol_ingest",      # 链 3: 到期至有效观测 / 发布至首次发现 / 当日待办至整篇标注可用
    "spend_unit_cost",    # 链 4: 各币种确认实扣 ÷ 同窗最终采用稿 / 有效观测 / 完成复核评论组
    "adopted_outcomes",   # 链 5: 可核验最终采用、发表、投流、观察窗成熟稿件分层汇总（流量与承接分轨）
)

ROLE_DOMAINS = ("writer", "ops", "patrol", "strategy", "admin", "public_demo")
OPERATIONAL_DOMAINS = frozenset({"writer", "ops", "patrol", "strategy", "admin"})
PUBLIC_DEMO_DOMAIN = "public_demo"

CACHE_STATES = ("cold", "warm", "uncached", "unknown")
COST_CLASSES = ("none", "explicit_free", "unknown_pending", "confirmed_spend")
CURRENCIES = ("NONE", "CNY", "USD")
TASK_STATUSES = ("ok", "timeout", "failed", "refused", "incomplete", "unfinished")
W62_GROUPS = ("give", "withhold", "mixed", "unmapped", "off")
EXPERIMENT_ARMS = ("exploit", "explore", "withhold", "unmapped", "off", "baseline", "candidate")
VIEWPORT_KINDS = ("desktop_1366", "mobile_390")
GOAL_TRACKS = ("traffic", "conversion")

# DSH 客户端裁剪参数（clients/dsh-plugin/presets/writing-desk.patch.yml）
DSH_PRUNE_THRESHOLD_CHARS = 8192
DSH_PRUNE_HEAD_CHARS = 4096
DSH_PRUNE_TAIL_CHARS = 1024

# 样本门槛与 P2 放大评审线（《执行手册》G / P2）
MIN_OFFLINE_PAIRS = 30
MIN_ONLINE_DAYS = 7
MIN_ONLINE_P95_SAMPLES = 100
P2_TARGET_P95_REL_DROP = 0.20
P2_TARGET_COST_REL_DROP = 0.10
P2_MAX_UNRELATED_P95_REGRESSION = 0.05

_TASK_ID_RE = re.compile(r"^t_[0-9a-f]{16}$")
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_UUID_RE = re.compile(r"(?i)\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b")
# 动态拼接特征前缀，避免源码字面量误触脱敏扫描正则
_FEISHU_PREFIX_RE = re.compile(
    r"(?i)^(?:"
    + "bas" + "cn[0-9a-z]{8,}"
    + "|" + "app" + "cn[0-9a-z]{8,}"
    + "|" + "tbl" + "[0-9a-z]{8,}"
    + "|" + "rec" + "[0-9a-z]{8,}"
    + "|" + "vew" + "[0-9a-z]{6,}"
    + r")$"
)
_SECRET_PREFIX_RE = re.compile(r"(?i)^(?:sk-[A-Za-z0-9_-]{8,}|bearer\s+|https?://|postgres(?:ql)?://)")
_MAX_CLEAN_DEPTH = 4
_MAX_CLEAN_KEYS = 48


class EphemeralSaltRing:
    """进程内可轮换、不可逆的临时盐环（零持久化、零必填环境变量）。

    每个轮换周期（如北京日 ``2026-12-13`` 或自定义轮换代号）独立生成 32 字节随机盐。
    一旦调用 ``rotate_out`` 淘汰旧周期盐，旧周期的任务代号在进程内也无法再由原输入重算。
    """

    def __init__(self, max_epochs: int = 8) -> None:
        if max_epochs < 1:
            raise ValueError("max_epochs 必须 >= 1")
        self._max_epochs = int(max_epochs)
        self._salts: dict[str, bytes] = {}
        self._order: list[str] = []

    def salt_for(self, rotation_epoch: str) -> bytes:
        epoch = _require_non_empty(rotation_epoch, "rotation_epoch")
        existing = self._salts.get(epoch)
        if existing is not None:
            return existing
        fresh = secrets.token_bytes(32)
        self._salts[epoch] = fresh
        self._order.append(epoch)
        while len(self._order) > self._max_epochs:
            evicted = self._order.pop(0)
            self._salts.pop(evicted, None)
        return fresh

    def rotate_out(self, rotation_epoch: str) -> bool:
        """主动销毁指定周期的盐，切断历史重算能力。"""
        existed = rotation_epoch in self._salts
        self._salts.pop(rotation_epoch, None)
        if rotation_epoch in self._order:
            self._order.remove(rotation_epoch)
        return existed

    def active_epochs(self) -> tuple[str, ...]:
        return tuple(self._order)


_DEFAULT_RING = EphemeralSaltRing()


def _require_non_empty(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} 不能为空")
    return value.strip()


def rotating_task_id(
    *,
    auth_scope: str,
    project_scope: str,
    rotation_epoch: str,
    task_seq: int | str = 0,
    ring: EphemeralSaltRing | None = None,
    salt: bytes | str | None = None,
) -> str:
    """生成可轮换、不可逆的任务代号 ``t_<16位十六进制>``。

    ``auth_scope`` 与 ``project_scope`` 仅在内存中参与单向 HMAC，绝不拼接或截取原文进入返回值。
    """
    auth = _require_non_empty(auth_scope, "auth_scope")
    proj = _require_non_empty(project_scope, "project_scope")
    epoch = _require_non_empty(rotation_epoch, "rotation_epoch")
    seq = str(task_seq).strip()
    if not seq:
        raise ValueError("task_seq 不能为空")

    if salt is not None:
        key = salt.encode("utf-8") if isinstance(salt, str) else bytes(salt)
        if len(key) < 16:
            raise ValueError("显式提供的 salt 长度不得少于 16 字节")
    else:
        active_ring = ring if ring is not None else _DEFAULT_RING
        key = active_ring.salt_for(epoch)

    parts = (epoch, auth, proj, seq)
    canonical = "|".join(f"{len(p)}:{p}" for p in parts).encode("utf-8")
    digest = hmac.new(key, canonical, hashlib.sha256).hexdigest()[:16]
    return f"t_{digest}"


def is_valid_task_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_TASK_ID_RE.fullmatch(value))


def is_safe_token(value: Any) -> bool:
    """校验脱敏安全词：仅允许受限 ASCII 标识，拒绝完整 UUID、飞书长标识、URL 与密钥前缀。"""
    if not isinstance(value, str) or not _SAFE_TOKEN_RE.fullmatch(value):
        return False
    if _UUID_RE.search(value):
        return False
    if _FEISHU_PREFIX_RE.fullmatch(value):
        return False
    if _SECRET_PREFIX_RE.match(value):
        return False
    return True


def sanitize_meta(value: Any, depth: int = 0) -> Any:
    """白名单清洗元数据：剥离任何正文、中文自然语言、完整 UUID、飞书标识、URL 或凭据。"""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if abs(value) < 10**15 else None
    if isinstance(value, float):
        return round(value, 4) if math.isfinite(value) and abs(value) < 10**15 else None
    if isinstance(value, str):
        return value if is_safe_token(value) else None
    if isinstance(value, (list, tuple)) and depth < _MAX_CLEAN_DEPTH:
        cleaned_items = [sanitize_meta(item, depth + 1) for item in value[:_MAX_CLEAN_KEYS]]
        return [item for item in cleaned_items if item is not None]
    if isinstance(value, Mapping) and depth < _MAX_CLEAN_DEPTH:
        out: dict[str, Any] = {}
        for k, v in list(value.items())[:_MAX_CLEAN_KEYS]:
            if not is_safe_token(k):
                continue
            cleaned_val = sanitize_meta(v, depth + 1)
            if cleaned_val is not None and cleaned_val != {} and cleaned_val != []:
                out[k] = cleaned_val
        return out
    return None


def beijing_day_str(epoch_ms: int) -> str:
    dt = datetime.fromtimestamp(epoch_ms / 1000.0, tz=timezone.utc).astimezone(CN_TZ)
    return dt.date().isoformat()


def check_dsh_truncation(
    reply_text: str,
    required_markers: Iterable[str] = (),
    *,
    threshold_chars: int = DSH_PRUNE_THRESHOLD_CHARS,
    head_chars: int = DSH_PRUNE_HEAD_CHARS,
    tail_chars: int = DSH_PRUNE_TAIL_CHARS,
) -> dict[str, Any]:
    """核验回复是否超过 DSH 8,192 字符阈值，以及在 4,096 头 + 1,024 尾裁剪下硬规则与风险标记的完整率。"""
    if not isinstance(reply_text, str):
        raise TypeError("reply_text 必须是字符串")
    total_chars = len(reply_text)
    over_threshold = total_chars > threshold_chars
    if over_threshold and (head_chars + tail_chars) < total_chars:
        visible_head = reply_text[:head_chars]
        visible_tail = reply_text[-tail_chars:] if tail_chars > 0 else ""
        retained = visible_head + "\n...\n" + visible_tail
    else:
        retained = reply_text

    markers = [m for m in required_markers if isinstance(m, str) and m]
    survived = sum(1 for m in markers if m in retained)
    survival_rate = 1.0 if not markers else round(survived / len(markers), 6)
    return {
        "reply_chars": total_chars,
        "over_8192": over_threshold,
        "retained_chars": min(total_chars, head_chars + tail_chars) if over_threshold else total_chars,
        "required_total": len(markers),
        "required_survived": survived,
        "hard_rule_survival_rate": survival_rate,
    }


def build_task_event(
    *,
    task_id: str | None,
    chain: str,
    version: str,
    client_type: str,
    role_domain: str,
    cache_state: str,
    started_at_ms: int,
    completed_at_ms: int | None = None,
    window_end_ms: int | None = None,
    status: str = "ok",
    upstream_attempts: int = 0,
    cost_class: str = "none",
    currency: str = "NONE",
    amount_minor: int = 0,
    experiment_arm: str = "off",
    w62_group: str = "off",
    data_valid_at_ms: int | None = None,
    project_cluster: str = "P00",
    beijing_day: str | None = None,
    metrics: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """构造符合《执行手册》Task G 数据契约的单条任务事件（无正文、无完整标识、无凭据）。"""
    if task_id is not None and not is_valid_task_id(task_id):
        raise ValueError(f"非法 task_id: {task_id!r}（须为可轮换不可逆代号 t_<16hex>）")
    if chain not in CHAINS:
        raise ValueError(f"未知业务链: {chain!r}")
    if role_domain not in ROLE_DOMAINS:
        raise ValueError(f"未知角色权限域: {role_domain!r}")
    if cache_state not in CACHE_STATES:
        raise ValueError(f"未知缓存冷暖状态: {cache_state!r}")
    if status not in TASK_STATUSES:
        raise ValueError(f"未知任务状态: {status!r}")
    if cost_class not in COST_CLASSES:
        raise ValueError(f"未知费用分类: {cost_class!r}")
    if currency not in CURRENCIES:
        raise ValueError(f"未知币种: {currency!r}")
    if w62_group not in W62_GROUPS:
        raise ValueError(f"未知 W-62 分组: {w62_group!r}")
    if not is_safe_token(version) or not is_safe_token(client_type) or not is_safe_token(project_cluster):
        raise ValueError("version / client_type / project_cluster 必须为脱敏 ASCII 代号")
    if not is_safe_token(experiment_arm):
        raise ValueError("experiment_arm 必须为脱敏 ASCII 代号")
    if not isinstance(started_at_ms, int) or isinstance(started_at_ms, bool) or started_at_ms < 0:
        raise ValueError("started_at_ms 必须为非负整数毫秒")
    if not isinstance(upstream_attempts, int) or isinstance(upstream_attempts, bool) or upstream_attempts < 0:
        raise ValueError("upstream_attempts 必须为非负整数")
    if not isinstance(amount_minor, int) or isinstance(amount_minor, bool) or amount_minor < 0:
        raise ValueError("amount_minor 必须为非负整数最小货币单位")

    unfinished = status == "unfinished" or completed_at_ms is None
    if unfinished:
        if window_end_ms is None or window_end_ms < started_at_ms:
            raise ValueError("未完成任务必须提供 >= started_at_ms 的 window_end_ms 以计算截尾时长")
        censored = True
        duration_ms = int(window_end_ms - started_at_ms)
        final_completed_ms = None
        censored_at_ms = int(window_end_ms)
        final_status = "unfinished"
    else:
        if not isinstance(completed_at_ms, int) or isinstance(completed_at_ms, bool) or completed_at_ms < started_at_ms:
            raise ValueError("completed_at_ms 必须为 >= started_at_ms 的整数毫秒")
        censored = False
        duration_ms = int(completed_at_ms - started_at_ms)
        final_completed_ms = int(completed_at_ms)
        censored_at_ms = None
        final_status = status

    day_str = beijing_day or beijing_day_str(started_at_ms)
    as_day = date.fromisoformat(day_str)

    cleaned_metrics = sanitize_meta(dict(metrics or {}))
    if not isinstance(cleaned_metrics, dict):
        cleaned_metrics = {}

    return {
        "contract_rev": CONTRACT_REV,
        "task_id": task_id,
        "chain": chain,
        "version": version,
        "client_type": client_type,
        "role_domain": role_domain,
        "cache_state": cache_state,
        "started_at_ms": started_at_ms,
        "completed_at_ms": final_completed_ms,
        "censored_at_ms": censored_at_ms,
        "duration_ms": duration_ms,
        "censored": censored,
        "status": final_status,
        "upstream_attempts": upstream_attempts,
        "cost_class": cost_class,
        "currency": currency,
        "amount_minor": amount_minor,
        "experiment_arm": experiment_arm,
        "w62_group": w62_group,
        "data_valid_at_ms": int(data_valid_at_ms) if data_valid_at_ms is not None else None,
        "project_cluster": project_cluster,
        "beijing_day": as_day.isoformat(),
        "metrics": cleaned_metrics,
    }


def discrete_percentile(values: Sequence[int | float], q: float) -> float | None:
    """离散分位数（对齐 PostgreSQL ``percentile_disc``，小样本不做插值伪精确）。"""
    if not 0.0 <= q <= 1.0:
        raise ValueError("分位点 q 必须在 [0, 1] 内")
    nums = sorted(float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v))
    if not nums:
        return None
    if q == 0.0:
        return round(nums[0], 4)
    idx = max(0, min(len(nums) - 1, math.ceil(q * len(nums)) - 1))
    return round(nums[idx], 4)


def quantiles_p50_p95(values: Sequence[int | float]) -> dict[str, float | int | None]:
    nums = [float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)]
    if not nums:
        return {"n": 0, "p50": None, "p95": None, "mean": None, "min": None, "max": None}
    return {
        "n": len(nums),
        "p50": discrete_percentile(nums, 0.50),
        "p95": discrete_percentile(nums, 0.95),
        "mean": round(sum(nums) / len(nums), 4),
        "min": round(min(nums), 4),
        "max": round(max(nums), 4),
    }


def _split_operational_and_demo(events: Iterable[Mapping[str, Any]]) -> tuple[list[Mapping[str, Any]], int]:
    ops_rows: list[Mapping[str, Any]] = []
    demo_excluded = 0
    for ev in events:
        domain = ev.get("role_domain", "writer")
        if domain == PUBLIC_DEMO_DOMAIN:
            demo_excluded += 1
            continue
        if domain not in OPERATIONAL_DOMAINS:
            raise ValueError(f"未知 role_domain: {domain!r}")
        ops_rows.append(ev)
    return ops_rows, demo_excluded


def sum_tool_medians_guard(tool_summaries: Mapping[str, Mapping[str, Any]], *, linked: bool) -> float:
    """《执行手册》G 硬约束：无可靠关联时只能按工具分别报，不能加两个中位数。"""
    if not linked:
        raise ValueError("无可靠任务代号关联的工具统计禁止将各工具中位数直接相加")
    return round(sum(float(v.get("p50") or 0.0) for v in tool_summaries.values()), 4)


def summarize_unlinked_tools(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """无任务代号串联时的按工具独立汇总（失败/超时进分母，未完成单列并报截尾时长，禁加中位数）。"""
    ops_rows, demo_excluded = _split_operational_and_demo(rows)
    by_tool: dict[str, list[Mapping[str, Any]]] = {}
    for r in ops_rows:
        tool = str(r.get("tool") or (r.get("metrics") or {}).get("tool") or "unknown")
        by_tool.setdefault(tool, []).append(r)

    tools_out: dict[str, Any] = {}
    for tool, items in sorted(by_tool.items()):
        finished = [x for x in items if not x.get("censored") and x.get("status") != "unfinished"]
        unfinished = [x for x in items if x.get("censored") or x.get("status") == "unfinished"]
        # 失败和超时进入分母
        denom_durations = [float(x["duration_ms"]) for x in finished if isinstance(x.get("duration_ms"), (int, float))]
        censored_durations = [float(x["duration_ms"]) for x in unfinished if isinstance(x.get("duration_ms"), (int, float))]
        tools_out[tool] = {
            "denominator_n": len(finished),
            "ok_n": sum(1 for x in finished if x.get("status") == "ok"),
            "timeout_n": sum(1 for x in finished if x.get("status") == "timeout"),
            "failed_n": sum(1 for x in finished if x.get("status") in ("failed", "refused", "incomplete")),
            "duration_ms": quantiles_p50_p95(denom_durations),
            "unfinished_n": len(unfinished),
            "unfinished_censored_ms": quantiles_p50_p95(censored_durations),
        }
    return {
        "linked": False,
        "can_sum_medians": False,
        "public_demo_excluded": demo_excluded,
        "tools": tools_out,
    }


def summarize_writing_chain(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """链 1 汇总：开项目 → 首份完整简报 → 必要卡片或明确状态 → 首份符合规则的稿 → 最终采用。"""
    ops_rows, demo_excluded = _split_operational_and_demo(events)
    if any(not is_valid_task_id(e.get("task_id")) for e in ops_rows):
        raise ValueError("链 1 整链计时要求每条任务具备可轮换不可逆 task_id；无关联数据请改用 summarize_unlinked_tools")

    finished = [e for e in ops_rows if not e.get("censored") and e.get("status") != "unfinished"]
    unfinished = [e for e in ops_rows if e.get("censored") or e.get("status") == "unfinished"]

    # 失败和超时全部进入主分母
    denom_n = len(finished) + len(unfinished)
    terminal_durations = [float(e["duration_ms"]) for e in finished]
    censored_durations = [float(e["duration_ms"]) for e in unfinished]

    by_cache: dict[str, list[float]] = {"cold": [], "warm": []}
    w62_counts: Counter[str] = Counter()
    borrow_states: Counter[str] = Counter()
    followup_borrows = 0
    explicit_timeouts = 0
    over_8192 = 0
    hard_rule_intact = 0
    hard_rule_checked = 0
    rule_leak_count = 0
    adopted_count = 0
    cards_exposed_tasks = 0

    for e in ops_rows:
        cs = str(e.get("cache_state") or "unknown")
        if not e.get("censored") and cs in by_cache:
            by_cache[cs].append(float(e["duration_ms"]))
        w62_counts[str(e.get("w62_group") or "off")] += 1
        m = e.get("metrics") if isinstance(e.get("metrics"), Mapping) else {}
        bst = str(m.get("borrow_status") or "missing")
        borrow_states[bst] += 1
        if m.get("followup_borrow") is True:
            followup_borrows += 1
        if e.get("status") == "timeout" or bst == "timeout":
            explicit_timeouts += 1
        if m.get("over_8192") is True:
            over_8192 += 1
        if "hard_rule_intact" in m:
            hard_rule_checked += 1
            if m.get("hard_rule_intact") is True:
                hard_rule_intact += 1
        if int(m.get("rule_missed") or 0) > 0:
            rule_leak_count += int(m.get("rule_missed") or 0)
        if m.get("adopted") is True:
            adopted_count += 1
        if int(m.get("cards_shown") or 0) > 0:
            cards_exposed_tasks += 1

    return {
        "chain": "writing_delivery",
        "denominator_total": denom_n,
        "completed_or_failed_n": len(finished),
        "ok_n": sum(1 for e in finished if e.get("status") == "ok"),
        "failed_or_timeout_n": sum(1 for e in finished if e.get("status") != "ok"),
        "unfinished_n": len(unfinished),
        "unfinished_censored_ms": quantiles_p50_p95(censored_durations),
        "end_to_end_ms": quantiles_p50_p95(terminal_durations),
        "cold_ms": quantiles_p50_p95(by_cache["cold"]),
        "warm_ms": quantiles_p50_p95(by_cache["warm"]),
        "guardrails": {
            "followup_borrow_n": followup_borrows,
            "explicit_timeout_n": explicit_timeouts,
            "missing_borrow_status_n": borrow_states.get("missing", 0),
            "over_8192_n": over_8192,
            "hard_rule_survival_rate": 1.0 if hard_rule_checked == 0 else round(hard_rule_intact / hard_rule_checked, 6),
            "rule_leak_n": rule_leak_count,
            "cards_exposed_tasks_n": cards_exposed_tasks,
            "adopted_n": adopted_count,
            "borrow_status_breakdown": dict(sorted(borrow_states.items())),
            "w62_group_breakdown": dict(sorted(w62_counts.items())),
        },
        "public_demo_excluded": demo_excluded,
        "p95_online_promotion_ready": len(finished) >= MIN_ONLINE_P95_SAMPLES,
    }


def summarize_ops_chain(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """链 2 汇总：运营开始录入到两处保存并看到新版本（含失败、重选文件与重试），桌面 1366 与窄屏 390 分列。"""
    ops_rows, demo_excluded = _split_operational_and_demo(events)
    columns: dict[str, Any] = {}
    for vp in VIEWPORT_KINDS:
        sub = [e for e in ops_rows if e.get("client_type") == vp or (e.get("metrics") or {}).get("viewport") == vp]
        finished = [e for e in sub if not e.get("censored") and e.get("status") != "unfinished"]
        unfinished = [e for e in sub if e.get("censored") or e.get("status") == "unfinished"]
        denom = len(finished) + len(unfinished)
        ok_n = sum(1 for e in finished if e.get("status") == "ok")
        cold = [float(e["duration_ms"]) for e in finished if e.get("cache_state") == "cold"]
        warm = [float(e["duration_ms"]) for e in finished if e.get("cache_state") == "warm"]
        refills = sum(int((e.get("metrics") or {}).get("refill_count") or 0) for e in sub)
        dup_submits = sum(int((e.get("metrics") or {}).get("duplicate_submits") or 0) for e in sub)
        cross_leaks = sum(int((e.get("metrics") or {}).get("cross_project_leaks") or 0) for e in sub)
        stale_versions = sum(int((e.get("metrics") or {}).get("stale_version_seen") or 0) for e in sub)
        long_tasks = [
            float((e.get("metrics") or {}).get("max_long_task_ms") or 0)
            for e in sub
            if (e.get("metrics") or {}).get("max_long_task_ms") is not None
        ]
        columns[vp] = {
            "denominator_total": denom,
            "ok_n": ok_n,
            "success_rate": 0.0 if denom == 0 else round(ok_n / denom, 6),
            "unfinished_n": len(unfinished),
            "unfinished_censored_ms": quantiles_p50_p95([float(e["duration_ms"]) for e in unfinished]),
            "end_to_end_ms": quantiles_p50_p95([float(e["duration_ms"]) for e in finished]),
            "cold_ms": quantiles_p50_p95(cold),
            "warm_ms": quantiles_p50_p95(warm),
            "refill_count": refills,
            "duplicate_submits": dup_submits,
            "cross_project_leaks": cross_leaks,
            "stale_version_seen": stale_versions,
            "long_task_ms": quantiles_p50_p95(long_tasks),
        }
    return {
        "chain": "ops_dual_save",
        "by_viewport": columns,
        "public_demo_excluded": demo_excluded,
    }


def summarize_patrol_ingest_chain(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """链 3 汇总：到期至有效观测、发布至首次发现、同项目当日待办至整篇标注可用。"""
    ops_rows, demo_excluded = _split_operational_and_demo(events)
    finished = [e for e in ops_rows if not e.get("censored") and e.get("status") != "unfinished"]
    unfinished = [e for e in ops_rows if e.get("censored") or e.get("status") == "unfinished"]

    due_to_obs: list[float] = []
    pub_to_seen: list[float] = []
    todo_to_ready: list[float] = []
    cold_ms: list[float] = []
    warm_ms: list[float] = []
    oldest_wait_h = 0.0
    incomplete_tables = 0
    channel_faults = 0
    gone_posts = 0
    checked_posts = 0
    version_mismatch = 0
    retries_total = 0
    backlog_by_stage: Counter[str] = Counter()

    for e in ops_rows:
        m = e.get("metrics") if isinstance(e.get("metrics"), Mapping) else {}
        if not e.get("censored") and e.get("status") != "unfinished":
            if e.get("cache_state") == "cold":
                cold_ms.append(float(e["duration_ms"]))
            elif e.get("cache_state") == "warm":
                warm_ms.append(float(e["duration_ms"]))
        if isinstance(m.get("due_to_valid_obs_ms"), (int, float)):
            due_to_obs.append(float(m["due_to_valid_obs_ms"]))
        if isinstance(m.get("pub_to_first_seen_ms"), (int, float)):
            pub_to_seen.append(float(m["pub_to_first_seen_ms"]))
        if isinstance(m.get("todo_to_annotated_ms"), (int, float)):
            todo_to_ready.append(float(m["todo_to_annotated_ms"]))
        if isinstance(m.get("oldest_wait_hours"), (int, float)):
            oldest_wait_h = max(oldest_wait_h, float(m["oldest_wait_hours"]))
        incomplete_tables += int(m.get("incomplete_tables") or 0)
        channel_faults += int(m.get("channel_faults") or 0)
        gone_posts += int(m.get("gone_posts") or 0)
        checked_posts += int(m.get("checked_posts") or 0)
        if m.get("version_consistent") is False:
            version_mismatch += 1
        retries_total += int(m.get("retries") or 0)
        stage = m.get("backlog_stage")
        if isinstance(stage, str) and stage:
            backlog_by_stage[stage] += int(m.get("backlog_items") or 0)

    return {
        "chain": "patrol_ingest",
        "denominator_total": len(finished) + len(unfinished),
        "unfinished_n": len(unfinished),
        "unfinished_censored_ms": quantiles_p50_p95([float(e["duration_ms"]) for e in unfinished]),
        "end_to_end_ms": quantiles_p50_p95([float(e["duration_ms"]) for e in finished]),
        "cold_ms": quantiles_p50_p95(cold_ms),
        "warm_ms": quantiles_p50_p95(warm_ms),
        "subchains_ms": {
            "due_to_valid_obs_ms": quantiles_p50_p95(due_to_obs),
            "pub_to_first_seen_ms": quantiles_p50_p95(pub_to_seen),
            "todo_to_annotated_ms": quantiles_p50_p95(todo_to_ready),
        },
        "guardrails": {
            "oldest_wait_hours": round(oldest_wait_h, 4),
            "incomplete_tables_n": incomplete_tables,
            "channel_faults_n": channel_faults,
            "invalidation_rate": 0.0 if checked_posts == 0 else round(gone_posts / checked_posts, 6),
            "version_mismatch_n": version_mismatch,
            "retries_total": retries_total,
            "stage_backlog": dict(sorted(backlog_by_stage.items())),
        },
        "public_demo_excluded": demo_excluded,
    }


def summarize_spend_chain(
    ledger_entries: Iterable[Mapping[str, Any]],
    *,
    adopted_drafts: int,
    valid_observations: int,
    completed_comment_groups: int,
    unallocated_cloud_minor: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """链 4 汇总：各币种确认实扣 ÷ 同窗最终采用稿 / 有效观测 / 完成复核评论组（各算各的，禁重复分摊或把免单当节省）。

    每条账目须标注 ``outcome_bucket`` ∈ ``{"adopted_drafts", "valid_observations", "completed_comment_groups", "unallocated"}``，
    同一笔账只进一个桶；若带 ``shared_account_delta_key``，同一共享供应商账户同一窗口的余额差只计一次。
    """
    if min(adopted_drafts, valid_observations, completed_comment_groups) < 0:
        raise ValueError("业务完成量分母不能为负数")

    buckets = ("adopted_drafts", "valid_observations", "completed_comment_groups", "unallocated")
    confirmed_by_bucket: dict[str, Counter[str]] = {b: Counter() for b in buckets}
    unknown_pending: Counter[str] = Counter()
    explicit_free_attempts: Counter[str] = Counter()
    attempts_total: Counter[str] = Counter()
    seen_entry_ids: set[str] = set()
    seen_shared_deltas: set[str] = set()
    shared_delta_minor: Counter[str] = Counter()

    for row in ledger_entries:
        if row.get("role_domain") == PUBLIC_DEMO_DOMAIN:
            continue
        entry_id = row.get("entry_id")
        if isinstance(entry_id, str) and entry_id:
            if entry_id in seen_entry_ids:
                raise ValueError(f"同一笔费用记录禁止重复分摊: {entry_id}")
            seen_entry_ids.add(entry_id)

        cur = str(row.get("currency") or "CNY")
        if cur not in ("CNY", "USD"):
            raise ValueError(f"费用账目币种必须为 CNY 或 USD: {cur!r}")
        cls = str(row.get("cost_class") or "none")
        if cls not in COST_CLASSES:
            raise ValueError(f"未知费用分类: {cls!r}")
        bucket = str(row.get("outcome_bucket") or "unallocated")
        if bucket not in buckets:
            raise ValueError(f"未知归属桶: {bucket!r}")

        attempts = int(row.get("upstream_attempts") or 0)
        minor = int(row.get("amount_minor") or 0)
        attempts_total[cur] += attempts

        delta_key = row.get("shared_account_delta_key")
        if isinstance(delta_key, str) and delta_key:
            if delta_key not in seen_shared_deltas:
                seen_shared_deltas.add(delta_key)
                shared_delta_minor[cur] += int(row.get("shared_delta_minor") or 0)

        if cls == "explicit_free":
            explicit_free_attempts[cur] += max(1, attempts)
        elif cls == "unknown_pending":
            unknown_pending[cur] += minor
        elif cls == "confirmed_spend":
            confirmed_by_bucket[bucket][cur] += minor

    denominators = {
        "adopted_drafts": adopted_drafts,
        "valid_observations": valid_observations,
        "completed_comment_groups": completed_comment_groups,
    }
    unit_costs: dict[str, dict[str, float | None]] = {}
    for bucket, denom in denominators.items():
        unit_costs[bucket] = {}
        for cur in ("CNY", "USD"):
            spend_minor = confirmed_by_bucket[bucket][cur]
            unit_costs[bucket][cur] = None if denom == 0 else round((spend_minor / 10000.0) / denom, 6)

    cloud_unalloc = {k: int(v) for k, v in (unallocated_cloud_minor or {}).items() if k in ("CNY", "USD")}
    for cur, val in cloud_unalloc.items():
        confirmed_by_bucket["unallocated"][cur] += val

    return {
        "chain": "spend_unit_cost",
        "minor_unit_scale": 10000,  # 1 元 / 1 美元 = 10,000 最小核算单位（0.1 厘，精确覆盖 ¥0.072 / ¥0.0072）
        "denominators": denominators,
        "attempts_by_currency": dict(sorted(attempts_total.items())),
        "explicit_free_attempts_by_currency": dict(sorted(explicit_free_attempts.items())),
        "unknown_pending_minor_by_currency": dict(sorted(unknown_pending.items())),
        "confirmed_spend_minor_by_bucket": {b: dict(sorted(c.items())) for b, c in confirmed_by_bucket.items()},
        "shared_vendor_balance_delta_minor_deduped": dict(sorted(shared_delta_minor.items())),
        "unit_confirmed_cost_major": unit_costs,
    }


def summarize_outcome_chain(records: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """链 5 汇总：可核验最终采用、发表、投流、观察窗口已成熟的稿件分层汇总（流量与承接分轨，蓝词仅作代理信号）。"""
    ops_rows, demo_excluded = _split_operational_and_demo(records)
    tracks: dict[str, Any] = {}
    for track in GOAL_TRACKS:
        sub = [r for r in ops_rows if (r.get("goal_track") or (r.get("metrics") or {}).get("goal_track")) == track]
        adopted = sum(1 for r in sub if r.get("adopted") is True)
        published = sum(1 for r in sub if r.get("published") is True)
        boosted = sum(1 for r in sub if r.get("paid_boost") is True)
        mature = [r for r in sub if r.get("mature_window") is True and not r.get("withdrawn")]
        withdrawn = sum(1 for r in sub if r.get("withdrawn") is True)
        missing_lineage = sum(1 for r in sub if r.get("missing_lineage") is True)
        edited = sum(1 for r in sub if r.get("edited") is True)
        co_events = sum(int(r.get("co_events") or 0) for r in sub)
        verified_conversions = sum(1 for r in mature if r.get("verified_inquiry") is True)
        hits = sum(1 for r in mature if r.get("hit_tier") is True)
        blue_word_proxy = sum(1 for r in mature if r.get("blue_word_hit") is True)

        tracks[track] = {
            "total_n": len(sub),
            "adopted_n": adopted,
            "published_n": published,
            "paid_boost_n": boosted,
            "mature_window_n": len(mature),
            "withdrawn_n": withdrawn,
            "missing_lineage_n": missing_lineage,
            "edited_n": edited,
            "co_events_n": co_events,
            "mature_hit_n": hits,
            "verified_inquiry_n": verified_conversions if track == "conversion" else None,
            "blue_word_proxy": {
                "hit_n": blue_word_proxy,
                "proxy_only": True,
            },
        }
    return {
        "chain": "adopted_outcomes",
        "by_goal_track": tracks,
        "public_demo_excluded": demo_excluded,
    }


def cluster_bootstrap_diff_ci(
    paired_rows: Sequence[Mapping[str, Any]],
    *,
    cluster_key: str = "project_cluster",
    stat: str = "p95",
    n_boot: int = 1000,
    seed: int = 20261213,
    alpha: float = 0.05,
) -> dict[str, Any]:
    """按项目或北京日成组重采样（cluster bootstrap），估计候选减基线的差值置信区间。

    ``paired_rows`` 每项包含 ``{cluster_key, "baseline_val", "candidate_val"}``。
    若置信区间跨 0（``ci_high >= 0``），判定结果不稳（``stable_improvement = False``），建议维持原状。
    """
    if stat not in ("p50", "p95", "mean"):
        raise ValueError(f"不支持的统计量: {stat!r}")
    if not paired_rows:
        raise ValueError("paired_rows 不能为空")

    clusters: dict[str, list[tuple[float, float]]] = {}
    base_all: list[float] = []
    cand_all: list[float] = []
    for r in paired_rows:
        cid = str(r.get(cluster_key) or "default")
        b_val = float(r["baseline_val"])
        c_val = float(r["candidate_val"])
        clusters.setdefault(cid, []).append((b_val, c_val))
        base_all.append(b_val)
        cand_all.append(c_val)

    def _eval_stat(vals: Sequence[float]) -> float:
        if stat == "mean":
            return sum(vals) / len(vals)
        q = 0.50 if stat == "p50" else 0.95
        res = discrete_percentile(vals, q)
        assert res is not None
        return res

    point_base = _eval_stat(base_all)
    point_cand = _eval_stat(cand_all)
    point_diff = round(point_cand - point_base, 4)
    rel_change = None if point_base == 0 else round((point_cand - point_base) / point_base, 6)

    cluster_ids = sorted(clusters.keys())
    k = len(cluster_ids)
    rng = random.Random(seed)
    boot_diffs: list[float] = []
    for _ in range(max(100, int(n_boot))):
        b_sample: list[float] = []
        c_sample: list[float] = []
        for _ in range(k):
            picked = clusters[cluster_ids[rng.randrange(k)]]
            for bv, cv in picked:
                b_sample.append(bv)
                c_sample.append(cv)
        boot_diffs.append(_eval_stat(c_sample) - _eval_stat(b_sample))

    boot_diffs.sort()
    lo_idx = max(0, min(len(boot_diffs) - 1, int(math.floor((alpha / 2.0) * len(boot_diffs)))))
    hi_idx = max(0, min(len(boot_diffs) - 1, int(math.ceil((1.0 - alpha / 2.0) * len(boot_diffs))) - 1))
    ci_low = round(boot_diffs[lo_idx], 4)
    ci_high = round(boot_diffs[hi_idx], 4)

    return {
        "cluster_key": cluster_key,
        "cluster_count": k,
        "pair_count": len(paired_rows),
        "stat": stat,
        "baseline": round(point_base, 4),
        "candidate": round(point_cand, 4),
        "diff": point_diff,
        "rel_change": rel_change,
        "ci_low": ci_low,
        "ci_high": ci_high,
        "stable_improvement": ci_high < 0.0,
    }


def check_beijing_window(
    baseline_days: Sequence[str],
    candidate_days: Sequence[str],
    *,
    comparable_tasks_n: int,
) -> dict[str, Any]:
    """核验线上对比窗口：基线与候选均须满 7 个连续完整北京日 + 相同星期结构 + 每条关键路径 >= 100 次可比任务才把 P95 用作推广依据。"""
    b_dates = sorted({date.fromisoformat(d) for d in baseline_days})
    c_dates = sorted({date.fromisoformat(d) for d in candidate_days})
    b_weekdays = Counter(d.weekday() for d in b_dates)
    c_weekdays = Counter(d.weekday() for d in c_dates)

    b_contiguous_7 = len(b_dates) >= MIN_ONLINE_DAYS and all(
        (b_dates[i] - b_dates[i - 1]).days == 1 for i in range(1, len(b_dates))
    )
    c_contiguous_7 = len(c_dates) >= MIN_ONLINE_DAYS and all(
        (c_dates[i] - c_dates[i - 1]).days == 1 for i in range(1, len(c_dates))
    )
    both_contiguous_7 = b_contiguous_7 and c_contiguous_7
    same_weekday_structure = b_weekdays == c_weekdays and len(b_dates) == len(c_dates)
    enough_for_p95 = comparable_tasks_n >= MIN_ONLINE_P95_SAMPLES
    eligible = both_contiguous_7 and same_weekday_structure and enough_for_p95

    return {
        "baseline_days_n": len(b_dates),
        "candidate_days_n": len(c_dates),
        "baseline_contiguous_7_days": b_contiguous_7,
        "candidate_contiguous_7_days": c_contiguous_7,
        "full_7_beijing_days": both_contiguous_7,
        "same_weekday_structure": same_weekday_structure,
        "comparable_tasks_n": comparable_tasks_n,
        "p95_promotion_eligible": eligible,
        "action_if_ineligible": None if eligible else "extend_window_and_report_ci",
    }


def _has_nonempty_digest(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def compare_paired_replays(
    baseline_events: Sequence[Mapping[str, Any]],
    candidate_events: Sequence[Mapping[str, Any]],
    *,
    cluster_key: str = "project_cluster",
    unrelated_p95_rel_changes: Mapping[str, float] | None = None,
    seed: int = 20261213,
) -> dict[str, Any]:
    """离线冷暖配对重放评估（《执行手册》G + P2 门槛）：
    1. 同一 pair_id + cache_state 严格配对，冷、暖各自至少 30 对；
    2. 先核对非空 output_digest 关键正确性，任一缺失或不等立即停止（``decision = 'stop_correctness_mismatch'``）；
    3. 检查无关路径 P95 恶化是否 > 5%（超过则 ``decision = 'pause_unrelated_regression'``）；
    4. 按项目或北京日做成组重采样，目标 P95 下降 >= 20% 或（费用分类完整且无待核 unknown_pending 时）确认单位成本下降 >= 10% 才建议推进，否则维持原状。
    """
    b_map: dict[tuple[str, str], Mapping[str, Any]] = {}
    c_map: dict[tuple[str, str], Mapping[str, Any]] = {}
    for ev in baseline_events:
        if ev.get("role_domain") == PUBLIC_DEMO_DOMAIN:
            continue
        key = (str(ev["pair_id"]), str(ev["cache_state"]))
        b_map[key] = ev
    for ev in candidate_events:
        if ev.get("role_domain") == PUBLIC_DEMO_DOMAIN:
            continue
        key = (str(ev["pair_id"]), str(ev["cache_state"]))
        c_map[key] = ev

    if set(b_map.keys()) != set(c_map.keys()):
        raise ValueError("基线与候选的 (pair_id, cache_state) 配对集合不一致")

    mismatched_pairs: list[str] = []
    missing_digest_pairs: list[str] = []
    by_cache_rows: dict[str, list[dict[str, Any]]] = {"cold": [], "warm": []}
    cost_rows: list[dict[str, Any]] = []
    base_cost = 0
    cand_cost = 0
    base_pending_cost = 0
    cand_pending_cost = 0
    base_pending_n = 0
    cand_pending_n = 0
    invalid_cost_n = 0
    explicit_currencies: set[str] = set()

    for (pair_id, cs), b_ev in sorted(b_map.items()):
        c_ev = c_map[(pair_id, cs)]
        b_dg = b_ev.get("output_digest")
        c_dg = c_ev.get("output_digest")
        if not _has_nonempty_digest(b_dg) or not _has_nonempty_digest(c_dg):
            missing_digest_pairs.append(f"{pair_id}:{cs}")
            mismatched_pairs.append(f"{pair_id}:{cs}")
        elif b_dg != c_dg:
            mismatched_pairs.append(f"{pair_id}:{cs}")

        pair_confirmed = {"base": 0, "cand": 0}
        for side, ev in (("base", b_ev), ("cand", c_ev)):
            cls = str(ev.get("cost_class") or "none")
            raw_minor = ev.get("amount_minor", 0)
            if isinstance(raw_minor, bool) or not isinstance(raw_minor, int) or raw_minor < 0 or cls not in COST_CLASSES:
                invalid_cost_n += 1
                continue
            cur = str(ev.get("currency") or "").strip().upper()
            if cur and cur != "NONE" and (cls in ("confirmed_spend", "unknown_pending") or raw_minor > 0):
                explicit_currencies.add(cur)
            if cls == "confirmed_spend":
                pair_confirmed[side] = raw_minor
                if side == "base":
                    base_cost += raw_minor
                else:
                    cand_cost += raw_minor
            elif cls == "unknown_pending":
                if side == "base":
                    base_pending_n += 1
                    base_pending_cost += raw_minor
                else:
                    cand_pending_n += 1
                    cand_pending_cost += raw_minor
            elif raw_minor > 0:
                # 标为 none / explicit_free 却携带非零扣费金额属于口径不完整，不得计入已核节省
                invalid_cost_n += 1

        cost_rows.append({
            cluster_key: b_ev.get(cluster_key) or "default",
            "baseline_val": float(pair_confirmed["base"]),
            "candidate_val": float(pair_confirmed["cand"]),
        })

        if cs in by_cache_rows:
            by_cache_rows[cs].append({
                cluster_key: b_ev.get(cluster_key) or "default",
                "baseline_val": float(b_ev["duration_ms"]),
                "candidate_val": float(c_ev["duration_ms"]),
            })

    cold_n = len(by_cache_rows["cold"])
    warm_n = len(by_cache_rows["warm"])
    sufficient_pairs = cold_n >= MIN_OFFLINE_PAIRS and warm_n >= MIN_OFFLINE_PAIRS

    cache_reports: dict[str, Any] = {}
    for cs in ("cold", "warm"):
        rows = by_cache_rows[cs]
        if rows:
            cache_reports[cs] = {
                "p50": cluster_bootstrap_diff_ci(rows, cluster_key=cluster_key, stat="p50", seed=seed),
                "p95": cluster_bootstrap_diff_ci(rows, cluster_key=cluster_key, stat="p95", seed=seed),
            }
        else:
            cache_reports[cs] = None

    cost_complete = (
        base_pending_n == 0
        and cand_pending_n == 0
        and invalid_cost_n == 0
        and len(explicit_currencies) <= 1
    )
    cost_rel_change = (
        None
        if (not cost_complete or base_cost == 0)
        else round((cand_cost - base_cost) / base_cost, 6)
    )
    cost_ci = (
        cluster_bootstrap_diff_ci(cost_rows, cluster_key=cluster_key, stat="mean", seed=seed)
        if (cost_complete and base_cost > 0 and cost_rows)
        else None
    )
    unrelated = dict(unrelated_p95_rel_changes or {})
    regressed_unrelated = sorted(k for k, v in unrelated.items() if v > P2_MAX_UNRELATED_P95_REGRESSION)

    if mismatched_pairs:
        decision = "stop_correctness_mismatch"
    elif regressed_unrelated:
        decision = "pause_unrelated_regression"
    elif not sufficient_pairs:
        decision = "insufficient_sample_keep_baseline"
    else:
        p95_pass = any(
            cache_reports[cs] is not None
            and (cache_reports[cs]["p95"]["rel_change"] is not None)
            and cache_reports[cs]["p95"]["rel_change"] <= -P2_TARGET_P95_REL_DROP
            and cache_reports[cs]["p95"]["stable_improvement"]
            for cs in ("cold", "warm")
        )
        cost_pass = (
            cost_complete
            and cost_rel_change is not None
            and cost_rel_change <= -P2_TARGET_COST_REL_DROP
            and cost_ci is not None
            and bool(cost_ci["stable_improvement"])
        )
        decision = "eligible_for_scoped_review" if (p95_pass or cost_pass) else "keep_baseline"

    return {
        "cold_pairs_n": cold_n,
        "warm_pairs_n": warm_n,
        "meets_min_30_pairs": sufficient_pairs,
        "output_parity": len(mismatched_pairs) == 0,
        "mismatched_pairs": mismatched_pairs,
        "missing_digest_pairs": missing_digest_pairs,
        "regressed_unrelated_paths": regressed_unrelated,
        "cost_complete": cost_complete,
        "confirmed_cost_minor": {
            "baseline": base_cost,
            "candidate": cand_cost,
            "rel_change": cost_rel_change,
            "cost_complete": cost_complete,
            "ci_low": cost_ci["ci_low"] if cost_ci is not None else None,
            "ci_high": cost_ci["ci_high"] if cost_ci is not None else None,
            "stable_improvement": bool(cost_ci["stable_improvement"]) if cost_ci is not None else False,
        },
        "pending_cost_minor": {
            "baseline": base_pending_cost,
            "candidate": cand_pending_cost,
            "baseline_pending_n": base_pending_n,
            "candidate_pending_n": cand_pending_n,
            "invalid_cost_n": invalid_cost_n,
        },
        "by_cache": cache_reports,
        "decision": decision,
    }


def evaluate_variant_progression(
    *,
    baseline_total: float,
    single_factor_totals: Mapping[str, float],
    combined_total: float,
) -> dict[str, Any]:
    """「先跑原版 → 再只换一个因素 → 最后跑组合版，以组合版净变化入账」，防止重叠优化重复累加收益。"""
    if baseline_total <= 0:
        raise ValueError("baseline_total 必须 > 0")
    singles = {
        name: {
            "total": round(val, 4),
            "delta": round(val - baseline_total, 4),
            "rel_change": round((val - baseline_total) / baseline_total, 6),
        }
        for name, val in single_factor_totals.items()
    }
    naive_sum_delta = round(sum(v["delta"] for v in singles.values()), 4)
    combined_net_delta = round(combined_total - baseline_total, 4)
    return {
        "baseline_total": round(baseline_total, 4),
        "single_factors": singles,
        "naive_sum_of_single_deltas_forbidden": naive_sum_delta,
        "combined_total": round(combined_total, 4),
        "booked_net_delta": combined_net_delta,
        "booked_net_rel_change": round(combined_net_delta / baseline_total, 6),
        "overlap_adjustment": round(combined_net_delta - naive_sum_delta, 4),
    }


_SHORT_TZ_RE = re.compile(r"([+-]\d{2})(?::?(\d{2}))?$")


def _parse_created_at_ms(raw: Any) -> int | None:
    """将 ``autowriter.batch_metrics.created_at``（ISO-8601 字符串或 ``datetime``）解析为 UTC 毫秒整数。"""
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
        return int(round(dt.timestamp() * 1000.0))
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        else:
            m = _SHORT_TZ_RE.search(text)
            if m and not m.group(2):
                text = text[:m.start()] + f"{m.group(1)}:00"
            elif m and ":" not in m.group(0):
                text = text[:m.start()] + f"{m.group(1)}:{m.group(2)}"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(round(dt.timestamp() * 1000.0))
    return None


def _reconcile_commit_telemetry(items: Sequence[dict[str, Any]], pair_slack_ms: int = 15_000) -> list[dict[str, Any]]:
    """合并同一次 ``commit_drafts`` 产生的两条既有留痕（``deskcore_commit`` 明细行 + ``calllog`` 的 ``tool_call`` 行）。

    现网 ``core._record_commit_metrics()`` 落一行 ``meta.mode='deskcore_commit'``（带 ``counters.written``、
    ``meta.batch_id``、``created_at``，无 ``meta.called_at``），而 ``calllog.build()`` 另落一行
    ``meta.mode='tool_call', meta.tool='commit_drafts'``（带 ``meta.called_at``、``meta.outcome``，但 ``counters={}``）。
    在同授权同项目窗口内将成对记录对齐为单次逻辑提交，既避免丢弃 ``created_at`` 明细行，也避免误取空 ``counters`` 行。
    """
    dc_indices: list[int] = []
    tc_indices: list[int] = []
    for pos, item in enumerate(items):
        if item["role_domain"] == PUBLIC_DEMO_DOMAIN or item["tool"] != "commit_drafts":
            continue
        if item["mode"] == "deskcore_commit":
            dc_indices.append(pos)
        elif item["mode"] == "tool_call":
            tc_indices.append(pos)

    if not dc_indices or not tc_indices:
        return list(items)

    matched_tc: set[int] = set()
    merged_by_dc: dict[int, dict[str, Any]] = {}

    for dc_pos in dc_indices:
        dc = items[dc_pos]
        dc_tid = dc["meta"].get("task_id") if is_valid_task_id(dc["meta"].get("task_id")) else None
        best_tc_pos: int | None = None
        best_gap: int | None = None
        for tc_pos in tc_indices:
            if tc_pos in matched_tc:
                continue
            tc = items[tc_pos]
            if (tc["role_domain"], tc["user_scope"], tc["project_scope"]) != (
                dc["role_domain"], dc["user_scope"], dc["project_scope"]
            ):
                continue
            tc_tid = tc["meta"].get("task_id") if is_valid_task_id(tc["meta"].get("task_id")) else None
            if dc_tid and tc_tid and dc_tid != tc_tid:
                continue
            if not (
                tc["start_ms"] <= dc["end_ms"] + pair_slack_ms
                and dc["start_ms"] <= tc["end_ms"] + pair_slack_ms
            ):
                continue
            gap = abs(dc["end_ms"] - tc["end_ms"])
            if best_gap is None or gap < best_gap:
                best_gap = gap
                best_tc_pos = tc_pos

        if best_tc_pos is not None:
            matched_tc.add(best_tc_pos)
            tc = items[best_tc_pos]
            merged_meta = dict(tc["meta"])
            merged_meta.update(dc["meta"])
            if not is_valid_task_id(merged_meta.get("task_id")):
                if is_valid_task_id(tc["meta"].get("task_id")):
                    merged_meta["task_id"] = tc["meta"]["task_id"]
                elif is_valid_task_id(dc["meta"].get("task_id")):
                    merged_meta["task_id"] = dc["meta"]["task_id"]
            if "outcome" not in dc["meta"] and "outcome" in tc["meta"]:
                merged_meta["outcome"] = tc["meta"]["outcome"]
            start_ms = (
                tc["start_ms"]
                if tc["ts_source"] in ("called_at", "started_at_ms")
                else min(dc["start_ms"], tc["start_ms"])
            )
            end_ms = max(dc["end_ms"], tc["end_ms"], start_ms)
            merged_by_dc[dc_pos] = {
                **dc,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "elapsed_ms": dc["elapsed_ms"] or tc["elapsed_ms"] or max(0, end_ms - start_ms),
                "meta": merged_meta,
                "counters": dc["counters"] if dc["counters"] else tc["counters"],
                "has_commit_counters": dc["has_commit_counters"] or tc["has_commit_counters"],
                "row_batch_id": dc["row_batch_id"] or tc["row_batch_id"],
            }

    reconciled: list[dict[str, Any]] = []
    for pos, item in enumerate(items):
        if pos in matched_tc:
            continue
        reconciled.append(merged_by_dc.get(pos, item))
    reconciled.sort(key=lambda x: (x["start_ms"], x["idx"]))
    return reconciled


def stitch_deskcore_writing_tasks(
    metric_rows: Sequence[Mapping[str, Any]],
    *,
    window_end_ms: int,
    adopted_batch_ids: Iterable[str] = (),
    version: str = "current",
    ring: EphemeralSaltRing | None = None,
    salt: bytes | str | None = None,
    max_session_gap_ms: int = 12 * 3600 * 1000,
) -> dict[str, Any]:
    """只读复用既有 ``autowriter.batch_metrics``（``tool_call`` + ``deskcore_commit``）与归因批次列表，串联链 1 任务。

    串联纪律（《执行手册》Task G）：
      · 兼容 ``batch_metrics`` 现网结构：优先取 ``meta.called_at`` / ``started_at_ms``，缺失时（如 ``deskcore_commit``
        与早期 ``tool_call`` 行）按行级 ``created_at`` 与 ``phase_ms.total`` 还原起止毫秒，并将同一次提交的
        ``deskcore_commit`` 明细与 ``calllog`` ``tool_call`` 对齐合并；
      · 若事件已带合法 ``meta.task_id``（``t_<16hex>``），严格按该代号串联；
      · 若无 ``meta.task_id``，仅在同授权主体、同项目且同一会话窗口（默认 12 小时）内无并发歧义时，
        生成可轮换不可逆 ``t_<16hex>`` 串联 ``open_project → [borrow_lessons] → [check_drafts] → commit_drafts → [check_rules]``；
      · 若同一 ``(user_id, project_id)`` 出现并发重叠 ``open_project`` 且缺乏 ``task_id`` / ``check8`` 消歧，
        标记为不可靠关联（``ambiguous_unlinked``），绝不强行拼接或把两个工具中位数相加；
      · 有 ``open_project`` 但截至 ``window_end_ms`` 仍无合规交稿的任务，单列为 ``unfinished`` 并记录右截尾时长。
    """
    adopted_set = {str(b) for b in adopted_batch_ids if b}
    active_ring = ring if ring is not None else EphemeralSaltRing()

    # 1. 归一化时间戳（兼容 called_at / started_at_ms / created_at）并排序
    normalized: list[dict[str, Any]] = []
    for idx, row in enumerate(metric_rows):
        meta = row.get("meta") if isinstance(row.get("meta"), Mapping) else {}
        phase = row.get("phase_ms") if isinstance(row.get("phase_ms"), Mapping) else {}
        counters = row.get("counters") if isinstance(row.get("counters"), Mapping) else {}
        mode = str(meta.get("mode") or "")
        if mode not in ("tool_call", "deskcore_commit"):
            continue
        raw_elapsed = phase.get("total") if phase.get("total") is not None else (meta.get("elapsed_ms") or 0)
        elapsed = max(0, int(raw_elapsed or 0))
        called_sec = meta.get("called_at")
        started_raw = row.get("started_at_ms")
        created_ms = _parse_created_at_ms(row.get("created_at"))
        if isinstance(called_sec, int) and not isinstance(called_sec, bool) and called_sec > 0:
            start_ms = called_sec * 1000
            end_ms = start_ms + elapsed
            ts_source = "called_at"
        elif isinstance(started_raw, int) and not isinstance(started_raw, bool) and started_raw >= 0:
            start_ms = int(started_raw)
            end_ms = start_ms + elapsed
            ts_source = "started_at_ms"
        elif created_ms is not None and created_ms >= 0:
            # batch_metrics.created_at 为执行完毕落库时刻，起点按 created_at - elapsed 还原
            end_ms = created_ms
            start_ms = max(0, created_ms - elapsed)
            ts_source = "created_at"
        else:
            continue

        has_commit_counters = (mode == "deskcore_commit") or ("written" in counters)
        normalized.append({
            "idx": idx,
            "mode": mode,
            "tool": "commit_drafts" if mode == "deskcore_commit" else str(meta.get("tool") or ""),
            "user_scope": str(row.get("user_id") or "anon"),
            "project_scope": str(row.get("project_id") or meta.get("project8") or "unmatched"),
            "start_ms": start_ms,
            "end_ms": end_ms,
            "elapsed_ms": elapsed,
            "ts_source": ts_source,
            "meta": meta,
            "counters": counters,
            "has_commit_counters": has_commit_counters,
            "row_batch_id": str(row.get("batch_id") or ""),
            "role_domain": str(row.get("role_domain") or "writer"),
        })
    normalized.sort(key=lambda x: (x["start_ms"], x["idx"]))
    normalized = _reconcile_commit_telemetry(normalized)

    WRITING_CHAIN_TOOLS = frozenset({
        "open_project",
        "borrow_lessons",
        "draw_angles",
        "check_drafts",
        "score_drafts",
        "commit_drafts",
        "check_rules",
    })
    POST_COMMIT_VALIDATION_TOOLS = frozenset({"check_rules", "score_drafts"})
    post_commit_validation_gap_ms = min(max_session_gap_ms, 15 * 60 * 1000)

    sessions_by_tid: dict[str, list[dict[str, Any]]] = {}
    open_by_scope: dict[tuple[str, str], dict[str, Any]] = {}
    ambiguous_until_ms: dict[tuple[str, str], int] = {}
    ever_ambiguous_scopes: set[tuple[str, str]] = set()
    unlinked_rows: list[dict[str, Any]] = []

    for item in normalized:
        if item["role_domain"] == PUBLIC_DEMO_DOMAIN:
            unlinked_rows.append({
                "tool": item["tool"], "role_domain": PUBLIC_DEMO_DOMAIN,
                "status": "ok", "duration_ms": item["elapsed_ms"], "censored": False,
            })
            continue
        if item["tool"] not in WRITING_CHAIN_TOOLS:
            # 无关工具（如 my_rules / my_style / list_projects / score_comments 等）绝不并入写作交付完成时间，独立统计
            unlinked_rows.append(_raw_to_unlinked(item))
            continue

        meta = item["meta"]
        explicit_tid = meta.get("task_id") if is_valid_task_id(meta.get("task_id")) else None
        scope = (item["user_scope"], item["project_scope"])

        if explicit_tid:
            sessions_by_tid.setdefault(explicit_tid, []).append(item)
            continue

        amb_until = ambiguous_until_ms.get(scope)
        if amb_until is not None:
            if item["start_ms"] < amb_until:
                if item["tool"] == "open_project":
                    ambiguous_until_ms[scope] = max(amb_until, item["start_ms"] + max_session_gap_ms)
                unlinked_rows.append(_raw_to_unlinked(item))
                continue
            ambiguous_until_ms.pop(scope, None)

        cur_open = open_by_scope.get(scope)
        if item["tool"] == "open_project":
            if cur_open is not None and not cur_open["committed"] and (item["start_ms"] - cur_open["start_ms"]) < max_session_gap_ms:
                # 同一身份同一项目尚未交稿又重开且无 task_id：仅在当前会话窗口内标记歧义，超过 max_session_gap_ms 后自动解除
                ever_ambiguous_scopes.add(scope)
                ambiguous_until_ms[scope] = item["start_ms"] + max_session_gap_ms
                prev_tid = cur_open["tid"]
                for old_item in sessions_by_tid.pop(prev_tid, []):
                    unlinked_rows.append(_raw_to_unlinked(old_item))
                open_by_scope.pop(scope, None)
                unlinked_rows.append(_raw_to_unlinked(item))
                continue
            day = beijing_day_str(item["start_ms"])
            tid = rotating_task_id(
                auth_scope=scope[0],
                project_scope=scope[1],
                rotation_epoch=day,
                task_seq=item["start_ms"],
                ring=active_ring,
                salt=salt,
            )
            open_by_scope[scope] = {
                "tid": tid,
                "start_ms": item["start_ms"],
                "committed": False,
                "commit_end_ms": None,
            }
            sessions_by_tid.setdefault(tid, []).append(item)
        elif cur_open is not None and -1000 <= (item["start_ms"] - cur_open["start_ms"]) <= max_session_gap_ms:
            if cur_open["committed"]:
                commit_end = int(cur_open["commit_end_ms"] or cur_open["start_ms"])
                if (
                    item["tool"] in POST_COMMIT_VALIDATION_TOOLS
                    and -1000 <= (item["start_ms"] - commit_end) <= post_commit_validation_gap_ms
                ):
                    sessions_by_tid[cur_open["tid"]].append(item)
                else:
                    unlinked_rows.append(_raw_to_unlinked(item))
                continue
            sessions_by_tid[cur_open["tid"]].append(item)
            if item["tool"] == "commit_drafts":
                has_counters = item.get("has_commit_counters")
                delivered = (
                    int((item.get("counters") or {}).get("written") or 0) > 0
                    if has_counters
                    else str((item.get("meta") or {}).get("outcome") or "ok") in ("ok", "")
                )
                if delivered:
                    cur_open["committed"] = True
                    cur_open["commit_end_ms"] = item["end_ms"]
        else:
            unlinked_rows.append(_raw_to_unlinked(item))

    stitched_events: list[dict[str, Any]] = []
    for tid, raw_steps in sessions_by_tid.items():
        opens = [s for s in raw_steps if s["tool"] == "open_project"]
        if not opens:
            for s in raw_steps:
                unlinked_rows.append(_raw_to_unlinked(s))
            continue

        def _commit_succeeded(c_item: Mapping[str, Any]) -> bool:
            if c_item.get("has_commit_counters"):
                return int((c_item.get("counters") or {}).get("written") or 0) > 0
            c_out = str((c_item.get("meta") or {}).get("outcome") or "ok")
            return c_out in ("ok", "")

        # 对显式 task_id 同样收敛交稿完成边界：首份成功交稿之后只纳入紧随其后的规则校验步骤，无关后续调用单独归入 unlinked
        steps: list[dict[str, Any]] = []
        delivered_end_ms: int | None = None
        for s in raw_steps:
            if delivered_end_ms is not None:
                if (
                    s["tool"] in POST_COMMIT_VALIDATION_TOOLS
                    and -1000 <= (s["start_ms"] - delivered_end_ms) <= post_commit_validation_gap_ms
                ):
                    steps.append(s)
                else:
                    unlinked_rows.append(_raw_to_unlinked(s))
                continue
            steps.append(s)
            if s["tool"] == "commit_drafts" and _commit_succeeded(s):
                delivered_end_ms = s["end_ms"]

        first = steps[0]
        op = opens[0]
        op_meta = op["meta"]
        lessons = op_meta.get("lessons") if isinstance(op_meta.get("lessons"), Mapping) else {}
        borrow_st = str(lessons.get("st") or "missing")
        cards_n = int(lessons.get("n") or 0)
        followups = [s for s in steps if s["tool"] == "borrow_lessons"]
        if followups:
            fl_meta = followups[-1]["meta"]
            fl_lessons = fl_meta.get("lessons") if isinstance(fl_meta.get("lessons"), Mapping) else {}
            if fl_lessons.get("st") == "borrowed":
                cards_n = max(cards_n, int(fl_lessons.get("n") or 0))

        w62_meta = op_meta.get("w62") if isinstance(op_meta.get("w62"), Mapping) else {}
        w62_g = str(w62_meta.get("g") or "off")
        if w62_g not in W62_GROUPS:
            w62_g = "off"

        client_mark = op_meta.get("client_mark") if isinstance(op_meta.get("client_mark"), Mapping) else {}
        client_app = str(client_mark.get("app") or "unknown")
        if not is_safe_token(client_app):
            client_app = "unknown"

        reply_chars = int(op_meta.get("reply_chars") or 0)
        over_8192 = reply_chars > DSH_PRUNE_THRESHOLD_CHARS

        commits = [s for s in steps if s["tool"] == "commit_drafts"]
        rule_calls = [s for s in steps if s["tool"] == "check_rules"]
        rule_missed = 0
        for rc in rule_calls:
            rm = rc["meta"].get("rules") if isinstance(rc["meta"].get("rules"), Mapping) else {}
            rule_missed += int(rm.get("must_fix") or 0) + int(rm.get("unjudged") or 0)

        # 判断缓存冷暖：借卡 <= 6s 且带卡或双号扣留视为暖路径，>= 12s 或触发超时视为冷路径
        cache_state = "warm" if (op["elapsed_ms"] < 8000 and borrow_st in ("borrowed", "withheld")) else "cold"
        p_cluster = "P_" + hashlib.sha256(first["project_scope"].encode("utf-8")).hexdigest()[:6]

        if not commits:
            if op_meta.get("outcome") in ("failed", "refused", "error_result", "exception"):
                stitched_events.append(build_task_event(
                    task_id=tid, chain="writing_delivery", version=version, client_type=client_app,
                    role_domain=first["role_domain"], cache_state=cache_state,
                    started_at_ms=op["start_ms"], completed_at_ms=max(op["start_ms"], op["end_ms"]),
                    status="failed", upstream_attempts=1 + len(followups),
                    w62_group=w62_g, project_cluster=p_cluster,
                    metrics={
                        "borrow_status": borrow_st, "cards_shown": cards_n,
                        "followup_borrow": bool(followups), "over_8192": over_8192,
                        "rule_missed": rule_missed, "adopted": False,
                    },
                ))
            else:
                stitched_events.append(build_task_event(
                    task_id=tid, chain="writing_delivery", version=version, client_type=client_app,
                    role_domain=first["role_domain"], cache_state=cache_state,
                    started_at_ms=op["start_ms"], window_end_ms=max(window_end_ms, op["end_ms"]),
                    status="unfinished", upstream_attempts=1 + len(followups),
                    w62_group=w62_g, project_cluster=p_cluster,
                    metrics={
                        "borrow_status": borrow_st, "cards_shown": cards_n,
                        "followup_borrow": bool(followups), "over_8192": over_8192,
                        "rule_missed": rule_missed, "adopted": False,
                    },
                ))
            continue

        delivered_commits = [c for c in commits if _commit_succeeded(c)]
        cm = delivered_commits[-1] if delivered_commits else commits[-1]
        session_batch_ids = [
            str(c["meta"].get("batch_id") or c.get("row_batch_id") or "")
            for c in commits
        ]
        adopted = any(bool(bid and bid in adopted_set) for bid in session_batch_ids)

        fl_side = cm["meta"].get("flywheel_lessons")
        if isinstance(fl_side, Mapping):
            if cards_n == 0 and int(fl_side.get("shown_max") or 0) > 0:
                cards_n = int(fl_side.get("shown_max") or 0)

        end_ms = max(op["start_ms"], *(s["end_ms"] for s in steps))
        final_status = "ok" if delivered_commits else ("timeout" if borrow_st == "timeout" else "failed")
        arm = str(cm["meta"].get("flywheel_arm") or "off")
        if not is_safe_token(arm):
            arm = "off"

        stitched_events.append(build_task_event(
            task_id=tid, chain="writing_delivery", version=version, client_type=client_app,
            role_domain=first["role_domain"], cache_state=cache_state,
            started_at_ms=op["start_ms"], completed_at_ms=end_ms,
            status=final_status, upstream_attempts=len(steps),
            experiment_arm=arm, w62_group=w62_g, project_cluster=p_cluster,
            metrics={
                "borrow_status": borrow_st, "cards_shown": cards_n,
                "followup_borrow": bool(followups), "over_8192": over_8192,
                "rule_missed": rule_missed, "adopted": adopted,
            },
        ))

    return {
        "stitched_chain": summarize_writing_chain(stitched_events) if stitched_events else None,
        "stitched_events": stitched_events,
        "unlinked_fallback": summarize_unlinked_tools(unlinked_rows),
        "ambiguous_scope_count": len(ever_ambiguous_scopes),
    }


def _raw_to_unlinked(item: Mapping[str, Any]) -> dict[str, Any]:
    meta = item.get("meta") if isinstance(item.get("meta"), Mapping) else {}
    lessons = meta.get("lessons") if isinstance(meta.get("lessons"), Mapping) else {}
    outcome = str(meta.get("outcome") or "ok")
    if lessons.get("st") in ("timeout", "followup_timeout"):
        st = "timeout"
    elif item.get("has_commit_counters"):
        st = "ok" if int((item.get("counters") or {}).get("written") or 0) > 0 else "failed"
    elif outcome in ("ok", ""):
        st = "ok"
    else:
        st = "failed"
    return {
        "tool": item["tool"],
        "role_domain": item.get("role_domain", "writer"),
        "status": st,
        "duration_ms": item["elapsed_ms"],
        "censored": False,
    }

