"""贴型(content layers)之后, 带方向的规则跟着每篇卡的贴型走; 存档判定的 product_role 和贴型对不上时给一句提示。

钉的是(规则、稿子、key 全是合成的):
  · 简报: 带方向的规则在 P0 / P1 里注明只管哪种贴的稿, 末尾一句说清没标贴型的照常守; 原来那一行不改, root 的
    memory.build_layered_system_prompt 不动; 不带方向的原样;
  · score_drafts 的代码查规则(rulecheck): 卡标了流量贴 / 提问贴的稿只查流量向 + 通用的, 产品贴只查产品向 + 通用的, 精品贴只查
    精品向 + 通用的(2026-12-31 单开一条通道; hard、soft 一样); 没标贴型的稿照原来的方向闸; 一篇都没标就和原来一字不差;
  · check_rules 的两条路: Jev 规则题按贴型分组发各自的题库, 编出来的 code 只查它管的那几篇;
  · 判定回来的 product_role: 产品贴判出「未出现」、流量贴 / 精品贴判出「主角」时那一篇带 layer_hint; 没标贴型不带, 回包不多键。
"""
from __future__ import annotations

import json

import pytest

import config
import judge_client
from deskcore import core, rulecheck, store, vocab
from deskcore.fingerprint import angle_key
from tests.fakes import FakeClient
from tests.test_delivery import ME, PROJ, desk_client, distinct_drafts
from tests.test_rulecheck import _rule

CELLS = [{"emotional_lever": "焦虑撬动", "human_truth_archetype": "健康焦虑", "content_format": "提问求助",
          "title_structure": t} for t in ("疑问句", "数字清单", "场景直述", "对比反转")]


def _ledger(*lys) -> tuple[list[dict], list[str]]:
    """每张卡一行(没用过的), 第 i 张标 lys[i](None 不标)。回 (台账行, 它们的 key)。"""
    rows, keys = [], []
    for i, ly in enumerate(lys):
        dims = dict(CELLS[i])
        d = {"v": 2, "pol": "v2", "src": "w"}
        if ly:
            d["ly"] = ly
        k = angle_key(dims)
        keys.append(k)
        rows.append({"id": f"l{i}", "project_id": PROJ, "angle_key": k, "dims": {**dims, "_draw": d},
                     "drawn_by": ME, "drawn_at": f"2026-11-0{i + 1}T00:00:00+00:00",
                     "consumed_at": None, "consumed_version_id": None})
    return rows, keys


# 产品向的项目(项目名判出方向) + 四条带检查的规则
RULES = [_rule(1, "required_phrase", {"any": ["示例产品名"]}, severity="soft", applicability="产品向"),
         _rule(2, "required_phrase", {"any": ["示例口播"]}, severity="soft", applicability="流量向"),
         _rule(3, "required_phrase", {"any": ["示例合规话术"]}, severity="hard", applicability="产品向"),
         _rule(4, "required_phrase", {"any": ["示例通用话术"]}, severity="hard")]


def _client(*lys):
    c = desk_client(memories=RULES)
    c.rows["projects"][0]["name"] = "示例项目 产品向"
    rows, keys = _ledger(*lys)
    c.rows["angle_ledger"] = rows
    return c, keys


def _by_draft(out) -> dict[int, list[str]]:
    got: dict[int, list[str]] = {}
    for h in out.get("rule_checks") or []:
        got.setdefault(h["index"], []).append(h["rule_id"])
    return {k: sorted(v) for k, v in got.items()}


# ══════════════════════════════════════════════════════════════════════
# 规则怎么判管不管这一篇
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("tag,sev,layer,direction,want", [
    (None, "soft", "T", "产品向", True), ("正文", "hard", "P", "", True),          # 不带方向词的(部位标注也算): 都管
    ("流量向", "soft", "T", "产品向", True), ("流量向", "hard", "Q", "", True),
    ("流量向", "soft", "P", "流量向", False), ("流量向", "hard", "J", "", False),    # 标了贴型: 方向闸不看了, hard 也跟着走
    ("产品向", "hard", "T", "产品向", False), ("产品向", "soft", "P", "流量向", True),
    ("产品向", "soft", "J", "产品向", False), ("产品向", "hard", "J", "", False),    # 精品贴单开一条通道: 产品向的不管它
    ("精品向", "soft", "J", "流量向", True), ("精品向", "hard", "J", "", True),
    ("精品向", "soft", "P", "产品向", False), ("精品向", "hard", "T", "", False),
    ("精品向", "soft", None, "", False), ("精品向", "hard", None, "产品向", False),   # 卡上没写: 只管精品贴的不管, hard 也不管
    ("产品向", "soft", None, "流量向", False), ("产品向", "soft", None, "", True),   # 没标贴型: 原来的方向闸
    ("产品向", "hard", None, "流量向", True),
])
def test_rule_applies_to_layer(tag, sev, layer, direction, want):
    rule = {"applicability": tag, "severity": sev}
    assert core.rule_applies_to_layer(rule, layer, direction) is want
    if layer is None and sev == "soft":
        keep, _drop = core.filter_by_applicability([rule], direction)
        assert bool(keep) is want, "没标贴型时和 filter_by_applicability 同一个判据"


# ══════════════════════════════════════════════════════════════════════
# 简报
# ══════════════════════════════════════════════════════════════════════

def test_brief_marks_direction_rules_and_keeps_the_rest_verbatim():
    rows = [_rule(1, content="结尾要留白", severity="soft", applicability="产品向"),
            _rule(2, content="品牌名不进正文", severity="hard", applicability="流量向"),
            _rule(3, content="标题不超过二十字", severity="hard"),
            _rule(4, content="写清用了多久", severity="soft", applicability="正文")]
    c = desk_client(memories=[dict(r) for r in rows])
    out = core.build_writing_brief(c, PROJ, user_id=ME)
    assert "• 结尾要留白【只管产品贴的稿】" in out["p1"]
    assert "• 品牌名不进正文【只管流量贴/提问贴的稿】" in out["p0"]
    assert "• 标题不超过二十字\n" in out["p0"] + "\n" and "• 写清用了多久" in out["p1"]
    assert "写清用了多久【" not in out["p1"] and "标题不超过二十字【" not in out["p0"]
    assert out["p0"].endswith(core.DIRECTION_RULE_TAIL) and out["p1"].endswith(core.DIRECTION_RULE_TAIL)
    assert "卡上没写是哪种贴的稿, 照常守" in core.DIRECTION_RULE_TAIL
    assert [r["content"] for r in c.rows["memories"]] == [r["content"] for r in rows], "库里的规则一个字不改"


@pytest.mark.parametrize("name", ["示例项目", "示例项目 产品向", "示例项目 流量向", "示例精品项目"])
def test_premium_rules_get_their_own_block_in_the_brief(name):
    """精品向: 软的单独一截、只说管精品贴, 哪个方向的场都给; 硬的留在 P0、注明只管精品贴, 末尾那句说清别的稿不用守。"""
    rows = [_rule(1, content="结尾不收口", severity="soft", applicability="精品向"),
            _rule(2, content="不写价格", severity="hard", applicability="精品向"),
            _rule(3, content="写清用了多久", severity="soft")]
    c = desk_client(memories=rows)
    c.rows["projects"][0]["name"] = name
    out = core.build_writing_brief(c, PROJ, user_id=ME)
    main, block = _main_and_other(out["p1"])
    assert "写清用了多久" in main and "结尾不收口" not in main
    assert block == core.PREMIUM_BLOCK.format(bullets="• 结尾不收口")
    assert "• 不写价格【只管精品贴的稿】" in out["p0"] and out["p0"].endswith(core.PREMIUM_RULE_TAIL)
    assert core.DIRECTION_RULE_TAIL not in out["p0"] + out["p1"], "「卡上没写的照常守」不能管到精品向的规则"


def test_brief_shows_the_other_direction_and_the_premium_block_side_by_side():
    c = desk_client(memories=RULES + [_rule(5, content="结尾不收口", severity="soft", applicability="精品向")])
    c.rows["projects"][0]["name"] = "示例项目 产品向"
    p1 = core.build_writing_brief(c, PROJ, user_id=ME)["p1"]
    other, premium = p1.split("[只管卡上写着流量贴/提问贴的稿]")[1].split("[只管卡上写着精品贴的稿]")
    assert "示例规则 2" in other and "结尾不收口" not in other
    assert "结尾不收口" in premium and "示例规则" not in premium


