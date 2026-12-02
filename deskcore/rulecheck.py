"""deskcore/rulecheck.py — 能用代码查的规则, 用代码查(2026-10-20)。

10-20 生产诊断: 规则越堆越多, 全部写成文字一股脑注入简报, 模型守不守全凭注意力。其中有一类根本不用模型判:
禁用词、某个词能不能出现在哪、必须带的话术、字数范围。这一类在 ``memories`` 上本来就有位置 ——
``rule_kind`` / ``rule_payload``(000_baseline.sql 的 CHECK 只认 forbidden_word / required_phrase / max_len /
forbidden_regex / free_text), 以前只有 AW 生成链路(generation_service → validator.check_hard_rules, 只看 hard)在读,
生产库 292 条规则一条也没填。⚠️ validator 没退役, 同一批行它也读: 写进来的形状要让它要么读对、要么读不出(见
validator._spec_from_desk: 标题正文照这里的口径查, 只管话题 / 评论的跳过, 都不许退回从 content 里抽词), 不能让它把
一条只管评论的规则套到标题正文上。

这里接上: ``record_rule`` 带 ``check`` 时校验后存进那两列; ``score_drafts`` 存完档, 拿和简报**同一个池子**
(``store.shared_memories``: confirmed、没静音、项目 + 调用者自己的 global)里带 check 的那几条, soft 的再过简报那道
方向闸(core.filter_by_applicability, 和 my_rules 的「方向不符」同一个判据), 逐篇查。简报的相关性筛选和每层 12 条
的封顶不做: 那两道是给注入文字限量的, 记了 check 的规则每次都查。不调模型、不出网, 结果只是参考(必须改 / 建议改),
不拦存档。retire / mute 之后 shared_memories 就取不到它, 代码检查随之停 —— 判据只有一处。

payload 形状(写入时 ``normalize_check`` 校验; 读出来时 ``spec_of`` 再校一遍, 坏的跳过并记日志):
  forbidden_word   {"words": [...], "where": [...]}       where 默认 ["title", "body"]
  forbidden_regex  {"pattern": "...", "where": [...]}   量词只能套在单个字符或定长、不含分支的组上(见 _assert_regex_shape);
                   能匹配同样字符的量词不能挨着(见 validator.assert_regex_is_safe)。这两道都是静态的、尽力而为的过滤;
                   执行限时(validator.search_user_regex): 漏过去的慢正则一次 check 最多花一份时限, 报进
                   stats["timed_out"](这次没查), 不算命中、也不能算守住了
  required_phrase  {"any": [...], "where": [...]}          一个都没有才算没守; 选中的部位全空时: 标题 / 正文空着照没守报, 评论 /
                                                           话题只在交付模板要求每篇都带时才算没守(check 的 expects), 不然不查
  max_len          {"max": N, "min": M, "where": "body"}   max / min 至少给一个; 字数去掉空白和 #话题 再数
validator.py 的老形状({"target": X} / {"scope": "标题", "n": N} / {"pattern": P})读的时候也认。

封面文案(2026-12-02, docs/deskcore.md §3.47): 稿子带 ``cover_text`` 时, where 含标题或正文的 forbidden_word 也查它, where
标题和正文都含的 forbidden_regex 也查它; required_phrase、max_len 不看它。命中的 where 报 ``"cover"``。``cover`` 不进
``PARTS``: record_rule 能写的 where、validator、Jev 编出来的检查都不认它, 这里只是顺带查。
"""

from __future__ import annotations

import json
import logging
import re
import time

import validator

from . import delivery

logger = logging.getLogger("deskcore.rulecheck")

CHECK_KINDS = ("forbidden_word", "forbidden_regex", "required_phrase", "max_len")
PARTS = ("title", "body", "tags", "comments")
DEFAULT_WHERE = ("title", "body")
PART_CN = {"title": "标题", "body": "正文", "tags": "话题标签", "comments": "评论"}
COVER = "cover"               # 封面文案: 命中报的 where; 不在 PARTS 里(见文件头)
SEVERITY_LABEL = {"hard": "必须改", "soft": "建议改"}
BELOW_MIN_HOW = "能补的是具体内容(经过、细节、数字), 不加空话凑字; 没有素材就照实告诉用户差多少"
MAX_TERMS = 50
MAX_TERM_CHARS = 40
MAX_HITS = 40                 # 一批 20 篇 × 几条规则, 建议改最多补到这么多(必须改全列); 返回值太长会把协议挤出模型的注意力
_LEGACY_LEN_SCOPE = {"标题": "title", "正文": "body"}


