"""封面文案一格(2026-12-02, docs/deskcore.md §3.48)。

写手说的「封面字」「封面大字报」: 每篇 draft 可选的一个字段 ``cover_text``, 封面图上那一行大字。钉的是:

  1. 一篇都没带时, 交付稿、页面、导出的行、score_drafts 的 next_step 和指标、check_rules 的回包都和原来一字不差;
  2. 带了: 表格最后多一列、一篇一段的【标题】前面多一行(tv-sync 照样拆得回标题和正文)、页面上标题上面一行(拖选带不走)
     + 单独的复制按钮、飞书表里有「封面文案」这一文本列就顺带写那一格(没有就不写, 照实说一句, 不建列);
  3. 查规则: forbidden_word 管标题或正文的顺带查它, forbidden_regex 只在标题和正文都管时查它, required_phrase / max_len
     不看它; record_rule 的 where 不认它; 跨项目检查也看它; 发给 judge 的没有它(tests/test_delivery.py 那一条也钉着);
  4. 存在 batch 记的那一份里: 没有模板的项目改稿时没传沿用上一版的; check_rules 从那一份里读, 读不了回包不变。

所有项目、稿子、表标识都是合成的。
"""

from __future__ import annotations

import json
import logging
import re

import pytest

import config
from deskcore import core, delivery, feishu, rulecheck, store, tvlink, viewpage
from deskcore import feishuexport as fx
from deskcore import tools as T
from tests.fakes import FakeClient
from tests.test_delivery import (
    BLOCKS,
    ME,
    PROJ,
    TABLE,
    _params_with,
    desk_client,
    distinct_drafts,
)
from tests.test_delivery_revision import _embed
from tests.test_export_to_feishu import (
    APP_ID,
    APP_SECRET,
    BATCH,
    BODIES,
    CONTENT,
    PARTS,
    TARGET,
    TITLES,
    TV_LINEAGE_COLUMNS,
    VERS,
    FakeFeishu,
    _db,
    _export,
)
from tests.test_rulecheck import _rule

LABEL = delivery.COVER_LABEL
COVER = "示例封面大字"
EXP = 1_900_000_000


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)
    monkeypatch.setattr(config, "JUDGE_URL", "")


def _full(k: int) -> dict:
    """TABLE 模板要的都带齐(两个话题、一条提到「示例品」的评论、方向), 拼出来没有 problems。"""
    return {"title": f"示例标题{k}", "body": f"示例正文第{k}篇。", "tags": ["话题一", "话题二"], "direction": f"方向{k}",
            "comments": [{"role": "reader", "text": "示例品怎么样"}]}


def _without(d: dict, key: str = delivery.COVER_FIELD) -> dict:
    return {k: v for k, v in d.items() if k != key}


# ══════════════════════════════════════════════════════════════════════
# 1 · 交付稿
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("raw, want", [(None, ""), ("", ""), ("  \n ", ""), (123, ""), (["甲"], ""), ({"a": 1}, ""),
                                       ("  一行大字  ", "一行大字"), ("上一行\r\n下一行", "上一行\n下一行")])
def test_cover_of_strips_and_treats_non_strings_as_absent(raw, want):
    assert delivery.cover_of({"cover_text": raw}) == want
    assert delivery.cover_of(None) == delivery.cover_of({}) == delivery.cover_of("不是 dict") == ""


def test_without_cover_text_the_delivery_is_what_it_was():
    """钉死的字面值: 和这一格加进来之前拼出来的一字不差(两种版式)。"""
    table = delivery.assemble(TABLE, [_full(0)])
    assert table == {"format": "table", "problems": [], "text": (
        "| 方向 | 笔记 | 评论 |\n| --- | --- | --- |\n"
        "| 方向0 | 【标题】示例标题0<br>【正文】示例正文第0篇。<br>#话题一 #话题二 #固定甲 | 读者示例品怎么样 |")}
    blocks = delivery.assemble(BLOCKS, [{"title": "示例标题", "body": "示例正文。", "tags": ["话题"]}])
    assert blocks == {"format": "blocks", "problems": [], "text": "【标题】示例标题\n【正文】示例正文。\n#话题"}


