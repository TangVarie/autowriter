"""deskcore/context.py — 项目背景卡(``ctx_card_v1``)的校验和渲染。**纯函数**: 不连库、不联网、不调模型。

背景卡是团队贴进来的资料(brief / 产品资料 / 策略方向)整理出来的这个项目自己的底: 背景、能说的事实、红线、内容方向、
调性、人群和品类(owner 12-01: 写作台起一个起步的作用, 简化的三省六部产出的是背景、信息、内容、调性的 context, 不是提示词)。
整理在三省六部的 worker 上跑(另一个仓); 写作台一次模型都不调(core 里「故意没有 resolve_model」那段)。结果一版一行存在
``autowriter.project_context``(migrations/024)。这个模块只回答四件事:

  · ``validate(card)``       这张卡能不能用。回问题清单, 空的才算合格。问题清单里只有字段路径和固定的词, 没有卡上的字。
  · ``render(card, level)``  放进简报 stable 层的那段话。``full`` ≤ 1200 字; ``compact`` ≤ 500 字(项目规则 ≥ 10 条时用,
                             见 ``level_for``); ``show`` ≤ 4000 字(用户问「写作台对这个项目知道什么」时给的那份)。
                             卡不合格回 None —— **fail closed**: 不合格的卡一个字都不进简报。
  · ``librarian_line(card)`` 发给馆员的那一行: 只有 TV 词表里的品类词和人群词。事实、调性、资料里的任何一句都不出去。
  · ``category_for(card)``   卡上的品类(TV 词表的 14 个之一; 「其他」不算, 回 None)。

渲染的取舍(docs/deskcore.md §3.45): 品类/人群、全部事实(compact 只取前 5 条)、全部红线是**必带**的, 别的几段按
资料没写的 → 策略方向 → 背景 → 人群细节 → 内容方向 → 调性 → 这个项目的不同 的先后往里放, 放不下的那一段(或那一段后面几条)就不放;
输出的段落顺序始终是固定的那一套。必带的那部分放不下, 卡就不合格(validate 报 ``*_must_over_budget``) —— 整理那一头
(三省六部的 D2 闸)按同一条规则把卡压在预算里, 这里是最后一道。

闭集都从 vocab 取(TV 词表的 vendor 副本): 品类 14 个(含「其他」)、人群 11 个(「通用」不算人群)。这里不手写。
"""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

from . import vocab

SCHEMA = "ctx_card_v1"
CARD_MAX_JSON_CHARS = 8000

FULL = "full"
COMPACT = "compact"
SHOW = "show"
LEVELS = (FULL, COMPACT, SHOW)
CAPS = {FULL: 1200, COMPACT: 500, SHOW: 4000}
# 项目自己的规则(scope=project, 硬的软的都算)到这么多条, 简报里的卡换成精简版: 规则多的项目回包本来就长, DSH 把超过
# 8192 字的工具结果裁成头 4096 + 尾 1024(writing-desk.patch.yml), 卡太长会把 p0 挤出头那一段。
COMPACT_MIN_PROJECT_RULES = 10
COMPACT_MAX_FACTS = 5

CATEGORIES: tuple[str, ...] = vocab.CATEGORIES
CATEGORY_OTHER = "其他"
AUDIENCES: tuple[str, ...] = tuple(a for a in vocab.TARGET_AUDIENCES if a != "通用")
CATEGORY_BASES = ("map", "brand", "model")      # 品类从哪来: tv_project_map / 品牌表 / 整理时模型猜的(在词表里才算)
SAYABLE = ("yes", "careful")
RED_LINE_BASES = ("client", "law", "claim")     # 客户说的 / 法规底线 / 宣称尺度
# 口吻(机器词 → 卡上给模型看的那句)
STANCES = {
    "stealth": "素人分享的口吻，不以品牌方身份说话",
    "disclosed_kol": "博主合作的口吻（标明合作）",
    "brand_direct": "品牌官方的口吻",
    "mixed": "素人和博主两种口吻都有",
}

