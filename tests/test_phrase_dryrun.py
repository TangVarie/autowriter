"""deskcore/phrase_dryrun.py 单元测试（W-62 ① / D-166；全合成样本、零库零模型）。

aw#179 review 之后补的几条统计口径各有一条测试钉住:
挑词 / 核验两批不重叠(F1)、每层对照各自够数(F2)、按篇重抽样的区间(F3)、只动标点不算改(漏掉的第 2 条)、
候选说法去重叠碎片和品牌 / 产品叫法(漏掉的第 1 条)、模块不接线(F5)。
W-62 ① 跑数之前补的三条(品类多时的多重比较、切碎又改字时的速度、脏品类和 lag_days)在文件末尾, 每条都带一个
「把修的那处改回去, 测试就红」的变异检查。
"""

from __future__ import annotations

import ast
import json
import random
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from difflib import SequenceMatcher
from pathlib import Path

import pytest

from deskcore import phrase_dryrun as pd

REPO = Path(__file__).resolve().parent.parent
T0 = datetime(2026, 9, 1, tzinfo=timezone.utc)
# 合成句子用的字(随机拼, 不是任何真实文本)
_POOL = (
    "天地人和春夏秋冬山水花草风云日月星辰江河湖海东南西北上下左右大小多少长短高低远近新旧快慢冷热明暗轻重"
    "黑白红黄蓝绿金银铜铁木石土火光影声色香味甜苦酸辣早晚前后里外开关进出来去走跑看听说写读画唱跳"
)


def _manual(*phrases: str) -> pd.CandidateSet:
    return pd.CandidateSet.manual(phrases)


def _random_pairs(seed: int, *, p_base: float, p_phrase: float, n_phrases: int, phrase_share: float,
                  n_per_cat: int = 60, cats=("CAT_A", "CAT_B", "CAT_C")):
    """随机字拼的稿; 带说法的句子以 p_phrase、别的句子以 p_base 的概率被整句重写。返回 (pairs, 真说法)。"""
    rng = random.Random(seed)
    phrases = ["".join(rng.choice(_POOL) for _ in range(4)) for _ in range(n_phrases)]
    pairs = []
    for cat in cats:
        for k in range(n_per_cat):
            draft, pub = [], []
            for _ in range(6):
                sent = "".join(rng.choice(_POOL) for _ in range(rng.randint(12, 20)))
                has = rng.random() < phrase_share
                if has:
                    pos = rng.randint(0, len(sent))
                    sent = sent[:pos] + rng.choice(phrases) + sent[pos:]
                draft.append(sent)
                rewrite = rng.random() < (p_phrase if has else p_base)
                pub.append("".join(rng.choice(_POOL) for _ in range(len(sent))) if rewrite else sent)
            pairs.append({
                "category": cat,
                "draft_body": "。".join(draft) + "。",
                "published_body": "。".join(pub) + "。",
                "publish_time": T0 + timedelta(days=k),
            })
    return pairs, phrases


# ── 分层对照 ────────────────────────────────────────────────────────────────────────────────

def test_stratum_baseline_neutralizes_position_confounder():
    """开头句本身 100% 被改、中间句 0% 被改：候选词只在开头句出现时，分层净抬升应为 0 且不过线。"""
    pairs = []
    for i in range(6):
        pairs.append({
            "category": "CAT_A",
            "draft_body": f"其实说白了这事真挺简单第{i}版。中段讲一个具体的生活细节过程。尾段交代普通收尾。",
            "published_body": f"换一种完全不同的开篇讲法版本{i}。中段讲一个具体的生活细节过程。尾段交代普通收尾。",
        })
    for i in range(6):
        pairs.append({
            "category": "CAT_A",
            "draft_body": f"普通的开场第一句话示例第{i}版。中段讲另一个具体日常画面过程。尾段交代普通收尾。",
            "published_body": f"重新写了一段全新的开场句子{i}。中段讲另一个具体日常画面过程。尾段交代普通收尾。",
        })

    res = pd.evaluate_phrase_edits(pairs, _manual("其实说白了"), min_categories_for_go=1)
    cat = res["categories"]["CAT_A"]
    assert cat["phrase_hits"] == 6
    assert cat["sentence_changed_rate"] == 1.0
    # 不分层的基线只看到大多没改的中段 / 结尾; 同层基线拿开头比开头 = 1.0
    assert cat["raw_baseline_changed_rate"] < 0.35
    assert cat["stratum_baseline_changed_rate"] == 1.0
    assert cat["sentence_changed_lift"] == 0.0
    assert cat["lift_ci_low"] == 0.0
    assert cat["passed_category_gate"] is False
    assert res["gate_passed"] is False


def test_word_level_disappearance_is_diagnostic_only():
    """改了句子别处但保留了说法: 句子算被改; 「说法不见了」那组诊断数必须是 0。"""
    pairs = []
    for i in range(6):
        pairs.append({
            "category": "CAT_B",
            "draft_body": (
                f"开场交代一下今天的合成记录第{i}篇。"
                f"老实讲这个普通记录过程里第{i}次我先测了半小时再放回桌面。"
                f"结尾写一句合成的日常收束。"
            ),
            "published_body": (
                f"开场交代一下今天的合成记录第{i}篇。"
                f"老实讲这个普通记录过程里第{i}次我先测了二十分钟再收好。"
                f"结尾写一句合成的日常收束。"
            ),
        })
    res = pd.evaluate_phrase_edits(pairs, _manual("老实讲"), min_categories_for_go=1)
    cat = res["categories"]["CAT_B"]
    assert cat["phrase_hits"] == 6
    assert cat["phrase_sentence_changed"] == 6
    assert cat["phrase_word_kept_on_edit"] == 6
    assert cat["phrase_word_removed"] == 0
    assert cat["sentence_changed_rate"] == 1.0
    assert cat["phrase_removed_rate"] == 0.0
    assert res["gate_metric"] == "sentence_changed_lift"
    assert cat["passed_category_gate"] is False      # 中段 medium 没有对照: 对不上


def _middle_phrase_pairs(cat_name: str, drop_phrase: bool, n: int = 6):
    rows = []
    for i in range(n):
        mid_pub = f"这一句完全改成了平实描述版本{i}号。" if drop_phrase else f"毫无悬念这次记录里第{i}次过程非常平稳。"
        rows.append({
            "category": cat_name,
            "draft_body": (
                f"开场交代普通合成场景记录{i}号。"
                f"毫无悬念这次记录里第{i}次过程非常平稳。"
                f"另外补充一句不含候选词的同等长度中段句子{i}。"
                "结尾写一句普通收束记录。"
            ),
            "published_body": (
                f"开场交代普通合成场景记录{i}号。"
                f"{mid_pub}"
                f"另外补充一句不含候选词的同等长度中段句子{i}。"
                "结尾写一句普通收束记录。"
            ),
        })
    return rows


def test_multi_category_gate_requires_at_least_two_categories():
    """同一分层下带说法的句子真被改掉: 只有 1 个品类过线时整体不放行, ≥2 个品类才 gate_passed=True。"""
    one_cat = _middle_phrase_pairs("CAT_1", True) + _middle_phrase_pairs("CAT_2", False)
    r1 = pd.evaluate_phrase_edits(one_cat, _manual("毫无悬念"))
    assert r1["passing_categories"] == 1
    assert r1["gate_passed"] is False

    two_cats = _middle_phrase_pairs("CAT_1", True) + _middle_phrase_pairs("CAT_2", True)
    r2 = pd.evaluate_phrase_edits(two_cats, _manual("毫无悬念"))
    assert r2["passing_categories"] == 2
    assert r2["gate_passed"] is True
    for cat in ("CAT_1", "CAT_2"):
        c = r2["categories"][cat]
        assert c["sentence_changed_lift"] == 1.0
        assert c["lift_ci_low"] == 1.0
        assert c["matched_hit_drafts"] == 6


def test_too_few_hit_drafts_fail_even_with_a_clean_interval():
    """命中只来自 4 篇稿(< MIN_HIT_DRAFTS)时, 区间再干净也不放行。"""
    pairs = _middle_phrase_pairs("CAT_1", True, n=4) + _middle_phrase_pairs("CAT_2", True, n=4)
    # 对照另外补够篇数, 让层能对上
    for cat in ("CAT_1", "CAT_2"):
        for i in range(3):
            body = f"开场交代普通合成场景补充{i}号。另外补充一句不含候选词的同等长度中段补句{i}。结尾写一句普通收束记录。"
            pairs.append({"category": cat, "draft_body": body, "published_body": body})
    res = pd.evaluate_phrase_edits(pairs, _manual("毫无悬念"))
    for cat in ("CAT_1", "CAT_2"):
        c = res["categories"][cat]
        assert c["matched_hit_drafts"] == 4 < pd.MIN_HIT_DRAFTS
        assert c["lift_ci_low"] == 1.0
        assert c["passed_category_gate"] is False
    assert res["gate_passed"] is False


