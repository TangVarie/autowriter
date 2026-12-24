"""D-233 U8 / W1: 规定页治理摘要(全量计数、核验失败不补零)与个人卡的主题变量。

钉住:
  1. 门槛照旧: 规则池 29 条不生成治理块, 30 条才生成(core.rules_page_data 的 30 条触发条件, 这一页一个字不去碰);
  2. 折叠摘要计全量: duplicate_clusters 的组数、retire_candidates 去重后的候选 ID 数、conflicts 的处数; 明细截断到 12 组 /
     12 处也不改总数; 只有聚类、没有候选时照报聚类;
  3. 12-22(TV D-277)起只在有事时出声: 折叠条上只写不是零的那几项; 成功核验且三项全零的不出那一条, 页尾说明里写「这次查了
     N 条, 没有明显的重复和冲突」; 已达门槛但数据缺失 / 失败的在规则前面写「没核验成」, 缺的那几项一律不当 0 ——
     没核验成和没毛病看着不一样;
  4. _gov_id 的脱敏(只留前 8 位)和 HTML 转义照旧, 特殊字符原样当字;
  5. 治理块是原生 <details class="gov">, 纯服务端渲染: 没有脚本、没有内联样式、没有归档入口、没有写操作、没有越权;
  6. 个人卡: details 下边线 var(--line), textarea 依次 var(--btn-line) / var(--btn) / var(--text), 旧裸色在目标选择器里为 0;
     .gov code 是 1 × 6 px 内距、4 px 圆角、var(--head-bg); 正文 16 / 28、硬约束与软规则的层次不动;
  7. 个人与团队可见范围不变: 团队 29 条 + 写手自己 1 条个人规则, 团队页不生成治理块, 带身份的页生成。
所有文本、编号、项目名都是合成的。
"""

from __future__ import annotations

import json
import re

import pytest

from deskcore import core, ruleaudit, viewpage
from tests.fakes import FakeClient
from tests.test_rules_page_use import EXP, ME, PROJ, client, rule
from tests.test_viewpage import _Doc

WRITER = "44444444-4444-4444-8444-444444444444"          # 写手本人(项目 owner 名下的个人规则只有他看得见)
NONCE = "n0nce"


def _team_page(db) -> dict:
    """不带身份的团队只读页(v2 / v3 令牌那样): 只有团队层的规则。"""
    return core.rules_page_data(db, PROJ, EXP)


def _viewer_page(db, user_id: str = WRITER) -> dict:
    """带身份的页: 团队规则 + 这个人自己的个人规则。"""
    return core.rules_page_data(db, PROJ, EXP, viewer_user_id=user_id)


def _pool(n: int) -> list[dict]:
    """n 条生效中的团队规则(原文两两不像, 不聚类)。"""
    return [rule(1000 + i, f"合成团队规则第{i:03d}条：写清使用场景{i}") for i in range(n)]


def _gov_html(page: dict) -> str:
    """页面里那一块 <details class="gov">…</details> 的原文。"""
    out = viewpage.render_rules(page, NONCE)
    assert "<details class=\"gov\">" in out, "没有治理块"
    start = out.index("<details class=\"gov\">")
    return out[start:out.index("</details>", start) + len("</details>")]


def _no_gov(page: dict) -> str:
    """整页的 HTML, 先看过里面没有那一条。"""
    out = viewpage.render_rules(page, NONCE)
    assert "class=\"gov\"" not in out, "不该有治理块"
    return out


def _summary(block: str) -> str:
    return re.search(r"<summary>(.*?)</summary>", block, flags=re.S).group(1)


def _page_with(gov) -> dict:
    return {"project": "示例项目戊", "rules": [], "comments": [], "baseline": {}, "tags": None,
            "use": {"cap": 12, "days": 30}, "governance": gov}


# ── 1. 门槛: 29 条不生成, 30 条生成 ────────────────────────────────────────────────────────────────

