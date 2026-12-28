"""deskcore/knowledge_ops.py — 在运营面板上改行业知识库(D-238 续; 12-18 owner: 「实时更新和编辑」「无缝衔接进目前的工作台」
「每一条不应该由我这边的总控来决定」)。

面板(linkcheck 运营面板的「行业知识」页)服务对服务打 ``GET`` / ``POST /ops/knowledge``(app.py, 和 ``/ops/context`` 同一把
``DESKCORE_OPS_TOKEN``), 这里是那两个路由背后的事, 一次模型都不调:

  · **看**(``view``): 全部知识包(各状态几条)、每个写作台代号订了哪几个包; 带 ``pack`` 时再给这个包的全部条目(三种状态都给,
    带版本号、谁建的、谁最后改的、谁核的、什么时候, 有毛病的带一句一句中文); 带 ``key`` 时只给这一条和它最近几版。
  · **改**(``act``): ``save`` 新建 / 改一条, ``status`` 核过 / 退役 / 撤回待核, ``pack`` 新建 / 改一个包, ``subscribe``
    一个写作台代号订 / 退一个包, ``draft`` 给一个包下一单自动起草(12-18 续, 见 ``knowledge_drafts.py``: 面板采好小红书摘要
    一起交来, 写作台只存单, 三省六部的 worker 上网查出处起草, 存成待核)。看一个包时另回这个包最近几单(``drafts``)。

规矩:
  · **谁都能改, 但要留名**: 面板只有一道共用口令、不分人, 所以改条目、改包都要填名字(≤ 20 字), 记进 created_by / updated_by
    和版本表(``knowledge_revisions``, 每改一次一行, 只追加)。**没有总控那一道**: 「核过」就是团队里一个人填了名字说
    「我看过、对的」, 核对人就是他。
  · **只有核过的给写手模型**(和导入同一条, ``knowledge.read_entries`` 只读 reviewed)。存的时候勾「存完就给写手用」=
    存成已核、核对人是自己; 不勾 = 存成待核。批量导入的都是待核, 等人在面板上点「核过」; AI 起草的也是, 除非三省六部开了
    机器核对(D-298): 每一句都拿到官方原文的由它直接存成已核, 核对人「机器核对」。它改过、没核过去的几处在
    ``body.check``, 面板带出来给人看(``check``); 人一存、一改状态, 那几处说的就是旧内容了, 跟着没掉。
  · **两个人同时改不互相盖掉**: 每次改都带着打开时的版本号(``base_revision``); 库里已经不是这一版就 409, 说是谁刚改过;
    写的时候再按版本号做条件更新, 两个请求前后脚到也只有一个成。
  · **改完马上生效**: 写完当场 ``knowledge.forget(pack)``(写作台是一个进程, 写手下一次要评论 / 查询就读新的); 订阅改的是
    项目行, 评论和查询每次现读项目行, 也是下一次就生效。别的进程(CLI)改的最多 ``knowledge.MEMO_TTL_SEC`` 秒后用上。
  · 校验和导入同一套(``knowledge.validate_entry`` / ``validate_pack``), 问题清单翻成一句一句中文给面板
    (``problem_words``)。
  · 日志只打动作、包代号、条目 key、版本号、状态、个数; 条目内容、名字、项目名都不进日志。
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import time
import unicodedata

from . import context as _ctx, core, delivery, knowledge as K, knowledge_drafts as KD, opsdoc, store

logger = logging.getLogger("deskcore")

# 64 KB 够改一条; 下单自动起草时一起交来的小红书摘要顶满约 110 KB(UTF-8), 面板按 \uXXXX 转义(一个汉字 6 字节)发过来约 230 KB
BODY_MAX_BYTES = 320 * 1024
EDITOR_MAX = K.REVIEWER_MAX
HISTORY_SHOWN = 10
CHECK_NOTES_MAX = 8
ACTIONS = ("save", "status", "pack", "subscribe", "draft")
STATUS_TO = ("reviewed", "retired", "draft")

_ENTRY_COLS = ("entry_key, status, kind, title, body, sha, revision, created_by, updated_by, "
               "created_at, updated_at, reviewed_at, retired_at")
_HISTORY_COLS = "revision, action, status, kind, title, body, by_name, created_at"

NO_EDITOR = "先在页面上填你的名字（每次改都会记下是谁改的）"
EDITOR_TOO_LONG = f"名字最多 {EDITOR_MAX} 个字"
EDITOR_BAD = "名字里有看不懂的字符，换一个写法"
NOT_READY_MSG = "写作台的知识库表还没建（migrations/029），截图发 owner"
UNAVAILABLE_MSG = "写作台这会儿读不了知识库，过一会儿再试"
NO_PACK = "这个知识包不在了：刷新页面再看"
NO_ENTRY = "这一条不在了（可能刚被删了）：刷新页面再看"
CONFLICT = "这一条刚被{who}改过（现在是第 {rev} 版，你打开的是第 {base} 版）：先把你填的字复制下来，刷新页面再改"
CONFLICT_NEW = "这个编号已经有一条了：刷新页面再看"
BAD_REVISION = "缺版本号：刷新页面再改"
FIX_FIRST = "有 {n} 处要先改好，这次没存"
FIX_BEFORE_REVIEW = "这一条有 {n} 处要先改好才能核过：{first}"
PACK_FULL = f"一个知识包最多 {K.PACK_ENTRIES_MAX} 条，这个包满了：先退役几条不用的，或者另开一个包"
UNCHANGED = "没有改动"
SAVED_LIVE = "存好了，已经给写手用（核对人：{who}）"
SAVED_DRAFT = "存好了，是待核：有人核过以后才给写手用"
SAVED_DRAFT_WAS_LIVE = "存好了，改成了待核：写手这会儿起看不到它，有人核过以后再给"
STATUS_DONE = {"reviewed": "核过了，已经给写手用（核对人：{who}）",
               "retired": "退役了，写手这会儿起看不到它（不删，能恢复）",
               "draft": "改回待核了，写手这会儿起看不到它"}
STATUS_SAME = {"reviewed": "本来就是核过的", "retired": "本来就退役了", "draft": "本来就是待核"}
BAD_STATUS = "不认识的状态"
PACK_SAVED_NEW = "新建好了「{title}」，可以往里加条目了"
PACK_SAVED = "存好了"
FACET_IN_USE = "标签「{facet}」还有 {n} 条在用：先把那几条的这个标签清掉，再删这个标签"
NO_PROJECTS_FOR_CODE = "写作台上没有对上代号 {code} 的项目：先在写作台把项目接上这个代号"
SUBSCRIBED = "{code} 的 {n} 个写作台项目都订上了「{title}」，写手下一次写就用得上"
UNSUBSCRIBED = "{code} 的 {n} 个写作台项目都退订了「{title}」"
SUBSCRIBE_SAME = "没有改动：{code} 的项目本来就{state}"
SUBSCRIBE_NONE = "{code} 的项目一个都没改"
SUBSCRIBE_FULL_TAIL = "；{k} 个项目已经订满 {max} 个包，没订上"
SUBSCRIBE_UNREADABLE_TAIL = "；{k} 个项目的设置读不出来，没改（截图发 owner）"
SUBSCRIBE_BUSY_TAIL = "；{k} 个项目正在存稿或同步，这次没改上：过一会儿再点一次"
SUBSCRIBE_LOCK_BUDGET_SEC = 6      # 一次订 / 退里等锁一共最多这么久(core.params_write_lock): 面板那头 10 秒就不等了
UNKNOWN_ACTION = "不认识的操作"
DRAFTS_NOT_READY_MSG = "写作台的自动起草表还没建（migrations/030），截图发 owner；手动加条目照常能用"
DRAFT_BAD_SCOPE = f"「要覆盖什么」要写 1～{KD.SCOPE_MAX} 个字（一句话说清这个包要覆盖哪些问题），不能有换行或看不见的字符"
DRAFT_BAD_SEEDS = (f"小红书搜索词最多 {KD.SEEDS_MAX} 个，每个最多 {KD.SEED_MAX} 个字，用顿号或逗号分开"
                   "（不填就不搜小红书，只按「要覆盖什么」起草）")
DRAFT_BAD_WANT = f"想要几条：{KD.WANT_MIN}～{KD.WANT_MAX}"
DRAFT_BAD_MATERIAL = "面板交来的小红书摘要读不懂或太大：截图发 owner"
DRAFT_BUSY_PACK = "这个包已经有一单在{state}（{who}下的）：等它跑完再下"
DRAFT_BUSY_ALL = f"现在已经有 {KD.OPEN_MAX} 单在排队或起草：等前面的跑完再下"
DRAFT_QUEUED = ("排上了：三省六部先看小红书上大家在问什么、怎么说（采了 {notes} 条笔记），再上网逐题查出处起草，"
                "一般 10～30 分钟。起草出来的都是待核，在这一页核过才给写手用")
DRAFT_QUEUED_NO_XHS = ("排上了：这次没搜小红书，三省六部按「要覆盖什么」上网逐题查出处起草，一般 10～30 分钟。"
                       "起草出来的都是待核，在这一页核过才给写手用")
_DRAFT_STATE_WORDS = {"pending": "排队", "running": "起草"}

_FIELD_WORDS = {"title": "标题", "kind": "类型", "tags": "标签", "aliases": "别名", "points": "要点", "caution": "注意",
                "sources": "出处", "sayable": "说法", "as_of": "版本", "status": "状态", "reviewed_by": "核对人",
                "pack": "包代号", "facets": "标签维度", "entry": "这一条", "key": "编号"}
_SUB_WORDS = {"name": "的名字", "url": "的链接", "quote": "的原文摘录"}
_CODE_WORDS = {
    "missing": "没填",
    "not_text": "格式不对",
    "not_object": "格式不对",
    "not_list": "格式不对",
    "malformed": "读不懂",
    "control_char": "里面有换行或看不见的字符",
    "suspect": "里面有像是在给 AI 下指令的话，换个说法",
    "not_in_set": "不在可选的几种里",
    "undeclared_facet": "这个包没有这个标签",
    "has_separator": "里面不能有顿号、逗号、分号、等号或竖线（这几个是用来分隔的）",
    "duplicate": "有重复的",
    "not_https": "要是 https:// 开头的完整链接",
    "required_for_yes": "「直接说」的条目至少要写一个出处（官方规定、数字要说得出是哪来的）",
    "bad_format": "要写成 2026、2026-09 或 2026-09-01",
    "required_for_reviewed": "核过的条目要有核对人",
    "bad_key": "不对",
    "bad_id": "只能是小写字母开头的小写字母、数字和下划线",
}
_PROBLEM = re.compile(r"^(?P<path>.*?):(?P<code>[a-z_]+)(?:\((?P<got>\d+)>(?P<cap>\d+)\))?$")
_PATH = re.compile(r"^(?P<field>[a-z_]+)(?:\[(?P<i>\d+)\])?(?:\.(?P<sub>.+))?$")
_LINE_BULLET = re.compile(r"^\s*(?:[-*•·]|\d+[.、)）])\s+")


def _bad(message: str, **extra) -> opsdoc.OpsError:
    return opsdoc.OpsError(400, {"error": "bad_request", "message": message, **extra})


def _conflict(message: str, **extra) -> opsdoc.OpsError:
    return opsdoc.OpsError(409, {"error": "conflict", "message": message, **extra})


# ══════════════════════════════════════════════════════════════════════
# 校验: 名字、问题清单翻成中文、面板交来的表单 → 条目
# ══════════════════════════════════════════════════════════════════════

def clean_editor(raw) -> str:
    """面板上填的名字: NFKC、空白并成一个空格、去头尾; 空的、超长的、有控制字符 / 像指令的都不收(抛 400)。"""
    if not isinstance(raw, str):
        raise _bad(NO_EDITOR)
    name = " ".join(unicodedata.normalize("NFKC", raw).split())
    if not name:
        raise _bad(NO_EDITOR)
    if len(name) > EDITOR_MAX:
        raise _bad(EDITOR_TOO_LONG)
    if _ctx._bad_char(name) or _ctx._suspect(name):
        raise _bad(EDITOR_BAD)
    return name


def problem_words(problems: list[str], key: str = "") -> list[str]:
    """``knowledge.validate_entry`` / ``validate_pack`` 的问题清单 → 一句一句中文(「要点第 3 条太长（181 字，最多 160 字）」)。
    认不出的照原样(只有字段路径和固定的词, 不会有条目原文)。"""
    out = []
    for raw in problems:
        m = _PROBLEM.match(raw)
        if not m:
            out.append(raw)
            continue
        path = m.group("path")
        if key and path.startswith(key + "."):
            path = path[len(key) + 1:]
        elif path.startswith("pack."):
            path = path[len("pack."):]
        elif key and path == key:
            path = "entry"
        pm = _PATH.match(path)
        if not pm or pm.group("field") not in _FIELD_WORDS:
            out.append(raw)
            continue
        field, idx, sub = pm.group("field"), pm.group("i"), pm.group("sub")
        where = _FIELD_WORDS[field]
        if idx is not None:
            where += f"第 {int(idx) + 1} 条"
        if sub and field == "tags":
            where += f"「{sub}」"
        elif sub:
            where += _SUB_WORDS.get(sub, "")
        code, got, cap = m.group("code"), m.group("got"), m.group("cap")
        if code == "too_long":
            what = f"太长（{got} 字，最多 {cap} 字）"
        elif code == "too_many":
            what = f"太多（{got} 条，最多 {cap} 条）"
        else:
            what = _CODE_WORDS.get(code, code)
        out.append(where + what)
    return list(dict.fromkeys(out))


def _line(value):
    return value.strip() if isinstance(value, str) else value


def _list(value) -> list:
    """别名、标签维度: 列表原样(每项去头尾空白、去掉空的); 一串字按顿号 / 逗号 / 分号拆。"""
    if isinstance(value, str):
        value = K._LIST_SEP.split(value)
    if not isinstance(value, list):
        return value
    return [v.strip() if isinstance(v, str) else v for v in value if not (isinstance(v, str) and not v.strip())]


def _lines(value) -> list:
    """要点: 列表原样; 一段字按行拆, 去掉行首的「- 」「1. 」这种和空行。"""
    if isinstance(value, str):
        value = [_LINE_BULLET.sub("", ln) for ln in value.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    if not isinstance(value, list):
        return value
    return [v.strip() if isinstance(v, str) else v for v in value if not (isinstance(v, str) and not v.strip())]


def _sources(value) -> list:
    """出处: ``[{name, url, quote?}]`` 原样(quote 空着就不带这个键); 一段字一行一个, 「名字 | https://…」(链接可以不写)。"""
    if isinstance(value, str):
        out = []
        for ln in value.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            ln = _LINE_BULLET.sub("", ln).strip()
            if not ln:
                continue
            parts = K._SRC_SEP.split(ln, maxsplit=1)
            out.append({"name": parts[0].strip(), "url": parts[1].strip() if len(parts) > 1 else ""})
        return out
    if not isinstance(value, list):
        return value
    return [{"name": _line(s.get("name")), "url": _line(s.get("url") or ""),
             **({"quote": _line(s["quote"])} if s.get("quote") else {})} if isinstance(s, dict) else s
            for s in value]