class CheckError(ValueError):
    """``record_rule`` 的 check 写错了。消息给模型看: 说清哪一项、该怎么改。"""


# ══════════════════════════════════════════════════════════════════════
# 校验
# ══════════════════════════════════════════════════════════════════════

def _terms(raw, key: str) -> list[str]:
    if not isinstance(raw, list) or not raw:
        raise CheckError(f"{key} 应该是非空的字符串列表")
    out: list[str] = []
    for t in raw:
        if not isinstance(t, str) or not t.strip():
            raise CheckError(f"{key} 里每一项都要是非空字符串")
        t = t.strip()
        if len(t) > MAX_TERM_CHARS:
            raise CheckError(f"{key} 里「{t[:20]}…」太长(上限 {MAX_TERM_CHARS} 字): 这里放词, 不放句子")
        if t.casefold() not in {x.casefold() for x in out}:
            out.append(t)
    if len(out) > MAX_TERMS:
        raise CheckError(f"{key} 最多 {MAX_TERMS} 个")
    return out


def _where_list(raw) -> list[str]:
    if raw is None:
        return list(DEFAULT_WHERE)
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not raw or any(w not in PARTS for w in raw):
        raise CheckError(f"where 只认 {' / '.join(PARTS)} 组成的列表")
    return [w for w in PARTS if w in raw]


_SINGLE_CHAR_OPS = frozenset({"LITERAL", "NOT_LITERAL", "IN", "ANY", "CATEGORY", "RANGE", "RANGE_UNI_IGNORE"})
_ZERO_WIDTH_OPS = frozenset({"AT"})


def _fixed_simple(seq) -> bool:
    """这一段每次只能用一种方式匹配一段定长的文本: 只有单个字符、锚点, 和由它们组成的组; 没有分支、量词、回引。"""
    for op, av in seq or ():
        name = getattr(op, "name", str(op))
        if name in _SINGLE_CHAR_OPS or name in _ZERO_WIDTH_OPS:
            continue
        if name == "SUBPATTERN":
            if not _fixed_simple(av[-1]):
                return False
            continue
        return False
    return True


def _assert_regex_shape(pattern: str) -> None:
    """validator.assert_regex_is_safe 之外再收一道: 量词(上限 > 1)只能套在单个字符或定长、不含分支的组上。

    validator 只认得嵌套的无上界量词。``(哈|哈哈)+$`` 这种分支能匹配同一段文本的写法它放行, 而 30 个「哈」后面跟一个
    句号就要回溯近半秒、每多一个字乘 1.6 —— 匹配时握着 GIL, 共享的服务进程整个停住, 而这条规则每次存档都跑。
    写入(和读出)时就不收这种形状。写词表的规则用不到量词套分支, 真要用就拆成几条。

    这道和 validator 那道一样是静态的、尽力而为的过滤, 放行 / 拒绝不再改(Jev 的 /compile_rules 镜像它们); 漏过去的慢正则由
    执行期的限时兜住(validator.search_user_regex): 一次 check 最多花一份时限, 报成这次没查。"""
    tree = validator._parse_pattern(pattern)
    if tree is None:
        raise CheckError("pattern 这里没法做安全分析(re 的解析器拿不到), 先改用 forbidden_word")

    def walk(seq) -> bool:
        for op, av in seq or ():
            name = getattr(op, "name", str(op))
            if name in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"):
                _lo, hi, sub = av
                if hi > 1 and not _fixed_simple(sub):
                    return False
                if not walk(sub):
                    return False
            elif name in ("SUBPATTERN", "ATOMIC_GROUP"):
                if not walk(av[-1] if isinstance(av, tuple) else av):
                    return False
            elif name == "BRANCH":
                if not all(walk(alt) for alt in (av[1] or ())):
                    return False
            elif name in ("ASSERT", "ASSERT_NOT"):
                if not walk(av[1]):
                    return False
            elif name == "GROUPREF_EXISTS":
                return False
        return True

    if not walk(tree):
        raise CheckError("pattern 里有量词(+ * {n,m})套在带分支或可变长度的组上, 如 (哈|哈哈)+ / (ab?)+, 会引发"
                         "灾难性回溯。量词只套单个字符或定长的组(哈{5,} / [!！]{3,} / (?:哈哈)+), 分支别加量词")