@pytest.mark.parametrize("tpl", [TABLE, BLOCKS, {"layout": "blocks"}])
@pytest.mark.parametrize("absent", [{"cover_text": None}, {"cover_text": ""}, {"cover_text": "  \r\n "}])
def test_an_empty_cover_text_changes_nothing(tpl, absent):
    drafts = [_full(0), _full(1)]
    assert delivery.assemble(tpl, [{**d, **absent} for d in drafts], indices=[3, 5]) == \
        delivery.assemble(tpl, drafts, indices=[3, 5])
    assert delivery.plain_rows([{**d, **absent} for d in drafts]) == delivery.plain_rows(drafts)


def test_a_table_gets_a_last_cover_column_only_when_a_draft_has_cover_text():
    plain = delivery.assemble(TABLE, [_full(0), _full(1)])["text"].split("\n")
    out = delivery.assemble(TABLE, [{**_full(0), "cover_text": " 封面|一\r\n第二行 "}, _full(1)])
    lines = out["text"].split("\n")
    assert out["problems"] == [] and len(lines) == 4, "格里的换行照样写成 <br>, 不撑破表格"
    assert lines[0] == f"| 方向 | 笔记 | 评论 | {LABEL} |" and lines[1] == "| --- | --- | --- | --- |"
    assert lines[2] == plain[2] + " 封面\\|一<br>第二行 |", "前面几格不变, 竖线照 _cell 转义"
    assert lines[3] == plain[3] + "  |", "没带的那篇这一格空着"


@pytest.mark.parametrize("cover", [COVER, "封面第一行\n封面第二行"])
def test_blocks_put_the_cover_line_before_the_title_and_tv_sync_still_splits_it(cover):
    d = {"title": "示例标题", "body": "示例正文第一段。\n第二段。", "tags": ["话题"]}
    out = delivery.assemble(BLOCKS, [{**d, "cover_text": cover}, {"title": "第二篇", "body": "正文", "tags": ["话题"]}])
    first, second = out["text"].split("\n\n")
    assert first == f"{LABEL}：{cover}\n【标题】示例标题\n【正文】示例正文第一段。\n第二段。\n#话题"
    assert second == "【标题】第二篇\n【正文】正文\n#话题", "没带的那篇一字不变"
    plain = delivery.assemble(BLOCKS, [d])["text"]
    assert tvlink.parse_raw(first) == tvlink.parse_raw(plain) == ("示例标题", "示例正文第一段。\n第二段。\n#话题")


def test_the_note_cell_is_unchanged_and_the_cover_rides_alongside():
    d = _full(0)
    for build in (lambda ds: delivery.rows(TABLE, ds)[0], delivery.plain_rows):
        (before,), (after,) = build([d]), build([{**d, "cover_text": f" {COVER} "}])
        assert before["cover"] == "" and after["cover"] == COVER
        assert _without(after, "cover") == _without(before, "cover"), "post 那一格和别的几格都不变"


@pytest.mark.parametrize("cover, what", [
    (["示例"], f"cover_text 应该是一行字, 现在是 list, 这篇的{LABEL}没拼进去"),
    (7, f"cover_text 应该是一行字, 现在是 int, 这篇的{LABEL}没拼进去"),
    ("【标题】示例", f"{LABEL}里有「【标题】」; 标记由写作台加, {LABEL}里删掉"),
    ("示例【正文】", f"{LABEL}里有「【正文】」; 标记由写作台加, {LABEL}里删掉"),
    ("示例标题0", "封面文案和标题一样，要换一句"),
    (" 示例 标题\n0 ", "封面文案和标题一样，要换一句"),
])
def test_cover_problems_are_reported_at_the_callers_index(cover, what):
    out = delivery.assemble(TABLE, [{**_full(0), "cover_text": cover}], indices=[4])
    assert out["problems"] == [{"index": 4, "what": what}]
    if not isinstance(cover, str):
        assert LABEL not in out["text"], "不是字符串的不拼"


# ══════════════════════════════════════════════════════════════════════
# 2 · 查规则
# ══════════════════════════════════════════════════════════════════════

DRAFT = {"title": "干净的标题", "body": "干净的正文。", "cover_text": "封面上有示例禁词"}


@pytest.mark.parametrize("where, hit", [(None, True), (["title"], True), (["body"], True), (["title", "body"], True),
                                        (["comments"], False), (["tags"], False), (["tags", "comments"], False)])
def test_a_forbidden_word_for_the_title_or_body_also_looks_at_the_cover(where, hit):
    rule = _rule(1, "forbidden_word", {"words": ["示例禁词"], **({"where": where} if where else {})})
    hits, _ = rulecheck.check([rule], [DRAFT], indices=[2])
    assert [(h["index"], h["where"], h["what"]) for h in hits] == (
        [(2, "cover", f"必须改: {LABEL}里有禁用词「示例禁词」")] if hit else [])