def _same_source(s) -> str:
    """认是不是同一个出处: 有链接的认链接, 没链接的认名字; 形状不对的回空串(谁也对不上, 留给 validate_entry 说)。"""
    value = (s.get("url") or s.get("name")) if isinstance(s, dict) else ""
    return value if isinstance(value, str) else ""


def _keep_quotes(form_sources, sources: list, old: dict | None) -> list:
    """表单里没提原文摘录的出处(面板那一格是一行一个「名字 | 链接」, 写不下它), 照库里同一个出处的补回来(``_same_source``;
    链接改了就不是那一页的原文了, 不补)。表单里明写了 ``quote``(哪怕是空的)就照表单的。"""
    if old is None or not isinstance(sources, list):
        return sources
    kept = {_same_source(s): s["quote"] for s in K._row_to_entry(old)["sources"]
            if isinstance(s, dict) and s.get("quote")}
    said = [isinstance(s, dict) and "quote" in s for s in form_sources] if isinstance(form_sources, list) else []
    out = []
    for i, s in enumerate(sources):
        quote = kept.get(_same_source(s)) if _same_source(s) else None
        if quote and not (i < len(said) and said[i]):
            s = {**s, "quote": quote}
        out.append(s)
    return out


def entry_from_form(form: dict, key: str) -> dict:
    """面板交来的一条(``title`` ``kind`` ``tags`` ``aliases`` ``points`` ``caution`` ``sources`` ``sayable`` ``as_of``)
    → 条目(没带状态和核对人, 调用方补)。只收拾形状, 对不对交给 ``knowledge.validate_entry``。"""
    tags = form.get("tags")
    if isinstance(tags, dict):
        tags = {k: _line(v) for k, v in tags.items() if not (isinstance(v, str) and not v.strip()) and v is not None}
    elif tags in (None, ""):
        tags = {}
    sayable = form.get("sayable")
    sayable = K.SAYABLE_WORDS.get(sayable, sayable)
    return {"key": key, "title": _line(form.get("title")), "kind": _line(form.get("kind")), "tags": tags,
            "aliases": _list(form.get("aliases")), "points": _lines(form.get("points")),
            "caution": _line(form.get("caution") or ""), "sources": _sources(form.get("sources") or []),
            "sayable": sayable, "as_of": _line(form.get("as_of"))}


