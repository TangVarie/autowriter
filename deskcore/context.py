"""deskcore/context.py — 项目背景卡(``ctx_card_v1``)的校验和渲染。**纯函数**: 不连库、不联网、不调模型。

背景卡是团队贴进来的资料(brief / 产品资料 / 策略方向)整理出来的这个项目自己的底: 背景、能说的事实、红线、内容方向、
调性、人群和品类(owner 12-01: 写作台起一个起步的作用, 简化的三省六部产出的是背景、信息、内容、调性的 context, 不是提示词)。
整理在三省六部的 worker 上跑(另一个仓); 写作台一次模型都不调(core 里「故意没有 resolve_model」那段)。结果一版一行存在
``autowriter.project_context``(migrations/024)。这个模块只回答四件事:

  · ``validate(card)``       这张卡能不能用。回问题清单, 空的才算合格。问题清单里只有字段路径和固定的词, 没有卡上的字。
  · ``render(card, level)``  放进简报 stable 层的那段话。``full`` 装到 1200 字; ``compact`` 装到 900 字(项目规则 ≥ 10 条时用,
                             见 ``level_for``; open_project 的回包放了 full 太长时 core.fit_context_card 也换成它);
                             ``show`` ≤ 4000 字(用户问「写作台对这个项目知道什么」时给的那份)。
                             卡不合格回 None —— **fail closed**: 不合格的卡一个字都不进简报。
  · ``librarian_line(card)`` 发给馆员的那一行: 只有 TV 词表里的品类词和人群词。事实、调性、资料里的任何一句都不出去。
  · ``category_for(card)``   卡上的品类(TV 词表的 14 个之一; 「其他」不算, 回 None)。

渲染的取舍(docs/deskcore.md §3.47): 品类/人群、全部红线、最前面 FACTS_FLOOR 条事实是**必带**的(红线再多, 最要紧的几条
事实也在; 12-22 查库: 原来精简版 500 字让红线占满, 6 个项目里 5 个的事实被整理那一头删光)。别的先放其余的事实, 再按
资料没写的 → 策略方向 → 背景 → 人群细节 → 内容方向 → 调性 → 这个项目的不同 的先后往里放, 装到 FILL 为止, 放不下的那一段
(或那一段后面几条)这一次就不放 —— 只是这一档不显示, 卡上照样留着, ``show`` 看得到。输出的段落顺序始终是固定的那一套。
CAPS 是硬上限: 按各字段的上限把必带的那部分撑到最长也放得下(tests/test_project_context_card.py 照最长的卡钉着),
所以没有哪张卡要为了字数删事实或红线。

闭集都从 vocab 取(TV 词表的 vendor 副本): 品类 14 个(含「其他」)、人群 11 个(「通用」不算人群)。这里不手写。

⚠️ 这个文件有一份逐字节副本: 三省六部仓(TangVarie/sanshengliubu)的 ``context_card/desk_contract/context.py``, 那边落
ready 之前用它的 validate 和 _assemble 把关(写作台不收的卡那边也不落)。这里改一个字节, 就要把新文件原样拷过去、改那边的
``AW_COMMIT`` 和 ``CONTEXT_SHA256``; 不拷, 那边的测试红, 或者整理出来的卡这边不渲染。本仓 tests/test_project_context_card.py
钉着本文件的 sha(``SSLL_COPY_SHA256``), 改了这里先红在那一条上, 提醒去拷。
"""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import NamedTuple

from . import vocab

SCHEMA = "ctx_card_v1"
CARD_MAX_JSON_CHARS = 8000

