"""deskcore/ruleaudit.py — 规则池只读体检(D-232 W2, 零模型费用)。

大项目规则池涨到 70+ 条之后, 重复/互相打架的规则让 check_rules 和简报都被长尾淹没。这里只做
确定性的结构化分析(纯向量 / 词表 / 已编译 rule_compiles), 不调模型、不写库:

  1. 重复与近似聚类(Duplicate Clusters):
     · 两两 embedding 余弦相似度 >= SIM_THRESHOLD(无向量时退回字符 3-gram Jaccard);
     · rule_compiles 靶点(题目问法 / 代码检查 payload)的文本相似度 >= SIM_THRESHOLD;
     · 两条 forbidden_word / required_phrase 词表重合率 >= TERM_OVERLAP。
     同一重复簇推荐保留 severity='hard' 优先、use_count 更高、更新时间最新的一条, 其余 memory_id 作为
     ``retire_candidates`` 输出(规则管理员可经 set_rule_state(..., action="retire") 或规定页归档)。
  2. 四类规则冲突(Conflict Checks):
     · max_len_conflict      同一 where(title/body)+同一适用方向下多条 max_len 规则上限不一致 / 下限不一致 /
                             一条的上限 < 另一条的下限(不可能同时满足);
     · required_vs_forbidden required_phrase.any 的词项命中 forbidden_word.words 或 forbidden_regex;
     · question_reverse      rule_compiles 里同一 scope、问题文本相似度 >= ASK_SIM_THRESHOLD 但 pass_if 一 是 一 否;
     · hard_soft_masking     团队 hard 红线与个人 soft 偏好在同一关键词/句式或字数范围上反向要求。

本模块全部是纯函数(``audit_rules`` 不碰库), CLI ``rule-audit`` 与规定页顶部折叠治理建议共用它。
"""

from __future__ import annotations

import difflib
import json
import logging
import math
import re
from datetime import datetime, timezone

import db
import validator

from . import rulecheck, rulecompile

logger = logging.getLogger("deskcore.ruleaudit")

SIM_THRESHOLD = 0.88
TERM_OVERLAP = 0.80
ASK_SIM_THRESHOLD = 0.85
SLIM_THRESHOLD = 30

# 命令行 rule-audit 和 desk-readiness 的规则池口径: 按项目 owner 取 store.shared_memories(团队层 + owner 本人的个人层),
# 其他写手各自的个人规则不在里面 —— 「无冲突」不代表写手那边没有冲突(ROC1.0 审查: 1.0 先在输出里标明口径,
# 按写手逐个汇总留到 1.0 之后)。desk-readiness 的「建议瘦身」也用上面的 SLIM_THRESHOLD, 不另设一个数。
POOL_SCOPE = "team+owner_personal"
POOL_SCOPE_NOTE = "只算团队层 + 项目 owner 本人的个人层规则, 不含其他写手的个人规则"

# 对外(CLI 文本 / JSON)只给固定的冲突说明, 不拼规则原文、必含词、禁用词、正则或题问法。
CONFLICT_DESCRIPTIONS = {
    "max_len_conflict": "同一适用方向下的字数上限/下限约束互相冲突",
    "required_vs_forbidden": "必含词与禁用词或禁用正则互相冲突",
    "question_reverse": "同一范围的是非题问法相近但正反要求相反",
    "hard_soft_masking": "团队硬约束与个人软约束在同一范围上反向要求",
}


def public_conflict(conflict: dict) -> dict:
    """单条冲突的脱敏视图: 只保留固定类型 / 规则 memory_id / 固定说明。"""
    item = conflict if isinstance(conflict, dict) else {}
    kind = str(item.get("type") or "")
    ids = [str(x) for x in (item.get("rule_ids") or []) if str(x)]
    return {
        "type": kind,
        "rule_ids": ids,
        "description": CONFLICT_DESCRIPTIONS.get(kind, "规则间存在约束冲突"),
    }