def _base_revision(form: dict, *, new_ok: bool) -> int:
    raw = form.get("base_revision")
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0 or (raw == 0 and not new_ok):
        raise _bad(BAD_REVISION)
    return raw


def _new_key() -> str:
    return "e-" + secrets.token_hex(4)


def _new_pack_id() -> str:
    return "p" + secrets.token_hex(4)


# ══════════════════════════════════════════════════════════════════════
# 读
# ══════════════════════════════════════════════════════════════════════

def _pack_heads(sb) -> list[dict]:
    rows = (sb.table(K.PACKS_TABLE).select("pack, title, facets, created_by, updated_by, created_at, updated_at")
            .order("pack").execute()).data or []
    return [{"pack": r.get("pack"), "title": r.get("title") or "", "facets": r.get("facets") or [],
             "created_by": r.get("created_by") or "", "updated_by": r.get("updated_by") or "",
             "created_at": r.get("created_at"), "updated_at": r.get("updated_at")} for r in rows]


def _entry_rows(sb, pack: str, key: str | None = None) -> list[dict]:
    out: list[dict] = []
    off = 0
    while True:
        q = sb.table(K.ENTRIES_TABLE).select(_ENTRY_COLS).eq("pack", pack)
        if key is not None:
            q = q.eq("entry_key", key)
        rows = (q.order("entry_key").range(off, off + K._PAGE - 1).execute()).data or []
        out += rows
        if len(rows) < K._PAGE:
            return out
        off += len(rows)