def test_29_active_rules_make_no_governance_block_and_30_do():
    below = _team_page(client(_pool(29)))
    assert "governance" not in below, "低于门槛 core 不带这个键"
    out = _no_gov(below)
    assert viewpage.GOV_UNKNOWN not in out and viewpage.GOV_NOTE not in out

    at = _team_page(client(_pool(30)))
    assert at["governance"]["total"] == 30
    out = _no_gov(at)
    assert viewpage.GOV_NOTE + viewpage.GOV_CLEAN.format(n=30) in out.split("<details class=\"more\">", 1)[1], "查过了、没事: 页尾说一句"
    # 再多一条一模一样的就出声
    dup = _gov_html(_team_page(client(_pool(30) + [rule(1900, "合成团队规则第000条：写清使用场景0")])))
    assert _summary(dup) == "重复 1 组 · 可归档 1 条" and "open" not in _Doc(dup).named("details")[0], "默认关着"


def test_the_threshold_follows_what_the_viewer_sees():
    """团队 29 条 + 写手自己 1 条个人规则: 团队页 29 条(不生成), 带身份的页 30 条(生成)。个人 / 团队可见范围不变。"""
    personal = dict(rule(2000, "合成个人规则：只管我自己写的稿"), layer="personal", user_id=WRITER)
    other = dict(rule(2001, "合成别人的个人规则：不该被我看见"), layer="personal", user_id="55555555-5555-4555-8555-555555555555")
    db = client(_pool(29) + [personal, other])

    team = _team_page(db)
    assert "governance" not in team
    assert all(r.get("layer") == "team" for r in team["rules"])

    seen = _viewer_page(db)
    assert seen["governance"]["total"] == 30, "自己的那条个人规则算数, 别人的那条不算"
    assert "合成个人规则：只管我自己写的稿" in viewpage.render_rules(seen, NONCE)
    assert "合成别人的个人规则" not in viewpage.render_rules(seen, NONCE)
    assert "合成别人的个人规则" not in viewpage.render_rules(team, NONCE)


# ── 2. 摘要计全量(不是展示行) ───────────────────────────────────────────────────────────────────────

def test_summary_counts_every_cluster_candidate_and_conflict_not_the_listed_rows():
    clusters = [{"keep": f"aaaa{i:04d}-1111-2222", "retire": [f"bbbb{i:04d}-3333-4444"]} for i in range(15)]
    # 同一个候选 ID 出现两次只算一条; 明细只列前 12 组 / 12 处
    retire = [f"bbbb{i:04d}-3333-4444" for i in range(15)] + ["bbbb0000-3333-4444"]
    conflicts = [{"type": "max_len_conflict", "rule_ids": [f"aaaa{i:04d}-1111-2222", f"cccc{i:04d}-5555-6666"],
                  "detail": f"标题字数上限不一致({18 + i} vs {25 + i})"} for i in range(13)]
    block = _gov_html(_page_with({"total": 70, "duplicate_clusters": clusters, "retire_candidates": retire,
                                  "conflicts": conflicts}))
    assert _summary(block) == "疑似冲突 13 处 · 重复 15 组 · 可归档 15 条"
    doc = _Doc(block)
    assert len(doc.named("li")) == 12 + 1 + 12 + 1, "明细各只列前 12 条, 各多一行说还有几条"
    assert viewpage.GOV_MORE_CLUSTERS.format(n=3) in block and viewpage.GOV_MORE_CONFLICTS.format(n=1) in block


def test_a_cluster_without_candidates_is_still_reported():
    block = _gov_html(_page_with({"total": 44, "duplicate_clusters": [{"keep": "aaaaaaaa-1111", "retire": []}],
                                  "retire_candidates": [], "conflicts": []}))
    assert _summary(block) == "重复 1 组", "是零的那两项不写"
    assert "<li>保留 <code>aaaaaaaa</code></li>" in block