@pytest.mark.parametrize("where, hit", [(None, True), (["title", "body"], True), (["title", "body", "comments"], True),
                                        (["title"], False), (["body"], False), (["comments"], False)])
def test_a_regex_looks_at_the_cover_only_when_it_covers_both_title_and_body(where, hit):
    rule = _rule(1, "forbidden_regex", {"pattern": "示例禁词", **({"where": where} if where else {})}, severity="soft")
    hits, stats = rulecheck.check([rule], [DRAFT])
    assert [(h["where"], h["what"]) for h in hits] == (
        [("cover", f"建议改: {LABEL}里有不该出现的写法「示例禁词」")] if hit else [])
    assert "timed_out" not in stats


def test_required_phrases_and_length_limits_never_look_at_the_cover():
    d = {"title": "标题", "body": "正文没有那句话。", "cover_text": "封面上有必带话术" + "长" * 200}
    hits, _ = rulecheck.check([_rule(1, "required_phrase", {"any": ["必带话术"]}),
                               _rule(2, "max_len", {"max": 10, "where": "body"}),
                               _rule(3, "max_len", {"max": 5, "where": "title"})], [d])
    assert [h["rule_id"] for h in hits] == ["m-1"], "封面上有那句话不算标题 / 正文带了; 封面多长都不算进字数"
    assert hits[0]["where"] == "title/body"


def test_without_a_cover_the_hits_are_exactly_the_same():
    rules = [_rule(1, "forbidden_word", {"words": ["示例禁词"]}), _rule(2, "forbidden_regex", {"pattern": "禁"}),
             _rule(3, "required_phrase", {"any": ["必带"]})]
    d = {"title": "标题有示例禁词", "body": "正文"}
    assert rulecheck.check(rules, [d]) == rulecheck.check(rules, [{**d, "cover_text": "  "}])


def test_cover_is_not_a_where_a_rule_can_name():
    """record_rule 的 where、validator、Jev 编出来的检查都不认它: PARTS 不动。"""
    assert rulecheck.PARTS == ("title", "body", "tags", "comments")
    with pytest.raises(rulecheck.CheckError):
        rulecheck.normalize_check({"kind": "forbidden_word", "words": ["甲"], "where": ["cover"]})


def test_the_cross_project_check_reads_the_cover_too():
    mine = {"id": "proj-a", "name": "示例项目甲", "brand": "示例品牌甲", "owner_id": ME}
    other = {"id": "proj-b", "name": "示例项目乙", "brand": "示例品牌乙", "owner_id": ME,
             "default_params": json.dumps({"isolation_terms": ["示例专属词"]}, ensure_ascii=False)}
    c = FakeClient(rows={"projects": [mine, other]})
    clean = {"title": "干净的标题", "body": "干净的正文。"}
    assert core._cross_project_shadow(c, "proj-a", ME, [clean], None, set())["flags"] == []
    out = core._cross_project_shadow(c, "proj-a", ME, [{**clean, "cover_text": "封面写了示例专属词"}], None, set())
    assert [f["index"] for f in out["flags"]] == [0] and "示例专属词" in json.dumps(out["flags"], ensure_ascii=False)


# ══════════════════════════════════════════════════════════════════════
# 3 · score_drafts: 存、查、说
# ══════════════════════════════════════════════════════════════════════

def _strip_cover_steps(step: str) -> str:
    return step.replace(" " + core.PLAIN_LAYOUT_COVER_NEXT_STEP, "").replace(" " + core.COVER_NOT_JUDGED_NEXT_STEP, "")


