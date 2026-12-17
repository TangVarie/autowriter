"""D-232 W2: 规则池只读体检(ruleaudit) + check_rules 三级降噪/跨篇聚簇 + 规定页治理建议。"""

from __future__ import annotations

import pytest

from deskcore import core, ruleaudit, viewpage
from tests.test_rule_compile import (ME, PROJ, _fresh_compile_state, code_result, jev, jev_sha,  # noqa: F401
                                     mem, question_result, stored)


def _r(i, content, *, severity="soft", layer="team", scope="project", use=1, created_at="2026-12-01T00:00:00+00:00",
       **kw):
    row = {"id": f"00000000-0000-4000-8000-{i:012d}", "content": content, "severity": severity,
           "layer": layer, "scope": scope, "status": "confirmed", "frequency": use,
           "created_at": created_at, "applicability": "", "rule_kind": "free_text", "rule_payload": None}
    row.update(kw)
    return row


def test_duplicate_cluster_keeps_hard_higher_use_and_lists_retire_ids():
    hard = _r(1, "正文不许出现绝对化承诺，必须写清使用体验", severity="hard", use=2)
    soft = _r(2, "正文不许出现绝对化承诺，必须写清使用体验", severity="soft", use=9)
    dup_other = _r(3, "正文不许出现绝对化承诺，必须写清使用体验！")
    rules = [hard, soft, dup_other, _r(4, "标题不要用夸张数字")]
    out = ruleaudit.audit_rules(rules)
    assert out["total"] == 4 and out["hard"] == 1 and out["soft"] == 3
    clusters = out["duplicate_clusters"]
    assert len(clusters) == 1
    c = clusters[0]
    assert c["keep"] == hard["id"], "硬约束优先"
    # 仅空白/大小写一致的原文才算完全覆盖; 标点不同且无编译约束时只聚类、不推荐归档
    assert set(c["retire"]) == {soft["id"]}
    assert dup_other["id"] not in set(c["retire"])
    assert set(c.get("keep_ids") or [c["keep"]]) == {hard["id"], dup_other["id"]}
    assert set(out["retire_candidates"]) == {soft["id"]}
    assert out["slimming_recommended"] is False


def test_embedding_cosine_drives_similarity_and_term_overlap_also_clusters():
    vec = [1.0, 0.0, 0.0]
    a = _r(10, "甲规则", embedding=vec)
    b = _r(11, "乙规则", embedding=[0.95, 0.05, 0.0])
    c = _r(12, "丙规则", rule_kind="forbidden_word", rule_payload={"words": ["禁用甲", "禁用乙", "禁用丙", "禁用丁"]})
    d = _r(13, "丁规则", rule_kind="forbidden_word", rule_payload={"words": ["禁用甲", "禁用乙", "禁用丙", "禁用丁", "别的"]})
    out = ruleaudit.audit_rules([a, b, c, d])
    assert len(out["duplicate_clusters"]) == 2
    # 自由文本规则原文不同且没有编译约束: 只聚成相似提示, 不推荐归档
    ab = [x for x in out["duplicate_clusters"] if set(x["members"]) == {a["id"], b["id"]}]
    assert len(ab) == 1 and ab[0]["retire"] == []
    assert set(ab[0].get("keep_ids") or [ab[0]["keep"]]) == {a["id"], b["id"]}
    # 可执行约束(禁词表)完全一致才保留归档建议
    assert len(out["retire_candidates"]) == 1
    assert out["retire_candidates"][0] in {c["id"], d["id"]}