def public_report(report: dict) -> dict:
    """规则体检报告的对外脱敏视图(Codex review P2: CLI 输出不能泄露规则原文/问法)。

    ``audit_rules`` 的 ``detail`` / ``asks`` 利于规定页管理, 但 CLI ``rule-audit`` 是脱敏输出契约:
    这里按显式白名单重建, 只保留计数、规则 memory_id、相似度数值与固定冲突说明。"""
    src = report if isinstance(report, dict) else {}
    clusters = []
    for c in src.get("duplicate_clusters") or []:
        if not isinstance(c, dict):
            continue
        item = {
            "keep": str(c.get("keep") or ""),
            "retire": [str(x) for x in (c.get("retire") or [])],
            "members": [str(x) for x in (c.get("members") or [])],
            "reasons": [str(x) for x in (c.get("reasons") or [])],
        }
        if "keep_ids" in c:
            item["keep_ids"] = [str(x) for x in (c.get("keep_ids") or [])]
        clusters.append(item)
    out = {
        "total": src.get("total", 0),
        "hard": src.get("hard", 0),
        "soft": src.get("soft", 0),
        "duplicate_clusters": clusters,
        "retire_candidates": [str(x) for x in (src.get("retire_candidates") or [])],
        "conflicts": [public_conflict(c) for c in (src.get("conflicts") or []) if isinstance(c, dict)],
        "conflict_counts": {str(k): int(v) for k, v in (src.get("conflict_counts") or {}).items()},
        "slimming_recommended": bool(src.get("slimming_recommended")),
    }
    return out


def _text(value) -> str:
    return " ".join(str(value or "").split()).casefold()


def _grams(text: str, k: int = 3) -> set[str]:
    t = _text(text)
    if len(t) < k:
        return {t} if t else set()
    return {t[i:i + k] for i in range(len(t) - k + 1)}


def _jaccard(a: str, b: str) -> float:
    ga, gb = _grams(a), _grams(b)
    if not ga or not gb:
        return 0.0
    union = ga | gb
    return len(ga & gb) / len(union) if union else 0.0


def _ask_similarity(a: str, b: str) -> float:
    """规则题问法相似度: 顺序敏感的比例(SequenceMatcher), 对多一两个字更稳。"""
    ta, tb = _text(a), _text(b)
    if not ta or not tb:
        return 0.0
    return difflib.SequenceMatcher(None, ta, tb).ratio()


def _vec(rule: dict) -> list[float] | None:
    raw = rule.get("embedding")
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return None
        try:
            raw = db._parse_pgvector(raw)
        except Exception:                               # noqa: BLE001
            try:
                raw = json.loads(raw)
            except Exception:                           # noqa: BLE001
                return None
    if not isinstance(raw, (list, tuple)) or not raw:
        return None
    out: list[float] = []
    for x in raw:
        if not isinstance(x, (int, float)) or isinstance(x, bool) or not math.isfinite(float(x)):
            return None
        out.append(float(x))
    return out or None


def _cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def text_similarity(a: dict, b: dict) -> float:
    """两条规则文本相似度: 都有同维 embedding 用余弦, 否则字符 3-gram Jaccard。"""
    va, vb = _vec(a), _vec(b)
    if va is not None and vb is not None and len(va) == len(vb):
        return _cosine(va, vb)
    return _jaccard(str(a.get("content") or ""), str(b.get("content") or ""))


def _spec(rule: dict) -> dict | None:
    """规范化后的可执行检查(同 rulecheck.spec_of); 坏的不算, 回 None。

    Codex review P1: 只走 rulecheck.spec_of 的安全校验(assert_regex_is_safe + 量词形状那道), 不再用原始
    rule_payload 兜底重建 —— 那样会把写手存进来但被正常检查拒绝的不安全正则(如 (a+)+$)带进体检。"""
    kind = str(rule.get("rule_kind") or "").strip()
    if kind not in rulecheck.CHECK_KINDS:
        return None
    try:
        return rulecheck.spec_of(rule)
    except Exception:                                   # noqa: BLE001
        return None