@pytest.mark.parametrize("params", [None, _params_with(BLOCKS), _params_with(TABLE)])
def test_score_drafts_is_unchanged_without_cover_and_adds_only_the_cover_sentences_with_it(params):
    def run(extra: dict):
        c = desk_client(default_params=params)
        out = core.commit_drafts(c, PROJ, [{**d, **extra} for d in distinct_drafts(2, seed=31)], user_id=ME)
        return out, c.rows["batch_metrics"][0]["meta"], c.rows["batches"][0]["params"][core.DELIVERY_PARTS_KEY]

    base, meta0, parts0 = run({})
    blank, meta1, _ = run({"cover_text": "  "})
    assert blank["next_step"] == base["next_step"] and set(blank) == set(base)
    assert (blank.get("delivery") or {}).get("text") == (base.get("delivery") or {}).get("text")
    assert delivery.COVER_FIELD not in meta0 and delivery.COVER_FIELD not in meta1, "0 篇不记"
    assert core.COVER_NOT_JUDGED_NEXT_STEP not in base["next_step"]
    assert core.PLAIN_LAYOUT_COVER_NEXT_STEP not in base["next_step"]
    assert all(delivery.COVER_FIELD not in p for p in parts0["parts"].values())

    cov, meta2, parts2 = run({"cover_text": COVER})
    assert _strip_cover_steps(cov["next_step"]) == base["next_step"], "多的只有那一两句"
    assert cov["next_step"].count(core.COVER_NOT_JUDGED_NEXT_STEP) == 1
    assert (core.PLAIN_LAYOUT_COVER_NEXT_STEP in cov["next_step"]) == (params is None), "默认排法那一句只给没有模板的项目"
    assert meta2[delivery.COVER_FIELD] == 2
    assert [p.get(delivery.COVER_FIELD) for p in parts2["parts"].values()] == [COVER, COVER], "跟着 batch 记的那一份存"
    if params is not None:
        assert cov["delivery"]["text"].count(LABEL) == (2 if "blocks" in params else 1)


@pytest.mark.parametrize("params", [None, _params_with(BLOCKS)])
def test_score_drafts_rule_checks_report_hits_in_the_cover(params):
    c = desk_client(default_params=params, memories=[_rule(1, "forbidden_word", {"words": ["示例禁词"]})])
    drafts = distinct_drafts(2, seed=21)
    drafts[1]["cover_text"] = "封面上有示例禁词"
    out = core.commit_drafts(c, PROJ, drafts, user_id=ME)
    assert [(h["index"], h["where"], h["what"]) for h in out["rule_checks"]] == [
        (1, "cover", f"必须改: {LABEL}里有禁用词「示例禁词」")]
    assert c.rows["batch_metrics"][0]["meta"][delivery.COVER_FIELD] == 1


def test_a_template_less_revision_keeps_the_cover_a_template_revision_passes_it_again():
    # 没有模板: 改稿只传标题正文, 封面文案沿用上一版记的(页面上照样有)
    c = desk_client()
    d = distinct_drafts(1, seed=41)[0]
    first = core.commit_drafts(c, PROJ, [{**d, "cover_text": COVER}], user_id=ME)
    _embed(c)
    second = core.commit_drafts(c, PROJ, [{**d, "body": d["body"] + "后来补了一句。",
                                           "replaces_version_id": first["version_ids"][0]}], user_id=ME)
    assert second["replaced"]
    batch = c.rows["batches"][0]
    new_vid = second["replaced"][0]["version_id"]
    assert batch["params"][core.DELIVERY_PARTS_KEY]["parts"][new_vid][delivery.COVER_FIELD] == COVER
    page = core.view_page_data(c, [batch["id"]], EXP)
    assert [p.get("cover") for p in page["posts"]] == [COVER]

    # 有模板: 不沿用(交付稿要和这次传的一致), 改稿时再传一遍才有
    t = desk_client(default_params=_params_with(BLOCKS))
    d = {**distinct_drafts(1, seed=43)[0], "tags": ["话题"]}
    first = core.commit_drafts(t, PROJ, [{**d, "cover_text": COVER}], user_id=ME)
    assert first["delivery"]["text"].startswith(f"{LABEL}：{COVER}\n【标题】")
    _embed(t)
    dropped = core.commit_drafts(t, PROJ, [{**d, "body": d["body"] + "补一句。",
                                            "replaces_version_id": first["version_ids"][0]}], user_id=ME)
    assert dropped["delivery"]["scope"] == "whole_batch" and LABEL not in dropped["delivery"]["text"]
    _embed(t)
    again = core.commit_drafts(t, PROJ, [{**d, "body": d["body"] + "再补一句。", "cover_text": COVER,
                                          "replaces_version_id": dropped["replaced"][0]["version_id"]}], user_id=ME)
    assert again["delivery"]["text"].startswith(f"{LABEL}：{COVER}\n【标题】")


BAD_COVER = "封面上有示例禁词和示例专属词"