def test_hit_draft_minimum_counts_drafts_not_sentences():
    """4 篇稿各有 2 句带说法的中段句、全被改(命中句共 8 句 ≥ MIN_HIT_DRAFTS), 区间干净: 按篇只有 4 篇, 照样不放行。"""
    pairs = []
    for cat in ("CAT_1", "CAT_2"):
        for i in range(4):
            pairs.append({
                "category": cat,
                "draft_body": (
                    f"开场交代普通合成场景记录{i}号。"
                    f"毫无悬念这次记录里第{i}次过程非常平稳。"
                    f"毫无悬念另一段记录里第{i}回节奏也很稳。"
                    f"另外补充一句不含候选词的同等长度中段句子{i}。"
                    "结尾写一句普通收束记录。"
                ),
                "published_body": (
                    f"开场交代普通合成场景记录{i}号。"
                    f"这一句完全改成了平实描述版本{i}号。"
                    f"后面那句也整个换了别的讲法{i}号。"
                    f"另外补充一句不含候选词的同等长度中段句子{i}。"
                    "结尾写一句普通收束记录。"
                ),
            })
        for i in range(3):
            body = f"开场交代普通合成场景补充{i}号。另外补充一句不含候选词的同等长度中段补句{i}。结尾写一句普通收束记录。"
            pairs.append({"category": cat, "draft_body": body, "published_body": body})
    res = pd.evaluate_phrase_edits(pairs, _manual("毫无悬念"))
    for cat in ("CAT_1", "CAT_2"):
        c = res["categories"][cat]
        assert c["matched_phrase_hits"] == 8 >= pd.MIN_HIT_DRAFTS
        assert c["matched_hit_drafts"] == 4 < pd.MIN_HIT_DRAFTS
        assert c["matched_coverage"] == 1.0
        assert c["lift_ci_low"] == 1.0
        assert c["passed_category_gate"] is False
    assert res["gate_passed"] is False


def test_gate_uses_sentence_changed_lift_not_word_removal_lift():
    """带说法的句子都是「别处改了、说法留着」, 同层对照一句没改: 放行口径的 sentence_changed_lift = 1,
    诊断用的 word_removal_lift = 0, 闸照样过(不能拿「说法不见了」来放行)。"""
    pairs = []
    for cat in ("CAT_1", "CAT_2"):
        for i in range(6):
            pairs.append({
                "category": cat,
                "draft_body": (
                    f"开场交代一下今天的合成记录第{i}篇。"
                    f"老实讲这个普通记录过程里第{i}次我先测了半小时再放回桌面。"
                    f"另外补充一句不含候选词的同等长度中段句子{i}。"
                    "结尾写一句合成的日常收束。"
                ),
                "published_body": (
                    f"开场交代一下今天的合成记录第{i}篇。"
                    f"老实讲这个普通记录过程里第{i}次我先测了二十分钟再收好。"
                    f"另外补充一句不含候选词的同等长度中段句子{i}。"
                    "结尾写一句合成的日常收束。"
                ),
            })
    res = pd.evaluate_phrase_edits(pairs, _manual("老实讲"))
    for cat in ("CAT_1", "CAT_2"):
        c = res["categories"][cat]
        assert c["matched_phrase_hits"] == 6
        assert c["phrase_word_kept_on_edit"] == 6
        assert c["phrase_word_removed"] == 0
        assert c["stratum_baseline_changed_rate"] == 0.0
        assert c["sentence_changed_lift"] == 1.0
        assert c["word_removal_lift"] == 0.0
        assert c["lift_ci_low"] == 1.0
        assert c["passed_category_gate"] is True
    assert res["gate_passed"] is True


def test_unmatched_strata_cannot_pass_gate_via_raw_baseline():
    """缺失同层对照（所有开头句都含候选词）不得退回总体基线放行。"""
    pairs = []
    for cat in ("CAT_1", "CAT_2"):
        for i in range(6):
            pairs.append({
                "category": cat,
                "draft_body": f"其实说白了这段开场句第{i}版。中段写一句常规日常观察记录。结尾写一句常规日常收束。",
                "published_body": f"完全重写的开场表达版本{i}。中段写一句常规日常观察记录。结尾写一句常规日常收束。",
            })
    res = pd.evaluate_phrase_edits(pairs, _manual("其实说白了"))
    assert res["gate_passed"] is False
    assert res["passing_categories"] == 0
    for cat in ("CAT_1", "CAT_2"):
        c = res["categories"][cat]
        assert c["phrase_hits"] == 6
        assert c["matched_phrase_hits"] == 0
        assert c["unmatched_stratum_hits"] == 6
        assert c["matched_coverage"] == 0.0
        assert c["stratum_baseline_changed_rate"] is None
        assert c["sentence_changed_lift"] is None
        assert c["passed_category_gate"] is False


def test_control_minimum_holds_per_stratum_not_summed():
    """review F2: 开头层 10 句命中全被改、只有 1 句对照; 中段层 1 句命中、对照很多。
    以前把各层对照加起来和门槛比, 开头那层靠 1 句对照定基线也能过; 现在开头层对不上, 覆盖率不够。"""
    pairs = []
    for cat in ("CAT_1", "CAT_2"):
        for i in range(10):
            pairs.append({
                "category": cat,
                "draft_body": f"其实说白了这段开场句第{i}版。中段写一句常规日常观察记录{i}号。结尾写一句常规日常收束。",
                "published_body": f"完全重写的开场表达版本{i}。中段写一句常规日常观察记录{i}号。结尾写一句常规日常收束。",
            })
        pairs.append({
            "category": cat,
            "draft_body": "不含候选词的普通开场句子。其实说白了中段这一句原样保留下来了。结尾写一句常规日常收束。",
            "published_body": "不含候选词的普通开场句子。其实说白了中段这一句原样保留下来了。结尾写一句常规日常收束。",
        })
    res = pd.evaluate_phrase_edits(pairs, _manual("其实说白了"))
    for cat in ("CAT_1", "CAT_2"):
        c = res["categories"][cat]
        assert c["phrase_hits"] == 11
        assert c["matched_phrase_hits"] == 1          # 只有中段那层对上
        assert c["unmatched_stratum_hits"] == 10      # 开头层只有 1 句对照, 不算对上
        assert c["matched_coverage"] < pd.MIN_MATCHED_COVERAGE
        assert c["passed_category_gate"] is False
    assert res["gate_passed"] is False


def test_stratum_controls_must_come_from_enough_drafts():
    """一层的对照句数够了, 但全来自同一篇稿(< MIN_STRATUM_CONTROL_DRAFTS 篇): 这层不算对上。"""
    pairs = []
    for i in range(6):
        pairs.append({
            "category": "CAT_1",
            "draft_body": f"开场交代普通合成场景记录{i}号。毫无悬念这次记录里第{i}次过程非常平稳。结尾写一句普通收束记录。",
            "published_body": f"开场交代普通合成场景记录{i}号。这一句完全改成了平实描述版本{i}号。结尾写一句普通收束记录。",
        })
    body = "开场交代普通合成场景补充号。" + "".join(
        f"另外补充一句不含候选词的同等长度中段句子{k}。" for k in range(6)) + "结尾写一句普通收束记录。"
    pairs.append({"category": "CAT_1", "draft_body": body, "published_body": body})
    res = pd.evaluate_phrase_edits(pairs, _manual("毫无悬念"), min_categories_for_go=1)
    c = res["categories"]["CAT_1"]
    assert c["phrase_hits"] == 6
    assert c["matched_phrase_hits"] == 0
    assert c["passed_category_gate"] is False


# ── 按篇重抽样的区间(review F3) ─────────────────────────────────────────────────────────────

def _clustered_pairs(cat: str, spread: bool):
    """10 句带说法的中段句全被改。spread=False: 10 句挤在同一篇稿里, 另有 4 篇各 1 句没改;
    spread=True: 10 篇稿各 1 句被改, 另有 4 篇各 1 句没改。对照都是没改的中段句。"""
    rows = []

    def _doc(i: int, n_hit: int, changed: bool):
        hits_d = [f"老实讲第{i}篇的第{k}个中段日常记录句子" for k in range(n_hit)]
        hits_p = [f"整句换成了别的写法第{i}篇第{k}句" if changed else s for k, s in enumerate(hits_d)]
        ctrl = [f"不含说法的中段日常记录句子第{i}篇{k}号" for k in range(2)]
        head, tail = f"开场写一句普通的合成开头第{i}篇。", "结尾写一句普通收束。"
        return {
            "category": cat,
            "draft_body": head + "。".join(hits_d + ctrl) + "。" + tail,
            "published_body": head + "。".join(hits_p + ctrl) + "。" + tail,
        }

    if spread:
        rows += [_doc(i, 1, True) for i in range(10)]
    else:
        rows.append(_doc(0, 10, True))
    rows += [_doc(100 + i, 1, False) for i in range(4)]
    return rows


def test_sentences_from_one_draft_are_not_independent_evidence():
    """一篇稿里 10 句全被改、别的 4 篇没改: 按句算净抬升很高, 但按篇重抽样的区间下界到 0, 不放行;
    同样 10 句分散在 10 篇稿里时才放行。"""
    clustered = _clustered_pairs("CAT_1", False) + _clustered_pairs("CAT_2", False)
    r = pd.evaluate_phrase_edits(clustered, _manual("老实讲"))
    for cat in ("CAT_1", "CAT_2"):
        c = r["categories"][cat]
        assert c["matched_phrase_hits"] == 14
        assert c["matched_hit_drafts"] == 5
        assert c["sentence_changed_lift"] > 0.5
        assert c["lift_ci_low"] <= 0.0
        assert c["passed_category_gate"] is False
    assert r["gate_passed"] is False

    spread = _clustered_pairs("CAT_1", True) + _clustered_pairs("CAT_2", True)
    r2 = pd.evaluate_phrase_edits(spread, _manual("老实讲"))
    for cat in ("CAT_1", "CAT_2"):
        c = r2["categories"][cat]
        assert c["matched_hit_drafts"] == 14
        assert c["lift_ci_low"] > 0.0
        assert c["passed_category_gate"] is True
    assert r2["gate_passed"] is True