def test_only_conflicts_says_so_and_lists_them():
    block = _gov_html(_page_with({"total": 31, "duplicate_clusters": [], "retire_candidates": [],
                                  "conflicts": [{"type": "required_vs_forbidden", "rule_ids": ["aaaaaaaa-1", "bbbbbbbb-2"],
                                                 "detail": "必含词与禁用词互相冲突"}]}))
    assert _summary(block) == "疑似冲突 1 处" and "必含词与禁用词互相冲突" in block and "重复" not in block


def test_the_rows_quote_the_rule_when_it_is_on_this_page():
    """编号后面跟着那条规则开头几个字(只用这一页上本来就有的), 不用拿编号去下面找; 断在半截的带省略号。"""
    long = "合成规则：标题不超过二十个字, 正文不超过 500 字, 写不下就少写一点"
    page = dict(_page_with({"total": 30, "duplicate_clusters": [{"keep": "aaaaaaaa-1111", "retire": ["bbbbbbbb-2222"]}],
                            "retire_candidates": ["bbbbbbbb-2222"], "conflicts": []}),
                rules=[{"content": long, "state": "生效中", "severity": "soft", "scope": "project",
                        "copy": "停用这条规则(编号 aaaaaaaa): 「合成」"}])
    block = _gov_html(page)
    assert f"<li>保留 <code>aaaaaaaa</code>「{long[:24]}…」，可归档 <code>bbbbbbbb</code></li>" in block


def test_all_zero_after_a_successful_audit_is_silent_above_the_rules_and_says_so_in_the_notes():
    out = _no_gov(_page_with({"total": 30, "duplicate_clusters": [], "retire_candidates": [], "conflicts": []}))
    above, notes = out.split("<details class=\"more\">", 1)
    assert "这次查了 30 条, 没有明显的重复和冲突。" in notes and viewpage.GOV_UNKNOWN not in out
    assert "冲突" not in above.split("<main", 1)[1] and " 0 组" not in out and " 0 条" not in out and " 0 处" not in out


def test_a_real_pool_of_30_without_duplicates_reads_the_same_way():
    """真跑一次 ruleaudit: 30 条互不像的规则 → 三项全零。"""
    gov = ruleaudit.audit_rules(_pool(30))
    assert gov["total"] == 30 and not gov["duplicate_clusters"] and not gov["retire_candidates"] and not gov["conflicts"]
    assert viewpage.GOV_CLEAN.format(n=30) in _no_gov(_page_with(gov))


# ── 3. 已达门槛但数据缺失 / 失败: 暂无法核验, 不补零 ──────────────────────────────────────────────────

@pytest.mark.parametrize("gov", [
    {"total": 30},                                                       # 三项都缺
    {"total": 30, "duplicate_clusters": [], "retire_candidates": []},    # 缺 conflicts
    {"total": 30, "duplicate_clusters": [], "conflicts": []},            # 缺 retire_candidates
    {"total": "30", "duplicate_clusters": [], "retire_candidates": [], "conflicts": []},      # total 不是数
    {"total": 30, "duplicate_clusters": "没有读出来", "retire_candidates": [], "conflicts": []},
    {"total": 30, "duplicate_clusters": ["不是一条组"], "retire_candidates": [], "conflicts": []},
    {"total": 30, "duplicate_clusters": [], "retire_candidates": [1], "conflicts": []},
    {"total": 30, "duplicate_clusters": [], "retire_candidates": [], "conflicts": [{"type": "x"}, "不是一条冲突"]},
    {"error": "规则池治理建议算不出来"}, {"unavailable": True}, {"failed": True},
    {"ok": False, "total": 30, "duplicate_clusters": [], "retire_candidates": [], "conflicts": []},
    {"status": "error", "total": 30, "duplicate_clusters": [], "retire_candidates": [], "conflicts": []},
])
def test_missing_or_failed_data_says_it_cannot_be_verified_and_never_fills_zeros(gov):
    out = _no_gov(_page_with(gov))
    assert f"<p class=\"note\">{viewpage.GOV_UNKNOWN}</p>" in out.split("<section", 1)[0], "在第一块规则前面, 标黄"
    for zero in (" 0 组", " 0 条", " 0 处", "没有明显的重复和冲突"):
        assert zero not in out, zero