def _revise(first_extra: dict, again_extra: dict):
    """没有模板的项目: 先存一篇, 再改稿重存一次。回 (改稿那次的回包, 那一行 batch_metrics.meta, 新版记的那一份)。"""
    c = desk_client(memories=[_rule(1, "forbidden_word", {"words": ["示例禁词"]})])
    c.rows["projects"].append({"id": "proj-other", "name": "示例项目乙", "brand": "示例品牌乙", "owner_id": ME,
                               "default_params": json.dumps({"isolation_terms": ["示例专属词"]}, ensure_ascii=False)})
    d = distinct_drafts(1, seed=47)[0]
    first = core.commit_drafts(c, PROJ, [{**d, **first_extra}], user_id=ME)
    _embed(c)
    draft = {**d, "body": d["body"] + "后来补了一句。", "replaces_version_id": first["version_ids"][0], **again_extra}
    sent = dict(draft)
    out = core.commit_drafts(c, PROJ, [draft], user_id=ME)
    assert out["replaced"] and draft == sent, "写手传的那份稿子不被改"
    parts = c.rows["batches"][0]["params"][core.DELIVERY_PARTS_KEY]["parts"]
    return out, c.rows["batch_metrics"][-1]["meta"], parts[out["replaced"][0]["version_id"]]


def test_a_template_less_revision_that_keeps_the_cover_still_checks_and_mentions_it():
    """改稿只传标题正文时沿用下来的封面文案, 存档、页面、导出里有, 这次回包也看得见: 查规则、那两句、记数、跨项目检查,
    和把它再传一遍一样。"""
    kept, meta, part = _revise({"cover_text": BAD_COVER}, {})
    assert part[delivery.COVER_FIELD] == BAD_COVER
    assert [(h["index"], h["where"], h["what"]) for h in kept["rule_checks"]] == [
        (0, "cover", f"必须改: {LABEL}里有禁用词「示例禁词」")]
    assert core.PLAIN_LAYOUT_COVER_NEXT_STEP in kept["next_step"] and core.COVER_NOT_JUDGED_NEXT_STEP in kept["next_step"]
    assert meta[delivery.COVER_FIELD] == 1
    assert [f["index"] for f in kept["project_isolation"]["flags"]] == [0]
    passed, meta_p, _ = _revise({"cover_text": BAD_COVER}, {"cover_text": BAD_COVER})
    assert (kept["next_step"], kept["rule_checks"], kept["project_isolation"]) == \
        (passed["next_step"], passed["rule_checks"], passed["project_isolation"]), "沿用的和再传一遍的一样"
    assert meta_p[delivery.COVER_FIELD] == 1


def test_a_revision_without_a_cover_or_clearing_it_is_unchanged():
    plain, meta0, part0 = _revise({}, {})
    cleared, meta1, part1 = _revise({"cover_text": BAD_COVER}, {"cover_text": ""})
    assert delivery.COVER_FIELD not in part0 and part1[delivery.COVER_FIELD] == "", "传了空的就清掉, 不沿用"
    for out, meta in ((plain, meta0), (cleared, meta1)):
        assert "rule_checks" not in out and out["project_isolation"]["flags"] == []
        assert core.PLAIN_LAYOUT_COVER_NEXT_STEP not in out["next_step"]
        assert core.COVER_NOT_JUDGED_NEXT_STEP not in out["next_step"]
        assert delivery.COVER_FIELD not in meta
    assert plain["next_step"] == cleared["next_step"]


# ══════════════════════════════════════════════════════════════════════
# 4 · 排好版的页面
# ══════════════════════════════════════════════════════════════════════

def _page(drafts: list[dict], tpl=None) -> dict:
    return viewpage.build_page("示例项目", tpl, [{"created_at": "2026-12-02T02:00:00+00:00", "drafts": drafts}],
                               expires_at=EXP)


def _drafts() -> list[dict]:
    return [{"title": "示例标题一", "body": "第一段。\n第二段。", "tags": ["话题"],
             "comments": [{"role": "reader", "text": "示例评论"}]},
            {"title": "示例标题二", "body": "只有一段。"}]


@pytest.mark.parametrize("tpl", [None, delivery.validate(TABLE)])
def test_the_page_is_byte_identical_without_cover(tpl):
    html = viewpage.render(_page(_drafts(), tpl), nonce="n0nce")
    blank = viewpage.render(_page([{**d, "cover_text": "  "} for d in _drafts()], tpl), nonce="n0nce")
    assert blank == html
    assert viewpage._COVER_CSS not in html and 'data-kind="cover"' not in html and "cover" not in json.dumps(
        _page(_drafts(), tpl)["posts"])