def test_max_len_conflict_and_required_vs_forbidden():
    r_max = _r(20, "标题不超过18字", rule_kind="max_len", rule_payload={"max": 18, "where": "title"})
    r_min = _r(21, "标题至少20字", rule_kind="max_len", rule_payload={"min": 20, "where": "title"})
    r_req = _r(22, "结尾必须写立即购买", rule_kind="required_phrase", rule_payload={"any": ["立即购买"], "where": ["body"]})
    r_forb = _r(23, "不许出现购买", rule_kind="forbidden_word", rule_payload={"words": ["购买"], "where": ["body"]})
    r_rx = _r(24, "不许出现购买二字", rule_kind="forbidden_regex", rule_payload={"pattern": "购买", "where": ["body"]})
    out = ruleaudit.audit_rules([r_max, r_min, r_req, r_forb, r_rx])
    types = out["conflict_counts"]
    assert types.get("max_len_conflict", 0) >= 1
    assert types.get("required_vs_forbidden", 0) >= 2
    by_type = {}
    for c in out["conflicts"]:
        by_type.setdefault(c["type"], []).append(c)
    assert any(set(c["rule_ids"]) == {r_max["id"], r_min["id"]} for c in by_type["max_len_conflict"])
    assert any(r_req["id"] in c["rule_ids"] and r_forb["id"] in c["rule_ids"] for c in by_type["required_vs_forbidden"])
    assert any(r_req["id"] in c["rule_ids"] and r_rx["id"] in c["rule_ids"] for c in by_type["required_vs_forbidden"])


def test_question_reverse_and_hard_soft_masking():
    ra = _r(30, "规则甲")
    rb = _r(31, "规则乙")
    compiled = {
        ra["id"]: {"verdict": "questions", "questions": [
            {"ask": "正文有没有写出持续了多久？", "scope": "body", "pass_if": "是"}]},
        rb["id"]: {"verdict": "questions", "questions": [
            {"ask": "正文有没有写出持续了多久呢？", "scope": "body", "pass_if": "否"}]},
    }
    hard = _r(32, "团队红线：不许写绝对化词", severity="hard", layer="team",
              rule_kind="forbidden_word", rule_payload={"words": ["绝对"], "where": ["body"]})
    soft = _r(33, "个人偏好：必须写绝对有效", layer="personal", scope="global", severity="soft",
              rule_kind="required_phrase", rule_payload={"any": ["绝对有效"], "where": ["body"]})
    out = ruleaudit.audit_rules([ra, rb, hard, soft], compiled)
    assert out["conflict_counts"].get("question_reverse", 0) == 1
    assert out["conflict_counts"].get("hard_soft_masking", 0) == 1
    masking = [c for c in out["conflicts"] if c["type"] == "hard_soft_masking"][0]
    assert masking["rule_ids"] == [hard["id"], soft["id"]]
    rev = [c for c in out["conflicts"] if c["type"] == "question_reverse"][0]
    assert set(rev["rule_ids"]) == {ra["id"], rb["id"]} and rev["scope"] == "body"


def test_inactive_rules_are_ignored():
    cand = _r(40, "试用中的重复规则", status="candidate")
    dup = _r(41, "同一句话的规则")
    out = ruleaudit.audit_rules([cand, dup])
    assert out["total"] == 1 and out["duplicate_clusters"] == []


def test_viewpage_renders_collapsible_governance_only_when_present():
    gov = {"total": 70, "duplicate_clusters": [{"keep": "aaaaaaaa-1111", "retire": ["bbbbbbbb-2222"]}],
           "retire_candidates": ["bbbbbbbb-2222"],
           "conflicts": [{"type": "max_len_conflict", "rule_ids": ["aaaaaaaa-1111", "cccccccc-3333"],
                          "detail": "标题字数上限不一致(18 vs 25)"}]}
    page = {"project": "示例项目", "rules": [], "comments": [], "baseline": {}, "tags": None,
            "use": {"cap": 12, "days": 30}, "governance": gov}
    html = viewpage.render_rules(page, nonce="n" * 16)
    assert viewpage.GOV_TITLE in html and "<details class=\"gov\">" in html
    assert "aaaaaaaa" in html and "bbbbbbbb" in html
    assert "标题字数上限不一致" in html
    plain = viewpage.render_rules({**page, "governance": None}, nonce="n" * 16)
    assert viewpage.GOV_TITLE not in plain


# ── check_rules 三级降噪 / 跨篇聚簇(复用 test_check_rules 的假 Jev) ──────────────

def _version(vid, *, title="示例标题: 一次合成的体验记录"):
    from tests.test_check_rules import BODY, PROJ as PROJ_ID
    return {"id": vid, "title": title, "body": BODY,
            "items": {"id": f"item-{vid[:8]}", "batches": {"project_id": PROJ_ID}}}