def _validate(kind: str, payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise CheckError("check 应该是 JSON 对象")
    allowed = {"forbidden_word": ("words", "where"), "forbidden_regex": ("pattern", "where"),
               "required_phrase": ("any", "where"), "max_len": ("max", "min", "where")}[kind]
    bad = [k for k in payload if k not in allowed]
    if bad:
        raise CheckError(f"{kind} 的 check 里有不认识的键 {bad}; 只认 {' / '.join(allowed)}")
    if kind == "forbidden_word":
        return {"words": _terms(payload.get("words"), "words"), "where": _where_list(payload.get("where"))}
    if kind == "required_phrase":
        return {"any": _terms(payload.get("any"), "any"), "where": _where_list(payload.get("where"))}
    if kind == "forbidden_regex":
        pattern = payload.get("pattern")
        try:
            validator.assert_regex_is_safe(pattern)
        except validator.UnsafeRegex as exc:
            raise CheckError(f"pattern 不能用: {exc}") from exc
        _assert_regex_shape(pattern)
        return {"pattern": pattern, "where": _where_list(payload.get("where"))}
    # max_len
    lo, hi = payload.get("min"), payload.get("max")
    for name, v in (("min", lo), ("max", hi)):
        if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v <= 0):
            raise CheckError(f"max_len 的 {name} 要是正整数")
    if lo is None and hi is None:
        raise CheckError("max_len 至少给 max 或 min 其中一个")
    if lo is not None and hi is not None and lo > hi:
        raise CheckError("max_len 的 min 不能比 max 大")
    where = payload.get("where", "body")
    if where not in ("title", "body"):
        raise CheckError("max_len 的 where 只认 title 或 body")
    out = {"where": where}
    if hi is not None:
        out["max"] = hi
    if lo is not None:
        out["min"] = lo
    return out


# 写手撤掉代码检查时存进 rule_payload 的标记。validator 认它(_spec_from_structured → NOT_APPLICABLE), 不退回原文抽取。
WITHDRAWN = {"code_check": "off"}


def normalize_check(check) -> tuple[str, dict | None]:
    """``record_rule`` 的 ``check`` 参数 → (rule_kind, rule_payload)。写错就抛 CheckError。

    ``{"kind": "free_text"}`` 是"这条不用代码查": 记过 check 又发现记错了, 用它撤掉。存成 ``rule_kind = free_text`` 加
    :data:`WITHDRAWN` 这个标记(codex review on aw#115): AW 的 Streamlit 录规则界面也写 ``free_text``, 意思却是"自由文本、
    让 validator 从原文里抽" —— 光凭 kind 分不出"撤掉了", AW 生成链路(validator.check_hard_rules)会照原文把检查又抽回来。
    """
    if not isinstance(check, dict):
        raise CheckError("check 应该是 JSON 对象, 形如 {\"kind\": \"forbidden_word\", \"words\": [...]}")
    kind = check.get("kind")
    payload = {k: v for k, v in check.items() if k != "kind"}
    if kind == "free_text":
        if payload:
            raise CheckError("kind=free_text 是撤掉代码检查, 不带别的键")
        return "free_text", dict(WITHDRAWN)
    if kind not in CHECK_KINDS:
        raise CheckError(f"check.kind 只认 {' / '.join(CHECK_KINDS)}(撤掉检查用 free_text), 现在是 {kind!r}")
    return kind, _validate(kind, payload)


def _from_legacy(kind: str, payload: dict) -> dict:
    """validator.py(Day 3)存的老形状 → 现在的形状。新形状原样返回。"""
    if kind == "forbidden_word" and "words" not in payload and "target" in payload:
        return {"words": [payload["target"]]}
    if kind == "required_phrase" and "any" not in payload and "target" in payload:
        return {"any": [payload["target"]]}
    if kind == "max_len" and "n" in payload and "max" not in payload:
        where = _LEGACY_LEN_SCOPE.get(str(payload.get("scope") or "标题").strip())
        if where is None:
            raise CheckError(f"老形状的 scope={payload.get('scope')!r} 这里不查(只查标题 / 正文)")
        return {"max": payload["n"], "where": where}
    return payload


def spec_of(rule: dict) -> dict | None:
    """库里一条规则 → 可执行的检查; 没有 check 或 check 坏了返回 None(坏的记一行日志, 不影响别的规则)。"""
    kind = (rule.get("rule_kind") or "").strip()
    if kind not in CHECK_KINDS:
        return None
    payload = rule.get("rule_payload")
    try:
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, dict):
            raise CheckError("rule_payload 为空或不是对象")
        return {"kind": kind, **_validate(kind, _from_legacy(kind, payload))}
    except (CheckError, ValueError, TypeError) as exc:
        logger.warning("rulecheck: 规则 %s 的 check 用不了, 跳过(%s)", rule.get("id"), exc)
        return None


