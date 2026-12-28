"""写手自己的文风笔记, 一行一条(docs/deskcore.md §3.68)。

笔记正文只有一份, 还在 ``user_calibration_notes.notes``(简报和蒸馏都读它)。这里另记每一条的来历: 是 AI 从改稿里总结的
还是写手自己写的、什么时候、从哪几篇看出来的, 写手撤掉过哪几条, 以及「发布前改过的稿子」学到了哪一篇。12-28 起
(§3.69)同一行里还记这位写手在这个项目上只对自己关掉的团队规则(``off``)、整理规则时问过没有(``asked``)、看过要留着的
(``kept``)。来历存在
``memories`` 里这位写手、这个项目的一行 note(和 cardprefs 同一种放法, 不用迁移)。没有这一行就是没记过; 写稿的简报只读它的 ``off``。
读不到是另一回事: 要写笔记、要列给写手看的地方都得停下来(不出学习任务、不存、不列), 当成没记过的话, 下面两条规矩就守不住。

两条规矩, 都由这里保证, 不靠模型自觉:
  · 写手自己写的、改过的, AI 吸收新改稿时动不了;
  · 写手撤掉的, AI 不会再加回来。
"""
from __future__ import annotations

import difflib
import hashlib
import json
import logging
import re
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

PREFIX = "style-v1:"
LINE_MAX = 120                  # 一条最多多少字(页面上改字、加一条时)
LINES_MAX = 30                  # 一个项目最多几条(页面上加一条时; AI 那边的口径是 20 行以内)
REMOVED_MAX = 40                # 撤掉的最多记几条
SOURCES_MAX = 6                 # 一条最多记几篇来源
MARKS_MAX = 300                 # 只对自己关掉的、看过要留着的规则, 各最多记几条
NEW_DAYS = 14                   # AI 新总结的标「新」标几天
COMMENT_PREFIX = "评论："        # 只管写评论的那几条这样开头
_SAME = 0.8                     # 像到这个程度算同一条(撤掉过的不加回来)
_REWORDED = 0.6                 # 像到这个程度算把那一条改写了(写手的那条换回来)

_BULLET_RE = re.compile(r"^(?:[-*•·]\s*|\d{1,2}[.、)）]\s*(?!\d))")
_REFS_RE = re.compile(r"\s*〔([\d\s,，、和]{1,40})〕\s*$")
_COMMENT_RE = re.compile(r"^评论(?:区|里|时)?\s*[:：]")


# ── 一行 ─────────────────────────────────────────────────────────────────────

def clean(text) -> str:
    """一条: 去掉列表符号和首尾空白, 空白并成一个空格。"""
    return " ".join(_BULLET_RE.sub("", " ".join(str(text or "").split())).split())


def split(notes) -> list[str]:
    """笔记 → 一条条, 空行、重复的不要。"""
    out: dict[str, str] = {}
    for raw in str(notes or "").splitlines():
        line = clean(raw)
        if line:
            out.setdefault(key(line), line)
    return list(out.values())


def _norm(text) -> str:
    s = unicodedata.normalize("NFKC", str(text or "")).lower()
    return re.sub(r"[\s,.;:!?，。；：！？、]+", "", s)


def key(text) -> str:
    return hashlib.sha256(_norm(text).encode("utf-8")).hexdigest()[:16]


def _alike(a, b) -> float:
    return difflib.SequenceMatcher(None, _norm(a), _norm(b), autojunk=False).ratio()


def _closest(text, among, floor: float):
    best = max(among, key=lambda t: _alike(text, t), default=None)
    return best if best is not None and _alike(text, best) >= floor else None


def is_comment(line) -> bool:
    return bool(_COMMENT_RE.match(str(line or "")))


def for_notes(notes) -> str:
    """写笔记的简报带的那一份: 去掉只管评论的几条。别的一个字不动(连空行、顺序都不动)。"""
    text = str(notes or "")
    if not any(is_comment(clean(x)) for x in text.splitlines()):
        return text
    return "\n".join(x for x in text.splitlines() if not is_comment(clean(x))).strip()


def for_comments(notes) -> list[str]:
    """写评论时带的那几条: 只管评论的在前(去掉开头那个「评论：」), 别的跟着(用词、语气两边都用得上)。"""
    lines = split(notes)
    mine = [_COMMENT_RE.sub("", x).strip() for x in lines if is_comment(x)]
    return [x for x in mine if x] + [x for x in lines if not is_comment(x)]