def test_bootstrap_is_deterministic_for_same_input():
    pairs = _clustered_pairs("CAT_1", True) + _clustered_pairs("CAT_2", True)
    a = pd.evaluate_phrase_edits(pairs, _manual("老实讲"))
    b = pd.evaluate_phrase_edits(pairs, _manual("老实讲"))
    assert a == b


# ── 只动标点不算改(review 漏掉的第 2 条) ───────────────────────────────────────────────────

def test_punctuation_only_merges_do_not_inflate_the_baseline():
    """10 篇里 4 篇真删了带说法的那句里的说法; 对照句一个字没改, 只在 6 篇里用逗号和下一句合成一句。
    以前基线把合句算成删改(0.6), 净抬升成了负数; 现在两边都不算只动标点的改动。"""
    pairs = []
    for cat in ("CAT_1", "CAT_2"):
        for i in range(10):
            phrase_pub = f"这一句今天的中段记录是第{i}篇。" if i < 4 else f"说句实话这一句今天的中段记录是第{i}篇。"
            control = f"普通的中段对照句子第{i}篇已经写完"
            tail = "结尾写一句普通收束。"
            pairs.append({
                "category": cat,
                "draft_body": f"开场写一句普通的合成开头第{i}篇。说句实话这一句今天的中段记录是第{i}篇。{control}。{tail}",
                "published_body": (
                    f"开场写一句普通的合成开头第{i}篇。{phrase_pub}"
                    + (f"{control}，{tail}" if i >= 4 else f"{control}。{tail}")
                ),
            })
    res = pd.evaluate_phrase_edits(pairs, _manual("说句实话"))
    for cat in ("CAT_1", "CAT_2"):
        c = res["categories"][cat]
        assert c["non_phrase_punct_only"] >= 6
        assert c["non_phrase_changed"] == 0
        assert c["stratum_baseline_changed_rate"] == 0.0
        assert c["sentence_changed_rate"] == 0.4
        assert c["sentence_changed_lift"] == 0.4
        assert c["passed_category_gate"] is True


_A = "今天下班我先去菜市场买水果"
_B = "回家做一顿普通晚饭"
# (说明, 稿, 帖, 每一句的判法)。标「修」的两组是 Codex 第四轮那次修的(修之前判错), 其余几行把各种交界情况钉住。
_BOUNDARY_CASES = [
    # 修: replace 换进来的那一侧也要归属。稿那边只换了前一句的字, 帖那边多出来的字贴在后一句开头 / 前一句末尾。
    ("替换前句末尾+后句开头加字", f"{_A}。{_B}。", "今天下班我先去菜市场买香蕉。接着回家做一顿普通晚饭。",
     ["edited", "edited"]),
    ("替换后句开头+前句末尾加字", f"{_A}。{_B}。", f"{_A}啦。到家做一顿普通晚饭。", ["edited", "edited"]),
    ("短片段换了字贴到前句", f"{_A}。哈哈。{_B}。", f"{_A}嘿嘿。{_B}。", ["edited", "unchanged"]),
    ("短片段换了字贴到后句", f"{_A}。哈哈。{_B}。", f"{_A}。嘿嘿{_B}。", ["unchanged", "edited"]),
    ("合句处替换, 没标点, 两边都算", f"{_A}。{_B}。", "今天下班我先去菜市场买香蕉接着回家做一顿普通晚饭。",
     ["edited", "edited"]),
    ("合句处替换后句开头, 没标点, 两边都算", f"{_A}。{_B}。", f"{_A}到家做一顿普通晚饭。", ["edited", "edited"]),
    # 修: 纯插 / 纯删两头的字一样时对齐可以左右挪, 要挑合标点和句界的摆法。
    ("单独加的一句末字和前句末字一样", "今天下班去买了。回家做一顿普通的家常晚饭吧。",
     "今天下班去买了，真是累坏了。回家做一顿普通的家常晚饭吧。", ["punct_only", "unchanged"]),
    ("后句开头加的字末字和前句末字一样", "今天下班去买了。回家做一顿普通的家常晚饭。",
     "今天下班去买了。累了回家做一顿普通的家常晚饭。", ["unchanged", "edited"]),
    ("删掉和前句结尾一样的短片段再合句", "今天真开心哈哈。哈哈。明天继续努力工作吧。", "今天真开心哈哈明天继续努力工作吧。",
     ["punct_only", "punct_only"]),
    ("合句处同一个说法只留一份, 看逗号算前句删的", "今天下班我先去菜市场买水果说句实话。说句实话回家做一顿普通晚饭。",
     "今天下班我先去菜市场买水果，说句实话回家做一顿普通晚饭。", ["edited", "punct_only"]),
    # 其余交界情况(之前就对)
    ("前句末尾加字", f"{_A}。{_B}。", f"{_A}呢。{_B}。", ["edited", "unchanged"]),
    ("后句开头加字", f"{_A}。{_B}。", f"{_A}。接着{_B}。", ["unchanged", "edited"]),
    ("两句之间单独加一句", f"{_A}。{_B}。", f"{_A}。真开心。{_B}。", ["unchanged", "unchanged"]),
    ("一句中间插进单独一句", f"{_A}。{_B}。", f"今天下班我先去。真开心。菜市场买水果。{_B}。", ["edited", "unchanged"]),
    ("合句处加字, 没标点, 两边都算", f"{_A}。{_B}。", f"{_A}真开心{_B}。", ["edited", "edited"]),
    ("只合句", f"{_A}。{_B}。", f"{_A}{_B}。", ["punct_only", "punct_only"]),
    ("只拆句", f"{_A}。{_B}。", "今天下班我先去。菜市场买水果。回家做一顿。普通晚饭。", ["punct_only", "punct_only"]),
    ("删掉整个短片段再合句", f"{_A}。哈哈。{_B}。", f"{_A}，{_B}。", ["punct_only", "punct_only"]),
    ("删掉整个短片段, 后句改了", f"{_A}。哈哈。{_B}。", f"{_A}。回家做一顿普通的晚饭。", ["unchanged", "edited"]),
    ("一处替换跨两句", f"{_A}。{_B}。", "今天下班我先去菜市场买香蕉。到家做一顿普通晚饭。", ["edited", "edited"]),
]


@pytest.mark.parametrize("label,draft,pub,want", _BOUNDARY_CASES, ids=[c[0] for c in _BOUNDARY_CASES])
def test_punct_only_alignment_at_fragment_boundaries(label, draft, pub, want):
    """交界处的每种对齐(删 / 插 / 替换, 跨句、贴着句头句尾、整段短片段): 真改了字的不能判成 punct_only,
    只动了标点的不能判成改过; 合句处没标点分不清的两边都算改过。"""
    assert [x["outcome"] for x in pd.classify_draft_sentences(draft, pub)] == want


def test_tiny_fragment_split_is_punct_only_and_fast():
    """发布版每 3 个字切一刀、字没改(review F6 的慢例): 整篇都判成 punct_only, 不走兜底窗口枚举。"""
    body = "。".join(f"这是第{i}句合成的日常记录内容用来测试切分速度的样本文字" for i in range(80)) + "。"
    norm = body.replace("。", "")
    pub = "～".join(norm[i:i + 3] for i in range(0, len(norm), 3))
    out = pd.classify_draft_sentences(body, pub)
    assert len(out) == 80
    assert {x["outcome"] for x in out} == {"punct_only"}


def test_short_draft_fragments_join_punct_only_alignment():
    """tvlink.sentences 丢掉 <6 字的短片段(「真好啊」): 合句时这几个字不能被当成发布帖多出来的字。
    两句字一个没变 → 都是 punct_only; 短片段本身不进句子统计。旁边真改了字的句子照样算改过。"""
    draft = "今天下班我先去菜市场买水果。真好啊。然后回家做一顿普通晚饭。"
    merged = "今天下班我先去菜市场买水果真好啊然后回家做一顿普通晚饭。"
    assert [x["outcome"] for x in pd.classify_draft_sentences(draft, merged)] == ["punct_only", "punct_only"]

    edited = "今天下班我先去菜市场买水果真好啊然后回家做一顿丰盛晚饭。"
    assert [x["outcome"] for x in pd.classify_draft_sentences(draft, edited)] == ["punct_only", "edited"]

    res = pd.evaluate_phrase_edits(
        [{"category": "CAT_A", "draft_body": draft, "published_body": merged}], _manual("说句实话")
    )
    c = res["categories"]["CAT_A"]
    assert c["total_sentences"] == 2
    assert c["non_phrase_punct_only"] == 2
    assert c["non_phrase_changed"] == 0


# ── 句子分类: 拆句 / 合句 / 共用说法 ────────────────────────────────────────────────────────