# 各字段的上限(字)。整理那一头照同一份上限出卡; 超了这里判不合格, 不截断 —— 截断一条红线可能把意思截反。
TEXT_CAPS = {"background": 300, "direction": 200, "distinct": 80}
AUDIENCE_LABELS_MAX = 2
WHO_MAX = 120
TRIGGERS_MAX = 3
TRIGGER_MAX = 60
FACTS_MAX = 12
FACT_TEXT_MAX = 80
FACT_QUOTE_MAX = 120
RED_LINES_MAX = 8
RULE_MAX = 60
INSTEAD_MAX = 40
DIRECTIONS_MAX = 4
DIRECTION_NAME_MAX = 16
DIRECTION_ANGLE_MAX = 80
VOICE_MAX = 80
USE_MAX = 6
USE_ITEM_MAX = 20
AVOID_MAX = 4
AVOID_TEXT_MAX = 30
AVOID_WHY_MAX = 40
GAPS_MAX = 6
GAP_MAX = 40

TOP_KEYS = frozenset({"schema", "category", "audience", "background", "direction", "facts", "red_lines",
                      "directions", "distinct", "tone", "gaps", "meta", "review"})

_FACT_ID = re.compile(r"F(?:[1-9]|1[0-2])")
_KEY_SHOWN = re.compile(r"[a-z_]{1,24}")
# 控制字符、行分隔符、方向覆盖符: 卡上的字要原样进简报, 这些字符在那里只会藏东西
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f  ‪-‮⁦-⁩]")
# 围栏标记和「忽略上面」一类的元指令: 卡是资料整理出来的, 资料里夹带的指令不该原样进简报(stable 在注入防护那句之后,
# 那句说的是围栏里的是数据; 这里再挡一道)。只挡几种明摆着的写法, 拿不准的交给整理那一头的闸。
_SUSPECT = re.compile(r"\[/?USER_INPUT|忽略(?:以上|上面|之前|前面|上述)|ignore\s+(?:all\s+|the\s+)?(?:previous|above)"
                      r"|system\s*prompt|系统提示词?", re.I)
_DIGITS = re.compile(r"[0-9]+")
_WS = re.compile(r"\s+")
_SENTENCE = re.compile(r"[^。！？；!?;]*[。！？；!?;]?")
_CN_TZ = timezone(timedelta(hours=8))

HEADER = {
    FULL: ("项目背景卡 v{v}（{d}，据团队给的资料整理）：写每篇都当背景；和P0/P1、调校笔记、用户这次说的冲突时以它们为准；"
           "资料没写的别编，要用就问"),
    COMPACT: ("项目背景卡 v{v}（{d}，精简版）：写每篇都当背景；和P0/P1、调校笔记、用户这次说的冲突时以它们为准；"
              "资料没写的别编，要用就问"),
}
HEADER[SHOW] = HEADER[FULL]


# ══════════════════════════════════════════════════════════════════════
# 校验
# ══════════════════════════════════════════════════════════════════════

def _nfkc(s: str) -> str:
    return unicodedata.normalize("NFKC", s)


def _digit_runs(s: str) -> list[str]:
    return _DIGITS.findall(_nfkc(s))


class _Checker:
    """一张卡的问题清单。问题只写字段路径和固定的词(``facts[2].text:too_long``), 不抄卡上的字 —— 清单会进日志和
    CLI 输出。"""

    def __init__(self):
        self.problems: list[str] = []
        self.free: list[str] = []       # 要过数字闸的那些字(事实的出处和红线不在里面)

    def add(self, problem: str) -> None:
        self.problems.append(problem)

    def text(self, path: str, value, cap: int, *, required: bool = False, digits: bool = True) -> str:
        if value is None or value == "":
            if required:
                self.add(f"{path}:missing")
            return ""
        if not isinstance(value, str):
            self.add(f"{path}:not_text")
            return ""
        if required and not value.strip():
            self.add(f"{path}:missing")
        if len(value) > cap:
            self.add(f"{path}:too_long({len(value)}>{cap})")
        if _CTRL.search(value):
            self.add(f"{path}:control_char")
        if _SUSPECT.search(value):
            self.add(f"{path}:suspect")
        if digits:
            self.free.append(value)
        return value

    def items(self, path: str, value, cap: int) -> list:
        if value is None:
            return []
        if not isinstance(value, list):
            self.add(f"{path}:not_list")
            return []
        if len(value) > cap:
            self.add(f"{path}:too_many({len(value)}>{cap})")
        return value

    def obj(self, path: str, value, *, required: bool = False) -> dict:
        if value is None:
            if required:
                self.add(f"{path}:missing")
            return {}
        if not isinstance(value, dict):
            self.add(f"{path}:not_object")
            return {}
        return value