def is_active_rule(rule: dict) -> bool:
    """生效中的规则: status 缺失/confirmed, 未静音, 原文非空。"""
    if not isinstance(rule, dict) or not str(rule.get("content") or "").strip():
        return False
    status = rule.get("status")
    if status is not None and str(status).strip().lower() != "confirmed":
        return False
    muted = rule.get("muted_until")
    if muted:
        try:
            if db.is_memory_muted_now(muted):
                return False
        except Exception:                               # noqa: BLE001
            pass
    return True


def _layer(rule: dict) -> str:
    layer = str(rule.get("layer") or "").strip().lower()
    if layer in ("team", "personal"):
        return layer
    scope = str(rule.get("scope") or "").strip().lower()
    return "team" if scope == "project" else "personal"


def _use_count(rule: dict) -> int:
    for key in ("use_count", "frequency", "votes"):
        v = rule.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return int(v)
    return 0


def _ts_key(rule: dict) -> float:
    raw = rule.get("updated_at") or rule.get("created_at")
    if not isinstance(raw, str) or not raw.strip():
        return 0.0
    try:
        ts = db.parse_ts(raw)
        if ts is None:
            return 0.0
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts.timestamp()
    except Exception:                                   # noqa: BLE001
        return 0.0


def _directions(rule: dict):
    tag = _text(rule.get("applicability"))
    return {t for t in ("产品向", "流量向") if t in tag}


def _applicability_overlap(rule_a: dict, rule_b: dict) -> bool:
    """两条规则有没有可能同时管同一篇稿: 空/不带方向词=通用, 和谁都重叠; 否则方向词要有交集
    (Codex review P2: 产品向必含与流量向禁用不是同一场冲突)。"""
    da, db = _directions(rule_a), _directions(rule_b)
    return True if (not da or not db) else bool(da & db)


def _same_applicability(rule_a: dict, rule_b: dict) -> bool:
    """两条规则适用方向一致(空 / 空 视为一致)才谈得上重复归档。"""
    return (_text(rule_a.get("applicability")) == _text(rule_b.get("applicability")))


def _spec_where(spec: dict) -> frozenset:
    where = spec.get("where")
    if where is None:
        return frozenset(("body",)) if spec.get("kind") == "max_len" else frozenset(("title", "body"))
    if isinstance(where, str):
        return frozenset((where,))
    if isinstance(where, (list, tuple, set)):
        return frozenset(str(w) for w in where)
    return frozenset()


def _specs_cluster_compatible(spec_a: dict | None, spec_b: dict | None) -> bool:
    """Codex review P2: 推荐去重归档前要求检查部位(where)与检查类型都兼容 —— 只在标题禁某词与只在正文禁同一词
    是两条不同约束, 归成一簇会建议把保留下来的标题规则替代不了的那条正文规则归档掉。"""
    if spec_a is None and spec_b is None:
        return True
    if spec_a is None or spec_b is None:
        return False
    if spec_a.get("kind") != spec_b.get("kind"):
        return False
    return _spec_where(spec_a) == _spec_where(spec_b)


def _spec_covered_by(retire_spec: dict | None, keep_spec: dict | None) -> bool:
    """Codex review P2: 建议归档的规则约束必须被保留规则完全覆盖, 不能丢掉唯一词项 / 不同字数限制。"""
    if retire_spec is None and keep_spec is None:
        return True
    if retire_spec is None or keep_spec is None:
        return False
    kind = retire_spec.get("kind")
    if kind != keep_spec.get("kind") or _spec_where(retire_spec) != _spec_where(keep_spec):
        return False
    if kind in ("forbidden_word", "required_phrase"):
        key = "words" if kind == "forbidden_word" else "any"
        r = {_text(x) for x in retire_spec.get(key) or [] if _text(x)}
        k = {_text(x) for x in keep_spec.get(key) or [] if _text(x)}
        if not r or not k:
            return False
        # forbidden_word: 禁用词表是合取(全都不许), keeper 禁得更多才覆盖 retire(r ⊆ k)。
        # required_phrase.any 是析取(命中任一即可): keeper 的选项必须更严(或相同), 即 k ⊆ r,
        # 否则「甲或乙」替代不了「必须甲」(Codex review P2)。
        return (r <= k) if kind == "forbidden_word" else (k <= r)
    if kind == "forbidden_regex":
        return str(retire_spec.get("pattern") or "") == str(keep_spec.get("pattern") or "")
    if kind == "max_len":
        rmax, kmax = retire_spec.get("max"), keep_spec.get("max")
        rmin, kmin = retire_spec.get("min"), keep_spec.get("min")
        if rmax is not None and (kmax is None or kmax > rmax):
            return False
        if rmin is not None and (kmin is None or kmin < rmin):
            return False
        return True
    return False