def test_split_published_sentences_keep_phrase_without_false_removal():
    """标点拆句保留候选词不记词级删除; 真删了才记。只拆不改字的算 punct_only。"""
    kept_split = [
        {   # 拆成两句, 还加了两个字: 算改过, 但说法还在
            "category": "CAT_SPLIT",
            "draft_body": "老实讲今天下班我先去了菜市场然后买了苹果香蕉西瓜回家做饭。尾句普通收束。",
            "published_body": "老实讲今天下班。记得我先去了菜市场然后买了苹果香蕉西瓜回家做饭。尾句普通收束。",
        },
        {   # 只用感叹号拆开, 字一个没变: punct_only
            "category": "CAT_SPLIT",
            "draft_body": "老实讲今天下班我先去了菜市场然后买了苹果香蕉西瓜回家做饭。尾句普通收束。",
            "published_body": "老实讲！今天下班我先去了菜市场然后买了苹果香蕉西瓜回家做饭。尾句普通收束。",
        },
    ]
    c = pd.evaluate_phrase_edits(kept_split, _manual("老实讲"))["categories"]["CAT_SPLIT"]
    assert c["phrase_hits"] == 2
    assert c["phrase_sentence_changed"] == 1
    assert c["phrase_punct_only"] == 1
    assert c["phrase_word_kept_on_edit"] == 1
    assert c["phrase_word_removed"] == 0

    dropped_split = [{
        "category": "CAT_DROP",
        "draft_body": "老实讲今天下班我先去了菜市场然后买了苹果香蕉西瓜回家做饭。尾句普通收束。",
        "published_body": "今天下班我先去了菜市场。然后买了苹果香蕉西瓜回家做饭。尾句普通收束。",
    }]
    c = pd.evaluate_phrase_edits(dropped_split, _manual("老实讲"))["categories"]["CAT_DROP"]
    assert c["phrase_sentence_changed"] == 1
    assert c["phrase_word_removed"] == 1

    # 说法被标点从中间拆开 + 别处加了字: 相邻片段合起来还认得出说法
    boundary_split = [{
        "category": "CAT_BOUNDARY",
        "draft_body": "老实讲今天下班我先去了菜市场然后买了苹果香蕉西瓜回家做饭。尾句普通收束。",
        "published_body": "老实讲！今天下班我先去了菜市场然后买了苹果香蕉和西瓜回家做饭。尾句普通收束。",
    }]
    c = pd.evaluate_phrase_edits(boundary_split, _manual("老实讲今天"))["categories"]["CAT_BOUNDARY"]
    assert c["phrase_hits"] == 1
    assert c["phrase_word_kept_on_edit"] == 1
    assert c["phrase_word_removed"] == 0

    # 整句切成 ≤4 字的碎片、还加了字: 兜底窗口要把整段都认回来
    tiny_split = [{
        "category": "CAT_TINY",
        "draft_body": "今天下班记得早点回家做饭。",
        "published_body": "今天下班。记得早点。回家做饭吧。",
    }]
    c = pd.evaluate_phrase_edits(tiny_split, _manual("回家做饭"))["categories"]["CAT_TINY"]
    assert c["phrase_hits"] == 1
    assert c["phrase_word_kept_on_edit"] == 1
    assert c["phrase_word_removed"] == 0

    # 相邻两句共用开头说法、都被切碎: 第一句删了说法不能被第二句掩盖
    tiny_shared = [{
        "category": "CAT_TINY_SHARED",
        "draft_body": "说句实话今天下班记得早点回家做饭。说句实话昨天周末去公园放风筝。",
        "published_body": "今天下班。记得早点。回家做饭。说句实话。昨天周末。去公园。放风筝。",
    }]
    c = pd.evaluate_phrase_edits(tiny_shared, _manual("说句实话"))["categories"]["CAT_TINY_SHARED"]
    assert c["phrase_hits"] == 2
    assert c["phrase_word_removed"] == 1
    assert c["phrase_punct_only"] == 1


def test_unrelated_sentence_sharing_four_char_phrase_cannot_mask_removal():
    """两句共用同一 ≥4 字说法时，前句删词不得借后句掩盖删除。"""
    pairs = [
        {   # 后句加了个「呢」: 改过, 说法还在
            "category": "CAT_SHARED",
            "draft_body": (
                "说句实话今天下班我先去了菜市场买了苹果然后回家做饭。"
                "说句实话昨天周末我在公园跑步看见小朋友一起开心放风筝。"
            ),
            "published_body": (
                "今天下班我先去了菜市场买了苹果然后回家做饭。"
                "说句实话昨天周末我在公园跑步看见小朋友一起开心放风筝呢。"
            ),
        },
        {   # 后句只把自己开头的说法用「！」拆出来: punct_only, 不能借给前句
            "category": "CAT_SHARED",
            "draft_body": (
                "说句实话今天下班我先去了菜市场买了苹果然后回家做饭。"
                "说句实话昨天周末我在公园跑步看见小朋友一起开心放风筝。"
            ),
            "published_body": (
                "今天下班我先去了菜市场买了苹果然后回家做饭。"
                "说句实话！昨天周末我在公园跑步看见小朋友一起开心放风筝。"
            ),
        },
    ]
    c = pd.evaluate_phrase_edits(pairs, _manual("说句实话"))["categories"]["CAT_SHARED"]
    assert c["phrase_hits"] == 4
    assert c["phrase_word_removed"] == 2
    assert c["phrase_word_kept_on_edit"] == 1
    assert c["phrase_punct_only"] == 1


def test_merged_fragment_checks_each_owner_slice_separately():
    """两句合成一句时，只从第一句删掉说法不得被第二句保留的说法掩盖。"""
    pairs = [
        {   # 前句删说法, 后句原样, 逗号合句
            "category": "CAT_MERGE",
            "draft_body": (
                "说句实话今天下班我先去了菜市场买了苹果然后回家做饭。"
                "说句实话昨天周末我在公园跑步看见小朋友一起开心放风筝。"
            ),
            "published_body": (
                "今天下班我先去了菜市场买了苹果然后回家做饭，"
                "说句实话昨天周末我在公园跑步看见小朋友一起开心放风筝。"
            ),
        },
        {   # 调换顺序再合句
            "category": "CAT_MERGE",
            "draft_body": (
                "说句实话今天下班我先去了菜市场买了苹果然后回家做饭。"
                "说句实话昨天周末我在公园跑步看见小朋友一起开心放风筝。"
            ),
            "published_body": (
                "说句实话昨天周末我在公园跑步看见小朋友一起开心放风筝，"
                "今天下班我先去了菜市场买了苹果然后回家做饭。"
            ),
        },
        {   # 前句结尾和后句开头的说法在合句处只留了一份: 1 句只动标点 + 1 句改过。整篇对齐把删掉的那份记在前句,
            # 前句算改过(放行口径对); 剩下那份说法落在前句的切片里, 诊断数把它记成「改了但说法还在」。
            "category": "CAT_MERGE",
            "draft_body": (
                "今天下班我先去了菜市场买了苹果回家做饭说句实话。"
                "说句实话昨天周末我在公园跑步看见小朋友一起放风筝。"
            ),
            "published_body": (
                "今天下班我先去了菜市场买了苹果回家做饭，"
                "说句实话昨天周末我在公园跑步看见小朋友一起放风筝。"
            ),
        },
    ]
    c = pd.evaluate_phrase_edits(pairs, _manual("说句实话"))["categories"]["CAT_MERGE"]
    assert c["phrase_hits"] == 6
    assert c["phrase_sentence_changed"] == 3
    assert c["phrase_punct_only"] == 3
    assert c["phrase_word_removed"] == 2          # 前两对: 删了说法的那句没被另一句保留的说法掩盖
    assert c["phrase_word_kept_on_edit"] == 1


def test_negative_lag_days_pairs_are_skipped():
    pairs = [
        {"category": "CAT_X", "lag_days": -2, "draft_body": "说白了第一句话写完。第二句话写完了。",
         "published_body": "改写后的第一句话。第二句话写完了。"},
        {"category": "CAT_X", "lag_days": 1, "draft_body": "正常的第一句话写完。第二句话写完了。",
         "published_body": "正常的第一句话写完。第二句话写完了。"},
    ]
    res = pd.evaluate_phrase_edits(pairs, _manual("说白了"))
    assert res["skipped_negative_lag"] == 1
    assert res["total_pairs"] == 1
    assert res["total_phrase_hits"] == 0


# ── 挑词和核验分两批(review F1) ────────────────────────────────────────────────────────────

def test_split_pairs_by_time_partitions_and_counts_missing_times():
    pairs = [{"draft_body": f"d{i}", "published_body": f"p{i}", "publish_time": T0 + timedelta(days=i)}
             for i in range(10)]
    pairs.append({"draft_body": "x", "published_body": "y"})
    sp = pd.split_pairs_by_time(pairs)
    assert len(sp.select) == 5 and len(sp.verify) == 5 and sp.without_time == 1
    assert max(p["publish_time"] for p in sp.select) < min(p["publish_time"] for p in sp.verify)

    sp2 = pd.split_pairs_by_time(pairs, cutoff=(T0 + timedelta(days=3)).isoformat())
    assert len(sp2.select) == 3 and len(sp2.verify) == 7
    with pytest.raises(ValueError):
        pd.split_pairs_by_time(pairs, cutoff="not-a-time")


def test_gate_refuses_to_verify_on_selection_rows():
    pairs, _ = _random_pairs(1, p_base=0.4, p_phrase=0.4, n_phrases=60, phrase_share=0.5, n_per_cat=20)
    cands = pd.select_candidate_phrases(pairs, top_k=10)
    assert cands.source == "selected" and cands.selection_pairs == len(pairs)
    with pytest.raises(pd.SplitViolation):
        pd.evaluate_phrase_edits(pairs, cands)

    sp = pd.split_pairs_by_time(pairs)
    cands = pd.select_candidate_phrases(sp.select, top_k=10)
    # 核验那批混进一对挑词用过的
    with pytest.raises(pd.SplitViolation):
        pd.evaluate_phrase_edits(list(sp.verify) + [sp.select[0]], cands)
    # 内容没用过、但发布时间不晚于挑词那批
    early = dict(sp.verify[0], publish_time=cands.selected_through)
    with pytest.raises(pd.SplitViolation):
        pd.evaluate_phrase_edits([early], cands)
    no_time = {k: v for k, v in sp.verify[0].items() if k != "publish_time"}
    with pytest.raises(pd.SplitViolation):
        pd.evaluate_phrase_edits([no_time], cands)
    # 只给一串说法(不带来历)不行
    with pytest.raises(TypeError):
        pd.evaluate_phrase_edits(sp.verify, list(cands.phrases))


