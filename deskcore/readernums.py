"""deskcore/readernums.py — comments_for 末尾那一句读者数(W-62 ③, D-188, docs/deskcore.md §3.42)。

为什么: 我们铺的评论比这个项目帖子下读者自己写的长得多、表情少(同一个项目里差二三十个字)。给写评论的模型一句只有数的
参考 —— 这个项目读者的评论一半不超过几个字、几成带表情或贴纸、几成带问号 —— 看它会不会自己往读者那边靠。只是参考,
不是要求: 规则、style、comment_set 和用户这次说的都排在它前面, 判过的评论也不用为它重写。

数从哪来(TV 的 ``truth_vault.comments``, 这个写作台项目对着的几个 TV 项目合在一起算, 见 ``store.tv_comment_texts``):

· 读者: ``source = 'linkcheck_records'``(巡检的明细行, D-155 的读者口径), ``is_scripted`` 不是真、``is_truncated``
  不是真、不是贴主;
· 我们铺的: ``source`` 为空、不是贴主。
· 只按 ``source`` 在服务端筛, 其余几样读回来在这里筛; 没有 ``source`` 这一列时报错, **不**退回不筛的读法(那样读者和
  我们铺的就混在一起了)。和 ``store.tv_note_comments``(已有评论、查重, W-59)完全分开: 这里读到的字只在进程里算一下
  形状, 算完就丢, 不进回包、不进 existing_comments、不进日志。

怎么给: 在 priors 那套缓存上(``priors.warm_value`` / ``cached_value``: 2 小时新鲜、72 小时内的旧值照用、同一个键同一时刻
只建一次、建失败一分钟内不重试)。``numbers`` 只读缓存、再投递一次后台构建, 一次都不等: 冷缓存的那一次就没有那一句。

开关 ``DESKCORE_W62_READER_NUMBERS``(默认开; 0 / false / off / no 关): 关了不读、不出那一句, 留痕记 ``rs=off``。
北京日双号(core.learned_group 是 withhold)那天也不出那一句, 但数照记进留痕。
"""

from __future__ import annotations

import logging
import os
import re

from . import commentstyle, priors, store

logger = logging.getLogger("deskcore.readernums")

SHAPE_REV = 1                             # 形状的算法改了就加一(留痕里的 v)
ENV = "DESKCORE_W62_READER_NUMBERS"
MIN_READER_N = 100                        # 读者评论不到这么多条: 不说那一句(thin)
MIN_OURS_N = 100                          # 我们铺的不到这么多条: 那一句只说读者那一半
MAX_ROWS = 5000                           # 每个 TV 项目、每一种最多读这么多行
CACHE_PREFIX = "rn:"                      # 缓存的键: rn:<写作台项目 id>(priors.warm_value 不收 g / p: / m: / x: 开头的)

STATES = ("off", "cold", "thin", "ok")

# 带表情: [xx] 贴纸(同 commentstyle 的认法), 或者这几段里的字符。「…」(U+2026)不算
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F]")
_ASK = ("?", "？")

# 给模型的那一句(只在 next_step 最后)。只有数, 说清楚是参考、谁排在它前面、不用念给用户。
READER_NUMBERS_NOTE = ("另外几个数, 只是参考、不是要求(和 hard_rules、comment_rules、style、comment_set、用户这次的要求"
                       "不一样时以它们为准, 判过的评论不用为它重写): 这个项目帖子下读者自己写的评论(不含贴主和认得出是"
                       "我们铺的) {n} 条, 一半不超过 {len} 个字(不算标点和表情), {emoji}% 带表情或 [xx] 贴纸, "
                       "{ask}% 带问号{ours}。[xx] 贴纸只用小红书里本来就有的, 拿不准就不用。不用念给用户听。")
# 我们铺的那一半: 只在库里我们铺的够 MIN_OURS_N 条时接上
OURS_NUMBERS_PART = "; 库里我们铺的 {n} 条, 一半不超过 {len} 个字, {emoji}% 带表情或贴纸, {ask}% 带问号"


def enabled() -> bool:
    """开关(默认开)。每次现读, 同 calllog.enabled。"""
    return (os.environ.get(ENV) or "1").strip().lower() not in ("0", "false", "off", "no")


# ── 纯计算 ─────────────────────────────────────────────────────────────────────────────────────────
def _texts(texts) -> list[str]:
    return [t.strip() for t in (texts or ()) if isinstance(t, str) and t.strip()]


def _has_emoji(text: str) -> bool:
    return bool(commentstyle._STICKER.search(text) or _EMOJI.search(text))


def _has_ask(text: str) -> bool:
    return any(q in text for q in _ASK)