def _one_row(sb, pack: str, key: str) -> dict | None:
    rows = (sb.table(K.ENTRIES_TABLE).select(_ENTRY_COLS).eq("pack", pack).eq("entry_key", key)
            .limit(1).execute()).data or []
    return rows[0] if rows else None


def panel_entry(row: dict, facets: list) -> dict:
    """面板看的一条: 条目的字段 + 版本号、谁建 / 谁改 / 谁核、几个时刻 + ``problems``(中文; 有的话写手看不到它)。"""
    e = K._row_to_entry(row)
    e["revision"] = int(row.get("revision") or 1)
    for col in ("created_by", "updated_by"):
        e[col] = row.get(col) or ""
    for col in ("created_at", "updated_at", "reviewed_at", "retired_at"):
        e[col] = row.get(col)
    e["problems"] = problem_words(K.validate_entry(e, facets), e["key"] or "")
    body = row.get("body")
    check = check_view(body.get("check") if isinstance(body, dict) else None)
    if check:
        e["check"] = check
    return e


def check_view(raw) -> dict | None:
    """三省六部机器核对记在 ``body.check`` 的(sanshengliubu 的 knowledge_draft/verify.py): 过没过, 改过、没核过去的每一处
    ``{why, what?, saw?, url?}``。模型写的字, 带控制字符或像在下指令的那一句不带; 链接只认 https。没核过、认不出的回 None。"""
    if not isinstance(raw, dict) or not isinstance(raw.get("ok"), bool):
        return None

    def line(value, cap: int) -> str:
        return " ".join(value.split())[:cap] if isinstance(value, str) and KD._clean_line(value, cap) else ""
    notes = []
    for n in raw["notes"][:CHECK_NOTES_MAX] if isinstance(raw.get("notes"), list) else []:
        if not isinstance(n, dict) or not line(n.get("why"), 40):
            continue
        url = str(n.get("url") or "")
        note = {"why": line(n["why"], 40), "what": line(n.get("what"), K.POINT_MAX), "saw": line(n.get("saw"), 80),
                "url": url if url.startswith("https://") and " " not in url and len(url) <= K.SOURCE_URL_MAX else ""}
        notes.append({k: v for k, v in note.items() if v})
    more = raw.get("more")
    return {"ok": raw["ok"], "at": raw.get("at") if isinstance(raw.get("at"), str) else None, "notes": notes,
            "more": more if isinstance(more, int) and not isinstance(more, bool) and more > 0 else 0}