def _full_client(memories, compiles, versions):
    from tests.test_check_rules import full_client
    return full_client(memories=memories, compiles=compiles, versions=versions)


def _q(r):
    return question_result(r["id"], jev_sha(r["content"]), ask=f"正文有没有违反{r['content']}？", pass_if="否")


def test_soft_cap_top3_low_confidence_folded_and_batch_focus(jev):
    from tests.test_check_rules import V1, V2, answers
    hard = [mem(300 + i, f"示例硬规则第 {i} 条", severity="hard") for i in range(2)]
    soft = [mem(310 + i, f"示例软规则第 {i} 条") for i in range(4)]
    low = mem(320, "示例低置信软规则")
    rules = hard + soft + [low]
    by_qid = {}
    for r in hard + soft:
        by_qid[_q(r)["questions"][0]["qid"]] = {"answer": "是", "p": 0.9, "ambiguous": False, "evidence": "第一句。"}
    by_qid[_q(low)["questions"][0]["qid"]] = {"answer": "是", "p": 0.75, "ambiguous": False}
    jev.judge = answers(**by_qid)
    out = core.check_rules(
        _full_client(rules, [stored(r, _q(r)) for r in rules], [_version(V1), _version(V2)]),
        PROJ, [V1, V2], user_id=ME)
    v1, v2 = out["versions"]
    for v in (v1, v2):
        hard_listed = [e for e in v["violations"] if e["severity"] == "hard"]
        soft_listed = [e for e in v["violations"] if e["severity"] != "hard"]
        assert len(hard_listed) == 2, "must_fix 全列"
        assert len(soft_listed) == core.CHECK_RULES_SOFT_CAP_PER_DRAFT == 3, "软建议单篇 Top 3"
        assert low["id"] not in {e["rule_id"] for e in v["violations"]}, "低置信(0.75<0.82)不逐篇列"
        assert v["counts"]["must_fix"] == 2 and v["counts"]["suggest"] == 5
        assert v["counts"]["folded_low_priority"] == 2, "超 Top3 的 1 条 + 低置信 1 条"
        assert v["more"] == 2
    assert out["summary"]["folded_low_priority"] == 4 and out["summary"]["must_fix"] == 4
    focus = out["batch_focus_suggestions"]
    assert len(focus) <= core.CHECK_RULES_BATCH_FOCUS_MAX
    assert all(e["count"] == 2 and e["hit_drafts"] == [1, 2] for e in focus)
    assert all(set(e) == {"rule_id", "what", "hit_drafts", "count"} for e in focus)
    assert "batch_focus_suggestions" in out["next_step"] and "禁止把同一条软建议逐篇重复念" in out["next_step"]
    assert "还有" not in out["next_step"] and "没列出来" not in out["next_step"]


def test_soft_ranking_prefers_code_and_team_layer(jev):
    from tests.test_check_rules import V1, answers
    team = {**mem(410, "示例团队软规则", scope="global")}
    personal = [{**mem(400 + i, f"示例个人软规则第 {i} 条"), "layer": "personal"} for i in range(3)]
    code_rule = mem(421, "示例代码规则")
    rules = [team] + personal + [code_rule]
    by_qid = {}
    for r in [team] + personal:
        by_qid[_q(r)["questions"][0]["qid"]] = {"answer": "是", "p": 0.9, "ambiguous": False}
    jev.judge = answers(**by_qid)
    sha = jev_sha(code_rule["content"])
    compiles = [stored(r, _q(r)) for r in [team] + personal]
    compiles.append(stored(code_rule, code_result(code_rule["id"], sha,
                                                  {"kind": "forbidden_word", "words": ["示例标题"], "where": ["title"]})))
    out = core.check_rules(_full_client(rules, compiles, [_version(V1)]), PROJ, [V1], user_id=ME)
    (v1,) = out["versions"]
    listed = v1["violations"]
    assert len(listed) == 3
    assert listed[0]["rule_id"] == code_rule["id"] and listed[0]["source"] == "code", "代码确定性命中排最前"
    assert team["id"] in {e["rule_id"] for e in listed}, "团队层优先于个人层"