def test_premium_rules_do_not_take_the_other_directions_places():
    """软规则每类有条数上限: 只管精品贴的另数一份, 不挤掉流量贴那一截该带的(check_rules 照查挤掉的, 写手却没看到过)。"""
    traffic = [_rule(i, severity="soft", applicability="流量向") for i in range(1, 4)]
    premium = [_rule(i, severity="soft", applicability="精品向", frequency=9) for i in range(4, 8)]
    alone = core.select_soft_rules(traffic, direction="产品向", cap=3)
    both = core.select_soft_rules(traffic + premium, direction="产品向", cap=3)
    assert len(alone[1]) == 3 and both[1][:3] == alone[1] and both[0] == alone[0] == []
    assert len(both[1]) == 6 and all(r["applicability"] == "精品向" for r in both[1][3:]), "精品向的自己也封顶"


def test_brief_without_direction_rules_is_unchanged(monkeypatch):
    import memory
    seen = {}
    real = memory.build_layered_system_prompt

    def spy(**kw):
        seen.update(kw)
        return real(**kw)
    monkeypatch.setattr(memory, "build_layered_system_prompt", spy)
    rows = [_rule(3, content="标题不超过二十字", severity="hard"), _rule(4, content="写清用了多久", severity="soft")]
    out = core.build_writing_brief(desk_client(memories=rows), PROJ, user_id=ME)
    assert core.DIRECTION_RULE_TAIL not in out["p0"] + out["p1"] and "【只管" not in out["p0"] + out["p1"]
    assert sorted(m["content"] for m in seen["project_memories"]) == ["写清用了多久", "标题不超过二十字"]


def _main_and_other(p1: str) -> tuple[str, str]:
    """简报 P1 → (原来那一截, 方向闸挡掉的那一截)。"""
    head = "[只管卡上写着"
    return (p1.split(head)[0], head + p1.split(head)[1]) if head in p1 else (p1, "")


def test_the_session_direction_gate_moves_the_other_soft_rules_to_their_own_block():
    """复审: 方向闸挡掉的 soft 规则(另一个方向的)卡上标了那一族贴型的稿照查, 所以简报里得给模型看 —— 不在原来那一截
    (那一截一个字不变、counts 照旧), 单独一截接在 P1 最后, 写明没标贴型的稿不用管。"""
    c = desk_client(memories=RULES)
    c.rows["projects"][0]["name"] = "示例项目 产品向"
    out = core.build_writing_brief(c, PROJ, user_id=ME)
    main, other = _main_and_other(out["p1"])
    assert "示例规则 2" not in main and out["counts"]["soft_dropped_by_direction"] == 1
    assert "示例规则 1【只管产品贴的稿】" in main and main.rstrip().endswith(core.DIRECTION_RULE_TAIL)
    assert "示例规则 3【只管产品贴的稿】" in out["p0"]
    assert other == core.OTHER_DIRECTION_BLOCK.format(names="流量贴/提问贴", direction="产品向", other="流量向",
                                                      bullets="• 示例规则 2")
    assert "卡上没写是哪种贴的稿不用管" in other and out["p1"].endswith(other)
    assert out["counts"]["soft_rules_for_other_layers"] == 1 and out["counts"]["soft_rules"] == 1

    # 一条被挡掉的都没有(项目名判不出方向): 没有这一截、没有这个键
    c2 = desk_client(memories=RULES)
    out2 = core.build_writing_brief(c2, PROJ, user_id=ME)
    assert "[只管卡上写着" not in out2["p1"] and "soft_rules_for_other_layers" not in out2["counts"]


def test_brief_without_a_p1_still_shows_the_other_direction_block():
    rows = [_rule(1, content="示例流量向规则", severity="soft", applicability="流量向")]
    c = desk_client(memories=rows)
    c.rows["projects"][0]["name"] = "示例项目 产品向"
    out = core.build_writing_brief(c, PROJ, user_id=ME)
    assert out["p1"].startswith("[只管卡上写着流量贴/提问贴的稿]") and "• 示例流量向规则" in out["p1"]


def _soft_rules_shown(out: dict, layer: str | None) -> set[str]:
    """简报告诉这一种卡要守的 soft 规则(示例规则 i → m-i): 原来那一截里没注贴型的 + 注了这一族的; 卡上标了贴型的再加上
    方向闸挡掉的那一截里写着这一族的。"""
    main, other = _main_and_other(out["p1"])
    fam = vocab.LAYER_DIRECTION.get(layer or "")
    got = set()
    for line in main.splitlines():
        if not line.startswith("• 示例规则 "):
            continue
        note = next((t for t, n in vocab.DIRECTION_RULE_NOTE.items() if n in line), None)
        if note is None or fam is None or note == fam:
            got.add("m-" + line.split("示例规则 ")[1][:1])
    if other and fam and core.DIRECTION_LAYER_NAMES.get(fam, "精品贴") in other.splitlines()[0]:
        got |= {"m-" + line.split("示例规则 ")[1][:1] for line in other.splitlines() if line.startswith("• 示例规则 ")}
    return got


def test_brief_and_per_draft_soft_checks_agree():
    """复审: 每篇被报「建议改」的 soft 规则, 简报里都告诉过模型这一种卡要守它; 反过来简报叫这一种卡守的、带检查的 soft
    规则, 这一篇都查了。"""
    lys = ("T", "P", None, "J")
    c, keys = _client(*lys)
    out = core.build_writing_brief(c, PROJ, user_id=ME)
    drafts = distinct_drafts(4)
    for d, k in zip(drafts, keys):
        d["angle_key"] = k
    got = _by_draft(core.commit_drafts(c, PROJ, drafts, user_id=ME))
    soft_ids = {r["id"] for r in RULES if r["severity"] == "soft"}
    for i, ly in enumerate(lys):
        assert set(got.get(i, [])) & soft_ids == _soft_rules_shown(out, ly), (i, ly)
    assert _soft_rules_shown(out, "T") == {"m-2"} and _soft_rules_shown(out, None) == {"m-1"}, "反证: 两族看到的不一样"


# ══════════════════════════════════════════════════════════════════════
# score_drafts 的代码查规则
# ══════════════════════════════════════════════════════════════════════

def test_score_drafts_checks_direction_rules_per_card_layer():
    c, keys = _client("T", "P", None, "Q")
    drafts = distinct_drafts(4)
    for d, k in zip(drafts, keys):
        d["angle_key"] = k
    out = core.commit_drafts(c, PROJ, drafts, user_id=ME)
    assert out["written"] == 4 and out["consumed_angles"] == 4
    assert _by_draft(out) == {
        0: ["m-2", "m-4"],                     # 流量贴: 流量向的 soft(产品向项目的方向闸原来会挡掉它)+ 通用的; 产品向的 hard 不管
        1: ["m-1", "m-3", "m-4"],              # 产品贴: 产品向的 + 通用的
        2: ["m-1", "m-3", "m-4"],              # 没标贴型: 原来的口径(方向闸挡掉流量向的 soft, hard 都管)
        3: ["m-2", "m-4"],                     # 提问贴: 同流量贴
    }
    assert c.rows["batch_metrics"][0]["meta"]["rule_checks"]["layered"] == 3


def test_score_drafts_keeps_product_and_premium_rules_apart():
    """精品贴只查精品向 + 通用的; 产品贴、流量贴、没标的都不查精品向的(hard 也不查)。"""
    c, keys = _client("J", "P", "T", None)
    c.rows["memories"] = c.rows["memories"] + [
        _rule(5, "required_phrase", {"any": ["示例精品话术"]}, severity="soft", applicability="精品向"),
        _rule(6, "required_phrase", {"any": ["示例精品合规"]}, severity="hard", applicability="精品向")]
    drafts = distinct_drafts(4)
    for d, k in zip(drafts, keys):
        d["angle_key"] = k
    out = core.commit_drafts(c, PROJ, drafts, user_id=ME)
    assert _by_draft(out) == {0: ["m-4", "m-5", "m-6"], 1: ["m-1", "m-3", "m-4"], 2: ["m-2", "m-4"], 3: ["m-1", "m-3", "m-4"]}


def test_an_unlabelled_batch_never_sees_premium_rules():
    c, _keys = _client()
    c.rows["memories"] = c.rows["memories"] + [
        _rule(6, "required_phrase", {"any": ["示例精品合规"]}, severity="hard", applicability="精品向")]
    out = core.commit_drafts(c, PROJ, distinct_drafts(2), user_id=ME)
    assert _by_draft(out) == {i: ["m-1", "m-3", "m-4"] for i in range(2)}


BROKEN = _rule(9, "required_phrase", {"bogus": 1}, severity="soft", applicability="流量向")   # 存的检查用不了