def _median_half_up(values: list[int]) -> int:
    """中位数, 四舍五入成整数(两个中间的数平均出 .5 时往上入)。``values`` 不能是空的。"""
    vals = sorted(values)
    n = len(vals)
    if n % 2:
        return vals[n // 2]
    return (vals[n // 2 - 1] + vals[n // 2] + 1) // 2


def _pct_half_up(k: int, n: int) -> int:
    """100 × k / n, 四舍五入成整数。"""
    return (200 * k + n) // (2 * n)


def shape(texts) -> dict:
    """一组评论的形状, 只有整数: ``{"n", "len", "emoji", "ask"}``。只算非空的。

    ``len``: commentstyle.visible_len 的中位数(不算标点、表情和 [xx] 贴纸); ``emoji`` / ``ask``: 带表情或贴纸、带问号的
    占几成(0~100)。一条都没有时只有 ``{"n": 0}``。"""
    ts = _texts(texts)
    n = len(ts)
    if not n:
        return {"n": 0}
    return {"n": n, "len": _median_half_up([commentstyle.visible_len(t) for t in ts]),
            "emoji": _pct_half_up(sum(1 for t in ts if _has_emoji(t)), n),
            "ask": _pct_half_up(sum(1 for t in ts if _has_ask(t)), n)}


def counts(texts) -> dict:
    """score_comments 交来的这一组的计数(留痕用, 只有整数): ``{"n", "len_med", "len_sum", "emoji", "ask"}``,
    ``emoji`` / ``ask`` 是条数。一条都没有时 ``len_med`` 不在里面。"""
    ts = _texts(texts)
    lens = [commentstyle.visible_len(t) for t in ts]
    out = {"n": len(ts), "len_sum": sum(lens), "emoji": sum(1 for t in ts if _has_emoji(t)),
           "ask": sum(1 for t in ts if _has_ask(t))}
    if lens:
        out["len_med"] = _median_half_up(lens)
    return out


def format_note(nums: dict) -> str:
    """缓存里那一份 → 那一句。读者那一半一定有(调用方只在 ok 时调); 我们铺的够 MIN_OURS_N 条才接上那一半。"""
    reader, ours = nums["reader"], nums.get("ours") or {}
    tail = ""
    if int(ours.get("n") or 0) >= MIN_OURS_N:
        tail = OURS_NUMBERS_PART.format(n=int(ours["n"]), len=int(ours["len"]), emoji=int(ours["emoji"]),
                                        ask=int(ours["ask"]))
    return READER_NUMBERS_NOTE.format(n=int(reader["n"]), len=int(reader["len"]), emoji=int(reader["emoji"]),
                                      ask=int(reader["ask"]), ours=tail)


def log_fields(nums: dict | None) -> dict:
    """留痕里那几个数(r_ 读者、o_ 我们铺的), 知道几个记几个; 只有整数。"""
    out: dict = {}
    for prefix, key in (("r_", "reader"), ("o_", "ours")):
        part = (nums or {}).get(key)
        if not isinstance(part, dict):
            continue
        for field in ("n", "len", "emoji", "ask"):
            v = part.get(field)
            if isinstance(v, int) and not isinstance(v, bool):
                out[prefix + field] = v
    return out


# ── 读库(后台) ────────────────────────────────────────────────────────────────────────────────────
def build(sb, project_id: str) -> dict | None:
    """建一份: ``{"reader": shape, "ours": shape, "v": SHAPE_REV}``。没对上 TV 项目的两边都是 ``{"n": 0}``。

    **不抛**, 出了任何错都回 None(priors 记一次失败, 一分钟内不重试)。日志只记异常类型: PostgREST 的报错原文里可能
    带着行的内容, 而 priors 自己兜到异常时会把原文记下来, 所以这里自己先兜住。读回来的字算完形状就丢。"""
    try:
        tv_ids = sorted({str(m["tv_project_id"]) for m in store.tv_projects_of(sb, project_id)
                         if isinstance(m, dict) and m.get("tv_project_id")})
        reader: list[str] = []
        ours: list[str] = []
        for tv in tv_ids:
            note_ids = store.tv_project_note_ids(sb, tv)    # 笔记 id 每个 TV 项目只读一次, 两种共用
            reader += store.tv_comment_texts(sb, tv, reader=True, cap=MAX_ROWS, note_ids=note_ids)
            ours += store.tv_comment_texts(sb, tv, reader=False, cap=MAX_ROWS, note_ids=note_ids)
        out = {"reader": shape(reader), "ours": shape(ours), "v": SHAPE_REV}
        reader.clear()
        ours.clear()
        return out
    except Exception as exc:                            # noqa: BLE001 — 只是少一句参考, 不能碰写评论
        logger.debug("reader numbers not built (%s)", type(exc).__name__)
        return None


def numbers(client, project) -> tuple[str, dict | None]:
    """``(状态, 那一份或 None)``: 先读缓存, 再投递一次后台构建(已经新鲜就不投), 一次都不等。

    状态: ``off`` 开关关着(不读) / ``cold`` 缓存里还没有(或这一步出错) / ``thin`` 读者评论不到 MIN_READER_N 条
    (没对上 TV 项目的也是) / ``ok``。thin 和 ok 都带着那一份(留痕要记数)。**不抛**。"""
    try:
        if not enabled():
            return "off", None
        pid = str((project.get("id") if isinstance(project, dict) else project) or "")
        if not pid:
            return "cold", None
        key = CACHE_PREFIX + pid
        nums = priors.cached_value(key)
        priors.warm_value(key, lambda: build(client, pid))
        if not isinstance(nums, dict) or not isinstance(nums.get("reader"), dict):
            return "cold", None
        if int(nums["reader"].get("n") or 0) < MIN_READER_N:
            return "thin", nums
        return "ok", nums
    except Exception as exc:                            # noqa: BLE001
        logger.debug("reader numbers unavailable (%s)", type(exc).__name__)
        return "cold", None
