"""deskcore/opsgoals.py — 运营定的贴型指标(2026-12-31, TV D-311, docs/deskcore.md §3.72)。

老板 12-31:「项目写不写精品贴这件事不是应该一开始的时候在运营那边的指标上就得有吗？然后触发是写作台去触发呀」。
所以: 运营在运营面板上给项目加一条指标「精品贴」(要几篇), 监控服务几分钟一次把**全部**这种指标整份交过来
(``POST /ops/goals``, app.py), 写作台照着排: 写手没说写哪种贴、这个项目还没写够时, 发牌自动排几张精品贴, 并说一声还差几篇。
没有这条指标的项目什么都不变, 也不多读一次库。

三条规矩:
  · **只认指标, 不猜。** 没收到、过期了、过了截止日 = 没有指标, 照原来发牌。
  · **写手说了算。** 写手说了写哪种贴(或者说这批不要精品贴)就照他的, 这里只在末尾提一句还差几篇。
  · **每批最多三分之一**(SHARE), 不到 3 张的一批不自动排; 够了就停。

写够没有: ``target`` − max(运营表里发出去的, 写作台写成的) − 刚发牌还没写的。第一个是面板照「方向」那一列数的, 第二个是台账里
标了精品贴、写成了的牌: 两个取大的, 不相加, 发出去的多半就是写作台写的, 相加会数两遍。刚发牌还没写的先占着(HOLD_DAYS 天),
单独减: 还没写就不会在发出去的里面(Codex review on aw#250)。别处写的帖多时会多排几张, 等它们发出去、填了方向就对上了。

存在进程内存里, 不建表: 面板几分钟交一次, 写作台重启后下一次交来就有, 中间照没有指标发牌。代号对哪几个写作台项目, 交来的
那一刻查一次对照表。日志只有个数, 不带代号、项目名、项目号。
"""

from __future__ import annotations

import contextlib
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone

from . import store, vocab

logger = logging.getLogger("deskcore.opsgoals")

BODY_MAX_BYTES = 64 * 1024
GOALS_MAX = 100
TARGET_MAX = 100_000
LAYER = "J"                             # 现在只有精品贴按指标排; 别的贴型交过来当写错了, 不悄悄收下
SHARE = 3                               # 一批里最多几分之一自动排成精品贴
TTL_SEC = 24 * 3600.0                   # 面板这么久没再交过来, 手上这一份就不算数了
LOOKBACK_DAYS = 60                      # 面板没说从哪天数起(没设执行期)时, 数写作台近多少天写成的
HOLD_DAYS = 2                           # 发了还没写的精品贴牌先占着几天: 连着要两批时不重复排

_CN_TZ = timezone(timedelta(hours=8))
_CODE = re.compile(r"[A-Z0-9]{1,32}")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

TURN_SEC = 3.0                          # 同一条指标的两批同时发牌, 后一批最多等前一批这么久

_lock = threading.Lock()
_turns: dict[str, threading.Lock] = {}  # 代号 → 发牌排队用的锁(只有几条指标, 不清)
_by_project: dict[str, dict] = {}
_saved_at: float | None = None


class GoalError(ValueError):
    """交过来的东西不对。整份不收: 手上那一份原样留着, 不拿半份去排。"""


def _clock() -> float:
    return time.monotonic()


def _today() -> date:
    return datetime.now(_CN_TZ).date()