@pytest.mark.parametrize("lys,unchecked,n_rules", [
    ((None, None), [], 3),             # 没标贴型: 方向闸挡掉流量向的 soft(原来的口径)
    (("P", "P"), [], 3),               # 整批产品贴: 流量向的那几条哪一篇都不管 —— 不报「整批都没查」、不数
    (("T", "P"), ["m-9"], 4),          # 有一篇流量贴: 那条管得着它, 用不了就照报(用不了的不数进 rules)
])
def test_rules_that_apply_to_no_draft_are_not_reported_or_counted(lys, unchecked, n_rules):
    """复审: 标了贴型时池子先拿掉这一批哪一篇都不管的规则, rule_checks_unchecked 和 stats 只说管得着的。"""
    c, keys = _client(*lys)
    c.rows["memories"].append(dict(BROKEN))
    drafts = distinct_drafts(2)
    for d, k in zip(drafts, keys):
        d["angle_key"] = k
    out = core.commit_drafts(c, PROJ, drafts, user_id=ME)
    assert [u["rule_id"] for u in out.get("rule_checks_unchecked") or []] == unchecked
    meta = c.rows["batch_metrics"][0]["meta"]["rule_checks"]
    assert meta["rules"] == n_rules and meta.get("skipped", 0) == len(unchecked)


def test_score_drafts_without_layers_is_exactly_the_old_gate(monkeypatch):
    calls = []
    real = rulecheck.check
    monkeypatch.setattr(rulecheck, "check", lambda *a, **k: calls.append(k) or real(*a, **k))
    c, keys = _client(None, None)
    drafts = distinct_drafts(3)
    drafts[0]["angle_key"], drafts[1]["angle_key"] = keys
    out = core.commit_drafts(c, PROJ, drafts, user_id=ME)
    assert _by_draft(out) == {i: ["m-1", "m-3", "m-4"] for i in range(3)}
    assert "applies" not in calls[0], "一篇都没标就照原来那样调"
    assert "layered" not in c.rows["batch_metrics"][0]["meta"]["rule_checks"]


@pytest.mark.parametrize("broken", [("ledger_layers",), ("resolve_version_layers",),
                                    ("ledger_layers", "resolve_version_layers")])
def test_a_ledger_read_failure_does_not_move_a_consumed_draft(monkeypatch, broken):
    """销了牌的新稿, 贴型是销账时一并拿回来的那一行(review on aw#141): 之后台账哪条读不到都不碍它, 照那一行的 T 查。"""
    for name in broken:
        monkeypatch.setattr(store, name, lambda *a, **k: None)
    c, keys = _client("T")
    drafts = distinct_drafts(1)
    drafts[0]["angle_key"] = keys[0]
    out = core.commit_drafts(c, PROJ, drafts, user_id=ME)
    assert out["written"] == 1 and out["consumed_angles"] == 1, "读不到贴型不影响存档"
    assert _by_draft(out) == {0: ["m-2", "m-4"]}


def test_a_ledger_read_failure_falls_back_to_the_old_gate(monkeypatch):
    """没销成牌的新稿按 angle_key 找; 那一条也读不到: 原来的方向闸。"""
    monkeypatch.setattr(store, "consume_angle", lambda *a, **k: False)
    monkeypatch.setattr(store, "ledger_layers", lambda *a, **k: None)
    c, keys = _client("T")
    drafts = distinct_drafts(1)
    drafts[0]["angle_key"] = keys[0]
    out = core.commit_drafts(c, PROJ, drafts, user_id=ME)
    assert out["written"] == 1 and out["consumed_angles"] == 0, "读不到贴型不影响存档"
    assert _by_draft(out) == {0: ["m-1", "m-3", "m-4"]}


# ══════════════════════════════════════════════════════════════════════
# check_rules: Jev 规则题(按贴型分组的题库)和编出来的 code
# ══════════════════════════════════════════════════════════════════════

from tests.test_check_rules import answers, version  # noqa: E402
from tests.test_rule_compile import (PROJ as CPROJ, _fresh_compile_state, code_result, jev,  # noqa: E402,F401
                                     jev_sha, make_client, mem, question_result, stored)

V_T = "cccccccc-0000-4000-8000-0000000000f1"
V_P = "cccccccc-0000-4000-8000-0000000000f2"
V_N = "cccccccc-0000-4000-8000-0000000000f3"
R_PROD = mem(11, "示例软规则: 正文写到示例产品名", applicability="产品向")
R_TRAF = mem(12, "示例软规则: 正文不提品牌名", applicability="流量向")
R_ALL = mem(13, "示例硬规则: 不能写疗效", severity="hard")
R_PROD_CODE = mem(14, "示例硬规则: 正文不写「示例价格」", severity="hard", applicability="产品向")
R_TRAF_CODE = mem(15, "示例软规则: 正文不写「示例渠道」", applicability="流量向")
BODY = ("这是一段合成的正文, 只用来测试。第一句讲一件小事, 提到示例价格和示例渠道。第二句讲当时的感受。"
        "第三句收个尾。") * 2


def _q(rule, ask):
    return question_result(rule["id"], jev_sha(rule["content"], rule.get("applicability")), ask=ask, pass_if="否")


def _code(rule, word):
    return code_result(rule["id"], jev_sha(rule["content"], rule.get("applicability")),
                       {"kind": "forbidden_word", "words": [word], "where": ["body"]})


Q_PROD, Q_TRAF, Q_ALL = _q(R_PROD, "正文有没有漏掉示例产品名？"), _q(R_TRAF, "正文有没有提品牌名？"), _q(R_ALL, "有没有写疗效？")


def _rules_client(*, layers: dict[str, str], extra=(), extra_compiled=()):
    mems = [R_PROD, R_TRAF, R_ALL, R_PROD_CODE, R_TRAF_CODE, *extra]
    comp = [stored(R_PROD, Q_PROD), stored(R_TRAF, Q_TRAF), stored(R_ALL, Q_ALL), *extra_compiled,
            stored(R_PROD_CODE, _code(R_PROD_CODE, "示例价格")), stored(R_TRAF_CODE, _code(R_TRAF_CODE, "示例渠道"))]
    c = make_client(mems, comp, versions=[version(v, body=BODY) for v in (V_T, V_P, V_N)])
    # 销给 V_T / V_P 的那两张卡(台账); V_N 的卡在指纹行里记着 key, 台账那张没标贴型
    rows, keys = _ledger(layers.get(V_T), layers.get(V_P), None)
    for r, vid in zip(rows, (V_T, V_P)):
        r.update(project_id=CPROJ, consumed_version_id=vid, consumed_at="2026-11-02T00:00:00+00:00")
    rows[2]["project_id"] = CPROJ
    c.rows["angle_ledger"] = rows
    c.rows["draft_fingerprints"] = [{"project_id": CPROJ, "version_id": V_N, "angle_key": keys[2],
                                     "created_at": "2026-11-02T00:00:00+00:00"}]
    return c


@pytest.fixture
def wired(jev, monkeypatch):                    # noqa: F811
    monkeypatch.setattr(config, "JUDGE_DRAFT_TOOL_TIMEOUT_SEC", 18.0)
    monkeypatch.setattr(core, "_kick_rule_compile", lambda *a, **k: "started")
    jev.judge = answers(**{q["questions"][0]["qid"]: {"answer": "是", "p": 0.9, "ambiguous": False}
                           for q in (Q_PROD, Q_TRAF, Q_ALL)})
    return jev


def _banks(jev) -> dict[str, list[str]]:
    return {x["json"]["subject_id"]: sorted(q["id"] for q in x["json"]["project_bank"]["questions"])
            for x in jev.calls if x["url"].endswith("/judge_draft")}


def _rule_ids(row) -> list[str]:
    return sorted({e["rule_id"] for e in row["violations"]})


def test_check_rules_sends_each_layer_group_its_own_bank_and_runs_code_per_layer(wired):
    c = _rules_client(layers={V_T: "T", V_P: "P"})
    out = core.check_rules(c, CPROJ, [V_T, V_P, V_N], user_id=ME)
    qid = {r["id"]: q["questions"][0]["qid"] for r, q in ((R_PROD, Q_PROD), (R_TRAF, Q_TRAF), (R_ALL, Q_ALL))}
    assert _banks(wired) == {
        V_T: sorted([qid[R_TRAF["id"]], qid[R_ALL["id"]]]),          # 流量贴: 流量向 + 通用(项目名是产品向也一样)
        V_P: sorted([qid[R_PROD["id"]], qid[R_ALL["id"]]]),          # 产品贴: 产品向 + 通用
        V_N: sorted([qid[R_PROD["id"]], qid[R_ALL["id"]]]),          # 没标: 原来的方向闸(产品向项目)
    }
    rows = {r["version_id"]: r for r in out["versions"]}
    assert _rule_ids(rows[V_T]) == sorted([R_TRAF["id"], R_ALL["id"], R_TRAF_CODE["id"]])
    assert _rule_ids(rows[V_P]) == sorted([R_PROD["id"], R_ALL["id"], R_PROD_CODE["id"]])
    assert _rule_ids(rows[V_N]) == sorted([R_PROD["id"], R_ALL["id"], R_PROD_CODE["id"]])
    assert rows[V_T]["layer"] == "流量贴" and rows[V_P]["layer"] == "产品贴" and "layer" not in rows[V_N]
    assert out["rules"]["pool"] == 5, "有稿子标了贴型时池子里留着管得着某一篇的规则(这里五条都管得着), 逐篇分组"


