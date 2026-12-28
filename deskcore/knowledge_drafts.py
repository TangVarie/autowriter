"""deskcore/knowledge_drafts.py — 自动起草知识包的单子: 面板下单、写作台存单、三省六部的 worker 起草(D-238 续, 2026-12-18)。

owner 12-18: 「一个知识包基础知识从哪里来？能不能直接从网络或者小红书进行一些搜索来奠基, 总不能直接让运营一条条手填,
运营是核实以及补充」; 「网页搜索用模型自带搜索, 然后小红书用我们的 linkcheck 的实时端口」。

**分工**(写作台照旧一次模型都不调):

  · **运营面板**(linkcheck「行业知识」页): 在一个包下面填「要覆盖什么」(``scope``)、几个小红书搜索词(``seeds``)、想要多少条
    (``want``)和自己的名字。面板用它自己的小红书实时端口(TikHub 搜笔记、拉热评, TikHub 不通换 SocialDataX, 走它自己的计费和
    月上限)采一份摘要(``material``), 连同单子交给写作台(``POST /ops/knowledge``, ``action=draft``)。不填搜索词就不采,
    只按 scope 起草。
  · **写作台**(这里): 校验; 收拾摘要(截长、丢超出的、去掉带控制字符或像在给 AI 下指令的句子); 存一行进
    ``autowriter.knowledge_draft_jobs``(migrations/030)。一个包同时只能有一单在排队或在起草(030 的部分唯一索引兜底),
    全部包加起来最多 ``OPEN_MAX`` 单。面板看一个包时一并回这个包最近几单(``recent_jobs``, 不回摘要原文)。
  · **三省六部 worker**(sanshengliubu 的 knowledge_draft, 开关 ``KNOWLEDGE_DRAFT_JOBS``): 认领; 先用摘要定题(大家真在问什么、
    真怎么说); 题分两种(D-240):
      - **事实**: 用模型自带的网页搜索逐题查权威出处起草; 出处必须是那次搜索真搜到的链接, 小红书、知乎这类帖子不算
        事实的出处。
      - **用户视角**(owner 12-18: 「有些信息就是小红书里面的, 独特的用户视角, 不应该不采纳啊」): 大家的真实体验、担心、
        圈内说法, 依据是摘要里编号对得上的笔记和 / 或那次搜到的帖子; 出处多一行「小红书用户说法(搜「词」, N 篇笔记)」
        (没有链接, 摘要本来就不带笔记号); 一律「小心说」, 注意前面固定一句「这是用户的说法和体验, 不是官方结论」。
    用 ``knowledge.add_drafts`` 只新增待核条目(名字记「自动起草」); 结果写回单子(``result`` / ``error_class``)。
  · **没核过的永远不进写手的资料**: 起草的先存成待核, 写手看不到; 团队在面板上看过、改过、填名字点「核过」才给写手。
    worker 开了机器核对(D-298)以后, 它另起一次请求逐句拿官方原文核, 每一句都对得上的直接存成已核(核对人「机器核对」),
    其余的照旧待核。单子的 ``result`` 多三个数: ``passed``(核过的)、其中 ``fixed``(改过几处的)、``held``(留给人的)。

**摘要**(``material``, v1)—— 面板写、worker 读, 形状只在这里定义一次::

    {"v": 1, "source": "xhs", "collected_at": "2026-12-18T08:00:00Z",
     "queries": [{"q": "搜索词", "notes": 20}],
     "notes": [{"q": "搜索词", "title": "笔记标题", "text": "正文开头", "likes": 123, "comments": ["热评", "..."]}]}

  · 不收作者、笔记号、链接、图片: 只要「大家在问什么、怎么说、自己经历了什么」。多交的键丢掉。
  · 上限: ``queries`` ≤ ``SEEDS_MAX``; ``notes`` ≤ ``NOTES_MAX``; 标题 ≤ ``NOTE_TITLE_MAX`` 字、正文 ≤ ``NOTE_TEXT_MAX`` 字、
    每条笔记热评 ≤ ``NOTE_COMMENTS_MAX`` 条、每条 ≤ ``COMMENT_MAX`` 字。超长的截断、超出的丢掉, 不报错; 收拾完整份
    (UTF-8 的 JSON)超过 ``MATERIAL_MAX_BYTES`` 才拒。

**单子的状态**: ``pending``(排队)→ ``running``(worker 认领了, 带心跳)→ ``done`` / ``failed``。失败只存类别
(``error_class``, 见 ``ERROR_WORDS``), 面板翻成中文。日志只记包代号、单号前 8 位、条数和状态, 不记 scope、搜索词、摘要和名字。
"""

from __future__ import annotations

import json
import time
import unicodedata
from datetime import datetime, timezone

from . import context as _ctx

TABLE = "knowledge_draft_jobs"
STATUSES = ("pending", "running", "done", "failed")
OPEN_STATUSES = ("pending", "running")