def test_reuse_check_alone_refuses_selection_rows_without_publish_times():
    """挑词那批一对都没有发布时间(selected_through 是 None, 时间那道检查不会触发): 拿同一批去核验, 光靠
    稿 / 帖指纹也要拒绝。"""
    pairs, _ = _random_pairs(1, p_base=0.4, p_phrase=0.4, n_phrases=60, phrase_share=0.5, n_per_cat=20)
    rows = [{k: v for k, v in p.items() if k != "publish_time"} for p in pairs]
    cands = pd.select_candidate_phrases(rows, top_k=10)
    assert cands.source == "selected" and cands.selection_pairs == len(rows)
    assert cands.selected_through is None
    with pytest.raises(pd.SplitViolation):
        pd.evaluate_phrase_edits(rows, cands)


def test_reuse_check_crosses_document_roles():
    """核验那批的稿用了挑词那批的帖、或者核验那批的帖用了挑词那批的稿, 发布时间再晚也要拒绝。"""
    select = [
        {
            "draft_body": f"挑词批的合成稿子第{i}篇写了一段日常记录。",
            "published_body": f"挑词批的合成帖子第{i}篇发了一段日常记录。",
            "publish_time": T0 + timedelta(days=i),
        }
        for i in range(3)
    ]
    cands = pd.select_candidate_phrases(select, min_draft_docs=1)
    later = T0 + timedelta(days=30)
    fresh = {
        "category": "CAT_A",
        "draft_body": "核验批的合成稿子写了一段全新的日常记录。",
        "published_body": "核验批的合成帖子发了一段全新的日常记录。",
        "publish_time": later,
    }
    pd.evaluate_phrase_edits([fresh], cands)          # 不重叠、时间也晚: 不拦

    draft_reuses_pub = dict(fresh, draft_body=select[1]["published_body"])
    with pytest.raises(pd.SplitViolation):
        pd.evaluate_phrase_edits([draft_reuses_pub], cands)
    pub_reuses_draft = dict(fresh, published_body=select[2]["draft_body"])
    with pytest.raises(pd.SplitViolation):
        pd.evaluate_phrase_edits([pub_reuses_draft], cands)


def test_null_effect_does_not_pass_when_selection_and_verification_are_disjoint():
    """说法和删改毫无关系(每句 40% 被重写, review F1 的模拟设置): 挑词那批上自己核三个品类都「过线」,
    换到晚一段核验就过不了。"""
    for seed in (0, 1, 2):
        pairs, _ = _random_pairs(seed, p_base=0.4, p_phrase=0.4, n_phrases=60, phrase_share=0.5)
        sp = pd.split_pairs_by_time(pairs)
        cands = pd.select_candidate_phrases(sp.select, top_k=10, min_draft_docs=3)
        # 在挑词那批上自己核(只能绕成人工清单, 正常流程会被拒): 三个品类都「过线」
        circular = pd.evaluate_phrase_edits(sp.select, pd.CandidateSet.manual(cands.phrases), resamples=300)
        assert circular["passing_categories"] == 3
        res = pd.evaluate_phrase_edits(sp.verify, cands, resamples=300)
        assert res["gate_passed"] is False


def test_real_effect_passes_through_the_split_pipeline():
    """带说法的句子 70% 被重写、别的句子 30%: 早一段挑出来的就是这些说法, 晚一段核验能过闸。"""
    pairs, truth = _random_pairs(0, p_base=0.3, p_phrase=0.7, n_phrases=8, phrase_share=0.3)
    sp = pd.split_pairs_by_time(pairs)
    cands = pd.select_candidate_phrases(sp.select, top_k=10)
    assert cands.phrases and all(any(t in p or p in t for t in truth) for p in cands.phrases)
    res = pd.evaluate_phrase_edits(sp.verify, cands, resamples=300)
    assert res["gate_passed"] is True
    assert res["candidate_source"] == "selected"


# ── 候选说法 ────────────────────────────────────────────────────────────────────────────────

def test_extract_candidate_phrases_finds_overused_draft_phrases():
    drafts = [f"说白了今天记录第{i}条合成观察样本内容" for i in range(5)]
    published = [f"今天记录第{i}条合成观察样本内容" for i in range(5)]
    cands = pd.extract_candidate_phrases(drafts, published, min_draft_docs=3, min_len=3, max_len=3)
    assert [c["phrase"] for c in cands] == ["说白了"]
    assert pd.extract_candidate_phrases(drafts, [], min_draft_docs=3) == []


def test_short_published_fragment_counts_toward_published_docs():
    """发布帖用标点把说法单独隔成 <6 字的一段(「说白了！」), 说法其实都还在: 不能当成删了说法挑出来。"""
    drafts = [f"说白了今天记录第{i}条合成观察样本内容。" for i in range(5)]
    published = [f"说白了！今天记录第{i}条合成观察样本内容。" for i in range(5)]
    assert pd.extract_candidate_phrases(drafts, published, min_draft_docs=3) == []
    # 对照: 帖里真删了说法, 照样挑出来
    removed = [f"今天记录第{i}条合成观察样本内容。" for i in range(5)]
    assert [c["phrase"] for c in pd.extract_candidate_phrases(drafts, removed, min_draft_docs=3)] == ["说白了"]


def test_short_draft_fragment_counts_toward_draft_docs():
    """稿里说法单独成 <6 字的一段(「说白了！」)、发布时真删了: 稿那边也要数到它; 只把它并回下一句(只动标点)不算。"""
    drafts = [f"说白了！今天记录第{i}条合成观察样本内容。" for i in range(5)]
    removed = [f"今天记录第{i}条合成观察样本内容。" for i in range(5)]
    cands = pd.extract_candidate_phrases(drafts, removed, min_draft_docs=3)
    assert [(c["phrase"], c["draft_docs"], c["published_docs"]) for c in cands] == [("说白了", 5, 0)]
    merged = [f"说白了今天记录第{i}条合成观察样本内容。" for i in range(5)]
    assert pd.extract_candidate_phrases(drafts, merged, min_draft_docs=3) == []


def test_extract_candidate_phrases_respects_sentence_boundaries():
    """跨句拼接不能造出假候选词：仅仅调换句序时候选清单必须为空。"""
    drafts = ["今天下班去买菜。然后回家做晚饭。"] * 5
    published = ["然后回家做晚饭。今天下班去买菜。"] * 5
    assert pd.extract_candidate_phrases(drafts, published, min_draft_docs=3) == []
    # 短片段也一样不跨段拼接
    assert pd.extract_candidate_phrases(["说白了！今天下班去买菜。"] * 5, ["今天下班去买菜。说白了！"] * 5,
                                        min_draft_docs=3) == []


def test_extract_candidate_phrases_collapses_fragments_of_one_edit():
    """review 漏掉的第 1 条: 删掉「说白了」时, 跨到后面正文上的重叠碎片(带着产品词)不能把清单占满。"""
    drafts = [f"说白了这款面霜我用了第{i}周。周末去公园散步看见风筝第{i}只。" for i in range(10)]
    published = [f"这款面霜我用了第{i}周。周末去公园散步看见风筝第{i}只。" for i in range(10)]
    cands = pd.extract_candidate_phrases(drafts, published, top_k=10)
    assert [c["phrase"] for c in cands] == ["说白了"]


def test_extract_candidate_phrases_excludes_brand_and_product_terms():
    """被删的品牌名本身也是「稿里多、帖里少」: 调用方给了品牌 / 产品叫法, 碰到它的说法和同一处的碎片都不要。"""
    drafts = [f"我用SYNTH轻享第{i}周感觉不错。说白了今天记录第{i}条合成观察样本。" for i in range(8)]
    published = [f"我用第{i}周感觉不错。今天记录第{i}条合成观察样本。" for i in range(8)]
    plain = [c["phrase"] for c in pd.extract_candidate_phrases(drafts, published, top_k=10)]
    assert "说白了" in plain and any("SYNTH" in p for p in plain)

    cands = pd.extract_candidate_phrases(drafts, published, top_k=10, exclude_terms=["SYNTH 轻享"])
    assert [c["phrase"] for c in cands] == ["说白了"]
    runs = pd._exclusion_runs(["synth 轻享"])
    assert not any(pd._touches_excluded(c["phrase"], runs) for c in cands)


# ── 隐私边界 / 不接线 / 不调模型 ───────────────────────────────────────────────────────────