@pytest.mark.parametrize("tpl", [None, delivery.validate(TABLE)])
def test_the_page_shows_the_cover_above_the_title_with_its_own_copy_button(tpl):
    evil = '<i>大字</i>&"'
    drafts = _drafts()
    drafts[0]["cover_text"] = evil
    html = viewpage.render(_page(drafts, tpl), nonce="n0nce")
    plain = viewpage.render(_page(_drafts(), tpl), nonce="n0nce")
    esc = "&lt;i&gt;大字&lt;/i&gt;&amp;&quot;"
    # 画成一张竖版封面(12-22, TV D-277): 看得见的只有封面上的字, 「封面文案」这个名字在 aria-label 里
    line = f'<p class="cover" role="img" aria-label="{LABEL}：{esc}" data-t="{esc}"></p>'
    assert line in html and html.count('class="cover"') == 1, "只有带了的那篇有这一行"
    assert html.index(line) < html.index("示例标题一<"), "在标题上面"
    assert f'data-kind="cover" data-label="复制" aria-label="复制第1篇的{LABEL}" data-copy="{esc}">复制</button></div>' in html
    assert "<i>" not in html, "转义"
    assert "大字" not in re.sub(r"<[^>]+>", "", html), "字只在属性里(样式画出来), 拖选带不走"
    assert viewpage._COVER_CSS in html
    # 复制笔记 / 复制全部笔记照旧: 每篇那一格和没有封面文案时一样
    copies = re.findall(r'data-kind="post" data-label="复制" aria-label="复制第\d+篇笔记" data-copy="([^"]*)"', html)
    assert copies == re.findall(r'data-kind="post" data-label="复制" aria-label="复制第\d+篇笔记" data-copy="([^"]*)"', plain)
    assert len(copies) == 2
    assert '<button type="button" class="copy" data-kind="all" data-label="复制全部笔记" aria-label="复制全部笔记">' in html


# ══════════════════════════════════════════════════════════════════════
# 5 · check_rules
# ══════════════════════════════════════════════════════════════════════

V = "cccccccc-0000-4000-8000-0000000000e1"
B = "bbbbbbbb-0000-4000-8000-0000000000e1"


def _cr_client(part: dict | None, *, batch_id: str | None = B):
    from tests.test_rule_compile import PROJ as RPROJ
    from tests.test_rule_compile import code_result, jev_sha, make_client, mem, stored
    rule = mem(4, "示例软规则: 标题不用「示例禁词」")
    comp = stored(rule, code_result(rule["id"], jev_sha(rule["content"]),
                                    {"kind": "forbidden_word", "words": ["示例禁词"], "where": ["title"]}))
    item = {"id": "item-e1", "batches": {"project_id": RPROJ}, **({"batch_id": batch_id} if batch_id else {})}
    c = make_client([rule], [comp], versions=[{"id": V, "title": "干净的标题", "body": "干净的正文。" * 20, "items": item}])
    c.rows["batches"] = [{"id": B, "project_id": RPROJ,
                          "params": {core.DELIVERY_PARTS_KEY: {"order": [V], "parts": {V: part or {}}}}}]
    return c, RPROJ


def _reply(out: dict) -> dict:
    return {k: v for k, v in out.items() if k != "elapsed_ms"}


def test_check_rules_reads_the_cover_from_the_batch_and_checks_it():
    from tests.test_rule_compile import ME as RME
    c0, pid = _cr_client({})
    base = core.check_rules(c0, pid, [V], user_id=RME)
    assert base["status"] == "checked" and base["versions"][0]["violations"] == []
    assert core.COVER_NOT_JUDGED_NEXT_STEP not in base["next_step"]

    c1, _ = _cr_client({"cover_text": "封面上有示例禁词"})
    out = core.check_rules(c1, pid, [V], user_id=RME)
    assert [(e["source"], e["what"]) for e in out["versions"][0]["violations"]] == [
        ("code", f"建议改: {LABEL}里有禁用词「示例禁词」")]
    assert out["next_step"].endswith(" " + core.COVER_NOT_JUDGED_NEXT_STEP)

    clean, _ = _cr_client({"cover_text": "干净的封面"})
    got = core.check_rules(clean, pid, [V], user_id=RME)
    assert got["versions"] == base["versions"], "封面干净: 查出来的一样, 只多那一句"
    assert got["next_step"] == base["next_step"] + " " + core.COVER_NOT_JUDGED_NEXT_STEP