SCOPE_MAX = 200
SEEDS_MAX = 5
SEED_MAX = 20
WANT_MIN = 5
WANT_MAX = 40
WANT_DEFAULT = 20
OPEN_MAX = 3
NOTES_MAX = 40
NOTE_TITLE_MAX = 60
NOTE_TEXT_MAX = 200
NOTE_COMMENTS_MAX = 8
COMMENT_MAX = 80
MATERIAL_MAX_BYTES = 128 * 1024        # 上面几个上限都顶满约 110 KB(一个汉字 3 字节), 留点余量
RECENT_SHOWN = 5
STALE_MINUTES = 30                 # 排队 / 起草这么久没动静, 面板提醒一句(worker 自己按它的设置回收)

# worker 写回的失败类别 → 面板上的一句话。认不出的照「起草没成（类别）」说。三省六部 knowledge_draft 现在会写的就是这十种
# (drafting.py 的 Outcome、runner.py 的 monthly_cap / stale / internal), 那边加了新的这里跟着补。有的单子起草进去几条之后才停
# (状态是做完、类别照记, 面板两样一起显示), 所以话里不说「一条都没有」。
ERROR_WORDS = {
    "no_web_search": "模型这次没有真的上网搜（中转端口可能不支持模型自带的网页搜索）：这一单没起草，截图发 owner",
    "budget": "这一单花到了单子的预算上限，停下了：已经起草的留着，剩下的可以再下一单",
    "monthly_cap": "这个月的自动起草额度用完了：下个月再下，或者找 owner 调额度",
    "model_error": "模型这会儿连不上或一直出错：过一会儿再下一单",
    "bad_output": "模型交回来的格式一直不对：过一会儿再下一单",
    "pack_gone": "这个知识包不在了",
    "pack_full": "这个包满了（最多 500 条）：先退役几条不用的，再下单",
    "stale": "起草中断了（worker 重启或卡住）：再下一单",
    "internal": "自动起草的程序自己出了错，重试过还是没做完：过一会儿再下一单，还是这样就截图发 owner",
    "nothing_new": "这次没起草出新的条目（想到的题包里都有了，或者都没找到靠得住的出处）",
}

_JOB_COLS = ("id, pack, status, scope, seeds, want, material_notes, requested_by, attempts, created_at, claimed_at, "
             "heartbeat_at, finished_at, result, error_class")
_RESULT_KEYS = ("added", "existing", "invalid", "dropped", "over_cap", "topics", "searches", "cost_usd",
                "passed", "fixed", "held")


def table_missing(exc: Exception) -> bool:
    """030 没跑(点名这张表的缺表报错)。"""
    msg = str(exc).lower()
    return TABLE in msg and ("pgrst205" in msg or "does not exist" in msg)


def _clean_line(raw, cap: int) -> str:
    """一句话: NFKC、空白并成一个空格、去头尾、截到 cap 字; 带控制字符(换行收成空格之后还有的)或像在给 AI 下指令的整句不要。"""
    if not isinstance(raw, str):
        return ""
    text = " ".join(unicodedata.normalize("NFKC", raw).split())
    if not text or _ctx._bad_char(text) or _ctx._suspect(text):
        return ""
    return text[:cap]


def clean_scope(raw) -> str:
    """「要覆盖什么」: 1～SCOPE_MAX 字。空的、超长的、带控制字符 / 像指令的回空串(调用方说一句)。"""
    if not isinstance(raw, str):
        return ""
    text = " ".join(unicodedata.normalize("NFKC", raw).split())
    if not text or len(text) > SCOPE_MAX or _ctx._bad_char(text) or _ctx._suspect(text):
        return ""
    return text


def clean_seeds(raw) -> list[str] | None:
    """小红书搜索词: 列表或一串字(顿号 / 逗号 / 分号 / 换行分开), 每个 ≤ SEED_MAX 字、去重, 最多 SEEDS_MAX 个。
    不对(太多、太长、带控制字符 / 像指令)回 None; 没填回 []。"""
    if raw in (None, ""):
        return []
    if isinstance(raw, str):
        raw = [p for p in raw.replace("\n", "、").replace(",", "、").replace("，", "、").replace(";", "、")
               .replace("；", "、").split("、")]
    if not isinstance(raw, list):
        return None
    out: list[str] = []
    for s in raw:
        if not isinstance(s, str):
            return None
        t = " ".join(unicodedata.normalize("NFKC", s).split())
        if not t:
            continue
        if len(t) > SEED_MAX or _ctx._bad_char(t) or _ctx._suspect(t):
            return None
        if t not in out:
            out.append(t)
    return out if len(out) <= SEEDS_MAX else None


def clean_want(raw) -> int | None:
    if raw in (None, ""):
        return WANT_DEFAULT
    if isinstance(raw, bool):
        return None
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return None
    return n if WANT_MIN <= n <= WANT_MAX else None