def _tally(rows: list[dict]) -> dict:
    out = {s: 0 for s in K.STATUSES}
    for r in rows:
        if r.get("status") in out:
            out[r["status"]] += 1
    return out


def subscriptions(sb, packs: list[str] | None = None) -> list[dict]:
    """每个写作台代号订了哪几个包: ``[{code, projects, packs: {包代号: 订了的项目个数}}]``。项目是对照表里对上这个代号、没归档的
    (不看近 30 天写没写), 只读一次对照表、一次这些项目行。"""
    by_code = opsdoc.code_project_ids(store.tv_project_map(sb))
    ids = sorted(set().union(*by_code.values())) if by_code else []
    rows = {str(r.get("id")): r for r in store.projects_by_ids(sb, ids)} if ids else {}
    out = []
    for code, pids in by_code.items():
        live = [rows[p] for p in sorted(pids) if p in rows and not core.project_archived(rows[p])]
        counts: dict[str, int] = {}
        for r in live:
            for p in K.project_packs(r):
                if packs is None or p in packs:
                    counts[p] = counts.get(p, 0) + 1
        out.append({"code": code, "projects": len(live), "packs": counts})
    return out


def view(sb, *, pack: str = "", key: str = "") -> dict:
    """``GET /ops/knowledge`` 的回包: ``{on, kinds, limits, packs: [{pack, title, facets, counts, …}], codes}``; 带 ``pack``
    另给 ``pack_detail: {…, entries}``; 再带 ``key`` 时 ``entries`` 只有这一条, 另给 ``history``(最近 HISTORY_SHOWN 版)。
    缺表 503(not_ready)。别的读挂了原样上抛(路由回 503 unavailable)。"""
    try:
        heads = _pack_heads(sb)
        out: dict = {"on": K.knowledge_on(), "kinds": list(K.KINDS),
                     "limits": {"title": K.TITLE_MAX, "aliases": K.ALIASES_MAX, "alias": K.ALIAS_MAX,
                                "points": K.POINTS_MAX, "point": K.POINT_MAX, "caution": K.CAUTION_MAX,
                                "sources": K.SOURCES_MAX, "pack_title": K.PACK_TITLE_MAX, "facets": K.FACETS_MAX,
                                "facet": K.FACET_MAX, "tag": K.TAG_VALUE_MAX, "editor": EDITOR_MAX,
                                "pack_entries": K.PACK_ENTRIES_MAX, "project_packs": K.PROJECT_PACKS_MAX}}
        packs = []
        for h in heads:
            state = K.read_import_state(sb, h["pack"])
            packs.append(dict(h, counts=_tally(list(state.values()))))
        out["packs"] = packs
        out["codes"] = subscriptions(sb, [h["pack"] for h in heads])
        if pack:
            head = next((h for h in packs if h["pack"] == pack), None)
            if head is None:
                raise _bad(NO_PACK)
            rows = _entry_rows(sb, pack, key or None)
            detail = dict(head, entries=[panel_entry(r, head["facets"]) for r in rows])
            if key:
                if not rows:
                    raise _bad(NO_ENTRY)
                hist = (sb.table(K.REVISIONS_TABLE).select(_HISTORY_COLS).eq("pack", pack).eq("entry_key", key)
                        .order("revision", desc=True).limit(HISTORY_SHOWN).execute()).data or []
                detail["history"] = [_history_view(h) for h in hist]
            detail["drafts"], detail["drafts_ready"] = _drafts_of(sb, pack)
            out["pack_detail"] = detail
        return out
    except Exception as exc:
        if K.table_missing(exc):
            raise opsdoc.OpsError(503, {"error": "not_ready", "message": NOT_READY_MSG}) from None
        raise


def _drafts_of(sb, pack: str) -> tuple[list[dict], bool]:
    """这个包最近几单自动起草。030 没跑回 ``([], False)``, 不挡看条目; 别的读错误也只当没有(记一行警告), 不挡看条目。"""
    try:
        return KD.recent_jobs(sb, pack), True
    except Exception as exc:                            # noqa: BLE001
        if KD.table_missing(exc):
            return [], False
        logger.warning("knowledge drafts read failed pack=%s (%s)", pack, type(exc).__name__)
        return [], True


def _history_view(row: dict) -> dict:
    e = K._row_to_entry({**row, "entry_key": ""})
    e.pop("key", None)
    e.pop("revision", None)
    return dict(e, revision=row.get("revision"), action=row.get("action"), by=row.get("by_name") or "",
                at=row.get("created_at"))