# ── 来历 ─────────────────────────────────────────────────────────────────────

def empty() -> dict:
    return {"v": 1, "lines": {}, "removed": [], "learned_through": None, "off": {}, "asked": {}, "kept": {}}


def _shaped(raw) -> dict:
    """库里那份 JSON → 形状对的一份。认不出的丢掉, 不抛: 来历坏了不能让笔记用不了。"""
    meta = empty()
    if not isinstance(raw, dict):
        return meta
    for k, row in (raw.get("lines") if isinstance(raw.get("lines"), dict) else {}).items():
        if isinstance(row, dict) and row.get("by") in ("ai", "me"):
            meta["lines"][str(k)] = {"by": row["by"], "at": str(row.get("at") or ""),
                                     "from": [str(t) for t in row.get("from") or [] if isinstance(t, str)][:SOURCES_MAX]}
    meta["removed"] = [{"text": r["text"], "at": str(r.get("at") or ""), **({"reworded": True} if r.get("reworded") else {})}
                       for r in (raw.get("removed") if isinstance(raw.get("removed"), list) else [])
                       if isinstance(r, dict) and isinstance(r.get("text"), str) and r["text"].strip()][-REMOVED_MAX:]
    if isinstance(raw.get("learned_through"), str):
        meta["learned_through"] = raw["learned_through"]
    for part in ("off", "asked", "kept"):
        rows = raw.get(part) if isinstance(raw.get(part), dict) else {}
        meta[part] = {str(k): v for k, v in rows.items() if isinstance(v, str)}
    return meta


def identity(project_id, user_id) -> dict:
    return {"id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"deskcore:style:{project_id}:{user_id}")),
            "user_id": str(user_id), "project_id": str(project_id), "scope": "project",
            "layer": "personal", "memory_type": "note"}


def _scoped(query, who: dict):
    for k, v in who.items():
        query = query.eq(k, v)
    return query


def load(client, project_id, user_id) -> tuple[dict, str]:
    """回 (来历, 版本)。没有这一行回空的一份和空串; 读库出错原样上抛。"""
    rows = _scoped(client.table("memories").select("content, source_feedback"),
                   identity(project_id, user_id)).limit(1).execute().data or []
    if not rows:
        return empty(), ""
    rev = str(rows[0].get("source_feedback") or "")
    if not rev.startswith(PREFIX):
        raise ValueError("unexpected note")
    try:
        return _shaped(json.loads(rows[0].get("content") or "{}")), rev
    except ValueError:
        logger.warning("style meta unreadable, starting over (project=%s)", str(project_id)[:8])
        return empty(), rev


def update(client, project_id, user_id, change) -> str:
    """``change(meta)`` 就地改一份来历, 按版本写回; 撞上别的写入就重读再改一遍, 最多 3 次。回新版本号。

    ``change`` 会被调不止一次, 所以必须是照着读到的那份改、改几遍结果一样的。写不进去抛 RuntimeError。"""
    who = identity(project_id, user_id)
    for _ in range(3):
        meta, rev = load(client, project_id, user_id)
        change(meta)
        meta["removed"] = meta["removed"][-REMOVED_MAX:]
        for part in ("off", "kept"):
            meta[part] = dict(list(meta[part].items())[-MARKS_MAX:])
        new_rev = PREFIX + uuid.uuid4().hex
        values = {"content": json.dumps(meta, ensure_ascii=False), "source_feedback": new_rev}
        table = client.table("memories")
        if rev:
            saved = _scoped(table.update(values), who).eq("source_feedback", rev).execute().data
        else:
            try:
                saved = table.insert({**who, **values, "status": "candidate"}).execute().data
            except Exception as exc:
                if str(getattr(exc, "code", "")) != "23505":        # 别人刚建好这一行: 重读再改
                    raise
                saved = None
        if saved:
            return new_rev
    raise RuntimeError("style meta kept changing")