def _free_text_key(rule: dict) -> str:
    """自由文本规则比较键: 只归一空白与大小写, 标点/数字必须原样保留(1.5万与15万不是同一条)。"""
    return _text(rule.get("content"))


def _compiled_constraint_signature(rule: dict, compiled: dict | None):
    """编译约束的规范签名(只取题目问法/范围/正反与代码检查); 没有可执行约束回 None。"""
    res = _compiled_result(rule, compiled)
    if not isinstance(res, dict):
        return None
    parts: list[tuple] = []
    for q in sorted(_compiled_questions(res), key=lambda x: (x["scope"], _text(x["ask"]), x["pass_if"])):
        parts.append(("q", q["scope"], _text(q["ask"]), q["pass_if"]))
    code = res.get("code")
    if isinstance(code, dict) and code:
        try:
            parts.append(("code", json.dumps(code, ensure_ascii=False, sort_keys=True)))
        except (TypeError, ValueError):
            return None
    if not parts:
        return None
    return tuple(parts)


def _free_text_covered_by(retire_rule: dict, keep_rule: dict, compiled: dict | None) -> bool:
    """Codex review P2: 自由文本规则原文不同时, 必须编译约束完全一致才允许建议归档。

    两段相似的长规则可能结尾一正一反(如「必须写价格」/「不要写价格」), 只按文本相似度推荐归档会撤掉一条
    独立约束; 没有编译结果时不同原文一律只保留相似聚类提示, 不给归档候选。"""
    ra, rb = _free_text_key(retire_rule), _free_text_key(keep_rule)
    if ra and ra == rb:
        return True
    sig_a = _compiled_constraint_signature(retire_rule, compiled)
    sig_b = _compiled_constraint_signature(keep_rule, compiled)
    return sig_a is not None and sig_a == sig_b


def _visibility_covers(retire_rule: dict, keep_rule: dict) -> bool:
    """Codex review P2: 建议归档前保留规则的可见范围必须覆盖被归档规则 —— 个人规则只对本人可见, 不能替代
    全员可见的团队规则; 全局规则也不能被只在一个项目里生效的项目规则替代。"""
    # 团队规则对全员可见, 个人规则只对本人可见: 保留规则得是团队层才能替代团队规则;
    # 团队规则可以替代个人规则(可见范围更宽), 个人之间还要是同一个 owner。
    if _layer(retire_rule) == "team" and _layer(keep_rule) != "team":
        return False
    if _layer(retire_rule) == "personal" and _layer(keep_rule) == "personal" \
            and _text(retire_rule.get("user_id")) != _text(keep_rule.get("user_id")):
        return False
    rscope, kscope = _text(retire_rule.get("scope")), _text(keep_rule.get("scope"))
    if rscope == "global" and kscope != "global":
        return False
    if rscope == "global" and _layer(retire_rule) == "team" \
            and _text(retire_rule.get("user_id")) != _text(keep_rule.get("user_id")):
        return False                                         # 团队全局规则属于哪个团队, 别的团队的全局规则替代不了
    if rscope == "project" and kscope == "project" \
            and _text(retire_rule.get("project_id")) != _text(keep_rule.get("project_id")):
        return False                                         # 别的项目的项目规则替代不了本项目的
    return True