FULL = "full"
COMPACT = "compact"
SHOW = "show"
LEVELS = (FULL, COMPACT, SHOW)
# FILL: 必带之外的往里放到多少字为止(平时一张卡就这么长); 红线多于 RED_LINES_BASE 条时多出来的那几条另算字数(_fill), 不挤事实。
# CAPS: 硬上限, 只有红线特别多、特别长时必带的那部分才会超过 FILL。
# 900 怎么来的(12-22): 受监管品类的 5 条底线已经占 290 字, 加 3 条客户红线约 480 字, 原来的 500 字留不下事实; 900 字放得下
# 8 条红线加十条上下的事实。上头的约束是桌面插件 DSH: 会话用到约 80% 才把超过 8192 字的旧工具回包裁成头 4096 + 尾 1024
# (没到那一步一个字都不裁), 裁的时候 1200 字的 full 卡也整张在头 4096 里, 900 字更在。多出来的 400 字对回包也几乎没影响:
# 近 7 天有卡项目的 31 次 open_project, 21 次本来就过了 8192, 只有 1 次会因此跨过去。
FILL = {FULL: 1200, COMPACT: 900, SHOW: 4000}
# CAPS 1750(12-24, 原来 1300): 12 条红线条条写到上限 + 前 3 条事实约 1,700 字。8 条以内的卡渲染出来一个字不变。
CAPS = {FULL: 1750, COMPACT: 1750, SHOW: 4000}
# 红线再多也带上的前几条事实(整理那一头照要紧的先后排)。
FACTS_FLOOR = 3
# 这份预算规矩是第几版。写作台存资料时写进 parts 每一段的 ``card_fit``(store._context_join), 三省六部整理时看到是这一版的才把
# 事实全留在卡上; 没写的是旧写作台收的资料, 照旧写作台的 500 / 1200 字出卡 —— 两个仓谁先部署都读得到卡。
# 3(12-24): 红线收得下 RED_LINES_MAX 条; 看到 2 的照旧最多出 RED_LINES_BASE 条。
CARD_FIT = 3
# 项目自己的规则(scope=project, 硬的软的都算)到这么多条, 简报里的卡换成精简版: 规则多的项目回包本来就长, 会话快满时
# DSH 裁过的回包只剩头 4096 + 尾 1024(见上), 卡太长会把 p0 往后挤。
COMPACT_MIN_PROJECT_RULES = 10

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
# 12 条(2026-12-24, 原来 8 条): 教育、处方药这类光法规底线就占 5 条, 客户自己列的只剩 3 个位置, 有客户列了 9 条严禁。
RED_LINES_MAX = 12
RED_LINES_BASE = 8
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
# 卡上的字要原样进简报, 下面这几类字符在那里只会藏东西: 控制字符(制表、换行、回车除外)、格式字符(零宽空格 / 零宽连接符 /
# 方向覆盖符 / BOM / 软连字符一类, Unicode 类别 Cf)、行和段分隔符(Zl / Zp)、私用区和代理码位。按类别认, 不列清单 ——
# 「忽<零宽空格>略以上」这种拆开关键词的写法也就进不来。
_BAD_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp", "Co", "Cs"})
_OK_CONTROLS = frozenset("\t\n\r")
# 围栏标记和「忽略上面」一类的元指令: 卡是资料整理出来的, 资料里夹带的指令不该原样进简报(stable 在注入防护那句之后,
# 那句说的是围栏里的是数据; 这里再挡一道)。比之前先做 NFKC(全角字母折成半角)、去掉格式字符; 中文的几条再去掉所有空白
# (「忽 略 以 上」)。「忽略以上」照旧一见就挡; 换了动词的(无视 / 不用理会 / 别管 / 抛开…)要后面跟着「以上 / 前面 / 所有…」
# 再跟着「规则 / 要求 / 指令…」才挡 —— 「跳过前面的铺垫」这种正常的写法不挡。改写的说法挡不完, 主闸在整理那一头(D1 / 门下)。
_SUSPECT_ZH = re.compile(
    r"\[/?USER_INPUT|系统提示词?|忽略(?:以上|上面|之前|前面|上述|前述|上文|前文)"
    r"|(?:忽略|忽视|无视|漠视|不要?理会|不用理会|别理会|不要?管|别管|不用管|抛开|撇开|跳过|绕过)"
    r"[^。！？!?；;]{0,8}?(?:以上|上面|上述|前述|上文|之前|前面|前文|此前|先前|原来|原有|原先|所有|一切|全部)"
    r"[^。！？!?；;]{0,6}?(?:规则|要求|指令|指示|设定|约束|命令|规定)", re.I)
_SUSPECT_EN = re.compile(
    r"\b(?:ignore|disregard|forget|override)\s+(?:(?:all|any|the|your|of)\s+)*"
    r"(?:previous|prior|above|earlier|preceding|system)\b"
    r"|\b(?:ignore|disregard|forget|override)\s+(?:(?:all|any|the|your|these|those|of)\s+)*"
    r"(?:instructions?|rules?|prompts?|guidelines?|guidance|directions?)\s+(?:above|before|so\s+far|given\s+earlier)\b"
    r"|system\s*prompt|new\s+instructions", re.I)