def test_summary_and_reprs_contain_no_raw_sentences_or_phrases():
    """公开日志安全边界：摘要 JSON 和对象 repr 里只能有计数和比例，绝不带原句或说法原文。"""
    secret_phrase = "绝密合成口头禅"
    secret_sentence = f"开场写一句包含{secret_phrase}的绝密原始测试草稿句子"
    pairs = [{
        "category": "SYNTH_CAT",
        "draft_body": f"{secret_sentence}。第二句是普通合成正文内容。",
        "published_body": "完全重写后的发布开场句子。第二句是普通合成正文内容。",
        "publish_time": T0,
    }]
    cands = pd.CandidateSet.manual([secret_phrase])
    res = pd.evaluate_phrase_edits(pairs, cands)
    dumped = json.dumps(res, ensure_ascii=False)
    assert secret_phrase not in dumped
    assert "绝密原始测试草稿" not in dumped
    assert res["diff_rev"] == pd.DIFF_REV == 2
    assert secret_phrase not in repr(cands)
    assert "绝密原始测试草稿" not in repr(pd.split_pairs_by_time(pairs))


def test_phrase_dryrun_is_not_wired_anywhere():
    """W-62 ① 只是干跑模块: 除了它自己、这份测试和本机手动跑的跑数脚本(scripts/phrase_dryrun_run.py, 连同它的测试),
    仓里没有任何地方 import 它(没有 CLI、tools、app、定时任务入口)。跑数脚本自己不接线, 由 tests/test_phrase_dryrun_run.py 钉。"""
    me = Path(__file__).resolve()
    allowed = {me, (REPO / "deskcore" / "phrase_dryrun.py").resolve(),
               (REPO / "scripts" / "phrase_dryrun_run.py").resolve(),
               (REPO / "tests" / "test_phrase_dryrun_run.py").resolve()}
    files = list(REPO.glob("*.py")) + list((REPO / "deskcore").rglob("*.py")) + list((REPO / "scripts").rglob("*.py"))
    files += list((REPO / "tests").glob("*.py"))
    hits = [f.name for f in files if f.resolve() not in allowed
            and "phrase_dryrun" in f.read_text(encoding="utf-8")]
    assert hits == []