def _int(raw, low: int, what: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or not low <= raw <= TARGET_MAX:
        raise GoalError(f"{what} 要写成 {low}～{TARGET_MAX} 的整数")
    return raw


def _day(raw, what: str) -> date | None:
    if raw is None:
        return None
    if isinstance(raw, str) and _DAY.fullmatch(raw):
        try:
            return date.fromisoformat(raw)
        except ValueError:
            pass
    raise GoalError(f"{what} 要写成 2026-01-31 这样的日期, 或者 null")


def parse(payload) -> list[dict]:
    """``{"goals": [{"code", "layer", "target", "done", "since", "due"}]}`` → 收拾好的几条。空列表 = 现在一条都没有。
    有一条不对就整份不收(GoalError): 少一条和「这个项目撤了指标」分不开。"""
    goals = payload.get("goals") if isinstance(payload, dict) else None
    if not isinstance(goals, list) or len(goals) > GOALS_MAX:
        raise GoalError(f"goals 要是一个列表, 最多 {GOALS_MAX} 条")
    out, seen = [], set()
    for g in goals:
        if not isinstance(g, dict):
            raise GoalError("goals 里每一条要是一个对象")
        code = g.get("code")
        if not isinstance(code, str) or not _CODE.fullmatch(code):
            raise GoalError("code 要是写作台代号(大写字母和数字)")
        if code in seen:
            raise GoalError("同一个 code 只能有一条")
        seen.add(code)
        if vocab.layer_code(g.get("layer")) != LAYER:
            raise GoalError(f"layer 现在只收「{vocab.LAYER_NAME[LAYER]}」")
        done = g.get("done")
        out.append({"code": code, "target": _int(g.get("target"), 1, "target"),
                    "done": None if done is None else _int(done, 0, "done"),
                    "since": _day(g.get("since"), "since"), "due": _day(g.get("due"), "due")})
    return out


def _joined(goals: list[dict], ids_by_code: dict[str, set[str]]) -> list[dict]:
    """对上写作台项目的几条, 各带 ``ids``。两条指标落在同一个写作台项目上(一个项目对着两个代号)就合成一条: 要的篇数、发出去的
    篇数各自相加, 起算日取早的, 截止日取晚的 —— 只留先来的那条, 后一条就没人写了(Codex review on aw#250)。发出去的有一边数不出来
    就用另一边的(至少这么多)。"""
    out: list[dict] = []
    for g in goals:
        ids = set(ids_by_code.get(g["code"]) or ())
        if not ids:
            continue
        rec = {**g, "ids": ids}
        for old in [r for r in out if r["ids"] & ids]:
            out.remove(old)
            known = [r["done"] for r in (old, rec) if r["done"] is not None]
            rec = {"code": min(old["code"], rec["code"]), "ids": old["ids"] | rec["ids"], "target": old["target"] + rec["target"],
                   "done": sum(known) if known else None,
                   "since": min(old["since"], rec["since"]) if old["since"] and rec["since"] else None,
                   "due": max(old["due"], rec["due"]) if old["due"] and rec["due"] else None}
        out.append(rec)
    return [{**r, "ids": sorted(r["ids"])} for r in out]


def save(sb, goals: list[dict], ids_by_code: dict[str, set[str]]) -> dict:
    """整份换掉手上的。``ids_by_code`` 是 ``{写作台代号: 写作台项目 id}``(opsdoc.code_project_ids); 一个代号对着几个写作台
    项目(同一个客户分几个产品写)时, 几个项目合着算一条指标; 反过来的见 _joined。回 ``{"goals", "matched"}`` 两个数。

    顺手把每条写成了几篇数一遍存下: 打开项目时那句话用它, 不在写手等着的时候读库。"""
    global _saved_at
    fresh: dict[str, dict] = {}
    matched = sum(1 for g in goals if ids_by_code.get(g["code"]))
    for rec in _joined(goals, ids_by_code):
        rec["own"] = _count(sb, rec)
        if rec["own"] is None:                          # 这一下没数成: 起算日和项目没变就接着用上次数的(Codex review on aw#250)
            old = _rec(rec["ids"][0])
            if old is not None and (old["since"], old["ids"]) == (rec["since"], rec["ids"]):
                rec["own"] = old["own"]
        for pid in rec["ids"]:
            fresh[pid] = rec
    with _lock:
        _by_project.clear()
        _by_project.update(fresh)
        _saved_at = _clock()
    logger.info("ops goals goals=%d matched=%d", len(goals), matched)
    return {"goals": len(goals), "matched": matched}


def _count(sb, rec: dict) -> tuple[int, int] | None:
    """(写成了几张, 刚发牌还没写的几张); 没数成是 None。"""
    since = rec["since"] or (_today() - timedelta(days=LOOKBACK_DAYS))
    start = datetime(since.year, since.month, since.day, tzinfo=_CN_TZ)
    held = datetime.now(timezone.utc) - timedelta(days=HOLD_DAYS)
    return store.layer_cards_since(sb, rec["ids"], LAYER, start.isoformat(), held.isoformat())


def _rec(project_id) -> dict | None:
    with _lock:
        if _saved_at is None or _clock() - _saved_at > TTL_SEC:
            return None
        rec = _by_project.get(str(project_id or ""))
    if rec is None or (rec["due"] is not None and _today() > rec["due"]):
        return None
    return rec


def _progress(rec: dict) -> dict:
    written, held = rec["own"]
    return {"target": rec["target"], "left": max(rec["target"] - max(rec["done"] or 0, written) - held, 0)}


def cached(project_id) -> dict | None:
    """``{"target": 要几篇, "left": 还差几篇}``, 照面板上次交来时数的; 没有指标、这一趟没数成是 None。不读库。"""
    rec = _rec(project_id)
    return None if rec is None or rec["own"] is None else _progress(rec)


def current(sb, project_id) -> dict | None:
    """同 ``cached``, 写作台写成的那一半现读一次(发牌用: 刚写完上一批接着要下一批, 不能拿几分钟前的数)。现读没读成就用上次
    数的, 上次也没数成就当没有: 不知道写了几篇的时候不替写手排。没有指标的项目一次库都不读。"""
    rec = _rec(project_id)
    if rec is None:
        return None
    own = _count(sb, rec)
    if own is not None:
        rec["own"] = own
    return cached(project_id)


@contextlib.contextmanager
def turn(project_id):
    """数还差几篇、排几张、把牌占上, 这三步同一条指标(同一个代号的几个项目合着算)一次只让一批走: 两个写手同时要牌时, 不会都看到
    「还差 1 篇」各排一张(Codex review on aw#250)。最多等 TURN_SEC 秒, 等不到照走: 多排一两张好过写手干等。没有指标的项目不排队。"""
    rec = _rec(project_id)
    if rec is None:
        yield
        return
    with _lock:
        mine = _turns.setdefault(rec["code"], threading.Lock())
    got = mine.acquire(timeout=TURN_SEC)
    try:
        yield
    finally:
        if got:
            mine.release()


def auto_count(goal: dict | None, n: int) -> int:
    """这一批 ``n`` 张新牌里自动排几张精品贴: 最多三分之一(不到 3 张不排), 不超过还差的篇数。"""
    return min(goal["left"], max(int(n or 0), 0) // SHARE) if goal else 0


def reset() -> None:
    """测试用: 忘掉手上那一份。"""
    global _saved_at
    with _lock:
        _by_project.clear()
        _saved_at = None