R_PREM = mem(17, "示例软规则: 结尾不收口", applicability="精品向")
R_PREM_CODE = mem(18, "示例硬规则: 正文不写「示例价格」(精品贴)", severity="hard", applicability="精品向")


@pytest.mark.parametrize("ly,n_pool", [("J", 6), (None, 3)])
def test_check_rules_asks_premium_rules_only_of_premium_drafts(wired, ly, n_pool):
    """精品贴那一篇只问精品向 + 通用的; 这次一篇都没标时, 精品向的规则(hard 也一样)不进池子。"""
    q = _q(R_PREM, "结尾有没有收口？")
    wired.judge = answers(**{x["questions"][0]["qid"]: {"answer": "是", "p": 0.9, "ambiguous": False}
                             for x in (Q_PROD, Q_TRAF, Q_ALL, q)})
    c = _rules_client(layers={V_P: ly} if ly else {}, extra=[R_PREM, R_PREM_CODE],
                      extra_compiled=[stored(R_PREM, q), stored(R_PREM_CODE, _code(R_PREM_CODE, "示例价格"))])
    out = core.check_rules(c, CPROJ, [V_P, V_N], user_id=ME)
    rows = {r["version_id"]: r for r in out["versions"]}
    normal = sorted([R_PROD["id"], R_ALL["id"], R_PROD_CODE["id"]])
    assert _rule_ids(rows[V_N]) == normal
    assert _rule_ids(rows[V_P]) == (sorted([R_PREM["id"], R_ALL["id"], R_PREM_CODE["id"]]) if ly else normal)
    assert out["rules"]["pool"] == (5 if ly else n_pool)


def test_check_rules_without_layers_is_the_old_single_bank(wired):
    c = _rules_client(layers={})
    out = core.check_rules(c, CPROJ, [V_T, V_P, V_N], user_id=ME)
    banks = _banks(wired)
    assert len(set(map(tuple, banks.values()))) == 1 and len(banks) == 3
    assert all("layer" not in r for r in out["versions"])
    assert out["rules"]["pool"] == 3, "方向闸照旧挡掉两条流量向的 soft"
    for r in out["versions"]:
        assert _rule_ids(r) == sorted([R_PROD["id"], R_ALL["id"], R_PROD_CODE["id"]])


def test_check_rules_skips_jev_for_a_group_with_no_questions(wired):
    """流量贴那一组只剩 code(没有规则题): 那一篇不发 Jev, code 照查。"""
    mems = [R_PROD, R_TRAF_CODE]
    comp = [stored(R_PROD, Q_PROD), stored(R_TRAF_CODE, _code(R_TRAF_CODE, "示例渠道"))]
    c = make_client(mems, comp, versions=[version(v, body=BODY) for v in (V_T, V_P)])
    rows, _keys = _ledger("T", "P")
    for r, vid in zip(rows, (V_T, V_P)):
        r.update(project_id=CPROJ, consumed_version_id=vid, consumed_at="2026-11-02T00:00:00+00:00")
    c.rows["angle_ledger"] = rows
    out = core.check_rules(c, CPROJ, [V_T, V_P], user_id=ME)
    assert list(_banks(wired)) == [V_P]
    by = {r["version_id"]: r for r in out["versions"]}
    assert _rule_ids(by[V_T]) == [R_TRAF_CODE["id"]] and "judge_status" not in by[V_T]
    assert _rule_ids(by[V_P]) == [R_PROD["id"]]


R_TRAF_NEW = mem(16, "示例软规则: 还没编译的流量向规则", applicability="流量向")


def test_check_rules_pool_only_holds_rules_that_apply_to_some_target(wired):
    """复审: 几篇全是产品向那一族时, 流量向的规则(编了的、还没编的)哪一篇都不管 —— 不进池子、不数进 uncompiled(不为它们
    补编)、next_step 不提; 有一篇流量贴时照旧算。"""
    c = _rules_client(layers={V_T: "P", V_P: "P"})
    c.rows["memories"].append(dict(R_TRAF_NEW))
    out = core.check_rules(c, CPROJ, [V_T, V_P], user_id=ME)
    assert out["rules"]["pool"] == 3 and out["uncompiled_rules"] == 0 and out["rules"]["uncompiled"] == 0
    assert "uncompiled_reason" not in out["rules"] and "还没有编译结果" not in out.get("next_step", "")
    assert all(R_TRAF["id"] not in _rule_ids(r) and R_TRAF_CODE["id"] not in _rule_ids(r) for r in out["versions"])

    wired.calls.clear()
    c2 = _rules_client(layers={V_T: "T", V_P: "P"})
    c2.rows["memories"].append(dict(R_TRAF_NEW))
    out2 = core.check_rules(c2, CPROJ, [V_T, V_P], user_id=ME)
    assert out2["rules"]["pool"] == 6 and out2["uncompiled_rules"] == 1


def test_version_layers_reads_the_consumed_row_then_the_fingerprint_key():
    c = _rules_client(layers={V_T: "T"})
    c.rows["angle_ledger"][2]["dims"]["_draw"]["ly"] = "Q"            # V_N 那张卡(指纹行记的 key)
    assert store.version_layers(c, CPROJ, [V_T, V_P, V_N, "nope"]) == {V_T: "T", V_N: "Q"}

    class Boom(FakeClient):
        def _execute(self, q):
            raise RuntimeError("statement timeout")
    assert store.version_layers(Boom(), CPROJ, [V_T]) is None
    assert core._version_layers(Boom(), CPROJ, [V_T]) == {}


# ══════════════════════════════════════════════════════════════════════
# G · 判定的 product_role 和贴型对不上: 一句提示(不拦存档, 不多调 Jev)
# ══════════════════════════════════════════════════════════════════════

def test_judge_client_keeps_only_product_role_from_the_profile():
    body = {"passed": True, "hard_fails": [], "plan": [], "unjudged": [],
            "profile": {"product_role": "未出现", "opening_type": "具体事件"}}
    assert judge_client._normalize_ok(body)["product_role"] == "未出现"
    assert "product_role" not in judge_client._normalize_ok({**body, "profile": {"opening_type": "具体事件"}})
    assert "product_role" not in judge_client._normalize_ok({k: v for k, v in body.items() if k != "profile"})


@pytest.fixture
def judged(monkeypatch):
    monkeypatch.setattr(config, "JUDGE_URL", "https://judge.example.invalid")
    monkeypatch.setattr(config, "JUDGE_API_KEY", "jk")
    roles: dict[str, str] = {}
    sent: list[dict] = []

    def fake(payload, *, timeout=None):
        sent.append(payload)
        extra = {"product_role": roles[payload["title"]]} if payload["title"] in roles else {}
        return judge_client.result(judge_client.JUDGE_OK, http_status=200, passed=True, calls=2, written=20, **extra)
    monkeypatch.setattr(judge_client, "judge_draft", fake)
    return roles, sent


def _judged_client(*lys):
    c, keys = _client(*lys)
    c.rows["memories"] = []
    c.rows["tv_project_map"] = [{"tv_project_id": "DEMO_phase1", "project_id": PROJ, "ingest_target": True}]
    return c, keys


def test_layer_hints_for_a_product_card_without_the_product_and_a_traffic_card_led_by_it(judged):
    roles, sent = judged
    c, keys = _judged_client("P", "T", "J", None)
    drafts = distinct_drafts(5)
    for d, k in zip(drafts, keys):
        d["angle_key"] = k
    for d, role in zip(drafts, ("未出现", "主角", "解决方案", "未出现", "主角")):
        roles[d["title"]] = role
    out = core.commit_drafts(c, PROJ, drafts, user_id=ME)
    assert len(sent) == 5, "只用存档那次判定的回包, 不多调"
    rows = {r["index"]: r for r in out["judge"]["results"]}
    assert rows[0]["layer_hint"] == core.LAYER_HINT["product"].format(name="产品贴", role="未出现")
    assert rows[1]["layer_hint"] == core.LAYER_HINT["traffic"].format(name="流量贴", role="主角")
    assert all("layer_hint" not in rows[i] for i in (2, 3, 4)), "精品贴判出解决方案 / 没标贴型的不提示"
    assert all(core.JUDGE_PRODUCT_ROLE_KEY not in r and "product_role" not in r for r in rows.values())
    assert "index 是 0、1 的 2 篇带了 layer_hint" in out["next_step"]
    assert core.JUDGE_PRODUCT_ROLE_KEY not in json.dumps(c.rows["batch_metrics"][0], ensure_ascii=False, default=str)