def validate(card) -> list[str]:
    """这张卡能不能用: 回问题清单, 空列表才算合格。

    判的是形状和安全, 不判写得好不好: 版本号、闭集(品类 / 人群 / 口吻 / 出处)、每个字段的上限、整张卡 ≤ 8000 字、
    控制字符和明摆着的元指令、事实的 id 和内容方向引用的 id 对得上、**卡上的每一串数字都出现在某条事实的出处原文里**
    (事实自己的数字要在它自己的出处里; 红线不查 —— 法规底线和客户禁用的说法里本来就可能带数字), 以及必带的那部分
    在 full / compact 的预算里放得下。
    """
    c = _Checker()
    if not isinstance(card, dict):
        return ["card:not_object"]
    if card.get("schema") != SCHEMA:
        c.add("schema:unknown")
    for key in sorted(set(card) - TOP_KEYS):
        c.add(f"unknown_key:{key if isinstance(key, str) and _KEY_SHOWN.fullmatch(key) else '?'}")
    try:
        size = len(json.dumps(card, ensure_ascii=False))
    except (TypeError, ValueError):
        c.add("card:not_json")
        size = 0
    if size > CARD_MAX_JSON_CHARS:
        c.add(f"card:too_long({size}>{CARD_MAX_JSON_CHARS})")

    cat = c.obj("category", card.get("category"), required=True)
    if cat:
        if cat.get("tv") not in CATEGORIES:
            c.add("category.tv:not_in_vocab")
        if cat.get("basis") not in CATEGORY_BASES:
            c.add("category.basis:unknown")

    aud = c.obj("audience", card.get("audience"))
    labels = c.items("audience.labels", aud.get("labels"), AUDIENCE_LABELS_MAX)
    for i, lab in enumerate(labels):
        if lab not in AUDIENCES:
            c.add(f"audience.labels[{i}]:not_in_vocab")
    if len(set(labels)) != len(labels):
        c.add("audience.labels:duplicate")
    c.text("audience.who", aud.get("who"), WHO_MAX)
    for i, t in enumerate(c.items("audience.triggers", aud.get("triggers"), TRIGGERS_MAX)):
        c.text(f"audience.triggers[{i}]", t, TRIGGER_MAX, required=True)

    for key, cap in TEXT_CAPS.items():
        c.text(key, card.get(key), cap)

    quotes: list[str] = []
    ids: set[str] = set()
    for i, f in enumerate(c.items("facts", card.get("facts"), FACTS_MAX)):
        f = c.obj(f"facts[{i}]", f, required=True)
        if not f:
            continue
        fid = f.get("id")
        if not isinstance(fid, str) or not _FACT_ID.fullmatch(fid):
            c.add(f"facts[{i}].id:bad")
        elif fid in ids:
            c.add(f"facts[{i}].id:duplicate")
        else:
            ids.add(fid)
        text = c.text(f"facts[{i}].text", f.get("text"), FACT_TEXT_MAX, required=True, digits=False)
        quote = c.text(f"facts[{i}].quote", f.get("quote"), FACT_QUOTE_MAX, required=True, digits=False)
        if quote and ("…" in quote or "..." in quote):
            c.add(f"facts[{i}].quote:ellipsis")
        if f.get("sayable") not in SAYABLE:
            c.add(f"facts[{i}].sayable:unknown")
        if isinstance(text, str) and isinstance(quote, str):
            own = _nfkc(quote)
            if any(d not in own for d in _digit_runs(text)):
                c.add(f"facts[{i}].text:number_not_in_quote")
            quotes.append(own)

    for i, r in enumerate(c.items("red_lines", card.get("red_lines"), RED_LINES_MAX)):
        r = c.obj(f"red_lines[{i}]", r, required=True)
        if not r:
            continue
        c.text(f"red_lines[{i}].rule", r.get("rule"), RULE_MAX, required=True, digits=False)
        c.text(f"red_lines[{i}].instead", r.get("instead"), INSTEAD_MAX, required=True, digits=False)
        if r.get("basis") not in RED_LINE_BASES:
            c.add(f"red_lines[{i}].basis:unknown")

    for i, d in enumerate(c.items("directions", card.get("directions"), DIRECTIONS_MAX)):
        d = c.obj(f"directions[{i}]", d, required=True)
        if not d:
            continue
        c.text(f"directions[{i}].name", d.get("name"), DIRECTION_NAME_MAX, required=True)
        c.text(f"directions[{i}].angle", d.get("angle"), DIRECTION_ANGLE_MAX, required=True)
        refs = c.items(f"directions[{i}].fact_ids", d.get("fact_ids"), FACTS_MAX)
        if any(not isinstance(x, str) or x not in ids for x in refs):
            c.add(f"directions[{i}].fact_ids:unknown")

    tone = c.obj("tone", card.get("tone"))
    c.text("tone.voice", tone.get("voice"), VOICE_MAX)
    if tone.get("stance") is not None and tone.get("stance") not in STANCES:
        c.add("tone.stance:unknown")
    for i, u in enumerate(c.items("tone.use", tone.get("use"), USE_MAX)):
        c.text(f"tone.use[{i}]", u, USE_ITEM_MAX, required=True)
    for i, a in enumerate(c.items("tone.avoid", tone.get("avoid"), AVOID_MAX)):
        a = c.obj(f"tone.avoid[{i}]", a, required=True)
        if a:
            c.text(f"tone.avoid[{i}].text", a.get("text"), AVOID_TEXT_MAX, required=True)
            c.text(f"tone.avoid[{i}].why", a.get("why"), AVOID_WHY_MAX, required=True)

    for i, g in enumerate(c.items("gaps", card.get("gaps"), GAPS_MAX)):
        c.text(f"gaps[{i}]", g, GAP_MAX, required=True)

    meta = c.obj("meta", card.get("meta"))
    if meta and meta.get("version") is not None and (not isinstance(meta.get("version"), int)
                                                     or isinstance(meta.get("version"), bool)
                                                     or meta["version"] < 1):
        c.add("meta.version:bad")
    c.obj("review", card.get("review"))

    # 数字闸: 卡上(事实出处和红线以外)的每一串数字都要出现在某条事实的出处原文里 —— 资料里没有的数字不进简报
    if any(d not in q for s in c.free for d in _digit_runs(s) for q in [" ".join(quotes)]):
        c.add("numbers:not_in_quotes")

    if not c.problems:
        for level, cap in ((FULL, CAPS[FULL]), (COMPACT, CAPS[COMPACT])):
            need = len(_assemble(card, level, version=999, day="12-31", must_only=True))
            if need > cap:
                c.add(f"{level}_must_over_budget({need}>{cap})")
    return c.problems