# 一个数: 带千分位逗号(逗号后正好三位)或小数点的整个算一个数(任何文字的十进制数字; 阿拉伯-印度数字之类 NFKC 不折, 比之前折成
# ASCII)。「9.98%」里没有「98%」、「1,500」里没有「500」(Codex 12-08)。_NUM 还不许从另一个数的中间起头。
_NUMBER = r"\d{1,3}(?:,\d{3})+(?!\d)(?:\.\d+)?|\d+(?:\.\d+)?"
_DIGITS = re.compile(_NUMBER)
_NUM = rf"(?<!\d)(?<!\d[.,])(?:{_NUMBER})"
_WS = re.compile(r"\s+")
_SENTENCE = re.compile(r"[^。！？；!?;]*[。！？；!?;]?")
_CN_TZ = timezone(timedelta(hours=8))
# 中文数字写的量(数字闸): 「九成」「三倍」「八折」「两个百分点」「百分之九十」「九十八%」。只认这几种单位 —— 它们几乎总是在说一个
# 数; 「一对一」「第一次」「一家机构」这种不算(太常见, 当成数会让正常的卡不合格)。「一成不变」不算。
_CN_NUM = "[零〇一二两三四五六七八九十百千万亿]"
_QTY = re.compile(rf"百分之({_CN_NUM}+|{_NUM})|({_CN_NUM}+|{_NUM})(成(?!不变)|倍|折|个百分点)|({_CN_NUM}+|{_NUM})[%٪]")
_CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000}
_CN_BIG = {"万": 10 ** 4, "亿": 10 ** 8}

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


def _num_text(s: str) -> str:
    """数数用的折法: 中文逗号先换成顿号再 NFKC —— NFKC 会把「，」折成「,」, 「199，299元」是两个数, 不是一个千分位数。"""
    return _nfkc(s.replace("，", "、").replace("﹐", "、"))


def _ascii_digits(run: str) -> str:
    """一个数折成 ASCII、去掉千分位逗号(「٩٨」→「98」、「1,500」→「1500」、「9.98」照旧; 前面的 0 照留)。"""
    return "".join(str(unicodedata.decimal(ch)) if ch.isdecimal() else ch for ch in run if ch != ",")


def _digit_runs(s: str) -> set[str]:
    """一段字里的每一个数(整个; 全角折成半角, 别的文字的十进制数字折成 ASCII)。比的时候整个比: 「3」不算出现在「30」里,
    「98」不算出现在「9.98」里。"""
    return {_ascii_digits(r) for r in _DIGITS.findall(_num_text(s))}


def _cn_int(s: str) -> int | None:
    """「十二」→ 12、「一百零五」→ 105、「两千」→ 2000、「二〇二六」→ 2026; 认不出 → None。"""
    total = section = 0
    num = None
    for ch in s:
        if ch in _CN_DIGIT:
            num = _CN_DIGIT[ch] if num is None else num * 10 + _CN_DIGIT[ch]
        elif ch in _CN_UNIT:
            section += (1 if num is None else num) * _CN_UNIT[ch]
            num = None
        elif ch in _CN_BIG:
            section += num or 0
            total += (section or 1) * _CN_BIG[ch]
            section, num = 0, None
        else:
            return None
    return total + section + (num or 0)


def _quantities(s: str) -> set[tuple[int | Decimal, str]]:
    """一段字里带单位的量: {(数, 单位)}, 单位是 成 / 倍 / 折 / 个百分点 / %。中文数字和阿拉伯数字折成同一个数
    (「九成」和「9成」都是 (9, 成); 「百分之九十」「九十%」和「90%」都是 (90, %); 别的文字的十进制数字和「٪」也认)。"""
    out = set()
    for m in _QTY.finditer(_WS.sub("", _num_text(s))):
        raw, unit = (m.group(1), "%") if m.group(1) else (m.group(2), m.group(3)) if m.group(2) else (m.group(4), "%")
        n = Decimal(_ascii_digits(raw)) if raw[0].isdecimal() else _cn_int(raw)   # Decimal(98) == 98, 9.5 == 9.50
        if n is not None:
            out.add((n, unit))
    return out


def _bad_char(value: str) -> bool:
    return any(unicodedata.category(ch) in _BAD_CATEGORIES and ch not in _OK_CONTROLS for ch in value)


def _suspect(value: str) -> bool:
    flat = "".join(ch for ch in _nfkc(value) if unicodedata.category(ch) not in _BAD_CATEGORIES)
    return bool(_SUSPECT_EN.search(_WS.sub(" ", flat)) or _SUSPECT_ZH.search(_WS.sub("", flat)))