def test_layer_hints_for_a_premium_card(judged):
    """精品贴: 产品成了主角提示一句「去掉产品那句还成不成立」, 产品没出场照产品贴那一句提示。"""
    roles, _sent = judged
    c, keys = _judged_client("J", "J", "J")
    drafts = distinct_drafts(3)
    for d, k, role in zip(drafts, keys, ("主角", "未出现", "顺带一提")):
        d["angle_key"] = k
        roles[d["title"]] = role
    rows = {r["index"]: r for r in core.commit_drafts(c, PROJ, drafts, user_id=ME)["judge"]["results"]}
    assert rows[0]["layer_hint"] == core.LAYER_HINT["premium"].format(name="精品贴", role="主角")
    assert rows[1]["layer_hint"] == core.LAYER_HINT["product"].format(name="精品贴", role="未出现")
    assert "layer_hint" not in rows[2]


def test_no_layers_no_hints_and_the_judge_block_is_unchanged(judged):
    roles, _sent = judged
    c, _keys = _judged_client()
    drafts = distinct_drafts(2)
    for d in drafts:
        roles[d["title"]] = "未出现"
    out = core.commit_drafts(c, PROJ, drafts, user_id=ME)
    for r in out["judge"]["results"]:
        assert "layer_hint" not in r and core.JUDGE_PRODUCT_ROLE_KEY not in r
    assert "layer_hint" not in out["next_step"]


def test_layer_vocab_maps_every_direction():
    assert vocab.LAYER_DIRECTION == {"P": "产品向", "T": "流量向", "Q": "流量向", "J": "精品向"}
    assert set(vocab.LAYER_FAMILY) == set(vocab.LAYER_DIRECTION) == set(vocab.LAYERS)
    assert len({vocab.LAYER_FAMILY[c] for c in "PTJ"}) == 3 and vocab.LAYER_FAMILY["T"] == vocab.LAYER_FAMILY["Q"]
    assert set(vocab.DIRECTION_RULE_NOTE) == set(core.RULE_DIRECTIONS) == set(core._GROUP_LAYER)
    assert all(vocab.LAYER_DIRECTION[c] == d for d, c in core._GROUP_LAYER.items())
    assert core.detect_direction("示例精品咖啡") == "", "项目名里带「精品」多半在说产品, 不当成方向"


# ══════════════════════════════════════════════════════════════════════
# H · 改稿的贴型跟着原来那篇走, 不跟着同一个 key 后来重发的那张(Codex review on aw#141)
# ══════════════════════════════════════════════════════════════════════

def test_a_revision_keeps_the_layer_of_the_card_it_was_written_from(monkeypatch):
    """原来那篇按产品贴的卡写、存档销了牌; 后来写手点名再写一次这个角度(repeat_of), 这次说是流量贴 —— 台账多一行 ly=T,
    抽得更晚。改原来那篇(带 replaces_version_id, 还带着原来的 angle_key)查规则要照产品贴查; 按重发那张写的新稿才是流量贴。"""
    from deskcore import priors
    from tests.test_delivery_revision import _embed
    c, keys = _client("P")
    c.rows["angle_ledger"][0]["drawn_at"] = "2026-10-01T00:00:00+00:00"
    drafts = distinct_drafts(2, seed=7)
    first = core.commit_drafts(c, PROJ, [{**drafts[0], "angle_key": keys[0]}], user_id=ME)
    assert first["consumed_angles"] == 1 and _by_draft(first) == {0: ["m-1", "m-3", "m-4"]}
    v1 = first["version_ids"][0]

    monkeypatch.setattr(priors, "get_profile", lambda *a, **k: priors.uniform_profile(PROJ))
    rep = core.draw_angles(c, PROJ, 1, user_id=ME, repeat_of=[keys[0]], layer="流量贴")
    assert rep["delivered"] == 1 and rep["angles"][0]["layer"] == "流量贴"
    assert store.ledger_layers(c, PROJ, [keys[0]]) == {keys[0]: "T"}, "按 key 找到的是重发那张"

    _embed(c)
    revised = {**drafts[0], "body": drafts[0]["body"] + "后来补了一句。", "angle_key": keys[0], "replaces_version_id": v1}
    out = core.commit_drafts(c, PROJ, [revised, {**drafts[1], "angle_key": keys[0]}], user_id=ME)
    assert out["written"] == 2 and out["replaced"]
    assert _by_draft(out) == {0: ["m-1", "m-3", "m-4"],        # 改原来那篇: 产品贴(产品向 + 通用)
                              1: ["m-2", "m-4"]}               # 按重发那张写的新稿: 流量贴(流量向 + 通用)


def test_draft_layers_reads_the_old_version_first_and_falls_back_to_the_key(monkeypatch):
    asked = []
    monkeypatch.setattr(store, "resolve_version_layers",
                        lambda c, p, vids: asked.append(vids) or ({"old-1": "P"}, {"old-1"}))
    monkeypatch.setattr(store, "ledger_layers", lambda c, p, keys: {"k": "T"})
    drafts = [{"angle_key": "k"}, {"angle_key": "k"}, {"angle_key": "k"}, {}]
    got = core._draft_layers(None, PROJ, drafts, [0, 1, 2, 3], replaced={0: "old-1", 1: "old-2", 9: "old-9"})
    assert got == {0: "P", 1: "T", 2: "T"}, "旧版那条线找不到的(old-2)才按 key 找"
    assert asked == [["old-1", "old-2"]], "只查这次存进去的那几篇"
    monkeypatch.setattr(store, "resolve_version_layers", lambda *a: None)       # 读不到: 按 key
    assert core._draft_layers(None, PROJ, drafts, [0, 1, 2, 3], replaced={0: "old-1"}) == {0: "T", 1: "T", 2: "T"}
    asked.clear()
    monkeypatch.setattr(store, "resolve_version_layers", lambda c, p, vids: asked.append(vids) or ({}, set()))
    assert core._draft_layers(None, PROJ, drafts, [0]) == {0: "T"} and asked == [], "没有改稿就不走旧版那条线"


def test_draft_layers_does_not_fall_back_to_the_key_when_the_old_card_is_unlabelled(monkeypatch):
    """旧版那条线上找到了卡、卡没标贴型(贴型上线之前抽的牌): 那一篇不标贴型(照原来的方向闸), 不按 key 拿重发那张的贴型;
    那条线上压根没找到卡的才按 key 找。"""
    monkeypatch.setattr(store, "resolve_version_layers",
                        lambda c, p, vids: ({"old-1": "P"}, {"old-1", "old-2"}))
    monkeypatch.setattr(store, "ledger_layers", lambda c, p, keys: {"k": "T"})
    drafts = [{"angle_key": "k"}, {"angle_key": "k"}, {"angle_key": "k"}, {"angle_key": "k"}]
    got = core._draft_layers(None, PROJ, drafts, [0, 1, 2, 3], replaced={0: "old-1", 1: "old-2", 2: "old-3"})
    assert got == {0: "P", 2: "T", 3: "T"}, "old-2 定下来了、没标: 第 1 篇不标; old-3 没定下来: 按 key"


ITEM = "dddddddd-0000-4000-8000-0000000000e1"
V_ORIG = "cccccccc-0000-4000-8000-0000000000e1"
V_REV = "cccccccc-0000-4000-8000-0000000000e2"