def _term_overlap(spec_a: dict | None, spec_b: dict | None) -> float:
    if not spec_a or not spec_b:
        return 0.0
    for kind, key in (("forbidden_word", "words"), ("required_phrase", "any")):
        if spec_a.get("kind") == kind and spec_b.get("kind") == kind:
            a = {_text(x) for x in spec_a.get(key) or [] if _text(x)}
            b = {_text(x) for x in spec_b.get(key) or [] if _text(x)}
            if a and b:
                return len(a & b) / min(len(a), len(b))
    return 0.0


def _compiled_target_text(result) -> str:
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            return result
    if not isinstance(result, dict):
        return ""
    bits: list[str] = []
    for q in result.get("questions") or []:
        if isinstance(q, dict):
            bits.append(str(q.get("ask") or ""))
            bits.append(str(q.get("scope") or ""))
            bits.append(str(q.get("pass_if") or ""))
    code = result.get("code")
    if isinstance(code, dict):
        bits.append(json.dumps(code, ensure_ascii=False, sort_keys=True))
    return " ".join(bits)


def _compiled_similarity(ra: dict, rb: dict, compiled: dict | None) -> tuple[float | None, dict, dict]:
    """rule_compiles 靶点(题目问法 / 代码检查)的文本相似度; 缺任何一边回 None。"""
    qa = _compiled_result(ra, compiled)
    qb = _compiled_result(rb, compiled)
    if qa is None or qb is None:
        return None, {}, {}
    ta, tb = _compiled_target_text(qa), _compiled_target_text(qb)
    if not ta.strip() or not tb.strip():
        return None, {}, {}
    return _jaccard(ta, tb), _compiled_questions(qa), _compiled_questions(qb)


def _compiled_result(rule: dict, compiled: dict | None):
    if not isinstance(compiled, dict):
        return None
    rid = str(rule.get("id") or "")
    if rid in compiled:
        return compiled.get(rid)
    item, sha = rulecompile.compile_input(rule)
    row = compiled.get((rid, sha))
    if isinstance(row, dict):
        return row.get("result")
    return None


def _compiled_questions(result) -> list[dict]:
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            return []
    if not isinstance(result, dict):
        return []
    raw = result.get("questions")
    if not isinstance(raw, list):
        return []
    out = []
    for q in raw:
        if isinstance(q, dict) and isinstance(q.get("ask"), str) and q.get("pass_if") in rulecompile.PASS_IF:
            scope = str(q.get("scope") or "").strip() or "full"
            out.append({"scope": scope, "ask": q["ask"], "pass_if": q["pass_if"]})
    return out


def _max_len_conflict(spec_a: dict | None, spec_b: dict | None) -> str | None:
    if not spec_a or not spec_b or spec_a.get("kind") != "max_len" or spec_b.get("kind") != "max_len":
        return None
    wa = str(spec_a.get("where") or "body")
    wb = str(spec_b.get("where") or "body")
    if wa != wb:
        return None
    # 只报不可能同时满足的(一条的上限小于另一条的下限)。上限或下限的数值不同本身不算冲突: 两条一起守就是取更严的那个,
    # 团队硬上限 1000、个人软上限 800 这种「个人更严」是相容的, 不能当成反向要求报出来(D-235 审查)。
    amax, bmax = spec_a.get("max"), spec_b.get("max")
    amin, bmin = spec_a.get("min"), spec_b.get("min")
    if amax is not None and bmin is not None and amax < bmin:
        return f"{wa} 上限 {amax} 小于另一条的下限 {bmin}, 不可能同时满足"
    if bmax is not None and amin is not None and bmax < amin:
        return f"{wa} 上限 {bmax} 小于另一条的下限 {amin}, 不可能同时满足"
    return None