def is_valid(card) -> bool:
    return not validate(card)


# ══════════════════════════════════════════════════════════════════════
# 渲染
# ══════════════════════════════════════════════════════════════════════

class _Section(NamedTuple):
    key: str
    title: str
    items: list          # 每条一个字符串
    must: int            # 前几条必带
    prio: int            # 必带之外, 往里放的先后(小的先放)
    inline: bool         # 标题和各条写在同一行(用 joiner 连起来)
    joiner: str = "；"


def _clean(s) -> str:
    return _WS.sub(" ", str(s or "")).strip()


def _sentences(s) -> list[str]:
    """一段话切成句子(按句末标点), 往里放的时候一句一句放 —— 放不下就少几句, 不从半句截断。"""
    return [p for p in (x.strip() for x in _SENTENCE.findall(_clean(s))) if p]


def _mmdd(ts) -> str:
    if not ts:
        return "日期不详"
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return "日期不详"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_CN_TZ).strftime("%m-%d")


def _sections(card: dict, level: str) -> list[_Section]:
    cat = (card.get("category") or {}).get("tv") or CATEGORY_OTHER
    aud = card.get("audience") or {}
    labels = [x for x in (aud.get("labels") or []) if x in AUDIENCES]
    who_items = [f"{cat}｜{'、'.join(labels) if labels else '人群未定'}"]
    facts = [f for f in (card.get("facts") or []) if isinstance(f, dict)]
    reds = [f"{_clean(r.get('rule'))} → {_clean(r.get('instead'))}" for r in (card.get("red_lines") or [])
            if isinstance(r, dict)]
    gaps = [_clean(g) for g in (card.get("gaps") or []) if _clean(g)]

    if level == COMPACT:
        top = facts[:COMPACT_MAX_FACTS]
        fact_items = [_clean(f.get("text")) + ("（小心说）" if f.get("sayable") == "careful" else "") for f in top]
        return [
            _Section("who", "【品类/人群】", who_items, 1, 0, True, "｜"),
            _Section("facts", "【事实（数字照抄）】", fact_items, 0, 1, False),
            _Section("red_lines", "【红线→换成】", reds, len(reds), 0, False),
            _Section("gaps", "【资料没写的】", gaps, 0, 2, True),
        ]

    who = _clean(aud.get("who"))
    if who:
        who_items.append(who)
    triggers = [_clean(t) for t in (aud.get("triggers") or []) if _clean(t)]
    if triggers:
        who_items.append("在意：" + "；".join(triggers))
    yes = [f"{f.get('id')} {_clean(f.get('text'))}" for f in facts if f.get("sayable") != "careful"]
    careful = [f"{f.get('id')} {_clean(f.get('text'))}" for f in facts if f.get("sayable") == "careful"]
    dirs = []
    for d in card.get("directions") or []:
        if not isinstance(d, dict):
            continue
        refs = [x for x in (d.get("fact_ids") or []) if isinstance(x, str)]
        dirs.append(f"{_clean(d.get('name'))}：{_clean(d.get('angle'))}" + (f"（据{'、'.join(refs)}）" if refs else ""))
    tone = card.get("tone") or {}
    tone_items = []
    if tone.get("stance") in STANCES:
        tone_items.append("口吻：" + STANCES[tone["stance"]])
    if _clean(tone.get("voice")):
        tone_items.append("语气：" + _clean(tone.get("voice")))
    use = [_clean(u) for u in (tone.get("use") or []) if _clean(u)]
    if use:
        tone_items.append("多用：" + "、".join(use))
    for a in tone.get("avoid") or []:
        if isinstance(a, dict) and _clean(a.get("text")):
            tone_items.append(f"别用：{_clean(a.get('text'))}（{_clean(a.get('why'))}）")
    return [
        _Section("who", "【品类/人群】", who_items, 1, 4, True, "｜"),
        _Section("background", "【背景】", _sentences(card.get("background")), 0, 3, True, ""),
        _Section("direction", "【策略方向】", _sentences(card.get("direction")), 0, 2, True, ""),
        _Section("facts_yes", "【可说的事实（数字照抄）】", yes, len(yes), 0, False),
        _Section("facts_careful", "【要小心说的】", careful, len(careful), 0, False),
        _Section("red_lines", "【红线→换成】", reds, len(reds), 0, False),
        _Section("directions", "【内容方向】", dirs, 0, 5, False),
        _Section("distinct", "【这个项目的不同】", _sentences(card.get("distinct")), 0, 7, True, ""),
        _Section("tone", "【调性】", tone_items, 0, 6, False),
        _Section("gaps", "【资料没写的】", gaps, 0, 1, True),
    ]