def test_duplicate_retirement_requires_compatible_checked_parts_and_applicability():
    title_only = _r(50, "标题不许写绝对化承诺", rule_kind="forbidden_word",
                    rule_payload={"words": ["绝对化承诺"], "where": ["title"]})
    body_only = _r(51, "正文不许写绝对化承诺", rule_kind="forbidden_word",
                   rule_payload={"words": ["绝对化承诺"], "where": ["body"]})
    app_a = _r(52, "标题不许写绝对化承诺", applicability="产品向", rule_kind="forbidden_word",
               rule_payload={"words": ["绝对化承诺"], "where": ["title"]})
    app_b = _r(53, "标题不许写绝对化承诺", applicability="流量向", rule_kind="forbidden_word",
               rule_payload={"words": ["绝对化承诺"], "where": ["title"]})
    out = ruleaudit.audit_rules([title_only, body_only, app_a, app_b])
    assert out["duplicate_clusters"] == [] and out["retire_candidates"] == [], \
        "检查部位 / 适用方向不同的规则不能建议互相归档替代"
    same = _r(54, "标题不许写绝对化承诺", applicability="产品向", rule_kind="forbidden_word",
              rule_payload={"words": ["绝对化承诺"], "where": ["title"]})
    out2 = ruleaudit.audit_rules([app_a, same])
    assert len(out2["duplicate_clusters"]) == 1 and len(out2["retire_candidates"]) == 1


def test_duplicate_keeper_must_cover_unique_constraints():
    hard = _r(60, "正文不许写保证", severity="hard", rule_kind="forbidden_word",
              rule_payload={"words": ["保证"], "where": ["body"]})
    soft = _r(61, "正文不许写保证和包治", severity="soft", rule_kind="forbidden_word",
              rule_payload={"words": ["保证", "包治"], "where": ["body"]})
    out = ruleaudit.audit_rules([hard, soft])
    assert out["retire_candidates"] == [], "软规则多了「包治」唯一约束, 不能被只禁「保证」的硬规则替代归档"
    assert len(out["duplicate_clusters"]) == 1
    assert set(out["duplicate_clusters"][0].get("keep_ids") or [out["duplicate_clusters"][0]["keep"]]) == \
        {hard["id"], soft["id"]}


def test_unsafe_regex_is_not_executed_by_audit():
    import time
    bad = _r(70, "不许写绝对化承诺", rule_kind="forbidden_regex",
             rule_payload={"pattern": "(a+)+$", "where": ["body"]})
    req = _r(71, "正文必须写保证", rule_kind="required_phrase",
             rule_payload={"any": ["保证" + "a" * 200], "where": ["body"]})
    t0 = time.monotonic()
    out = ruleaudit.audit_rules([bad, req])
    assert time.monotonic() - t0 < 1.0, "不安全正则在体检里不能被执行"
    assert out["conflict_counts"].get("required_vs_forbidden", 0) == 0, "被正常检查拒绝的正则不再拿来判冲突"


def test_max_len_conflict_skips_different_applicability():
    flow = _r(80, "流量向正文最多300字", rule_kind="max_len", rule_payload={"max": 300, "where": "body"},
              applicability="流量向")
    product = _r(81, "产品向正文至少600字", rule_kind="max_len", rule_payload={"min": 600, "where": "body"},
                 applicability="产品向")
    out = ruleaudit.audit_rules([flow, product])
    assert out["conflict_counts"].get("max_len_conflict", 0) == 0


def test_required_title_vs_forbidden_body_is_not_a_conflict():
    req = _r(90, "标题必须写品牌甲", rule_kind="required_phrase",
             rule_payload={"any": ["品牌甲"], "where": ["title"]})
    forb = _r(91, "正文不许提品牌甲", rule_kind="forbidden_word",
              rule_payload={"words": ["品牌甲"], "where": ["body"]})
    out = ruleaudit.audit_rules([req, forb])
    assert out["conflict_counts"].get("required_vs_forbidden", 0) == 0
    both = {**forb, "id": "00000000-0000-4000-8000-000000000092",
            "rule_payload": {"words": ["品牌甲"], "where": ["body", "title"]}}
    out2 = ruleaudit.audit_rules([req, both])
    assert out2["conflict_counts"].get("required_vs_forbidden", 0) == 1


