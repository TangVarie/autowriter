"""deskcore/flowinfo.py — 运营面板首页那张工作流图要的数(2026-12-22, TV D-274, docs/deskcore.md §3.65)。

``GET /ops/flow``(app.py)只有监控服务来问, 几分钟一次。数全在库里, 由 migrations/032 的 ``flow_signals`` 一次算好, 这里只管
三件事: 什么时候去读、读回来的东西哪些能出门、读不到时说哪个词。

读的规矩:
  · 分两部分, 各读各的、各存各的: ``desk`` 是写作台自己的表(170 秒换一次), ``tv`` 是 truth_vault 那边(900 秒, 夜里才变)。
    读挂了 30 秒之后才再试。同一部分同一时刻只有一趟在跑。
  · 手上有旧的就马上回旧的, 后台换新的 —— 旧的带着自己的 ``at``, 新不新由面板按它算。
  · 手上没有(刚重启): 两部分一起读, 请求最多等 10 秒(连排队在内), 没等到的那部分回 null、``errors`` 写 timeout; 那一趟接着跑,
    读回来存下, 下一次来就有。
  · 读在自己的后台线程里, 不占工具和 /health 的线程额度; 最多两个线程, 库卡住也不会越攒越多。

出门的规矩: 只许 ``SHAPE`` 里写明的键, 值只许是数、真假、时刻。库里回来别的(以后谁往函数里多加了一段、哪一格混进了字)
一律不带 —— 项目名、代号、帖子编号、异常原文因此走不出去。借卡那一段(``borrow``)恰好三个键: W-62 的对照实验没看结果之前,
多回一个时刻或总次数, 就能倒推出哪些天按规定不给卡。

日志只有部分名、那个词和异常的类型 / 错误码, 不带原文。
"""

from __future__ import annotations

import logging
import math
import re
import threading
import time

from . import calllog, clientmark, store

logger = logging.getLogger("deskcore.flowinfo")

RPC = "flow_signals"
TTL = {"desk": 170.0, "tv": 900.0}      # 一份数用多久(秒)。面板 180 秒来问一次, desk 要比它短: 一样长的话隔一次才换新, 拿到手的数隔一次就旧 6 分钟
TTL_BAD = 30.0                          # 读挂了隔多久再试
FIRST_WAIT = 10.0                       # 手上没有时一个请求最多等多久(两部分合计, 连排队在内)

NOT_READY_BODY = {"error": "not_ready", "message": "这部分数还没接上"}
UNAVAILABLE_BODY = {"error": "unavailable", "message": "现在读不到，等一会儿再看"}


# ── 能出门的键 ────────────────────────────────────────────────────────────────────────────────────────
# 和 migrations/032 一段对一段。加一个数: 先改函数(新的迁移号), 再在这里写上, 两边对不上 tests/test_ops_flow.py 会红。
def _keys(names: str) -> dict:
    return dict.fromkeys(names.split())


_TOOL = _keys("last_at last_ok last_bad bad_streak cut_streak cut_24h ok_24h p95_ms")
_JUDGED = _keys("last_at last_ok dead_streak partial_24h")
SHAPE: dict[str, dict] = {
    "desk": {
        # 只有这七个写手工具。借卡的工具不在里面, 它最近用没用过也不说
        "tools": {**{t: _TOOL for t in ("open_project", "draw_angles", "check_drafts", "check_rules", "comments_for", "score_comments")},
                  "score_drafts": {**_TOOL, "nothing_36h": None}},
        "tools_other": _keys("bad_streak"),
        "borrow": _keys("recent_ok bad_streak none_streak"),
        "commits": _keys("last_at last3_written last3_judged day day_written day_judged ledger_lost_7d last5 last5_page days_4d written_4d empty_7d"),
        "judge_calls": {"rules": _JUDGED, "comments": _JUDGED},
        "compile": _keys("waiting_30m waiting_6h last_at"),
        "draw": _keys("last_at n live snap none"),
        "embed": _keys("last_at n missing"),
        "wiring": _keys("active_7d active_14d unwired_7d unwired_14d"),
        "links": {**_keys("last_gate last_synced unsynced_26h last_diff unlinked_36h new_14d matched_14d"),
                  "nightly_run": {"at": None, "state": frozenset({"running", "ok", "partial", "failed"}), "ended_at": None}},
        "context": _keys("waiting oldest_wait building oldest_beat last_created last_ready latest_failed fresh_n fresh_ok fresh_backup "
                         "last_review_sent last_review_ok no_facts"),
        "knowledge": _keys("jobs waiting oldest_wait last_done last_failed drafts reviewed oldest_draft"),
    },
    "tv": {
        "sync": _keys("expected today prev dropped oldest_last last_at rows_seen rows_saved"),
        "label": _keys("unlabeled_30h unlabeled_54h last_label last_note last_note_30h notes_today last_comment comments_quiet last_score score_behind"),
        "features": _keys("notes_30d pending_30h pending_54h last_at"),
        "first_image": _keys("pending old_54h over_since last_at done_36h bank_new"),
        "shelf": _keys("cards uncurated last_card last_hit hits_4d last_select"),
        "external": _keys("last_at last_n last_cats last_full cats cats_8d cats_14d last_mask unmasked"),
        "intake": _keys("undeclared_cols undeclared_projects tier_unmapped boost_unread boost_since"),
        "metrics": _keys("due empty oldest_empty"),
        "quality": _keys("tier_jump blanked no_metrics fi_dead select_ms select_ms_usual"),
        "snapshot": _keys("day taken_at took_ms"),
    },
}