def _nonneg_int(raw) -> int:
    if isinstance(raw, bool):
        return 0
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def clean_material(raw) -> dict | None:
    """面板交来的摘要 → 收拾过的摘要(形状见文件头)。没交(None / {})回 {}; 不是对象、版本不对、收拾完还超
    ``MATERIAL_MAX_BYTES`` 回 None(调用方 400)。超长截断、超出丢掉、多余的键丢掉、可疑的句子丢掉。"""
    if raw in (None, {}):
        return {}
    if not isinstance(raw, dict) or raw.get("v") != 1:
        return None
    notes_in = raw.get("notes") if isinstance(raw.get("notes"), list) else []
    queries_in = raw.get("queries") if isinstance(raw.get("queries"), list) else []
    queries = []
    for q in queries_in[:SEEDS_MAX]:
        if isinstance(q, dict):
            text = _clean_line(q.get("q"), SEED_MAX)
            if text:
                queries.append({"q": text, "notes": _nonneg_int(q.get("notes"))})
    notes = []
    for n in notes_in:
        if len(notes) >= NOTES_MAX:
            break
        if not isinstance(n, dict):
            continue
        title = _clean_line(n.get("title"), NOTE_TITLE_MAX)
        text = _clean_line(n.get("text"), NOTE_TEXT_MAX)
        comments = []
        for c in n.get("comments") if isinstance(n.get("comments"), list) else []:
            if len(comments) >= NOTE_COMMENTS_MAX:
                break
            line = _clean_line(c, COMMENT_MAX)
            if line:
                comments.append(line)
        if not (title or text or comments):
            continue
        notes.append({"q": _clean_line(n.get("q"), SEED_MAX), "title": title, "text": text,
                      "likes": _nonneg_int(n.get("likes")), "comments": comments})
    at = raw.get("collected_at")
    out = {"v": 1, "source": "xhs", "collected_at": at if isinstance(at, str) and len(at) <= 40 else "",
           "queries": queries, "notes": notes}
    if len(json.dumps(out, ensure_ascii=False).encode("utf-8")) > MATERIAL_MAX_BYTES:
        return None
    return out


# ══════════════════════════════════════════════════════════════════════
# 读 / 写
# ══════════════════════════════════════════════════════════════════════

def open_jobs(sb) -> list[dict]:
    """全部还在排队 / 起草的单子(包代号、谁下的、什么时候)。"""
    return (sb.table(TABLE).select("id, pack, status, requested_by, created_at").in_("status", list(OPEN_STATUSES))
            .order("created_at").limit(50).execute()).data or []


def create_job(sb, *, pack: str, scope: str, seeds: list[str], want: int, material: dict, by: str) -> dict:
    """存一单(``pending``), 回写进去的那一行。调用方先校验、先查过排队的单子; 并发撞上 030 的部分唯一索引会抛 23505。"""
    row = {"pack": pack, "status": "pending", "scope": scope, "seeds": list(seeds), "want": int(want),
           "material": material or {}, "material_notes": len((material or {}).get("notes") or []),
           "requested_by": by}
    written = (sb.table(TABLE).insert(row).execute()).data or [row]
    return written[0]


def recent_jobs(sb, pack: str, limit: int = RECENT_SHOWN) -> list[dict]:
    """这个包最近几单, 新的在前(不读摘要原文)。异常原样上抛(缺表由调用方用 table_missing 认)。"""
    rows = (sb.table(TABLE).select(_JOB_COLS).eq("pack", pack).order("created_at", desc=True).limit(limit)
            .execute()).data or []
    return [job_view(r) for r in rows]


def _parse_ts(value) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
    except ValueError:
        return None


def job_view(row: dict, *, now: float | None = None) -> dict:
    """面板看的一单: 单号前 8 位、状态、scope、搜索词、想要几条、采了几条笔记、谁下的、几个时刻、结果计数、失败的中文、
    排队 / 起草了多久没动静(``quiet_min``, 只在排队和起草时给)。"""
    now = time.time() if now is None else now
    status = row.get("status") or ""
    result = row.get("result") if isinstance(row.get("result"), dict) else {}
    view = {"id": str(row.get("id") or "")[:8], "status": status, "scope": row.get("scope") or "",
            "seeds": row.get("seeds") if isinstance(row.get("seeds"), list) else [],
            "want": row.get("want"), "notes": int(row.get("material_notes") or 0),
            "requested_by": row.get("requested_by") or "", "created_at": row.get("created_at"),
            "claimed_at": row.get("claimed_at"), "finished_at": row.get("finished_at"),
            "result": {k: result[k] for k in _RESULT_KEYS if k in result}}
    code = row.get("error_class") or ""
    if status == "failed" or code:
        view["error"] = ERROR_WORDS.get(code, f"起草没成（{code or '原因没记下'}）：截图发 owner")
    if status in OPEN_STATUSES:
        last = _parse_ts(row.get("heartbeat_at")) or _parse_ts(row.get("claimed_at")) or _parse_ts(row.get("created_at"))
        quiet = int((now - last) // 60) if last else 0
        view["quiet_min"] = max(0, quiet)
        view["stale"] = quiet >= STALE_MINUTES
    return view