def test_required_phrase_disjunction_keeper_must_be_stricter():
    strong = _r(95, "正文必须写品牌甲", severity="soft", rule_kind="required_phrase",
                rule_payload={"any": ["品牌甲"], "where": ["body"]})
    weaker_keeper = _r(96, "正文必须写品牌甲或品牌乙", severity="hard", rule_kind="required_phrase",
                       rule_payload={"any": ["品牌甲", "品牌乙"], "where": ["body"]})
    out = ruleaudit.audit_rules([strong, weaker_keeper])
    assert out["retire_candidates"] == [], "「甲或乙」比「必须甲」弱, 不能替代归档"


def test_phrase_conflict_skips_non_overlapping_applicability():
    req = _r(97, "产品向正文必须写品牌甲", rule_kind="required_phrase",
             rule_payload={"any": ["品牌甲"], "where": ["body"]}, applicability="产品向")
    forb = _r(98, "流量向正文不许写品牌甲", rule_kind="forbidden_word",
              rule_payload={"words": ["品牌甲"], "where": ["body"]}, applicability="流量向")
    assert ruleaudit.audit_rules([req, forb])["conflict_counts"].get("required_vs_forbidden", 0) == 0
    general = {**forb, "id": "00000000-0000-4000-8000-000000000099", "applicability": ""}
    assert ruleaudit.audit_rules([req, general])["conflict_counts"].get("required_vs_forbidden", 0) == 1


def test_personal_keeper_cannot_retire_team_rule():
    team = _r(100, "团队不许写保证", severity="soft", layer="team", scope="global", user_id="u-team",
              rule_kind="forbidden_word", rule_payload={"words": ["保证"], "where": ["body"]})
    personal = _r(101, "个人不许写保证", severity="hard", layer="personal", scope="project", user_id="u-1",
                  rule_kind="forbidden_word", rule_payload={"words": ["保证"], "where": ["body"]})
    out = ruleaudit.audit_rules([team, personal])
    assert out["retire_candidates"] == [], "个人规则只对本人可见, 不能替代全员可见的团队规则被归档"
    # 反之团队规则(同约束)覆盖个人规则才可归档个人规则
    team_same = {**team, "id": "00000000-0000-4000-8000-000000000102", "severity": "hard"}
    out2 = ruleaudit.audit_rules([team_same, personal])
    assert out2["retire_candidates"] == [personal["id"]]


def test_required_phrase_conflict_uses_word_boundaries():
    req = _r(110, "正文必须写 made", rule_kind="required_phrase",
             rule_payload={"any": ["made"], "where": ["body"]})
    forb = _r(111, "正文不许写 ad", rule_kind="forbidden_word",
              rule_payload={"words": ["ad"], "where": ["body"]})
    assert ruleaudit.audit_rules([req, forb])["conflict_counts"].get("required_vs_forbidden", 0) == 0, \
        "made 里虽然有 ad 子串, 但英文词边界下并不撞到禁用词 ad"
    req2 = {**req, "id": "00000000-0000-4000-8000-000000000112",
            "rule_payload": {"any": ["write ad here"], "where": ["body"]}}
    assert ruleaudit.audit_rules([req2, forb])["conflict_counts"].get("required_vs_forbidden", 0) == 1