def _hard_soft_pair(a: dict, b: dict) -> bool:
    """一条团队硬约束 + 一条个人软约束(谁在前都算)。这种配对的冲突只在 2.4 记成 hard_soft_masking,
    2.1 / 2.2 跳过 —— 每对规则只算一次, 不让同一处冲突在 conflict_counts 里记两遍(D-235 审查)。"""
    def _team_hard(r: dict) -> bool:
        return str(r.get("severity") or "soft").lower() == "hard" and _layer(r) == "team"

    def _personal_soft(r: dict) -> bool:
        return str(r.get("severity") or "soft").lower() != "hard" and _layer(r) == "personal"

    return (_team_hard(a) and _personal_soft(b)) or (_team_hard(b) and _personal_soft(a))


def _phrase_hits_forbidden(terms: list[str], spec: dict | None) -> list[str]:
    """required_phrase 的词项里, 哪些会被这条 forbidden_word / forbidden_regex 判违规。"""
    if not terms or not spec:
        return []
    hits: list[str] = []
    kind = spec.get("kind")
    if kind == "forbidden_word":
        words = [str(w) for w in spec.get("words") or [] if str(w).strip()]
        for term in terms:
            t = str(term).casefold()
            for w in words:
                # Codex review P2: 和 rulecheck 执行期同一个词边界口径(validator.contains_term):
                # 必含 made / 禁用 ad 不算冲突(英文数字词按词边界认, 不拿裸子串判)
                if str(w).strip() and validator.contains_term(str(term), str(w)):
                    hits.append(f"「{term}」含禁用词「{w}」")
                    break
    elif kind == "forbidden_regex":
        pat = spec.get("pattern")
        if isinstance(pat, str) and pat:
            # Codex review P1: 正则执行走 validator.search_user_regex 的限时引擎(共用一份 RegexBudget),
            # 超时 / 编译不了就这一次不算命中, 绝不在体检里跑无界 Python re.search。
            budget = validator.RegexBudget()
            for term in terms:
                try:
                    if validator.search_user_regex(pat, str(term), budget):
                        hits.append(f"「{term}」被禁用正则 /{pat}/ 命中")
                except (validator.RegexTimeout, re.error):
                    if budget.timed_out:
                        break
                except Exception:                       # noqa: BLE001
                    pass
    return hits