def _revision_client(*, rev_project=None, orig_ly="P"):
    """一篇稿子两版: V_ORIG 按产品贴的卡写、销了牌; V_REV 是改稿重存的新版(不销牌, 指纹行记着同一个 key)。同一个 key
    后来被 repeat_of 换成流量贴重发过(台账多一行 ly=T, 抽得更晚、还没用)。``orig_ly=None``: 原来那张卡没标贴型(贴型
    上线之前抽的牌), V_ORIG 自己也有指纹行记着那个 key。"""
    mems = [R_PROD, R_TRAF, R_ALL, R_PROD_CODE, R_TRAF_CODE]
    comp = [stored(R_PROD, Q_PROD), stored(R_TRAF, Q_TRAF), stored(R_ALL, Q_ALL),
            stored(R_PROD_CODE, _code(R_PROD_CODE, "示例价格")), stored(R_TRAF_CODE, _code(R_TRAF_CODE, "示例渠道"))]
    vs = []
    for num, vid in enumerate((V_ORIG, V_REV), start=1):
        v = version(vid, body=BODY)
        pid = rev_project if (vid == V_REV and rev_project) else CPROJ
        v.update(item_id=ITEM, version_num=num, items={"id": ITEM, "batches": {"project_id": pid}})
        vs.append(v)
    c = make_client(mems, comp, versions=vs)
    dims = dict(CELLS[0])
    k = angle_key(dims)
    c.rows["angle_ledger"] = [
        {"id": "orig", "project_id": CPROJ, "angle_key": k,
         "dims": {**dims, "_draw": {"src": "w", **({"ly": orig_ly} if orig_ly else {})}},
         "drawn_by": ME, "drawn_at": "2026-10-01T00:00:00+00:00", "consumed_version_id": V_ORIG,
         "consumed_at": "2026-10-02T00:00:00+00:00"},
        {"id": "reissue", "project_id": CPROJ, "angle_key": k,
         "dims": {**dims, "_draw": {"src": "rep", "of": k, "ly": "T"}},
         "drawn_by": ME, "drawn_at": "2026-11-02T00:00:00+00:00", "consumed_version_id": None, "consumed_at": None}]
    c.rows["draft_fingerprints"] = [{"project_id": CPROJ, "version_id": V_REV, "angle_key": k,
                                     "created_at": "2026-11-02T00:00:00+00:00"}]
    if orig_ly is None:
        c.rows["draft_fingerprints"].insert(0, {"project_id": CPROJ, "version_id": V_ORIG, "angle_key": k,
                                                "created_at": "2026-10-02T00:00:00+00:00"})
    return c, k


def test_version_layers_follows_the_item_for_a_revision_that_never_consumed_a_card():
    c, k = _revision_client()
    assert store.ledger_layers(c, CPROJ, [k]) == {k: "T"}, "反证: 按指纹行的 key 找到的是重发那张"
    assert store.version_layers(c, CPROJ, [V_REV]) == {V_REV: "P"}
    assert store.version_layers(c, CPROJ, [V_ORIG, V_REV]) == {V_ORIG: "P", V_REV: "P"}
    c.calls.clear()
    assert store.version_layers(c, CPROJ, [V_ORIG]) == {V_ORIG: "P"}
    assert not [q for q in c.calls if q["table"] == "versions"], "自己销过牌的不查同一篇别的版本"
    # 别的项目的版本查不出 item(同 items_for_versions): 不走这一步, 照原来按指纹行的 key 找
    c2, _k = _revision_client(rev_project="aaaaaaaa-0000-0000-0000-00000000ffff")
    assert store.version_layers(c2, CPROJ, [V_REV]) == {V_REV: "T"}


def test_version_layers_lineage_read_failure_is_fail_soft(monkeypatch):
    c, _k = _revision_client()

    def boom(*a, **k):
        raise RuntimeError("statement timeout")
    monkeypatch.setattr(store, "items_for_versions", boom)
    assert store.version_layers(c, CPROJ, [V_REV]) is None
    assert core._version_layers(c, CPROJ, [V_REV]) == {}


def test_check_rules_on_a_revised_version_uses_the_original_cards_layer(wired):
    c, _k = _revision_client()
    out = core.check_rules(c, CPROJ, [V_REV], user_id=ME)
    qid = {r["id"]: q["questions"][0]["qid"] for r, q in ((R_PROD, Q_PROD), (R_TRAF, Q_TRAF), (R_ALL, Q_ALL))}
    assert _banks(wired) == {V_REV: sorted([qid[R_PROD["id"]], qid[R_ALL["id"]]])}, "产品贴: 产品向 + 通用"
    row = out["versions"][0]
    assert row["layer"] == "产品贴"
    assert _rule_ids(row) == sorted([R_PROD["id"], R_ALL["id"], R_PROD_CODE["id"]])


# ══════════════════════════════════════════════════════════════════════
# I · 原来那张卡没标贴型(贴型上线之前抽的牌), 那个 key 后来被 repeat_of 标上贴型重发: 原来那篇和它的改稿都不跟着换方向
# ══════════════════════════════════════════════════════════════════════

def test_an_unlabelled_original_keeps_its_rules_after_the_key_is_reissued_with_a_layer(monkeypatch):
    """原来那篇按没标贴型的卡写、存档销了牌(方向闸: 产品向项目 → 产品向 + 通用); 后来同一个 key 点名重发成流量贴。
    原来那一版查贴型还是没标(不按 key 拿重发那张的 T), 改它的那一版照原来的方向闸查; 按重发那张写的新稿才是流量贴。"""
    from deskcore import priors
    from tests.test_delivery_revision import _embed
    c, keys = _client(None)
    c.rows["angle_ledger"][0]["drawn_at"] = "2026-10-01T00:00:00+00:00"
    drafts = distinct_drafts(2, seed=7)
    first = core.commit_drafts(c, PROJ, [{**drafts[0], "angle_key": keys[0]}], user_id=ME)
    assert first["consumed_angles"] == 1 and _by_draft(first) == {0: ["m-1", "m-3", "m-4"]}
    v1 = first["version_ids"][0]

    monkeypatch.setattr(priors, "get_profile", lambda *a, **k: priors.uniform_profile(PROJ))
    rep = core.draw_angles(c, PROJ, 1, user_id=ME, repeat_of=[keys[0]], layer="流量贴")
    assert rep["delivered"] == 1 and rep["angles"][0]["layer"] == "流量贴"
    assert store.ledger_layers(c, PROJ, [keys[0]]) == {keys[0]: "T"}, "反证: 按 key 找到的是重发那张"
    assert store.version_layers(c, PROJ, [v1]) == {}, "原来那一版销的那张卡没标: 就是没标"
    assert store.resolve_version_layers(c, PROJ, [v1]) == ({}, {v1})

    _embed(c)
    revised = {**drafts[0], "body": drafts[0]["body"] + "后来补了一句。", "angle_key": keys[0], "replaces_version_id": v1}
    out = core.commit_drafts(c, PROJ, [revised, {**drafts[1], "angle_key": keys[0]}], user_id=ME)
    assert out["written"] == 2 and out["replaced"]
    assert _by_draft(out) == {0: ["m-1", "m-3", "m-4"],        # 改原来那篇: 照原来的方向闸, 和原来那一版一样
                              1: ["m-2", "m-4"]}               # 按重发那张写的新稿: 流量贴(流量向 + 通用)
    v_new = out["version_ids"][1]
    assert store.version_layers(c, PROJ, [v1, v_new]) == {v_new: "T"}, "重发那张销给新稿: 新稿是流量贴, 原来那一版照旧"
    # 改稿那一版(自己不销牌)走同一篇稿子别的版本那条线: 见 test_version_layers_settles_an_unlabelled_consumed_card_...


def test_version_layers_settles_an_unlabelled_consumed_card_for_the_version_and_its_revision():
    c, k = _revision_client(orig_ly=None)
    assert store.ledger_layers(c, CPROJ, [k]) == {k: "T"}, "反证: 按指纹行的 key 找到的是重发那张"
    assert store.version_layers(c, CPROJ, [V_ORIG]) == {}, "自己销的那张没标: 不按 key 找"
    assert store.version_layers(c, CPROJ, [V_REV]) == {}, "同一篇稿子别的版本销的那张没标: 不按 key 找"
    assert store.resolve_version_layers(c, CPROJ, [V_ORIG, V_REV]) == ({}, {V_ORIG, V_REV})
    # 原来那张标了的: 照旧
    c2, _k = _revision_client()
    assert store.resolve_version_layers(c2, CPROJ, [V_ORIG, V_REV]) == ({V_ORIG: "P", V_REV: "P"}, {V_ORIG, V_REV})
    # 别的项目的版本查不出 item: 没定下来, 照原来按指纹行的 key 找
    c3, _k = _revision_client(rev_project="aaaaaaaa-0000-0000-0000-00000000ffff", orig_ly=None)
    assert store.resolve_version_layers(c3, CPROJ, [V_REV]) == ({V_REV: "T"}, set())


def test_lineage_takes_the_lowest_numbered_consumed_version_even_when_it_is_unlabelled():
    """一篇稿子几版都销过牌(不该有): 取版本号最小的那一版那张卡 —— 它没标贴型就是没标, 不跳到后面标了的那一版。"""
    c, k = _revision_client(orig_ly=None)
    v3 = "cccccccc-0000-4000-8000-0000000000e3"
    c.rows["versions"].append({**c.rows["versions"][1], "id": v3, "version_num": 3})
    c.rows["angle_ledger"].append({"id": "late", "project_id": CPROJ, "angle_key": k,
                                   "dims": {**CELLS[0], "_draw": {"src": "w", "ly": "T"}}, "drawn_by": ME,
                                   "drawn_at": "2026-11-01T00:00:00+00:00", "consumed_version_id": v3,
                                   "consumed_at": "2026-11-01T00:00:00+00:00"})
    assert store.resolve_version_layers(c, CPROJ, [V_REV]) == ({}, {V_REV})