def test_public_report_and_cli_strip_stored_rule_text(monkeypatch, capsys):
    import json
    from types import SimpleNamespace
    from deskcore import cli, store

    req = _r(120, "正文必须写秘密品牌甲的独家承诺", rule_kind="required_phrase",
             rule_payload={"any": ["秘密品牌甲"], "where": ["body"]})
    forb = _r(121, "正文不许写秘密品牌甲", rule_kind="forbidden_word",
              rule_payload={"words": ["秘密品牌甲"], "where": ["body"]})
    raw = ruleaudit.audit_rules([req, forb])
    assert "秘密品牌甲" in raw["conflicts"][0]["detail"]
    pub = ruleaudit.public_report(raw)
    blob = json.dumps(pub, ensure_ascii=False)
    assert "秘密品牌甲" not in blob
    c = pub["conflicts"][0]
    assert c["rule_ids"] == [req["id"], forb["id"]]
    assert c["description"] == ruleaudit.CONFLICT_DESCRIPTIONS["required_vs_forbidden"]
    assert "detail" not in c and "asks" not in c

    synthetic = ruleaudit.public_report({
        "total": 2, "hard": 1, "soft": 1,
        "duplicate_clusters": [], "retire_candidates": [],
        "conflicts": [
            {"type": "question_reverse", "rule_ids": ["r1", "r2"],
             "asks": ["秘密问题甲", "秘密问题乙"], "detail": "秘密问题甲"},
            {"type": "hard_soft_masking", "rule_ids": ["r3", "r4"],
             "detail": "「秘密词」含禁用词「秘密词」"},
        ],
        "conflict_counts": {"question_reverse": 1, "hard_soft_masking": 1},
        "slimming_recommended": False,
        "raw_extra": "秘密原文",
    })
    synthetic_blob = json.dumps(synthetic, ensure_ascii=False)
    for secret in ("秘密问题甲", "秘密问题乙", "秘密词", "秘密原文"):
        assert secret not in synthetic_blob
    assert [x["rule_ids"] for x in synthetic["conflicts"]] == [["r1", "r2"], ["r3", "r4"]]
    assert "raw_extra" not in synthetic

    monkeypatch.setattr(store, "projects_with_rules",
                        lambda sb: [{"id": "11111111-2222-3333-4444-555555555555", "owner_id": "owner-1"}])
    monkeypatch.setattr(store, "shared_memories",
                        lambda sb, pid, owner, team_id=None: ([forb], [req]))
    monkeypatch.setattr(store, "rule_compiles_for", lambda sb, ids: {})

    for as_json in (True, False):
        rc = cli._rule_audit(None, object(), SimpleNamespace(project=None, json=as_json))
        assert rc == 0
        out = capsys.readouterr().out
        assert "秘密品牌甲" not in out
        assert forb["id"] in out and req["id"] in out
        assert "required_vs_forbidden" in out
        if as_json:
            parsed = json.loads(out)
            conflict = parsed["projects"][0]["conflicts"][0]
            assert set(conflict) == {"type", "rule_ids", "description"}
        else:
            assert ruleaudit.CONFLICT_DESCRIPTIONS["required_vs_forbidden"] in out


def test_free_text_duplicates_do_not_retire_opposing_compiled_constraints():
    shared = ("正文写清真实使用体验和产品细节，保持自然口吻，不编造体验，不写绝对化承诺，"
              "先交代使用场景，再写具体感受和变化，避免空泛形容，不要照搬资料，也不要堆砌卖点，"
              "段落之间自然衔接，句子长短错落，重点信息说清楚，结尾不要生硬促销，全文保持真实可信，")
    a = _r(130, shared + "正文必须写出价格", severity="soft")
    b = _r(131, shared + "正文不要写出价格", severity="hard")
    compiled = {
        a["id"]: {"verdict": "questions", "questions": [
            {"ask": "正文有没有写出价格？", "scope": "body", "pass_if": "是"}]},
        b["id"]: {"verdict": "questions", "questions": [
            {"ask": "正文有没有写出价格？", "scope": "body", "pass_if": "否"}]},
    }
    out = ruleaudit.audit_rules([a, b], compiled)
    assert len(out["duplicate_clusters"]) == 1
    cluster = out["duplicate_clusters"][0]
    assert out["retire_candidates"] == [], "相似但编译约束相反的 free_text 规则不能推荐归档"
    assert set(cluster.get("keep_ids") or [cluster["keep"]]) == {a["id"], b["id"]}
    assert out["conflict_counts"].get("question_reverse", 0) == 1


