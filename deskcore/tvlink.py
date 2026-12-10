"""写作台 ↔ TV 的稿子对照 —— 纯匹配逻辑, 不碰库。

背景(2026-09-17): TV(truth_vault.notes)里 5966 条已发笔记, 带写作台 lineage 的
是 0 条。原设计让运营把 export_drafts 导出的六个 ID 列手抄进飞书, 三周零匹配。
两边在同一个库里、内容都是写作台产的, 所以改成**在库里按内容对**:

  1. 正文前 40 字(去标点)相同, 后面也沾边 → body_exact(F02: 开头之后是另一篇、标题也不同的不认)
  2. 标题(去标点)相同                    → title_exact
  3. 都对不上, 在时间窗内按四字串包含度  → fuzzy(发布稿是从这版改出来的)
  4. 包含度 0.30~0.60, 而且最像的那版比第二像的高出 0.15 以上 → edited(人改得多, 但还是这一篇)
  5. 多个候选分不出                      → ambiguous, 留候选给人看, 不硬猜
  6. 一个都没有                          → unmatched(→ 补录进指纹库)

edited 这一档的依据(2026-10-19 实测, D-120 / W-23): 9-05 以来对不上、被补录的笔记里, 包含度落在
0.30~0.60 的有十几篇, 其中领先第二名 ≥0.15 的(0.53 对 0.09、0.51 对 0.06、0.41 对 0.02、0.32 对
0.17)人一看就是同一篇改出来的; 领先不够的多是同一个故事写了两三版(HATHERINE), 分不出是哪一版发的,
进 ambiguous 等周检; 0.30 以下的是共用产品话术的不同稿子。句子对齐、向量都试过/想过: 同故事多版本
时句子对齐也分不开, 而"领先幅度"能分开。

实测口径(2026-09-17 的库):
  · TV 存的是全文: BJS对上的 143 篇里 115 篇正文逐字相同, 其余只多了话题标签;
  · 发布时间 − 入库时间: 中位数 1~3 天, 九成在 13 天内; BJS有 101 篇是先发
    后补录(负 4~20 天) —— 所以窗口两头都开;
  · TUGE的发布稿平均 305 字, 写作台那版 527 字 —— 发之前改得很狠, 精确对不上,
    要靠包含度。

⚠️ 这里的四字串是**完整集合**, 不是 fingerprint.ngram_hashes 的 bottom-k
sketch —— 两个 sketch 之间的包含度要走 sketch_overlap 估计, 而这里两边全文都
在手上, 直接算就是精确值, 没必要绕。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Iterable

from . import fingerprint as fp

PREFIX_CHARS = 40           # 正文前多少个(去标点后的)字算"开头相同"
MIN_PREFIX = 20             # 正文短于这个数不用开头判 —— 太短的开头到处撞
MIN_TITLE = 4               # 标题短于这个数不用标题判
WINDOW_BEFORE_DAYS = 30     # 发布早于入库多少天内仍算(事后补录的稿子)
WINDOW_AFTER_DAYS = 30      # 入库后多少天内发布仍算
FUZZY_CONTAIN = 0.60        # 发布稿的四字串有六成来自这一版 → 认
FUZZY_MIN_GRAMS = 15        # 与 fp.CONTAIN_MIN_SAMPLE 同口径: 样本太小不判
FUZZY_MARGIN = 0.10         # 最佳与次佳差不到这个数 → ambiguous
EDITED_FLOOR = 0.30         # 包含度到这个数才考虑"改得多的同一篇"
EDITED_MARGIN = 0.15        # 而且要比第二像的那版高出这么多, 否则是同故事多版本, 分不出

_TITLE_RE = re.compile(r"【标题】\s*(.*?)\s*【正文】", re.S)
_BODY_RE = re.compile(r"【正文】\s*(.*)$", re.S)
_TITLE_ONLY_RE = re.compile(r"【标题】\s*(.*)$", re.S)
# 小红书话题: "#秋招" / "#秋招[话题]#" / 连写 "#a#b"。
# ⚠️ 和 validator.topic_tag_matches(数字数、交付稿摘话题、查话题的规则用)两头不一样: 网址里的 #片段、"C#入门" 的 #入门
# 这里也剥(比那边多); 连写的 "#a[话题]#b[话题]#" 这里只剥前一个 —— 中间那个 # 被当成前一个的收尾吃掉, "b[话题]#" 留在
# 文本里、进了改稿差异的内容(比那边少)。这里只是对内容 / 算改稿差异之前去掉标签, 不跟着改: 改了 edit_diff 的输出就变了,
# DIFF_REV 得跟着升。
_TAG_RE = re.compile(r"#[^\s#\[\]]+(?:\[话题\]#?)?")


# 排好版页面的那一句(viewpage.NOTE, 2026-11-12): score_drafts 把它接在 delivery.text 的最后一行, 写手把交付稿整段贴进
# 飞书时它可能跟着最后一篇进了同一格。那一行不是稿子: 留着的话最后一篇的正文末尾多一行字和一个链接, 改稿差异里会多出一句
# 「加了一句」, 链接(拿到就能看那一批稿子)也跟着进了后面每一步。拆标题正文之前整行拿掉(strip_view_note); 存档 / 补录 /
# 记底稿收正文时也先过它(core._no_view_note), 链接不进 versions。这里不 import viewpage(本模块只做匹配), 两边的写法由
# tests/test_view_reply.py 钉在一起。
#   · 认的是含「排好版的页面」、以 ``/v/令牌`` 收尾的一整行。没有模板的项目那一行是模型自己打的, 两头可能多几个字的装饰
#     (「> 」「- 」「**…**」、句号、括号、markdown 链接), 所以行首许 8 个别的字, 令牌后面许 8 个不是令牌的字。
#   · ⚠️ 每一段都有上限, 不许写成不封顶的 ``*`` / ``+``: 这段正则跑在写手传来的整段文字上(comments_for / score_comments 的
#     post_body、tv-sync 读的飞书格子), 不封顶时一行「排好版的页面http://a/v/ahttp://a/v/a…」是平方级的 —— 60KB 三秒半,
#     期间整个进程(持着 GIL)别的请求和 /health 都得等。封了顶是线性的(600KB 最坏约 0.1 秒)。令牌那段的上限不能小于
#     viewpage._TOKEN_MAX_CHARS。
VIEW_NOTE_HEAD = "排好版的页面"
_VIEW_NOTE_RE = re.compile(r"^[^\n]{0,8}排好版的页面[^\n]{0,60}https?://\S{1,300}/v/[A-Za-z0-9_-]{1,160}"
                           r"[^\nA-Za-z0-9_-]{0,8}$\n?", re.M)


def strip_view_note(text: str) -> str:
    """把文字里那一行页面链接(_VIEW_NOTE_RE)整行拿掉; 没有那一行的原样回。线性时间。"""
    if "/v/" not in text or VIEW_NOTE_HEAD not in text:
        return text
    return _VIEW_NOTE_RE.sub("", text)


def parse_raw(raw: str | None) -> tuple[str, str]:
    """TV 的 raw_content(「【标题】… 【正文】…」)→ (标题, 正文)。

    没有标记的整段当正文、标题留空 —— 指纹主要靠正文, 丢正文等于白对。
    交付稿末尾那一行页面链接(strip_view_note)不算稿子, 先拿掉。
    """
    text = strip_view_note((raw or "").replace("\r\n", "\n"))
    mb = _BODY_RE.search(text)
    if mb:
        mt = _TITLE_RE.search(text)
        return (mt.group(1).strip() if mt else ""), mb.group(1).strip()
    mt = _TITLE_ONLY_RE.search(text)
    if mt:
        # 有【标题】没【正文】(实测 TUGE 127 条里 7 条): 标记后第一行是标题,
        # 其余是正文 —— 整段当标题会让正文为空, 对不上也补不了。
        rest = mt.group(1)
        first, _, tail = rest.partition("\n")
        return first.strip(), tail.strip()
    return "", text.strip()


def strip_hashtags(text: str | None) -> str:
    """去掉话题标签。TV 的正文带标签, 写作台的稿子也可能带(10-20: 写手的稿子末尾常有一行 #话题);
    同项目的稿子都以同一串标签结尾, 不剥的话四字串会互相误撞, 补录进指纹库更是会让整个项目互判重复。"""
    out = _TAG_RE.sub("", text or "")
    lines = [ln.rstrip() for ln in out.splitlines()]
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines).strip()


def prefix_key(body: str) -> str:
    n = fp.normalize(body)
    return n[:PREFIX_CHARS] if len(n) >= MIN_PREFIX else ""


def title_key(title: str) -> str:
    n = fp.normalize(title)
    return n if len(n) >= MIN_TITLE else ""


def grams(text: str, n: int = 4) -> set[str]:
    s = fp.normalize(text)
    return {s[i:i + n] for i in range(len(s) - n + 1)}


def _as_dt(v) -> datetime | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day, tzinfo=timezone.utc)
    s = str(v).strip().replace("Z", "+00:00")
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        try:
            d = datetime.fromisoformat(s[:10])
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


@dataclass
class Version:
    version_id: str
    project_id: str
    title: str
    body: str
    created_at: datetime | None
    item_id: str | None = None
    # 这一版所在 batch 的 params.via(2026-11-26): "record_edit" = record_edit 记下的写手手改版转正来的, tv-sync 不给连着它的帖
    # 算改稿差异(core._tv_edit_diffs)。别的(存档的、"snapshot"、读不到)对照一律照旧, 只是带着。
    via: str | None = None

    @classmethod
    def from_row(cls, r: dict) -> "Version":
        return cls(version_id=str(r["version_id"]), project_id=str(r.get("project_id") or ""),
                   title=(r.get("title") or "").strip(), body=(r.get("body") or "").strip(),
                   created_at=_as_dt(r.get("created_at")), item_id=r.get("item_id"), via=r.get("via"))


@dataclass
class Note:
    note_id: str
    title: str
    body: str                # 已剥话题标签
    publish_time: datetime | None
    tier: str | None = None
    tv_version_id: str | None = None   # TV 自己已经带的 lineage(有就不用我们对)

    @classmethod
    def from_row(cls, r: dict) -> "Note":
        title, body = parse_raw(r.get("raw_content"))
        # 老数据 title/body 列可能有值、raw_content 没有标记 —— 列优先
        title = (r.get("title") or "").strip() or title
        body = (r.get("body") or "").strip() or body
        return cls(note_id=str(r["note_id"]), title=title, body=strip_hashtags(body),
                   publish_time=_as_dt(r.get("publish_time")), tier=r.get("tier"),
                   tv_version_id=r.get("source_autowriter_version_id"))


@dataclass
class Match:
    kind: str                       # body_exact / title_exact / fuzzy / edited / ambiguous / unmatched
    version: Version | None = None
    score: float | None = None      # 包含度。unmatched 也带: 时间窗里最像的那一版有多像(帖太短没得比时 None)
    lag_days: int | None = None
    candidates: list[dict] = field(default_factory=list)


# TV 的 publish_time 是飞书的「发布日期」: 北京时间那一天的 0 点, 存成不带时区的时间戳、读进来当 UTC(10-29 查 60 天
# 2542 篇里 2524 篇是 16:00 UTC)。所以两边都换成北京日历日再相减(W-38 复审, 2026-10-29): 按 UTC 日期减, 北京当天写、当天
# 发的稿子算成 −1(发了之后才存的), 改稿差异和「接住」都不认它 —— 10-29 生产库 lag 在 −2..2 的 264 条对照里 26 条是这样。
_CN_TZ = timezone(timedelta(hours=8))


def _cn_day(t: datetime) -> date:
    return t.astimezone(_CN_TZ).date()


def lag_days(note: Note, v: Version) -> int | None:
    """发布那天 − 写作台这一版那天, 都按北京日历日。"""
    if note.publish_time is None or v.created_at is None:
        return None
    return (_cn_day(note.publish_time) - _cn_day(v.created_at)).days


def in_window(lag: int | None) -> bool:
    return lag is None or -WINDOW_BEFORE_DAYS <= lag <= WINDOW_AFTER_DAYS


class VersionIndex:
    """一个 TV 项目对应的全部写作台版本(可能来自多个写作台项目)。"""

    def __init__(self, versions: Iterable[Version]):
        self.versions: list[Version] = list(versions)
        self.by_prefix: dict[str, list[Version]] = {}
        self.by_title: dict[str, list[Version]] = {}
        self._grams: dict[str, set[str]] = {}
        self._keys: dict[str, tuple[str, str]] = {}     # version_id → (开头键, 标题键), 建表时顺手记下(keys_of)
        for v in self.versions:
            pk = prefix_key(v.body)
            if pk:
                self.by_prefix.setdefault(pk, []).append(v)
            tk = title_key(v.title)
            if tk:
                self.by_title.setdefault(tk, []).append(v)
            self._keys[v.version_id] = (pk, tk)

    @classmethod
    def merged(cls, *indexes: "VersionIndex") -> "VersionIndex":
        """几个索引合成一个, 四字串缓存一并带上(不重算)。"""
        out = cls(v for ix in indexes for v in ix.versions)
        for ix in indexes:
            out._grams.update(ix._grams)
        return out

    def keys_of(self, v: Version) -> tuple[str, str]:
        """这一版的 (prefix_key(正文), title_key(标题)): 建索引时算过的, 不再把全文归一化一遍(不在索引里的现算)。"""
        k = self._keys.get(v.version_id)
        return k if k is not None else (prefix_key(v.body), title_key(v.title))

    def grams_of(self, v: Version) -> set[str]:
        g = self._grams.get(v.version_id)
        if g is None:
            g = self._grams[v.version_id] = grams(v.body)
        return g

    def containment(self, note_grams: set[str], v: Version) -> float:
        if not note_grams:
            return 0.0
        return len(note_grams & self.grams_of(v)) / len(note_grams)


def _cand(note: Note, v: Version, score: float | None) -> dict:
    return {"version_id": v.version_id, "project_id": v.project_id, "title": v.title[:40],
            "score": None if score is None else round(score, 3), "lag_days": lag_days(note, v)}


def _pick(note: Note, cands: list[Version], index: VersionIndex) -> tuple[Version | None, float | None, list[dict]]:
    """多个候选里挑一个: 先按包含度, 差距够大就认; 再按时间窗内最近; 否则放弃。"""
    ng = grams(note.body)
    scored = sorted(((index.containment(ng, v), v) for v in cands), key=lambda t: -t[0])
    listed = [_cand(note, v, s) for s, v in scored]
    best_s, best_v = scored[0]
    if len(scored) == 1 or best_s - scored[1][0] >= FUZZY_MARGIN:
        return best_v, best_s, listed
    # 包含度分不出(通常是同一篇的两个近似版本): 时间窗内、离发布最近的那一版
    score_of = {v.version_id: s for s, v in scored}
    tied = [v for s, v in scored if best_s - s < FUZZY_MARGIN]
    inside = [(abs(lag_days(note, v)), v) for v in tied
              if lag_days(note, v) is not None and in_window(lag_days(note, v))]
    if inside:
        inside.sort(key=lambda t: t[0])
        if len(inside) == 1 or inside[0][0] != inside[1][0]:
            chosen = inside[0][1]
            return chosen, score_of[chosen.version_id], listed    # 记它自己的分, 不是最高分
    return None, best_s, listed


# ── 标题一样、正文不像的不认标题(2026-11-02, 外部审计 11-02 F04) ─────────────────────────────────
# 标题档原来一个候选就直接认 title_exact、不看正文(几个候选时 _pick 按时间窗挑, 也没有下限): 同一个标题、正文毫不相干的两篇
# 被连上, 包含度 0.0, lag 0(审计复现)。连上之后一路都认它: TV 血缘回填、发布原文记指纹、改动差异(进每周摘要)、TV 的接住率。
# 10-27 W-34 也清不掉 —— 它只在 TV 正文改过字时才核, 重对又经标题档对回同一版。生产库 124 条 title_exact 里 2 条是这种
# (SPX 0.063、TUGE 0.076, 写作台那版都有完整正文; TUGE那条的改动差异是 2697 → 188 字、"删了 59 句")。
# 所以: 笔记和那一版的正文都够 FUZZY_MIN_GRAMS 个四字串、包含度又不到 EDITED_FLOOR(match_snapshot 精确档和 still_same 用的
# 同一条线)的, 标题档不认它, 走下面的内容对(fuzzy / edited); 内容也对不上就 ambiguous, 把这几版列进候选、标 WEAK_TITLE_KEY ——
# 留给人看(ambiguous_samples / tv-resolve), 不当 unmatched 去补录。只有标题的稿(HATHERINE 那 59 条)、只有标题的笔记(四字串
# 不够)照旧: 正文没得比, 标题就是全部证据。不加新的 match_kind(要改 CHECK 约束和 TV 的 CAUGHT_KINDS)。
# 复审(同日): ambiguous 不进补录、W-40 也不记它的文字 —— 只因为标题一样就挂着, 发出去的文字查重一直看不见、底稿(W-38)也不对。
# 所以 tv_sync 把"只是标题一样"的(weak_title_only)先当 unmatched 对一遍底稿, 底稿认领就转正; 没认领的 ambiguous 只挂
# core.TV_WEAK_TITLE_GRACE_DAYS 天等人看, 满了照常补录。时间窗外的同标题连候选都不算(下面 match_note)。
WEAK_TITLE_KEY = "weak_title"


def _weak_title(note_grams: set[str], version_grams: set[str]) -> bool:
    return (len(note_grams) >= FUZZY_MIN_GRAMS and len(version_grams) >= FUZZY_MIN_GRAMS
            and len(note_grams & version_grams) / len(note_grams) < EDITED_FLOOR)


def title_without_body(note: Note, v: Version) -> bool:
    """标题档连上的这一对, 正文其实不像(见上面那段): 两边正文都够长、包含度不到 EDITED_FLOOR。tv-sync 拿它复核以前按
    标题连上的对照(core.tv_sync)。"""
    return _weak_title(grams(note.body), grams(v.body))


def weak_title_only(m: Match) -> bool:
    """match_note 判 ambiguous 只是因为标题一样: 候选全是 WEAK_TITLE_KEY 的(内容那一路什么都没对上 —— 它分不出时列的候选
    包含度都 ≥ EDITED_FLOOR, 不会标 weak)。tv_sync 拿它把这种帖先当 unmatched 对一遍查重底稿, 再定等人看还是补录(F04 复审)。"""
    return m.kind == "ambiguous" and bool(m.candidates) and all(c.get(WEAK_TITLE_KEY) for c in m.candidates)


# ── 开头一样、后面是另一篇的不认开头(2026-11-04, 外部评审 11-04 F02) ─────────────────────────────────
# 开头档原来只看正文前 PREFIX_CHARS 字: 一个候选就认 body_exact、分数写死 1.0, 不看后面。别的帖借用了一版的开头
# (写作台外写的帖、或者人只留了开头整篇重写), 就被连到那一版上 —— TV 血缘回填、改动差异、W-40 都按它走, W-34 的 still_same
# 又因为开头一样一直认它, 永远纠不回来(评审复现: 全文包含度 0.23 照样 body_exact 1.0)。
# 所以: 开头之后的那段(从第 PREFIX_CHARS 个字起的四字串)两边都够 FUZZY_MIN_GRAMS 个、笔记那段只有不到 PREFIX_TAIL_FLOOR 在那一版
# 里、标题也不一样的, 开头档不认它, 往下走标题 / 内容那几档(同 F04 的 _weak_title)。不拿全文包含度判: 帖短(生产中位 105 字)时
# 光是开头 40 字就够 0.30 以上, 看不出后面换没换。标题一样的照旧认(人留了开头和标题、把后面重写的, 还是那一篇)。分数记真的包含度。
# 生产库 11-04: 372 条 body_exact 里开头之后的包含度不到 0.10 的 1 条(标题也一样, 照旧认), 0.10~0.30 的 1 条(人删得很狠, 0.29)。
PREFIX_TAIL_FLOOR = 0.15


def _tail_grams(text: str, n: int = 4) -> set[str]:
    """正文开头 PREFIX_CHARS 字之后那一段的四字串(去标点之后数)。"""
    s = fp.normalize(text)
    return {s[i:i + n] for i in range(PREFIX_CHARS, len(s) - n + 1)}


def prefix_tail_differs(note: Note, v: Version, version_grams: set[str] | None = None) -> bool:
    """开头一样的这一对, 开头之后其实是另一篇(见上面那段): 标题不一样(或没有能比的标题)、开头之后的四字串两边都够
    FUZZY_MIN_GRAMS 个、笔记那段在这一版全文里的不到 PREFIX_TAIL_FLOOR。"""
    tk = title_key(note.title)
    if tk and tk == title_key(v.title):
        return False
    nt = _tail_grams(note.body)
    if len(nt) < FUZZY_MIN_GRAMS or len(_tail_grams(v.body)) < FUZZY_MIN_GRAMS:
        return False
    vg = grams(v.body) if version_grams is None else version_grams
    return len(nt & vg) / len(nt) < PREFIX_TAIL_FLOOR


def match_note(note: Note, index: VersionIndex) -> Match:
    pk = prefix_key(note.body)
    exact = list(index.by_prefix.get(pk, ())) if pk else []
    # F02: 开头之后是另一篇的不进开头档(见上面那段), 也不让内容那一路再连回去: 帖短的时候光开头就够 EDITED_FLOOR, 不拦的话
    # 换个名目(edited)又连上了 —— 已经认出来它只是借了开头。开头档【不】按时间窗筛(复审 11-04): 开头和后面都对得上的就是
    # 那一篇, 晚发 31 天也是; 筛掉的话内容那一路也看窗口, 它会变成 unmatched 被补录成副本。时间窗只在几版分不出时用(_pick)
    other = {v.version_id for v in exact if prefix_tail_differs(note, v, index.grams_of(v))}
    exact = [v for v in exact if v.version_id not in other]
    kind = "body_exact"
    ng = grams(note.body)
    weak: list[Version] = []
    if not exact:
        tk = title_key(note.title)
        exact = list(index.by_title.get(tk, ())) if tk else []
        kind = "title_exact"
        # F04: 标题一样、正文不像的不进标题档(见上面那段); 剩下的(正文像的、只有标题的稿)照旧
        weak = [v for v in exact if _weak_title(ng, index.grams_of(v))]
        exact = [v for v in exact if not any(v is w for w in weak)]
        # 2026-11-02 外部审计 11-02 F04 复审: 时间窗外的(发布比那一版早 / 晚 30 天以上)连"只有标题一样"的候选都不算 ——
        # 半年后拿一个旧标题写的另一篇, 是 unmatched(→ 补录进指纹库), 不该挂成 ambiguous 等人看(内容那一路本来就只看窗口里的)
        weak = [v for v in weak if in_window(lag_days(note, v))]
    if exact:
        if len(exact) == 1:
            v = exact[0]
            # 分数记真的包含度(F02: 开头档原来写死 1.0, 看不出后面改了多少)
            return Match(kind, v, index.containment(ng, v), lag_days(note, v))
        v, score, listed = _pick(note, exact, index)
        if v is not None:
            return Match(kind, v, score, lag_days(note, v), listed)
        return Match("ambiguous", None, score, None, listed)

    m = _match_by_content(note, ng, index, exclude=other)
    if weak and m.version is None:
        # 内容也对不上(或分不出): 标题一样的那几版列进候选、标 WEAK_TITLE_KEY, 记 ambiguous 等人看
        listed = {c["version_id"]: c for c in (m.candidates if m.kind == "ambiguous" else [])}
        scored = sorted(((index.containment(ng, v), v) for v in weak), key=lambda t: -t[0])
        for s, v in scored:
            listed[v.version_id] = {**_cand(note, v, s), WEAK_TITLE_KEY: True}
        # 分数记窗口里最高的那个(2026-11-12 复审): 内容那一路没对上时 m.score 就是全窗口的最高重合, 只取同标题那几版的
        # 话, 另一篇不同标题的稿子占了它四分之一的字也会被记成 0
        score = max(m.score or 0.0, scored[0][0])
        return Match("ambiguous", None, score, None, list(listed.values()))
    return m


def _match_by_content(note: Note, ng: set[str], index: VersionIndex, *, exclude: set[str] = frozenset()) -> Match:
    """开头 / 标题都没对上(或标题档不认)时按四字串包含度对: fuzzy / edited / ambiguous / unmatched。``exclude``: 已经认出
    只是借了开头的那几版(F02), 不参与。"""
    if len(ng) < FUZZY_MIN_GRAMS:
        return Match("unmatched")                       # 帖太短, 没得比: 分数留空
    inside = [(index.containment(ng, v), v) for v in index.versions if in_window(lag_days(note, v))]
    scored = sorted((t for t in inside if t[1].version_id not in exclude), key=lambda t: -t[0])
    if not scored or scored[0][0] < EDITED_FLOOR:
        # 对不上的也带上最高的包含度(2026-11-11, 审计 F4): tv-sync 把它记进 tv_note_links.score, 分得开「帖是在别处写的」
        # (接近 0)和「拿写作台的稿子改的」。只是借了开头的那几版(exclude, F02)也算 —— 这个数说的是帖的文字有多少出自
        # 写作台, 不是能不能连上, 所以它可以高过 EDITED_FLOOR; 时间窗里一版都没有就是 0.0
        return Match("unmatched", score=max((s for s, _v in inside), default=0.0))
    best_s, best_v = scored[0]
    if best_s < FUZZY_CONTAIN:
        second = scored[1][0] if len(scored) > 1 else 0.0
        listed = [_cand(note, v, s) for s, v in scored[:5] if s >= EDITED_FLOOR - EDITED_MARGIN]
        if best_s - second >= EDITED_MARGIN:
            return Match("edited", best_v, best_s, lag_days(note, best_v), listed)
        return Match("ambiguous", None, best_s, None, listed)
    if len(scored) > 1 and best_s - scored[1][0] < FUZZY_MARGIN:
        listed = [_cand(note, v, s) for s, v in scored[:5] if s >= FUZZY_CONTAIN - FUZZY_MARGIN]
        return Match("ambiguous", None, best_s, None, listed)
    return Match("fuzzy", best_v, best_s, lag_days(note, best_v))


# ── 按 item 并起来再比(2026-11-26, item 存过的另一版也对) ─────────────────────────────────────────────
# 对照索引每个 item 只有一版(store.versions_for_linking 挑的 best, 没有 best 就是 version_num 最大的); 帖的文字要是正好是这个
# item 存过的另一版(对话里中间存过的一轮; 老的多引擎 item 一个引擎一版, 也是兄弟版本), 主索引看不见它, 回流闸量「发布前写作台里
# 的文字」也不算它。这是个结构上的缺口, 不是 11-26 那 255 篇对不上的帖的解释: 那些帖和写作台里任何文字的四字串重合都不到
# 15%(平均 2-5%), 从存过的哪一版发出去的帖和那一版的重合会很高(对上的帖是 84-96%) —— 它们要靠每一轮都先查重、record_edit
# 记下写手手改的那一版才看得见。按现在的数据这一遍几乎对不上什么; 改稿多存几版(replaces_version_id)之后才会多起来。
# 可这些版本不能直接塞进主索引: 同一个 item 的几版几乎一样, 开头 / 标题 / 内容三档都要领先一个差距才认, 兄弟版本永远领先
# 不了 —— 本来对得上 best 的帖会变成 ambiguous(tests/test_tvlink_by_item.py 钉着: 同一段字在两个兄弟版本里一样像, 不并就分不出)。
# 所以另走一遍: 档和线和 match_note 完全一样, 只是每次比差距之前, 同一个 item 的候选先并成一版(item_id 没有的按 version_id,
# 各算各的) —— 比的是「哪一篇稿」, 不是「哪一版」。并的时候留: 帖在稿里最多的那版, 一样多看稿在帖里(同 match_snapshot 的
# back: 多出来的那段帖里没有就分得开), 再一样看标题和帖一样的、开头和帖一样的(同 match_snapshot 的挑法), 再一样看发布之前存的、
# 存得最晚的; 还一样就留排在前面的(tv-sync 合索引时 best 排前面 —— 分不出时留 best, 第二遍就不认, 是保守的那一边)。
# 前两样先比, 打平了才看标题 / 开头, 用建索引时记下的键(VersionIndex.keys_of; 复审 11-26: 每个候选现算开头要把全文归一化
# 一遍, 第二遍慢了二三十倍)。
# ``skip``: 这篇帖不该当来源的那几版, 当它们不在(tv-sync 给的是发布之后才存的另一版: 它当不了来源, 留着只会在并的时候
# 挡住同一个 item 发布之前存的那版, 或者让别的稿分不出)。
# 每个 item 只有一版、skip 为空的索引(只有 best 的那种)上它和 match_note 一模一样(tests/test_tvlink_by_item.py 钉着)。
# match_note / _pick / _match_by_content 和它们的线一个字不动: 只在 tv-sync 主索引对不上时才用它(core._match_with_older)。

def _item_key(v: Version) -> str:
    return f"item:{v.item_id}" if v.item_id else f"version:{v.version_id}"


_NO_TIME = datetime.min.replace(tzinfo=timezone.utc)


def _collapse(note: Note, ng: set[str], cands: list[Version], index: VersionIndex) -> list[Version]:
    """同一个 item 的候选只留一版(上面那段的挑法), 顺序按各 item 头一次出现的位置。每个 item 只有一个候选时原样回。"""
    groups: dict[str, list[Version]] = {}
    for v in cands:
        groups.setdefault(_item_key(v), []).append(v)
    if all(len(g) == 1 for g in groups.values()):
        return list(cands)
    keys: list[str] = []                                # 帖的开头 / 标题: 打平了才算

    def contain(v: Version) -> tuple[float, float]:
        # (帖在稿里, 稿在帖里) —— 同 VersionIndex.containment 和 match_snapshot 的 back, 交集只求一次
        g = index.grams_of(v)
        k = len(ng & g)
        return (k / len(ng) if ng else 0.0), (k / len(g) if g else 0.0)

    def rank(v: Version) -> tuple:
        if not keys:
            keys[:] = [prefix_key(note.body), title_key(note.title)]
        pk, tk = keys
        vpk, vtk = index.keys_of(v)
        lag = lag_days(note, v)
        return (bool(tk and tk == vtk), bool(pk and pk == vpk), lag is None or lag >= 0, v.created_at or _NO_TIME)

    def pick(g: list[Version]) -> Version:
        if len(g) == 1:
            return g[0]
        first = [contain(v) for v in g]
        top = max(first)
        tied = [v for v, f in zip(g, first) if f == top]
        # max 遇到一样的留前面那个
        return tied[0] if len(tied) == 1 else max(tied, key=rank)

    return [pick(g) for g in groups.values()]


class IndexSubset:
    """VersionIndex 里挑出来的几版(只读): ``versions`` 是挑出来的那几版, 四字串用原索引的缓存, 不建开头 / 标题表。
    只给只看 versions / containment / grams_of 的地方用: _match_by_content(match_note_by_item 的内容档)、match_snapshot 的
    ``main``(tv-sync 每篇帖去掉发布之后才存的另一版, core._OlderVersions.rivals)。"""

    def __init__(self, index: VersionIndex, versions: Iterable[Version]):
        self.versions: list[Version] = list(versions)
        self._index = index

    def grams_of(self, v: Version) -> set[str]:
        return self._index.grams_of(v)

    def containment(self, note_grams: set[str], v: Version) -> float:
        return self._index.containment(note_grams, v)


def _item_view(note: Note, ng: set[str], index: VersionIndex, exclude: set[str], skip) -> IndexSubset:
    """给 _match_by_content 的名单: 时间窗里每个 item 一版(_collapse), 外加只是借了开头的那几版(``exclude``, F02 —— 它们不参与
    对, 只让对不上时的分数照旧算上); ``skip`` 里的当不在。"""
    inside = [v for v in index.versions if v.version_id not in exclude and v.version_id not in skip
              and in_window(lag_days(note, v))]
    keep = {v.version_id for v in _collapse(note, ng, inside, index)} | set(exclude)
    return IndexSubset(index, (v for v in index.versions if v.version_id in keep))


def match_note_by_item(note: Note, index: VersionIndex, *, skip=frozenset()) -> Match:
    """同 match_note 的档和线, 只是同一个 item 的候选先并成一版再比差距; ``skip``(version_id)里的当不在(见上面那段)。
    逐行对着 match_note 写, 改那边要一起改。"""
    pk = prefix_key(note.body)
    exact = [v for v in index.by_prefix.get(pk, ()) if v.version_id not in skip] if pk else []
    other = {v.version_id for v in exact if prefix_tail_differs(note, v, index.grams_of(v))}
    exact = [v for v in exact if v.version_id not in other]
    kind = "body_exact"
    ng = grams(note.body)
    weak: list[Version] = []
    if not exact:
        tk = title_key(note.title)
        exact = [v for v in index.by_title.get(tk, ()) if v.version_id not in skip] if tk else []
        kind = "title_exact"
        weak = [v for v in exact if _weak_title(ng, index.grams_of(v))]
        exact = [v for v in exact if not any(v is w for w in weak)]
        weak = [v for v in weak if in_window(lag_days(note, v))]
    exact = _collapse(note, ng, exact, index)
    weak = _collapse(note, ng, weak, index)
    if exact:
        if len(exact) == 1:
            v = exact[0]
            return Match(kind, v, index.containment(ng, v), lag_days(note, v))
        v, score, listed = _pick(note, exact, index)
        if v is not None:
            return Match(kind, v, score, lag_days(note, v), listed)
        return Match("ambiguous", None, score, None, listed)

    m = _match_by_content(note, ng, _item_view(note, ng, index, other, skip), exclude=other)
    if weak and m.version is None:
        listed = {c["version_id"]: c for c in (m.candidates if m.kind == "ambiguous" else [])}
        scored = sorted(((index.containment(ng, v), v) for v in weak), key=lambda t: -t[0])
        for s, v in scored:
            listed[v.version_id] = {**_cand(note, v, s), WEAK_TITLE_KEY: True}
        score = max(m.score or 0.0, scored[0][0])
        return Match("ambiguous", None, score, None, list(listed.values()))
    return m


def prior_overlap(note: Note, index: VersionIndex, snaps: Iterable[Version] = (),
                  snap_index: VersionIndex | None = None) -> float | None:
    """帖的四字串有多少出自【发布那天及之前】就在写作台里的文字(2026-11-12, 回流闸 v1 定来源用, 见 postgate.origin_of)。

    和对不上时记的 score(_match_by_content)两处不同: 那个数把时间窗里发布之后才存的版本也算上 —— 发了之后把帖抄回
    写作台存一版, 它就接近 1, 读起来像「拿写作台的稿改的」; 这里只算发布那天 − 那一版那天在 0..WINDOW_AFTER_DAYS 天的
    (北京日历日, 同 lag_days: 同一天写、同一天发的算在内, 这就是匹配器对两边时钟的全部宽限)。存过档的版本(``index``)
    和只查过重的底稿(``snaps``, 四字串缓存在 ``snap_index``)都算; 没有时间的版本不算(说不清它在不在发布之前)。
    帖没有发布时间、或者太短没得比(四字串不到 FUZZY_MIN_GRAMS)回 None; 一版都没有是 0.0。只是读数, 不参与对照。"""
    if note.publish_time is None:
        return None
    ng = grams(note.body)
    if len(ng) < FUZZY_MIN_GRAMS:
        return None
    best = 0.0
    snaps = list(snaps)
    for ix, versions in ((index, index.versions), (snap_index or VersionIndex(snaps), snaps)):
        for v in versions:
            lag = lag_days(note, v)
            if lag is not None and 0 <= lag <= WINDOW_AFTER_DAYS:
                best = max(best, ix.containment(ng, v))
    return best


def match_all(notes: Iterable[Note], index: VersionIndex) -> dict[str, Match]:
    return {n.note_id: match_note(n, index) for n in notes}


# ── 查重时记下的底稿(2026-10-29, W-38) ─────────────────────────────────────────────────────────
# 写手没有「存档」这一步(D-120): 模型没调 score_drafts 的稿子, 写作台只在 check_drafts 那一刻见过它(draft_snapshots)。
# 2026-11-26 起底稿还有查重出错时记下的(gate_error)和 record_edit 记下的写手手改版(writer_edit), 这里一视同仁 —— 转不转正、
# 算不算写作台见过的字由 core._snapshot_groups 按 status 定好了才交过来。
# 对不上写作台版本的帖, tv-sync 再拿这些底稿对一次, 对上了就把底稿转成真的版本(建 item / version、写指纹、销牌)——
# 那是实打实写进库的, 所以比 match_note 严:
#   · 帖要有发布日期, 底稿要早于帖: 发布那天 − 第一次查重那天(北京日历日)在 0..WINDOW_AFTER_DAYS 天; 晚于发布的不认
#     (DIFF_REV 2 / 判据 C 的"接住"同一个口径, 认了也算不了改稿差异);
#   · 开头 / 标题和帖一样的底稿是一档(精确档, 同 match_note 先看精确档), 只要包含度到 EDITED_FLOOR(match_note 的精确档
#     不看包含度); 比它更像的底稿得是它的前后几稿, 否则 ambiguous; 只跟同样精确的比远近 —— 只是共用产品话术的别的稿子
#     不让它变成分不出。开头 / 标题都不一样的那一档(fuzzy / edited)要到 SNAPSHOT_EDITED_FLOOR —— W-34 判"整篇换了"的线是
#     0.30, 擦着线转正的对照, 运营在飞书里再改几句就会被挪走、补录成副本(开头 / 标题一样的, W-34 重对也照样对回这一版);
#   · 分不出时, 只在打平的几份是同一篇的前后几稿(互相重合 SNAPSHOT_SAME_DRAFT 以上)才挑一份: 挑和这篇帖两头都最像的
#     (帖在稿里 + 稿在帖里), 一样像取标题 / 开头和帖一样的, 再一样取最晚查的; 打平的里面有别的稿子 → ambiguous, 不硬猜;
#   · 存过档的版本也算对手(``main``): 主索引说对不上, 可时间窗里有存档版本离最像的底稿不到一个差距(同一个故事写了两版,
#     一版存了档、一版只查了重) → ambiguous。主索引自己遇到这种也是 ambiguous。精确档只拿同样精确的存档版本当对手 —— 在
#     tv-sync 里碰不到(主索引的精确档有它就不会走到这里), 留着防别的调用方。
SNAPSHOT_SAME_DRAFT = 0.60
SNAPSHOT_EDITED_FLOOR = 0.45


def snapshot_lag(note: Note, v: Version) -> int | None:
    """发布那天 − 第一次查重那天(北京日历日)。帖没有发布日期的不认(回 None): TV 读到它的时刻可能比发布晚很久
    (新接的表), 拿它当上限会把发出去之后才写的稿认成来源。"""
    return lag_days(note, v)


def _same_draft(a: Version, b: Version, index: VersionIndex, other: VersionIndex | None = None) -> bool:
    ga, gb = index.grams_of(a), (other or index).grams_of(b)
    small = min(len(ga), len(gb))
    return small > 0 and len(ga & gb) / small >= SNAPSHOT_SAME_DRAFT


def match_snapshot(note: Note, snaps: list[Version], index: VersionIndex,
                   main: VersionIndex | None = None, *, max_lag: int | None = WINDOW_AFTER_DAYS) -> Match:
    """这篇帖是不是从哪份底稿发出去的。``snaps`` 每份一个 Version(created_at = 第一次查重的时刻), ``index`` 是它们自己的
    VersionIndex(只用来缓存四字串); ``main`` 是存过档的版本的索引(对手, 见上)。回 body_exact / title_exact / fuzzy /
    edited(带那份底稿)、ambiguous(候选里是底稿的 id)或 unmatched。``max_lag=None``: 不卡发布晚了多少天(给还没有发布日期的
    帖试对内容用 —— 拿今天当发布日期, 等得久了会被 30 天的窗口挡掉, 而它该等到底稿过期为止, codex on aw#132)。

    开头 / 标题和帖一样的底稿是一档(同 match_note 的精确档, codex / 复审 on aw#132): 只要 EDITED_FLOOR, 只跟同样开头 /
    标题一样的比 —— 包含度最高的那份不一样、而一样的那份分数低一点(同一篇改过标题 / 开头的前后几稿), 照样认一样的那份;
    只是共用产品话术的别的稿子(包含度差一截)不让它变成分不出。"""
    ng = grams(note.body)
    if len(ng) < FUZZY_MIN_GRAMS:
        return Match("unmatched")
    eligible = [v for v in snaps if (lag := snapshot_lag(note, v)) is not None and 0 <= lag
                and (max_lag is None or lag <= max_lag)]
    pk, tk = prefix_key(note.body), title_key(note.title)

    def exact(v: Version) -> bool:
        return bool(pk and pk == prefix_key(v.body) or tk and tk == title_key(v.title))

    # 分数打平的, 精确的排前面(复审 on aw#132): 不然走不走精确档要看哪份先查的重
    scored = sorted(((index.containment(ng, v), v) for v in eligible), key=lambda t: (-t[0], not exact(t[1])))
    if not scored or scored[0][0] < EDITED_FLOOR:
        # 对不上的也带上最高的包含度(同 _match_by_content): 只查过重、没存档的稿子也是写作台的稿子
        return Match("unmatched", score=scored[0][0] if scored else 0.0)

    def back(v: Version) -> float:                      # 稿在帖里: 一稿比另一稿多出来的那段, 帖里没有就分得开
        g = index.grams_of(v)
        return len(g & ng) / len(g) if g else 0.0

    listed = [_cand(note, v, s) for s, v in scored[:5] if s >= EDITED_FLOOR - EDITED_MARGIN]
    ex = [(s, v) for s, v in scored if s >= EDITED_FLOOR and exact(v)]
    best_s, best_v = scored[0]
    if ex:
        # 精确档(复审 on aw#132: 有就走, 不看分数更高的那份到没到 SNAPSHOT_EDITED_FLOOR)。分数比它高的(都不精确)得是它的
        # 前后几稿, 否则分不出;
        # 同样精确、分数相近的得是同一篇的前后几稿, 否则分不出。存过档的版本只有同样精确的才当对手 —— 只是内容像的
        # 存档版本比不过开头 / 标题一样的底稿(主索引的精确档也不拿它们比)。
        e_s, e_v = ex[0]
        above = [(s, v) for s, v in scored if s > e_s]
        margin = FUZZY_MARGIN if e_s >= FUZZY_CONTAIN else EDITED_MARGIN
        close = [(s, v) for s, v in ex[1:] if e_s - s < margin]
        rivals = [] if main is None else [
            (s, v) for s, v in ((main.containment(ng, v), v) for v in main.versions
                                if in_window(lag_days(note, v)) and exact(v)) if e_s - s < margin]
        if any(not _same_draft(e_v, v, index) for _, v in above + close) or rivals:
            return Match("ambiguous", None, best_s, None, (listed + [_cand(note, v, s) for s, v in rivals])[:5])
        group = [(e_s, e_v)] + close
    else:
        if best_s < FUZZY_CONTAIN and best_s < SNAPSHOT_EDITED_FLOOR:
            return Match("unmatched", score=best_s)
        margin = FUZZY_MARGIN if best_s >= FUZZY_CONTAIN else EDITED_MARGIN
        close = [(s, v) for s, v in scored[1:] if best_s - s < margin]
        rivals = []
        if main is not None:
            rivals = sorted(((main.containment(ng, v), v) for v in main.versions if in_window(lag_days(note, v))),
                            key=lambda t: -t[0])
            rivals = [(s, v) for s, v in rivals[:5] if best_s - s < margin]
        if any(not _same_draft(best_v, v, index) for _, v in close) or rivals:
            return Match("ambiguous", None, best_s, None,
                         (listed + [_cand(note, v, s) for s, v in rivals])[:5])
        group = [(best_s, best_v)] + [(s, v) for s, v in close if s >= SNAPSHOT_EDITED_FLOOR]
    # 帖在稿里 + 稿在帖里最像的那一稿; 一样像的(正文一样、只改了标题的前后几稿)取标题 / 开头和帖一样的, 再一样取最晚查的
    score, chosen = max(group, key=lambda t: (t[0] + back(t[1]), bool(tk and tk == title_key(t[1].title)),
                                              bool(pk and pk == prefix_key(t[1].body)), t[1].created_at))
    kind = ("body_exact" if pk and pk == prefix_key(chosen.body) else
            "title_exact" if tk and tk == title_key(chosen.title) else
            "fuzzy" if score >= FUZZY_CONTAIN else "edited")
    return Match(kind, chosen, score, lag_days(note, chosen), listed if len(group) > 1 or close else [])


# ── 对上之后 TV 那边的正文还是不是那一篇(2026-10-27, W-34) ───────────────────────────────────
# 运营在飞书里把一条笔记整篇换成另一篇(note_id 不变), 对照、写回 TV 的血缘和改动差异就一直挂在原来那版上。D-129 那 14 条
# 和原版的重叠 ≤ 0.06; 10-27 生产库 501 条读得到的对照里, 没换过的最低 0.481(那条 edited), 中间 0.078~0.481 一条都没有 ——
# EDITED_FLOOR(0.30) 两边都有很宽的余量。指纹只用来判"改没改过字", 不参与匹配。

TITLE_SAME_FLOOR = 0.5      # 写作台那版只有标题时: 标题的四字串过半还在, 就算还是那一篇(改了一两个字)


def _h8(s: str) -> str:
    return hashlib.sha1(fp.normalize(s).encode("utf-8")).hexdigest()[:8]


def text_fp(note: Note) -> str:
    """TV 这一篇现在的指纹, 16 位: 前 8 位是标题、后 8 位是剥了话题的正文(各自 fp.normalize —— 去标点、空白 —— 后的
    sha1 前 8 位)。只改标点、空格、话题标签的不算改过 —— 运营常这样修, 不该让每条对照每晚重核一遍。标题和正文分开记,
    是为了认出"只改了标题"(``body_unchanged``): 那不是换了一篇(review on aw#128)。"""
    return _h8(note.title) + _h8(note.body)


def body_unchanged(old_fp: str | None, new_fp: str) -> bool:
    """两个 text_fp 的正文那一半一样(只改了标题)。旧格式 / 没有旧指纹的不算。"""
    return bool(old_fp) and len(old_fp) == len(new_fp) == 16 and old_fp[8:] == new_fp[8:]


def overlap(note: Note, v: Version) -> float:
    """笔记现在的四字串有多少在这一版里(与 match_note 的包含度同一口径)。"""
    ng = grams(note.body)
    return len(ng & grams(v.body)) / len(ng) if ng else 0.0


# ── 仿写的稿子有没有照抄参考原文(2026-11-26, check_drafts 的 reference_text, docs/deskcore.md §3.39) ─────────────
# 和上面 overlap 同一个方向、同一把尺子: 稿子的四字串有多少比例出现在参考原文里。两边都先剥话题标签(同题的稿子常带同一串
# 标签, 不剥会互相抬高)。纯函数, 不碰库, 不调 embedding: 参考原文是别人的字, 不往任何外部服务送。

def reference_grams(text: str | None) -> set[str]:
    """一段参考原文的四字串(剥了话题标签)。"""
    return grams(strip_hashtags(text))


def reference_overlap(body: str | None, ref_gram_sets: list[set[str]]) -> tuple[float | None, int | None]:
    """(稿子正文的四字串有多少比例出现在这几段参考原文的并集里, 和它交集最大的是第几段 —— 从 0 数, 一样大取前面那段)。

    用并集: 从两段参考稿各抄一半拼起来的, 单看哪一段都不到线。正文太短(四字串不到 FUZZY_MIN_GRAMS, 同查重的
    CONTAIN_MIN_SAMPLE)或者没有参考原文时回 (None, None): 样本太小, 比例没有意义, 不判。"""
    ng = grams(strip_hashtags(body))
    if len(ng) < FUZZY_MIN_GRAMS or not ref_gram_sets:
        return None, None
    union = set().union(*ref_gram_sets)
    best = max(range(len(ref_gram_sets)), key=lambda k: (len(ng & ref_gram_sets[k]), -k))
    return len(ng & union) / len(ng), best


def still_same(note: Note, v: Version) -> bool:
    """改过字之后, 这条笔记还是当初对上 v 的那一篇吗? 只拦整篇换掉的, 改几句、删一段的都算还是。

    · 开头 40 字(去标点)和 v 一样 → 是; 但开头之后是另一篇的(prefix_tail_differs, F02)不是;
    · v 有正文(四字串够 FUZZY_MIN_GRAMS): 笔记的四字串至少 EDITED_FLOOR 在 v 里 → 是;
    · v 只有标题(HATHERINE 59 条 title_exact 连的是没正文的稿): 标题(去标点)一样, 或标题的四字串至少 TITLE_SAME_FLOOR
      在 v 的标题里(改了一两个字) → 是。
    笔记没正文的不判(调用方先挡掉): 飞书一时读空, 不能当成换了一篇。"""
    pk = prefix_key(note.body)
    if pk and pk == prefix_key(v.body):
        # F02: 开头一样不够 —— 运营留着开头把后面整篇换掉的, 原来在这里就认了, W-34 永远看不出来
        return not prefix_tail_differs(note, v)
    vg = grams(v.body)
    if len(vg) >= FUZZY_MIN_GRAMS:
        ng = grams(note.body)
        return bool(ng) and len(ng & vg) / len(ng) >= EDITED_FLOOR
    tk = title_key(note.title)
    if not tk:
        return False
    if tk == title_key(v.title):
        return True
    nt = grams(note.title)
    return bool(nt) and len(nt & grams(v.title)) / len(nt) >= TITLE_SAME_FLOOR


# ── 人在发布前改了什么(2026-10-19, D-120 / W-23) ─────────────────────────────────────────────
# 每一对对上的(写作台那版 → 发出去的笔记)算一条差异: 标题改没改、删了哪些句子、加了哪些句子、长度、品牌名
# 提了几次。纯计算, 不碰库; 存库和按项目汇总在 core。哪怕只改了几个字也记 —— 汇总时才看出规律。
_SENT_SPLIT = re.compile(r"[。！？!?；;\n…~～]+")
SENT_MIN_CHARS = 6          # 归一化后短于这个的不算一句(表情、"哈哈哈")
SENT_ALIGN = 0.5            # 一句的四字串有一半以上在另一边出现, 就算"这句还在"
DIFF_KEEP_SENTENCES = 8
DIFF_SENTENCE_CHARS = 80
# 差异的口径版本: 改了 edit_diff 的算法就 +1。tv-sync 把旧口径的行按新口径重算, 摘要只读当前口径的。
# 1 (10-20): 写作台那版也剥话题标签。TV 那版读进来就剥了(Note.from_row), 写手的稿子却以一行 #话题 结尾 ——
#   首晚 440 条差异里 125 条"改过"只差这一行, 品牌次数也跟着少一次, 摘要会把"发布时删了品牌"教给写手。
# 2 (10-20): 写作台那版晚于发布的(lag_days < 0, 发了之后才抄回写作台)不再算差异(core._diffable)。它们的旧行
#   留在旧口径上, 不重算、摘要也不读 —— 不删库, 删数由人在 SQL 编辑器里做。
DIFF_REV = 2


def sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT_SPLIT.split(text or "")
            if len(fp.normalize(s)) >= SENT_MIN_CHARS]


def _kept(sentence: str, other_grams: set[str]) -> bool:
    g = grams(sentence)
    return bool(g) and len(g & other_grams) / len(g) >= SENT_ALIGN


def _edited_pairs(draft_sents: list[str], published_sents: list[str], removed: list[str]) -> list[list[str]]:
    """还在、但里面改了字的句子: 稿子里每一句没被删的, 找发出去那边四字串重合最多的一句, 归一化后不一样就记
    ``[原句, 改后]``。长句里改几个字两边都还过半, 进不了删 / 加 —— 这些小改正是要看的(codex review on aw#107)。"""
    gone = set(removed)
    exact = {fp.normalize(p) for p in published_sents}
    pg = [(p, grams(p)) for p in published_sents]
    out, seen = [], set()
    for s in draft_sents:
        ns = fp.normalize(s)
        if s in gone or ns in exact or not pg:
            continue
        g = grams(s)
        best, overlap = max(((p, len(g & q)) for p, q in pg), key=lambda t: t[1])
        if overlap and (s, best) not in seen:
            seen.add((s, best))
            out.append([s, best])
    return out


def edit_diff(draft_title: str, draft_body: str, published_title: str, published_body: str,
              *, brand: str = "") -> dict:
    """写作台那版 → 发出去的那版: 改了什么。

    句子按标点切; 一句在另一边能找到一半以上的四字串就算"还在", 否则算删掉 / 新加的; 还在但字不一样的记成
    改写对(原句 → 改后)。只回前几句(每句截断), 计数是全量的。``brand`` 给了就数两边各提了几次(不分大小写)。
    ``changed`` 看的是归一化后的整篇: 只调了句子顺序、或者改动零碎到对不上哪一句, 也算改过。
    话题标签两边都先剥掉(``strip_hashtags``, 见 DIFF_REV 的说明), 品牌只数正文里提的。"""
    draft_body, published_body = strip_hashtags(draft_body), strip_hashtags(published_body)
    dg, pg = grams(draft_body), grams(published_body)
    dsents, psents = sentences(draft_body), sentences(published_body)
    removed = [s for s in dsents if not _kept(s, pg)]
    added = [s for s in psents if not _kept(s, dg)]
    edited = _edited_pairs(dsents, psents, removed)
    out = {
        "title_changed": fp.normalize(draft_title) != fp.normalize(published_title),
        "draft_title": (draft_title or "")[:120], "published_title": (published_title or "")[:120],
        "draft_chars": len(fp.normalize(draft_body)), "published_chars": len(fp.normalize(published_body)),
        "removed_count": len(removed), "added_count": len(added), "edited_count": len(edited),
        "removed_sentences": [s[:DIFF_SENTENCE_CHARS] for s in removed[:DIFF_KEEP_SENTENCES]],
        "added_sentences": [s[:DIFF_SENTENCE_CHARS] for s in added[:DIFF_KEEP_SENTENCES]],
        "edited_sentences": [[a[:DIFF_SENTENCE_CHARS], b[:DIFF_SENTENCE_CHARS]]
                             for a, b in edited[:DIFF_KEEP_SENTENCES]],
    }
    b = (brand or "").strip().lower()
    out["brand_draft"] = (draft_body or "").lower().count(b) if b else None
    out["brand_published"] = (published_body or "").lower().count(b) if b else None
    out["changed"] = bool(out["title_changed"] or removed or added or edited
                          or fp.normalize(draft_body) != fp.normalize(published_body))
    return out


# ── 发布链接 → 查得到的键(2026-10-19, comments_for 按链接找帖子) ─────────────────────────────
# TV 的 publish_url 是运营从飞书带过来的, 长短两种都有(10-19 实查 6168 条: 长链接 2302, xhslink 短链 3464, 其余
# 抖音 / t.cn)。写手贴过来的可能是另一种, 所以两边都折成"平台 + 那一段 id"再比, 不比整串 URL(查询参数每次分享都不同)。
# 短链和长链之间互相认不出(要跟一次跳转, 写作台不往外发请求), 那种情况 comments_for 会让写手把正文贴过来。
_LINK_PATTERNS = (
    # re.I: 主机名不分大小写(WWW.XIAOHONGSHU.COM 也认, codex review on aw#107)。取出来的 id 原样保留 ——
    # 字符类本来就两种大小写都收, re.I 不改捕获到的文字, 短链 id 的大小写照旧区分。
    ("xhs", re.compile(r"xiaohongshu\.com/(?:explore|discovery/item)/([0-9a-fA-F]{24})", re.I)),
    ("xhslink", re.compile(r"xhslink\.(?:com|cn)/(?:[a-zA-Z]/)?([A-Za-z0-9_-]{4,32})", re.I)),
    ("dy", re.compile(r"v\.douyin\.com/([A-Za-z0-9_-]{4,32})", re.I)),
    ("dyv", re.compile(r"douyin\.com/(?:video|note)/([0-9]{8,32})", re.I)),
    ("tcn", re.compile(r"t\.cn/([A-Za-z0-9]{4,32})", re.I)),
)


def link_key(url: str | None) -> tuple[str, str] | None:
    """发布链接 → ``("平台:id", id)``; 认不出的回 None。

    第二个值是拿去库里 ``ilike`` 粗筛的那一段: 只含字母数字和 ``_`` ``-``(上面的正则保证; 抖音短链里有这两个),
    不会把 PostgREST 的过滤语法(逗号、括号、百分号)带进查询。粗筛之后必须再用本函数比一次键 —— ilike 不分大小写
    (而且 ``_`` 在 like 里是通配), 短链的 id 分大小写。
    小红书的 24 位 id 是十六进制, 统一成小写。
    """
    text = (url or "").strip()
    if not text:
        return None
    for kind, rx in _LINK_PATTERNS:
        m = rx.search(text)
        if m:
            token = m.group(1).lower() if kind == "xhs" else m.group(1)
            return f"{kind}:{token}", token
    return None


# ── AU-F02b(2026-12): TV 里「改指」过的笔记(TV D-173 第 1 条) ─────────────────────────────────────────────
# 运营在飞书里把一行的发布链接和账号一起换成另一篇帖(note_id 不变)。改指之前配上的对照是按旧帖的文字配的, tv-sync 平时不会重对:
# 补录的(ingested)是终态, 字没变的按内容的对照也不再看。core.tv_sync 的 recheck_repointed 拿这里算出的时刻挑出「对照最后一次
# 写在改指之前」的那几条, 按现在的正文重对一次。
REPOINT_WS = " \t\r\n"       # 同 TV 那边 SQL 的 btrim(x, E' \t\r\n'): 只差这几种首尾空白的不算改指


def _url_side(v) -> str:
    return "" if v is None else str(v).strip(REPOINT_WS)


def repoint_times(rows: Iterable[dict] | None) -> dict[str, datetime]:
    """truth_vault.audit_log 里 notes 的 UPDATE 行 → 每篇最后一次「改指」的时刻(UTC)。

    D-173 第 1 条: 同一次 UPDATE 同时改了 publish_url 和 account_id; 链接去掉首尾空白之后前后都不空、不一样。只差空白的、
    只换链接没换账号的、前后有一边是空的都不算。``rows`` 是 store.tv_repoint_rows 读回来的形状: 每行 ``row_id``、
    ``occurred_at``(不带时区, 库的 TimeZone 是 UTC, 按 UTC 读)、``url`` = publish_url 的 [旧, 新]、``acct`` = account_id
    的 [旧, 新](只看在不在, 不看值)。认不出的行跳过。"""
    out: dict[str, datetime] = {}
    for r in rows or ():
        url, acct, nid = r.get("url"), r.get("acct"), r.get("row_id")
        if not nid or acct is None or not isinstance(url, (list, tuple)) or len(url) != 2:
            continue
        old, new = _url_side(url[0]), _url_side(url[1])
        if not old or not new or old == new:
            continue
        t = _as_dt(r.get("occurred_at"))
        if t is None:
            continue
        nid = str(nid)
        if nid not in out or t > out[nid]:
            out[nid] = t
    return out
