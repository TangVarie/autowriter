"""deskcore/calllog.py — 每次工具调用留一行只有数的记录(2026-11-11, docs/deskcore.md §3.8「每次工具调用留一行」)。

为什么: 原来只有 score_drafts 在 ``batch_metrics`` 里留一行。开项目、查重、查规则各用了多久、怎么收场的, 写评论那一路
(comments_for / score_comments)判了几条、哪一样检查打回了几条, 库里一个数都没有, 只能去翻只留一周左右的网关日志。

怎么做: app.py 里 REST 和 MCP 本来就给每次工具调用计时的那两处, 回包定下来之后把这一次交给 ``submit``。交接只是往一个
有上限的队列里放一下: 满了就丢, 绝不等。后台一个线程把它摘成一行只有数的记录(``build``), 写进
``autowriter.batch_metrics``(``meta.mode = 'tool_call'``, ``batch_id`` 空着, 不加迁移)。写不进去只记一行限频的日志:
回包这时早就发出去了, 不受影响。进程退出时尽力把队列里剩下的写完(``flush``), 写不完就算了。

⚠️ 这一行只留数、固定的几个词(工具名、结局、信号名这类)和 8 位的代号。稿子、评论、规则、回包里的任何一段文字都不进:
``build`` 只从固定的位置取数(长度、布尔、固定的词), 最后 ``_clean`` 再筛一遍 —— 不是整数 / 布尔 / 认得的词的一律丢掉。
队列里等着的那一项握着这次调用的参数和回包(只在进程内存里, 写完就放), 进库的只有摘出来的那一行。

存档之后在后台跑的 check_rules(改稿复查、规则补查)不是工具调用: 它们直接调 core, 不经过 app 的那两处, 不留这一行。

core 里知道、回包里没有的数(一组评论每样检查打回几条、帖子是按链接还是按正文对上的)用 ``note`` 记一笔: app 在工具跑的
那个线程里装了一个收数的字典(``collecting``), 没装(CLI、用例直接调 core)时 ``note`` 什么都不做。

``DESKCORE_TOOL_CALL_LOG=0`` 关掉(默认开): 关掉之后 ``submit`` 直接回 False, 一行不写。
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import queue
import re
import threading
import time

logger = logging.getLogger("deskcore.calllog")

MODE = "tool_call"
VERSION = 1                               # 这一行的形状改了就加一, 读的时候好分开
ENV_SWITCH = "DESKCORE_TOOL_CALL_LOG"
# 不留痕的工具: get_protocol 每场开头核一次版本, 不是写作的一步(/health、/ready、/tools、/skill-versions 不是工具, 本来就不经过这里)
SKIP_TOOLS = frozenset({"get_protocol"})
COMMENT_TOOLS = frozenset({"comments_for", "score_comments"})
QUEUE_MAX = 200                           # 队列里最多等这么多次调用; 满了新的直接丢(一天也就几十到几百次调用)
FLUSH_SEC = 2.0                           # 进程退出时最多等这么久把剩下的写完
FAIL_LOG_EVERY_SEC = 300.0                # 写不进去 / 队列满: 这么久最多记一行日志

OUTCOMES = ("ok", "error_result", "refused", "failed", "interrupted")
_SIGNALS = frozenset({"opening", "title", "ngram", "contain", "reference"})   # reference: 仿写比参考原文那一路(2026-11-26, §3.39)
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_HEX8 = re.compile(r"[0-9a-f]{8}")
# 认得的词: 只有 ASCII 的字母、数字、下划线、点(异常类型名带模块), 后面可以跟一个错误码。中文、空格、标点一律不是
_WORD = re.compile(r"[A-Za-z0-9_.]{1,80}(?: code=[A-Za-z0-9_]{1,16})?")
_MAX_KEYS = 40


def enabled() -> bool:
    """开关(默认开)。每次现读: 用例和本地调试改了环境变量马上生效。"""
    return (os.environ.get(ENV_SWITCH) or "1").strip().lower() not in ("0", "false", "off", "no")


# ── core 那边记一笔 ────────────────────────────────────────────────────────────────────────────────
_notes: contextvars.ContextVar = contextvars.ContextVar("deskcore_call_notes", default=None)


def collecting(sink, fn, /, *args, **kwargs):
    """在工具跑的这个线程里装上 ``sink``(一个字典)再调 ``fn``: 这期间 ``note`` 记的数都进它。原样回 ``fn`` 的结果、
    原样抛 ``fn`` 的异常。"""
    token = _notes.set(sink)
    try:
        return fn(*args, **kwargs)
    finally:
        _notes.reset(token)


def active() -> bool:
    """这会儿有没有人在收 ``note`` 记的数(要先算一遍才有的数, 没人收就不用算)。"""
    return _notes.get() is not None


def note(**fields) -> None:
    """记几个数给这一次调用的那一行。没人在收就什么都不做; 绝不抛。只许放数、布尔、固定的词和 8 位的代号。"""
    sink = _notes.get()
    if isinstance(sink, dict):
        sink.update(fields)


# ── 摘成一行 ──────────────────────────────────────────────────────────────────────────────────────
def _count(v) -> int:
    return len(v) if isinstance(v, (list, tuple, dict)) else 0


def _int(v):
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) < 1e12 else None


def _uuid(v) -> str | None:
    s = v.strip().lower() if isinstance(v, str) else ""
    return s if _UUID.fullmatch(s) else None


def _items(args: dict):
    """这次调用带了几条: 稿子 / 评论 / 要查的版本的条数, 发牌是要几张。别的工具没有这个数。"""
    for key in ("drafts", "comments", "version_ids"):
        if isinstance(args.get(key), list):
            return len(args[key])
    return _int(args.get("n"))


def _reply_chars(result) -> int | None:
    """回包有多长(紧凑 JSON 的字符数, 中文一个字算一个)。量不出来就是 None。"""
    try:
        return len(json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str))
    except Exception:                                   # noqa: BLE001
        return None


def _tally(into: dict, key) -> None:
    if isinstance(key, str):
        into[key] = into.get(key, 0) + 1


def _check_block(res: dict) -> dict:
    """check_drafts: 过 / 可疑 / 拒各几篇, 可疑和拒的是哪个信号定的(一篇可以有几个), 不是撞车的拒(gate)各几篇。"""
    summary = res.get("summary") if isinstance(res.get("summary"), dict) else {}
    block: dict = {k: _int(summary.get(k)) for k in ("total", "pass", "warn", "reject")}
    decided: dict = {}
    gates: dict = {}
    for row in res.get("results") if isinstance(res.get("results"), list) else []:
        if not isinstance(row, dict) or row.get("status") not in ("warn", "reject"):
            continue
        signals = row.get("decided_by")
        for sig in signals if isinstance(signals, list) else []:
            _tally(decided.setdefault(row["status"], {}), sig if sig in _SIGNALS else "other")
        if row.get("gate"):
            _tally(gates, row["gate"])
    if decided:
        block["decided_by"] = decided
    if gates:
        block["gates"] = gates
    if summary.get("semantic_degraded"):
        block["semantic_degraded"] = True
    ref = summary.get("reference")
    if isinstance(ref, dict):
        # 这次带了参考原文(2026-11-26, docs/deskcore.md §3.39): 只留几个数 —— 传了几段、算了几篇、几篇到线, 最像的那篇落在
        # 第几成(0~10, 取整: _clean 不收小数)。没带参考原文就没有这个键, 和原来那一行一模一样。参考原文、第几段都不记。
        rows = res.get("results") if isinstance(res.get("results"), list) else []
        overlaps = [row.get("reference_overlap") for row in rows if isinstance(row, dict)]
        overlaps = [v for v in overlaps if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1]
        block["reference"] = {"refs": _int(ref.get("count")), "checked": _int(ref.get("checked")),
                              "flagged": _int(ref.get("flagged")),
                              "max_decile": min(10, int(max(overlaps) * 10)) if overlaps else None}
        if ref.get("skipped") is True:                  # 超了上限、这次没比(查重照常)
            block["reference"]["skipped"] = True
    return block


# check_rules 回包里的数(2026-11-11 那版回包: 拿不准 / 没判出来的每篇只有条数, 偏向没守住的按规则汇成 unsure_rules)
_RULES_SUMMARY = ("versions", "must_fix", "suggest", "unsure", "unjudged", "evidence_not_found", "not_finished",
                  "empty_body", "code_unchecked", "more")
_RULES_POOL = ("pool", "by_jev", "by_code", "uncompiled", "not_checkable", "not_compilable", "partial",
               "code_unavailable", "code_withdrawn", "code_refused", "code_timed_out", "by_score_drafts",
               "questions_unchecked", "ledger_write_errors")
_RULES_STATUSES = frozenset({"checked", "nothing_to_check", "no_versions", "error"})


def _rules_block(res: dict) -> dict:
    """check_rules: 这次怎么收场的、查了几版、必须改 / 建议改 / 拿不准 / 没判出来各几条(整次的合计, 同回包的 ``summary``),
    列出来的 ``unsure_rules`` 几条、其中硬约束几条, 规则池里各有几条是怎么查的 / 为什么没查(同回包的 ``rules``, 只取数)。
    规则 id、规则原文、Jev 指出的句子一样不取。"""
    status = res.get("status")
    block: dict = {"status": status if status in _RULES_STATUSES else "other"}
    summary = res.get("summary") if isinstance(res.get("summary"), dict) else {}
    for key in _RULES_SUMMARY:
        if _int(summary.get(key)) is not None:
            block[key] = _int(summary[key])
    rows = [v for v in res.get("versions") if isinstance(v, dict)] if isinstance(res.get("versions"), list) else []
    if rows:
        block["flagged"] = sum(1 for v in rows if v.get("violations"))          # 有要动手的那几篇
        block["judged"] = sum(1 for v in rows if v.get("judge_status") == "ok")  # 规则题判回来了的那几篇
    lean = [e for e in res.get("unsure_rules") if isinstance(e, dict)] if isinstance(res.get("unsure_rules"), list) else []
    if lean:
        block["unsure_rules"] = len(lean)
        block["unsure_rules_hard"] = sum(1 for e in lean if e.get("severity") == "hard")
    for key, value in (("excluded", res.get("excluded")), ("remaining", res.get("remaining_version_ids"))):
        if _count(value):
            block[key] = _count(value)
    pool = res.get("rules") if isinstance(res.get("rules"), dict) else {}
    pool = {key: _int(pool[key]) for key in _RULES_POOL if _int(pool.get(key)) is not None}
    if pool:
        block["pool"] = pool
    return block


_COMMENT_NOTES = ("source", "post8")                                            # core 记的词
_SCORE_NOTES = ("earlier", "no_slot", "existing")                               # core 记的数
_SCORE_CHECKS = ("brand_over", "repeats", "endings_over", "short_by", "neutral_by")
COMMENT_UNRESOLVED_STATUS = "unresolved_post"
COMMENT_STATUS_FALLBACK = "unknown_status"


def _valid_word_status(value) -> str:
    if isinstance(value, str):
        s = value.strip()
        if s and _WORD.fullmatch(s):
            return s
    return ""


def comment_call_status(meta: dict | None) -> str:
    """score_comments 调用留痕(含旧行)的确定性非空状态: 优先读 meta.comments.judge_status, 其次按 resolved=false /
    顶层 judge_status / outcome 兜底, 绝不回空串或 None。"""
    if not isinstance(meta, dict):
        return COMMENT_STATUS_FALLBACK
    com = meta.get("comments") if isinstance(meta.get("comments"), dict) else {}
    st = _valid_word_status(com.get("judge_status"))
    if st:
        return st
    if com.get("resolved") is False:
        return COMMENT_UNRESOLVED_STATUS
    top = _valid_word_status(meta.get("judge_status"))
    if top:
        return top
    outcome = meta.get("outcome")
    if isinstance(outcome, str) and outcome in ("refused", "failed", "interrupted", "error_result"):
        return outcome
    return COMMENT_STATUS_FALLBACK


def _is_blank_status(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _comment_block(tool: str, res: dict, notes: dict) -> dict:
    """写评论那两个工具: 帖子对上没有、怎么对上的; score_comments 另记这一组几条、每样检查打回几条、过了几条、要人核实
    几条、判定的结局、那一格拼了几行。"""
    # 帖子根本没查成的(评论线程占满 / 查帖子超时: 回包里没有 resolved, core 也没记 source)不记成对上了 —— 那一行
    # 没有 resolved 这个键, 靠 judge_status = timeout 认(2026-11-12 复审 TC-1)
    block: dict = {}
    if "resolved" in res or notes.get("source") is not None:
        block["resolved"] = res.get("resolved") is not False
    for key in _COMMENT_NOTES:
        if notes.get(key) is not None:
            block[key] = notes[key]
    if res.get("resolved") is False:
        block["need"] = _count(res.get("need"))
        if tool == "comments_for":
            return block
        block["n"] = _int(notes.get("n"))
        for key in _SCORE_NOTES:
            if notes.get(key) is not None:
                block[key] = _int(notes[key])
        raw_st = res.get("judge_status")
        block["judge_status"] = COMMENT_UNRESOLVED_STATUS if _is_blank_status(raw_st) else raw_st.strip() if isinstance(raw_st, str) else raw_st
        scope = notes.get("check_scope") if notes.get("check_scope") is not None else res.get("check_scope")
        if scope is not None:
            block["check_scope"] = scope
        return block
    if tool == "comments_for":
        block.update(existing=_count(res.get("existing_comments")), comment_rules=_count(res.get("comment_rules")),
                     hard_rules=_count(res.get("hard_rules")), has_set="comment_set" in res)
        return block
    block["n"] = _int(notes.get("n"))
    for key in _SCORE_NOTES:
        if notes.get(key) is not None:
            block[key] = _int(notes[key])
    raw_st = res.get("judge_status")
    if _is_blank_status(raw_st):
        block["judge_status"] = (
            "error_result" if (res.get("error") or res.get("status") == "error") else COMMENT_STATUS_FALLBACK
        )
    else:
        block["judge_status"] = raw_st.strip() if isinstance(raw_st, str) else raw_st
    for key in ("check_scope", "nc_reason"):
        if notes.get(key) is not None:
            block[key] = notes[key]
    if notes.get("expected_remote") is True:
        block["expected_remote"] = True
    if isinstance(res.get("passed"), bool):
        block["passed"] = res["passed"]                                         # 整组过没过
    summary = res.get("summary") if isinstance(res.get("summary"), dict) else {}
    if summary:
        block.update(passed_n=_int(summary.get("passed")), needs_review=_int(summary.get("needs_review")))
    rows = res.get("comments") if isinstance(res.get("comments"), list) else res.get("style_issues")
    rows = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    checks: dict = {"fix": sum(1 for r in rows if r.get("fix")), "style_fix": sum(1 for r in rows if r.get("style_fix")),
                    "thread_fix": _count(res.get("thread_fix")), "thread_hints": _count(res.get("thread_hints"))}
    if isinstance(notes.get("style"), dict):
        checks["style"] = notes["style"]                                        # 写法底线每样打回几条
    for key in _SCORE_CHECKS:
        if notes.get(key) is not None:
            checks[key] = _int(notes[key])
    block["checks"] = checks
    delivery = res.get("delivery_column")
    if isinstance(delivery, dict):
        block["delivery_lines"] = _int(delivery.get("lines"))
    return block


def _clean(value, depth: int = 0):
    """最后一道筛: 只留布尔、整数、认得的词(``_WORD``)和装着它们的字典; 别的(中文、带空格或标点的串、列表、小数)一律丢掉。
    ``build`` 本来就不取文字, 这一道是防以后有人往里加字段时带进来。"""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int):
        return value if abs(value) < 1e12 else None
    if isinstance(value, str):
        return value if _WORD.fullmatch(value) else None
    if isinstance(value, dict) and depth < 4:
        out = {}
        for k, v in list(value.items())[:_MAX_KEYS]:
            v = _clean(v, depth + 1)
            if isinstance(k, str) and _WORD.fullmatch(k) and v is not None and v != {}:
                out[k] = v
        return out
    return None


_COVER_KEYS = ("lessons_cover_note", "cover_note")     # 同 covernote.KEYS(open_project / borrow_lessons 各自的键)


# ── 没做成的不混在 ok 里(2026-12-22) ──────────────────────────────────────────────────────────────────
# outcome = ok 只说「没抛、回包不是出错的形状」。有几个工具没做成也这样正常回: 一篇都没存进去、判定服务没判成、资料没存上。
# 光看 outcome 分不出来, 就再记两个词: not_done 是要做的那件事一点没做成, part_done 是做成了一部分; 值是差在哪。
# outcome 一个字不改 —— 周报、TV 的使用率都按它数。都做成了的那一行没有这两个键。
_JUDGE_ONLY_TOOLS = frozenset({"judge_draft", "repair_plan_for", "list_banks", "score_comments"})
_STATUS_NOT_DONE = {"project_context": ("not_stored", "unavailable"), "domain_knowledge": ("unavailable",)}
_COMMIT_LOOSE_ENDS = (("identity_warning", "no_identity"), ("replace_warning", "not_replaced"), ("rpc_warning", "bad_receipt"))
_EXPORT_LOOSE_ENDS = (("missing_version_ids", "missing_versions"), ("cover_not_written", "no_cover"),
                      ("writer_not_written", "no_writer"), ("ledger_warning", "no_ledger"))


def _first_present(res: dict, pairs) -> str | None:
    return next((word for key, word in pairs if res.get(key)), None)


def _ingest_gap(res: dict) -> tuple[str | None, str | None]:
    """补录: 身份、指纹两步里有没有没写成的。一条指纹都没写上算没做成。"""
    minted, written = _int(res.get("minted")) or 0, _int(res.get("fingerprinted")) or 0
    word = ("no_fingerprint" if res.get("fingerprint_error") or written < minted else
            "no_identity" if res.get("identity_error") else None)
    return (None, word) if written else (word, None)


def _commit_gap(res: dict) -> tuple[str | None, str | None]:
    """存档: 一篇都没存进去是没做成; 有几篇被拒、底稿没建全、参考分一篇都没判回来是做成了一部分。"""
    if _int(res.get("written")) == 0:
        return "nothing_written", None
    judge = res.get("judge") if isinstance(res.get("judge"), dict) else {}
    judged = judge.get("summary") if isinstance(judge.get("summary"), dict) else {}
    unjudged = f"judge_{max(judged, key=judged.get)}" if judged and not judged.get("ok") else None   # judge_timeout 这样, 最多的那种
    return None, "some_rejected" if res.get("rejected") else _first_present(res, _COMMIT_LOOSE_ENDS) or unjudged


def _shortfall(tool: str, args: dict, res: dict, notes: dict) -> tuple[str | None, str | None]:
    """这一次没做成 / 只做成一部分的话差在哪: ``(not_done, part_done)``, 都是固定的 ASCII 词, 没有就是 None。
    check_rules 不在这里: 查没查、查了几版、几版判回来了, ``rules`` 那一块本来就有。"""
    if res.get("error"):                                # 出错的形状(outcome 已经是 error_result): error 是个固定的词就记下是哪一种
        return _valid_word_status(res["error"]) or None, None
    if res.get("dry_run") is True or res.get("status") == "dry_run":    # 试跑(补录、导出飞书): 只数不写, 不算做成
        return "dry_run", None
    if tool in COMMENT_TOOLS and res.get("resolved") is False:
        return COMMENT_UNRESOLVED_STATUS, None
    if tool in _JUDGE_ONLY_TOOLS and res:
        status = _valid_word_status(res.get("judge_status")) or COMMENT_STATUS_FALLBACK
        if status != "ok":
            # 项目配成只做本地检查的: 该做的都做了, 本来就不问判定服务
            return (None, None) if notes.get("nc_reason") == "project_local_only" else (status, None)
        return None, "thread_not_judged" if notes.get("thread_judged") is False else None
    if tool in ("score_drafts", "commit_drafts"):
        return _commit_gap(res)
    if tool == "ingest_published":
        return _ingest_gap(res)
    if tool == "export_to_feishu":
        return None, _first_present(res, _EXPORT_LOOSE_ENDS)
    if res.get("status") in _STATUS_NOT_DONE.get(tool, ()):
        return res["status"], None
    if tool == "record_edit":
        return ("not_stored" if res.get("stored") is False else None,
                "not_distilled" if res.get("distillation_status") == "pending" else None)
    if tool == "create_project" and res.get("created") is False:
        return "already_exists", None
    if tool == "draw_angles":
        want, got = _int(res.get("requested")) or 0, _int(res.get("delivered")) or 0
        return ("none_delivered", None) if want and not got else (None, "fewer_delivered" if got < want else None)
    if tool == "reembed_my_rules" and res.get("warning"):
        return "none_updated", None
    if tool == "save_my_style" and res.get("warning"):  # 只有去重以后还没销完账时才有这一句; 不拿传来的条数比, 传重了会误报
        return None, "some_not_absorbed"
    return None, None


def build(job: dict) -> dict:
    """一次调用 → 要写进 ``batch_metrics`` 的那一行(``project_id / user_id / phase_ms / counters / meta``)。

    ``project_id`` 那一列只在调用成了的时候填(评论工具用服务端对上的那个项目): 没成的调用带来的 project_id 可能是抄错的、
    别人的, 填进去外键会让整行写不进去 —— 那种只在 ``meta.project8`` 里留前 8 位。评论工具的帖子没对上 / 没查成时回的也是
    一个普通的 200, 带来的 project_id 同样没过归属校验: 那一列只认回包里的 project_id(2026-11-12 复审 TC-1)。"""
    args = job.get("args") if isinstance(job.get("args"), dict) else {}
    result = job.get("result")
    res = result if isinstance(result, dict) else {}
    notes = job.get("sink") if isinstance(job.get("sink"), dict) else {}
    tool = str(job.get("tool") or "")
    outcome = job.get("outcome")
    if outcome not in OUTCOMES:
        # 没抛、但回的是「出错了」的形状(_safe 的降级 / check_rules 读不出编译结果), 同 app._log_error_result 的判据
        outcome = "error_result" if (res.get("error") or res.get("status") == "error") else "ok"
    elapsed = _int(job.get("elapsed_ms")) or 0
    meta: dict = {"v": VERSION, "tool": tool, "channel": job.get("channel"), "elapsed_ms": elapsed, "outcome": outcome}
    called_at = _int(job.get("called_at"))
    if called_at is not None and called_at > 0:
        # 调用开始的那一刻(UTC 的 epoch 秒, 2026-12-01, Codex on aw#187; submit 算的): 这一行的 created_at 是后台写进库的
        # 那一刻, 在回包之后, 跨了北京 0 点就落到第二天。W-62 周报按这个数归天(store.report_tool_calls)。只是一个整数
        meta["called_at"] = called_at
    if job.get("error_class"):
        meta["error_class"] = job["error_class"]
    items = _items(args)
    if items is not None:
        meta["items"] = items
    if tool in ("score_drafts", "commit_drafts") and isinstance(args.get("drafts"), list):
        # 只给了 draft_id、没再传正文的有几篇(2026-12-22, core.fill_drafts_by_id); 一篇都没有就不带
        by_id = sum(1 for d in args["drafts"] if isinstance(d, dict) and d.get("draft_id") and not d.get("body"))
        if by_id:
            meta["by_id"] = by_id
    if result is not None:
        meta["reply_chars"] = _reply_chars(result)
    matched = _uuid(res.get("project_id"))
    project_id = matched or _uuid(args.get("project_id"))
    column = project_id if outcome == "ok" and (matched or tool not in COMMENT_TOOLS) else None
    if project_id and column is None:
        meta["project8"] = project_id[:8]
    if result is not None:
        meta["not_done"], meta["part_done"] = _shortfall(tool, args, res, notes)     # 都做成了是 None, _clean 会拿掉
        if tool == "check_drafts":
            meta["check"] = _check_block(res)
            if isinstance(notes.get("early"), dict):
                # 查重时提前报的代码检查(2026-12-22, core.early_checks): 必须改 / 建议改 / 写法问题各几条、用了几毫秒
                meta["check"]["early"] = notes["early"]
        elif tool == "check_rules":
            meta["rules"] = _rules_block(res)
        elif tool in COMMENT_TOOLS:
            meta["comments"] = _comment_block(tool, res, notes)
    elif tool == "score_comments":
        meta["judge_status"] = outcome
    if isinstance(notes.get("bad_args"), dict):
        meta["bad_args"] = notes["bad_args"]            # 参数写错、没调到工具就被挡下的(2026-12-22): {参数名: 错在哪}, 不带内容
    if notes.get("skill") is not None:
        meta["skill"] = notes["skill"]                  # 入口工具这次报上来的 skill 版本: up_to_date / outdated / unknown
    if isinstance(notes.get("view"), bool):
        meta["view"] = notes["view"]                    # 存档时发没发排好版页面的链接(2026-11-12); 只这一个布尔, 链接不进来
    if notes.get("cover_note") is True and any(isinstance(res.get(k), dict) for k in _COVER_KEYS):
        # 借卡那两个工具这次的回包里带了封面那一句(2026-11-16); 没带就没有这个键。core 是在借卡那一步记的, 之后调用还可能
        # 抛、或者降级成不带这一栏的错误回包 —— 所以这里再看一眼回包: 回包里真有这一栏才记
        meta["cover_note"] = True
    if isinstance(notes.get("check8"), str) and _HEX8.fullmatch(notes["check8"]):
        meta["check8"] = notes["check8"]                # 这次查重记的底稿的 check_id 前 8 位(2026-11-17): 底稿转正的 batch 靠它对回这一行
    if isinstance(job.get("client"), dict):
        meta["client_mark"] = job["client"]             # 这一次是哪个客户端(clientmark, §3.37): 固定的词 + 洗过的短串, _clean 再筛一遍
    if isinstance(notes.get("w62"), dict):
        meta["w62"] = notes["w62"]                      # W-62(§3.44): 这一次落在哪一组、读者数那一句给没给和几个数; 只有整数和 ASCII 词, _clean 再筛一遍
        w62_at = _int(notes.get("w62_at"))
        if w62_at is not None and w62_at > 0:
            # 那一组是哪一刻定的(UTC 的 epoch 秒, core._w62_at; 复审 on aw#187): comments_for 的组在调用最后一步才定,
            # check_rules 的在 core 里开头那一步, 都不是 called_at(app 交过来时倒推的调用开始那一刻)。跨了北京 0 点两头就
            # 不是同一天, W-62 周报先按这个数归天(store.report_tool_calls)。只是一个整数
            meta["w62_at"] = w62_at
    if isinstance(notes.get("lessons"), dict):
        # 借卡那两个工具(open_project / borrow_lessons, 2026-12-01, §3.44 末尾): 这一次交出去的结局、几张卡、出错时的 ASCII 码
        # (core._lessons_log)。detail 那一句不进; _clean 再筛一遍, 只剩整数和 ASCII 词
        meta["lessons"] = notes["lessons"]
    return {"project_id": column, "user_id": job.get("user_id"), "phase_ms": {"total": elapsed}, "counters": {},
            "meta": _clean(meta)}


# ── 后台写 ────────────────────────────────────────────────────────────────────────────────────────
def _store(row: dict) -> None:
    """把一行写进库。单拎出来是为了用例能换掉它; core / store 在这里才 import(core 自己 import 本模块)。"""
    from . import core, store
    store.insert_tool_call_metrics(core.sb(), **row)


class _Writer:
    """有上限的队列 + 一个后台线程(第一次有东西要写时才起, daemon)。"""

    def __init__(self, maxsize: int = QUEUE_MAX):
        self._q: queue.Queue = queue.Queue(maxsize=maxsize)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._last_log = {"dropped": 0.0, "failed": 0.0}
        self.counts = {"written": 0, "dropped": 0, "failed": 0}

    def put(self, job: dict) -> bool:
        try:
            self._q.put_nowait(job)
        except queue.Full:
            self._bump("dropped", "队列满了(后台写得比调用慢), 这次调用没留痕")
            return False
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="tool-call-log", daemon=True)
                self._thread.start()
        return True

    def _bump(self, what: str, why: str) -> None:
        with self._lock:
            self.counts[what] += 1
            n, now = self.counts[what], time.monotonic()
            quiet = self._last_log[what] and now - self._last_log[what] < FAIL_LOG_EVERY_SEC
            if not quiet:
                self._last_log[what] = now
        if not quiet:
            logger.warning("工具调用留痕: %s(进程启动以来第 %d 次; %d 秒内不再重复记)", why, n, int(FAIL_LOG_EVERY_SEC))

    def _run(self) -> None:
        while True:
            job = self._q.get()
            try:
                row = job.get("_built_row") if isinstance(job, dict) else None
                _store(row if isinstance(row, dict) else build(job))
                with self._lock:
                    self.counts["written"] += 1
            except Exception as exc:                    # noqa: BLE001 — 留痕写不进去不是任何人的事, 只记个数
                # 只记异常类型和错误码: 驱动的报错原文里带整行内容
                code = getattr(exc, "code", None)
                self._bump("failed", f"没写进库 ({type(exc).__name__}{f' code={code}' if code else ''})")
            finally:
                job = None                              # 这次调用的参数和回包不留到下一次(队列空着时线程一直等在 get 上)
                self._q.task_done()

    def flush(self, timeout: float = FLUSH_SEC) -> bool:
        """等队列里的都写完(或写失败), 最多等 ``timeout`` 秒。回是不是都处理完了。"""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._q.all_tasks_done:
            while self._q.unfinished_tasks:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._q.all_tasks_done.wait(left)
        return True

    def pending(self) -> int:
        return self._q.qsize()


_writer = _Writer()


def _wall() -> float:
    """墙上的钟(UTC 的 epoch 秒)。单拎出来是为了用例能拨。"""
    return time.time()


def _called_at(elapsed_ms) -> int | None:
    """这一次调用开始的那一刻: 交过来这一刻的墙上时间减去耗时(app 那两处是回包定下来就交), UTC 的 epoch 秒, 往下取整 ——
    北京 0 点是整秒, 往下取整的不会把 23:59:59.x 开始的调用推进第二天(四舍五入会)。算不出来回 None(那一行就没有
    ``called_at``, 周报照旧按 created_at)。"""
    try:
        ms = _int(elapsed_ms)
        return int((_wall() * 1000 - max(ms or 0, 0)) // 1000)
    except Exception:                                   # noqa: BLE001
        return None


def submit(*, tool: str, channel: str, user_id, args, sink, elapsed_ms: int, result=None,
           outcome: str | None = None, error_class: str | None = None, client: dict | None = None) -> bool:
    """app 在回包定下来之后调: 把这一次调用交给后台去记。**不等、不抛**; 回有没有放进队列。
    ``client``: 这一次是哪个客户端(``clientmark.Mark.as_dict()``), 进 ``meta.client_mark``。
    调用开始的那一刻在这里就算好(``_called_at``, 进 ``meta.called_at``): 后台写进库可能晚得多, created_at 不是调用的时刻。

    不记的: 开关关着、``SKIP_TOOLS`` 里的工具、认不出调用者的(``batch_metrics.user_id`` 是非空的 uuid 列, 不编一个填进去)。"""
    try:
        user = _uuid(user_id)
        if tool in SKIP_TOOLS or user is None or not enabled():
            return False
        return _writer.put({"tool": tool, "channel": channel, "user_id": user, "args": args, "sink": sink,
                            "elapsed_ms": elapsed_ms, "result": result, "outcome": outcome, "error_class": error_class,
                            "client": client, "called_at": _called_at(elapsed_ms)})
    except Exception:                                   # noqa: BLE001 — 留痕绝不能改变工具的行为
        return False


def submit_row(row: dict) -> bool:
    """D-232 W5(Codex review P1): 把一条已经由 ``build`` 摘干净的 ``batch_metrics`` 行交给后台写 — 绝不在回包
    路径上等 PostgREST。开关关着 / 队列满 / 不是对象 → False(和 ``submit`` 同样丢一条留痕, 不碰调用)。"""
    try:
        if not isinstance(row, dict) or not enabled():
            return False
        return _writer.put({"_built_row": dict(row)})
    except Exception:                                   # noqa: BLE001 — 留痕绝不能改变工具的行为
        return False


def flush(timeout: float = FLUSH_SEC) -> bool:
    """进程退出时(app 的 lifespan 收尾)和用例里调: 尽力把剩下的写完。**不抛**。"""
    try:
        return _writer.flush(timeout)
    except Exception:                                   # noqa: BLE001
        return False


def stats() -> dict:
    """进程启动以来写了 / 丢了 / 没写进去几行, 队列里还等着几项。只有数。"""
    return {**_writer.counts, "pending": _writer.pending(), "queue_max": _writer._q.maxsize}


def reset(maxsize: int = QUEUE_MAX) -> None:
    """测试用: 换一个新的队列和计数(原来那个线程空了就一直等着, 不碍事)。"""
    global _writer
    _writer = _Writer(maxsize)
