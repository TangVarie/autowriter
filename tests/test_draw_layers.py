"""贴型(content layers): 写手说了「写 N 篇 X 贴」才给卡标贴型; 带方向的规则跟着每篇卡的贴型走; 参考帖按贴型优先。

数据全是合成的(项目、台账、Profile、参考帖的 ref)。钉的是:
  · 金标: 没点名贴型时 v2 一批和 c5ca36c 一字不差(候选表、台账 _draw、重发的行、牌、卡面; rng 消耗次序也一样);
  · layer 参数: 字符串 = 全部, dict = 各几篇、其余不标; 别名; 写错了报 layer_invalid、什么都不写; pin 里的「方向」归进
    layer、不当维度; layer 不进 angle_key / 去重;
  · 台账 _draw.ly(P/T/Q/J), 重发带原来那张的 ly, ledger_dims_for 带出来; _draw ≤ 300 字;
  · 卡面那一行(四种贴型各一句, 没贴型不加行);
  · 参考帖: 产品贴优先产品出场的外部帖、流量贴 / 提问贴优先没出场的, 精品贴优先产品在正文里但不是主角的(2026-12-31 单开
    一条通道), 起量帖优先同一族(TV 有 content_layer 时), 精品贴不拿产品贴当同一族;
    只是优先、不筛, 记的 p 和真实概率一致。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from deskcore import core
from tests import draw_v2_golden as G

GOLDEN_V2 = json.loads((Path(__file__).parent / "golden" / "draw_v2_c5ca36c.json").read_text(encoding="utf-8"))


# ══════════════════════════════════════════════════════════════════════
# 金标: 没点名贴型的 v2 和 c5ca36c 一字不差
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("entry", GOLDEN_V2["cases"],
                         ids=lambda e: f"{e['case']['kind']}-seed{e['case']['seed']}-n{e['case']['n']}")
def test_v2_without_a_layer_reproduces_the_c5ca36c_draw(entry, monkeypatch):
    monkeypatch.delenv(core.DRAW_POLICY_ENV, raising=False)
    assert G.capture(entry["case"], monkeypatch) == entry["expect"]


def test_the_v2_golden_can_fail(monkeypatch):
    """反证: 换一个 seed, 候选表和牌都不一样 —— 上面那条不是怎么发都绿。"""
    monkeypatch.delenv(core.DRAW_POLICY_ENV, raising=False)
    entry = GOLDEN_V2["cases"][2]
    got = G.capture(dict(entry["case"], seed=entry["case"]["seed"] + 100), monkeypatch)
    assert got["keys_sha256"] != entry["expect"]["keys_sha256"]
    assert got["angles"] != entry["expect"]["angles"]


# ══════════════════════════════════════════════════════════════════════
# A · layer 参数
# ══════════════════════════════════════════════════════════════════════

import copy                                                    # noqa: E402
import random                                                  # noqa: E402

from deskcore import drawpolicy as dp, priors, store, tools, vocab   # noqa: E402
from deskcore.fingerprint import angle_key                      # noqa: E402
from tests.fakes import FakeClient                              # noqa: E402

PID, ME = G.PID, G.ME
LINES = {code: "  · " + vocab.LAYER_LINE[code] for code in vocab.LAYERS}


def _run(monkeypatch, *, kind="run", seed=3, n=6, ledger=(), prof=None, **kw):
    """按 G 的合成 Profile 发一批(时间钉在 G.FIXED, 臂钉成 patterns), 回 (回包, 假 RPC 那个世界)。"""
    prof = prof if prof is not None else G.profile(kind)
    monkeypatch.delenv(core.DRAW_POLICY_ENV, raising=False)
    monkeypatch.setattr(priors, "get_profile", lambda *a, **k: copy.deepcopy(prof))
    monkeypatch.setattr(core, "flywheel_arm", lambda *a, **k: "patterns")
    monkeypatch.setattr(dp, "_utcnow", lambda: G.FIXED)
    w = G._World(list(ledger))
    return core.draw_angles(w.client, PID, n, user_id=ME, seed=seed, **kw), w


def _ledger_ly(w) -> list:
    return [r["dims"].get("_draw", {}).get("ly") for r in w.client.rows["angle_ledger"]]


def test_a_single_layer_marks_every_card_and_its_ledger_row(monkeypatch):
    out, w = _run(monkeypatch, layer="产品贴")
    assert out["delivered"] == 6
    assert [a["layer"] for a in out["angles"]] == ["产品贴"] * 6
    assert _ledger_ly(w) == ["P"] * 6
    assert out["prompt_block"].count(LINES["P"]) == 6
    assert all(set(a["dims"]) == set(dp.DIMS4) for a in out["angles"]), "ly 不进回给模型的 dims"
    assert '"_draw"' not in json.dumps(out, ensure_ascii=False) and '"ly"' not in json.dumps(out)


@pytest.mark.parametrize("said,code", [("产品向", "P"), ("直出贴", "P"), ("直给", "P"), ("好物分享-产品贴", "P"),
                                       ("流量向", "T"), ("流量贴", "T"), ("提问", "Q"), ("提问贴", "Q"),
                                       ("精品", "J"), ("精品贴", "J"), ("p", "P"), (" T ", "T")])
def test_layer_aliases(said, code):
    assert dp.normalize_layer(said, 5) == (code, None)


def test_counts_mark_that_many_and_leave_the_rest_unmarked(monkeypatch):
    out, w = _run(monkeypatch, n=7, layer={"产品贴": 3, "流量向": 2})
    got = [a.get("layer") for a in out["angles"]]
    assert sorted(x for x in got if x) == ["产品贴"] * 3 + ["流量贴"] * 2 and got.count(None) == 2
    assert sorted((x or "-") for x in _ledger_ly(w)) == ["-", "-", "P", "P", "P", "T", "T"]
    block = out["prompt_block"]
    assert block.count(LINES["P"]) == 3 and block.count(LINES["T"]) == 2 and LINES["Q"] not in block


@pytest.mark.parametrize("bad,why", [("软广贴", "不是可以标的贴型"), ({"产品贴": 4, "流量贴": 3}, "比这次要的 6 篇多"),
                                     ({"测评贴": 1}, "不是可以标的贴型"), ({"产品贴": -1}, "0 或正整数"),
                                     ({"产品贴": 1.5}, "0 或正整数"), (["产品贴"], "layer 要写成")])
def test_a_bad_layer_is_an_error_and_writes_nothing(monkeypatch, bad, why):
    out, w = _run(monkeypatch, layer=bad)
    assert out["error"] == "layer_invalid" and why in out["message"]
    assert out["allowed"] == ["产品贴", "流量贴", "提问贴", "精品贴"]
    assert out["angles"] == [] and out["delivered"] == 0 and out["prompt_block"] == ""
    assert w.seen == [] and w.client.rows["angle_ledger"] == [], "什么都不写"


@pytest.mark.parametrize("key", ["方向", "layer", "direction", "贴型"])
def test_direction_in_pin_becomes_the_layer_not_a_dimension(monkeypatch, key):
    out, w = _run(monkeypatch, pin={key: "流量向", "标题句式": "疑问句"})
    assert [a["layer"] for a in out["angles"]] == ["流量贴"] * 6
    assert all(a["dims"]["title_structure"] == "疑问句" for a in out["angles"])
    for r in w.client.rows["angle_ledger"]:
        assert r["dims"]["_draw"]["pin"] == ["title_structure"] and r["dims"]["_draw"]["ly"] == "T"
    only, _w = _run(monkeypatch, pin={key: "提问贴"})
    assert [a["layer"] for a in only["angles"]] == ["提问贴"] * 6
    assert all("pin" not in r["dims"]["_draw"] for r in _w.client.rows["angle_ledger"]), "只写了方向 = 没有 pin"


def test_pin_direction_and_layer_must_agree(monkeypatch):
    assert _run(monkeypatch, pin={"方向": "流量贴"}, layer="流量向")[0]["delivered"] == 6
    out, w = _run(monkeypatch, pin={"方向": "流量贴"}, layer="产品贴")
    assert out["error"] == "layer_invalid" and "不一样" in out["message"] and not w.client.rows["angle_ledger"]


def test_layer_never_enters_the_key_or_the_dedup(monkeypatch):
    """只有 w / x 槽的 Profile(没有参考帖可挑): 同一个 seed 标不标贴型, 交给 RPC 的候选 key 一个不差, dims 只多 _draw.ly。"""
    prof = G.profile("run")
    prof.pop("ext")
    prof["hits"] = []
    plain, w0 = _run(monkeypatch, prof=prof, n=8, seed=11)
    marked, w1 = _run(monkeypatch, prof=prof, n=8, seed=11, layer={"精品贴": 5})
    assert [c["angle_key"] for c in w1.seen[0]] == [c["angle_key"] for c in w0.seen[0]]
    for a, b in zip(w0.seen[0], w1.seen[0]):
        assert {**b["dims"]["_draw"]} == {**a["dims"]["_draw"], **({"ly": "J"} if "ly" in b["dims"]["_draw"] else {})}
        assert angle_key(b["dims"]) == b["angle_key"]
    assert [a["angle_key"] for a in marked["angles"]] == [a["angle_key"] for a in plain["angles"]]
    assert sum(1 for c in w1.seen[0][:8] if c["dims"]["_draw"].get("ly") == "J") == 5
    # 备牌跟着它那个槽位(每个槽位至多 alternates 张); 尾巴不知道顶的是哪个槽位, 混着的(5 篇精品 + 3 篇不标)不带
    marked_backups = [c for c in w1.seen[0][8:] if "ly" in c["dims"]["_draw"]]
    assert 0 < len(marked_backups) <= 5 * dp.PARAMS["alternates"]


def test_the_kill_switch_marks_layers_without_touching_the_v1_draw(monkeypatch):
    from tests.test_draw_angles_v2 import GOLDEN as V1_GOLDEN
    case = V1_GOLDEN["cases"][3]
    monkeypatch.setenv(core.DRAW_POLICY_ENV, "v1")
    monkeypatch.setattr(core, "flywheel_arm", lambda *a, **k: "patterns")
    w = G._World()
    out = core.draw_angles(w.client, PID, case["n"], user_id=ME, seed=case["seed"], layer="精品贴")
    keys = [c["angle_key"] for c in w.seen[0]]
    import hashlib
    assert hashlib.sha256("\n".join(keys).encode()).hexdigest() == case["candidates_sha256"]
    assert [a["angle_key"] for a in out["angles"]] == [x[0] for x in case["angles"]]
    assert all(a["layer"] == "精品贴" for a in out["angles"]) and all(c["dims"]["_draw"]["ly"] == "J" for c in w.seen[0])


def test_repeat_carries_the_original_cards_layer(monkeypatch):
    rows = G.ledger_rows()
    rows[1]["dims"]["_draw"]["ly"] = "T"                            # 消耗过的那张原来是流量贴
    out, w = _run(monkeypatch, n=4, ledger=rows, repeat_of=[rows[1]["angle_key"]])
    rep = [r for r in w.client.rows["angle_ledger"] if r["dims"]["_draw"].get("src") == "rep"]
    assert len(rep) == 1 and rep[0]["dims"]["_draw"]["ly"] == "T" and rep[0]["dims"]["_draw"]["of"] == rows[1]["angle_key"]
    assert out["angles"][0]["layer"] == "流量贴" and [a.get("layer") for a in out["angles"][1:]] == [None] * 3
    # 「这批都是产品贴」: 写手现在说的比原来那张卡上的新
    out2, w2 = _run(monkeypatch, n=4, ledger=rows, repeat_of=[rows[1]["angle_key"]], layer="产品贴")
    assert [a["layer"] for a in out2["angles"]] == ["产品贴"] * 4
    # 各几篇: 重发的那张先抵账(要 2 篇流量贴, 重发的是流量贴, 新抽的里只再标 1 篇)
    out3, _w3 = _run(monkeypatch, n=4, ledger=rows, repeat_of=[rows[1]["angle_key"]], layer={"流量贴": 2})
    assert [a.get("layer") for a in out3["angles"]].count("流量贴") == 2


def test_slot_layers_is_positional_and_never_uses_randomness():
    assert dp.slot_layers(None, 3) == [None] * 3
    assert dp.slot_layers("Q", 2) == ["Q", "Q"]
    assert dp.slot_layers({"P": 2, "T": 1}, 5) == ["P", "P", "T", None, None]
    assert dp.slot_layers({"P": 2, "T": 1}, 2, rep_layers=["P"]) == ["P", "T"]
    assert dp.slot_layers({"T": 4}, 2) == ["T", "T"]
    assert dp.common_layer(["P", "P"]) == "P" and dp.common_layer(["P", None]) is None and dp.common_layer([]) is None
    assert dp.split_pin_layer({"标题句式": "疑问句"})[1] is None
    pin = {"标题句式": "疑问句"}
    assert dp.split_pin_layer(pin)[0] is pin, "没有方向那一项时 pin 原样回"


def test_the_tool_passes_layer_through_and_tells_the_model_when_to_use_it(monkeypatch):
    seen = {}
    monkeypatch.setattr(core, "sb", lambda: None)
    monkeypatch.setattr(core, "draw_angles", lambda client, pid, n, **kw: seen.update(kw) or
                        {"error": "layer_invalid", "message": "x", "angles": [], "requested": n, "delivered": 0})
    tools.draw_angles(PID, 5, layer={"产品贴": 3, "流量贴": 2}, _user_id=ME)
    assert seen["layer"] == {"产品贴": 3, "流量贴": 2}
    doc = tools.draw_angles.__doc__
    for must in ("layer", "这批都是产品贴", "写 5 篇流量贴", '{"产品贴": 3, "流量贴": 2}', "不要为它去问用户", "layer_invalid"):
        assert must in doc, must


# ══════════════════════════════════════════════════════════════════════
# B · 台账: _draw.ly、300 字的预算、ledger_dims_for
# ══════════════════════════════════════════════════════════════════════

def _worst(kind: str) -> dict:
    """_draw 在两种最长的牌上, 每个可选键都取最长的值(build_candidates 写得出来的组合: 点名的牌没有参考帖, 带参考帖的
    牌没有 pin; ps 是 uniform 时整批退回 v1, 不会出现在 v2 的牌上)。"""
    pv = [0.123, 0.123, 0.123, 0.123]
    base = {"v": 2, "pol": "v2", "b": "f" * 12, "pn": 30, "i": 30, "sp": 0.25, "p": 1.23e-05, "pu": 1.23e-05,
            "pv": pv, "st": "warm", "ps": "stale", "dd": "rpc_only", "pp": "stale", "fa": "patterns"}
    if kind == "pin":
        return {**base, "pk": {"pin": 30}, "src": "pin", "sp": 1.0, "pin": list(dp.DIMS4), "l1": "relaxed"}
    return {**base, "pk": {"w": 18, "x": 6, "e": 4, "h": 3}, "src": "e", "g": 1, "ref": "note:" + "f" * 24, "reuse": 1}


def test_the_draw_block_budget_with_layers():
    """§5.1 的 300 字预算: 预算那条用例(test_drawpolicy 的 warm + 外部池 + 起量帖, n = 1 / 5 / 30)标了贴型照样在 300 字以内。
    最坏情形(每个可选键都取最长, 见 _worst)本来就超过 300(点名四个维度的牌 359、带参考帖的牌 333 字), 贴型只多 11 个字
    (``, "ly": "P"``); 没点名贴型的牌一个字不多(金标钉着)。"""
    from tests.test_drawpolicy import ARCS, concentrated as conc, ext_block, hit_entry as hit
    prof = conc(stage="warm", ext=ext_block(6), hits=[hit(i, arc=ARCS[i]) for i in range(4)])
    for n in (1, 5, 30):
        for spec in ("精品贴", {"产品贴": n}):
            rng = random.Random(3)
            plan = dp.slot_plan(n, prof, rng)
            for s_, ly in zip(plan["slots"], dp.slot_layers(dp.normalize_layer(spec, n)[0], n)):
                s_["ly"] = ly
            cands, _m = dp.build_candidates(prof, dp.ledger_state([], G.FIXED), plan, rng, extra={"fa": "explore"})
            assert cands[0]["dims"]["_draw"]["ly"] in ("J", "P")
            assert max(len(json.dumps(c["dims"]["_draw"], ensure_ascii=False)) for c in cands) <= 300
    for kind, before in (("pin", 359), ("ref", 333)):
        d = _worst(kind)
        assert len(json.dumps(d, ensure_ascii=False)) == before
        assert len(json.dumps({**d, "ly": "P"}, ensure_ascii=False)) == before + 11


def test_ledger_dims_for_carries_the_layer_under_the_draw_key_only():
    four = {"emotional_lever": "焦虑撬动", "human_truth_archetype": "健康焦虑", "content_format": "提问求助",
            "title_structure": "疑问句"}
    k = angle_key(four)
    rows = [{"id": "a", "project_id": PID, "angle_key": k, "dims": {**four, "_draw": {"src": "w", "ly": "Q"}},
             "drawn_at": G._ago(2)}]
    got = store.ledger_dims_for(FakeClient(rows={"angle_ledger": rows}), PID, k)
    assert got == {**four, "_draw": {"ly": "Q"}} and store.public_dims(got) == four
    rows[0]["dims"]["_draw"]["ly"] = "X"                             # 认不出的代号不带
    assert store.ledger_dims_for(FakeClient(rows={"angle_ledger": rows}), PID, k) == four


def test_ledger_layers_takes_the_latest_row_per_key_and_fails_soft(caplog):
    four = {"emotional_lever": "焦虑撬动", "human_truth_archetype": "健康焦虑", "content_format": "提问求助",
            "title_structure": "疑问句"}
    k1, k2 = angle_key(four), angle_key({**four, "title_structure": "数字清单"})
    rows = [{"id": "1", "project_id": PID, "angle_key": k1, "dims": {**four, "_draw": {"ly": "T"}}, "drawn_at": G._ago(9)},
            {"id": "2", "project_id": PID, "angle_key": k1, "dims": {**four, "_draw": {"ly": "P"}}, "drawn_at": G._ago(1)},
            {"id": "3", "project_id": PID, "angle_key": k2, "dims": dict(four), "drawn_at": G._ago(1)},
            {"id": "4", "project_id": "other", "angle_key": k2, "dims": {**four, "_draw": {"ly": "J"}},
             "drawn_at": G._ago(1)}]
    assert store.ledger_layers(FakeClient(rows={"angle_ledger": rows}), PID, [k1, k2, "编的 key"]) == {k1: "P"}

    class Boom(FakeClient):
        def _execute(self, q):
            raise RuntimeError("statement timeout")
    assert store.ledger_layers(Boom(), PID, [k1]) is None


# ══════════════════════════════════════════════════════════════════════
# C · 卡面那一行
# ══════════════════════════════════════════════════════════════════════

def _card(**over):
    from tests.test_angle_render import _card as base
    return base(**over)


@pytest.mark.parametrize("name,code", [("产品贴", "P"), ("流量贴", "T"), ("提问贴", "Q"), ("精品贴", "J")])
def test_each_layer_adds_exactly_its_line_under_the_slot_line(name, code):
    plain = core.render_angles_block([_card()])
    marked = core.render_angles_block([_card(layer=name)])
    lines = marked.splitlines()
    slot_at = next(i for i, ln in enumerate(lines) if ln.startswith("第1篇 [angle_key="))
    assert lines[slot_at + 1] == LINES[code]
    rest = lines[:slot_at + 1] + lines[slot_at + 2:]
    assert "\n".join(rest) == plain, "除了那一行一个字不变(提问求助的大白话四种贴型都一样)"
    assert vocab.LAYER_LINE[code].startswith(f"这篇是{name}：")


def test_exact_layer_texts():
    assert vocab.LAYER_LINE == {
        "P": "这篇是产品贴：先打一个痛点，再让本项目的产品在正文里出场、当成解决办法；一篇只讲一个点。",
        "T": "这篇是流量贴：冲着切口写，产品别硬插，可以融进场景；品牌名按本项目规则（多放评论区）。",
        "Q": "这篇是提问贴：用读者做决定时真会问的问题开头；品牌名按本项目规则（多放评论区的回答里）。",
        "J": "这篇是精品贴：产品融进切口，讲自己的感受，不写『分享好物、推荐』，文字像普通人写的。写完对一遍：去掉产品那句，帖子还成立；"
             "有一件具体的事；没有成串的卖点。对不上的就是产品贴，改一改。",
    }


@pytest.mark.parametrize("fmt", ["场景植入", "直给推荐"])
def test_traffic_cards_get_a_format_gloss_that_does_not_push_the_product(fmt):
    dims = {**_card()["dims"], "content_format": fmt}
    for name, want in (("流量贴", vocab.PLAIN_FORMAT_TRAFFIC[fmt]), ("提问贴", vocab.PLAIN_FORMAT_TRAFFIC[fmt]),
                       ("产品贴", vocab.PLAIN_FORMAT[fmt]), (None, vocab.PLAIN_FORMAT[fmt]),
                       ("精品贴", vocab.PLAIN_FORMAT_PREMIUM.get(fmt, vocab.PLAIN_FORMAT[fmt]))):
        card = _card(dims=dims, **({"layer": name} if name else {}))
        assert f"  · 内容形式：{fmt}——{want}" in core.render_angles_block([card]), name
    assert "硬插" in vocab.PLAIN_FORMAT_TRAFFIC[fmt] and fmt not in vocab.PLAIN_FORMAT_TRAFFIC[fmt]
    assert set(vocab.PLAIN_FORMAT_TRAFFIC) <= set(vocab.CONTENT_FORMATS)
    assert set(vocab.PLAIN_FORMAT_PREMIUM) == {"直给推荐"}, "精品贴的卡写着「不写推荐」, 这一句不能再叫人「直接说推荐什么」"
    assert "推荐什么" not in vocab.PLAIN_FORMAT_PREMIUM["直给推荐"]


def test_no_layer_no_line_and_the_render_still_has_no_source_parameter():
    import inspect
    block = core.render_angles_block([_card(), _card(slot=2, angle_key="1" * 20)])
    assert "这篇是" not in block
    assert list(inspect.signature(core.render_angles_block).parameters) == ["angles", "status"]


# ══════════════════════════════════════════════════════════════════════
# E · 参考帖按贴型优先(只优先, 不筛; 记的 p 和真实概率一致)
# ══════════════════════════════════════════════════════════════════════

from tests.test_drawpolicy import NO_TAIL, T, cell, concentrated, empty_state, ext_entry, hit_entry  # noqa: E402


def _ext_pool_with_roles():
    pool = []
    for i in range(30):
        e = dict(ext_entry(i, title="数字清单" if i % 2 else "场景直述"), w=1.0 + (i % 7) / 3)
        e["prod"] = 1 if i % 3 == 0 else 0
        pool.append(e)
    return pool


def _one_slot(src, f, ly=None):
    s_ = {"i": 1, "src": src, "f": f, "sp": 0.2, "g": 0}
    if ly:
        s_["ly"] = ly
    return {"n": 1, "stage": "run", "shares": {src: 0.2}, "counts": {src: 1}, "formats": {f: 1}, "pin": None, "slots": [s_]}


@pytest.mark.parametrize("ly,want_prod", [("P", 1), ("T", 0), ("Q", 0)])
def test_external_slot_prefers_the_matching_product_role_and_logs_the_right_p(ly, want_prod):
    pool = _ext_pool_with_roles()
    prof = concentrated(ext={"category": "运动补给", "state": "ok", "ok": True, "eligible": len(pool), "pool": pool})
    st = empty_state()
    pref = [e for e in pool if e["prod"] == want_prod]
    tot = sum(e["w"] for e in pref)
    cond = {t: dp.slot_distribution(prof, st, {"f": "提问求助", "src": "e", "t_only": t}) for t in ("数字清单", "场景直述")}
    by_ref = {e["ref"]: e for e in pool}
    for seed in range(10):
        cands, _meta = dp.build_candidates(prof, st, _one_slot("e", "提问求助", ly), random.Random(seed), params=NO_TAIL)
        d = cands[0]["dims"]["_draw"]
        assert d["src"] == "e" and d["ly"] == ly and by_ref[d["ref"]]["prod"] == want_prod
        c = dp.cell_of(cands[0]["dims"])
        want = sum(e["w"] / tot * cond[e[T]].get(c, (0.0, 0.0))[0] for e in pref)
        assert d["p"] == pytest.approx(float(f"{want:.3g}"), rel=1e-6)


def test_a_premium_card_prefers_posts_where_the_product_is_in_but_not_the_lead():
    """精品贴(2026-12-31): 优先 blend=1 的(解决方案 / 顺带一提), 不再跟着产品贴挑「主角」的; 一篇都没有时照样发, 不分档。"""
    pool = [{**e, **({"blend": 1} if i % 5 == 0 else {})} for i, e in enumerate(_ext_pool_with_roles())]
    ext = {"category": "运动补给", "state": "ok", "ok": True, "eligible": len(pool), "pool": pool}
    by_ref = {e["ref"]: e for e in pool}
    for seed in range(10):
        cands, _m = dp.build_candidates(concentrated(ext=ext), empty_state(), _one_slot("e", "提问求助", "J"),
                                        random.Random(seed), params=NO_TAIL)
        assert by_ref[cands[0]["dims"]["_draw"]["ref"]].get("blend") == 1
    plain = concentrated(ext=dict(ext, pool=_ext_pool_with_roles()))
    cands, _m = dp.build_candidates(plain, empty_state(), _one_slot("e", "提问求助", "J"), random.Random(2), params=NO_TAIL)
    assert cands[0]["dims"]["_draw"]["src"] == "e"


def test_external_preference_falls_back_when_no_reference_matches():
    pool = [dict(e, prod=0) for e in _ext_pool_with_roles()]
    prof = concentrated(ext={"category": "运动补给", "state": "ok", "ok": True, "eligible": len(pool), "pool": pool})
    cands, _m = dp.build_candidates(prof, empty_state(), _one_slot("e", "提问求助", "P"), random.Random(2), params=NO_TAIL)
    assert cands[0]["dims"]["_draw"]["src"] == "e", "没有产品出场的参考帖也照样用, 只是优先、不筛"
    unknown = [{k: v for k, v in e.items() if k != "prod"} for e in pool]       # product_role 读不到: 不分档
    prof2 = concentrated(ext={"category": "运动补给", "state": "ok", "ok": True, "eligible": len(unknown), "pool": unknown})
    a, _ = dp.build_candidates(prof2, empty_state(), _one_slot("e", "提问求助", "T"), random.Random(5), params=NO_TAIL)
    b, _ = dp.build_candidates(prof2, empty_state(), _one_slot("e", "提问求助"), random.Random(5), params=NO_TAIL)
    assert [c["angle_key"] for c in a] == [c["angle_key"] for c in b]
    assert [{k: v for k, v in c["dims"]["_draw"].items() if k != "ly"} for c in a] == [c["dims"]["_draw"] for c in b]


def test_hit_slot_prefers_the_same_family_and_logs_the_right_p():
    """三篇起量帖是同一个格子(流量贴), 一篇是另一个格子(产品贴), 形式都和槽位一样: 产品贴的卡只用那一篇(p = 1),
    流量贴的卡只用那三篇(p = 1), 不标贴型的照原来 3/4、1/4。"""
    other = dict(hit_entry(9, lev="好奇驱动", arc="经济焦虑", ttl="场景直述"), ly="P")
    hits = [dict(hit_entry(i), ly="T") for i in range(3)] + [other]
    prof = concentrated(hits=hits)
    oc = ("好奇驱动", "经济焦虑", "提问求助", "场景直述")
    for ly, want in (("P", {oc: 1.0}), ("T", {cell(): 1.0}), ("Q", {cell(): 1.0}),
                     ("J", {cell(): 0.75, oc: 0.25}),       # 没有精品贴的起量帖: 不拿产品贴当同一族, 只按形式
                     (None, {cell(): 0.75, oc: 0.25})):
        got = {}
        for seed in range(30):
            cands, _m = dp.build_candidates(prof, empty_state(), _one_slot("h", "提问求助", ly), random.Random(seed),
                                            params=NO_TAIL)
            got[dp.cell_of(cands[0]["dims"])] = cands[0]["dims"]["_draw"]["p"]
        assert got == want, ly


def test_premium_and_product_hits_do_not_stand_in_for_each_other():
    """起量帖里有一篇精品贴、一篇产品贴, 形式一样: 精品贴的卡只用精品贴那篇, 产品贴的卡只用产品贴那篇。"""
    premium = dict(hit_entry(1), ly="J")
    product = dict(hit_entry(2, lev="好奇驱动", arc="经济焦虑", ttl="场景直述"), ly="P")
    for ly, want in (("J", premium), ("P", product)):
        for seed in range(10):
            cands, _m = dp.build_candidates(concentrated(hits=[premium, product]), empty_state(), _one_slot("h", "提问求助", ly),
                                            random.Random(seed), params=NO_TAIL)
            assert cands[0]["dims"]["_draw"]["ref"] == want["ref"], ly


def test_hit_preference_keeps_the_format_tier_first():
    """形式一样且同一族 → 形式一样 → 同一族: 同一族的只有别的形式时, 先用形式一样的那篇。"""
    same_fmt = dict(hit_entry(1), ly="T")
    fam_only = dict(hit_entry(2, fmt="场景植入", lev="好奇驱动", arc="经济焦虑", ttl="场景直述"), ly="P")
    prof = concentrated(hits=[same_fmt, fam_only])
    for seed in range(10):
        cands, _m = dp.build_candidates(prof, empty_state(), _one_slot("h", "提问求助", "P"), random.Random(seed),
                                        params=NO_TAIL)
        assert cands[0]["dims"]["_draw"]["ref"] == same_fmt["ref"]


def test_pick_reference_tiers():
    pool = [{"ref": f"r{i}", "w": 1.0, "k": i % 3} for i in range(9)]
    rng = random.Random(0)
    got = {dp.pick_reference(pool, rng, cooldown_days=1, prefer=(lambda e: e["k"] == 5, lambda e: e["k"] == 2))[0]["k"]
           for _ in range(20)}
    assert got == {2}
    assert dp._preferred(pool, None) is pool and dp._preferred(pool, (lambda e: False,)) is pool


# ══════════════════════════════════════════════════════════════════════
# E / F · 先验: 外部池的 product_role、起量帖的 content_layer、投流事件
# ══════════════════════════════════════════════════════════════════════

from tests.test_priors import NOW as PNOW, ext_row, note  # noqa: E402


def test_external_pool_carries_prod_only_when_jev_answered():
    rows = [ext_row(posted_days=5 + i, comments=200 + 37 * i) for i in range(14)]
    roles = ["主角", "解决方案", "未出现", "只暗示", "顺带一提", "看不出", None]
    answers = {r["note_id"]: ({"product_role": roles[i % 7]} if roles[i % 7] else {}) for i, r in enumerate(rows)}
    one_median = {**priors.PARAMS, "ext_family_min_n": 99}      # 两族都退回全品类的中位数: 这里只看 prod 这个字段
    out = priors.external_pool(rows, answers, category="运动补给", now=PNOW, registered=(), params=one_median)
    base = priors.external_pool(rows, {}, category="运动补给", now=PNOW, registered=())
    assert out["pool"] and [e["ref"] for e in out["pool"]] == [e["ref"] for e in base["pool"]], "只多一个字段, 池子不变"
    assert out["eligible"] == base["eligible"] and out["age_ok"] == base["age_ok"]
    for e in out["pool"]:
        role = answers[e["ref"][4:]].get("product_role")
        want = 1 if role in ("主角", "解决方案") else 0 if role in ("未出现", "只暗示", "顺带一提") else None
        assert e.get("prod") == want and (want is not None or "prod" not in e)
        assert ("blend" in e) == (role in ("解决方案", "顺带一提")) and e.get("blend", 1) == 1
    assert all("prod" not in e and "blend" not in e for e in base["pool"])
    assert "product_role" in priors.EXT_QIDS


def _family_rows(o_comments, p_comments):
    """抓取时帖龄 10 天(日均评论 = 评论数 / 10)。O 族一半答了「未出现」、一半没答 product_role; P 族一半主角一半解决方案。"""
    rows, answers = [], {}
    for i, c in enumerate(o_comments):
        r = ext_row(posted_days=11, comments=c)
        rows.append(r)
        answers[r["note_id"]] = {"product_role": "未出现"} if i % 2 else {"opening_type": "身份自述"}
    p_rows = []
    for i, c in enumerate(p_comments):
        r = ext_row(posted_days=11, comments=c)
        rows.append(r)
        p_rows.append(r)
        answers[r["note_id"]] = {"product_role": "解决方案" if i % 2 else "主角"}
    return rows, answers, p_rows


def _vel_of(out):
    return {e["ref"][4:]: e["velocity"] for e in out["pool"]}


def test_external_pool_keeps_a_product_post_above_its_family_median():
    """产品在正文里出场的帖(P 族)评论本来就少: 和同一族比, 低于全品类中位数也留得下(老板 11-03 定的)。"""
    rows, answers, p_rows = _family_rows(range(100, 200, 10), (20, 30, 40, 50, 60, 70))   # O 10–19/天, P 2–7/天
    out = priors.external_pool(rows, answers, category="运动补给", now=PNOW, registered=())
    assert out["age_ok"] == 16 and out["median_velocity"] == pytest.approx(11.5)
    assert out["family_median_velocity"] == {"P": pytest.approx(4.5), "O": pytest.approx(14.5)}
    kept = _vel_of(out)
    p6 = p_rows[4]["note_id"]                                       # 6/天: 低于全品类的 11.5, 高于 P 族的 4.5
    assert kept[p6] == pytest.approx(6.0)
    assert sorted(v for k, v in kept.items() if k in {r["note_id"] for r in p_rows}) == pytest.approx([5.0, 6.0, 7.0])
    assert sorted(v for k, v in kept.items() if k not in {r["note_id"] for r in p_rows}) == pytest.approx(
        [15.0, 16.0, 17.0, 18.0, 19.0]), "O 族(没答的也在里面)按自己的中位数 14.5 切"
    assert out["eligible"] == 8 == len(out["pool"])
    e = next(e for e in out["pool"] if e["ref"] == f"ext:{p6}")
    assert e["w"] == pytest.approx(6.0 ** 0.5) and e["prod"] == 1, "权重照样 √日均评论, 不打折"
    today = priors.external_pool(rows, {}, category="运动补给", now=PNOW, registered=())
    assert p6 not in _vel_of(today) and min(_vel_of(today).values()) >= 11.5, "原来一个中位数时 P 族一篇都留不下"


def test_external_pool_small_family_falls_back_to_the_category_median():
    rows, answers, p_rows = _family_rows(range(100, 200, 10), (30, 60, 125, 185))         # P 只有 4 篇: 3 / 6 / 12.5 / 18.5
    out = priors.external_pool(rows, answers, category="运动补给", now=PNOW, registered=())
    assert out["median_velocity"] == pytest.approx(13.5)
    assert out["family_median_velocity"] == {"P": pytest.approx(13.5), "O": pytest.approx(14.5)}
    kept = _vel_of(out)
    p_ids = {r["note_id"] for r in p_rows}
    assert sorted(v for k, v in kept.items() if k in p_ids) == pytest.approx([18.5]), "不满 5 篇: P 族按全品类的 13.5 切"
    loose = priors.external_pool(rows, answers, category="运动补给", now=PNOW, registered=(),
                                 params={**priors.PARAMS, "ext_family_min_n": 4})
    assert loose["family_median_velocity"]["P"] == pytest.approx(9.25)
    assert sorted(v for k, v in _vel_of(loose).items() if k in p_ids) == pytest.approx([12.5, 18.5]), "门槛在参数里"
    assert priors.PARAMS["ext_family_min_n"] == 5


@pytest.mark.parametrize("strip", ["no_answers", "no_role", "unusable_role"])
def test_external_pool_without_product_role_is_one_median_as_before(strip):
    rows, answers, _p = _family_rows(range(100, 200, 10), (20, 30, 40, 50, 60, 70))
    if strip == "no_answers":
        answers = {}
    elif strip == "no_role":
        answers = {k: {q: v for q, v in a.items() if q != "product_role"} for k, a in answers.items()}
    else:
        answers = {k: {**a, "product_role": "看不出"} for k, a in answers.items()}
    out = priors.external_pool(rows, answers, category="运动补给", now=PNOW, registered=())
    assert "family_median_velocity" not in out and all("prod" not in e for e in out["pool"])
    med = out["median_velocity"]
    assert med == pytest.approx(11.5)
    vel = {r["note_id"]: r["comments"] / 10.0 for r in rows}
    assert set(_vel_of(out)) == {k for k, v in vel.items() if v >= med}, "整个品类没答 product_role: 照原来一个中位数切"
    bare = priors.external_pool(rows, {}, category="运动补给", now=PNOW, registered=())
    assert set(out) == set(bare) and [(e["ref"], e["w"]) for e in out["pool"]] == [(e["ref"], e["w"]) for e in bare["pool"]]
    assert out["summary_eligible"] == out["eligible"], "没有族中位数时摘要那批帖就是池子"


def _mixed_family_rows(o_vels, p_vels):
    """O 族: 标题场景直述、发帖 11 天(抓取时 10 天)、开头三篇里两篇身份自述; P 族: 标题数字清单、发帖 21 天(抓取时 20 天)、
    开头具体事件。日均评论按给的数反推评论数。"""
    rows, answers = [], {}
    for i, v in enumerate(o_vels):
        r = ext_row(posted_days=11, comments=int(v * 10), title="今天练完腿")
        rows.append(r)
        answers[r["note_id"]] = {"product_role": "未出现", "opening_type": "观点断言" if i % 3 == 0 else "身份自述"}
    for v in p_vels:
        r = ext_row(posted_days=21, comments=int(v * 20), title="3个练腿方法")
        rows.append(r)
        answers[r["note_id"]] = {"product_role": "主角", "opening_type": "具体事件"}
    no_role = {k: {q: x for q, x in a.items() if q != "product_role"} for k, a in answers.items()}
    return rows, answers, no_role


_SUMMARY_KEYS = ("title_shares", "top_structures", "recent_14d", "summary_eligible", "median_velocity")


def test_family_cut_moves_pool_membership_only_not_the_summaries():
    """复审: 按族切只改哪些帖进池; title_shares(会掺进标题句式 π)、top_structures、recent_14d 照原来一个中位数切的算。"""
    rows, answers, no_role = _mixed_family_rows(range(10, 20), range(2, 8))     # O 10–19/天, P 2–7/天
    out = priors.external_pool(rows, answers, category="运动补给", now=PNOW, registered=())
    one = priors.external_pool(rows, no_role, category="运动补给", now=PNOW, registered=())
    assert "family_median_velocity" in out and "family_median_velocity" not in one
    assert [e["velocity"] for e in out["pool"]] == pytest.approx([19, 18, 17, 16, 15, 7, 6, 5])
    assert [e["velocity"] for e in one["pool"]] == pytest.approx([19, 18, 17, 16, 15, 14, 13, 12])
    assert {k: out[k] for k in _SUMMARY_KEYS} == {k: one[k] for k in _SUMMARY_KEYS}
    assert out["title_shares"] == {"场景直述": 1.0} and out["recent_14d"] == 8 and out["summary_eligible"] == 8
    assert out["top_structures"] == ["标题是场景直述", vocab.OPENING_PLAIN["身份自述"]]
    # 要是按新池子算, 三样都会变(P 族三篇: 数字清单、20 天前发的、开头具体事件) —— 这条用例确实分得开
    pool_ts = [e["title_structure"] for e in out["pool"]]
    assert pool_ts.count("数字清单") == 3 and sum(e["posted_days_ago"] <= 14 for e in out["pool"]) == 5
    assert [e["desc"].get("opening_type") for e in out["pool"]].count("具体事件") == 3


def _blend_profile(ext):
    proj = {"tv_ids": ["AAA_phase1"], "n_res": 80, "posts": 100,
            "wmix": {"content_format": {"提问求助": 100}, "title_structure": {"疑问句": 50, "感叹共鸣": 50}}}
    return priors.compose({"schema": 1, "projects": {}}, proj, ext, now=PNOW)["pi"]["title_structure"]


def test_family_cut_leaves_the_title_prior_of_unlayered_cards_alone():
    """标题配比掺外部(ext_title_blend)的那份和篇数门槛都照原来的切法: 有没有 product_role, 标题句式 π 一样。"""
    rows, answers, no_role = _mixed_family_rows(range(10, 50), range(2, 14))    # 52 篇, 摘要那批 26 篇 ≥ 15
    out = priors.external_pool(rows, answers, category="运动补给", now=PNOW, registered=())
    one = priors.external_pool(rows, no_role, category="运动补给", now=PNOW, registered=())
    assert out["summary_eligible"] == one["summary_eligible"] == 26 >= priors.PARAMS["ext_title_min"]
    assert [e["ref"] for e in out["pool"]] != [e["ref"] for e in one["pool"]]
    pi = _blend_profile(out)
    assert pi == _blend_profile(one) != _blend_profile(None), "外部的标题配比照样掺进来, 掺的是同一份"
    pool_counts = {}
    for e in out["pool"]:
        pool_counts[e["title_structure"]] = pool_counts.get(e["title_structure"], 0) + 1
    by_pool = dict(out, title_shares={k: v / len(out["pool"]) for k, v in pool_counts.items()})
    assert _blend_profile(by_pool) != pi, "按新池子算 title_shares 的话, 没标贴型的卡的标题句式 π 会跟着变"


def test_title_blend_gate_counts_the_summary_posts_not_the_family_pool():
    """P 族 15 篇(1–15/天)、O 族 13 篇(20–32/天): 全品类中位数 14.5 切出 14 篇(不到 ext_title_min 15, 不掺);
    按族切池子是 15 篇。门槛数 summary_eligible, 照样不掺; 老缓存没有这个键时才数 eligible。"""
    rows, answers, no_role = _mixed_family_rows(range(20, 33), range(1, 16))
    out = priors.external_pool(rows, answers, category="运动补给", now=PNOW, registered=())
    one = priors.external_pool(rows, no_role, category="运动补给", now=PNOW, registered=())
    assert out["median_velocity"] == pytest.approx(14.5)
    assert (out["summary_eligible"], out["eligible"]) == (14, 15) and (one["summary_eligible"], one["eligible"]) == (14, 14)
    assert _blend_profile(out) == _blend_profile(one) == _blend_profile(None)
    legacy = {k: v for k, v in out.items() if k != "summary_eligible"}
    assert _blend_profile(legacy) != _blend_profile(None), "没有 summary_eligible 的外部块照旧数 eligible"


def _hit_rows():
    rows = [note("AAA_phase2", age_days=3 + i % 15, comments=i, lever="好奇驱动") for i in range(30)]
    ans = {r["note_id"]: {"opening_type": "具体事件", "ending_asks_reader": "是"} for r in rows}
    return rows, ans


def test_hits_carry_the_tv_content_layer_when_it_is_readable():
    rows, ans = _hit_rows()
    plain = priors.project_aggregate(rows, ans, tv_ids=["AAA_phase2"], now=PNOW)
    assert len(plain["hits"]) == 3 and all("ly" not in h for h in plain["hits"])
    layers = {h["ref"][5:]: vocab.layer_code(v) for h, v in zip(plain["hits"], ("流量贴", "P", "精品"))}
    got = priors.project_aggregate(rows, ans, tv_ids=["AAA_phase2"], now=PNOW, layers=layers)
    assert [h["ref"] for h in got["hits"]] == [h["ref"] for h in plain["hits"]]
    assert [h["ly"] for h in got["hits"]] == ["T", "P", "J"]
    assert {k: v for k, v in got.items() if k != "hits"} == {k: v for k, v in plain.items() if k != "hits"}


def test_boosted_posts_are_not_clean_labels_or_hits():
    rows, ans = _hit_rows()
    plain = priors.project_aggregate(rows, ans, tv_ids=["AAA_phase2"], now=PNOW)
    top = plain["hits"][0]["ref"][5:]
    got = priors.project_aggregate(rows, ans, tv_ids=["AAA_phase2"], now=PNOW, boosted=frozenset({top}))
    assert top not in {h["ref"][5:] for h in got["hits"]}
    assert got["working"]["resolved"] == plain["working"]["resolved"] - 1
    row = next(r for r in rows if r["note_id"] == top)
    assert priors.is_clean(row) and not priors.is_clean(row, frozenset({top}))
    assert priors.label(row, has_cc=True, now=PNOW, boosted=frozenset({top})) is None
    g0 = priors.build_global(rows, {}, {}, now=PNOW)
    g1 = priors.build_global(rows, {}, {}, now=PNOW, boosted=frozenset({top}))
    assert g1["projects"]["AAA_phase2"]["label"]["n"] == g0["projects"]["AAA_phase2"]["label"]["n"] - 1
    assert g1["projects"]["AAA_phase2"]["mix"] == g0["projects"]["AAA_phase2"]["mix"], "配比照算(发了就是发了)"


def _tv_world(*, layers_column=True, boost_view=True):
    rows, _ans = _hit_rows()
    for r in rows:
        r["content_layer"] = "流量贴"
    missing = {} if layers_column else {"truth_vault.notes": {"content_layer"}}
    if not boost_view:
        missing["truth_vault.v_paid_boost_events"] = {"note_id"}
    c = FakeClient(rows={"truth_vault.notes": rows, "truth_vault.v_paid_boost_events": [
                             {"note_id": rows[29]["note_id"], "project_id": "AAA_phase2"}],
                         "truth_vault.projects": [{"project_id": "AAA_phase2", "category": "运动补给"}],
                         "tv_project_map": [{"tv_project_id": "AAA_phase2", "project_id": PID}],
                         "projects": [{"id": PID, "name": "示例项目", "brand": "示例品牌"}]},
                   missing_columns=missing)
    return c, rows


def test_fetch_project_reads_layers_and_boosts_separately_and_survives_their_absence(caplog):
    c, rows = _tv_world()
    got = priors.fetch_project(c, PID, now=PNOW)
    assert got["hits"] and all(h["ly"] == "T" for h in got["hits"])
    assert rows[29]["note_id"] not in {h["ref"][5:] for h in got["hits"]}, "投流事件里的那篇不当起量帖"
    outcome_cols = [q["cols"] for q in c.calls if q["table"] == "truth_vault.notes" and "raw_content" in (q["cols"] or "")]
    assert outcome_cols and all("content_layer" not in cols for cols in outcome_cols)
    assert "content_layer" not in store.TV_OUTCOME_COLS
    # 列还不在 / 视图读不到: 不分档、照原来的口径, 项目块照样建成(投流事件是进程缓存, 换一个冷的进程看)
    priors.reset_cache()
    c2, rows2 = _tv_world(layers_column=False, boost_view=False)
    with caplog.at_level("INFO"):
        got2 = priors.fetch_project(c2, PID, now=PNOW)
    assert got2["hits"] and all("ly" not in h for h in got2["hits"])
    assert rows2[29]["note_id"] in {h["ref"][5:] for h in got2["hits"]}
    assert "v_paid_boost_events unreadable" in caplog.text
    assert any("content_layer not there yet" in r.getMessage() and r.levelname == "INFO" for r in caplog.records), \
        "列还没加是预期之内的, 记 INFO 不记 WARN"


def test_fetch_global_drops_boosted_posts_and_warns_when_the_view_is_unreadable(caplog):
    c, rows = _tv_world()
    g = priors.fetch_global(c, now=PNOW)
    priors.reset_cache()                                     # 投流事件是进程缓存: 换一个冷的进程看读不到的那种
    c2, _ = _tv_world(boost_view=False)
    with caplog.at_level("WARNING"):
        g2 = priors.fetch_global(c2, now=PNOW)
    assert g["projects"]["AAA_phase2"]["label"]["n"] == g2["projects"]["AAA_phase2"]["label"]["n"] - 1
    assert "v_paid_boost_events unreadable" in caplog.text
    assert store.tv_paid_boost_note_ids(c) == {rows[29]["note_id"]}


def _boost_reads(c) -> int:
    return sum(1 for q in c.calls if q["table"] == "truth_vault.v_paid_boost_events")


def test_paid_boost_view_is_read_once_per_process_and_shared_between_builds(monkeypatch):
    """复审: 视图每读一次 ~0.5 秒, 又只在 TV 夜里同步时变 —— 全局表、项目块共用一份进程缓存(PAID_BOOST_TTL_S 一刷);
    不满一页就是读完了, 不再多读一页空的。"""
    clock = [1_000_000.0]
    monkeypatch.setattr(priors, "_NOW", [lambda: clock[0]])
    c, rows = _tv_world()
    g = priors.fetch_global(c, now=PNOW)
    p = priors.fetch_project(c, PID, now=PNOW)
    p2 = priors.fetch_project(c, PID, now=PNOW)
    assert _boost_reads(c) == 1, "一页没满就停, 后面两次建块用缓存"
    assert rows[29]["note_id"] not in {h["ref"][5:] for h in p["hits"] + p2["hits"]}
    assert g["projects"]["AAA_phase2"]["label"]["n"] >= 1
    clock[0] += priors.PAID_BOOST_TTL_S + 1
    priors.fetch_project(c, PID, now=PNOW)
    assert _boost_reads(c) == 2, "过了 TTL 再读一次"


def test_paid_boost_cache_keeps_the_old_set_when_a_refresh_fails_and_waits_before_retrying(monkeypatch):
    clock = [1_000_000.0]
    monkeypatch.setattr(priors, "_NOW", [lambda: clock[0]])
    c, rows = _tv_world()
    assert priors.paid_boosted(c) == frozenset({rows[29]["note_id"]})
    clock[0] += priors.PAID_BOOST_TTL_S + 1
    broken, _ = _tv_world(boost_view=False)
    assert priors.paid_boosted(broken) == frozenset({rows[29]["note_id"]}), "刷不成: 有旧的用旧的"
    assert priors.paid_boosted(broken) == frozenset({rows[29]["note_id"]})
    assert _boost_reads(broken) == 1, "刚失败过, PAID_BOOST_RETRY_S 之内不再去读"
    clock[0] += priors.PAID_BOOST_RETRY_S + 1
    priors.paid_boosted(broken)
    assert _boost_reads(broken) == 2

    priors.reset_cache()                                     # 冷的进程、一次都没读到过: 当没有(调用方照原来的口径)
    assert priors.paid_boosted(broken) is None
    assert priors._paid_boosted(store, broken) == frozenset()


def test_paid_boost_reader_stops_on_a_short_page(monkeypatch):
    monkeypatch.setattr(store, "PAGE", 2)
    ids = [{"note_id": f"n{i}"} for i in range(5)]
    c = FakeClient(rows={"truth_vault.v_paid_boost_events": ids})
    assert store.tv_paid_boost_note_ids(c) == {f"n{i}" for i in range(5)}
    assert _boost_reads(c) == 3, "2 + 2 + 1: 第三页没满就停"
    c2 = FakeClient(rows={"truth_vault.v_paid_boost_events": ids[:4]})
    store.tv_paid_boost_note_ids(c2)
    assert _boost_reads(c2) == 3, "正好满页时多读一页空的才知道读完了"


def test_normalize_pin_skips_the_direction_key():
    assert dp.normalize_pin({"方向": "流量贴"}) == (None, None)
    assert dp.normalize_pin({"方向": "流量贴", "标题句式": "问句"}) == ({dp.T: "疑问句"}, None)
    assert dp.normalize_pin({"风格": "x"})[1]["error"] == "pin_invalid"


def test_paid_boost_cache_is_single_flight(monkeypatch):
    """冷的时候几个线程一起要: 只有一个去读视图, 别的等它; 手里有旧的就不等。"""
    import threading
    started, release = threading.Event(), threading.Event()
    reads = []

    class SlowStore:
        @staticmethod
        def tv_paid_boost_note_ids(sb):
            reads.append(1)
            started.set()
            release.wait(5)
            return {"n1"}
    got = []
    ts = [threading.Thread(target=lambda: got.append(priors.paid_boosted(None, SlowStore))) for _ in range(3)]
    ts[0].start()
    assert started.wait(5)
    for t in ts[1:]:
        t.start()
    release.set()
    for t in ts:
        t.join(5)
    assert len(reads) == 1 and got == [frozenset({"n1"})] * 3


# ══════════════════════════════════════════════════════════════════════
# F · RPC 跳过被并发抢走的主牌: 贴型对回写手要的篇数(Codex review on aw#141)
# ══════════════════════════════════════════════════════════════════════

def _race(monkeypatch, *, steal=3, seed=3, n=5, layer=None):
    """同 _run, 只是 RPC 预留之前队友那一批先抢走了候选表里第 steal 张(台账多一行、一天内抽的、没写): RPC 跳过它,
    顶上来的是表里下一张能用的。回 (回包, 那个世界, 被抢走的那张候选)。"""
    prof = G.profile("run")
    monkeypatch.delenv(core.DRAW_POLICY_ENV, raising=False)
    monkeypatch.setattr(priors, "get_profile", lambda *a, **k: copy.deepcopy(prof))
    monkeypatch.setattr(core, "flywheel_arm", lambda *a, **k: "patterns")
    monkeypatch.setattr(dp, "_utcnow", lambda: G.FIXED)
    w = G._World()
    real, stolen = w._reserve, {}

    def racing(args):
        c = args["_candidates"][steal]
        stolen.update(c)
        w.client.rows["angle_ledger"].append({
            "id": "teammate", "project_id": PID, "angle_key": c["angle_key"],
            "dims": {**store.public_dims(c["dims"]), "_draw": {"b": "teammatebatch", "src": "w"}},
            "drawn_by": "22222222-2222-2222-2222-222222222222", "drawn_at": G.FIXED.isoformat(),
            "consumed_at": None, "consumed_version_id": None})
        return real(args)
    w.client.rpc_impl["deskcore_reserve_angles"] = racing
    out = core.draw_angles(w.client, PID, n, user_id=ME, seed=seed, layer=layer)
    return out, w, stolen


def _batch_rows(w, batch) -> dict:
    return {r["angle_key"]: r for r in w.client.rows["angle_ledger"] if r["dims"]["_draw"].get("b") == batch}


def _updates(w) -> list[dict]:
    return [c for c in w.client.calls if c["table"] == "angle_ledger" and c["op"] == "update"]


def test_a_concurrently_taken_primary_does_not_change_the_requested_layer_counts(monkeypatch):
    """Codex 的那一例: n=5、seed 3、{产品贴: 3, 流量贴: 2}, 第四张主牌(流量贴)被并发发牌抢走。RPC 顶上来的是第一档备牌
    (带的是它自己槽位的产品贴), 原来回包说 5 篇都发了, 卡上却是 4 篇产品贴 + 1 篇流量贴。"""
    out, w, stolen = _race(monkeypatch, layer={"产品贴": 3, "流量贴": 2})
    cands = w.seen[0]
    assert stolen["dims"]["_draw"]["i"] == 4 and stolen["dims"]["_draw"]["ly"] == "T", "抢走的是第四张主牌(流量贴)"
    assert out["delivered"] == 5 and stolen["angle_key"] not in {a["angle_key"] for a in out["angles"]}
    got = [a.get("layer") for a in out["angles"]]
    assert got.count("产品贴") == 3 and got.count("流量贴") == 2
    assert out["prompt_block"].count(LINES["P"]) == 3 and out["prompt_block"].count(LINES["T"]) == 2
    # 顶上来的那张原来带的是产品贴(候选表里那一份不改), 现在是流量贴
    filler = out["angles"][4]["angle_key"]
    assert next(c for c in cands if c["angle_key"] == filler)["dims"]["_draw"]["ly"] == "P"
    assert out["angles"][4]["layer"] == "流量贴"
    # 台账: 这一批的五行跟着卡走, 只改了那一行; 队友那一行不动
    rows = _batch_rows(w, out["policy"]["batch"])
    assert set(rows) == {a["angle_key"] for a in out["angles"]}
    assert {k: r["dims"]["_draw"].get("ly") for k, r in rows.items()} == \
        {a["angle_key"]: vocab.layer_code(a["layer"]) for a in out["angles"]}
    assert rows[filler]["dims"] == {**next(c for c in cands if c["angle_key"] == filler)["dims"],
                                    "_draw": {**next(c for c in cands if c["angle_key"] == filler)["dims"]["_draw"],
                                              "ly": "T"}}, "只换了 _draw.ly"
    mate = next(r for r in w.client.rows["angle_ledger"] if r["id"] == "teammate")
    assert mate["dims"]["_draw"] == {"b": "teammatebatch", "src": "w"}
    ups = _updates(w)
    assert len(ups) == 1
    assert set(ups[0]["filters"]) == {("eq", "project_id", PID), ("eq", "angle_key", filler),
                                      ("eq", "dims->_draw->>b", out["policy"]["batch"]),
                                      ("is", "consumed_version_id", "null")}


def test_without_a_race_the_mixed_draw_is_unchanged_and_writes_no_update(monkeypatch):
    out, w = _run(monkeypatch, n=5, seed=3, layer={"产品贴": 3, "流量贴": 2})
    assert [a.get("layer") for a in out["angles"]] == ["产品贴"] * 3 + ["流量贴"] * 2
    assert _updates(w) == []


@pytest.mark.parametrize("layer", [None, "产品贴"])
def test_single_layer_and_no_layer_draws_never_rebalance(monkeypatch, layer):
    """只有 {贴型: 篇数} 会走样: 一个贴型、没点名的, 被抢走一张也不改台账(rng 也不碰: 牌和没有这一步时一样)。"""
    out, w, _stolen = _race(monkeypatch, layer=layer)
    assert out["delivered"] == 5 and _updates(w) == []
    want = [vocab.LAYER_NAME["P"]] * 5 if layer else [None] * 5
    assert [a.get("layer") for a in out["angles"]] == want
    monkeypatch.setattr(core, "_rebalance_layers", lambda reserved, *a: (reserved, []))
    again, _w, _s = _race(monkeypatch, layer=layer)
    assert again["angles"] == out["angles"] and again["prompt_block"] == out["prompt_block"]


def test_the_non_atomic_path_rebalances_before_it_inserts(monkeypatch):
    """RPC 不在(迁移没跑): 读-挑-插。第四张主牌在读避重集那一刻已经被队友抽了 —— 插进台账的行就已经对了, 不再 update。"""
    prof = G.profile("run")
    monkeypatch.delenv(core.DRAW_POLICY_ENV, raising=False)
    monkeypatch.setattr(priors, "get_profile", lambda *a, **k: copy.deepcopy(prof))
    monkeypatch.setattr(core, "flywheel_arm", lambda *a, **k: "patterns")
    monkeypatch.setattr(dp, "_utcnow", lambda: G.FIXED)
    built = {}
    real_build = dp.build_candidates
    monkeypatch.setattr(dp, "build_candidates", lambda *a, **k: built.setdefault("c", real_build(*a, **k)))
    monkeypatch.setattr(store, "recent_angle_keys", lambda *a, **k: {built["c"][0][3]["angle_key"]})
    c = FakeClient(rows={"projects": [G._project()], "angle_ledger": []})
    out = core.draw_angles(c, PID, 5, user_id=ME, seed=3, layer={"产品贴": 3, "流量贴": 2})
    assert out["atomic_reservation"] is False and out["delivered"] == 5
    got = [a.get("layer") for a in out["angles"]]
    assert got.count("产品贴") == 3 and got.count("流量贴") == 2
    inserts = [q for q in c.calls if q["table"] == "angle_ledger" and q["op"] == "insert"]
    assert len(inserts) == 1
    assert [r["dims"]["_draw"].get("ly") for r in inserts[0]["payload"]] == [vocab.layer_code(x) for x in got]
    assert not [q for q in c.calls if q["table"] == "angle_ledger" and q["op"] == "update"]


def test_a_failed_relabel_never_blocks_the_draw(monkeypatch, caplog):
    """台账那一行改不成(查询出错): 记 warning, 牌照发, 卡上照样是对过的贴型。"""
    orig = FakeClient._execute

    def flaky(self, q):
        if q.table_name == "angle_ledger" and q.op == "update":
            raise RuntimeError("statement timeout")
        return orig(self, q)
    monkeypatch.setattr(FakeClient, "_execute", flaky)
    with caplog.at_level("WARNING"):
        out, w, _stolen = _race(monkeypatch, layer={"产品贴": 3, "流量贴": 2})
    got = [a.get("layer") for a in out["angles"]]
    assert out["delivered"] == 5 and got.count("产品贴") == 3 and got.count("流量贴") == 2
    assert "relabel draw layer failed" in caplog.text
    assert store.relabel_draw_layer(FakeClient(rows={"angle_ledger": []}), PID, "k", "b", {}) is False


@pytest.mark.parametrize("got,want,expect", [
    (["P", "P", "P", "P", "T"], ["P", "P", "P", "T", "T"], ["P", "P", "P", "T", "T"]),     # Codex 的那一例
    (["T", "P", "P", "T", "P"], ["P", "P", "P", "T", "T"], ["T", "P", "P", "T", "P"]),     # 篇数本来就对: 原样(位置不动)
    (["P", "P", "P", "P"], ["P", "P", "P", "T", "T"], ["P", "P", "P", "T"]),               # 少发了一张: 有名字的先补
    ([None, None, None], ["P", "T", None, None], [None, "P", "T"]),                        # 少发了: 不标的先少要
    ([None, "T", None], ["P", "T", None, None], [None, "T", "P"]),
    (["P", "P", "P", None, "P"], ["P", "P", "T", None, None], ["P", "P", "T", None, None]),  # 不标的那几篇也算数
    (["T", "T", "T"], ["P", None, None], ["P", None, None]),
    ([None, None, None], ["J", "Q", "T"], ["T", "Q", "J"]),                                 # 剩下的按 P T Q J 给
    ([], ["P", "T"], []),
])
def test_rebalance_layers(got, want, expect):
    before = list(got)
    assert dp.rebalance_layers(got, want) == expect
    assert got == before, "不改传进来的那一份"


def test_rebalance_layers_with_the_draws_own_quota():
    want = dp.slot_layers({"P": 3, "T": 2}, 5)
    assert dp.rebalance_layers(["P"] * 5, want) == ["P", "P", "P", "T", "T"]
    rep_want = dp.slot_layers({"P": 3, "T": 2}, 4, rep_layers=["T"])        # 重发的那张流量贴先抵账
    assert sorted(dp.rebalance_layers(["T", "T", "P", "P"], rep_want)) == ["P", "P", "P", "T"]
    for spec in (None, "P"):
        rows = [{"angle_key": "k", "dims": {"_draw": {"ly": "T"}}}]
        assert core._rebalance_layers(rows, spec, 1, []) == (rows, [])