# ══════════════════════════════════════════════════════════════════════
# 改
# ══════════════════════════════════════════════════════════════════════

def act(sb, payload) -> dict:
    """``POST /ops/knowledge`` 的 ``{action, …}``。回 ``{ok, message, …}``; 不对 400、撞版本 409、缺表 503(都是 OpsError)。"""
    if not isinstance(payload, dict):
        raise _bad("请求体要是一个 JSON 对象")
    action = payload.get("action")
    if action not in ACTIONS:
        raise _bad(UNKNOWN_ACTION)
    try:
        if action == "save":
            return save_entry(sb, payload)
        if action == "status":
            return set_status(sb, payload)
        if action == "pack":
            return save_pack(sb, payload)
        if action == "draft":
            return request_draft(sb, payload)
        return subscribe(sb, payload)
    except opsdoc.OpsError:
        raise
    except Exception as exc:
        if K.table_missing(exc):
            raise opsdoc.OpsError(503, {"error": "not_ready", "message": NOT_READY_MSG}) from None
        if KD.table_missing(exc):
            raise opsdoc.OpsError(503, {"error": "not_ready", "message": DRAFTS_NOT_READY_MSG}) from None
        if action == "draft" and _unique_violation(exc):
            raise _conflict(DRAFT_BUSY_PACK.format(state="排队或起草", who="别人")) from None
        if _unique_violation(exc):
            raise _conflict(CONFLICT_NEW) from None
        raise


def _unique_violation(exc: Exception) -> bool:
    return K.duplicate_key(exc)


def _head(sb, pack) -> dict:
    if not isinstance(pack, str) or not K.PACK_RE.match(pack):
        raise _bad(NO_PACK)
    head = K.read_pack(sb, pack)
    if head is None:
        raise _bad(NO_PACK)
    return head


def _check_base(row: dict | None, base: int) -> None:
    if row is None:
        raise _conflict(NO_ENTRY)
    rev = int(row.get("revision") or 1)
    if rev != base:
        who = f"「{row.get('updated_by')}」" if row.get("updated_by") else "别人"
        raise _conflict(CONFLICT.format(who=who, rev=rev, base=base), revision=rev)


def _write_row(sb, pack: str, key: str, base: int, values: dict) -> dict:
    """按版本号做条件更新; 前后脚被别人改了(一行都没改到)就 409。回写进去的那一行。"""
    rows = (sb.table(K.ENTRIES_TABLE).update(values).eq("pack", pack).eq("entry_key", key).eq("revision", base)
            .execute()).data or []
    if not rows:
        _check_base(_one_row(sb, pack, key), base)
        raise _conflict(NO_ENTRY)                       # 读回来又是这一版: 当作被删过又建了, 让人刷新
    return rows[0]


def save_entry(sb, form: dict) -> dict:
    """新建(``key`` 空, ``base_revision`` 0)或改(``key`` + 打开时的 ``base_revision``)一条。``publish`` 真 = 存成已核、
    核对人是这次填名字的人; 假 = 存成待核。内容和状态都没变就不写、不升版本。"""
    editor = clean_editor(form.get("editor"))
    head = _head(sb, form.get("pack"))
    pack, facets = head["pack"], head.get("facets") or []
    key = form.get("key") or ""
    new = not key
    if not new and (not isinstance(key, str) or not K.KEY_RE.match(key)):
        raise _bad(NO_ENTRY)
    base = _base_revision(form, new_ok=new)
    if new and base != 0:
        raise _bad(BAD_REVISION)
    fields = form.get("entry") if isinstance(form.get("entry"), dict) else {}
    publish = form.get("publish") is True
    old = None if new else _one_row(sb, pack, key)
    entry = entry_from_form(fields, key or _new_key())
    entry["sources"] = _keep_quotes(fields.get("sources"), entry["sources"], old)
    entry["status"] = "reviewed" if publish else "draft"
    entry["reviewed_by"] = editor if publish else ""
    problems = K.validate_entry(entry, facets)
    if problems:
        words = problem_words(problems, entry["key"])
        raise _bad(FIX_FIRST.format(n=len(words)), problems=words)
    now = K.utc_now()
    sha = K.entry_sha(entry)
    values = {"status": entry["status"], "kind": entry["kind"], "title": entry["title"],
              "body": K._entry_to_body(entry), "sha": sha, "updated_by": editor, "updated_at": now,
              "reviewed_at": now if publish else None, "retired_at": None}
    if new:
        if len(K.read_import_state(sb, pack)) >= K.PACK_ENTRIES_MAX:
            raise _bad(PACK_FULL)
        if _one_row(sb, pack, entry["key"]) is not None:
            raise _conflict(CONFLICT_NEW)
        row = dict(values, pack=pack, entry_key=entry["key"], revision=1, created_by=editor)
        written = (sb.table(K.ENTRIES_TABLE).insert(row).execute()).data or [row]
        written = written[0]
        was = None
    else:
        _check_base(old, base)
        was = old.get("status")
        if old.get("sha") == sha:
            return {"ok": True, "message": UNCHANGED, "entry": panel_entry(old, facets)}
        written = _write_row(sb, pack, key, base, dict(values, revision=base + 1))
    written = {**written, "pack": pack, "entry_key": entry["key"]}
    K.record_revisions(sb, [written], "save", editor)
    K.forget(pack)
    logger.info("knowledge save pack=%s key=%s rev=%s status=%s new=%s", pack, entry["key"], written.get("revision"),
                entry["status"], new)
    if publish:
        message = SAVED_LIVE.format(who=editor)
    else:
        message = SAVED_DRAFT_WAS_LIVE if was == "reviewed" else SAVED_DRAFT
    return {"ok": True, "message": message, "entry": panel_entry(written, facets)}


