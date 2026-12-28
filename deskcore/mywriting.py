"""规定页上的「我的写法」: 写手自己的文风和自己的规则, 自己改(docs/deskcore.md §3.68)。

**只碰调用者自己的**: 文风是他在各个项目的调校笔记, 规则是他名下的那几条: 自己用的(layer='personal'), 和他分享给同事的
(layer='team', 只作建议, 见 sharing.py、§3.69)。别的团队规则、别人的一条都不改, 归属闸和现在的钥匙记录由 core.rules_page_edit
先核过。

同一句话用在几个项目, 库里是几行(每个项目一行规则、或者各自笔记里的一条), 页面上是一条带几个项目的勾: 存一次, 勾着的都改成
这样, 没有的补上, 去掉勾的删掉。原来同样一句要在四个项目里各记一遍, 改也要改四遍。

留痕: 规则的每一行改动都进 rule_edits(整行快照, 不带 embedding), 一次提交的几行带同一个 ``_op``, 撤销按它整组撤; 文风只记
版本号(正文不进留痕), 撤掉的那条留在 styleprefs 的「撤掉的」里。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from concurrent import futures as cf
from datetime import datetime, timedelta, timezone

from logger_utils import mask_secrets

from . import rulecheck, store, styleprefs
from .isolation import foreign_markers

logger = logging.getLogger(__name__)

STYLE_OPS = ("style_add", "style_save", "style_drop", "style_drop_all", "style_back")
RULE_OPS = ("rule_add", "rule_save", "rule_drop", "rule_drop_all", "own_undo")
OPS = STYLE_OPS + RULE_OPS
CHAT_OPS = ("rule_share", "rule_unshare")       # 对话里的 set_rule_state(share / unshare)
FOR_ME, FOR_ME_HARD, FOR_ALL = "me", "must", "team"     # 一条规则: 自己用 / 自己用、必须守 / 分享给同事
RULE_MAX = 400                  # 一条规则最多多少字(生产库最长的个人规则 232 字)
RATE = 200                      # 每把钥匙每小时最多记几行改动(一条规则用在四个项目, 改一次是四行)
_SAME_MAX = 500                 # 写之前核原文对不对得上, 原文放在网址里: 再长的核前这么多字(页面存的都比它短, 改过就对不上)
PROJECT_DAYS = 60               # 「用在哪几个项目」列最近这么多天写过稿的
RECENT_ROWS = 120               # 「最近改过的」往回看几行自己的改动
OP_KEY = "_op"                  # 快照里记这次提交的编号: 「动作:编号」
DONE = frozenset({"own_saved", "own_unchecked", "style_dropped", "rule_dropped", "undone"})

_RULE_COLS = ("id", "scope", "project_id", "content", "source_feedback", "frequency", "status", "user_id", "created_at",
              "memory_type", "source_batch_id", "expires_at", "severity", "applicability", "muted_until", "rule_kind",
              "rule_payload", "layer")


_EDITED = ("content", "severity", "rule_kind", "rule_payload", "layer")     # 存一次可能改的几列


class Refused(Exception):
    """没改成: ``code`` 是 viewpage.EDIT_RESULTS 的键。"""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# ── 和红线冲突没有 ───────────────────────────────────────────────────────────
# 按字面比, 不判意思: 红线里「不……」后面那几个字, 在这条里大半都出现、而且这条没在说「不要」, 就提示一句。另外单认一种字面
# 对不上的: 红线不让拿谁的名义作推荐证明, 这条叫人写「周围人都推荐」。2026-12-28 拿生产库 45 条个人规则对着 5 张卡调的:
# 提示 9 条, 都是真的。提示只给写手本人看, 不拦保存、不动规则。
_NEG_RE = re.compile(r"不|别(?!人|家|的|处)|勿|禁|没有|无需|避免|去掉|删")
_CUT_RE = re.compile(r"[，。；！？!?;,、\n]")
_BAN_RE = re.compile(r"(?:不(?:要|得|能|可|许|再)?|别|禁止|严禁|勿)([^，。；、\n]+(?:、[^，。；、\n]+)*)")
_OR_RE = re.compile(r"、|或者?|和|以及")
_VOUCH_RED_RE = re.compile(r"推荐证明|作证|代言")
_VOUCH_RE = re.compile(r"(?:朋友|同学|家长|亲戚|周围人|身边人|大家|专家|老师)[^，。；、]{0,4}(?:说好|推荐|夸)")


def _pairs(text: str) -> set[str]:
    bare = re.sub(r"[\s\W_的了在里就也把被给对]+", "", text.lower())
    return {bare[i:i + 2] for i in range(len(bare) - 1)}


def clash(text: str, red_lines: list[str]) -> str | None:
    """这条可能撞上的那条红线(原文); 没有回 None。"""
    does = [c for c in _CUT_RE.split(str(text or "")) if c.strip() and not _NEG_RE.search(c)]
    have = set().union(*map(_pairs, does)) if does else set()
    for red in red_lines:
        if _VOUCH_RED_RE.search(red) and any(_VOUCH_RE.search(c) for c in does):
            return red
        for ban in _BAN_RE.finditer(red):
            for phrase in _OR_RE.split(ban.group(1)):
                want = _pairs(phrase)
                if len(want) >= 3 and len(want & have) >= max(2, 0.6 * len(want)):
                    return red
    return None


# ── 读 ───────────────────────────────────────────────────────────────────────

def _own_rules(client, uid: str) -> list[dict]:
    """这位写手名下的全部规则(各个项目的 + 所有项目通用的 + 分享给同事的), 整行, 不带 embedding。"""
    rows = (client.table("memories").select(", ".join(_RULE_COLS)).eq("user_id", str(uid))
            .or_("memory_type.is.null,memory_type.eq.rule").order("created_at").order("id").limit(1000)
            .execute()).data or []
    return [r for r in rows if (r.get("memory_type") or "rule") == "rule" and str(r.get("content") or "").strip()
            and (store.row_layer(r) == "personal" or _shared(r))]


def _shared(row: dict) -> bool:
    """自己名下的这一行分享给同事了没有。调用的地方都有自己的身份(core 核过), 所以团队层里记在他名下的就是。"""
    return store.row_layer(row) == "team" and row.get("scope") == "project" and (row.get("severity") or "soft") != "hard"


def _aim(row: dict) -> str:
    """这一行现在给谁用。"""
    return FOR_ALL if _shared(row) else FOR_ME_HARD if (row.get("severity") or "soft") == "hard" else FOR_ME


def _aimed(aim: str) -> dict:
    """给谁用 → 库里那两列。分享出去的只作建议, 不能是必须守。"""
    return {"layer": "team" if aim == FOR_ALL else "personal", "severity": "hard" if aim == FOR_ME_HARD else "soft"}


def _wrote_in(client, uid: str, now: datetime) -> set[str]:
    """最近写过稿的项目。"""
    rows = (client.table("batches").select("project_id").eq("user_id", str(uid))
            .gte("created_at", (now - timedelta(days=PROJECT_DAYS)).isoformat())
            .order("created_at", desc=True).limit(500).execute()).data or []
    return {str(r["project_id"]) for r in rows if r.get("project_id")}


def _same(rows: list[dict], row: dict, ours: set[str]) -> list[dict]:
    """和 ``row`` 是同一条的那几行(字一样, 标点空白不算); 通用规则就是它自己。"""
    if row.get("scope") == "global":
        return [row]
    key = styleprefs.key(row["content"])
    return [r for r in rows if r.get("scope") == "project" and str(r.get("project_id")) in ours
            and styleprefs.key(r["content"]) == key]


def _digest(obj) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def _seen_rules(group: list[dict]) -> str:
    return _digest(sorted([str(r["id"]), r["content"], _aim(r)] for r in group))


def _seen_style(line_key: str, pids) -> str:
    return _digest([line_key, sorted(pids)])


def _style_pids(notes: dict, line_key: str, ours: set[str]) -> list[str]:
    return [p for p, (text, _rev) in notes.items() if p in ours and line_key in {styleprefs.key(x) for x in styleprefs.split(text)}]


def load(client, pid: str, uid: str, team: str, *, now: datetime, archived, red_lines, waiting) -> dict:
    """「我的写法」那一块的数据。几次读一起发; 哪一样读不到都原样上抛(整块写「这次没读到」, 不出一份缺了东西的)。

    ``archived`` / ``red_lines`` / ``waiting`` 是 core 给的三个函数: 项目归档没有、这个项目卡上的红线、还有几篇没学。"""
    jobs = {"projects": lambda: store.isolation_projects(client, owner_id=team), "rules": lambda: _own_rules(client, uid),
            "notes": lambda: store.user_calibrations(client, uid), "wrote": lambda: _wrote_in(client, uid, now),
            "meta": lambda: styleprefs.load(client, pid, uid)[0], "red": red_lines, "waiting": waiting}
    with cf.ThreadPoolExecutor(max_workers=4, thread_name_prefix="my-writing") as ex:
        got = {k: f.result() for k, f in {k: ex.submit(fn) for k, fn in jobs.items()}.items()}
    ours = {str(p["id"]) for p in got["projects"]}
    rules = [r for r in got["rules"] if r.get("scope") == "global" or str(r.get("project_id")) in ours]
    used = {str(r["project_id"]) for r in rules if r.get("project_id")} | {p for p, (t, _r) in got["notes"].items() if t}
    names = [{"id": str(p["id"]), "name": str(p.get("name") or "").strip() or "没有名字的项目"} for p in got["projects"]
             if str(p["id"]) == str(pid) or str(p["id"]) in used or (str(p["id"]) in got["wrote"] and not archived(p))]
    names.sort(key=lambda p: (p["id"] != str(pid), p["name"]))
    here = got["notes"].get(str(pid), ("", ""))[0]
    style = []
    for line in styleprefs.rows(here, got["meta"], now):
        pids = _style_pids(got["notes"], line["key"], ours)
        style.append({**line, "projects": pids, "seen": _seen_style(line["key"], pids), "clash": clash(line["text"], got["red"])})
    own = {}
    for r in rules:
        if r.get("scope") != "global" and str(r.get("project_id")) != str(pid):
            continue
        group = _same(rules, r, ours)
        own[str(r["id"])] = {"id": str(r["id"]), "seen": _seen_rules(group), "text": r["content"], "global": r.get("scope") == "global",
                             "aim": _aim(r), "clash": clash(r["content"], got["red"]),
                             "projects": sorted({str(x["project_id"]) for x in group if x.get("project_id")})}
    return {"here": str(pid), "projects": names, "style": style, "removed": styleprefs.removed_rows(here, got["meta"]),
            "waiting": got["waiting"], "rules": own}


# ── 「最近改过的」里自己的那几次 ─────────────────────────────────────────────

_EDIT_COLS = ("id, created_at, action, undoes, memory_id, project_id, by_name, a_op:after->>_op, b_op:before->>_op, "
              "a_text:after->>content, b_text:before->>content, a_sev:after->>severity, b_sev:before->>severity, "
              "a_layer:after->>layer, b_layer:before->>layer, via")


def recent(client, key_fp: str, pid: str) -> list[dict]:
    """这把钥匙在页面上改自己规则的那几次(新的在前)。只读自己改的, 别人的一行不读。停用、恢复的行也读: 不列, 只用来认
    「之后又改过」。"""
    rows = (client.table(store.RULE_EDITS_TABLE).select(_EDIT_COLS).eq("by_key", key_fp).order("id", desc=True).limit(RECENT_ROWS)
            .execute()).data or []
    return _groups(rows, str(pid))


def _groups(rows: list[dict], pid: str) -> list[dict]:
    """一次提交一行: 碰到这个项目的、或者所有项目通用的规则的才列。形状同 core._rules_page_recent 的一行。"""
    groups: dict[str, list[dict]] = {}
    for r in rows:
        op = r.get("a_op") or r.get("b_op")
        if op and op.split(":", 1)[0] in RULE_OPS + CHAT_OPS:
            groups.setdefault(op, []).append(r)
    undone = {r["undoes"] for r in rows if r.get("undoes") is not None}
    newest: dict[str, int] = {}                         # 每条规则最后一次改动(rows 新的在前)
    for r in rows:
        newest.setdefault(str(r.get("memory_id")), r["id"])
    out = []
    for op, group in groups.items():
        name = op.split(":", 1)[0]
        if any(r.get("project_id") in (None, pid) for r in group):
            text = " ".join(str(next((r.get("a_text") or r.get("b_text") for r in group), "") or "").split())
            out.append({"edit_id": max(r["id"] for r in group), "ids": [r["id"] for r in group], "when": group[0].get("created_at"),
                        "by": group[0].get("by_name"), "via": group[0].get("via"), "head": text[:30], "more": len(text) > 30,
                        "mid8": str(group[0]["memory_id"])[:8], "undo_row": name == "own_undo", "what": _what(name, group),
                        "mute_to": None, "own": True,
                        "can_undo": name != "own_undo" and not any(r["id"] in undone or newest[str(r["memory_id"])] != r["id"]
                                                               for r in group)})
    return out


def _what(name: str, group: list[dict]) -> list[str]:
    moved = [r for r in group if r["action"] == "text" and (r.get("a_layer") or "team") != (r.get("b_layer") or "team")]
    if name == "own_undo":                              # 撤销的是反过来的那一步: 删掉的撤回来叫「撤销 · 删除」
        back = {"text": "text", "delete": "create", "restore": "delete"}
        return list(dict.fromkeys(("unshare" if r["a_layer"] == "team" else "share") if r in moved else back.get(r["action"], "other")
                                  for r in group))
    if name == "rule_add":
        return ["create"]
    if name.startswith("rule_drop"):
        return ["delete"]
    out = []
    if any(r["action"] == "text" and r.get("a_text") != r.get("b_text") for r in group):
        out.append("text")
    if moved:
        out.append("share" if moved[0].get("a_layer") == "team" else "unshare")
    elif any(r["action"] == "text" and r.get("a_sev") != r.get("b_sev") for r in group):
        out.append("severity")
    if any(r["action"] in ("create", "delete") for r in group):
        out.append("projects")
    return out or ["other"]


# ── 改 ───────────────────────────────────────────────────────────────────────

def edit(client, project: dict, *, uid: str, team: str, name: str, key_fp: str, op: str, form: dict, now: datetime) -> dict:
    """改一次。回 ``{"code", "projects"}``: 结果代号, 和规则变了的那几个项目(core 拿去补编)。不改的抛 Refused。"""
    who = {"uid": str(uid), "team": str(team), "name": name, "key": key_fp, "now": now, "via": "page"}
    if op == "own_undo":
        return _undo(client, who, form.get("edit_id"))
    text = _text(form.get("text"), op) if op in ("style_add", "style_save", "rule_add", "rule_save") else ""
    projects = store.isolation_projects(client, owner_id=str(team))
    by_id = {str(p["id"]): p for p in projects}
    pid = str(project["id"])
    wanted = [p for p in dict.fromkeys(str(x) for x in form.get("projects") or []) if p in by_id]
    if op in STYLE_OPS:
        return _style(client, who, pid, by_id, wanted, op, form, text)
    return _rule(client, who, pid, by_id, wanted, op, form, text)


def _text(raw, op: str) -> str:
    text = str(raw or "").replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    style = op in STYLE_OPS
    text = styleprefs.clean(text) if style else "\n".join(x.strip() for x in text.split("\n") if x.strip())
    if not text or len(text) > (styleprefs.LINE_MAX if style else RULE_MAX) or mask_secrets(text) != text:
        raise Refused("own_text")
    return text


def _fits(text: str, targets, by_id: dict, *, everywhere: bool = False) -> None:
    """别的项目的品牌名、专属词不许写进来(同 record_rule 那道隔离)。"""
    projects = list(by_id.values())
    if everywhere:
        bad = foreign_markers(text, {}, projects, global_scope=True)
    else:
        bad = any(foreign_markers(text, by_id[p], projects) for p in targets)
    if bad:
        raise Refused("own_foreign")


def _style(client, who: dict, pid: str, by_id: dict, wanted: list[str], op: str, form: dict, text: str) -> dict:
    uid, now = who["uid"], who["now"]
    notes = store.user_calibrations(client, uid)
    line_key = str(form.get("key") or "")
    if op == "style_back":
        meta = styleprefs.load(client, pid, uid)[0]
        text = next((r["text"] for r in styleprefs.removed_rows(notes.get(pid, ("", ""))[0], meta) if r["key"] == line_key), "")
        if not text:
            raise Refused("own_stale")
        wanted = [pid]
    elif op != "style_add":
        had = _style_pids(notes, line_key, set(by_id))
        if pid not in had or form.get("seen") != _seen_style(line_key, had):
            raise Refused("own_stale")
    if op in ("style_drop", "style_drop_all"):
        for p in [pid] if op == "style_drop" else had:
            _write_style(client, who, p, op, lambda old: styleprefs.drop(old, line_key, now))
        return {"code": "style_dropped", "projects": []}
    if not wanted:
        raise Refused("own_none")
    _fits(text, wanted, by_id)
    had = [] if op in ("style_add", "style_back") else had
    keep = styleprefs.key(text)
    for p in wanted:
        lines = {styleprefs.key(x) for x in styleprefs.split(notes.get(p, ("", ""))[0])}
        if p not in had and keep not in lines and len(lines) >= styleprefs.LINES_MAX:
            raise Refused("own_full")
    for p in wanted:
        # 存的这一会儿原来那条被别处改掉了: 当成加一条, 不能说存好了其实没存
        _write_style(client, who, p, op, lambda old, k=line_key if p in had else None: styleprefs.put(old, k, text, now)
                     or styleprefs.put(old, None, text, now))
    for p in had:
        if p not in wanted:
            _write_style(client, who, p, op, lambda old: styleprefs.drop(old, line_key, now))
    return {"code": "own_saved", "projects": []}


def _write_style(client, who: dict, pid: str, op: str, change) -> None:
    """一个项目的笔记改一条, 按版本存; 撞上别的写入就重读再改, 最多 3 次。那一条已经不在了就不用改。

    来历先写、笔记后写: 笔记没写成时多出来的来历没人看得见, 反过来的话, 写手改过的会被当成 AI 写的。"""
    for _ in range(3):
        old, rev = store.get_user_calibration(client, pid, who["uid"])
        got = change(old)
        if got is None:
            return
        new, mark = got
        styleprefs.update(client, pid, who["uid"], mark)
        if new:
            saved = store.save_user_calibration_cas(client, pid, who["uid"], new, expected_revision=rev or "new", edit_ids=[],
                                                   team_id=who["team"])
        else:
            saved = store.clear_user_calibration_cas(client, pid, who["uid"], expected_revision=rev)
        if saved:
            _log_style(client, who, pid, op, rev, (saved or {}).get("revision") if isinstance(saved, dict) else None)
            return
    raise Refused("busy")


def _log_style(client, who: dict, pid: str, op: str, before, after) -> None:
    """记一行: 只有版本号, 没有正文(每小时几次也数它)。记不上只响一声, 笔记已经存下了。"""
    try:
        client.table(store.RULE_EDITS_TABLE).insert({
            "project_id": pid, "memory_id": styleprefs.identity(pid, who["uid"])["id"], "target": "rule", "action": "text",
            "via": "page", "by_name": who["name"], "by_key": who["key"], "before": {"revision": before},
            "after": {"revision": after, "style_op": op}}, returning="minimal").execute()
    except Exception as exc:                            # noqa: BLE001 — 报错里可能带整行, 只记类型
        logger.warning("my writing: style edit not logged (%s, project=%s)", type(exc).__name__, pid[:8])


# ── 规则 ─────────────────────────────────────────────────────────────────────

_JOINT_RE = re.compile(r"[\s,.;:!?，。；：！？、\"'“”‘’「」『』《》()（）/和与或及]+")


def _without(text: str, words) -> str:
    """词表里的词换成一个占位(连着几个算一个), 去掉标点和「和、与、或、及」: 剩下的就是这条规则除了词以外说的话。"""
    for w in sorted((str(w) for w in words if w), key=len, reverse=True):
        text = text.replace(w, "\0")
    return re.sub("\0+", "\0", _JOINT_RE.sub("", text))


def _check_for(row: dict, text: str) -> tuple:
    """改字以后, 原来那份「代码逐篇查」的词表还留不留。只有增减了词表里的词、别的字一个没动才留(去掉的词跟着去掉); 别的字动了,
    「不许用」可能变成「必须用」、「标题里」可能变成「正文里」, 这里认不出来, 整份去掉, 页面上说一声。"""
    kind, payload = row.get("rule_kind"), row.get("rule_payload")
    if not kind or kind == "free_text" or styleprefs.key(text) == styleprefs.key(row["content"]):
        return kind, payload
    payload = payload if isinstance(payload, dict) else {}
    slot = next((k for k in ("words", "any") if isinstance(payload.get(k), list)), None)
    if slot is None:
        return None, None                               # 正则、字数: 说不清新写法还是不是那个意思
    if _without(text, payload[slot]) != _without(row["content"], payload[slot]):
        return None, None
    stay = [w for w in payload[slot] if w in text or w not in row["content"]]
    return (kind, {**payload, slot: stay}) if any(w in text for w in stay) else (None, None)


def _copy_for(like: dict, check: tuple, text: str, target: dict, projects: list[dict]) -> dict:
    """一条规则新用到另一个项目: 跟过去的词表和原话页面上看不见, 不许把这个项目的产品名带过去(同 record_rule 那道隔离)。
    「必须出现」的话只有写在规则里、写手看得见的才跟过去(规则的字过过 _fits)。原话里有别的项目的专属词就不带。"""
    kind, payload = check
    if kind == "required_phrase":
        found = rulecheck.spec_of({"rule_kind": kind, "rule_payload": payload}) or {}
        if not found.get("any") or any(w not in text for w in found["any"]):
            kind, payload = None, None
    said = like.get("source_feedback") or "deskcore"
    return {"rule_kind": kind, "rule_payload": payload,
            "source_feedback": "deskcore" if foreign_markers(said, target, projects) else said}


def _rule(client, who: dict, pid: str, by_id: dict, wanted: list[str], op: str, form: dict, text: str) -> dict:
    rows = [r for r in _own_rules(client, who["uid"]) if r.get("scope") == "global" or str(r.get("project_id")) in by_id]
    creates, updates, deletes, source = [], [], [], None
    group: list[dict] = []
    if op != "rule_add":
        source = next((r for r in rows if str(r["id"]) == str(form.get("key") or "")
                       and (r.get("scope") == "global" or str(r.get("project_id")) == pid)), None)
        group = _same(rows, source, set(by_id)) if source else []
        if not source or form.get("seen") != _seen_rules(group):
            raise Refused("own_stale")
    if op in ("rule_drop", "rule_drop_all"):
        deletes = group if op == "rule_drop_all" else [r for r in group if r.get("scope") == "global" or str(r["project_id"]) == pid]
        _apply(client, who, op, deletes=deletes)
        return {"code": "rule_dropped", "projects": _pids(deletes, pid)}
    everywhere = bool(source) and source.get("scope") == "global"
    if not wanted and not everywhere:
        raise Refused("own_none")
    _fits(text, wanted, by_id, everywhere=everywhere)
    aim = form.get("aim")
    if aim not in (FOR_ME, FOR_ME_HARD, FOR_ALL):
        raise Refused("bad")
    if aim == FOR_ALL and everywhere:                   # 团队层的通用规则管全队所有项目, 不由哪一位写手定
        raise Refused("own_wide")
    mine = {str(r["id"]) for r in group}
    if any(styleprefs.key(r["content"]) == styleprefs.key(text) and str(r["id"]) not in mine
           and (r.get("scope") == "global" if everywhere else str(r.get("project_id")) in wanted) for r in rows):
        raise Refused("own_dup")
    if aim == FOR_ALL:
        if any(r.get("status") != "confirmed" for r in group):
            raise Refused("own_trial")
        _not_shared_yet(client, text, wanted, mine)
    had = {str(r["project_id"]) for r in group if r.get("project_id")}
    for r in group:
        if not everywhere and str(r["project_id"]) not in wanted:
            deletes.append(r)
            continue
        kind, payload = _check_for(r, text)
        new = {**r, "content": text, **_aimed(aim), "rule_kind": kind, "rule_payload": payload}
        if new != r:
            updates.append((r, new))
    like = source or {}
    check, taken = _check_for(like, text) if like else (None, None), {str(r["id"]) for r in rows}
    for p in [] if everywhere else wanted:
        if p not in had:
            # 编号照「谁、哪个项目、哪句话」算: 连点两下「存」的第二次撞上主键, 不会记成两条
            rid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"deskcore:own-rule:{who['uid']}:{p}:{styleprefs.key(text)}"))
            while rid in taken:                         # 原来那条后来改成了别的话, 编号还占着
                rid = str(uuid.uuid5(uuid.NAMESPACE_URL, rid))
            creates.append({**dict.fromkeys(_RULE_COLS), "id": rid, "scope": "project",
                            "project_id": p, "content": text, "frequency": 1, "status": "confirmed", "user_id": who["uid"],
                            "created_at": who["now"].isoformat(), "memory_type": "rule", **_aimed(aim),
                            "applicability": like.get("applicability"),
                            **_copy_for(like, check, text, by_id[p], list(by_id.values()))})
    if not (creates or updates or deletes):
        raise Refused("noop")
    try:
        _apply(client, who, op, creates=creates, updates=updates, deletes=deletes)
    except Exception as exc:
        if str(getattr(exc, "code", "")) == "23505":
            raise Refused("own_dup") from None
        raise
    lost = any((b.get("rule_kind") or "free_text") != "free_text" and a.get("rule_kind") is None
               for b, a in updates + [(like, x) for x in creates])
    return {"code": "own_unchecked" if lost else "own_saved",
            "projects": _pids(creates + [a for _b, a in updates] + deletes, pid)}


def _not_shared_yet(client, text: str, pids: list[str], mine: set[str]) -> None:
    """要分享的这句, 那几个项目里还没有一条一样的团队规则(不管是谁记的、谁分享的)。"""
    if not pids:
        return
    rows = (client.table("memories").select("id, content, memory_type, status").in_("project_id", pids).eq("scope", "project")
            .eq("layer", "team").order("id").limit(1000).execute()).data or []
    if any((r.get("memory_type") or "rule") == "rule" and r.get("status") == "confirmed" and str(r["id"]) not in mine
           and styleprefs.key(r.get("content")) == styleprefs.key(text) for r in rows):
        raise Refused("own_shared")


def shared_copy(client, uid: str, pid: str, content: str) -> str | None:
    """这位写手在这个项目里已经分享给同事的、一字不差的那一条的编号。"""
    rows = (client.table("memories").select("id, scope, severity, layer, memory_type").eq("user_id", uid).eq("project_id", pid)
            .eq("layer", "team").eq("content", content).limit(5).execute()).data or []
    return next((str(r["id"]) for r in rows if (r.get("memory_type") or "rule") == "rule" and _shared(r)), None)


def share(client, *, uid: str, team: str, name: str, key_fp, memory_id: str, on: bool, now: datetime) -> dict:
    """对话里把自己的一条规则分享给同事 / 收回来。同一句用在几个项目的一起(同页面)。回 ``{"changed", "projects", "was_hard"}``,
    ``projects`` 是这几个项目的名字。"""
    who = {"uid": str(uid), "team": str(team), "name": name, "key": key_fp, "now": now, "via": "chat"}
    ours = {str(p["id"]): str(p.get("name") or "") for p in store.isolation_projects(client, owner_id=str(team))}
    rows = [r for r in _own_rules(client, uid) if r.get("scope") == "global" or str(r.get("project_id")) in ours]
    source = next((r for r in rows if str(r["id"]) == str(memory_id)), None)
    if source is None:
        raise Refused("own_stale")
    if source.get("scope") == "global":
        raise Refused("own_wide")
    group = _same(rows, source, set(ours))
    where = [ours[p] for p in _pids(group, "")]
    if not on and not _shared(source):                  # 本来就是自己的: 不把「必须守」顺手改掉
        return {"changed": False, "projects": where, "was_hard": False}
    updates = [(r, {**r, **_aimed(FOR_ALL if on else FOR_ME)}) for r in group if _shared(r) != on]
    if on:
        if any(r.get("status") != "confirmed" for r in group):
            raise Refused("own_trial")
        _not_shared_yet(client, source["content"], [str(r["project_id"]) for r in group], {str(r["id"]) for r in group})
    if updates:
        _apply(client, who, "rule_share" if on else "rule_unshare", updates=updates)
    return {"changed": bool(updates), "projects": where, "was_hard": any(_aim(b) == FOR_ME_HARD for b, _a in updates)}


def _pids(rows: list[dict], pid: str) -> list[str]:
    return list(dict.fromkeys(str(r.get("project_id") or pid) for r in rows))


def _apply(client, who: dict, op: str, *, creates=(), updates=(), deletes=(), undoes: dict | None = None) -> None:
    """把一次提交写下去: 建 → 改 → 留痕 → 删。PostgREST 一次一个请求, 不是一个事务, 所以:
      · 留痕之前哪一步没成, 把已经做的退回去, 整次算没改;
      · 删放在最后: 留痕(里面有整行, 能找回来)写成了才删。删没删成说不准时回 busy, 刷新页面看得到;
      · 改和删都带着读到的那个样子去写: 这一会儿被别处改过的对不上, 就不写, 不会盖掉另一次改动。"""
    table = lambda: client.table("memories")            # noqa: E731
    stamp, undoes = f"{op}:{uuid.uuid4().hex[:12]}", undoes or {}

    def note(action, row, before, after):
        return {"project_id": row.get("project_id"), "memory_id": str(row["id"]), "target": "rule", "action": action,
                "before": {**before, OP_KEY: stamp} if before else None, "after": {**after, OP_KEY: stamp} if after else None,
                "via": who["via"], "by_name": who["name"], "by_key": who["key"], "undoes": undoes.get(str(row["id"]))}

    def same(q, row):
        q = q.eq("id", row["id"]).eq("user_id", who["uid"]).eq("layer", store.row_layer(row))
        q = q.is_("severity", "null") if row.get("severity") is None else q.eq("severity", row["severity"])
        if len(row["content"]) <= _SAME_MAX:
            return q.eq("content", row["content"])
        return q.ilike("content", re.sub(r"([\\%_])", r"\\\1", row["content"][:_SAME_MAX]) + "%")

    def write(row, new):
        fields = {k: new.get(k) for k in _EDITED if new.get(k) != row.get(k)}
        if "content" in fields:
            fields["embedding"] = None                  # 字变了, 旧向量不能留; core 在后台补算
        return same(table().update(fields), row).execute().data

    log = ([note("restore" if str(r["id"]) in undoes else "create", r, None, r) for r in creates]
           + [note("text", b, b, a) for b, a in updates] + [note("delete", r, r, None) for r in deletes])
    done = []
    try:
        if creates:
            table().insert([dict(r) for r in creates]).execute()
            done.append(lambda: table().delete().in_("id", [str(r["id"]) for r in creates]).eq("user_id", who["uid"]).execute())
        for before, after in updates:
            if not write(before, after):
                raise Refused("own_stale")
            done.append(lambda b=before, a=after: write(a, b))
        if [r for r in deletes if not same(table().select("id"), r).execute().data]:
            raise Refused("own_stale")
        client.table(store.RULE_EDITS_TABLE).insert(log, returning="minimal").execute()
    except Exception:
        for back in reversed(done):
            try:
                back()
            except Exception as exc:                    # noqa: BLE001
                logger.error("my writing: rolling back a refused edit failed (%s)", type(exc).__name__)
        raise
    if [r for r in deletes if not same(table().delete(), r).execute().data]:
        raise Refused("busy")


def _state(row: dict) -> tuple:
    """一条规则现在是什么样: 在哪个项目、字、软硬、停没停、管哪一种贴、给谁用。留痕之外改过的也认得出。"""
    until = row.get("muted_until")
    return (str(row.get("project_id") or ""), row.get("content"), row.get("severity") or "soft", row.get("status"), store._ts(until) if until else None,
            row.get("applicability") or None, store.row_layer(row))


def _undo(client, who: dict, edit_id) -> dict:
    """撤销自己的一次提交(一组几行一起)。之后又改过的不撤。"""
    edits = lambda: client.table(store.RULE_EDITS_TABLE)     # noqa: E731
    first = (edits().select("*").eq("id", edit_id).eq("by_key", who["key"]).limit(1).execute()).data or []
    stamp = ((first[0].get("after") or first[0].get("before") or {}) if first else {}).get(OP_KEY)
    if not stamp:
        raise Refused("not_found")
    if first[0].get("undoes") is not None:
        raise Refused("unsupported")
    group = {r["id"]: r for side in ("after", "before") for r in
             (edits().select("*").eq("by_key", who["key"]).eq(f"{side}->>{OP_KEY}", stamp).execute()).data or []}
    if any(str((r.get("after") or r.get("before"))["user_id"]) != who["uid"] for r in group.values()):
        raise Refused("moved")
    if (edits().select("id").in_("undoes", list(group)).limit(1).execute()).data:
        raise Refused("already_undone")
    # 之后又动过(停用、恢复也算, 在哪儿改的都算)的不撤, 同 deskcore_rule_undo
    after = (edits().select("id").in_("memory_id", sorted({str(r["memory_id"]) for r in group.values()})).gt("id", min(group))
             .limit(len(group) + 1).execute()).data or []
    if any(r["id"] not in group for r in after):
        raise Refused("changed_again")
    ours = {str(p["id"]) for p in store.isolation_projects(client, owner_id=who["team"])}
    now = {str(r["id"]): r for r in _own_rules(client, who["uid"])}
    creates, updates, deletes = [], [], []
    for r in group.values():
        was, then, live = r.get("before"), r.get("after"), now.get(str(r["memory_id"]))
        if any(x and x.get("project_id") and str(x["project_id"]) not in ours for x in (was, then, live)):
            raise Refused("moved")                      # 项目后来归了别的团队: 那边的规则一条都不碰
        if then is None:
            if live is not None:
                raise Refused("changed_again")
            creates.append({k: was.get(k) for k in _RULE_COLS})
            continue
        if live is None or _state(live) != _state(then):
            raise Refused("changed_again")
        if was is None:
            deletes.append(live)
        else:
            updates.append((live, {**live, **{k: was.get(k) for k in _EDITED}}))
    try:
        _apply(client, who, "own_undo", creates=creates, updates=updates, deletes=deletes,
               undoes={str(r["memory_id"]): r["id"] for r in group.values()})
    except Exception as exc:
        if str(getattr(exc, "code", "")) == "23505":    # 同时点了两下: 库里一次改动只许撤一次
            raise Refused("already_undone") from None
        raise
    return {"code": "undone", "projects": _pids(creates + [a for _b, a in updates] + deletes, "")}