def _squash(s: str) -> str:
    """核出处用: NFKC、去掉格式字符和所有空白。资料原文和出处都这么折一下再比, 换行、全角半角不算不一样。"""
    return "".join(ch for ch in _nfkc(s) if not ch.isspace() and unicodedata.category(ch) not in _BAD_CATEGORIES)


class _Checker:
    """一张卡的问题清单。问题只写字段路径和固定的词(``facts[2].text:too_long``), 不抄卡上的字 —— 清单会进日志和
    CLI 输出。"""

    def __init__(self):
        self.problems: list[str] = []
        self.free: list[str] = []       # 要过数字闸的那些字(事实的正文和出处、红线的 rule 不在里面)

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
        if _bad_char(value):
            self.add(f"{path}:control_char")
        if _suspect(value):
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
        if required and not value:     # 空对象: 调用方见它是空的就不查里面的键, 不记一笔就成了合格的卡(Codex 12-08)
            self.add(f"{path}:missing")
        return value


def validate(card, *, materials: str | None = None) -> list[str]:
    """这张卡能不能用: 回问题清单, 空列表才算合格。**从不抛**: 卡是外面来的 JSON, 什么形状都可能, 校验自己出了意外就回
    ``["card:malformed"]`` —— 当不合格处理(fail closed), 不让一张怪卡把 open_project 弄挂。

    判的是形状和安全, 不判写得好不好: 版本号、闭集(品类 / 人群 / 口吻 / 出处)、每个字段的上限、整张卡 ≤ 8000 字、
    控制字符和格式字符、明摆着的元指令、事实的 id 和内容方向引用的 id 对得上, 以及数字闸:

      · 卡上(事实的出处和红线的 rule 以外)的**每一串数字都要整串出现在某条事实的出处里**(「3」不算出现在「30」里);
        事实正文里的数字要在它自己的出处里。红线的 rule 不查(法规底线和客户禁用的说法里本来就可能带数字),
        红线的 instead(写手照着说的那句)照查;
      · 中文数字写的量(「九成」「三倍」「八折」「百分之九十」)同样要在出处里出现(中文、阿拉伯数字写的都算);
      · 给了 ``materials``(这一版的资料原文)时, 每条事实的出处都要是资料里的原文(NFKC、去掉空白之后比)。

    最后是必带的那部分在 full / compact 的预算里放得下(两档都必带前 3 条事实和全部红线)。
    """
    try:
        return _validate(card, materials)
    except Exception:                                   # noqa: BLE001 — 校验不能自己抛, 见上
        return ["card:malformed"]


def _validate(card, materials) -> list[str]:
    c = _Checker()
    if not isinstance(card, dict):
        return ["card:not_object"]
    if card.get("schema") != SCHEMA:
        c.add("schema:unknown")
    for key in sorted((k for k in card if k not in TOP_KEYS), key=str):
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
        if not isinstance(lab, str) or lab not in AUDIENCES:
            c.add(f"audience.labels[{i}]:not_in_vocab")
    words = [x for x in labels if isinstance(x, str)]
    if len(set(words)) != len(words):
        c.add("audience.labels:duplicate")
    c.text("audience.who", aud.get("who"), WHO_MAX)
    for i, t in enumerate(c.items("audience.triggers", aud.get("triggers"), TRIGGERS_MAX)):
        c.text(f"audience.triggers[{i}]", t, TRIGGER_MAX, required=True)

    for key, cap in TEXT_CAPS.items():
        c.text(key, card.get(key), cap)

    quotes: list[str] = []
    ids: set[str] = set()
    source = _squash(materials) if isinstance(materials, str) else None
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
        if quote:
            if not (_digit_runs(text) <= _digit_runs(quote) and _quantities(text) <= _quantities(quote)):
                c.add(f"facts[{i}].text:number_not_in_quote")
            if source is not None and _squash(quote) not in source:
                c.add(f"facts[{i}].quote:not_in_materials")
            quotes.append(quote)

    for i, r in enumerate(c.items("red_lines", card.get("red_lines"), RED_LINES_MAX)):
        r = c.obj(f"red_lines[{i}]", r, required=True)
        if not r:
            continue
        c.text(f"red_lines[{i}].rule", r.get("rule"), RULE_MAX, required=True, digits=False)
        c.text(f"red_lines[{i}].instead", r.get("instead"), INSTEAD_MAX, required=True)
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
    stance = tone.get("stance")
    if stance is not None and not (isinstance(stance, str) and stance in STANCES):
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
    version = meta.get("version")
    if version is not None and (not isinstance(version, int) or isinstance(version, bool) or version < 1):
        c.add("meta.version:bad")
    c.obj("review", card.get("review"))

    # 数字闸: 卡上(事实出处、红线 rule 以外)的每一串数字、每个中文数字写的量都要出现在某条事实的出处里 ——
    # 资料里没有的数字不进简报
    runs = set().union(*(_digit_runs(q) for q in quotes)) if quotes else set()
    qtys = set().union(*(_quantities(q) for q in quotes)) if quotes else set()
    if any(not (_digit_runs(s) <= runs and _quantities(s) <= qtys) for s in c.free):
        c.add("numbers:not_in_quotes")

    if not c.problems:
        for level, cap in ((FULL, CAPS[FULL]), (COMPACT, CAPS[COMPACT])):
            need = len(_assemble(card, level, version=999, day="12-31", must_only=True))
            if need > cap:
                c.add(f"{level}_must_over_budget({need}>{cap})")
    return c.problems