def _text(header: str, sections: list[_Section], chosen: dict[str, int]) -> str:
    lines = [header]
    for s in sections:
        n = chosen.get(s.key, 0)
        if n <= 0:
            continue
        if s.inline:
            lines.append(s.title + s.joiner.join(s.items[:n]))
        else:
            lines.append(s.title)
            lines.extend("· " + x for x in s.items[:n])
    return "\n".join(lines)


def _assemble(card: dict, level: str, *, version, day: str, must_only: bool = False) -> str:
    """按预算拼出那段话。必带的先放; 别的按 prio 一条一条往里放, 一段里放不下某一条就不再往这一段放(保住「前几条」
    的意思), 接着放下一段。段落的输出顺序固定。``must_only`` 只拼必带的那部分(validate 用来量预算)。"""
    header = HEADER[level].format(v=version, d=day)
    sections = _sections(card, level)
    chosen = {s.key: min(s.must, len(s.items)) for s in sections}
    if must_only:
        return _text(header, sections, chosen)
    cap = CAPS[level]
    for s in sorted((s for s in sections if len(s.items) > s.must), key=lambda s: s.prio):
        for n in range(chosen[s.key] + 1, len(s.items) + 1):
            trial = dict(chosen, **{s.key: n})
            if len(_text(header, sections, trial)) > cap:
                break
            chosen = trial
    return _text(header, sections, chosen)