def set_off(client, project_id, user_id, rule_id, off: bool, now: datetime) -> bool:
    """团队规则只对自己关掉 / 恢复。回改没改(本来就是这样回 False)。"""
    rid = str(rule_id)
    if (rid in load(client, project_id, user_id)[0]["off"]) == off:
        return False

    def change(m: dict) -> None:
        m["off"].pop(rid, None)
        if off:
            m["off"][rid] = now.isoformat(timespec="seconds")

    update(client, project_id, user_id, change)
    return True


def set_kept(client, project_id, user_id, mark: str, now: datetime) -> None:
    """整理规则时看过、要留着的一条(tidy.mark)。"""
    update(client, project_id, user_id, lambda m: m["kept"].update({mark: now.isoformat(timespec="seconds")}))


# ── 改笔记 ───────────────────────────────────────────────────────────────────

def _mark(meta: dict, line: str, by: str, now: datetime, sources=()) -> None:
    meta["lines"][key(line)] = {"by": by, "at": now.isoformat(timespec="seconds"),
                                "from": [str(t) for t in sources][:SOURCES_MAX]}


def _tidy(meta: dict, live, now: datetime) -> None:
    """清掉早就不在笔记里的几条的来历。只清一天以前记的: 来历和笔记是两次写, 刚记下、笔记还没存完(或者别处同时在改)的那几条
    看着也「不在笔记里」, 清了写手的话就没人护着了。所以别处一律不删来历, 只在这里清。"""
    old = (now - timedelta(days=1)).isoformat(timespec="seconds")
    meta["lines"] = {k: v for k, v in meta["lines"].items() if k in live or str(v.get("at") or "") > old}


def _removed(meta: dict, line: str, now: datetime, *, reworded: bool = False) -> None:
    """记成撤掉的。``reworded``: 是写手改掉的旧说法, AI 一样不许写回来, 但页面的「撤掉的」里不列。

    又加回来的不从这里去掉(来历先写、笔记后写, 笔记没存成的话就白白少了一条): 在用的由 gone 认出来, 不算撤掉的。"""
    meta["removed"] = [r for r in meta["removed"] if key(r["text"]) != key(line)]
    meta["removed"].append({"text": line, "at": now.isoformat(timespec="seconds"),
                            **({"reworded": True} if reworded else {})})


def gone(notes, meta: dict) -> list[str]:
    """撤掉的、改掉的旧说法; 又在用的不算。"""
    live = {key(x) for x in split(notes)}
    return [r["text"] for r in meta["removed"] if key(r["text"]) not in live]


def mine(notes, meta: dict) -> list[str]:
    """写手自己写的、改过的那几条。"""
    return [x for x in split(notes) if meta["lines"].get(key(x), {}).get("by") == "me"]


def _with_refs(text) -> list[tuple[str, tuple[int, ...]]]:
    """模型写回来的一行行 → (这一条, 它标的是第几对)。没标的回空。"""
    out: dict[str, tuple[str, tuple[int, ...]]] = {}
    for raw in str(text or "").splitlines():
        refs, m = (), _REFS_RE.search(raw)
        if m:
            refs = tuple(int(n) for n in re.findall(r"\d{1,2}", m.group(1)))
            raw = raw[:m.start()]
        line = clean(raw)
        if line:
            out.setdefault(key(line), (line, refs))
    return list(out.values())


def learned(old: str, new: str, meta: dict, titles: list[str], now: datetime) -> dict:
    """AI 吸收了一批改稿之后写回来的整份笔记 → ``{notes, change, added, kept, blocked}``。

    写手自己的那几条要是被改写或漏掉, 换回原话; 写手撤掉过的不收。``titles`` 是这一批每一对的标题(第 1 对在前),
    新的一条标了〔几〕就只记那几篇, 没标就记整批。``change`` 是给 update 用的改来历的函数, 存完笔记再写: 这中间写手自己加的、
    改的一条不动。"""
    before = split(old)
    had = {key(x) for x in before}
    own = mine(old, meta)
    off = gone(old, meta)
    lines, refs, blocked = [], {}, []
    for line, nums in _with_refs(new):
        if key(line) not in had and _closest(line, off, _SAME) is not None:
            blocked.append(line)
            continue
        lines.append(line)
        refs[key(line)] = nums
    kept = []
    for line in own:
        now_keys = {key(x) for x in lines}
        if key(line) in now_keys:
            continue
        reworded = _closest(line, [x for x in lines if key(x) not in had], _REWORDED)
        if reworded is not None:
            lines[lines.index(reworded)] = line
        else:
            lines.append(line)
        kept.append(line)
    added = [x for x in lines if key(x) not in had]
    sources = {}
    for line in added:
        picked = [titles[n - 1] for n in refs.get(key(line), ()) if 1 <= n <= len(titles)] or list(titles)
        sources[key(line)] = list(dict.fromkeys(t for t in picked if t))

    def change(m: dict) -> None:
        for line in added:
            if m["lines"].get(key(line), {}).get("by") != "me":
                _mark(m, line, "ai", now, sources[key(line)])
        _tidy(m, had | {key(x) for x in lines}, now)

    return {"notes": "\n".join(lines), "change": change, "added": added, "kept": kept, "blocked": blocked}