def test_free_text_duplicates_with_identical_compiled_constraints_can_retire():
    shared = ("正文写清真实使用体验和产品细节，保持自然口吻，不编造体验，不写绝对化承诺，"
              "先交代使用场景，再写具体感受和变化，避免空泛形容，不要照搬资料，也不要堆砌卖点，"
              "段落之间自然衔接，句子长短错落，重点信息说清楚，结尾不要生硬促销，全文保持真实可信，")
    a = _r(140, shared + "正文必须写出价格", severity="soft")
    b = _r(141, shared + "正文需要写明价格", severity="hard")
    same = {"verdict": "questions", "questions": [
        {"ask": "正文有没有写出价格？", "scope": "body", "pass_if": "是"}]}
    out = ruleaudit.audit_rules([a, b], {a["id"]: same, b["id"]: same})
    assert len(out["duplicate_clusters"]) == 1
    assert out["retire_candidates"] == [a["id"]]


def test_free_text_punctuation_amounts_not_interchangeable_without_compiled():
    shared = ("正文写清真实使用体验和产品细节，保持自然口吻，不编造体验，不写绝对化承诺，"
              "先交代使用场景，再写具体感受和变化，避免空泛形容，不要照搬资料，也不要堆砌卖点，"
              "段落之间自然衔接，句子长短错落，重点信息说清楚，结尾不要生硬促销，全文保持真实可信，")
    a = _r(150, shared + "产品价格不得超过1.5万元", severity="soft")
    b = _r(151, shared + "产品价格不得超过15万元", severity="hard")
    out = ruleaudit.audit_rules([a, b])
    assert len(out["duplicate_clusters"]) == 1
    cluster = out["duplicate_clusters"][0]
    assert out["retire_candidates"] == [], "1.5万与15万标点不同, 没有编译约束一致证明时不能推荐归档"
    assert set(cluster.get("keep_ids") or [cluster["keep"]]) == {a["id"], b["id"]}


def test_compatible_max_len_limits_are_not_conflicts():
    # 团队硬上限 1000 + 个人软上限 800: 800 本来就满足 ≤1000, 两条相容(「个人更严」不是反向要求)
    hard = _r(130, "团队: 正文不超过1000字", severity="hard", layer="team",
              rule_kind="max_len", rule_payload={"max": 1000, "where": "body"})
    soft = _r(131, "个人: 正文不超过800字", severity="soft", layer="personal", scope="global",
              rule_kind="max_len", rule_payload={"max": 800, "where": "body"})
    out = ruleaudit.audit_rules([hard, soft])
    assert out["conflicts"] == [] and out["conflict_counts"] == {}
    # 同一层两个不同上限 / 下限也一样: 一起守就是取更严的那个
    a = _r(132, "正文不超过800字", rule_kind="max_len", rule_payload={"max": 800, "where": "body"})
    b = _r(133, "正文300到1000字", rule_kind="max_len", rule_payload={"min": 300, "max": 1000, "where": "body"})
    c = _r(134, "正文至少200字", rule_kind="max_len", rule_payload={"min": 200, "where": "body"})
    assert ruleaudit.audit_rules([a, b, c])["conflict_counts"].get("max_len_conflict", 0) == 0


def test_team_hard_vs_personal_soft_counts_once():
    hard = _r(140, "团队: 结尾必须写立即购买", severity="hard", layer="team",
              rule_kind="required_phrase", rule_payload={"any": ["立即购买"], "where": ["body"]})
    soft = _r(141, "个人: 不写购买", severity="soft", layer="personal", scope="global",
              rule_kind="forbidden_word", rule_payload={"words": ["购买"], "where": ["body"]})
    out = ruleaudit.audit_rules([hard, soft])
    assert out["conflict_counts"] == {"hard_soft_masking": 1}
    assert len(out["conflicts"]) == 1 and out["conflicts"][0]["rule_ids"] == [hard["id"], soft["id"]]
    # 字数范围真不可能同时满足的团队硬 × 个人软, 也只记一条 hard_soft_masking
    hmax = _r(142, "团队: 正文不超过300字", severity="hard", layer="team",
              rule_kind="max_len", rule_payload={"max": 300, "where": "body"})
    smin = _r(143, "个人: 正文至少600字", severity="soft", layer="personal", scope="global",
              rule_kind="max_len", rule_payload={"min": 600, "where": "body"})
    out2 = ruleaudit.audit_rules([smin, hmax])
    assert out2["conflict_counts"] == {"hard_soft_masking": 1}
    assert out2["conflicts"][0]["rule_ids"] == [hmax["id"], smin["id"]]
