"""deskcore/exposurereport.py — 经验卡的曝光读数(``python -m deskcore.cli lesson-exposure``, 2026-11-15, 十三项第 3 项)。

纯函数: 写作台的 batch(带 ``params.lesson_exposure``)、每个 batch 的版本、版本对上 TV 笔记的情况(store.desk_adoption)、
那几篇笔记的 tier → 每张卡 / 每条规律一行计数。只有 id 和数, 没有标题、正文、卡的文字。

读法(docs/deskcore.md §3.33):
  · 这是【曝光】不是【起作用】: 一批稿子写之前 12 小时里, 这个 (项目, 身份) 拿到过这张卡。模型用没用它, 这里看不出来;
  · 一张卡通常和别的卡一起给出去, 一批的结果会同时记到那一批看到的每张卡名下 —— 各行不能相加, 也不能拿两行相减当成
    「这张卡的效果」;
  · 团队共用一个身份时, 12 小时里同一个项目几场拿到的卡并在一起;
  · ``unknown`` 的批次(进程重启过 / 没借过卡)和这个功能之前的批次不在任何一张卡名下。
样本很小(11-12: 38 次借卡), 所以只给计数, 不给比率。

W-62(2026-11-30, D-188, docs/deskcore.md §3.44): 批次多分两类 —— ``withheld``(北京日双号、没给卡和规律的)和 ``mixed``(12 小时里
两组都有的, 或者重启丢掉的那一段落在另一组的日子里、可能有的), 都不算进「一张卡都没拿到」; 另有 ``w62()`` /
``format_w62()``: 按北京日一天一行的「W-62 两组」, 只有计数。12-01(D-188 补): 没接 TV 的项目另记 ``unmapped``(天天照常给,
只列着、不进两组的比较); 单号那组基础阶段的项目带了同品类卡的批次 x/n, 按 12-14 的项目阶段名单分层。
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

from . import priors, tvlink

HIT_TIERS = priors.HIT_TIERS


BATCH_COUNTS = ("total", "known", "unknown", "before_feature", "no_cards", "withheld", "mixed", "unmapped")
# 批次没读全时(store.report_exposure_batches 碰到了安全上限)曝光表和 W-62 两组正文开头那一句(W-62 复核 on aw#187)
BATCHES_TRUNCATED_LINE = ("注意: 批次超过了安全上限, 没读全(只读到最早的一段): 靠批次算的几栏(曝光表整张; W-62 两组里批次各几个、"
                          "双号那组带了卡的批次、单号带卡、探索臂、人改了多少、发出去 / 起量)这次写「不全」、不算; "
                          "天的组只按读到的那一段和调用留痕认。把窗口改小(--since / --until / --days)或者加 --project 再跑。")


def _blank() -> dict:
    return {"batches": 0, "batches_published": 0, "posts": 0, "hits": 0}


def report(batches, *, versions: dict | None = None, adoption: dict | None = None,
           notes: dict | None = None, days: int | None = None, batches_truncated: bool = False) -> dict:
    """``batches``: store.report_exposure_batches 的行; ``versions``: {batch_id: [version_id…]};
    ``adoption``: store.desk_adoption 的结果(None = 对照读不到, 发了没有这次不算); ``notes``: {note_id: {"tier"…}}
    (None = TV 笔记读不到, 起量这次不算)。

    回 ``{"days", "batches": {"total", "known", "unknown", "before_feature", "no_cards", "withheld", "mixed"},
          "cards": [{"id", "batches", "batches_published", "posts", "hits"}…], "patterns": [同形状…],
          "no_cards": {同四个数}, "outcomes_read": {"published": bool, "hits": bool}}``。
    ``batches_published`` = 看到这张卡的批次里至少发出去一篇的; ``posts`` = 这些批次发出去的篇数(一版对上的一篇笔记算
    一篇); ``hits`` = 其中 tier 是爆 / 大爆的篇数。读不到的那一层的数是 None, 不是 0。

    W-62: ``withheld`` = 北京日双号那组、没混的批次, ``mixed`` = 12 小时里两组都有(或者重启过、可能有)的批次, ``unmapped`` =
    没接 TV 的项目的批次(天天照常给, D-188 补; 都在 ``known`` 里面)。``no_cards`` 和「一张卡都没拿到的批次」那一行只算单号
    那组、开关关着的、没接 TV 的和 W-62 之前的: 双号那组本来就不给卡, 混了的分不清, 算进去就把「没拿到」冲成了「没给」。

    ``batches_truncated``: ``batches`` 没读全(store.report_exposure_batches 碰到了安全上限, 只有最早的那一段; W-62 复核 on
    aw#187)。这时整张表都靠批次算, 不拿最早那一段冒充读全: ``batches`` 里各个数、``cards`` / ``patterns`` / ``no_cards`` 都是
    None, ``outcomes_read`` 两个都是 False, ``batches_truncated`` 是 True(读全了是 False)。"""
    if batches_truncated:
        return {"days": days, "batches": {k: None for k in BATCH_COUNTS}, "cards": None, "patterns": None,
                "no_cards": None, "outcomes_read": {"published": False, "hits": False}, "batches_truncated": True}
    by_version = (adoption or {}).get("by_version") if adoption is not None else None
    have_pub = by_version is not None and versions is not None
    have_hit = have_pub and notes is not None
    counts = {k: 0 for k in BATCH_COUNTS}
    cards: dict[str, dict] = {}
    patterns: dict[str, dict] = {}
    none = _blank()

    for b in batches or ():
        counts["total"] += 1
        exposure = b.get("exposure")
        if exposure == "absent":
            counts["before_feature"] += 1
            continue
        if not isinstance(exposure, dict):
            counts["unknown"] += 1
            continue
        counts["known"] += 1
        cls = batch_class(exposure)
        if cls == "withhold":
            counts["withheld"] += 1
        elif cls == "mixed":
            counts["mixed"] += 1
        elif cls == "unmapped":
            counts["unmapped"] += 1
        posts = hits = 0
        if have_pub:
            seen_notes = set()
            for vid in versions.get(str(b.get("id"))) or ():
                link = by_version.get(str(vid))
                if link and link.get("note_id") and link["note_id"] not in seen_notes:
                    seen_notes.add(link["note_id"])
            posts = len(seen_notes)
            if have_hit:
                hits = sum(1 for n in seen_notes if str((notes.get(str(n)) or {}).get("tier") or "") in HIT_TIERS)
        card_ids = [str(c) for c in exposure.get("cards") or [] if c]
        pattern_ids = [str(p) for p in exposure.get("patterns") or [] if p]
        targets = [cards.setdefault(c, _blank()) for c in dict.fromkeys(card_ids)]
        targets += [patterns.setdefault(p, _blank()) for p in dict.fromkeys(pattern_ids)]
        if not card_ids and cls in ("give", "off", "unmapped", "before"):
            counts["no_cards"] += 1
            targets.append(none)
        for row in targets:
            row["batches"] += 1
            row["batches_published"] += int(posts > 0)
            row["posts"] += posts
            row["hits"] += hits

    def _rows(table: dict) -> list[dict]:
        return [{"id": k, **_mask(v)} for k, v in sorted(table.items(), key=lambda kv: (-kv[1]["batches"], kv[0]))]

    def _mask(row: dict) -> dict:
        return {"batches": row["batches"],
                "batches_published": row["batches_published"] if have_pub else None,
                "posts": row["posts"] if have_pub else None,
                "hits": row["hits"] if have_hit else None}

    return {"days": days, "batches": counts, "cards": _rows(cards), "patterns": _rows(patterns),
            "no_cards": _mask(none), "outcomes_read": {"published": bool(have_pub), "hits": bool(have_hit)},
            "batches_truncated": False}


def _n(v) -> str:
    return "读不到" if v is None else str(v)


def format_report(rep: dict) -> str:
    b = rep["batches"]
    win = rep.get("window") if isinstance(rep.get("window"), dict) else None
    span = f"北京日 {win.get('since')} ~ {win.get('until')}" if win else f"近 {rep.get('days') or '?'} 天"
    if rep.get("batches_truncated"):
        # 批次没读全: 整张表都靠批次算, 写「不全」(不是只数了最早那一段的数, 也不是「读不到」)
        return "\n".join([f"经验卡曝光({span}, 只有 id 和计数)", BATCHES_TRUNCATED_LINE,
                          "写作台的批次: 不全", "经验卡、一张卡都没拿到的批次、已验证规律: 不全"])
    lines = [
        f"经验卡曝光({span}, 只有 id 和计数)",
        f"写作台的批次 {b['total']} 个: 记下了看到哪些卡的 {b['known']} 个(其中一张卡都没拿到的 {b['no_cards']} 个; "
        f"W-62 双号那组没给卡的 {b.get('withheld', 0)} 个、12 小时里两组都有的 {b.get('mixed', 0)} 个不算「没拿到」; "
        f"没接 TV 的项目天天照常给, 它的 {b.get('unmapped', 0)} 个照算), "
        f"不知道的 {b['unknown']} 个(进程重启过 / 没借过卡), 这个功能之前的 {b['before_feature']} 个",
        "注意: 这是曝光, 不是起作用的证明; 一批的结果同时记在它看到的每张卡名下, 各行不能相加、不能相减。",
        "",
        "经验卡(source_note_id)                         看到的批次  发出去的批次  发出去的篇数  起量篇数",
    ]

    def _line(name: str, r: dict) -> str:
        return (f"{name:<44} {r['batches']:>8}  {_n(r['batches_published']):>10}  {_n(r['posts']):>10}  "
                f"{_n(r['hits']):>8}")
    lines += [_line(r["id"], r) for r in rep["cards"]] or ["(没有)"]
    lines.append(_line("(一张卡都没拿到的批次)", rep["no_cards"]))
    lines += ["", "已验证规律(馆员给的 id; h: 开头的是规律文字的短哈希)"]
    lines += [_line(r["id"], r) for r in rep["patterns"]] or ["(没有)"]
    return "\n".join(lines)


# ── W-62 两组(2026-11-30, D-188, docs/deskcore.md §3.44) ───────────────────────────────────────────────────────────
# 北京日单号给(give)、双号不给(withhold)经验卡和已验证规律; comments_for 末尾那一句读者数也跟着(③)。这里按北京日一天一行,
# 只有计数, 不给比率、不给 p 值 —— 怎么比是 §3.44 先登记好的, 只在那两个窗口里比, 每周只看数。
#   · 批次按建的那一刻落在哪个北京日; 组看 lesson_exposure.holdout(借卡那一刻定的), 不按建的那天的单双号重算;
#   · 人改了多少(tv_edit_diffs, 只认当前口径 DIFF_REV)、发出去 / 起量, 都记到那一版所在批次的组;
#   · check_rules 的必须改按调用的那个北京日记, 归到那天的组。check_rules 自己也记调用那一刻的组(留痕的 w62.g, 同
#     comments_for / score_comments), 和别的调用一样算「那天是哪一组」的凭据 —— 一个项目那天只查了规则(没借卡、没写评论)
#     也认得出组, 不会全算到「没有记录」(Codex on aw#187; 这之前记的 check_rules 行没有 w62, 那天别的凭据也没有就还是没有记录);
#   · score_comments 每篇帖只取第一次(那篇在窗口之前判过的整篇不进, 往前查到最早, 见 store.report_scored_posts_before),
#     按同一篇帖(post8)前 12 小时里最近那次 comments_for 的组归; 没有就按它自己那一次记的组(标 own);
#   · 读不到的那一层是 None, 不是 0。
#   · 没接 TV 的项目(D-188 补, 12-01; core.W62_UNMAPPED): 单双号都照常给, 组记 unmapped。它的批次单列(unmapped_batches /
#     unmapped_with_cards), 不进漏了、单号带卡、人改了多少、发出去 / 起量; 它的 check_rules 单列(check_rules_unmapped), 不归到
#     那天的组。那天记下的 unmapped 也算开关开着的凭据, 那天照单双号。
#   · 单号那组、基础阶段的项目带了同品类卡的批次 x/n(base_same; D-188 补): 卡和项目的关系看 lesson_exposure.card_rel(TV 卡上
#     的 rel, own / same / other); 外部参考卡(id 以 ext: 开头)不算 —— 它们在 TV 分层之前就按品类给。哪些项目是基础阶段看
#     12-14 那一份名单(``stages``, CLI 的 --stages; 不给就是 None): 名单只有项目 id 的前 8 位和阶段, 放在本地、不进仓库。
#     卡上一个关系都没有的批次(分层上线之前的 TV)另数 no_rel。totals 里另有 by_stage: 按名单分层的批次、单号带卡、人改了多少。
W62_REPORT_REV = 1
DIFF_REV = tvlink.DIFF_REV
CN_TZ = timezone(timedelta(hours=8))                 # 同 core._CN_TZ(北京没有夏令时)
UNMAPPED = "unmapped"                                # 同 core.W62_UNMAPPED
W62_GROUPS = ("give", "withhold", "off", UNMAPPED)
W62_CLASSES = ("give", "withhold", "mixed", "off", UNMAPPED, "unknown", "before")
W62_OUTCOME_CLASSES = ("give", "withhold", "mixed", "off")    # 人改了多少 / 发出去 / 起量 只按这四类记(没接 TV 的不进)
STAGES = ("base", "own")                             # 12-14 名单里的两种: 基础阶段(q > 0) / 自己的卡够了(q = 0)
STAGE_CELLS = STAGES + ("unlisted",)                 # 不在名单里的记 unlisted
EXT_PREFIX = "ext:"                                  # 外部参考卡的 source_note_id(TV librarian/external.py 的 ID_PREFIX)
_STAGE_KEY = re.compile(r"[0-9a-f]{8}")
W62_TOOLS = ("check_rules", "comments_for", "score_comments")  # 周报读的调用留痕
DAY_GROUPS = ("give", "withhold", "off", "none")
RS_STATES = ("given", "withheld", "cold", "thin", "off")
STRATA = ("mon", "tue_thu", "other")
SESSION = timedelta(hours=12)
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
PHRASES_NOTE = "用词清单还没接上"


def batch_class(exposure) -> str:
    """一批落在 W-62 的哪一类: ``give`` / ``withhold`` / ``mixed`` / ``off``(看 ``holdout``); ``unknown`` = 那一批不知道
    (exposure 是 null); ``before`` = 没有这个键, 或者是没有 ``holdout`` 的 dict(W-62 之前记的)。"""
    if exposure == "absent":
        return "before"
    if not isinstance(exposure, dict):
        return "unknown"
    holdout = exposure.get("holdout")
    if not isinstance(holdout, dict):
        return "before"
    if holdout.get("mixed") is True:
        return "mixed"
    group = holdout.get("group")
    return group if group in W62_GROUPS else "unknown"


def _ts(v) -> datetime | None:
    if isinstance(v, datetime):
        dt = v
    elif isinstance(v, str) and v.strip():
        try:
            dt = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def bj_day(v) -> date | None:
    """一个时刻(ISO 串或 datetime)落在哪个北京日; 认不出回 None。"""
    dt = _ts(v)
    return dt.astimezone(CN_TZ).date() if dt is not None else None


def as_day(v) -> date:
    """``YYYY-MM-DD``(或 date)→ date; 认不出抛 ValueError。"""
    if isinstance(v, datetime):
        raise ValueError("要的是日期, 不是时刻")
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v).strip())


def _day_or_none(v) -> date | None:
    try:
        return as_day(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def day_start_utc(d: date) -> datetime:
    """北京日 ``d`` 的 0 点(UTC)。"""
    return datetime(d.year, d.month, d.day, tzinfo=CN_TZ).astimezone(timezone.utc)


def window(*, days: int, since=None, until=None, now: datetime | None = None) -> dict:
    """周报的窗口(北京日, 两头都含)。给了 ``since`` / ``until`` 就是它(只给一个: ``until`` 缺了是今天, ``since`` 缺了是
    ``until`` 往前 ``days`` 天); 都没给: ``--days`` 那段里完整的那几天(第一天不完整, 不算)到今天。
    回 ``{"since", "until"(date), "since_ts", "until_ts"(UTC ISO, until_ts 不含), "calls_since_ts"(往前多 12 小时, 给评论归组),
    "explicit"}``。``since`` 晚于 ``until``、日期认不出抛 ValueError。"""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(CN_TZ).date()
    n = max(int(days), 1)
    explicit = since is not None or until is not None
    if explicit:
        u = as_day(until) if until is not None else today
        s = as_day(since) if since is not None else u - timedelta(days=n - 1)
    else:
        u = today
        s = (now - timedelta(days=n)).astimezone(CN_TZ).date() + timedelta(days=1)
    if s > u:
        raise ValueError(f"since {s.isoformat()} 晚于 until {u.isoformat()}")
    start, end = day_start_utc(s), day_start_utc(u + timedelta(days=1))
    return {"since": s, "until": u, "since_ts": start.isoformat(), "until_ts": end.isoformat(),
            "calls_since_ts": (start - SESSION).isoformat(), "explicit": explicit}


def _i(v) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _median_int(vals) -> int | None:
    """整数的中位(偶数个取中间两个的平均, .5 进位); 没有就是 None。"""
    vals = sorted(v for v in vals if _i(v) is not None)
    if not vals:
        return None
    mid = len(vals) // 2
    return vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid] + 1) // 2


def _stratum(d: date) -> str:
    wd = d.weekday()
    return "mon" if wd == 0 else "tue_thu" if wd in (1, 2, 3) else "other"


def _day_group(d: date, seen: dict) -> str:
    """这一天的组: 那天记下的组里有 give / withhold / unmapped → 按单双号(``give`` / ``withhold``; unmapped 只说明开关那天
    开着, D-188 补); 只有 off → ``off``; 什么都没记下(没上线 / 没人用) → ``none``。记下的组: 批次的 holdout(借卡那天)和
    那天每一次 check_rules / comments_for / score_comments 调用留痕里的 w62.g。"""
    if seen.get("give") or seen.get("withhold") or seen.get(UNMAPPED):
        return "give" if d.day % 2 else "withhold"
    return "off" if seen.get("off") else "none"


def load_stages(obj) -> dict[str, str]:
    """12-14 那一份项目阶段名单(D-188 补) → ``{项目 id 前 8 位(小写): "base" | "own"}``。``obj`` 是
    ``{"base": [...], "own": [...]}``, 每一项是写作台项目 id 或它的前 8 位(只认前 8 位)。形状不对、有一项不是 8 位十六进制
    开头、同一个项目两边都有: 抛 ValueError(报错里不带 id)。"""
    if not isinstance(obj, dict) or not set(obj) <= set(STAGES):
        raise ValueError('名单要写成 {"base": [...], "own": [...]}')
    out: dict[str, str] = {}
    for stage in STAGES:
        ids = obj.get(stage) or []
        if not isinstance(ids, list):
            raise ValueError(f"{stage} 要是一个列表")
        for pid in ids:
            key = pid.strip().lower()[:8] if isinstance(pid, str) else ""
            if not _STAGE_KEY.fullmatch(key):
                raise ValueError(f"{stage} 里有一项不是写作台项目 id(要 8 位十六进制开头)")
            if out.get(key, stage) != stage:
                raise ValueError("有一个项目 base 和 own 两边都有")
            out[key] = stage
    return out


def stage_of(project_id, stages: dict) -> str:
    """这个写作台项目在 12-14 名单里是哪一层: ``base`` / ``own``; 不在名单里 ``unlisted``。只比 id 的前 8 位。"""
    return stages.get(str(project_id or "").strip().lower()[:8], "unlisted")


def _same_cat(exp: dict) -> tuple[bool, bool]:
    """(这一批有没有至少一张同品类卡, 有卡但一张都没有关系标记)。同品类 = card_rel 是 same、不是外部参考卡(id 以 ext: 开头);
    card_rel 和 cards 一一对上, 没有这个键(12-01 之前记的)就当全是 null。"""
    cards = [str(c) for c in exp.get("cards") or [] if c] if isinstance(exp.get("cards"), list) else []
    rels = exp.get("card_rel") if isinstance(exp.get("card_rel"), list) else []
    pairs = [(c, rels[i] if i < len(rels) else None) for i, c in enumerate(cards)]
    same = any(r == "same" and not c.startswith(EXT_PREFIX) for c, r in pairs)
    return same, bool(pairs) and not any(r in ("own", "same", "other") for _, r in pairs)


def _edit_cell() -> dict:
    return {"pairs": 0, "changed": 0, "ops": 0}


def _score_cell() -> dict:
    return {"posts": 0, "from_cf": 0, "own": 0, "n": 0, "len_meds": [], "len_sum": 0, "emoji": 0, "ask": 0,
            "judged_n": 0, "passed_n": 0, "fix": 0, "style_fix": 0}


def _score_add(cell: dict, basis: str, w: dict, com: dict) -> None:
    cell["posts"] += 1
    cell["from_cf" if basis == "cf" else "own"] += 1
    n = _i(w.get("n")) or 0
    cell["n"] += n
    if _i(w.get("len_med")) is not None:
        cell["len_meds"].append(w["len_med"])
    for key in ("len_sum", "emoji", "ask"):
        cell[key] += _i(w.get(key)) or 0
    passed = _i(com.get("passed_n"))
    if passed is not None:                              # 判定服务判成了的那几篇才有过了几条
        cell["judged_n"] += n
        cell["passed_n"] += passed
    checks = com.get("checks") if isinstance(com.get("checks"), dict) else {}
    cell["fix"] += _i(checks.get("fix")) or 0
    cell["style_fix"] += _i(checks.get("style_fix")) or 0


def _score_done(cell: dict) -> dict:
    out = {k: v for k, v in cell.items() if k != "len_meds"}
    out["len_med"] = _median_int(cell["len_meds"])     # 每篇帖那一组字数中位的中位
    return out


def _same_cell() -> dict:
    return {"x": 0, "n": 0, "no_rel": 0}


def _stage_cell() -> dict:
    return {"batches": {c: 0 for c in W62_CLASSES}, "give_with_cards": 0, "give_with_same": 0, "give_batches": 0,
            "edits": {c: _edit_cell() for c in W62_OUTCOME_CLASSES}}


def _day_acc() -> dict:
    return {"batches": {c: 0 for c in W62_CLASSES}, "seen": {g: 0 for g in W62_GROUPS},
            "leak_batches": 0, "leak_comments": 0, "give_batches": 0, "give_with_cards": 0, "explore": set(),
            "unmapped_batches": 0, "unmapped_with_cards": 0, "base_same": _same_cell(),
            "edits": {c: _edit_cell() for c in W62_OUTCOME_CLASSES},
            "notes": {c: set() for c in W62_OUTCOME_CLASSES}, "hits": {c: set() for c in W62_OUTCOME_CLASSES},
            "check_rules": {"calls": 0, "must_fix": 0}, "check_rules_unmapped": {"calls": 0, "must_fix": 0},
            "cf_posts": {s: set() for s in RS_STATES}, "score": {}}


def w62(batches, versions, edits, calls, since, until, *, adoption=None, notes=None, scored_before=frozenset(),
        calls_truncated: bool = False, batches_truncated: bool = False, stages: dict | None = None) -> dict:
    """W-62 两组的周报, 纯函数, 只有计数。

    ``batches``: store.report_exposure_batches 的行(要 created_at / exposure / flywheel_arm / project_id);
    ``versions``: {batch_id: [version_id…]}(None = 读不到); ``edits``: store.report_edit_diffs(None = 读不到);
    ``calls``: store.report_tool_calls 回的 rows(check_rules / comments_for / score_comments, 从 ``since`` 往前多读 12 小时;
    None = 读不到);
    ``since`` / ``until``: 北京日(两头都含); ``adoption`` / ``notes``: 同 ``report``, 只给发出去 / 起量那两列(不传 = 读不到)。
    ``scored_before``: 在窗口开头之前就判过评论的那几篇帖(store.report_scored_posts_before; None = 读不到, 那一列是 None):
    ``calls`` 只往前多读 12 小时, 窗口里看到的那一次不一定是那篇的第一次 —— 这几篇整篇不进。
    ``calls_truncated``: ``calls`` 没读全(store.report_tool_calls 碰到了安全上限, 只有最早的那一段; Codex on aw#187)。
    这时靠调用算的几层(check_rules / comments_for / score_comments、双号那天给了读者数那个「漏了」)都是 None、``read`` 里
    calls / first_scores 是 False、``calls_truncated`` 是 True —— 不拿最早那一段冒充读全(后面几天看着一次调用都没有, 漏了
    也看不出来)。读到的那一段只用来认「那天是哪一组」(记下的组是真的, 少的只是后面的)。
    ``batches_truncated``: ``batches`` 没读全(store.report_exposure_batches 碰到了安全上限; W-62 复核 on aw#187)。同上: 靠批次
    算的几层(``batches``、漏了的 ``batches``、``give_with_cards`` / ``give_batches``、``explore_project_days``、``edits``、
    ``outcomes``)都是 None, ``read`` 里 edits / published / hits 是 False、``batches_truncated`` 是 True; 读到的那几批照样
    是「那天是哪一组」的凭据。
    ``stages``: 12-14 那一份项目阶段名单(load_stages 的结果; None = 没给): 给了才有 ``base_same`` 和 totals 的 ``by_stage``。

    回 ``{"rev", "since", "until", "diff_rev", "read", "outcomes_comparable": False, "phrases": None, "phrases_note",
    "days": [一天一行…], "totals": {…}}``, 每一行:
      · ``date`` / ``weekday``(Mon…Sun) / ``stratum``(mon / tue_thu / other) / ``parity``(odd / even);
      · ``group``: 那天的组(``_day_group``), ``g_seen``: 那天记下的组各几次(批次的 holdout 按借卡那天、调用按调用那天);
      · ``batches``: 按类(give / withhold / mixed / off / unknown / before)各几批;
      · ``leaks``: 双号那组(没混的)批次带了卡或规律的几批; comments_for 在双号那天给了读者数的几次 —— 都该是 0;
      · ``give_with_cards`` / ``give_batches``: 单号那组(没混的)带了卡的几批 / 一共几批;
      · ``unmapped_batches`` / ``unmapped_with_cards``: 没接 TV 的项目的批次 / 其中带了卡的(D-188 补; 只列着不比);
      · ``base_same``: {x 单号那组、名单上基础阶段的项目带了至少一张同品类卡的批次, n 那几个项目单号那组一共几批,
        no_rel 其中有卡、卡上一个关系标记都没有的}(没给名单是 None);
      · ``explore_project_days``: 那天有探索臂批次的项目数;
      · ``edits``: {类: {pairs 发出去对上的版数, changed 改过的, ops 句子删 + 加 + 改}}(当前口径);
      · ``check_rules``: {calls, must_fix}(没接 TV 的项目那几次不在里面, 单列在 ``check_rules_unmapped``);
        ``comments_for``: {结局: 几篇帖}; ``score_comments``: {组: 每篇帖第一次的合计};
      · ``outcomes``: {类: {posts, hits}}(两组不可比, 只列着); ``phrases``: None(用词清单还没接上)。
    totals 另有 ``by_stage``: {base / own / unlisted: {batches 按类, give_with_cards, give_with_same, give_batches, edits}}
    (没给名单是 None; edits 读不到是 None)。"""
    s, u = as_day(since), as_day(until)
    days = [s + timedelta(days=i) for i in range((u - s).days + 1)] if u >= s else []
    batches_truncated = bool(batches_truncated) and batches is not None
    have_batches = not batches_truncated                     # 批次没读全: 靠批次算的那几层是 None, 不是只数最早那一段
    have_versions = versions is not None and have_batches
    have_edits = have_versions and edits is not None
    by_version = (adoption or {}).get("by_version") if adoption is not None else None
    have_pub = have_versions and isinstance(by_version, dict)
    have_hit = have_pub and notes is not None
    calls_truncated = bool(calls_truncated) and calls is not None
    have_calls = calls is not None and not calls_truncated  # 没读全的不算读到了: 那几层是 None, 不是只数最早那一段
    have_first = have_calls and scored_before is not None   # 每篇帖第一次: 还要知道窗口之前判过哪几篇
    earlier = set(scored_before or ())
    acc = {d: _day_acc() for d in days}
    have_stages = isinstance(stages, dict)
    by_stage = {st: _stage_cell() for st in STAGE_CELLS}

    for b in batches or ():
        a = acc.get(bj_day(b.get("created_at")))
        if a is None:
            continue
        exp = b.get("exposure")
        cls = batch_class(exp)
        a["batches"][cls] += 1
        stage = stage_of(b.get("project_id"), stages) if have_stages else None
        sc = by_stage[stage] if stage else None
        if sc is not None:
            sc["batches"][cls] += 1
        if isinstance(exp, dict):
            holdout = exp.get("holdout")
            if isinstance(holdout, dict) and holdout.get("group") in W62_GROUPS:
                borrowed_on = acc.get(_day_or_none(holdout.get("day")))
                if borrowed_on is not None:
                    borrowed_on["seen"][holdout["group"]] += 1
            cards = exp.get("cards") if isinstance(exp.get("cards"), list) else []
            pats = exp.get("patterns") if isinstance(exp.get("patterns"), list) else []
            if cls == "withhold" and (cards or pats):
                a["leak_batches"] += 1
            if cls == "give":
                a["give_batches"] += 1
                a["give_with_cards"] += int(bool(cards))
                same, no_rel = _same_cat(exp)
                if sc is not None:
                    sc["give_batches"] += 1
                    sc["give_with_cards"] += int(bool(cards))
                    sc["give_with_same"] += int(same)
                if stage == "base":
                    a["base_same"]["n"] += 1
                    a["base_same"]["x"] += int(same)
                    a["base_same"]["no_rel"] += int(no_rel)
            elif cls == UNMAPPED:                       # 没接 TV 的: 只列着, 不进漏了 / 单号带卡
                a["unmapped_batches"] += 1
                a["unmapped_with_cards"] += int(bool(cards))
        if b.get("flywheel_arm") == "explore" and b.get("project_id"):
            a["explore"].add(str(b["project_id"]))
        if cls not in W62_OUTCOME_CLASSES or not have_versions:
            continue
        for vid in versions.get(str(b.get("id"))) or ():
            e = edits.get(str(vid)) if have_edits else None
            if isinstance(e, dict) and e.get("rev") == DIFF_REV:
                for cell in (a["edits"][cls],) + ((sc["edits"][cls],) if sc is not None else ()):
                    cell["pairs"] += 1
                    cell["changed"] += int(e.get("changed") is True)
                    cell["ops"] += sum(_i(e.get(k)) or 0 for k in ("removed", "added", "edited"))
            link = by_version.get(str(vid)) if have_pub else None
            if isinstance(link, dict) and link.get("note_id"):
                nid = str(link["note_id"])
                a["notes"][cls].add(nid)
                if have_hit and str((notes.get(nid) or {}).get("tier") or "") in HIT_TIERS:
                    a["hits"][cls].add(nid)

    cf_by_post: dict[str, list[tuple[datetime, str]]] = {}
    firsts: dict[str, tuple] = {}
    for idx, c in enumerate(calls or ()):
        at = _ts(c.get("at")) if isinstance(c, dict) else None
        if at is None:
            continue
        a = acc.get(at.astimezone(CN_TZ).date())
        meta = c.get("meta") if isinstance(c.get("meta"), dict) else {}
        tool = c.get("tool") or meta.get("tool")
        w = meta.get("w62") if isinstance(meta.get("w62"), dict) else None
        g = w.get("g") if w is not None and w.get("g") in W62_GROUPS else None
        com = meta.get("comments") if isinstance(meta.get("comments"), dict) else {}
        post8 = com.get("post8") if isinstance(com.get("post8"), str) and com.get("post8") else None
        if a is not None and g:
            a["seen"][g] += 1
        if tool == "check_rules":
            rules = meta.get("rules")
            if a is not None and isinstance(rules, dict):
                # 没接 TV 的项目那一次(w62.g 是 unmapped): 单列, 不归到那天的组
                cell = a["check_rules_unmapped"] if g == UNMAPPED else a["check_rules"]
                cell["calls"] += 1
                cell["must_fix"] += _i(rules.get("must_fix")) or 0
        elif tool == "comments_for" and w is not None:
            rs = w.get("rs") if w.get("rs") in RS_STATES else None
            if post8 and g:
                cf_by_post.setdefault(post8, []).append((at, g))
            if a is not None and rs:
                a["cf_posts"][rs].add(post8 or f"row:{idx}")
                if g == "withhold" and rs == "given":
                    a["leak_comments"] += 1
        elif tool == "score_comments" and post8:
            if post8 not in firsts or at < firsts[post8][0]:
                firsts[post8] = (at, w, com)          # 每篇帖的第一次(往前多读的 12 小时也算: 那篇的第一次在窗口外就不进)

    for post8, (at, w, com) in firsts.items():
        a = acc.get(at.astimezone(CN_TZ).date())
        if a is None or w is None or post8 in earlier:  # 第一次在窗口外(往前多读的 12 小时里, 或更早), 或者是 W-62 之前判的
            continue
        prior = [x for x in cf_by_post.get(post8, ()) if x[0] <= at and at - x[0] <= SESSION]
        if prior:
            group, basis = max(prior, key=lambda x: x[0])[1], "cf"
        elif w.get("g") in W62_GROUPS:
            group, basis = w["g"], "own"
        else:
            continue
        _score_add(a["score"].setdefault(group, _score_cell()), basis, w, com)

    rows = []
    tot_days = {g: 0 for g in DAY_GROUPS}
    tot_strata = {g: {st: 0 for st in STRATA} for g in DAY_GROUPS}
    tot_batches = {c: 0 for c in W62_CLASSES}
    tot_edits = {c: _edit_cell() for c in W62_OUTCOME_CLASSES}
    tot_notes = {c: set() for c in W62_OUTCOME_CLASSES}
    tot_hits = {c: set() for c in W62_OUTCOME_CLASSES}
    tot_rules = {g: {"calls": 0, "must_fix": 0} for g in DAY_GROUPS}
    tot_rules_unmapped = {"calls": 0, "must_fix": 0}
    tot_same = _same_cell()
    tot_cf = {st: set() for st in RS_STATES}
    tot_score: dict[str, dict] = {}
    leak_b = leak_c = give_cards = give_n = explore = unmapped_n = unmapped_cards = 0
    for d in days:
        a = acc[d]
        group = _day_group(d, a["seen"])
        rows.append({
            "date": d.isoformat(), "weekday": WEEKDAYS[d.weekday()], "stratum": _stratum(d),
            "parity": "odd" if d.day % 2 else "even", "group": group, "g_seen": dict(a["seen"]),
            "batches": dict(a["batches"]) if have_batches else None,
            "leaks": {"batches": a["leak_batches"] if have_batches else None,
                      "comments": a["leak_comments"] if have_calls else None},
            "give_with_cards": a["give_with_cards"] if have_batches else None,
            "give_batches": a["give_batches"] if have_batches else None,
            "unmapped_batches": a["unmapped_batches"] if have_batches else None,
            "unmapped_with_cards": a["unmapped_with_cards"] if have_batches else None,
            "base_same": dict(a["base_same"]) if have_batches and have_stages else None,
            "explore_project_days": len(a["explore"]) if have_batches else None,
            "edits": {c: dict(v) for c, v in a["edits"].items()} if have_edits else None,
            "check_rules": dict(a["check_rules"]) if have_calls else None,
            "check_rules_unmapped": dict(a["check_rules_unmapped"]) if have_calls else None,
            "comments_for": {st: len(v) for st, v in a["cf_posts"].items()} if have_calls else None,
            "score_comments": {g: _score_done(v) for g, v in a["score"].items()} if have_first else None,
            "outcomes": {c: {"posts": len(a["notes"][c]) if have_pub else None,
                             "hits": len(a["hits"][c]) if have_hit else None} for c in W62_OUTCOME_CLASSES},
            "phrases": None,
        })
        tot_days[group] += 1
        tot_strata[group][_stratum(d)] += 1
        for c in W62_CLASSES:
            tot_batches[c] += a["batches"][c]
        for c in W62_OUTCOME_CLASSES:
            for k in ("pairs", "changed", "ops"):
                tot_edits[c][k] += a["edits"][c][k]
            tot_notes[c] |= a["notes"][c]
            tot_hits[c] |= a["hits"][c]
        tot_rules[group]["calls"] += a["check_rules"]["calls"]
        tot_rules[group]["must_fix"] += a["check_rules"]["must_fix"]
        for k in ("calls", "must_fix"):
            tot_rules_unmapped[k] += a["check_rules_unmapped"][k]
        for k in ("x", "n", "no_rel"):
            tot_same[k] += a["base_same"][k]
        for st in RS_STATES:
            tot_cf[st] |= a["cf_posts"][st]
        for g, cell in a["score"].items():
            t = tot_score.setdefault(g, _score_cell())
            for k, v in cell.items():
                t[k] = t[k] + v
        leak_b += a["leak_batches"]
        leak_c += a["leak_comments"]
        give_cards += a["give_with_cards"]
        give_n += a["give_batches"]
        unmapped_n += a["unmapped_batches"]
        unmapped_cards += a["unmapped_with_cards"]
        explore += len(a["explore"])

    totals = {
        "days": tot_days, "days_by_stratum": tot_strata, "batches": tot_batches if have_batches else None,
        "leaks": {"batches": leak_b if have_batches else None, "comments": leak_c if have_calls else None},
        "give_with_cards": give_cards if have_batches else None, "give_batches": give_n if have_batches else None,
        "unmapped_batches": unmapped_n if have_batches else None,
        "unmapped_with_cards": unmapped_cards if have_batches else None,
        "base_same": tot_same if have_batches and have_stages else None,
        "by_stage": ({st: {**{k: v for k, v in cell.items() if k != "edits"},
                           "edits": cell["edits"] if have_edits else None} for st, cell in by_stage.items()}
                     if have_batches and have_stages else None),
        "explore_project_days": explore if have_batches else None,
        "edits": tot_edits if have_edits else None,
        "check_rules": tot_rules if have_calls else None,
        "check_rules_unmapped": tot_rules_unmapped if have_calls else None,
        "comments_for": {st: len(v) for st, v in tot_cf.items()} if have_calls else None,
        "score_comments": {g: _score_done(v) for g, v in tot_score.items()} if have_first else None,
        "outcomes": {c: {"posts": len(tot_notes[c]) if have_pub else None, "hits": len(tot_hits[c]) if have_hit else None}
                     for c in W62_OUTCOME_CLASSES},
    }
    return {"rev": W62_REPORT_REV, "since": s.isoformat(), "until": u.isoformat(), "diff_rev": DIFF_REV,
            "read": {"edits": have_edits, "calls": have_calls, "first_scores": have_first, "published": have_pub,
                     "hits": have_hit, "calls_truncated": calls_truncated, "batches_truncated": batches_truncated},
            "outcomes_comparable": False, "phrases": None, "phrases_note": PHRASES_NOTE,
            "days": rows, "totals": totals}


# ── 印出来 ──────────────────────────────────────────────────────────────────────────────────────────────────────
_CLASS_ZH = {"give": "给", "withhold": "不给", "mixed": "混了", "off": "开关关着", UNMAPPED: "没接TV(不分组)",
             "unknown": "不知道", "before": "W-62 之前"}
_STAGE_ZH = {"base": "基础阶段", "own": "自己的卡够了", "unlisted": "名单外"}
STAGES_MISSING_LINE = "没给 12-14 的项目阶段名单(--stages), 基础阶段带同品类卡和按阶段分层这两栏不算"
_DAYG_ZH = {"give": "给", "withhold": "不给", "off": "开关关着", "none": "没有记录"}
_RS_ZH = {"given": "给了", "withheld": "双号没给", "cold": "缓存还冷", "thin": "读者不够数", "off": "读者数关着"}
_STRATA_ZH = {"mon": "周一", "tue_thu": "周二到四", "other": "其他"}


def _edits_text(cell: dict | None) -> str:
    if cell is None:
        return "读不到"
    return f"改过 {cell['changed']}/{cell['pairs']} 对、句子动了 {cell['ops']} 处"


def _score_text(cell: dict) -> str:
    return (f"{cell['posts']} 篇帖(按 comments_for 归组 {cell['from_cf']}、按自己那一次 {cell['own']}), 评论 {cell['n']} 条, "
            f"每篇字数中位的中位 {_n(cell['len_med'])}, 带表情或贴纸 {cell['emoji']}/{cell['n']}, "
            f"带问号 {cell['ask']}/{cell['n']}, 判过的 {cell['judged_n']} 条里过了 {cell['passed_n']}, "
            f"要改 {cell['fix']}, 写法要改 {cell['style_fix']}")


CALLS_TRUNCATED_LINE = ("注意: 调用留痕超过了安全上限, 没读全(只读到最早的一段): check_rules / comments_for / score_comments 和"
                        "「双号那天给了读者数」这几栏这次写「不全」、不算; 天的组只按读到的那一段和批次认。"
                        "把窗口改小(--since / --until)或者加 --project 再跑。")


def format_w62(rep: dict) -> str:
    t = rep["totals"]
    read = rep.get("read") or {}
    # 调用留痕没读全时, 靠它算的那几栏写「不全」(不是「读不到」, 也不是只数了最早那一段的数); 批次没读全时同样(bmiss)
    miss = "不全" if read.get("calls_truncated") else "读不到"
    bmiss = "不全" if read.get("batches_truncated") else "读不到"

    def _c(v) -> str:
        return miss if v is None else str(v)

    def _b(v) -> str:
        return bmiss if v is None else str(v)

    def _xn(x, n) -> str:
        return bmiss if x is None or n is None else f"{x}/{n}"

    lines = [
        f"W-62 两组(北京日 {rep['since']} ~ {rep['until']}; 单号给、双号不给经验卡和已验证规律; 只有计数, 不给比率和 p 值)",
        "读法见 docs/deskcore.md §3.44: 只在先登记好的窗口里比; 不知道 / 混了 / 开关关着 / W-62 之前 / 部署那天单列, "
        "照报条数; 发出去和起量两列只列着, 两组不可比(D-181 的主指标不变); 读不到的写「读不到」, 没读全的写「不全」。",
    ]
    if miss == "不全":
        lines.append(CALLS_TRUNCATED_LINE)
    if bmiss == "不全":
        lines.append(BATCHES_TRUNCATED_LINE)
    lines += [
        "天数: " + "、".join(f"{_DAYG_ZH[g]} {t['days'][g]} 天" for g in DAY_GROUPS)
        + " (" + "; ".join(f"{_DAYG_ZH[g]}: " + " ".join(f"{_STRATA_ZH[st]} {t['days_by_stratum'][g][st]}" for st in STRATA)
                           for g in ("give", "withhold")) + ")",
        "批次: " + (bmiss if t["batches"] is None else "、".join(f"{_CLASS_ZH[c]} {t['batches'][c]}" for c in W62_CLASSES)),
        f"漏了(都该是 0): 双号那组的批次带了卡或规律 {_b(t['leaks']['batches'])} 个; "
        f"双号那天 comments_for 给了读者数 {_c(t['leaks']['comments'])} 次",
        f"单号那组带了卡的批次: {_xn(t['give_with_cards'], t['give_batches'])}",
        f"没接 TV 的项目(不分组, 单双号都照常给, 只列着不比): 批次 {_b(t['unmapped_batches'])} 个、其中带了卡的 "
        f"{_b(t['unmapped_with_cards'])} 个; check_rules "
        + (miss if t["check_rules_unmapped"] is None
           else f"{t['check_rules_unmapped']['calls']} 次 {t['check_rules_unmapped']['must_fix']} 条必须改"),
        f"探索臂的项目天: {_b(t['explore_project_days'])}(拿探索臂比规律只看单号那几天)",
    ]
    bs = t["base_same"]
    if t["batches"] is None:
        lines.append(f"单号那组、基础阶段的项目带了同品类卡的批次: {bmiss}")
    elif bs is None:
        lines.append(STAGES_MISSING_LINE)
    else:
        lines.append(f"单号那组、基础阶段的项目带了至少一张同品类卡的批次(外部参考卡不算; 名单是 12-14 那一份): "
                     f"{bs['x']}/{bs['n']}(有卡、卡上一个关系标记都没有的 {bs['no_rel']} 个)")
        by = t["by_stage"]

        def _stage_text(cell: dict) -> str:
            ed = cell["edits"]
            return (f"批次 " + "/".join(str(cell["batches"][c]) for c in ("give", "withhold", "mixed")) + "(给/不给/混), "
                    f"单号带卡 {cell['give_with_cards']}/{cell['give_batches']}、带同品类卡 {cell['give_with_same']}, "
                    "人改了多少 " + (bmiss if ed is None else
                                    "; ".join(f"{_CLASS_ZH[c]} {_edits_text(ed[c])}" for c in ("give", "withhold"))))
        lines.append("按 12-14 的项目阶段分层: " + "; ".join(f"{_STAGE_ZH[st]}: {_stage_text(by[st])}"
                                                       for st in STAGE_CELLS))
    ed = t["edits"]
    lines.append(f"人改了多少(tv_edit_diffs, 口径 {rep['diff_rev']}): " + (
        bmiss if ed is None else "; ".join(f"{_CLASS_ZH[c]} {_edits_text(ed[c])}" for c in W62_OUTCOME_CLASSES)))
    cr = t["check_rules"]
    lines.append("check_rules 必须改(按调用那天的组): " + (
        miss if cr is None else "; ".join(f"{_DAYG_ZH[g]}的日子 {cr[g]['calls']} 次 {cr[g]['must_fix']} 条"
                                          for g in DAY_GROUPS if cr[g]["calls"] or g in ("give", "withhold"))))
    cf = t["comments_for"]
    lines.append("comments_for(按帖): " + (
        miss if cf is None else "、".join(f"{_RS_ZH[st]} {cf[st]}" for st in RS_STATES)))
    sc = t["score_comments"]
    lines.append("score_comments(每篇帖第一次, 窗口之前判过的整篇不算; 按同一篇帖前 12 小时里最近那次 comments_for 的组归; "
                 "没有的按它自己那一次):")
    if sc is None:
        lines.append("  " + miss)
    else:
        groups = [g for g in W62_GROUPS if g in sc] + sorted(g for g in sc if g not in W62_GROUPS)
        lines += [f"  {_DAYG_ZH.get(g, g)}: {_score_text(sc[g])}" for g in groups] or ["  (没有)"]
    lines.append("发出去 / 起量(两组不可比, 只列着): " + "; ".join(
        f"{_CLASS_ZH[c]} {_b(t['outcomes'][c]['posts'])} 篇、起量 {_b(t['outcomes'][c]['hits'])}" for c in W62_OUTCOME_CLASSES))
    lines.append(f"稿里用词的占比: {rep.get('phrases_note') or PHRASES_NOTE}")
    lines += ["", "逐日: 日期 星期 单双 那天的组 | 批次 给/不给/混/关/没接/不知道/之前 | 漏 批/评 | 单号带卡 | 没接 带卡/批 | "
                  "基础同品类 | 探索 | 改过/对 给;不给 | 必须改(没接) | comments_for 给了/没给/冷/少/关 | 首判帖 给/不给/关"]
    rows = rep["days"]
    lead = 0
    while (lead < len(rows) and rows[lead]["group"] == "none"
           and not any((rows[lead]["batches"] or {}).get(c) for c in ("give", "withhold", "mixed", "off", UNMAPPED))):
        lead += 1
    if lead:
        lines.append(f"  ({rows[0]['date']} ~ {rows[lead - 1]['date']} 这 {lead} 天没有 W-62 的记录, 不逐日列)")
    for r in rows[lead:]:
        bt = bmiss if r["batches"] is None else "/".join(str(r["batches"][c]) for c in W62_CLASSES)
        ed = r["edits"]
        edt = bmiss if ed is None else ";".join(f"{ed[c]['changed']}/{ed[c]['pairs']}" for c in ("give", "withhold"))
        cr = r["check_rules"]
        cft = miss if r["comments_for"] is None else "/".join(str(r["comments_for"][st]) for st in RS_STATES)
        sct = miss if r["score_comments"] is None else "/".join(
            str((r["score_comments"].get(g) or {}).get("posts", 0)) for g in ("give", "withhold", "off"))
        crt = miss if cr is None else f"{cr['must_fix']}({r['check_rules_unmapped']['must_fix']})"
        bst = "-" if r["base_same"] is None and r["batches"] is not None else _xn(
            *((r["base_same"]["x"], r["base_same"]["n"]) if r["base_same"] is not None else (None, None)))
        lines.append(f"  {r['date']} {r['weekday']} {'单' if r['parity'] == 'odd' else '双'} {_DAYG_ZH[r['group']]:<4} | {bt} | "
                     f"{_b(r['leaks']['batches'])}/{_c(r['leaks']['comments'])} | "
                     f"{_xn(r['give_with_cards'], r['give_batches'])} | "
                     f"{_xn(r['unmapped_with_cards'], r['unmapped_batches'])} | {bst} | "
                     f"{_b(r['explore_project_days'])} | {edt} | {crt} | {cft} | {sct}")
    return "\n".join(lines)