def test_an_audit_that_raises_at_the_threshold_says_it_cannot_be_verified(monkeypatch):
    """D-235: 规则池 >= 30 条、ruleaudit.audit_rules 抛错时, core 带核验失败的形状, 页面写「没核验成」——
    原来不带键, 页面一个字不出, 和「规则池健康、不用治理」看起来一样。低于门槛照旧不带键、不调分析。"""
    calls = []

    def boom(rows):
        calls.append(len(rows))
        raise RuntimeError("合成的分析失败")
    monkeypatch.setattr(ruleaudit, "audit_rules", boom)
    at = _team_page(client(_pool(30)))
    assert calls == [30] and at["governance"] == {"status": "unavailable"}
    out = _no_gov(at)
    assert f"<p class=\"note\">{viewpage.GOV_UNKNOWN}</p>" in out
    for zero in (" 0 组", " 0 条", " 0 处", "没有明显的重复和冲突"):
        assert zero not in out, zero
    below = _team_page(client(_pool(29)))
    assert "governance" not in below and calls == [30]


def test_no_governance_key_still_renders_nothing():
    """门槛没到(core 不带这个键)或者给的是 None: 一个字都不出, 和改前一样。"""
    for page in (_page_with(None), {k: v for k, v in _page_with(None).items() if k != "governance"}):
        out = _no_gov(page)
        assert viewpage.GOV_UNKNOWN not in out and viewpage.GOV_NOTE not in out


# ── 4. 脱敏与转义 ─────────────────────────────────────────────────────────────────────────────────

def test_ids_stay_masked_and_every_word_is_escaped():
    evil = '<script>alert(1)</script>"><img src=x onerror=alert(2)>'
    gov = {"total": 33,
           "duplicate_clusters": [{"keep": "aaaaaaaa-1111-2222-3333", "retire": ["bbbbbbbb-2222-3333-4444", evil]}],
           "retire_candidates": ["bbbbbbbb-2222-3333-4444"],
           "conflicts": [{"type": evil, "rule_ids": ["aaaaaaaa-1111-2222-3333", evil],
                          "detail": evil + "「已经转义过的&amp;」"}]}
    out = viewpage.render_rules(_page_with(gov), NONCE)
    block = _gov_html(_page_with(gov))
    doc = _Doc(block)
    for tag in ("script", "img", "a", "form", "button", "input"):
        assert not doc.named(tag), tag
    assert not any(k.startswith("on") for _t, a in doc.tags for k in a)
    assert "aaaaaaaa-1111-2222-3333" not in out and "bbbbbbbb-2222-3333-4444" not in out, "编号只留前 8 位"
    assert "<code>aaaaaaaa</code>" in block and "<code>bbbbbbbb</code>、<code>" in block
    assert "<script>alert(1)</script>" not in out and "<img src=x" not in out
    words = "".join(text for tag, text in doc.text if tag not in ("style", "script", "title"))
    assert "<script>alert(1)</script>" in words and "「已经转义过的&amp;」" in words, "原样当字显示, 不二次解码"
    assert "规则间存在约束冲突（" in words, "认不出的 type 不原样显示, 写固定的回退说明; 明细照样转义后当字显示"
    assert viewpage._gov_id("aaaaaaaa-1111-2222") == "aaaaaaaa" and viewpage._gov_id(evil).startswith("&lt;scri")