# ══════════════════════════════════════════════════════════════════════
# 查
# ══════════════════════════════════════════════════════════════════════

# 查词、数字数和 validator 共用一份(codex review on aw#115): 同一行规则 AW 生成链路也读, 两边口径分开写迟早不一样。
# 不分大小写的包含, 纯英文数字的词按词边界认, 免得 "ad" 撞进 "made"(同 isolation.foreign_markers); 字数去掉空白和 #话题
# (哪个 # 算话题同 delivery.body_tags, 都是 validator.topic_tag_matches)。
_has = validator.contains_term
_count = validator.count_chars


def _parts(d: dict, tags: list[str] | None = None) -> dict[str, list[str]]:
    """一篇稿 → 各部位的文本。tags 是写手传的 tags 加正文里的 #话题; comments 一条一项。

    话题这一部位: 先是空格隔开的整行(「话题不超过 N 个」这种按个数数的正则写在它上面, Jev 的 /compile_rules 也这么教),
    两个以上时每个话题再各算一项(codex review on aw#115 第十一轮: 只查整行的话 ^广告$ 这种锚定的写法只在话题只有一个时才
    命中, 多带一个别的话题硬规则就漏了)。单个话题里没有空白, 数个数的正则在单项上配不上, 不会多报。

    ``tags`` 给了就用它(项目有交付模板时, core 传交付出去的那一份: 管话题的含模板加的固定 / 条件话题, 不管话题的只有正文里的
    #话题; 那时 ``d`` 也是交付出去的那份稿子, 见 delivery.delivered_draft)。"""
    body = str(d.get("body") or "")
    if tags is None:
        # 写手传的 tags 和正文末尾那行 #话题 常常是同一批(约六分之一的稿子末尾带一行): 去重, 不然「话题不超过 N 个」
        # 这类按个数数的检查会把同一个话题数两遍
        raw = delivery.split_tags(d.get("tags")) + delivery.body_tags(body)     # 网址里的 #片段、C#入门 不算
        seen: set[str] = set()
        tags = [t for t in raw if not (delivery.norm_tag(t) in seen or seen.add(delivery.norm_tag(t)))]
    # 评论和交付稿是同一份(delivery.comment_list): 一条字符串 / 一条 dict / 一串 JSON 都认, text 不是字符串的两边都不算
    comments = [c["text"] for c in delivery.comment_list(d.get("comments"))[0]]
    cover = delivery.cover_of(d)        # 封面文案(2026-12-02): 交付稿、页面上的同一段; 没有是空列表
    return {"title": [str(d.get("title") or "")], "body": [body],
            "tags": [" ".join(tags), *tags] if len(tags) > 1 else list(tags), "comments": comments,
            COVER: [cover] if cover else []}


def _with_cover(spec: dict) -> list[str]:
    """这条检查要查的部位, 外加顺带查的封面文案(见文件头): forbidden_word 的 where 含标题或正文、forbidden_regex 的 where
    标题和正文都含时, 末尾多一个 ``"cover"``。别的原样。"""
    where = list(spec["where"])
    if spec["kind"] == "forbidden_word" and ("title" in where or "body" in where):
        return where + [COVER]
    if spec["kind"] == "forbidden_regex" and "title" in where and "body" in where:
        return where + [COVER]
    return where