_WHEN = re.compile(r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})?)?")
_ERR = re.compile(r"[0-9A-Z]{5}")


def clean(shape, value):
    """照 ``shape`` 挑: 字典只留写明的键; 一段坏掉的只留五位码; 别的值只许是数、真假、时刻(或写明的那几个词), 不是就当没有。"""
    if isinstance(shape, dict):
        if not isinstance(value, dict):
            return None
        code = value.get("err")
        if isinstance(code, str) and _ERR.fullmatch(code):
            return {"err": code}
        return {k: clean(sub, value[k]) for k, sub in shape.items() if k in value}
    if isinstance(shape, frozenset):
        return value if isinstance(value, str) and value in shape else None
    if isinstance(value, (bool, int)) or (isinstance(value, float) and math.isfinite(value)):
        return value
    return value if isinstance(value, str) and _WHEN.fullmatch(value) else None


def classify(exc: BaseException) -> str:
    """读挂了归成三个词之一: 函数还没建 / 太慢 / 别的。只看类型和错误码, 不看也不留原文。"""
    if str(getattr(exc, "code", "") or "") == "57014" or isinstance(exc, TimeoutError) or "Timeout" in type(exc).__name__:
        return "timeout"
    return "not_ready" if store.rpc_missing(exc) else "unavailable"


# ── 读和存 ────────────────────────────────────────────────────────────────────────────────────────────
def _clock() -> float:
    return time.monotonic()


def _stamp(at: float | None) -> str | None:
    return None if at is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


class _Part:
    """一部分数: 手上那一份、上一次试是什么时候成没成、现在有没有一趟在跑。"""

    def __init__(self, name: str):
        self.name = name
        self.data: dict | None = None
        self.at: float | None = None            # 手上那份是几点从库里读的(墙钟)
        self.tried: float | None = None         # 上一趟什么时候完的(单调钟)
        self.error = ""                         # 上一趟没成是哪个词; 成了是空
        self.running: threading.Event | None = None
        self._lock = threading.Lock()

    def refresh(self, get_client) -> None:
        """该换新的、又没有一趟在跑, 就在后台起一趟。立刻返回。"""
        with self._lock:
            keep = TTL_BAD if self.error else TTL[self.name]
            if self.running is not None or (self.tried is not None and _clock() - self.tried < keep):
                return
            done = self.running = threading.Event()
        try:
            threading.Thread(target=self._run, args=(get_client, done), name=f"flow-{self.name}", daemon=True).start()
        except RuntimeError:                    # 起不了线程(机器的线程用满了): 当这一趟没读成
            self._settle(None, None, "unavailable", done)

    def _run(self, get_client, done: threading.Event) -> None:
        data, error, at = None, "", time.time()
        try:
            raw = get_client().rpc(RPC, {"_part": self.name}).execute().data
            data = clean(SHAPE[self.name], raw)
            if not data:                        # 函数在、回的不是这个样子(比如词没认出来回了空)
                data, error = None, "unavailable"
                logger.warning("ops flow: %s came back in an unexpected shape", self.name)
        except Exception as exc:                # noqa: BLE001 — 原文不进日志、不回给对方
            error = classify(exc)
            logger.warning("ops flow: %s failed %s (%s)", self.name, error, store.exc_label(exc))
        finally:
            self._settle(data, at, error, done)

    def _settle(self, data, at, error: str, done: threading.Event) -> None:
        with self._lock:
            if data is not None:
                self.data, self.at = data, at   # 没读成时手上那份留着, 带它自己的时刻
            self.error, self.tried, self.running = error, _clock(), None
        done.set()

    def pending(self) -> threading.Event | None:
        """手上什么都没有、又有一趟在跑: 那一趟。别的情形不用等。"""
        with self._lock:
            return self.running if self.data is None else None

    def view(self) -> tuple[dict | None, str]:
        """``(回给对方的那一块, 没有的话是哪个词)``。"""
        with self._lock:
            if self.data is not None:
                return {"at": _stamp(self.at), **self.data}, ""
            return None, "timeout" if self.running is not None else self.error or "unavailable"


