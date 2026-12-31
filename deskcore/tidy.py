"""整理规则(docs/deskcore.md §3.69): 找出说同一件事的、互相打架的、很久没带上的, 每两周随开项目 / 写评论给模型几处, 由它在交付之后
问正在写的这位写手。这里只挑, 不改库、不判意思: 是不是真的重复由模型看过原文再定, 改不改由写手点头。

只挑这位写手自己改得了的(sharing.can_manage, 不看管理员): 团队的硬约束从不建议动。
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta

import numpy as np

import db

from . import ruleaudit

EVERY_DAYS = 14                 # 同一位写手、同一个项目, 写内容和写评论各隔这么久问一次
ITEMS_MAX = 3                   # 一次最多几处
ALIKE = 0.88                    # 生产库 12-28 量过: 0.92 以上基本都是重复, 0.88~0.92 多半是同一话题的两条, 所以要模型先看一遍
STALE_DAYS = 60                 # 记了这么久、现在还排不进名额的
TEXT_MAX = 200

ALIKE_KIND, CLASH_KIND, STALE_KIND = "很像", "可能打架", "一直带不上"
TASK = ("这一批交付之后再做, 不要放进开场, 也不要耽误写稿。items 是这个项目的规则里可能要收拾的几处, 你先看原文判断: 「很像」的是不是真在说"
        "同一件事, 「可能打架」的是不是真的没法同时守, 「一直带不上」的是名额让别的规则占满了、写稿时一直没用上。确实是的, 在交付那条"
        "回复的最后用一两句大白话问用户, 比如「有两条规则说的是同一件事，只留第一条行吗？」; 你这次写稿时看到别的规则互相矛盾, 也在这里"
        "一起问。用户点了头才改: 不要的那条用 set_rule_state 的 retire(只有 can_change 是 true 的改得了); 两条都要留的, 两条各调一次 "
        "keep(带上这个项目的 project_id), 以后不再问。看过原文不是一回事的, 不用问, 直接各调一次 keep。用户没理会就算了, 不追问, 也不用找负责人。")


def mark(rule: dict) -> str:
    """「看过, 要留着」记的那个键: 哪一条、什么原文。改过字就重新算。"""
    text = str(rule.get("content") or "").strip()
    return f"{rule.get('id')}:{hashlib.sha256(text.encode('utf-8')).hexdigest()[:8]}"


def _alike_pairs(rows: list[dict]) -> list[tuple[float, int, int]]:
    """两两像不像(向量的余弦), 从最像的排起。没有向量的不比; 方向(产品向 / 流量向 / 精品向)不一样的不算: 各管一边, 收掉一条那边就没有了。"""
    vectors = [(i, v) for i, r in enumerate(rows) if (v := ruleaudit._vec(r)) is not None]
    size = max((len(v) for _i, v in vectors), default=0)
    vectors = [(i, v) for i, v in vectors if len(v) == size and any(v)]
    if len(vectors) < 2:
        return []
    m = np.asarray([v for _i, v in vectors], dtype=np.float64)
    m /= np.linalg.norm(m, axis=1, keepdims=True)
    near = np.triu(m @ m.T, 1)
    pairs = ((float(near[a, b]), vectors[a][0], vectors[b][0]) for a, b in zip(*np.where(near >= ALIKE)))
    return sorted((p for p in pairs if ruleaudit._same_applicability(rows[p[1]], rows[p[2]])), reverse=True)


def find(rows: list[dict], left_out: list[dict], *, can, kept, now: datetime) -> list[dict]:
    """``rows``: 这次写作用得上的规则(整行, 带 embedding); ``left_out``: 里面现在排不进名额的那几条; ``can(row)``: 这位写手改不改
    得了; ``kept``: 看过要留着的。回最多 ``ITEMS_MAX`` 处, 一条规则只出现一次。"""
    by_id = {str(r.get("id")): r for r in rows}
    found = [(CLASH_KIND, [by_id[x] for x in c["rule_ids"] if x in by_id])
             for c in ruleaudit.audit_rules([{k: v for k, v in r.items() if k != "embedding"} for r in rows])["conflicts"]]
    found += [(ALIKE_KIND, [rows[i], rows[j]]) for _score, i, j in _alike_pairs(rows)]
    before = now - timedelta(days=STALE_DAYS)
    old = [(at, r) for r in left_out if (at := db.parse_ts(r.get("created_at"))) is not None and at < before]
    found += [(STALE_KIND, [r]) for _at, r in sorted(old, key=lambda x: x[0])]
    items, seen = [], set()
    for kind, group in found:
        ids = {str(r.get("id")) for r in group}
        if (len(group) < (1 if kind == STALE_KIND else 2) or ids & seen or not any(can(r) for r in group)
                or all(mark(r) in kept for r in group)):
            continue
        seen |= ids
        items.append({"kind": kind, "rules": [
            {"memory_id": str(r.get("id")), "content": str(r.get("content") or "").strip()[:TEXT_MAX],
             "must": (r.get("severity") or "soft").lower() == "hard", "can_change": bool(can(r))} for r in group]})
        if len(items) == ITEMS_MAX:
            break
    return items
