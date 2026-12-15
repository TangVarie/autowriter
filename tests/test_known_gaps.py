"""审计 SUP-006 / COR-014 的回归测试，覆盖输出预算和长短稿查重。"""

from __future__ import annotations

import config
import generator
from deskcore import fingerprint as fp


# ══════════════════════════════════════════════════════════════════════
# SUP-006 · 按模型限制 max_tokens
# ══════════════════════════════════════════════════════════════════════

def test_sup006_needs_a_per_model_output_cap():
    assert set(config.CLAUDE_MODELS) <= config.CLAUDE_OUTPUT_LIMITS.keys()
    lookup = getattr(config, "get_max_output_tokens", None)
    assert callable(lookup), "config 没有 per-model 输出上限查表, 无从 clamp"

    engine = generator.ClaudeEngine.__new__(generator.ClaudeEngine)
    for model in config.CLAUDE_MODELS:
        params = generator.ClaudeEngine._make_params(
            engine, model, count=config.MAX_GENERATION_COUNT)
        assert params["max_tokens"] <= lookup(model), (model, params)


def test_sup006_relay_caps_are_applied_even_for_large_batches(monkeypatch):
    engine = generator.ClaudeEngine.__new__(generator.ClaudeEngine)
    monkeypatch.setitem(config.CLAUDE_OUTPUT_LIMITS, "small", 4096)
    assert engine._make_params("small", count=50)["max_tokens"] == 4096
    assert engine._make_params("unknown", count=50)["max_tokens"] == 8192


def test_sup006_small_count_is_sane_today():
    """常规批量（count≤8）保留原预算。"""
    engine = generator.ClaudeEngine.__new__(generator.ClaudeEngine)
    for count in (1, 3, 8):
        params = generator.ClaudeEngine._make_params(
            engine, config.CLAUDE_MODEL, count=count)
        assert params["max_tokens"] >= 2048
        assert params["max_tokens"] == max(2048, count * 2500)


# ══════════════════════════════════════════════════════════════════════
# COR-014 —— 已修, 见 tests/test_dedup_containment.py
# ══════════════════════════════════════════════════════════════════════
#
# 这里原来有一条 xfail(strict=True), 现在摘掉了 —— 但**它的 reason 写错了**,
# 值得留个记录, 因为错的方式很典型。
#
# 那条 xfail 断言的是「短稿逐字抄自长稿时, fp.jaccard 应该 ≥ 0.35」, reason
# 里写的修法是「改成标准 bottom-k 估计」。真去量之后发现:
#
#   · 估计确实有偏(直接对两个 sketch 求交并比, 偏差最大 0.125),
#     改成标准估计式之后降到 0.045 —— 这一半是对的;
#   · **但那条断言本身仍然不成立**。280 字的短稿整篇塞进 2800 字的长稿里,
#     Jaccard 的**真值**就是 0.1。Jaccard = |A∩B|/|A∪B|, 分母被长稿撑大,
#     这是定义决定的, 不是精度问题。再准的估计也够不着 0.35。
#
# 也就是说我当时给出的"修法"根本修不好我自己写的那条断言。真正缺的是
# **另一个指标**: 包含度 |A∩B|/min(|A|,|B|)。合成对照 7/7 全拦下(原来 1/7)。
#
# 教训与 §0.4 那条是同一件事的第三面: **先量再改**。"bottom-k 用错了"这个
# 诊断是对的, 但它只解释了一部分现象, 而我把它当成了全部, 还把它写进了
# xfail 的 reason —— 下一个人照着做会发现改完测试还是红的。

def _passage(seed: int, n_sentences: int) -> str:
    """造一段可控长度的中文正文。句式固定、词随 seed 变, 保证:
    短稿是长稿的**逐字子串**(真抄), 而不是"话题相近"。"""
    return "".join(
        f"第{seed + i}段讲的是这个产品在日常使用里的具体细节和真实感受。"
        for i in range(n_sentences)
    )


def test_cor014_short_copied_from_long_is_caught_now():
    """本条从 xfail(strict) 变成真回归。判据换成包含度 —— 见上面那段说明。"""
    long_body = _passage(0, 120)
    short_body = _passage(0, 12)          # 长稿开头的逐字一段
    assert short_body in long_body, "构造错了, 短稿不是长稿的子串"

    a = set(fp.ngram_hashes(short_body))
    b = set(fp.ngram_hashes(long_body))
    j, contain, sample = fp.sketch_overlap(a, b)

    assert sample >= fp.CONTAIN_MIN_SAMPLE, (
        f"有效样本量只有 {sample}, 这个形状下包含度不该被采信")
    assert contain >= fp.NGRAM_CONTAIN_HARD, (
        f"逐字抄袭没被抓到: 包含度={contain:.4f} < {fp.NGRAM_CONTAIN_HARD}")
    # 同时钉住"为什么不能靠 Jaccard": 它在这个形状下**本来就**够不着硬闸线。
    assert j < fp.NGRAM_JACCARD_HARD, (
        f"Jaccard={j:.4f} 居然够着硬闸线了 —— 那上面那段说明就得重写")
    assert fp.deciding_signals(0.0, False, j, contain, sample)[0] == "reject"
