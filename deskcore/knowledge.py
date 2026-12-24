"""deskcore/knowledge.py — 行业知识库(D-238): 按行业 / 领域攒的、核过的专业知识, 所有项目、所有出口共用的一层。

**要解决的事。** 写作台给写手模型的资料原来只有两种: 规则(要守什么)和项目背景卡(这个项目的产品、事实、红线, 最多 12 条
事实、进简报最多 1200 字)。行业本身的专业知识(某门课怎么考、两种成分差在哪、某类人该怎么选、常见误区)没有地方放:
团队 12-18 反馈「写作台只知道名词, 方法论几乎一窍不通, 评论浮于表面只有情绪」。而评论位的说明本来就写着「具体经历、
效果和数字依提供素材, 不编造事实; 没有素材时写一般讨论」—— 没有素材, 模型只能写感受。

**怎么做(和行业无关)。**

  · **知识包**(``pack``): 一个行业 / 领域一包(国际课程、护肤成分、慢病用药……), 一包最多 ``PACK_ENTRIES_MAX`` 条。
    项目在 ``default_params.knowledge_packs`` 里订一个或几个包(``cli knowledge-subscribe``), 同一个包所有订了的项目共用。
  · **条目**: 一条一个知识点。通用字段: 类型(``KINDS``, 九种, 各行业通用)、标签(包自己声明的维度, 比如「体系 / 科目」
    「成分 / 肤质」)、别名(帖子和提问里真会出现的写法, 匹配就靠它)、要点(≤ 6 条, 能直接拿去写的具体信息)、注意(最容易
    说错的地方)、出处、能不能直接说(``yes`` / ``careful``)、版本、状态(待核 / 已核 / 退役)和核对人。
  · **只有「已核」的条目会给写手模型**(fail closed): 起草的、导入的条目先是「待核」, 团队里懂行的人在运营面板上看过、
    填上名字点「核过」才变「已核」(没有总控那一道, 12-18 owner)。
  · **写作台一次模型都不调**: 匹配是按别名和标签找字(NFKC、小写; 纯 ASCII 的别名要整词), 不花钱。
  · **出口**(都在 core / tools 里接, 这里只给数据): ``comments_for`` 按帖子标题和正文自动带几条(``comment_block``);
    ``open_project`` 给一句提示(``brief_hint``); 新工具 ``domain_knowledge`` 按需查(``lookup``)。写笔记、标题、评论、
    答疑都能用, 不绑定哪一个环节。用不上的时候(没人核、没订、包是空的)``open_project`` 和
    ``comments_for`` 另给一句, 念给写手(``gap_notice``)。

**日常在运营面板上改**(linkcheck 的 /ops/knowledge 页, 打 ``GET`` / ``POST /ops/knowledge``, 见 ``knowledge_ops.py``):
新建、改、核过、退役, 改完写作台下一次就用上, 每一版谁改的都记下(``knowledge_revisions``)。**自动起草**(12-18 续):
面板用小红书实时端口采「大家在问什么」, 三省六部的 worker 用模型自带的网页搜索查出处起草, 经 ``add_drafts`` 只新增待核条目
(不碰包头和已有条目), 单子存在 ``knowledge_draft_jobs``(migrations/030, 见 ``knowledge_drafts.py``)。**批量导入**用 Markdown
模板(``parse_markdown`` / ``dump_markdown``, CLI knowledge-import), 模板说明在 ``docs/knowledge-pack-template.md``。
仓里只放格式和合成的例子, 真条目只在库里(``autowriter.knowledge_entries``, migrations/029)和工作树外的文件里。

**开关** ``DESKCORE_KNOWLEDGE``(默认关): 关着时三个出口一个字都不变、不读库; 开着而项目没订包时不读知识库, 只有
``open_project`` 和 ``comments_for`` 多 ``gap_notice`` 那一句。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import unicodedata
from typing import NamedTuple

from . import context as _ctx     # 只借控制字符和元指令两道检查(_bad_char / _suspect), context.py 一个字节不动

logger = logging.getLogger("deskcore")

KNOWLEDGE_ENV = "DESKCORE_KNOWLEDGE"
ENTRIES_TABLE = "knowledge_entries"
PACKS_TABLE = "knowledge_packs"
REVISIONS_TABLE = "knowledge_revisions"

# 类型: 各行业通用的九种(docs/knowledge-pack-template.md 有每种怎么写)
KINDS = ("概念", "规则", "数据", "对比", "方法", "决策", "误区", "分寸", "场景")
SAYABLE_WORDS = {"直接说": "yes", "小心说": "careful"}
STATUS_WORDS = {"待核": "draft", "已核": "reviewed", "退役": "retired"}
STATUSES = ("draft", "reviewed", "retired")
_WORD_OF_SAYABLE = {v: k for k, v in SAYABLE_WORDS.items()}
_WORD_OF_STATUS = {v: k for k, v in STATUS_WORDS.items()}

PACK_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
AS_OF_RE = re.compile(r"^\d{4}(-\d{2}(-\d{2})?)?$")

PACK_TITLE_MAX = 20
FACETS_MAX = 4
FACET_MAX = 8
TITLE_MAX = 40
TAG_VALUE_MAX = 30
ALIASES_MAX = 12
ALIAS_MAX = 20
POINTS_MAX = 6
POINT_MAX = 160
CAUTION_MAX = 160
SOURCES_MAX = 5
SOURCE_NAME_MAX = 60
SOURCE_URL_MAX = 300
SOURCE_QUOTE_MAX = 200         # 出处里可选的 quote: 自动起草时真搜到的那段原文(纯文本、一行), 只给核的人看, 不给写手
REVIEWER_MAX = 20
PACK_ENTRIES_MAX = 500
PROJECT_PACKS_MAX = 5

# 各出口的预算: 按线上的样子量(FastMCP 把工具结果写成 indent=2 的 JSON, 见 core.fit_context_card 那段)
COMMENT_BUDGET = 1800          # comments_for 的 domain_knowledge 整块
COMMENT_MAX_ENTRIES = 4
LOOKUP_BUDGET = 5200           # domain_knowledge 工具的 entries
LOOKUP_MAX_ENTRIES = 8
INDEX_BUDGET = 2400            # domain_knowledge 工具的目录
QUERY_MAX = 2000
KEYS_MAX = 8
MEMO_TTL_SEC = 60              # 面板上改的当场 forget(同一个进程); 别的进程(CLI)改的最多 1 分钟后用上
IMPORT_BY = "导入"              # CLI 导入、退役不填名字时记成这个(面板上改一律要填名字)
DRAFT_BY = "自动起草"            # 三省六部 worker 自动起草的条目记成这个(add_drafts; 一律是待核)

COMMENT_NOTE = (
    "这几条是这个项目订的行业知识库里和这条帖子对得上的知识, 核过的。答疑、比较、给建议的评论可以拿这里的要点当素材写具体"
    "(哪条规定、差在哪、怎么选), 不要只写感受; 一条评论用一两个点就够, 用自己的话说, 别写成说明书。只用这里写到的规定和数字, "
    "没写到的别编; careful 为 true 的只说成「一般」「多数」, 别说成规定; caution 是这条最容易说错的地方。和 hard_rules、"
    "comment_rules、style、comment_set、用户这次说的不一样时以它们为准。要查别的知识点调 domain_knowledge。")
BRIEF_NOTE = (
    "这个项目订了行业知识库(packs: 哪几个包、各有几条核过的)。写到具体的专业知识(规定、数字、区别、怎么选、常见误区)之前, "
    "先调 domain_knowledge(query 写要写的知识点)查; 稿子里这类说法只用查到的, 查不到的别编, 写成提问或一般讨论。")
LOOKUP_NOTE = (
    "只用这里写到的规定和数字, 查不到的别编(写成提问或一般讨论); careful 为 true 的只说成一般情况; caution 是最容易说错的地方; "
    "用自己的话说, 别照抄成说明书。和 p0、p1、hard_rules、comment_rules、用户这次说的不一样时以它们为准。")
LOOKUP_NO_MATCH_NOTE = (
    "知识库里没有和这次 query 对得上的条目(index 是目录, 可以换个说法或挑 key 再查一次)。这个知识点查不到就别编: "
    "写成提问或一般讨论, 用户手边有资料可以请他贴过来。")
INDEX_NOTE = "index 是这个项目订的知识库的目录(条目太多时只列一部分, count 是总数)。要用哪条带 query 或 keys 再查一次。"
NOT_SUBSCRIBED_NOTE = "这个项目没有订行业知识库。专业知识照常只用用户给的资料, 别编; 要订找负责人。"
OFF_NOTE = "行业知识库还没对写手打开。专业知识照常只用用户给的资料, 别编。"
UNAVAILABLE_NOTE = "这次没读到行业知识库, 照常写: 专业知识只用用户给的资料, 别编。"
# open_project / comments_for 的 knowledge_gap(gap_notice): *_MSG 是念给写手的, *_ACTION 是给模型的
GAP_UNREVIEWED_MSG = "行业知识：{packs}{n} 条还没人核，这个项目现在用不上。运营在面板「行业知识」里核过就能用。"
GAP_PARTLY_MSG = "行业知识：{packs}还有 {n} 条没人核，现在只用核过的 {ok} 条。"
GAP_NOT_SUBSCRIBED_MSG = "行业知识：这个项目一条都没有，现在用不上。要用，请运营在面板「行业知识」里给它订上。"
GAP_EMPTY_MSG = "行业知识：这个项目订的包里没有能用的，现在用不上。要用，请运营在面板「行业知识」里补上。"
_GAP_SAY = "把 message 原样放进开场(edit_digest 之后), 同一个对话只放一次, 然后照常写、不用等; 写到专业知识(规定、数字、区别)"
_GAP_ONLY = "只用用户给的资料, 别编。"
_GAP_LOOKUP = "先调 domain_knowledge 查, 只用查到的和用户给的资料, 别编。"
GAP_ACTION = _GAP_SAY + _GAP_ONLY
GAP_PARTLY_ACTION = _GAP_SAY + _GAP_LOOKUP
# 写评论那边(2026-12-24): 写评论不用先开项目, 所以回包里也带; 一场里写好几条帖子的评论只念一次
_GAP_SAY_COMMENTS = ("把 message 原样放在回复开头(评论的代码块外面), 这个对话里放过就不再放, 然后照常写、不用等; "
                     "写到专业知识(规定、数字、区别)")
GAP_COMMENTS_ACTION = _GAP_SAY_COMMENTS + _GAP_ONLY
GAP_COMMENTS_PARTLY_ACTION = _GAP_SAY_COMMENTS + _GAP_LOOKUP


def knowledge_on() -> bool:
    """三个出口的开关, **默认关**: 条目核过、负责人看过以后设 =1 部署一次。"""
    return (os.environ.get(KNOWLEDGE_ENV) or "0").strip().lower() not in ("0", "false", "off", "no")


# ══════════════════════════════════════════════════════════════════════
# 条目: 校验
# ══════════════════════════════════════════════════════════════════════

def _text_problems(path: str, value, cap: int, *, required: bool = False) -> list[str]:
    if value is None or value == "":
        return [f"{path}:missing"] if required else []
    if not isinstance(value, str):
        return [f"{path}:not_text"]
    out = []
    if required and not value.strip():
        out.append(f"{path}:missing")
    if len(value) > cap:
        out.append(f"{path}:too_long({len(value)}>{cap})")
    if _ctx._bad_char(value) or "\n" in value or "\r" in value:
        out.append(f"{path}:control_char")
    if _ctx._suspect(value):
        out.append(f"{path}:suspect")
    return out


def validate_pack(pack) -> list[str]:
    """包头: ``{"pack", "title", "facets"}``。问题清单只有字段路径和固定的词。"""
    if not isinstance(pack, dict):
        return ["pack:not_object"]
    out = []
    pid = pack.get("pack")
    if not isinstance(pid, str) or not PACK_RE.match(pid):
        out.append("pack.pack:bad_id")
    out += _text_problems("pack.title", pack.get("title"), PACK_TITLE_MAX, required=True)
    facets = pack.get("facets")
    if not isinstance(facets, list):
        return out + ["pack.facets:not_list"]
    if len(facets) > FACETS_MAX:
        out.append(f"pack.facets:too_many({len(facets)}>{FACETS_MAX})")
    for i, f in enumerate(facets):
        out += _text_problems(f"pack.facets[{i}]", f, FACET_MAX, required=True)
        if isinstance(f, str) and (_LIST_SEP.search(f) or re.search(r"[=＝]", f)):
            out.append(f"pack.facets[{i}]:has_separator")
    if len(set(facets)) != len(facets):
        out.append("pack.facets:duplicate")
    return out


def validate_entry(entry, facets: list[str] | tuple = ()) -> list[str]:
    """一条。问题清单形如 ``demo.alpha.points[2]:too_long(181>160)``; 空清单才算合格。**从不抛**。"""
    try:
        return _validate_entry(entry, list(facets or ()))
    except Exception as exc:                            # noqa: BLE001 — 外面来的数据, 校验自己出意外也只当不合格
        logger.warning("knowledge entry validate failed (%s)", type(exc).__name__)
        return ["entry:malformed"]


def _validate_entry(entry, facets: list[str]) -> list[str]:
    if not isinstance(entry, dict):
        return ["entry:not_object"]
    key = entry.get("key")
    if not isinstance(key, str) or not KEY_RE.match(key):
        return ["entry.key:bad_key"]
    p = key
    out = _text_problems(f"{p}.title", entry.get("title"), TITLE_MAX, required=True)
    if entry.get("kind") not in KINDS:
        out.append(f"{p}.kind:not_in_set")
    tags = entry.get("tags") or {}
    if not isinstance(tags, dict):
        out.append(f"{p}.tags:not_object")
    else:
        for k, v in tags.items():
            if k not in facets:
                out.append(f"{p}.tags:undeclared_facet")
            out += _text_problems(f"{p}.tags.{k}", v, TAG_VALUE_MAX)
            if isinstance(v, str) and re.search(r"[；;=]", v):
                out.append(f"{p}.tags.{k}:has_separator")
    aliases = entry.get("aliases")
    if not isinstance(aliases, list) or not aliases:
        out.append(f"{p}.aliases:missing")
    else:
        if len(aliases) > ALIASES_MAX:
            out.append(f"{p}.aliases:too_many({len(aliases)}>{ALIASES_MAX})")
        for i, a in enumerate(aliases):
            out += _text_problems(f"{p}.aliases[{i}]", a, ALIAS_MAX, required=True)
            if isinstance(a, str) and _LIST_SEP.search(a):
                out.append(f"{p}.aliases[{i}]:has_separator")    # 模板里别名用顿号 / 逗号分开, 别名里有就读不回来
        normed = [_norm(a) for a in aliases if isinstance(a, str)]
        if len(set(normed)) != len(normed):
            out.append(f"{p}.aliases:duplicate")
    points = entry.get("points")
    if not isinstance(points, list) or not points:
        out.append(f"{p}.points:missing")
    else:
        if len(points) > POINTS_MAX:
            out.append(f"{p}.points:too_many({len(points)}>{POINTS_MAX})")
        for i, pt in enumerate(points):
            out += _text_problems(f"{p}.points[{i}]", pt, POINT_MAX, required=True)
    out += _text_problems(f"{p}.caution", entry.get("caution"), CAUTION_MAX)
    sources = entry.get("sources") or []
    if not isinstance(sources, list):
        out.append(f"{p}.sources:not_list")
        sources = []
    if len(sources) > SOURCES_MAX:
        out.append(f"{p}.sources:too_many({len(sources)}>{SOURCES_MAX})")
    for i, s in enumerate(sources):
        if not isinstance(s, dict):
            out.append(f"{p}.sources[{i}]:not_object")
            continue
        out += _text_problems(f"{p}.sources[{i}].name", s.get("name"), SOURCE_NAME_MAX, required=True)
        if isinstance(s.get("name"), str) and _SRC_SEP.search(s["name"]):
            out.append(f"{p}.sources[{i}].name:has_separator")
        url = s.get("url") or ""
        out += _text_problems(f"{p}.sources[{i}].url", url, SOURCE_URL_MAX)
        if url and (not isinstance(url, str) or not url.startswith("https://") or " " in url):
            out.append(f"{p}.sources[{i}].url:not_https")
        out += _text_problems(f"{p}.sources[{i}].quote", s.get("quote"), SOURCE_QUOTE_MAX)
    sayable = entry.get("sayable")
    if sayable not in ("yes", "careful"):
        out.append(f"{p}.sayable:not_in_set")
    elif sayable == "yes" and not sources:
        out.append(f"{p}.sources:required_for_yes")       # 能直接说的(官方规定、数字)要说得出从哪来
    as_of = entry.get("as_of")
    if not isinstance(as_of, str) or not AS_OF_RE.match(as_of):
        out.append(f"{p}.as_of:bad_format")
    status = entry.get("status")
    if status not in STATUSES:
        out.append(f"{p}.status:not_in_set")
    out += _text_problems(f"{p}.reviewed_by", entry.get("reviewed_by"), REVIEWER_MAX)
    if status == "reviewed" and not (entry.get("reviewed_by") or "").strip():
        out.append(f"{p}.reviewed_by:required_for_reviewed")
    return out


def validate_all(pack, entries) -> list[str]:
    """包头 + 全部条目 + 包内 key 不重复 + 条数上限。"""
    out = validate_pack(pack)
    facets = pack.get("facets") if isinstance(pack, dict) and isinstance(pack.get("facets"), list) else []
    if not isinstance(entries, list):
        return out + ["entries:not_list"]
    if len(entries) > PACK_ENTRIES_MAX:
        out.append(f"entries:too_many({len(entries)}>{PACK_ENTRIES_MAX})")
    seen = set()
    for e in entries:
        out += validate_entry(e, facets)
        key = e.get("key") if isinstance(e, dict) else None
        if isinstance(key, str):
            if key in seen:
                out.append(f"{key}:duplicate_key")
            seen.add(key)
    return out


def entry_sha(entry: dict) -> str:
    """条目内容的指纹(导入时没变就不写、不升 revision)。"""
    body = {k: entry.get(k) for k in ("key", "title", "kind", "tags", "aliases", "points", "caution", "sources",
                                      "sayable", "as_of", "status", "reviewed_by")}
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


# ══════════════════════════════════════════════════════════════════════
# 导入格式: Markdown 模板
# ══════════════════════════════════════════════════════════════════════

_COLON = r"\s*[：:]\s*"
_PACK_HEAD = re.compile(r"^#\s*知识包\s+(\S+?)" + _COLON + r"(.+)$")
_ENTRY_HEAD = re.compile(r"^##\s+(\S+?)" + _COLON + r"(.+)$")
_FIELD = re.compile(r"^([^\s：:#>\-*•·]{1,6})" + _COLON + r"(.*)$")
_BULLET = re.compile(r"^\s*[-*•·]\s+(.*)$")
_LIST_SEP = re.compile(r"[、,，;；]")
_SRC_SEP = re.compile(r"\s*[｜|]\s*")
FIELDS = {"类型": "kind", "标签": "tags", "别名": "aliases", "要点": "points", "注意": "caution", "出处": "sources",
          "说法": "sayable", "版本": "as_of", "状态": "status", "核对人": "reviewed_by"}
QUOTE_FIELD = "原文"               # 跟在一行「出处」后面: 那个出处的 quote
_FIELD_ORDER = ("类型", "标签", "别名", "要点", "注意", "出处", "说法", "版本", "状态", "核对人")


def _split_list(value: str) -> list[str]:
    return [x.strip() for x in _LIST_SEP.split(value or "") if x.strip()]


def parse_markdown(text: str) -> tuple[dict | None, list[dict], list[str]]:
    """模板文本 → ``(包头, 条目, 问题清单)``。问题清单写行号或条目 key 和固定的词; 有问题时调用方一条都不导。

    读法(``docs/knowledge-pack-template.md``): 第一行 ``# 知识包 <代号>：<名字>``, 接着 ``标签维度：A、B``; 每条以
    ``## <key>：<标题>`` 开头, 下面一行一个字段(中英文冒号都认), ``要点：`` 下面一行一条 ``- …``, ``出处：`` 可以写几行
    (``名字｜https://…``), 紧跟着的 ``原文：`` 是这个出处的原文摘录(可以没有)。空行、``>`` 开头的说明行、``<!-- -->``
    注释行不算。"""
    problems: list[str] = []
    pack: dict | None = None
    entries: list[dict] = []
    cur: dict | None = None
    seen_fields: set[str] = set()
    in_points = False
    in_comment = False
    for no, raw in enumerate((text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"), start=1):
        line = raw.rstrip()
        stripped = line.strip()
        if in_comment:
            in_comment = "-->" not in stripped
            continue
        if stripped.startswith("<!--"):
            in_comment = "-->" not in stripped
            continue
        if not stripped or stripped.startswith(">"):
            continue
        m = _PACK_HEAD.match(stripped)
        if m:
            if pack is not None or entries:
                problems.append(f"第{no}行:pack_header_not_first")
                continue
            pack = {"pack": m.group(1), "title": m.group(2).strip(), "facets": []}
            continue
        m = _ENTRY_HEAD.match(stripped)
        if m:
            if pack is None:
                problems.append(f"第{no}行:missing_pack_header")
                pack = {"pack": "", "title": "", "facets": []}
            cur = {"key": m.group(1), "title": m.group(2).strip(), "kind": "", "tags": {}, "aliases": [],
                   "points": [], "caution": "", "sources": [], "sayable": "", "as_of": "", "status": "",
                   "reviewed_by": ""}
            entries.append(cur)
            seen_fields, in_points = set(), False
            continue
        b = _BULLET.match(line)
        if b and cur is not None and in_points:
            cur["points"].append(b.group(1).strip())
            continue
        m = _FIELD.match(stripped)
        if m and cur is None and m.group(1) == "标签维度":
            if pack is None:
                problems.append(f"第{no}行:missing_pack_header")
                continue
            pack["facets"] = _split_list(m.group(2))
            continue
        if m and cur is not None and m.group(1) == QUOTE_FIELD:
            in_points = False
            if not cur["sources"] or "quote" in cur["sources"][-1]:
                problems.append(f"{cur['key']}.sources:quote_without_source(第{no}行)")
            elif m.group(2).strip():
                cur["sources"][-1]["quote"] = m.group(2).strip()
            continue
        if m and cur is not None and m.group(1) in FIELDS:
            name, value = m.group(1), m.group(2).strip()
            in_points = name == "要点"
            if name in seen_fields and name != "出处":
                problems.append(f"{cur['key']}.{FIELDS[name]}:repeated(第{no}行)")
                continue
            seen_fields.add(name)
            if name == "要点":
                if value:
                    cur["points"].append(value)
            elif name == "标签":
                for part in re.split(r"[；;]", value):
                    if not part.strip():
                        continue
                    k, sep, v = part.partition("=")
                    if not sep:
                        problems.append(f"{cur['key']}.tags:bad_format(第{no}行)")
                        continue
                    cur["tags"][k.strip()] = v.strip()
            elif name == "别名":
                cur["aliases"] = _split_list(value)
            elif name == "出处":
                if value:
                    parts = _SRC_SEP.split(value, maxsplit=1)
                    cur["sources"].append({"name": parts[0].strip(), "url": (parts[1].strip() if len(parts) > 1 else "")})
            elif name == "说法":
                cur["sayable"] = SAYABLE_WORDS.get(value, value)
            elif name == "状态":
                cur["status"] = STATUS_WORDS.get(value, value)
            else:
                cur[FIELDS[name]] = value
            continue
        problems.append(f"第{no}行:unrecognized_line")
    if pack is None:
        problems.append("missing_pack_header")
        return None, entries, problems
    return pack, entries, problems + validate_all(pack, entries)


def dump_markdown(pack: dict, entries: list[dict]) -> str:
    """包头 + 条目 → 模板文本(``parse_markdown`` 读回来一字不差)。``knowledge-export`` 用: 导出来改、改完再导入。"""
    lines = [f"# 知识包 {pack.get('pack', '')}：{pack.get('title', '')}",
             f"标签维度：{'、'.join(pack.get('facets') or [])}", ""]
    for e in entries:
        lines.append(f"## {e.get('key', '')}：{e.get('title', '')}")
        lines.append(f"类型：{e.get('kind', '')}")
        tags = e.get("tags") or {}
        if tags:
            lines.append("标签：" + "；".join(f"{k}={v}" for k, v in tags.items()))
        lines.append("别名：" + "、".join(e.get("aliases") or []))
        lines.append("要点：")
        lines += [f"- {pt}" for pt in e.get("points") or []]
        if e.get("caution"):
            lines.append(f"注意：{e['caution']}")
        for s in e.get("sources") or []:
            lines.append(f"出处：{s.get('name', '')}" + (f"｜{s['url']}" if s.get("url") else ""))
            if s.get("quote"):
                lines.append(f"{QUOTE_FIELD}：{s['quote']}")
        lines.append(f"说法：{_WORD_OF_SAYABLE.get(e.get('sayable'), e.get('sayable') or '')}")
        lines.append(f"版本：{e.get('as_of', '')}")
        lines.append(f"状态：{_WORD_OF_STATUS.get(e.get('status'), e.get('status') or '')}")
        lines.append(f"核对人：{e.get('reviewed_by') or ''}")
        lines.append("")
    return "\n".join(lines)


# ══════════════════════════════════════════════════════════════════════
# 匹配: 按别名和标签找字, 不调模型
# ══════════════════════════════════════════════════════════════════════

_ASCII_TERM = re.compile(r"^[a-z0-9][a-z0-9 .+#&/-]*$")
_KIND_RANK = {k: i for i, k in enumerate(("分寸", "误区", "规则", "决策", "对比", "数据", "方法", "概念", "场景"))}


def _norm(s) -> str:
    """NFKC、小写、空白压成一个空格。"""
    flat = "".join(ch for ch in unicodedata.normalize("NFKC", str(s or ""))
                   if unicodedata.category(ch) not in _ctx._BAD_CATEGORIES or ch in "\t\n")
    return " ".join(flat.lower().split())


class _Term(NamedTuple):
    pattern: re.Pattern | None    # 纯 ASCII 的词要整词(前后不是字母数字)
    text: str
    nospace: str
    weight: float
    alias: bool


def _terms_of(entry: dict) -> list[_Term]:
    out, seen = [], set()
    for raw, alias in ([(a, True) for a in entry.get("aliases") or []]
                       + [(v, False) for v in (entry.get("tags") or {}).values()]):
        n = _norm(raw)
        if not n or n in seen or (not alias and len(n) < 2):
            continue
        seen.add(n)
        nospace = n.replace(" ", "")
        pattern = None
        if _ASCII_TERM.match(n):
            pattern = re.compile(r"(?<![a-z0-9])" + r"\s?".join(re.escape(w) for w in n.split(" ")) + r"(?![a-z0-9])")
        weight = (2.0 + min(len(nospace), 10) * 0.3) if alias else 0.6
        out.append(_Term(pattern, n, nospace, weight, alias))
    return out


def _hit(term: _Term, text: str, nospace: str) -> bool:
    if term.pattern is not None:
        return bool(term.pattern.search(text))
    return term.text in text or term.nospace in nospace


class Index:
    """一组条目的匹配索引(条目读回来以后建一次, 跟着备忘一起记)。"""

    def __init__(self, entries: list[dict]):
        self.entries = list(entries)
        self._terms = [_terms_of(e) for e in self.entries]

    def match(self, text: str, limit: int) -> list[dict]:
        """和 ``text`` 对得上的条目, 分高的在前。至少一个别名对上才算(只对上标签的不算: 标签是大类,
        一对就是一大片)。同分按类型(分寸、误区排前)和 key 排, 结果是确定的。"""
        t = _norm(text)[:QUERY_MAX * 4]
        if not t:
            return []
        ns = t.replace(" ", "")
        scored = []
        for e, terms in zip(self.entries, self._terms):
            hits = [term for term in terms if _hit(term, t, ns)]
            if not any(h.alias for h in hits):
                continue
            score = sum(h.weight for h in hits)
            scored.append((-score, _KIND_RANK.get(e.get("kind"), 99), str(e.get("key")), e))
        scored.sort(key=lambda x: x[:3])
        return [x[3] for x in scored[:max(0, limit)]]

    def by_keys(self, keys: list[str]) -> list[dict]:
        want = [k for k in keys if isinstance(k, str)]
        found = {e.get("key"): e for e in self.entries}
        return [found[k] for k in want if k in found]


# ══════════════════════════════════════════════════════════════════════
# 渲染: 按出口的预算放
# ══════════════════════════════════════════════════════════════════════

def _size(obj) -> int:
    return len(json.dumps(obj, ensure_ascii=False, indent=2))


def entry_view(entry: dict, *, pack_title: str = "") -> dict:
    """给写手模型看的一条: ``{key, title, kind, tags?, points, caution?, careful?, as_of}``。出处不给(模型用不上, 占地方);
    核对人不给。"""
    view = {"key": entry.get("key"), "title": entry.get("title"), "kind": entry.get("kind")}
    tag_text = " · ".join(v for v in [pack_title] + [str(v) for v in (entry.get("tags") or {}).values()] if v)
    if tag_text:
        view["tags"] = tag_text
    view["points"] = list(entry.get("points") or [])
    if entry.get("caution"):
        view["caution"] = entry["caution"]
    if entry.get("sayable") == "careful":
        view["careful"] = True
    view["as_of"] = entry.get("as_of")
    return view


def fit_views(entries: list[tuple[dict, str]], *, budget: int, max_entries: int, frame: dict | None = None) -> list[dict]:
    """按先后往里放, 整块(``frame`` 加上 entries)量出来不超过 ``budget``: 放不下的那条先少放后面的要点(至少留一条),
    一条都放不下就停。``entries`` 是 ``(条目, 包名)``。"""
    views: list[dict] = []
    base = dict(frame or {})
    for entry, pack_title in entries[:max(0, max_entries)]:
        v = entry_view(entry, pack_title=pack_title)
        while True:
            if _size({**base, "entries": views + [v]}) <= budget:
                views.append(v)
                break
            if len(v["points"]) > 1:
                v["points"] = v["points"][:-1]
                continue
            if "caution" in v:
                del v["caution"]
                continue
            return views
    return views


def index_view(packs: list[tuple[str, str, list[dict]]], *, budget: int = INDEX_BUDGET) -> list[dict]:
    """目录: 每个包 ``{pack, title, count, entries: ["key：标题", …]}``, 放不下的条目不列(count 照实)。"""
    out = [{"pack": pid, "title": title, "count": len(entries), "entries": []} for pid, title, entries in packs]
    pos = 0
    while True:
        progressed = False
        for i, (_, _, entries) in enumerate(packs):
            if pos < len(entries):
                e = entries[pos]
                out[i]["entries"].append(f"{e.get('key')}：{e.get('title')}")
                if _size(out) > budget:
                    out[i]["entries"].pop()
                    return out
                progressed = True
        if not progressed:
            return out
        pos += 1


# ══════════════════════════════════════════════════════════════════════
# 项目订了哪几个包
# ══════════════════════════════════════════════════════════════════════

def _packs_if_readable(project: dict | None) -> list[str] | None:
    """同 ``project_packs``, 只是 ``default_params`` 读不出来回 None(记一行警告): 「没读到」和「没订」是两回事, ``gap_notice``
    要分开。"""
    from . import delivery
    try:
        params = delivery.parse_params((project or {}).get("default_params"))
    except Exception as exc:                            # noqa: BLE001
        logger.warning("knowledge: default_params unreadable (%s)", type(exc).__name__)
        return None
    raw = params.get("knowledge_packs")
    if not isinstance(raw, list):
        return []
    out = []
    for p in raw:
        if isinstance(p, str) and PACK_RE.match(p) and p not in out:
            out.append(p)
    return out[:PROJECT_PACKS_MAX]


def project_packs(project: dict | None) -> list[str]:
    """``default_params.knowledge_packs`` 里的包代号(合格的、去重、最多 ``PROJECT_PACKS_MAX`` 个)。读不出来当没订(记一行警告)。"""
    return _packs_if_readable(project) or []


def with_packs(params: dict, packs: list[str]) -> dict:
    """``default_params`` 换上新的订阅(空列表就去掉这个键), 别的键原样。"""
    out = dict(params or {})
    if packs:
        out["knowledge_packs"] = list(packs)
    else:
        out.pop("knowledge_packs", None)
    return out


# ══════════════════════════════════════════════════════════════════════
# 库: autowriter.knowledge_packs / knowledge_entries(migrations/029)
# ══════════════════════════════════════════════════════════════════════

_READ_COLS = "entry_key, kind, title, body, revision"
_PAGE = 500


def table_missing(exc: Exception) -> bool:
    """029 没跑(点名这三张表的缺表报错)。别的缺表 / 权限 / 连接错误照旧当故障。"""
    msg = str(exc).lower()
    return (any(t in msg for t in (ENTRIES_TABLE, PACKS_TABLE, REVISIONS_TABLE))
            and ("pgrst205" in msg or "does not exist" in msg))


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def record_revisions(sb, rows: list[dict], action: str, by: str) -> None:
    """每改一次存一版进 ``knowledge_revisions``(只追加): ``rows`` 是刚写进条目表的那几行(要有 pack / entry_key / revision /
    status / kind / title / body)。**不抛**: 存版本没成不挡这次改动(条目已经写好了), 只记一行警告(异常类型)。"""
    hist = [{"pack": r["pack"], "entry_key": r["entry_key"], "revision": int(r["revision"]), "action": action,
             "status": r["status"], "kind": r["kind"], "title": r["title"], "body": r.get("body") or {},
             "by_name": (by or "")[:REVIEWER_MAX]} for r in rows]
    try:
        for i in range(0, len(hist), 100):
            sb.table(REVISIONS_TABLE).insert(hist[i:i + 100]).execute()
    except Exception as exc:                            # noqa: BLE001
        logger.warning("knowledge revisions not recorded n=%d (%s)", len(hist), type(exc).__name__)


def _row_to_entry(row: dict) -> dict:
    body = row.get("body") if isinstance(row.get("body"), dict) else {}
    return {"key": row.get("entry_key"), "title": row.get("title"), "kind": row.get("kind"),
            "tags": body.get("tags") or {}, "aliases": body.get("aliases") or [], "points": body.get("points") or [],
            "caution": body.get("caution") or "", "sources": body.get("sources") or [],
            "sayable": body.get("sayable"), "as_of": body.get("as_of") or "", "status": row.get("status") or "reviewed",
            "reviewed_by": body.get("reviewed_by") or "", "revision": row.get("revision")}


def _entry_to_body(entry: dict) -> dict:
    return {k: entry.get(k) for k in ("tags", "aliases", "points", "caution", "sources", "sayable", "as_of",
                                      "reviewed_by")}


def read_pack(sb, pack: str) -> dict | None:
    rows = (sb.table(PACKS_TABLE).select("pack, title, facets").eq("pack", pack).limit(1).execute()).data or []
    if not rows:
        return None
    r = rows[0]
    return {"pack": r.get("pack"), "title": r.get("title") or "", "facets": r.get("facets") or []}


def read_entries(sb, pack: str, *, statuses: tuple = ("reviewed",)) -> list[dict]:
    """一个包里这几种状态的条目, 按 key 排, 翻页读完。异常原样上抛(缺表由调用方用 table_missing 认)。"""
    out: list[dict] = []
    off = 0
    while True:
        q = sb.table(ENTRIES_TABLE).select(_READ_COLS + ", status").eq("pack", pack)
        q = q.in_("status", list(statuses))
        rows = (q.order("entry_key").range(off, off + _PAGE - 1).execute()).data or []
        out += [_row_to_entry(r) for r in rows]
        if len(rows) < _PAGE:
            return out
        off += len(rows)


def read_import_state(sb, pack: str) -> dict[str, dict]:
    """导入前读一遍: ``{key: {"sha", "revision", "status", "reviewed_at", "retired_at"}}``(全部状态)。"""
    out: dict[str, dict] = {}
    off = 0
    while True:
        rows = (sb.table(ENTRIES_TABLE).select("entry_key, sha, revision, status, reviewed_at, retired_at")
                .eq("pack", pack).order("entry_key").range(off, off + _PAGE - 1).execute()).data or []
        for r in rows:
            out[r.get("entry_key")] = {"sha": r.get("sha"), "revision": r.get("revision") or 0, "status": r.get("status"),
                                       "reviewed_at": r.get("reviewed_at"), "retired_at": r.get("retired_at")}
        if len(rows) < _PAGE:
            return out
        off += len(rows)


def import_pack(sb, pack: dict, entries: list[dict], *, dry_run: bool = False, by: str = IMPORT_BY) -> dict:
    """把一份校验过的包写进库: 包头 upsert; 每条按 (pack, key) 新建或更新(内容指纹没变就不写、不升 revision)。
    文件里没有、库里有的条目**不动**(要退用 ``retire_entry``)。回计数 ``{"new", "changed", "same", "absent",
    "by_status": {...}}``。调用方先 ``validate_all`` 过了才调。``by`` 记进 created_by(新建的) / updated_by 和版本表。"""
    state = read_import_state(sb, pack["pack"])
    now = utc_now()
    by = (by or IMPORT_BY)[:REVIEWER_MAX]
    tally = {"new": 0, "changed": 0, "same": 0, "absent": 0, "by_status": {s: 0 for s in STATUSES}}
    writes = []
    for e in entries:
        sha = entry_sha(e)
        tally["by_status"][e["status"]] += 1
        old = state.get(e["key"]) or {}
        if old and old.get("sha") == sha:
            tally["same"] += 1
            continue
        tally["changed" if old else "new"] += 1
        # 一批里每一行的键要一样(PostgREST 的批量写按同一组列): 两个时刻都带上, 没换状态就照旧
        writes.append({"pack": pack["pack"], "entry_key": e["key"], "status": e["status"], "kind": e["kind"],
                       "title": e["title"], "body": _entry_to_body(e), "sha": sha,
                       "revision": int(old.get("revision") or 0) + 1, "updated_at": now, "updated_by": by,
                       "reviewed_at": (now if e["status"] == "reviewed" and old.get("status") != "reviewed"
                                       else old.get("reviewed_at")),
                       "retired_at": (now if e["status"] == "retired" and old.get("status") != "retired"
                                      else old.get("retired_at") if e["status"] == "retired" else None)})
    keys = {e["key"] for e in entries}
    tally["absent"] = sum(1 for k in state if k not in keys)
    if dry_run:
        return tally
    sb.table(PACKS_TABLE).upsert({"pack": pack["pack"], "title": pack["title"], "facets": list(pack["facets"]),
                                  "updated_at": now, "updated_by": by}, on_conflict="pack").execute()
    # 新建的另带 created_by, 改的不带(带了就把原来谁建的盖掉); 两种分开写, 一批里每一行的键一样
    fresh = [dict(w, created_by=by) for w in writes if w["entry_key"] not in state]
    changed = [w for w in writes if w["entry_key"] in state]
    for batch in (fresh, changed):
        for i in range(0, len(batch), 100):
            sb.table(ENTRIES_TABLE).upsert(batch[i:i + 100], on_conflict="pack,entry_key").execute()
    record_revisions(sb, writes, "import", by)
    forget(pack["pack"])
    return tally


def duplicate_key(exc: Exception) -> bool:
    """唯一约束撞了(23505)。"""
    msg = str(exc)
    return "23505" in msg or "duplicate key" in msg.lower()


ADD_DRAFTS_PROBLEMS_SHOWN = 20


def add_drafts(sb, pack: str, entries: list, *, by: str = DRAFT_BY) -> dict:
    """往一个**已有的**包里添**新的待核**条目(自动起草用, D-238 续 12-18: 「运营是核实以及补充」)。和 ``import_pack`` 不同:

      · 只插库里**没有**的 key; 包里已有的 key(哪怕内容不同、哪怕已退役)一律跳过, **从不改已有的条目**;
      · **不碰包头**(名字、标签维度), 标签只能用包里已有的维度;
      · 一律存成**待核**、不带核对人(不管交来的写的是什么): 写手看不到, 有人在面板上核过才给;
      · 不合格的(``validate_entry``)跳过, 超过包上限(``PACK_ENTRIES_MAX``)的跳过;
      · 每插一条记一版(动作 ``import``, 名字 ``by``)。

    回 ``{"added", "existing", "invalid", "over_cap", "keys": [插进去的 key], "problems": [前几条问题]}``; problems 只有
    字段路径和固定的词, 没有条目原文。包不在抛 ``LookupError``; 别的读写错误原样上抛(缺表用 ``table_missing`` 认)。"""
    head = read_pack(sb, pack)
    if head is None:
        raise LookupError(pack)
    facets = head.get("facets") or []
    state = read_import_state(sb, pack)
    room = max(0, PACK_ENTRIES_MAX - len(state))
    by = (by or DRAFT_BY)[:REVIEWER_MAX]
    now = utc_now()
    tally: dict = {"added": 0, "existing": 0, "invalid": 0, "over_cap": 0, "keys": [], "problems": []}
    rows: list[dict] = []
    for raw in entries if isinstance(entries, list) else []:
        e = dict(raw, status="draft", reviewed_by="") if isinstance(raw, dict) else raw
        problems = validate_entry(e, facets)
        if problems:
            tally["invalid"] += 1
            tally["problems"] += problems[:3]
            continue
        if e["key"] in state or any(r["entry_key"] == e["key"] for r in rows):
            tally["existing"] += 1
            continue
        if len(rows) >= room:
            tally["over_cap"] += 1
            continue
        rows.append({"pack": pack, "entry_key": e["key"], "status": "draft", "kind": e["kind"], "title": e["title"],
                     "body": _entry_to_body(e), "sha": entry_sha(e), "revision": 1, "created_by": by,
                     "updated_by": by, "updated_at": now, "reviewed_at": None, "retired_at": None})
    tally["problems"] = tally["problems"][:ADD_DRAFTS_PROBLEMS_SHOWN]
    written: list[dict] = []
    for i in range(0, len(rows), 100):
        batch = rows[i:i + 100]
        try:
            sb.table(ENTRIES_TABLE).insert(batch).execute()
            written += batch
        except Exception as exc:
            if not duplicate_key(exc):
                raise
            for row in batch:                           # 前后脚有人建了同一个 key: 一条一条插, 撞上的算已有
                try:
                    sb.table(ENTRIES_TABLE).insert(row).execute()
                    written.append(row)
                except Exception as one:
                    if not duplicate_key(one):
                        raise
                    tally["existing"] += 1
    if written:
        record_revisions(sb, written, "import", by)
        forget(pack)
    tally["added"] = len(written)
    tally["keys"] = [r["entry_key"] for r in written]
    return tally


def retire_entry(sb, pack: str, key: str, *, by: str = IMPORT_BY) -> bool:
    """退掉一条(不删; 写手模型以后看不到), 升一版、记一版。回改没改到。面板上退役走 knowledge_ops.set_status(带版本号)。"""
    now = utc_now()
    rows = (sb.table(ENTRIES_TABLE).select("entry_key, status, kind, title, body, revision")
            .eq("pack", pack).eq("entry_key", key).limit(1).execute()).data or []
    if not rows or rows[0].get("status") == "retired":
        return False
    old = rows[0]
    rev = int(old.get("revision") or 0)
    entry = dict(_row_to_entry(old), status="retired")
    by = (by or IMPORT_BY)[:REVIEWER_MAX]
    done = (sb.table(ENTRIES_TABLE).update({"status": "retired", "retired_at": now, "updated_at": now, "updated_by": by,
                                            "revision": rev + 1, "sha": entry_sha(entry)})
            .eq("pack", pack).eq("entry_key", key).eq("revision", rev).execute()).data or []
    forget(pack)
    if done:
        record_revisions(sb, [{"pack": pack, "entry_key": key, "revision": rev + 1, "status": "retired",
                               "kind": old.get("kind"), "title": old.get("title"), "body": old.get("body") or {}}],
                         "status", by)
    return bool(done)


def counts(sb, pack: str | None = None) -> list[dict]:
    """``[{"pack", "title", "by_status": {...}, "by_kind": {...}}]``(只有计数; knowledge-list 用)。"""
    packs = (sb.table(PACKS_TABLE).select("pack, title").order("pack").execute()).data or []
    out = []
    for p in packs:
        if pack and p.get("pack") != pack:
            continue
        rows = read_entries(sb, p["pack"], statuses=STATUSES)
        by_status = {s: 0 for s in STATUSES}
        by_kind: dict[str, int] = {}
        for r in rows:
            by_status[r.get("status") or "reviewed"] = by_status.get(r.get("status") or "reviewed", 0) + 1
            if r.get("status") == "reviewed":
                by_kind[r.get("kind")] = by_kind.get(r.get("kind"), 0) + 1
        out.append({"pack": p["pack"], "title": p.get("title") or "", "by_status": by_status, "by_kind": by_kind})
    return out


# ── 备忘: 每个包核过的条目 + 索引、待核的条数, 记 MEMO_TTL_SEC(包不存在也记) ──────────────────────
class _Pack(NamedTuple):
    title: str
    index: Index      # 只有核过、而且校验合格的(写手看得到的)
    waiting: int      # 待核的有几条。只留个数, 内容不留


_memo_lock = threading.Lock()
_memo: dict[str, tuple[float, _Pack | None]] = {}


def forget(pack: str | None = None) -> None:
    with _memo_lock:
        if pack is None:
            _memo.clear()
        else:
            _memo.pop(pack, None)


def _pack_index(sb, pack: str) -> _Pack | None:
    """这个包: 包名、核过的条目的索引、待核几条; 包不存在回 None。核过的和待核的一次读回来。读挂了原样上抛(不进备忘)。"""
    now = time.monotonic()
    with _memo_lock:
        hit = _memo.get(pack)
    if hit is not None and now - hit[0] <= MEMO_TTL_SEC:
        return hit[1]
    head = read_pack(sb, pack)
    got = None
    if head is not None:
        rows = read_entries(sb, pack, statuses=("reviewed", "draft"))
        shown = [e for e in rows if e["status"] == "reviewed" and not validate_entry(e, head.get("facets") or [])]
        got = _Pack(head.get("title") or pack, Index(shown), sum(1 for e in rows if e["status"] == "draft"))
    with _memo_lock:
        _memo[pack] = (now, got)
    return got


def _indexes(sb, project: dict) -> list[tuple[str, str, Index]]:
    out = []
    for pack in project_packs(project):
        got = _pack_index(sb, pack)
        if got is not None and got.index.entries:
            out.append((pack, got.title, got.index))
    return out


# ══════════════════════════════════════════════════════════════════════
# 三个出口(core / tools 调; 开关关着、没订包时一律 None / 不读库, 没订包时只有 gap_notice 说一句)
# ══════════════════════════════════════════════════════════════════════

def _merged_match(indexes, text: str, limit: int) -> list[tuple[dict, str]]:
    """几个包各自对上的合在一起, 按各自的先后轮流取(一个包不会把别的包挤没)。"""
    lists = [[(e, title) for e in idx.match(text, limit)] for _, title, idx in indexes]
    out: list[tuple[dict, str]] = []
    pos = 0
    while len(out) < limit and any(pos < len(lst) for lst in lists):
        for lst in lists:
            if pos < len(lst) and len(out) < limit:
                out.append(lst[pos])
        pos += 1
    return out


def comment_block(sb, project: dict | None, text: str) -> dict | None:
    """``comments_for`` 回包里的 ``domain_knowledge``: 开关开着、项目订了包、帖子(标题 + 正文)对得上条目时
    ``{"packs": [包名], "entries": [...], "note"}``; 别的情况 None。**不抛**: 出了意外只记异常类型、回 None, 不碰写评论。"""
    if not knowledge_on() or not project_packs(project):
        return None
    try:
        indexes = _indexes(sb, project)
        if not indexes:
            return None
        matched = _merged_match(indexes, text, COMMENT_MAX_ENTRIES)
        if not matched:
            return None
        frame = {"packs": [t for _, t, _ in indexes], "note": COMMENT_NOTE}
        views = fit_views(matched, budget=COMMENT_BUDGET, max_entries=COMMENT_MAX_ENTRIES, frame=frame)
        if not views:
            return None
        return {"packs": frame["packs"], "entries": views, "note": COMMENT_NOTE}
    except Exception as exc:                            # noqa: BLE001 — 只是少一块素材, 不能碰写评论
        logger.warning("comments_for knowledge skipped (%s)", type(exc).__name__)
        return None


def brief_hint(sb, project: dict | None) -> dict | None:
    """``open_project`` 回包里的 ``knowledge``: 开关开着、项目订了包、包里有核过的条目时 ``{"packs": ["包名(N条)"],
    "note"}``; 别的情况 None。**不抛**。"""
    if not knowledge_on() or not project_packs(project):
        return None
    try:
        indexes = _indexes(sb, project)
        if not indexes:
            return None
        return {"packs": [f"{title}({len(idx.entries)}条)" for _, title, idx in indexes], "note": BRIEF_NOTE}
    except Exception as exc:                            # noqa: BLE001
        logger.warning("open_project knowledge hint skipped (%s)", type(exc).__name__)
        return None


def _pack_names(titles: list[str]) -> str:
    """一两个包点名, 再多只点第一个(开场只有一句, 不一个个念)。"""
    return "".join(f"「{t}」" for t in titles) if len(titles) <= 2 else f"「{titles[0]}」等 {len(titles)} 个包"


def gap_notice(sb, project: dict | None, *, comments: bool = False) -> dict | None:
    """``open_project`` 和 ``comments_for`` 回包里的 ``knowledge_gap``(2026-12-23 / 12-24): 行业知识这个项目用不上、或者还没核完时,
    念给写手的一句 ``{"status": "unreviewed" | "none", "message", "action"}``; 都核过了、开关关着回 None。``comments`` 只换
    ``action``(写评论没有开场, 放在回复开头), 念的那句一样。

    条数按写手看不看得到算: 核过、可是校验不合格的不算能用, 也不说成没人核。没订包时不读知识库; 订了的和 ``brief_hint`` 共用
    一份备忘。**没读到就不说**(项目行、``default_params``、知识库哪一样没读到都回 None), 不会把一次故障说成「一条都没有」。
    **不抛**。"""
    if not knowledge_on() or not project:
        return None
    only, partly = (GAP_COMMENTS_ACTION, GAP_COMMENTS_PARTLY_ACTION) if comments else (GAP_ACTION, GAP_PARTLY_ACTION)
    subscribed = _packs_if_readable(project)
    if subscribed is None:
        return None
    if not subscribed:
        return {"status": "none", "message": GAP_NOT_SUBSCRIBED_MSG, "action": only}
    try:
        packs = [p for p in (_pack_index(sb, pack) for pack in subscribed) if p is not None]
    except Exception as exc:                            # noqa: BLE001 — 只是少一句提醒
        logger.warning("knowledge gap skipped (%s)", type(exc).__name__)
        return None
    ok = sum(len(p.index.entries) for p in packs)
    names = [p.title for p in packs if p.waiting]
    n = sum(p.waiting for p in packs)
    if n and ok:
        return {"status": "unreviewed", "message": GAP_PARTLY_MSG.format(packs=_pack_names(names), n=n, ok=ok),
                "action": partly}
    if n:
        who = _pack_names(names) + ("共 " if len(names) > 1 else "")
        return {"status": "unreviewed", "message": GAP_UNREVIEWED_MSG.format(packs=who, n=n), "action": only}
    if ok:
        return None
    return {"status": "none", "message": GAP_EMPTY_MSG, "action": only}


def lookup(sb, project: dict | None, query: str = "", keys: list[str] | None = None) -> dict:
    """``domain_knowledge`` 工具。``status``: ok / index / no_match / not_subscribed / off / unavailable。**不抛**(读挂了回
    unavailable)。带 ``keys`` 时按 key 取(最多 ``KEYS_MAX`` 个); 带 ``query`` 时按字匹配; 都没有或没对上时给目录。"""
    if not knowledge_on():
        return {"status": "off", "note": OFF_NOTE}
    if not project_packs(project):
        return {"status": "not_subscribed", "note": NOT_SUBSCRIBED_NOTE}
    try:
        indexes = _indexes(sb, project)
    except Exception as exc:                            # noqa: BLE001
        logger.warning("domain_knowledge read failed (%s)", type(exc).__name__)
        return {"status": "unavailable", "note": UNAVAILABLE_NOTE}
    if not indexes:
        return {"status": "no_match", "index": [], "note": LOOKUP_NO_MATCH_NOTE}
    q = str(query or "")[:QUERY_MAX]
    want = [str(k) for k in (keys or []) if isinstance(k, str)][:KEYS_MAX]
    matched: list[tuple[dict, str]] = []
    if want:
        for _, title, idx in indexes:
            matched += [(e, title) for e in idx.by_keys(want)]
        order = {k: i for i, k in enumerate(want)}
        matched.sort(key=lambda x: order.get(x[0].get("key"), 99))
    if q.strip():
        seen = {e.get("key") for e, _ in matched}
        matched += [(e, t) for e, t in _merged_match(indexes, q, LOOKUP_MAX_ENTRIES) if e.get("key") not in seen]
    packs = [t for _, t, _ in indexes]
    if matched:
        frame = {"status": "ok", "packs": packs, "note": LOOKUP_NOTE}
        views = fit_views(matched, budget=LOOKUP_BUDGET, max_entries=LOOKUP_MAX_ENTRIES, frame=frame)
        if views:
            return {"status": "ok", "packs": packs, "entries": views, "note": LOOKUP_NOTE}
    index = index_view([(pid, title, idx.entries) for pid, title, idx in indexes])
    if not q.strip() and not want:
        return {"status": "index", "packs": packs, "index": index, "note": INDEX_NOTE}
    return {"status": "no_match", "packs": packs, "index": index, "note": LOOKUP_NO_MATCH_NOTE}