def test_conflict_rows_say_what_clashes_in_chinese_not_internal_codes():
    """D-235: 冲突那一行写 ruleaudit 给 CLI 定的固定中文说明, 不露 type 代号; 明细开头的部位代号换成中文。"""
    conflicts = [{"type": "max_len_conflict", "rule_ids": ["aaaaaaaa-1", "bbbbbbbb-2"],
                  "detail": "body 上限 500 小于另一条的下限 800, 不可能同时满足"},
                 {"type": "required_vs_forbidden", "rule_ids": ["cccccccc-3", "dddddddd-4"],
                  "detail": "「合成词」含禁用词「合成」"},
                 {"type": "question_reverse", "rule_ids": ["eeeeeeee-5", "ffffffff-6"], "detail": "问法相近"},
                 {"type": "hard_soft_masking", "rule_ids": ["aaaaaaaa-7", "bbbbbbbb-8"],
                  "detail": "「合成词」含禁用词「合成」; title 上限 18 小于另一条的下限 20, 不可能同时满足"}]
    block = _gov_html(_page_with({"total": 35, "duplicate_clusters": [], "retire_candidates": [],
                                  "conflicts": conflicts}))
    words = "".join(text for _tag, text in _Doc(block).text)
    for code, desc in ruleaudit.CONFLICT_DESCRIPTIONS.items():
        assert code not in block, code
        assert desc in words, desc
    assert "正文上限 500 小于另一条的下限 800" in words and "标题上限 18 小于另一条的下限 20" in words
    assert "body " not in words and "title " not in words
    assert "「合成词」含禁用词「合成」" in words, "别的明细原样"
    assert len(_Doc(block).named("code")) == 2 * len(conflicts), "只有编号还在 <code> 里, 一个编号一格"


# ── 5. 只读、纯服务端渲染、无越权 ───────────────────────────────────────────────────────────────────

def test_the_block_is_server_rendered_read_only_markup():
    gov = {"total": 40, "duplicate_clusters": [{"keep": "aaaaaaaa-1111", "retire": ["bbbbbbbb-2222"]}],
           "retire_candidates": ["bbbbbbbb-2222"],
           "conflicts": [{"type": "max_len_conflict", "rule_ids": ["aaaaaaaa-1111"], "detail": "标题字数上限不一致"}]}
    out = viewpage.render_rules(_page_with(gov), NONCE)
    block = _gov_html(_page_with(gov))
    doc = _Doc(block)
    assert [a for t, a in doc.tags if t == "details"] == [{"class": "gov"}], "原生 details, 没有 open / 别的属性"
    for tag in ("script", "form", "button", "input", "textarea", "select", "a", "img", "iframe", "object", "embed"):
        assert not doc.named(tag), tag
    assert not any(k in ("style", "href", "src", "action", "method") or k.startswith("on")
                   for _t, a in doc.tags for k in a), "没有内联样式、没有入口"
    assert out.count("<script") == 0 and out.count("<style") == 1, "整页照旧没有脚本"
    for entry in ("归档入口", "一键归档", "现在归档", "去归档", "提交"):
        assert entry not in block, entry
    assert "http://" not in out and "https://" not in out and "url(" not in out


def test_reading_the_page_never_writes_and_never_reaches_beyond_the_project():
    db = client(_pool(30) + [dict(rule(3000, "合成个人规则"), layer="personal", user_id=WRITER)])
    _viewer_page(db)
    assert db.calls, "确实读了库"
    assert {c["op"] for c in db.calls} == {"select"}, "只有 select"
    assert db.rpc_calls == [], "不调任何函数"
    assert {c["table"] for c in db.calls} <= {"projects", "memories", "rule_compiles", "rule_edits", "tv_project_map",
                                              "versions", "truth_vault.note_feature_answers", "project_context",
                                              "context_cards", "context_card_versions", "teams", "team_members"}


# ── 6. 个人卡变量、.gov code、层次 ───────────────────────────────────────────────────────────────────