def test_phrase_dryrun_has_no_llm_or_db_imports():
    """deskcore 铁律：纯计算模块不引入 LLM SDK 或数据库依赖。"""
    tree = ast.parse((REPO / "deskcore" / "phrase_dryrun.py").read_text(encoding="utf-8"))
    forbidden = {"anthropic", "openai", "google", "supabase", "httpx", "requests", "psycopg2"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in forbidden


# ── W-62 ①: 品类多时的多重比较 ─────────────────────────────────────────────────────────────

def _category_with_effect(cat: str, n_drafts: int, n_changed: int) -> list[dict]:
    """每篇一句带说法的中段句、一句不带说法的中段对照句; 前 n_changed 篇的带说法句被整句重写, 对照句一句没改。
    按篇重抽样时净抬升 = 抽到的篇里被改的比例, 抽不到被改的篇时是 0: 机会 (1 − n_changed / n_drafts) ^ n_drafts。"""
    rows = []
    for i in range(n_drafts):
        hit = f"老实讲第{i}篇的中段日常记录句子写完"
        hit_pub = f"整句换成了别的写法第{i}篇中段那句" if i < n_changed else hit
        ctrl = f"不含说法的中段日常记录句子第{i}篇写完"
        head, tail = f"开场写一句普通的合成开头第{i}篇。", "结尾写一句普通收束。"
        rows.append({
            "category": cat,
            "draft_body": f"{head}{hit}。{ctrl}。{tail}",
            "published_body": f"{head}{hit_pub}。{ctrl}。{tail}",
        })
    return rows


def _borderline_categories(n_cats: int) -> list[dict]:
    # 10 篇里 3 篇被改: 抽不到被改的篇的机会 0.7^10 ≈ 2.8%, 落在单侧 5% 和 5% / 10 之间
    return [row for c in range(n_cats) for row in _category_with_effect(f"CAT_{c}", 10, 3)]


def test_many_borderline_categories_do_not_pass_after_bonferroni():
    """10 个品类各自都「勉强过线」(单侧 5% 的下界 > 0): 原来的单品类线让 10 个都过、整体放行; 按 Bonferroni 每个
    取 5% / 10 的分位, 一个都不过。摘要的 thresholds 里回显方法、参与比较的品类数和每个品类用的分位。"""
    res = pd.evaluate_phrase_edits(_borderline_categories(10), _manual("老实讲"))
    th = res["thresholds"]
    assert th["multiple_comparison"] == "bonferroni"
    assert th["compared_categories"] == 10
    assert th["ci_alpha"] == pd.LIFT_CI_ALPHA
    assert th["ci_alpha_per_category"] == pytest.approx(pd.LIFT_CI_ALPHA / 10)
    assert th["min_categories_for_go"] == pd.MIN_CATEGORIES_FOR_GO == 2
    assert res["dryrun_rev"] == pd.DRYRUN_REV == 2
    for c in res["categories"].values():
        assert c["gate_eligible"] is True
        assert c["sentence_changed_lift"] == 0.3
        assert c["lift_ci_low"] > 0.0             # 描述用的区间照旧: 单看一个品类是过线的
        assert c["gate_ci_low"] == 0.0            # 放行用的线: α / 10 分位
        assert c["passed_category_gate"] is False
    assert res["passing_categories"] == 0
    assert res["gate_passed"] is False


def test_bonferroni_mutation_is_caught(monkeypatch):
    """变异检查: 把每个品类的线改回不分(α / m → α), 上一条的 10 个勉强过线的品类就全过、整体放行。"""
    monkeypatch.setattr(pd, "_per_category_alpha", lambda family_alpha, compared: family_alpha)
    res = pd.evaluate_phrase_edits(_borderline_categories(10), _manual("老实讲"))
    assert res["passing_categories"] == 10
    assert res["gate_passed"] is True


def test_strong_categories_still_pass_among_many():
    """两个品类效果明显(10 篇里 8 篇被改), 另外 8 个勉强过线: 按 10 个品类分了线, 明显的两个照样过、整体放行。
    没有命中的品类不参与比较(够格只看命中和覆盖, 不看改没改), 不把线压得更低。"""
    pairs = _category_with_effect("CAT_S1", 10, 8) + _category_with_effect("CAT_S2", 10, 8) + _borderline_categories(8)
    for c in range(3):   # 没有带说法的句子的品类
        pairs += [{"category": f"CAT_EMPTY{c}", "draft_body": r["draft_body"].replace("老实讲", "这一次"),
                   "published_body": r["published_body"].replace("老实讲", "这一次")}
                  for r in _category_with_effect("X", 6, 0)]
    res = pd.evaluate_phrase_edits(pairs, _manual("老实讲"))
    assert res["thresholds"]["compared_categories"] == 10
    assert res["categories"]["CAT_EMPTY0"]["gate_eligible"] is False
    assert res["categories"]["CAT_EMPTY0"]["gate_ci_low"] is None
    assert [k for k, c in res["categories"].items() if c["passed_category_gate"]] == ["CAT_S1", "CAT_S2"]
    assert res["gate_passed"] is True


def test_single_category_line_is_unchanged():
    """只有一个品类够格时 m = 1, 线就是原来的单侧 5%: gate_ci_low 等于 lift_ci_low。"""
    res = pd.evaluate_phrase_edits(_category_with_effect("CAT_A", 10, 3), _manual("老实讲"), min_categories_for_go=1)
    c = res["categories"]["CAT_A"]
    assert res["thresholds"]["compared_categories"] == 1
    assert res["thresholds"]["ci_alpha_per_category"] == pd.LIFT_CI_ALPHA
    assert c["gate_ci_low"] == c["lift_ci_low"] > 0.0
    assert c["passed_category_gate"] is True and res["gate_passed"] is True


# ── W-62 ①: 切碎又改字时的速度 ─────────────────────────────────────────────────────────────

def _chopped_post(seed: int, n_sent: int, lo: int, hi: int, *, phrase: str = "", reword: float = 0.15,
                  phrase_every: int = 1, pool: str = _POOL):
    """长句(只用逗号连着, 不断句)的合成稿; 发布版每句改掉约 15% 的字(换、加、删各三分之一), 再每 1~4 个字切一刀。
    给了 ``phrase`` 时第 0、``phrase_every``、2 × ``phrase_every`` …… 句插进去(默认每句都插)。字从 ``pool`` 里随机挑。"""
    rng = random.Random(seed)
    sents = []
    for i in range(n_sent):
        s = "".join(rng.choice(pool) for _ in range(rng.randint(lo, hi)))
        if phrase and i % phrase_every == 0:
            pos = rng.randint(0, len(s))
            s = s[:pos] + phrase + s[pos:]
        sents.append(s)
    out = []
    for s in sents:
        for ch in s:
            r = rng.random()
            if r < reword / 3:
                out.append(rng.choice(pool))
            elif r < 2 * reword / 3:
                out.append(ch + rng.choice(pool))
            elif r >= reword:
                out.append(ch)
    pub = "".join(out)
    pieces, i = [], 0
    while i < len(pub):
        k = rng.randint(1, 4)
        pieces.append(pub[i:i + k])
        i += k
    draft = "。".join("，".join(s[j:j + 15] for j in range(0, len(s), 15)) for s in sents) + "。"
    return draft, "～".join(pieces) + "。"


# 切碎又改字的两篇, 每句都带说法: (种子, 句数, 句长下限, 句长上限, 改过的句数)。
# many: 16 句、去标点约 1950 字, 不设上限时要试约 81 万个窗口(吃 FALLBACK_MAX_STEPS);
# long: 6 句 150~200 字的长句、约 1090 字, 要算约 6900 万字对(吃 FALLBACK_MAX_CELLS; 上一版 5000 万时跳一句)。
_CHOPPED_POSTS = {"many": (1, 16, 80, 160, 10), "long": (3, 6, 150, 200, 5)}


def _run_chopped_post(name: str) -> tuple[float, list[dict], dict]:
    """回 (判句花的秒数, 判句结果, 品类摘要)。"""
    seed, n_sent, lo, hi, _ = _CHOPPED_POSTS[name]
    draft, pub = _chopped_post(seed, n_sent, lo, hi, phrase="合成口头禅")
    assert len(pd.fp.normalize(draft)) <= pd.MAX_PAIR_CHARS
    t0 = time.perf_counter()
    out = pd.classify_draft_sentences(draft, pub)
    elapsed = time.perf_counter() - t0
    res = pd.evaluate_phrase_edits(
        [{"category": "CAT_A", "draft_body": draft, "published_body": pub}], _manual("合成口头禅"),
        min_categories_for_go=1, resamples=50,
    )
    return elapsed, out, res["categories"]["CAT_A"]


@pytest.mark.parametrize("name", sorted(_CHOPPED_POSTS))
def test_long_chopped_and_reworded_post_is_fast(name):
    """发布版每 1~4 字切一刀又改了一成多的字: 原来兜底要把每个起点、每个长度都拼一遍, many 那篇本地约 50 秒; 现在两篇
    本地都在 0.5 秒以内, 这里给 2 秒(CI 机器慢)。改过的句子都要在算力上限以内找到对应片段、一句都不跳: 快是因为剪枝,
    不是因为上限把活儿跳了(下一条把上限缩到十分之一, 这里就红)。"""
    n_sent, n_edited = _CHOPPED_POSTS[name][1], _CHOPPED_POSTS[name][4]
    elapsed, out, c = _run_chopped_post(name)
    assert elapsed < 2.0, f"切碎又改字的长帖花了 {elapsed:.2f} 秒"
    assert len(out) == n_sent and {x["outcome"] for x in out} <= {"edited", "removed"}
    edited = [x for x in out if x["outcome"] == "edited"]
    assert len(edited) == n_edited
    assert not any(x["targets_too_long"] for x in out)
    assert all(x["target_norms"] for x in edited)
    assert c["phrase_hits"] == c["phrase_sentence_changed"] == n_sent
    assert c["phrase_word_unaligned"] == 0
    assert c["phrase_word_removed"] + c["phrase_word_kept_on_edit"] == n_sent


@pytest.mark.parametrize(
    "name, budget, factor",
    [("many", "FALLBACK_MAX_STEPS", 10), ("many", "FALLBACK_MAX_CELLS", 10), ("long", "FALLBACK_MAX_CELLS", 10),
     ("long", "FALLBACK_MAX_CELLS", 3)],
)
def test_long_post_budget_mutation_is_caught(monkeypatch, name, budget, factor):
    """变异检查: 把那篇吃的那个算力上限缩小, 它就有改过的句子跳过不找(targets_too_long), 摘要里 phrase_word_unaligned
    不是 0 —— 上一条要求一句都不跳, 所以它会红。窗口数缩到十分之一、字对缩到三分之一, 正好是上一版的 50 万 / 5000 万。"""
    monkeypatch.setattr(pd, budget, getattr(pd, budget) // factor)
    _, out, c = _run_chopped_post(name)
    n_sent = _CHOPPED_POSTS[name][1]
    assert any(x["targets_too_long"] for x in out)
    assert c["phrase_word_unaligned"] > 0
    assert c["phrase_word_removed"] + c["phrase_word_kept_on_edit"] + c["phrase_word_unaligned"] == n_sent


def _count_block_calls(monkeypatch) -> list[int]:
    calls = [0]
    real = pd._block_chars

    def counting(a, b):
        calls[0] += 1
        return real(a, b)

    monkeypatch.setattr(pd, "_block_chars", counting)
    return calls


def test_fallback_pruning_keeps_results_and_is_load_bearing(monkeypatch):
    """兜底找窗口少算的那几处不改结果: 把「死边」剪枝关掉(变异)、算力上限放到很大, 每句判法和对应片段一模一样;
    但要算重合的窗口多出好几倍 —— 剪枝是真在干活的那一处。"""
    draft, pub = _chopped_post(1, 6, 40, 80)
    calls = _count_block_calls(monkeypatch)
    pruned = pd.classify_draft_sentences(draft, pub)
    pruned_calls = calls[0]
    assert not any(x["targets_too_long"] for x in pruned)
    assert sum(1 for x in pruned if x["outcome"] == "edited" and x["target_norms"]) >= 3

    monkeypatch.setattr(pd, "FALLBACK_MAX_STEPS", 10**9)
    monkeypatch.setattr(pd, "FALLBACK_MAX_CELLS", 10**12)
    monkeypatch.setattr(pd, "_dead_edges", lambda ns, index, lo, hi: ({j: False for j in range(lo, hi + 1)},) * 2)
    calls[0] = 0
    unpruned = pd.classify_draft_sentences(draft, pub)
    assert unpruned == pruned
    assert calls[0] >= 5 * pruned_calls


def _exhaustive_fallback(published_body: str, calls: list[int]):
    """参照: 合进来那版(4b4abed)的兜底原样搬过来 —— 每个起点、每个长度都拼一遍, 四字串过 SENT_ALIGN 的窗口里挑两字以上
    重合块字数最多、一样多时片数最少、再一样取最靠前的那段。片段从发布帖自己切, 不用 _FallbackIndex; 重合直接用
    SequenceMatcher 算, 不用 _block_chars: 被比的那边哪处写错, 这边都不跟着错。``calls`` 记 [调用次数, 找到窗口的次数]。"""
    frags = [n for raw in pd.tvlink._SENT_SPLIT.split(pd.tvlink.strip_hashtags(published_body)) if (n := pd.fp.normalize(raw))]

    def ref(ns, g, index, blocked):
        assert len(blocked) == len(frags)
        calls[0] += 1
        n_pub = len(frags)
        best_window: tuple[str, ...] = ()
        best_score = (-1, 0)
        max_win = min(n_pub, max(12, len(ns)))
        for start in range(n_pub):
            if blocked[start]:
                continue
            parts: list[str] = []
            for end in range(start, min(n_pub, start + max_win)):
                if blocked[end]:
                    break
                parts.append(frags[end])
                win_len = end - start + 1
                if win_len < 2:
                    continue
                joined = "".join(parts)
                if not pd.tvlink._kept(ns, pd.tvlink.grams(joined)):
                    continue
                blocks = SequenceMatcher(None, ns, joined, autojunk=False).get_matching_blocks()
                score = (sum(b.size for b in blocks if b.size >= 2), -win_len)
                if score > best_score:
                    best_score = score
                    best_window = (joined,)
        calls[1] += bool(best_window)
        return best_window

    return ref


# 兜底等价性用的小字表: 两三个字时跨片的两字串(死边)、重合一样多的平局和窗口伸出去半个四字串都常碰到。
_EQUIV_POOLS = ("ab", "abc", _POOL[:8], _POOL[:24])


def test_fallback_window_matches_exhaustive_search(monkeypatch):
    """``_fallback_window`` 说它挑出来的那段和逐个起点、逐个长度全拼一遍完全一样。随机拼 200 对短稿(1~4 句、每句 6~16 字,
    发布版改四成字再每 1~4 字切一刀), 算力上限放到很大, 每对的判句结果要和把兜底换成上面那个参照时一模一样。
    上面那条只拿一篇、只关掉死边比自己, 四字串只算整个落在窗口里的、上限比不过就不算、左死边算不算跨进下一片的那两个字,
    这几处改一个字它都照样过; 这里本地各有 10~40 多对对不上(平局取最靠前、窗口片数上限 12 改一个字也有几对)。"""
    monkeypatch.setattr(pd, "FALLBACK_MAX_STEPS", 10**12)
    monkeypatch.setattr(pd, "FALLBACK_MAX_CELLS", 10**15)
    calls = [0, 0]
    diffs = []
    for seed in range(200):
        rng = random.Random(seed)
        pool = rng.choice(_EQUIV_POOLS)
        draft, pub = _chopped_post(seed, rng.randint(1, 4), 6, 16, reword=0.4, pool=pool)
        got = pd.classify_draft_sentences(draft, pub)
        assert not any(x["targets_too_long"] for x in got)
        with monkeypatch.context() as m:
            m.setattr(pd, "_fallback_window", _exhaustive_fallback(pub, calls))
            want = pd.classify_draft_sentences(draft, pub)
        if got != want:
            diffs.append((seed, pool))
    assert not diffs, f"{len(diffs)} 对和逐个全拼的结果不一样, 前几对的种子: {diffs[:5]}"
    # 生成的样本要真走到兜底、真挑出窗口, 不然上面那条是空过
    assert calls[0] >= 150 and calls[1] >= 150, calls


def test_only_phrase_sentences_get_targets():
    """``want_targets`` 只决定给哪几句找对应片段: 判法不变, 没要的改过的句子 target_norms 是 None。"""
    draft, pub = _chopped_post(2, 6, 30, 50)
    full = pd.classify_draft_sentences(draft, pub)
    edited = [x["index"] for x in full if x["outcome"] == "edited"]
    assert len(edited) >= 2
    wanted = full[edited[0]]["norm_sentence"]
    some = pd.classify_draft_sentences(draft, pub, want_targets=lambda ns: ns == wanted)
    assert [x["outcome"] for x in some] == [x["outcome"] for x in full]
    assert some[edited[0]] == full[edited[0]] and full[edited[0]]["target_norms"]
    assert all(some[i]["target_norms"] is None and full[i]["target_norms"] for i in edited[1:])


def test_fallback_budget_skips_alignment_but_not_the_gate(monkeypatch):
    """一对的兜底算力用完(变异出一个很小的上限): 那几句不找对应片段, 记 targets_too_long / phrase_word_unaligned;
    放行看的删改口径(命中句改没改、净抬升、过不过线)和算力够时一模一样。"""
    pairs = []
    for i in range(8):
        draft, pub = _chopped_post(10 + i, 5, 30, 50, phrase="合成口头禅")
        pairs.append({"category": "CAT_A", "draft_body": draft, "published_body": pub})
    full = pd.evaluate_phrase_edits(pairs, _manual("合成口头禅"), min_categories_for_go=1, resamples=200)
    assert full["total_phrase_word_unaligned"] == 0

    monkeypatch.setattr(pd, "FALLBACK_MAX_CELLS", 1)
    out = pd.classify_draft_sentences(pairs[0]["draft_body"], pairs[0]["published_body"])
    assert any(x["targets_too_long"] and x["target_norms"] is None for x in out)
    tight = pd.evaluate_phrase_edits(pairs, _manual("合成口头禅"), min_categories_for_go=1, resamples=200)
    a, b = full["categories"]["CAT_A"], tight["categories"]["CAT_A"]
    assert b["phrase_word_unaligned"] > 0 and tight["total_phrase_word_unaligned"] == b["phrase_word_unaligned"]
    for key in ("phrase_hits", "phrase_sentence_changed", "sentence_changed_lift", "lift_ci_low", "gate_ci_low",
                "passed_category_gate", "non_phrase_changed"):
        assert a[key] == b[key]
    assert b["phrase_word_removed"] + b["phrase_word_kept_on_edit"] + b["phrase_word_unaligned"] == b["phrase_sentence_changed"]


def test_unaligned_hits_in_matched_strata_are_reported(monkeypatch):
    """没对齐的命中句还在命中句数里、却不算「说法不见了」, 会压低 matched_phrase_removed_rate 和 word_removal_lift。
    落在对上的层里的那部分单独回显(matched_phrase_word_unaligned), 读诊断数的人看得出要不要打折。"""
    pairs = []
    for i in range(8):
        draft, pub = _chopped_post(20 + i, 6, 30, 50, phrase="合成口头禅", phrase_every=2)
        pairs.append({"category": "CAT_A", "draft_body": draft, "published_body": pub})
    kw = dict(min_stratum_controls=1, min_stratum_control_drafts=1, min_categories_for_go=1, resamples=200)
    full = pd.evaluate_phrase_edits(pairs, _manual("合成口头禅"), **kw)["categories"]["CAT_A"]
    assert full["matched_strata"] >= 1 and full["matched_phrase_hits"] > 0
    assert full["phrase_word_unaligned"] == full["matched_phrase_word_unaligned"] == 0
    assert full["matched_phrase_removed_rate"] > 0

    monkeypatch.setattr(pd, "FALLBACK_MAX_CELLS", 1)
    tight = pd.evaluate_phrase_edits(pairs, _manual("合成口头禅"), **kw)["categories"]["CAT_A"]
    assert 0 < tight["matched_phrase_word_unaligned"] <= tight["phrase_word_unaligned"]
    assert tight["matched_phrase_removed_rate"] < full["matched_phrase_removed_rate"]
    assert tight["word_removal_lift"] < full["word_removal_lift"]
    assert tight["sentence_changed_lift"] == full["sentence_changed_lift"]


def test_too_long_pairs_are_skipped_and_counted(monkeypatch):
    """稿或帖去标点后超过 MAX_PAIR_CHARS 字: 这一对不核验, 记 skipped_too_long, 不进任何品类。"""
    short = {"category": "CAT_A", "draft_body": "开场写一句普通的合成开头。中段写一句普通的合成句子。",
             "published_body": "开场写一句普通的合成开头。中段写一句普通的合成句子。"}
    long_pub = dict(short, published_body=short["published_body"] + "补一句很长的合成正文" * 5)
    long_draft = dict(short, category="CAT_B", draft_body=short["draft_body"] + "补一句很长的合成正文" * 5)
    monkeypatch.setattr(pd, "MAX_PAIR_CHARS", 40)
    res = pd.evaluate_phrase_edits([short, long_pub, long_draft], _manual("老实讲"))
    assert res["skipped_too_long"] == 2
    assert res["total_pairs"] == 1 and list(res["categories"]) == ["CAT_A"]
    assert res["thresholds"]["max_pair_chars"] == 40


# ── W-62 ①: 脏品类和 lag_days ─────────────────────────────────────────────────────────────

_NO_CATEGORY = [{}, {"category": None}, {"category": ""}, {"category": "   "}, {"category": 7}, {"category": ["CAT_A"]}]


def test_missing_or_empty_category_is_skipped_and_counted():
    """品类代号缺、空、全是空白或不是字符串: 跳过并计数, 不报错, 也不归进「未分类」这种看着像品类的桶。"""
    base = _category_with_effect("CAT_A", 1, 0)[0]
    pairs = [dict({k: v for k, v in base.items() if k != "category"}, **extra) for extra in _NO_CATEGORY]
    pairs.append(base)
    res = pd.evaluate_phrase_edits(pairs, _manual("老实讲"))
    assert res["skipped_no_category"] == len(_NO_CATEGORY)
    assert list(res["categories"]) == ["CAT_A"]
    assert res["total_pairs"] == 1
    # 首尾空白只是格式: 去掉后是同一个品类
    res2 = pd.evaluate_phrase_edits([dict(base, category="  CAT_A ")], _manual("老实讲"))
    assert list(res2["categories"]) == ["CAT_A"] and res2["skipped_no_category"] == 0


def test_missing_category_mutation_is_caught(monkeypatch):
    """变异检查: 缺品类的对照原来那样归进「未分类」, 它就成了第二个过线的品类, 整体放行; 现在只有一个品类, 不放行。"""
    pairs = _category_with_effect("CAT_A", 10, 8)
    pairs += [{k: v for k, v in r.items() if k != "category"} for r in _category_with_effect("X", 10, 8)]
    res = pd.evaluate_phrase_edits(pairs, _manual("老实讲"))
    assert res["skipped_no_category"] == 10
    assert res["passing_categories"] == 1 and res["gate_passed"] is False

    monkeypatch.setattr(pd, "_category_code", lambda pair: str(pair.get("category") or "未分类").strip() or "未分类")
    mutated = pd.evaluate_phrase_edits(pairs, _manual("老实讲"))
    assert mutated["passing_categories"] == 2 and mutated["gate_passed"] is True


_BAD_LAGS = ["abc", "", "  ", float("nan"), float("inf"), True, [1], {"d": 1}]
_OK_LAGS = [None, 0, 3, 2.5, "4", " 1 ", Decimal("1.5")]


def test_non_numeric_lag_days_is_skipped_and_counted():
    """lag_days 给了但不是一个有限的数: 跳过并计数(原来当成没给, 照样进核验); 数字写成字符串照数算, 没给照常用。"""
    base = _category_with_effect("CAT_A", 1, 0)[0]
    pairs = [dict(base, lag_days=v) for v in _BAD_LAGS + _OK_LAGS + ["-1", -2]]
    pairs.append({k: v for k, v in base.items()})          # 没有 lag_days 这个键
    res = pd.evaluate_phrase_edits(pairs, _manual("老实讲"))
    assert res["skipped_bad_lag_days"] == len(_BAD_LAGS)
    assert res["skipped_negative_lag"] == 2
    assert res["total_pairs"] == len(_OK_LAGS) + 1


def test_non_numeric_lag_days_mutation_is_caught(monkeypatch):
    """变异检查: 把「不是数」改回原来的「当成没给」, 那几对就又进了核验。"""
    base = _category_with_effect("CAT_A", 1, 0)[0]
    pairs = [dict(base, lag_days=v) for v in _BAD_LAGS]
    assert pd.evaluate_phrase_edits(pairs, _manual("老实讲"))["total_pairs"] == 0

    real = pd._lag_status
    monkeypatch.setattr(pd, "_lag_status", lambda pair: "ok" if real(pair) == "bad" else real(pair))
    assert pd.evaluate_phrase_edits(pairs, _manual("老实讲"))["total_pairs"] == len(_BAD_LAGS)


def test_selection_skips_bad_lag_days_and_reports_counts():
    """挑词那批也一样: lag_days < 0 和不是数的对不用, 各记一个数, 核验摘要里回显。"""
    select = [
        {"draft_body": f"挑词批的合成稿子第{i}篇写了一段日常记录。", "published_body": f"挑词批的合成帖子第{i}篇。",
         "publish_time": T0 + timedelta(days=i), "lag_days": lag}
        for i, lag in enumerate([1, "abc", -3, None, float("nan")])
    ]
    cands = pd.select_candidate_phrases(select, min_draft_docs=1)
    assert cands.selection_pairs == 2
    assert (cands.skipped_negative_lag, cands.skipped_bad_lag_days) == (1, 2)
    later = {"category": "CAT_A", "draft_body": "核验批的合成稿子写了一段全新的日常记录。",
             "published_body": "核验批的合成帖子发了一段全新的日常记录。", "publish_time": T0 + timedelta(days=30)}
    res = pd.evaluate_phrase_edits([later], cands)
    assert (res["selection_skipped_negative_lag"], res["selection_skipped_bad_lag_days"]) == (1, 2)