def test_check_rules_on_an_unlabelled_original_and_its_revision_uses_the_direction_gate(wired):
    c, _k = _revision_client(orig_ly=None)
    out = core.check_rules(c, CPROJ, [V_ORIG, V_REV], user_id=ME)
    banks = _banks(wired)
    assert set(banks) == {V_ORIG, V_REV} and banks[V_ORIG] == banks[V_REV], "两版同一个题库(原来的方向闸)"
    for row in out["versions"]:
        assert "layer" not in row
        assert _rule_ids(row) == sorted([R_PROD["id"], R_ALL["id"], R_PROD_CODE["id"]])


# ══════════════════════════════════════════════════════════════════════
# J · 新稿的贴型按它销的那一行找, 不按 key 找最近抽的那一行(Codex review on aw#141)
# ══════════════════════════════════════════════════════════════════════

def _two_open_rows(c) -> tuple[str, str]:
    """台账里同一个 key 两行都没销: 早先那张产品贴没写、占坑过期了, 同一个角度后来又按流量贴发了一次(抽得更晚)。两行都是
    调用者自己抽的 —— consume_angle 销最早那一行(P), ledger_layers 按 key 找的是最近抽的那一行(T)。回 (key, 早先那行的 id)。"""
    first = c.rows["angle_ledger"][0]
    first["drawn_at"] = "2026-10-01T00:00:00+00:00"
    again = {**first, "id": "l0-again", "drawn_at": "2026-11-02T00:00:00+00:00",
             "dims": {**first["dims"], "_draw": {**first["dims"]["_draw"], "ly": "T"}}}
    c.rows["angle_ledger"].append(again)
    return first["angle_key"], first["id"]


def _make_checkable(c, vids: list[str]) -> None:
    """同一个 client 接着跑 check_rules: 存档建出来的版本行补上归属(假件不连表), 加几条编译好的带方向规则(本项目的)。"""
    for v in c.rows["versions"]:
        if v["id"] in vids:
            v["items"] = {"id": v["item_id"], "batches": {"project_id": PROJ}}
    mems = [{**r, "project_id": PROJ} for r in (R_PROD, R_TRAF, R_ALL, R_PROD_CODE, R_TRAF_CODE)]
    c.rows["memories"] += mems
    c.rows["rule_compiles"] = [stored(mems[0], Q_PROD), stored(mems[1], Q_TRAF), stored(mems[2], Q_ALL),
                               stored(mems[3], _code(R_PROD_CODE, "示例价格")),
                               stored(mems[4], _code(R_TRAF_CODE, "示例渠道"))]
    c.rows["tv_project_map"] = [{"tv_project_id": "DEMO_phase1", "project_id": PROJ, "ingest_target": True}]
    c.rows["truth_vault.projects"] = [{"project_id": "DEMO_phase1", "category": "示例品类"}]


def test_a_new_draft_takes_the_layer_of_the_row_it_consumed_and_check_rules_agrees(wired):
    """Codex 那个场景原样: 同一个 key 台账里一行 P(早, 没写)、一行 T(晚), 都没销。存档销的是 P 那一行, score_drafts 查规则
    就照产品贴查(原来按 key 找到 T、照流量贴查); 之后对同一版调 check_rules(按销给它的那一行找)也是产品贴 —— 两边同一个方向。"""
    c, _keys = _client("P")
    k, p_row = _two_open_rows(c)
    assert store.ledger_layers(c, PROJ, [k]) == {k: "T"}, "反证: 按 key 找到的是最近抽的那一行"
    drafts = distinct_drafts(1, seed=11)
    drafts[0].update(angle_key=k, body=drafts[0]["body"] + "顺手提到示例价格和示例渠道。")
    out = core.commit_drafts(c, PROJ, drafts, user_id=ME)
    assert out["written"] == 1 and out["consumed_angles"] == 1
    vid = out["version_ids"][0]
    rows = {r["id"]: r for r in c.rows["angle_ledger"]}
    assert rows[p_row]["consumed_version_id"] == vid and rows["l0-again"]["consumed_version_id"] is None
    assert _by_draft(out) == {0: ["m-1", "m-3", "m-4"]}, "产品贴: 产品向 + 通用(不是流量贴的 m-2 / m-4)"
    assert store.version_layers(c, PROJ, [vid]) == {vid: "P"}

    _make_checkable(c, [vid])
    wired.calls.clear()
    got = core.check_rules(c, PROJ, [vid], user_id=ME)
    qid = {r["id"]: q["questions"][0]["qid"] for r, q in ((R_PROD, Q_PROD), (R_TRAF, Q_TRAF), (R_ALL, Q_ALL))}
    assert _banks(wired) == {vid: sorted([qid[R_PROD["id"]], qid[R_ALL["id"]]])}, "check_rules 也是产品贴的题库"
    row = got["versions"][0]
    assert row["version_id"] == vid and row["layer"] == "产品贴"
    assert _rule_ids(row) == sorted([R_PROD["id"], R_ALL["id"], R_PROD_CODE["id"]]), "编出来的 code 也只查产品向那一组"


def test_a_new_draft_that_consumed_an_unlabelled_row_does_not_take_the_keys_later_layer():
    """销的那一行没标贴型(贴型上线之前抽的牌), 同一个 key 后来按流量贴又发了一次、还没销: 这一篇不标贴型, 照原来的方向闸查,
    和 check_rules(version_layers 回 {})一样; 不按 key 拿 T。"""
    c, _keys = _client(None)
    k, p_row = _two_open_rows(c)
    assert store.ledger_layers(c, PROJ, [k]) == {k: "T"}
    drafts = distinct_drafts(1, seed=12)
    drafts[0]["angle_key"] = k
    out = core.commit_drafts(c, PROJ, drafts, user_id=ME)
    vid = out["version_ids"][0]
    assert {r["id"]: r for r in c.rows["angle_ledger"]}[p_row]["consumed_version_id"] == vid
    assert _by_draft(out) == {0: ["m-1", "m-3", "m-4"]}, "没标: 方向闸(产品向项目)"
    assert store.version_layers(c, PROJ, [vid]) == {}
    assert "layered" not in c.rows["batch_metrics"][0]["meta"]["rule_checks"], "一篇都没标: 和原来一字不差"


def test_a_new_draft_whose_consumption_missed_falls_back_to_the_key(monkeypatch):
    """销账没销成(并发抢先之类)的新稿: 台账里没有销给它的那一行, 照原来按 angle_key 找(check_rules 那边同样按指纹行的 key
    找, 还是同一张)。"""
    monkeypatch.setattr(store, "consume_angle", lambda *a, **k: False)
    c, keys = _client("T")
    drafts = distinct_drafts(1, seed=13)
    drafts[0]["angle_key"] = keys[0]
    out = core.commit_drafts(c, PROJ, drafts, user_id=ME)
    assert out["consumed_angles"] == 0
    vid = out["version_ids"][0]
    assert _by_draft(out) == {0: ["m-2", "m-4"]}
    assert store.version_layers(c, PROJ, [vid]) == {vid: "T"}


def test_draft_layers_takes_the_consumed_rows_layer_without_reading(monkeypatch):
    """销了牌的新稿(``consumed``: 销的那一行卡上标的贴型, 没标是 None)直接用它: 不为它们读台账, 按版本那条读不到 / 抛了
    也不退回按 key 找(review on aw#141); 改稿那几篇照旧按旧版那条线找, 读不到退回按 key 找(d2ae243)。"""
    asked, keyed = [], []
    monkeypatch.setattr(store, "resolve_version_layers",
                        lambda c, p, vids: asked.append(vids) or ({"old-1": "J"}, {"old-1"}))
    monkeypatch.setattr(store, "ledger_layers", lambda c, p, keys: keyed.append(keys) or {"k": "T"})
    drafts = [{"angle_key": "k"} for _ in range(5)]
    got = core._draft_layers(None, PROJ, drafts, [0, 1, 2, 3, 4], replaced={3: "old-1"},
                             consumed={0: "P", 1: None, 9: "Q"})
    assert got == {0: "P", 2: "T", 3: "J", 4: "T"}, \
        "销的那行是 P; 销的那行没标: 不标、不按 key; 没销成的第 2、4 篇: 按 key; 改稿: 旧版那张 J"
    assert asked == [["old-1"]], "只为改稿的旧版读一次, 销了牌的新稿不读"

    def boom(*a):
        raise RuntimeError("statement timeout")
    for broken in (lambda *a: None, boom):                                      # 按版本那条读不到 / 抛了: 改稿按 key
        monkeypatch.setattr(store, "resolve_version_layers", broken)
        assert core._draft_layers(None, PROJ, drafts, [0, 1, 3], replaced={3: "old-1"},
                                  consumed={0: "P", 1: None}) == {0: "P", 3: "T"}, "新稿照销的那一行, 不跟着按 key"
    monkeypatch.setattr(store, "ledger_layers", lambda *a: None)                # 按 key 那条也读不到: 改稿走方向闸
    assert core._draft_layers(None, PROJ, drafts, [0, 1, 3], replaced={3: "old-1"},
                              consumed={0: "P", 1: None}) == {0: "P"}

    asked.clear()
    keyed.clear()
    monkeypatch.setattr(store, "resolve_version_layers", lambda c, p, vids: asked.append(vids) or ({}, set()))
    monkeypatch.setattr(store, "ledger_layers", lambda c, p, keys: keyed.append(keys) or {"k": "T"})
    assert core._draft_layers(None, PROJ, drafts, [0, 1], consumed={0: "P", 1: None}) == {0: "P"}
    assert asked == [] and keyed == [], "这一批全是销了牌的新稿: 一次台账都不读"