def level_for(project_rule_count) -> str:
    """简报里用哪一档: 项目自己的规则(scope=project)≥ 10 条用 compact, 否则 full。"""
    try:
        n = int(project_rule_count or 0)
    except (TypeError, ValueError):
        n = 0
    return COMPACT if n >= COMPACT_MIN_PROJECT_RULES else FULL


def render(card, level: str = FULL, *, version=None, built_at=None) -> str | None:
    """卡渲染成放进简报的那段话。不合格的卡、认不出的档位 → None(fail closed)。

    ``version`` / ``built_at`` 是库里那一行的版本号和整理好的时刻(ready_at); 不给就用卡上 meta 里的。
    渲染出来的一定不超过这一档的上限(CAPS)。"""
    if level not in CAPS or validate(card):
        return None
    meta = card.get("meta") if isinstance(card.get("meta"), dict) else {}
    v = version if version is not None else (meta.get("version") or "?")
    out = _assemble(card, level, version=v, day=_mmdd(built_at or meta.get("built_at")))
    return out if len(out) <= CAPS[level] else None


# ══════════════════════════════════════════════════════════════════════
# 给馆员的那一行 / 品类
# ══════════════════════════════════════════════════════════════════════

def category_for(card) -> str | None:
    """卡上的品类。卡不合格、品类是「其他」→ None。发牌的先验(priors 的 infer_category)把它当最后一个来源。"""
    if not isinstance(card, dict) or validate(card):
        return None
    tv = (card.get("category") or {}).get("tv")
    return tv if tv in CATEGORIES and tv != CATEGORY_OTHER else None


def librarian_line(card) -> str | None:
    """发给馆员的那一行(放在 brief 空着的 system_prompt 那一格): 「品类：教育；人群：学生党、年轻女性」。

    **只有词表里的词**: 品类是 TV 的 14 个之一(「其他」不发), 人群是 TV 的人群词(「通用」不发)。卡上的事实、调性、
    背景一个字都不出去 —— 馆员那一路经海外的中转站。卡不合格、没有品类 → None。"""
    tv = category_for(card)
    if tv is None:
        return None
    labels = [x for x in ((card.get("audience") or {}).get("labels") or []) if x in AUDIENCES]
    return f"品类：{tv}" + (f"；人群：{'、'.join(labels)}" if labels else "")


def describe(card) -> dict:
    """只有计数和词表里的词, 给 CLI 的清单、日志和 /health 用: 品类、来源、各段几条、合不合格。"""
    if not isinstance(card, dict):
        return {"valid": False}
    cat = card.get("category") if isinstance(card.get("category"), dict) else {}

    def n(key):
        v = card.get(key)
        return len(v) if isinstance(v, list) else 0
    return {"valid": is_valid(card),
            "category": cat.get("tv") if cat.get("tv") in CATEGORIES else None,
            "basis": cat.get("basis") if cat.get("basis") in CATEGORY_BASES else None,
            "facts": n("facts"), "red_lines": n("red_lines"), "directions": n("directions"), "gaps": n("gaps")}