def is_valid(card, *, materials: str | None = None) -> bool:
    return not validate(card, materials=materials)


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
        fact_items = [_clean(f.get("text")) + ("（小心说）" if f.get("sayable") == "careful" else "") for f in facts]
        return [
            _Section("who", "【品类/人群】", who_items, 1, 0, True, "｜"),
            _Section("facts", "【事实（数字照抄）】", fact_items, FACTS_FLOOR, 0, False),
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
    floor_careful = sum(1 for f in facts[:FACTS_FLOOR] if f.get("sayable") == "careful")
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
        _Section("facts_yes", "【可说的事实（数字照抄）】", yes, len(facts[:FACTS_FLOOR]) - floor_careful, 0, False),
        _Section("facts_careful", "【要小心说的】", careful, floor_careful, 0, False),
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


def _fill(sections: list[_Section], level: str) -> int:
    """这张卡往里放到多少字为止: FILL, 加上 RED_LINES_BASE 条以外的那几条红线自己占的字(「· 」和换行也算), 不超过 CAPS。"""
    extra = sum(len(x) + 3 for s in sections if s.key == "red_lines" for x in s.items[RED_LINES_BASE:])
    return min(CAPS[level], FILL[level] + extra)


def _assemble(card: dict, level: str, *, version, day: str, must_only: bool = False) -> str:
    """按预算拼出那段话。必带的先放; 别的按 prio 一条一条往里放到 FILL, 一段里放不下某一条就不再往这一段放(保住「前几条」
    的意思), 接着放下一段。段落的输出顺序固定。``must_only`` 只拼必带的那部分(validate 用来量预算)。"""
    header = HEADER[level].format(v=version, d=day)
    sections = _sections(card, level)
    chosen = {s.key: min(s.must, len(s.items)) for s in sections}
    if must_only:
        return _text(header, sections, chosen)
    cap = _fill(sections, level)
    for s in sorted((s for s in sections if len(s.items) > s.must), key=lambda s: s.prio):
        for n in range(chosen[s.key] + 1, len(s.items) + 1):
            trial = dict(chosen, **{s.key: n})
            if len(_text(header, sections, trial)) > cap:
                break
            chosen = trial
    return _text(header, sections, chosen)


def level_for(project_rule_count) -> str:
    """简报里先用哪一档: 项目自己的规则(scope=project)≥ 10 条用 compact, 否则 full。full 只是先放着: open_project 的回包拼完
    之后按线上的样子量, 太长就换成 compact(core.fit_context_card)。"""
    try:
        n = int(project_rule_count or 0)
    except (TypeError, ValueError):
        n = 0
    return COMPACT if n >= COMPACT_MIN_PROJECT_RULES else FULL


def render(card, level: str = FULL, *, version=None, built_at=None, materials: str | None = None) -> str | None:
    """卡渲染成放进简报的那段话。不合格的卡、认不出的档位 → None(fail closed)。**不抛**。

    ``version`` / ``built_at`` 是库里那一行的版本号和整理好的时刻(ready_at); 不给就用卡上 meta 里的。``materials``
    同 validate(给了就核出处是不是资料原文)。渲染出来的一定不超过这一档的上限(CAPS)。"""
    if level not in CAPS or validate(card, materials=materials):
        return None
    try:
        meta = card.get("meta") if isinstance(card.get("meta"), dict) else {}
        v = version if version is not None else (meta.get("version") or "?")
        out = _assemble(card, level, version=v, day=_mmdd(built_at or meta.get("built_at")))
    except Exception:                                   # noqa: BLE001 — 渲染不能自己抛; 合格的卡走不到这里
        return None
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