def _run(spec: dict, parts: dict[str, list[str]], *, expects=(),
         budget: validator.RegexBudget | None = None) -> list[tuple[str, str]]:
    """一条检查 × 一篇稿 → [(部位, 说明)]。``expects`` 见 check; ``budget`` 是正则规则这次 check 共用的那一份时限。"""
    kind, out = spec["kind"], []
    name = {**PART_CN, COVER: delivery.COVER_LABEL}
    if kind == "forbidden_word":
        for w in _with_cover(spec):
            found = [t for t in spec["words"] if any(_has(x, t) for x in parts.get(w) or ())]
            if found:
                out.append((w, f"{name[w]}里有禁用词「{'」「'.join(found)}」"))
    elif kind == "forbidden_regex":
        for w in _with_cover(spec):
            for x in parts.get(w) or ():
                try:
                    m = validator.search_user_regex(spec["pattern"], x, budget)
                except validator.RegexTimeout:
                    return out          # 这条这次没查成(时限用完了, 或者限时的引擎跑不了它): 已经搜到的照报, 没搜的算没查
                                        # (check 看 budget.timed_out 报出来)
                except re.error:
                    return []
                if m:
                    out.append((w, f"{name[w]}里有不该出现的写法「{m.group(0)[:30]}」"))
                    break
    elif kind == "required_phrase":
        texts = [x for w in spec["where"] for x in parts[w]]
        given = any(x.strip() for x in texts)
        # 选中的部位全空: 标题 / 正文是每篇稿子都有的部位, 空着照没守报(codex review on aw#115: 不然「正文里必须带 X」靠交一篇
        # 空正文就混过去了)。评论 / 话题一般不查 —— 评论常常是后面另走评论那一步(comments_for → score_comments)写的, 没交付模板
        # 的项目也不一定交话题, 那时它们本来就不在这次交的东西里。可交付模板要求每篇都带的部位(expects: 评论 min ≥ 1、要写手给
        # 话题或有固定话题)空着就是没交, 同样照没守报: 不然「评论里必须带 X」这种规则, 靠一条评论都不交就混过去了。
        must = [w for w in spec["where"] if w in ("title", "body") or w in expects]
        if (given or must) and not any(_has(x, t) for x in texts for t in spec["any"]):
            where = "/".join(spec["where"])
            absent = "" if given else f"(这篇没带{'、'.join(PART_CN[w] for w in must)})"
            out.append((where, f"{'、'.join(PART_CN[w] for w in spec['where'])}里没有「{'」「'.join(spec['any'])}」"
                               f"中的任何一个{absent}"))
    else:  # max_len
        w = spec["where"]
        n = _count(parts[w][0])
        if "max" in spec and n > spec["max"]:
            out.append((w, f"{PART_CN[w]} {n} 字(不算空白和话题), 上限 {spec['max']}"))
        if "min" in spec and n < spec["min"]:
            # 2026-11-11 owner:「不要为了凑字数凑废话」: 差的字数只拿具体内容补, 没有素材就照实说, 不加空话
            out.append((w, f"{PART_CN[w]} {n} 字(不算空白和话题), 下限 {spec['min']}: {BELOW_MIN_HOW}"))
    return out


def _regex_total() -> float:
    """一次 check 里所有正则规则加起来的总上限(秒), config.REGEX_CHECK_TOTAL_SEC。config 读不了就用 2.5。"""
    try:
        import config
        return float(config.REGEX_CHECK_TOTAL_SEC)
    except Exception:                                # noqa: BLE001 — 增强项的配置坏了退回默认, 不拖垮查规则
        return 2.5