def test_consume_angle_hands_back_the_layer_of_the_row_it_consumed():
    """consume_angle 销成了就把销的那一行(id + 卡上标的贴型)放进 ``row``; 没标贴型是 None; 没销成不动它。"""
    c, _keys = _client("P")
    k, p_row = _two_open_rows(c)
    got: dict = {}
    assert store.consume_angle(c, PROJ, k, "v-1", user_id=ME, row=got) is True
    assert got == {"id": p_row, "layer": "P"}, "销的是最早那一行 P(不是按 key 找到的 T)"
    again: dict = {}
    assert store.consume_angle(c, PROJ, k, "v-2", user_id=ME, row=again) is True
    assert again == {"id": "l0-again", "layer": "T"}
    missed = {"keep": 1}
    assert store.consume_angle(c, PROJ, k, "v-3", user_id=ME, row=missed) is False
    assert missed == {"keep": 1}, "没销成: 不动"
    c2, keys2 = _client(None)
    plain: dict = {}
    assert store.consume_angle(c2, PROJ, keys2[0], "v-4", user_id=ME, row=plain) is True
    assert plain == {"id": "l0", "layer": None}, "没标贴型的牌: layer 是 None"
    assert store.consume_angle(c2, PROJ, keys2[0], "v-5", user_id=ME) is False, "不给 row 照旧"


# ══════════════════════════════════════════════════════════════════════
# K · 销了牌的新稿, 贴型是销账那一步一并拿回来的: 按版本那条读失败(改稿那条线出错之类)也不退回按 key 找(review on aw#141)
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("fail", ["none", "raise"])
def test_a_consumed_new_draft_keeps_its_rows_layer_when_the_version_lookup_fails(monkeypatch, fail):
    """Codex 那个场景(同一个 key 一行 P 早、一行 T 晚, 都没销), 只是存档时按版本查贴型那一步读不到(回 None / 抛)。销的是
    P 那一行, 存档照产品贴查; 不按 key 拿到 T —— 之后对同一版调 check_rules 也是产品贴, 两边同一个方向。"""
    def broken(*a, **k):
        if fail == "raise":
            raise RuntimeError("statement timeout")
        return None
    c, _keys = _client("P")
    k, p_row = _two_open_rows(c)
    monkeypatch.setattr(store, "resolve_version_layers", broken)
    drafts = distinct_drafts(1, seed=14)
    drafts[0]["angle_key"] = k
    out = core.commit_drafts(c, PROJ, drafts, user_id=ME)
    assert out["written"] == 1 and out["consumed_angles"] == 1
    vid = out["version_ids"][0]
    assert {r["id"]: r for r in c.rows["angle_ledger"]}[p_row]["consumed_version_id"] == vid
    assert _by_draft(out) == {0: ["m-1", "m-3", "m-4"]}, "销的那一行是 P: 产品向 + 通用(不是按 key 找到的 T)"
    monkeypatch.undo()
    assert store.version_layers(c, PROJ, [vid]) == {vid: "P"}, "check_rules 那边按销的那一行找, 也是 P"


def test_a_failing_revision_lineage_does_not_move_the_consumed_new_drafts_in_the_same_batch(monkeypatch):
    """同一批里有一篇改稿、一篇销了牌的新稿; 改稿旧版那条线读失败(resolve_version_layers 整个回 None)。改稿照 d2ae243
    退回按它带的 key 找; 新稿的贴型是销账时拿回来的那一行(P), 不跟着退回按 key 找(T)。"""
    from tests.test_delivery_revision import _embed
    c, keys = _client("P", "J")
    k, p_row = _two_open_rows(c)
    drafts = distinct_drafts(2, seed=15)
    first = core.commit_drafts(c, PROJ, [{**drafts[0], "angle_key": keys[1]}], user_id=ME)
    assert first["consumed_angles"] == 1
    v1 = first["version_ids"][0]

    def boom(*a, **kw):
        raise RuntimeError("statement timeout")
    monkeypatch.setattr(store, "_consumed_layers", boom)       # 旧版那条线一读就失败: resolve_version_layers 回 None
    _embed(c)
    revised = {**drafts[0], "body": drafts[0]["body"] + "后来补了一句。", "angle_key": keys[1], "replaces_version_id": v1}
    out = core.commit_drafts(c, PROJ, [revised, {**drafts[1], "angle_key": k}], user_id=ME)
    assert out["written"] == 2 and out["replaced"] and out["consumed_angles"] == 1
    v_new = out["version_ids"][1]
    assert {r["id"]: r for r in c.rows["angle_ledger"]}[p_row]["consumed_version_id"] == v_new
    assert _by_draft(out) == {0: ["m-4"],                      # 改稿: 按它带的 key 找(J: 产品向的不管, 只剩通用的)
                              1: ["m-1", "m-3", "m-4"]}        # 新稿: 销的那一行 P(不是按 key 找到的 T 的 m-2 / m-4)
    monkeypatch.undo()
    assert store.version_layers(c, PROJ, [v_new]) == {v_new: "P"}


# ── 记规则: 原文一样的认成同一条, 有一头是精品向时不悄悄改方向 ──────────────────

@pytest.mark.parametrize("old,new", [("产品向", "精品向"), (None, "精品向"), ("精品向", "产品向")])
def test_recording_the_same_words_does_not_move_a_rule_in_or_out_of_premium(old, new):
    c = desk_client(memories=[_rule(1, content="结尾不收口", severity="soft", applicability=old, layer="personal")])
    before = [dict(r) for r in c.rows["memories"]]
    with pytest.raises(core.RuleInputError) as e:
        core.record_rule(c, PROJ, "结尾不收口", user_id=ME, applicability=new)
    assert "m-1" in str(e.value) and f"「{old or '通用'}」" in str(e.value) and "set_direction" in str(e.value)
    assert c.rows["memories"] == before, "一个字没写"


def test_a_premium_copy_with_its_own_words_leaves_the_product_rule_alone():
    c = desk_client(memories=[_rule(1, content="结尾不收口", severity="soft", applicability="产品向", layer="personal")])
    core.record_rule(c, PROJ, "精品贴：结尾不收口", user_id=ME, applicability="精品向")
    core.record_rule(c, PROJ, "精品贴：结尾不收口", user_id=ME, applicability="精品向")      # 同一条再记一次照旧合并
    assert [(r["content"], r["applicability"]) for r in c.rows["memories"]] == [
        ("结尾不收口", "产品向"), ("精品贴：结尾不收口", "精品向")]


def test_a_premium_rule_can_be_upgraded_without_naming_its_direction():
    """没说方向的更新照记, 方向留着(升成硬约束、换 check 都是原文再记一次)。"""
    c = desk_client(memories=[_rule(1, content="结尾不收口", severity="soft", applicability="精品向", layer="personal")])
    core.record_rule(c, PROJ, "结尾不收口", user_id=ME, severity="hard",
                     check={"kind": "forbidden_word", "words": ["示例词"]})
    (row,) = c.rows["memories"]
    assert (row["severity"], row["applicability"], row["rule_kind"]) == ("hard", "精品向", "forbidden_word")


def test_the_same_words_still_move_between_product_and_traffic():
    """另外两个方向之间照旧: 这次只加精品向那一道。"""
    c = desk_client(memories=[_rule(1, content="结尾不收口", severity="soft", applicability="产品向", layer="personal")])
    core.record_rule(c, PROJ, "结尾不收口", user_id=ME, applicability="流量向")
    assert [r["applicability"] for r in c.rows["memories"]] == ["流量向"]