def rewritten(old: str, new: str, meta: dict, now: datetime) -> dict:
    """写手在对话里说了要怎么改、模型整份写回来(没有吸收改稿)→ ``{notes, change, added, dropped}``。

    新出现的都算写手自己的; 不见了的都记成撤掉的(改写成别的一条的也记, 页面上不列, 同 put)。``dropped`` 是不见了的里面写手自己
    的那几条。``change`` 要在存笔记之前写下: 先存笔记的话, 来历没记上时写手的话会被当成 AI 写的。它只加不减, 笔记没存成时多出来
    的几笔没人看得见。"""
    before, after = split(old), [line for line, _ in _with_refs(new)]
    had, keep = {key(x) for x in before}, {key(x) for x in after}
    added = [x for x in after if key(x) not in had]
    lost = [x for x in before if key(x) not in keep]
    own = {key(x) for x in mine(old, meta)}

    def change(m: dict) -> None:
        for line in lost:
            _removed(m, line, now, reworded=_closest(line, added, _REWORDED) is not None)
        for line in added:
            _mark(m, line, "me", now)
        _tidy(m, had | keep, now)

    return {"notes": "\n".join(after), "change": change, "added": added, "dropped": [x for x in lost if key(x) in own]}


def put(notes: str, line_key: str | None, text: str, now: datetime):
    """页面上改一条(``line_key``)或加一条(None)→ (新笔记, change)。那一条已经不在了回 None; 改成和别的一条一样就并成一条。"""
    lines = split(notes)
    old = next((x for x in lines if line_key and key(x) == line_key), None)
    if line_key and old is None:
        return None
    if old is not None:
        lines[lines.index(old)] = text
    elif key(text) not in {key(x) for x in lines}:
        lines.append(text)

    def change(m: dict) -> None:
        if old is not None and key(old) != key(text):
            _removed(m, old, now, reworded=True)
        _mark(m, text, "me", now)

    return "\n".join(split("\n".join(lines))), change


def drop(notes: str, line_key: str, now: datetime):
    """页面上撤掉一条 → (新笔记, change); 已经不在了回 None。"""
    lines = split(notes)
    old = next((x for x in lines if key(x) == line_key), None)
    if old is None:
        return None

    def change(m: dict) -> None:
        _removed(m, old, now)

    return "\n".join(x for x in lines if key(x) != line_key), change


# ── 给页面看的 ────────────────────────────────────────────────────────────────

def rows(notes: str, meta: dict, now: datetime) -> list[dict]:
    """在用的每一条: 是谁写的、新不新、从哪几篇看出来的。"""
    fresh = now - timedelta(days=NEW_DAYS)
    out = []
    for line in split(notes):
        row = meta["lines"].get(key(line)) or {}
        try:
            at = datetime.fromisoformat(row.get("at") or "")
            at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
        except ValueError:
            at = None
        out.append({"key": key(line), "text": line, "by": row.get("by"), "from": list(row.get("from") or []),
                    "new": row.get("by") == "ai" and at is not None and at >= fresh, "comment": is_comment(line)})
    return out


def removed_rows(notes: str, meta: dict) -> list[dict]:
    """撤掉的(新的在前); 又在用的不列。"""
    live = {key(x) for x in split(notes)}
    seen: dict[str, dict] = {}
    for r in reversed(meta["removed"]):
        if key(r["text"]) not in live and not r.get("reworded"):
            seen.setdefault(key(r["text"]), {"key": key(r["text"]), "text": r["text"], "at": r["at"]})
    return list(seen.values())