def check(rules: list[dict], drafts: list[dict], *, indices: list[int] | None = None,
          tags: list[list[str] | None] | None = None, expects=(), applies=None) -> tuple[list[dict], dict]:
    """(命中, 统计)。命中按篇、再按 hard 在前排好; 统计 = {"rules": 能查的条数, "skipped": check 坏了跳过的条数}, 有正则规则这次
    没查完时再带 ``"timed_out": [规则 id, …]`` 和 ``"timed_out_from": {规则 id: 从哪一篇(index)起没查完}`` —— 那一篇之前的都
    查完了, 查出来的命中照报(独立复审 on aw#115 第六轮: 不说从哪篇起, 同一条既报了命中、又整条报"没查", 两头打架)。
    rule_kind 是能查的那几种、check 却用不了的(写坏了, 或者是这里不查的老写法), 除了 skipped 计数再带
    ``"skipped_ids": [规则 id, …]`` —— 不带的话调用方分不出「查过了、没命中」和「压根没查」(codex review on aw#115)。

    ``rules`` 是 store.shared_memories 的 hard + soft(没 check 的自动略过, soft 的方向闸由调用方先过);
    ``indices`` 同 delivery.assemble; ``tags`` 和 drafts 一一对应, 某篇给了就用它当这篇的话题(见 _parts);
    ``expects`` 是交付模板要求每篇都带的部位(delivery.expected_parts), 必须带的话术查到这些部位空着时照没带报。
    ``applies(rule, pos)``(2026-11-03 贴型): 这条规则管不管 drafts[pos] 这一篇 —— 带方向的规则跟着每篇卡的贴型走
    (core.rule_applies_to_layer); 不管的那一篇不查、不报。不给就是每条查每篇(原来的口径)。

    正则规则限时(validator.search_user_regex): 每条在这次 check 里共用一份 config.REGEX_SEARCH_TIMEOUT_SEC, 用完了这条后面的
    稿子不再搜、报进 timed_out —— 不算命中, 调用方也不能把它说成守住了(限时的引擎跑不了的正则也报在这里)。所有正则规则加起来
    另有一个总上限 config.REGEX_CHECK_TOTAL_SEC(codex review on aw#115: 不封顶的话是 (条数) × 那一份): 到点之后还没查完的
    正则规则从那一篇起同样报进 timed_out。到点后多拖的那一点和第一次的编译见 config.REGEX_SEARCH_TIMEOUT_SEC。
    """
    specs, skipped = [], []
    for r in rules or []:
        spec = spec_of(r)
        if spec is not None:
            specs.append((r, spec))
        elif (r.get("rule_kind") or "") in CHECK_KINDS:
            skipped.append(r.get("id"))
    hits: list[dict] = []
    stopped: dict[int, int] = {}            # 第几条规则 → 从哪一篇(index)起没查完
    idx = list(indices) if indices is not None else list(range(len(drafts)))
    parts_of = [_parts(d if isinstance(d, dict) else {}, tags[pos] if tags is not None else None)
                for pos, d in enumerate(drafts)]
    # 一条规则查完所有稿子再轮下一条, 硬约束在前; 正则规则每条一份时限 = 它自己那一份和「整次剩下的 ÷ 还没轮到的正则条数」取小,
    # 快的用不完的留给后面的(独立复审 on aw#115 第八轮)。按篇轮的话, 第一篇上几条慢的建议规则就把总上限用光, 后面每一篇上
    # 一毫秒就查完的硬规则都报没查 —— 实测 20 篇里 19 处真违规从「必须改」变成了「自己核」。
    order = sorted(range(len(specs)), key=lambda k: (specs[k][0].get("severity") or "soft").lower() != "hard")
    rx_left = sum(1 for _r, spec in specs if spec["kind"] == "forbidden_regex")
    deadline = time.monotonic() + _regex_total()
    for k in order:
        r, spec = specs[k]
        sev = "hard" if (r.get("severity") or "soft").lower() == "hard" else "soft"
        budget = None
        if spec["kind"] == "forbidden_regex":
            budget = validator.RegexBudget(min(validator.regex_search_timeout(), (deadline - time.monotonic()) / rx_left))
            rx_left -= 1
        for pos, parts in enumerate(parts_of):
            if applies is not None and not applies(r, pos):
                continue                    # 这条带方向的规则不管这一篇的贴型
            # 时限用完与否只由 search_user_regex 判(真要搜的时候才判): 这一篇这条没东西可搜(只管评论、这篇没评论)就不算没查
            for where, what in _run(spec, parts, expects=expects, budget=budget):
                hits.append({"index": idx[pos], "rule_id": r.get("id"), "severity": sev,
                             "where": where, "what": f"{SEVERITY_LABEL[sev]}: {what}"})
            if budget is not None and budget.timed_out:
                stopped[k] = idx[pos]
                break                       # 这条这次没查完, 后面的稿子不再搜
    hits.sort(key=lambda h: (h["index"], h["severity"] != "hard"))
    stats: dict = {"rules": len(specs), "skipped": len(skipped)}
    if skipped:
        stats["skipped_ids"] = skipped
    if stopped:
        stats["timed_out"] = [specs[k][0].get("id") for k in sorted(stopped)]
        stats["timed_out_from"] = {specs[k][0].get("id"): at for k, at in sorted(stopped.items())}
    return hits, stats


def top_hits(hits: list[dict], limit: int = MAX_HITS) -> tuple[list[dict], int]:
    """回包里列哪些: 必须改(hard)全列, 建议改按篇号补到一共 ``limit`` 条为止; 列出来的再按篇、hard 在前排回去。
    第二个返回值是没列出的条数, 只会是建议改。

    直接按篇号截的话, 后面几篇的必须改会被前面几篇的建议改挤掉 —— 写手看不见, 就当那几篇没问题交出去了。必须改本身
    也不截(codex review on aw#115): 一批 20 篇 × 几条硬规则就能过 40 条, 截掉的那些只剩一个个数, 写手不知道是哪篇哪条,
    同样会当没问题交出去。条数多到这个份上, 整批本来就该返工, 回包长一点是对的。"""
    hard = [h for h in hits if h["severity"] == "hard"]
    soft = sorted((h for h in hits if h["severity"] != "hard"), key=lambda h: h["index"])
    keep = hard + soft[:max(0, limit - len(hard))]
    keep.sort(key=lambda h: (h["index"], h["severity"] != "hard"))
    return keep, len(hits) - len(keep)