def test_check_rules_is_byte_identical_when_the_cover_cannot_be_read(monkeypatch, caplog):
    from tests.test_rule_compile import ME as RME
    c0, pid = _cr_client({})
    base = _reply(core.check_rules(c0, pid, [V], user_id=RME))

    c1, _ = _cr_client({"cover_text": "封面上有示例禁词"})

    def boom(*_a, **_k):
        raise RuntimeError("示例: 读不了")
    monkeypatch.setattr(store, "batch_params", boom)
    with caplog.at_level(logging.WARNING):
        failed = _reply(core.check_rules(c1, pid, [V], user_id=RME))
    assert failed == base, "读不了封面文案: 回包、next_step 一个字不变"
    assert "封面文案没读成" in caplog.text and "示例: 读不了" not in caplog.text

    # 后台的改稿复查收那一份数, 进它那一行 batch_metrics
    seen: dict = {}
    monkeypatch.setattr(core, "_merge_metrics_block", lambda client, row, meta, key, block: seen.update(block))
    core._revision_rule_recheck(c1, pid, RME, [V], "", "row-1", {})
    assert seen["cover_text_read_failed"] is True and seen["status"] == "checked"


def test_check_rules_without_a_known_batch_does_not_read_anything_more():
    from tests.test_rule_compile import ME as RME
    c, pid = _cr_client({"cover_text": "封面上有示例禁词"}, batch_id=None)
    out = core.check_rules(c, pid, [V], user_id=RME)
    assert out["versions"][0]["violations"] == [] and core.COVER_NOT_JUDGED_NEXT_STEP not in out["next_step"]
    assert not any(x["table"] == "batches" for x in c.calls)


def test_the_revision_recheck_counts_the_covers_it_read(monkeypatch):
    from tests.test_rule_compile import ME as RME
    c, pid = _cr_client({"cover_text": "干净的封面"})
    seen: dict = {}
    monkeypatch.setattr(core, "_merge_metrics_block", lambda client, row, meta, key, block: seen.update(block))
    core._revision_rule_recheck(c, pid, RME, [V], "", "row-1", {})
    assert seen[delivery.COVER_FIELD] == 1 and "cover_text_read_failed" not in seen
    plain, _ = _cr_client({})
    seen.clear()
    core._revision_rule_recheck(plain, pid, RME, [V], "", "row-1", {})
    assert delivery.COVER_FIELD not in seen and "cover_text_read_failed" not in seen


# ══════════════════════════════════════════════════════════════════════
# 6 · 导出到飞书
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture()
def fs(monkeypatch):
    """假飞书接上、凭证配上(同 tests/test_export_to_feishu.py 的 fs)。"""
    fake = FakeFeishu()
    monkeypatch.setattr(feishu, "send", fake.send)
    monkeypatch.setattr(feishu, "RETRY_PAUSE_SEC", 0)
    monkeypatch.setenv(fx.ENV_APP_ID, APP_ID)
    monkeypatch.setenv(fx.ENV_APP_SECRET, APP_SECRET)
    return fake


def _cover_db(**kw):
    parts = [dict(p) for p in PARTS]
    parts[0][delivery.COVER_FIELD] = COVER
    return _db(batch_params={"source": "deskcore",
                             core.DELIVERY_PARTS_KEY: {"order": list(VERS), "parts": dict(zip(VERS, parts))}}, **kw)


def test_a_text_cover_column_gets_the_cover_and_drafts_without_it_keep_seven_columns(fs):
    fs.columns[LABEL] = feishu.TYPE_TEXT
    db = _cover_db()
    out = _export(db, batch_id=BATCH)
    assert out["status"] == "exported" and out["created"] == 3 and "cover_not_written" not in out
    assert fs.records[0]["fields"][LABEL] == COVER
    assert fs.records[0]["fields"][CONTENT] == _post(db, 0), "正文那一格不变"
    # 「撰稿人」那一格每行都有(表里缺就建, docs/deskcore.md §3.49), 和封面文案无关
    assert set(fs.records[0]["fields"]) == {CONTENT, *TV_LINEAGE_COLUMNS, fx.WRITER_COLUMN, LABEL}
    assert set(fs.records[1]["fields"]) == {CONTENT, *TV_LINEAGE_COLUMNS, fx.WRITER_COLUMN}, "没带的那篇还是原来那几列"
    assert fs.n("create_field") == 7 and fs.columns[LABEL] == feishu.TYPE_TEXT, "只建缺的稿件 ID 列和「撰稿人」"
    assert LABEL not in out["message"]