def _card_page() -> dict:
    return {"project": "示例项目戊", "rules": [], "comments": [], "baseline": {}, "tags": None,
            "use": {"cap": 12, "days": 30}, "governance": {"total": 30, "duplicate_clusters": [],
                                                           "retire_candidates": [], "conflicts": []},
            "edit": {"result": None, "mute_until": None},
            "card": {"stamp": "s1", "version": 3, "max_text": 60, "remaining": 4, "stale": [], "extras": [],
                     "rows": [{"key": "tone", "label": "口吻", "text": "平实", "cap": 60, "choices": (),
                               "off": False, "changed": False, "locked": True}]}}


def _css(out: str) -> str:
    return out.split("<style", 1)[1].split("</style>", 1)[0]


def _rule_of(css: str, selector: str) -> str:
    found = re.findall(re.escape(selector) + r"\s*\{([^}]*)\}", css)
    assert len(found) == 1, (selector, found)
    return found[0]


def test_the_personal_card_editor_reads_in_both_themes():
    out = viewpage.render_rules(_card_page(), NONCE)
    css = _css(out)
    details = _rule_of(css, ".writer-card details")
    assert "border-bottom:1px solid var(--line)" in details
    assert not re.search(r"#[0-9a-fA-F]{3,8}", details), "旧裸色在目标选择器里为 0"
    area = _rule_of(css, ".writer-card textarea")
    assert "border:1px solid var(--btn-line)" in area and "background:var(--btn)" in area and "color:var(--text)" in area
    assert not re.search(r"#[0-9a-fA-F]{3,8}", area), "旧裸色在目标选择器里为 0"
    # 深浅两套变量都真的存在(写错名字就成了没定义的颜色)
    for name in ("--line:", "--btn-line:", "--btn:", "--text:", "--head-bg:"):
        assert css.count(name) >= 2, name
    assert "@media (prefers-color-scheme:dark)" in css
    # 编辑框照旧可读: 有内距、有圆角、能拉高
    assert "padding:.6rem" in area and "border-radius:var(--radius-control)" in area and "resize:vertical" in area
    assert "<textarea" in out, "个人卡的编辑框还在"


def test_the_code_chip_in_the_governance_block_has_the_specified_metrics():
    css = _css(viewpage.render_rules(_card_page(), NONCE))
    code = _rule_of(css, ".gov code")
    assert "padding:1px 6px" in code and "border-radius:calc(var(--radius-control) - 4px)" in code and "background:var(--head-bg)" in code
    assert not re.search(r"#[0-9a-fA-F]{3,8}", code)


def test_the_page_keeps_its_body_type_and_the_hard_soft_layers():
    out = viewpage.render_rules(_card_page(), NONCE)
    css = _css(out)
    assert re.search(r"body\{[^}]*font:16px/1\.75", css), "长正文 16 / 28 不动"
    plain = viewpage.render_rules({**{k: v for k, v in _card_page().items() if k not in ("edit", "card")}}, NONCE)
    one = {"content": "合成规则", "state": "生效中", "scope": "project"}
    layers = _css(viewpage.render_rules({**_card_page(), "rules": [dict(one, severity="soft"), dict(one, severity="hard")]}, NONCE))
    both = viewpage.render_rules({**_card_page(), "rules": [dict(one, severity="soft"), dict(one, severity="hard")]}, NONCE)
    assert both.index("<h2>硬约束") < both.index("<h2>软规则"), "硬约束在前"
    # 轻重不靠标题下面的一句话, 靠样子: 硬约束字大一号、加粗, 软规则没有(2026-12-24 起不画左边那道红: 红留给出错)
    hard = _rule_of(layers, ".hard .body")
    assert "font-size:18px" in hard and "font-weight:700" in hard
    assert "<section class=\"blk hard" in both and "<section class=\"blk soft" in both and ".soft " not in layers
    assert "硬约束是不能违反的要求" in plain and "软规则是调性和习惯上的偏好" in plain, "两种各是什么意思, 页尾说一次"
    assert not re.search(r"\.writer-card details\s*\{", _css(plain)), "只有带个人卡的页才多这一段样式"