def audit_rules(rules: list[dict], compiled: dict | None = None) -> dict:
    """对一组规则(只取生效中的)做重复聚类与四类冲突检测。纯函数, 不碰库。

    ``compiled``: ``{memory_id: result}`` 或 ``{(memory_id, sha): {"result": ...}}``(store.rule_compiles_for 的形状)。
    返回:
      {
        "total": 生效规则数, "hard": 硬约束数, "soft": 软约束数,
        "duplicate_clusters": [{"keep": id, "retire": [id...], "members": [id...], "reasons": [...]}...],
        "retire_candidates": [id...],
        "conflicts": [{"type": ..., "rule_ids": [id...], ...}...],
        "conflict_counts": {类型: 条数},
        "slimming_recommended": bool(总数 >= SLIM_THRESHOLD),
      }
    """
    active = [r for r in (rules or []) if is_active_rule(r)]
    ids = [str(r.get("id") or "") for r in active]
    specs = [_spec(r) for r in active]
    hard_n = sum(1 for r in active if str(r.get("severity") or "soft").lower() == "hard")

    # ── 1. 重复与近似聚类(并查集) ──────────────────────────────────────
    parent = list(range(len(active)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    pair_reason: dict[tuple[int, int], list[str]] = {}
    for i in range(len(active)):
        for j in range(i + 1, len(active)):
            reasons: list[str] = []
            if not _same_applicability(active[i], active[j]):
                continue
            if not _specs_cluster_compatible(specs[i], specs[j]):
                continue
            sim = text_similarity(active[i], active[j])
            if sim >= SIM_THRESHOLD:
                reasons.append(f"similarity={sim:.2f}")
            overlap = _term_overlap(specs[i], specs[j])
            if overlap >= TERM_OVERLAP:
                reasons.append(f"term_overlap={overlap:.2f}")
            csim, _, _ = _compiled_similarity(active[i], active[j], compiled)
            if csim is not None and csim >= SIM_THRESHOLD:
                reasons.append(f"compiled_target={csim:.2f}")
            if reasons:
                union(i, j)
                pair_reason[(i, j)] = reasons

    clusters: dict[int, list[int]] = {}
    for i in range(len(active)):
        clusters.setdefault(find(i), []).append(i)
    duplicate_clusters: list[dict] = []
    retire_candidates: list[str] = []
    for members in clusters.values():
        if len(members) < 2:
            continue
        def _pref(i: int):
            sev = 1 if str(active[i].get("severity") or "soft").lower() == "hard" else 0
            has_spec = 1 if specs[i] is not None else 0
            return (sev, has_spec, _use_count(active[i]), _ts_key(active[i]), ids[i])
        ordered = sorted(members, key=_pref, reverse=True)
        # Codex review P2: 一条规则只有在其全部约束都被某条保留规则覆盖时才能建议归档(硬约束较小的禁词表
        # 不能替代软规则更大的禁词表); 覆盖不了的并列保留, 谁都不建议归档。
        def _covers(i: int, k: int) -> bool:
            if not _visibility_covers(active[i], active[k]):
                return False
            if specs[i] is None and specs[k] is None:
                return _free_text_covered_by(active[i], active[k], compiled)
            return _spec_covered_by(specs[i], specs[k])
        keep_list: list[int] = []
        for i in ordered:
            if not any(_covers(i, k) for k in keep_list):
                keep_list.append(i)
        keep_i = keep_list[0]
        keep_id = ids[keep_i]
        retire = [ids[i] for i in sorted(members)
                  if i not in keep_list and any(_covers(i, k) for k in keep_list)]
        retire_candidates.extend(retire)
        reasons: list[str] = []
        for a in sorted(members):
            for b in sorted(members):
                if a < b and (a, b) in pair_reason:
                    reasons.extend(pair_reason[(a, b)])
        cluster = {
            "keep": keep_id,
            "retire": retire,
            "members": [ids[i] for i in sorted(members)],
            "reasons": sorted(set(reasons)),
        }
        if len(keep_list) > 1:
            cluster["keep_ids"] = [ids[i] for i in keep_list]
        duplicate_clusters.append(cluster)
    duplicate_clusters.sort(key=lambda c: (str(c["keep"]), c["retire"]))

    # ── 2. 四类规则冲突 ────────────────────────────────────────────────
    conflicts: list[dict] = []
    seen_conflicts: set[tuple] = set()

    def add(conflict: dict) -> None:
        key = (conflict.get("type"), tuple(conflict.get("rule_ids") or []), str(conflict.get("detail") or ""))
        if key in seen_conflicts:
            return
        seen_conflicts.add(key)
        conflicts.append(conflict)

    # 2.1 max_len: 同一 where(以及同一适用方向)下多条规则, 字数范围不可能同时满足
    for i in range(len(active)):
        for j in range(i + 1, len(active)):
            if not _applicability_overlap(active[i], active[j]):
                continue                                # 产品向 / 流量向各管各的稿, 不是同一场冲突
            if _hard_soft_pair(active[i], active[j]):
                continue                                # 团队硬 × 个人软: 只在 2.4 记一次
            detail = _max_len_conflict(specs[i], specs[j])
            if detail:
                add({"type": "max_len_conflict", "rule_ids": [ids[i], ids[j]], "detail": detail,
                     "where": specs[i].get("where"), "direction": active[i].get("applicability") or ""})

    # 2.2 禁必词直接打架: required_phrase.any 词项命中 forbidden_word / forbidden_regex
    for i in range(len(active)):
        si = specs[i]
        if not si or si.get("kind") != "required_phrase":
            continue
        terms = [str(x) for x in si.get("any") or []]
        for j in range(len(active)):
            sj = specs[j]
            if not sj or sj.get("kind") not in ("forbidden_word", "forbidden_regex"):
                continue
            if not _applicability_overlap(active[i], active[j]):
                continue                                # 必含只管产品向、禁用只管流量向: 不冲突
            if _hard_soft_pair(active[i], active[j]):
                continue                                # 团队硬 × 个人软: 只在 2.4 记一次
            if not (_spec_where(si) & _spec_where(sj)):
                continue                                # 必含在标题、只在正文禁: 两规并不打架(Codex review P2)
            hits = _phrase_hits_forbidden(terms, sj)
            if hits:
                add({"type": "required_vs_forbidden",
                     "rule_ids": [ids[i], ids[j]] if i != j else [ids[i]],
                     "required_rule": ids[i], "forbidden_rule": ids[j],
                     "detail": "; ".join(hits[:6])})

    # 2.3 是非题反向冲突: 同一 scope、问题文本相似度 >= ASK_SIM_THRESHOLD 但 pass_if 一条是、一条否
    qs: list[tuple[int, dict]] = []
    for i, r in enumerate(active):
        for q in _compiled_questions(_compiled_result(r, compiled)):
            qs.append((i, q))
    for x in range(len(qs)):
        ia, qa = qs[x]
        for y in range(x + 1, len(qs)):
            ib, qb = qs[y]
            if ia == ib:
                continue
            if not _applicability_overlap(active[ia], active[ib]):
                continue
            if qa["scope"] != qb["scope"] or qa["pass_if"] == qb["pass_if"]:
                continue
            sim = _ask_similarity(qa["ask"], qb["ask"])
            if sim >= ASK_SIM_THRESHOLD:
                add({"type": "question_reverse", "rule_ids": [ids[ia], ids[ib]], "scope": qa["scope"],
                     "asks": [qa["ask"], qb["ask"]], "pass_if": [qa["pass_if"], qb["pass_if"]],
                     "similarity": round(sim, 3),
                     "detail": f"同一 scope={qa['scope']} 的问题相似度 {sim:.2f} 但 pass_if 相反"})

    # 2.4 硬软层级遮蔽: 团队 hard 与个人 soft 在同一关键词 / 字数范围上反向要求
    for i in range(len(active)):
        for j in range(len(active)):
            if i == j:
                continue
            hi, lj = active[i], active[j]
            if not (str(hi.get("severity") or "soft").lower() == "hard" and _layer(hi) == "team"
                    and str(lj.get("severity") or "soft").lower() != "hard" and _layer(lj) == "personal"):
                continue
            sh, sl = specs[i], specs[j]
            hits: list[str] = []
            if sh and sl and _applicability_overlap(hi, lj):
                if (sh.get("kind") == "required_phrase" and sl.get("kind") in ("forbidden_word", "forbidden_regex")
                        and (_spec_where(sh) & _spec_where(sl))):
                    hits += _phrase_hits_forbidden([str(x) for x in sh.get("any") or []], sl)
                if (sl.get("kind") == "required_phrase" and sh.get("kind") in ("forbidden_word", "forbidden_regex")
                        and (_spec_where(sh) & _spec_where(sl))):
                    hits += _phrase_hits_forbidden([str(x) for x in sl.get("any") or []], sh)
                ml = _max_len_conflict(sh, sl)
                if ml:
                    hits.append(ml)
            if hits:
                add({"type": "hard_soft_masking", "rule_ids": [ids[i], ids[j]],
                     "hard_rule": ids[i], "soft_rule": ids[j], "detail": "; ".join(hits[:6])})

    counts: dict[str, int] = {}
    for c in conflicts:
        counts[c["type"]] = counts.get(c["type"], 0) + 1
    return {
        "total": len(active),
        "hard": hard_n,
        "soft": len(active) - hard_n,
        "duplicate_clusters": duplicate_clusters,
        "retire_candidates": retire_candidates,
        "conflicts": conflicts,
        "conflict_counts": counts,
        "slimming_recommended": len(active) >= SLIM_THRESHOLD,
    }