def _post(db, k: int) -> str:
    """第 k 篇在交付稿里笔记那一格(没有封面文案时的那一份)。"""
    tpl = delivery.template_of(db.rows["projects"][0])
    return delivery.rows(tpl, [{**PARTS[k], "title": TITLES[k], "body": BODIES[k]}])[0][0]["post"]


def test_without_any_cover_the_rows_are_exactly_the_seven_columns_even_if_the_table_has_the_column(fs):
    fs.columns[LABEL] = feishu.TYPE_TEXT
    out = _export(_db(), batch_id=BATCH)
    assert all(set(r["fields"]) == {CONTENT, *TV_LINEAGE_COLUMNS, fx.WRITER_COLUMN} for r in fs.records), \
        "七列加「撰稿人」(§3.49), 没有封面文案那一格"
    assert not {"cover_not_written", "would_write_cover"} & set(out)


@pytest.mark.parametrize("column, why", [(None, "表里没有这一列"), (feishu.TYPE_DATE, "表里这一列不是文本列")])
def test_no_text_cover_column_still_creates_the_rows_and_says_so_once(fs, column, why):
    if column is not None:
        fs.columns[LABEL] = column
    db = _cover_db()
    out = _export(db, batch_id=BATCH)
    assert out["ok"] is True and out["status"] == "exported" and out["created"] == 3
    assert out["cover_not_written"] == 1
    sentence = f"这 1 篇的{LABEL}没写进飞书（{why}），交付稿和页面里有。"
    assert out["message"].count(sentence) == 1 and out["message"].endswith(sentence)
    assert all(LABEL not in r["fields"] for r in fs.records)
    assert (LABEL in fs.columns) == (column is not None), "不替人建这一列"
    assert out["next_step"] == fx.OK_NEXT_STEP
    for bad in ("加一列", "建一列", "手动", "自己贴"):
        assert bad not in sentence


def test_a_content_column_named_like_the_cover_is_never_overwritten(fs):
    target = {**TARGET, "content_column": LABEL}
    fs.columns = {LABEL: feishu.TYPE_TEXT}
    db = _cover_db(target=target)
    out = _export(db, batch_id=BATCH)
    assert out["status"] == "exported"
    assert fs.records[0]["fields"][LABEL] == _post(db, 0), "正文列写的还是笔记那一格"
    assert out["cover_not_written"] == 1 and "表里这一列是正文列" in out["message"]


@pytest.mark.parametrize("have", [True, False])
def test_dry_run_says_whether_it_would_write_the_cover(fs, have):
    if have:
        fs.columns[LABEL] = feishu.TYPE_TEXT
    out = _export(_cover_db(), batch_id=BATCH, dry_run=True)
    assert out["status"] == "dry_run" and fs.records == [] and "batch_create" not in fs.calls
    assert out["would_write_cover"] is have
    assert ("cover_not_written" in out) is (not have)
    assert (f"会把它写进「{LABEL}」那一列" in out["message"]) is have
    plain = _export(_db(), batch_id=BATCH, dry_run=True)
    assert not {"would_write_cover", "cover_not_written"} & set(plain) and LABEL not in plain["message"]


def test_the_idempotency_key_and_ledger_do_not_depend_on_the_cover(fs):
    fs.columns[LABEL] = feishu.TYPE_TEXT
    with_cover = _cover_db()
    _export(with_cover, batch_id=BATCH)
    token = set(fs.seen_tokens)
    fs.seen_tokens.clear()
    fs.records.clear()
    plain = _db()
    _export(plain, batch_id=BATCH)
    assert fs.seen_tokens == token
    def ledger(db):
        return next(b for b in db.rows["batches"] if b["id"] == BATCH)["params"][fx.LEDGER_KEY]
    assert ledger(with_cover) == ledger(plain), "台账一样(假飞书清空后行号从头编)"


# ══════════════════════════════════════════════════════════════════════
# 7 · 工具说明
# ══════════════════════════════════════════════════════════════════════

def test_the_tool_descriptions_say_what_cover_text_is_and_when_to_pass_it():
    doc = T.score_drafts.__doc__
    for must in ("cover_text", "封面字、封面大字报就是它", "要和标题不一样", "只在用户要、或者项目规则要求时传", "再传一遍"):
        assert must in doc, must
    assert "``cover``" in doc, "rule_checks 的 where 可能是 cover"
    assert "cover_not_written" in T.export_to_feishu.__doc__
    assert "cover" not in (T.record_rule.__doc__ or ""), "record_rule 的 where 不认它"