def set_status(sb, form: dict) -> dict:
    """``{pack, key, base_revision, to, editor}``: 核过(要内容先合格, 核对人记成这次填名字的人)、退役(不删)、改回待核。"""
    editor = clean_editor(form.get("editor"))
    head = _head(sb, form.get("pack"))
    pack, facets = head["pack"], head.get("facets") or []
    key = form.get("key")
    if not isinstance(key, str) or not K.KEY_RE.match(key):
        raise _bad(NO_ENTRY)
    to = form.get("to")
    if to not in STATUS_TO:
        raise _bad(BAD_STATUS)
    base = _base_revision(form, new_ok=False)
    old = _one_row(sb, pack, key)
    _check_base(old, base)
    if old.get("status") == to:
        return {"ok": True, "message": STATUS_SAME[to], "entry": panel_entry(old, facets)}
    entry = K._row_to_entry(old)
    entry["status"] = to
    if to == "reviewed":
        entry["reviewed_by"] = editor
        problems = K.validate_entry(entry, facets)
        if problems:
            words = problem_words(problems, key)
            raise _bad(FIX_BEFORE_REVIEW.format(n=len(words), first=words[0]), problems=words)
    elif to == "draft":
        entry["reviewed_by"] = ""
    now = K.utc_now()
    values = {"status": to, "body": K._entry_to_body(entry), "sha": K.entry_sha(entry), "updated_by": editor,
              "updated_at": now, "revision": base + 1,
              "reviewed_at": now if to == "reviewed" else (old.get("reviewed_at") if to == "retired" else None),
              "retired_at": now if to == "retired" else None}
    written = _write_row(sb, pack, key, base, values)
    written = {**old, **written, "pack": pack, "entry_key": key}
    K.record_revisions(sb, [written], "status", editor)
    K.forget(pack)
    logger.info("knowledge status pack=%s key=%s rev=%d %s->%s", pack, key, base + 1, old.get("status"), to)
    return {"ok": True, "message": STATUS_DONE[to].format(who=editor), "entry": panel_entry(written, facets)}


def save_pack(sb, form: dict) -> dict:
    """``{pack?, title, facets, editor}``: ``pack`` 空 = 新建(代号写作台起), 有 = 改名字和标签维度。删掉的标签维度还有条目在用
    就不收(先把那几条的这个标签清掉)。"""
    editor = clean_editor(form.get("editor"))
    pid = form.get("pack") or ""
    new = not pid
    old = None if new else _head(sb, pid)
    head = {"pack": pid or _new_pack_id(), "title": _line(form.get("title")), "facets": _list(form.get("facets") or [])}
    problems = K.validate_pack(head)
    if problems:
        words = problem_words(problems)
        raise _bad(FIX_FIRST.format(n=len(words)), problems=words)
    now = K.utc_now()
    if new:
        sb.table(K.PACKS_TABLE).insert({**head, "created_by": editor, "updated_by": editor,
                                        "updated_at": now}).execute()
        logger.info("knowledge pack new pack=%s facets=%d", head["pack"], len(head["facets"]))
        return {"ok": True, "message": PACK_SAVED_NEW.format(title=head["title"]), "pack": head["pack"]}
    dropped = [f for f in (old.get("facets") or []) if f not in head["facets"]]
    if dropped:
        rows = K.read_entries(sb, pid, statuses=K.STATUSES)
        for f in dropped:
            n = sum(1 for e in rows if f in (e.get("tags") or {}))
            if n:
                raise _bad(FACET_IN_USE.format(facet=f, n=n))
    sb.table(K.PACKS_TABLE).update({"title": head["title"], "facets": head["facets"], "updated_by": editor,
                                    "updated_at": now}).eq("pack", pid).execute()
    K.forget(pid)
    logger.info("knowledge pack edit pack=%s facets=%d", pid, len(head["facets"]))
    return {"ok": True, "message": PACK_SAVED, "pack": pid}


def _subscription(row: dict, pack: str, on: bool) -> tuple[str, str]:
    """这个项目订上 / 退掉这个包要不要写: ``("changed", 写回去的 default_params)``; 不用写的是 ``same`` / ``full`` /
    ``unreadable``, 第二项是空串。"""
    try:
        params = delivery.parse_params(row.get("default_params"))
    except Exception:                                   # noqa: BLE001 — 读不出来的不碰
        return "unreadable", ""
    packs = K.project_packs(row)
    if on == (pack in packs):
        return "same", ""
    if on and len(packs) >= K.PROJECT_PACKS_MAX:
        return "full", ""
    packs = packs + [pack] if on else [p for p in packs if p != pack]
    return "changed", json.dumps(K.with_packs(params, packs), ensure_ascii=False)