_parts = {name: _Part(name) for name in TTL}


def refresh(get_client) -> None:
    """两部分各看一眼要不要换新的。``get_client`` 在后台线程里才调(第一次建连接也不占请求)。"""
    for part in _parts.values():
        part.refresh(get_client)


def waiting() -> bool:
    return any(part.pending() is not None for part in _parts.values())


def wait() -> None:
    """等手上没有的那几部分读回来, 两部分合计最多 FIRST_WAIT 秒。会堵住线程, 只在线程池里调。"""
    until = _clock() + FIRST_WAIT
    for part in _parts.values():
        done = part.pending()
        if done is not None:
            done.wait(max(0.0, until - _clock()))


def reply(commit: str) -> tuple[int, dict]:
    """``(状态码, 回包)``。只看手上有的, 不碰库。两部分都没有才是 503。"""
    out, errors = {"v": 1}, {}
    for name, part in _parts.items():
        out[name], error = part.view()
        if error:
            errors[name] = error
    if len(errors) == len(_parts):
        return 503, dict(NOT_READY_BODY if "not_ready" in errors.values() else UNAVAILABLE_BODY)
    return 200, {**out, "errors": errors, "proc": proc(commit)}


# ── 这个进程自己知道的 ──────────────────────────────────────────────────────────────────────────────────
# 写手插件来没来过只记在内存里: 它每 30 分钟取一次协议, 这一下故意不进库(calllog.SKIP_TOOLS)。重启会忘, 所以同时回启动时刻。
_started_at = time.time()
_last_plugin_at: float | None = None
_WRITER_APPS = frozenset({clientmark.DSH_PLUGIN, clientmark.WORKBUDDY_SKILL,
                          clientmark.OTHER_MCP})    # WorkBuddy 有时认不出来, 落在 other_mcp(§3.37)


def is_plugin(mark: "clientmark.Mark") -> bool:
    """来取协议的是不是写手那头的客户端。插件走 REST 取时没有报名字, 只看得出是 Node 自带的 fetch(UA 整个是 ``node``、不带
    Origin); 用 curl、脚本来试的, 和负责人自测的 Claude Code, 都不算。"""
    return mark.app in _WRITER_APPS or (mark.app == clientmark.REST and mark.ua == clientmark.NODE_UA and not mark.origin)


def note_call(tool: str, mark: "clientmark.Mark") -> None:
    """一次工具调用成了(REST 和 MCP 都从 app._record_call 过来)。只认写手的客户端来取协议那一种。"""
    global _last_plugin_at
    if tool == "get_protocol" and is_plugin(mark):
        _last_plugin_at = time.time()


def proc(commit: str) -> dict:
    return {"started_at": _stamp(_started_at), "commit": commit, "last_plugin_at": _stamp(_last_plugin_at),
            "log": {k: v for k, v in calllog.stats().items() if isinstance(v, int)}}


def reset() -> None:
    """测试用: 手上的都忘掉。还在跑的那一趟读完也只写进旧的那一份。"""
    global _parts, _last_plugin_at
    _parts = {name: _Part(name) for name in TTL}
    _last_plugin_at = None