def subscribe(sb, form: dict) -> dict:
    """``{code, pack, on}``: 代号对上的每个写作台项目(没归档的, 不看近 30 天写没写)订上 / 退掉这个包; 改的是
    ``projects.default_params.knowledge_packs``, 别的键原样。设置读不出来的项目不碰、说一句。

    要写的项目先拿 ``core.params_write_lock``、重新读一次那一行再改(同一列别的键写手和负责人也在改); 正在存稿 / 同步、
    等不到锁的那几个这次不改, 在 ``message`` 里说有几个, 别的照改。"""
    code = opsdoc.normalize_code(form.get("code"))
    if code is None:
        raise _bad("代号不对：只有大写字母和数字")
    head = _head(sb, form.get("pack"))
    on = form.get("on") is True
    pids = opsdoc.code_project_ids(store.tv_project_map(sb)).get(code) or set()
    rows = [r for r in store.projects_by_ids(sb, sorted(pids)) if not core.project_archived(r)] if pids else []
    if not rows:
        raise _bad(NO_PROJECTS_FOR_CODE.format(code=code))
    outcomes = []
    deadline = time.monotonic() + SUBSCRIBE_LOCK_BUDGET_SEC
    for row in rows:
        outcome, _ = _subscription(row, head["pack"], on)
        if outcome == "changed":
            pid = str(row.get("id"))
            try:
                with core.params_write_lock(sb, pid, wait_sec=deadline - time.monotonic()):
                    outcome, params_json = _subscription(store.project_row(sb, pid) or row, head["pack"], on)
                    if outcome == "changed":
                        store.set_project_default_params(sb, pid, params_json)
            except core.IngestBusy:
                outcome = "busy"
        outcomes.append(outcome)
    changed, full, unreadable, busy = (outcomes.count(x) for x in ("changed", "full", "unreadable", "busy"))
    logger.info("knowledge subscribe code=%s pack=%s on=%s projects=%d changed=%d full=%d unreadable=%d busy=%d",
                code, head["pack"], on, len(rows), changed, full, unreadable, busy)
    if changed:
        message = (SUBSCRIBED if on else UNSUBSCRIBED).format(code=code, n=changed, title=head["title"])
    elif full or unreadable or busy:
        message = SUBSCRIBE_NONE.format(code=code)
    else:
        message = SUBSCRIBE_SAME.format(code=code, state=f"订了「{head['title']}」" if on else f"没订「{head['title']}」")
    if full:
        message += SUBSCRIBE_FULL_TAIL.format(k=full, max=K.PROJECT_PACKS_MAX)
    if unreadable:
        message += SUBSCRIBE_UNREADABLE_TAIL.format(k=unreadable)
    if busy:
        message += SUBSCRIBE_BUSY_TAIL.format(k=busy)
    return {"ok": True, "message": message, "changed": changed}


def request_draft(sb, form: dict) -> dict:
    """``{pack, scope, seeds?, want?, material?, editor}``: 给这个包下一单自动起草(只存单; 三省六部的 worker 认领去起草)。
    搜索词和摘要由面板采好一起交来(``knowledge_drafts`` 文件头的形状); 写作台只校验、收拾、存。一个包同时一单、全部包最多
    ``KD.OPEN_MAX`` 单在排队或起草(409); 包满了不收(400)。"""
    editor = clean_editor(form.get("editor"))
    head = _head(sb, form.get("pack"))
    pack = head["pack"]
    scope = KD.clean_scope(form.get("scope"))
    if not scope:
        raise _bad(DRAFT_BAD_SCOPE)
    seeds = KD.clean_seeds(form.get("seeds"))
    if seeds is None:
        raise _bad(DRAFT_BAD_SEEDS)
    want = KD.clean_want(form.get("want"))
    if want is None:
        raise _bad(DRAFT_BAD_WANT)
    material = KD.clean_material(form.get("material"))
    if material is None:
        raise _bad(DRAFT_BAD_MATERIAL)
    if len(K.read_import_state(sb, pack)) >= K.PACK_ENTRIES_MAX:
        raise _bad(PACK_FULL)
    open_now = KD.open_jobs(sb)
    mine = next((j for j in open_now if j.get("pack") == pack), None)
    if mine is not None:
        who = f"「{mine.get('requested_by')}」" if mine.get("requested_by") else "别人"
        raise _conflict(DRAFT_BUSY_PACK.format(state=_DRAFT_STATE_WORDS.get(mine.get("status"), "排队"), who=who))
    if len(open_now) >= KD.OPEN_MAX:
        raise _conflict(DRAFT_BUSY_ALL)
    row = KD.create_job(sb, pack=pack, scope=scope, seeds=seeds, want=want, material=material, by=editor)
    notes = len(material.get("notes") or [])
    logger.info("knowledge draft queued pack=%s job=%s seeds=%d notes=%d want=%d", pack, str(row.get("id") or "")[:8],
                len(seeds), notes, want)
    message = DRAFT_QUEUED.format(notes=notes) if notes else DRAFT_QUEUED_NO_XHS
    return {"ok": True, "message": message, "job": KD.job_view(row)}
