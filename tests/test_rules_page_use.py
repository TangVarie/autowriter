"""「本项目的规定」那一页每条规则下面的「用没用上」(2026-12-09; docs/deskcore.md §3.46 末尾那段)。

钉住:
  1. 下一批会不会带上: 和写稿时真带的是同一份 —— 一类(通用 / 本项目)超过上限(默认 18)时, 页面上「下一批会带上」的那几条
     正好是简报 P1 里的那几条, 「现在挤不进去」的简报里一条都没有; 7 天内新记的照样排在前面(不是页面自己另排一份);
     另一个方向的软规则标「只管另一种贴」(简报 P1 末尾那一截里有), 超了那一截上限的标「只管另一种贴, 现在挤不进去」;
     硬约束每批都带; 试用的「现在不生效」, 停着的只说到期之前的批次不带; 页面顶上说一次「按这批写什么还会再筛一道, 这里没算」
     (还说清筛了会怎样: 不相干的拿掉、挤不进去的可能补上、打法定了方向的分到另一截); 「生效中」那句说明不再说每次都带着;
  2. 近 30 天(北京日)查了几篇、守住几篇: 读 TV 账本里 check_rules 写下的规则题答案; 一篇改过几版的按判出了结果的最新一版算
     (Jev 一道题都没判出来的那一版不算查过, 同 check_rules 的「没判完」; 那一版判完了、只是这条的题没判出来的算查了、不算守住);
     拿不准的算查了、不算守住; 查了但一篇都没守住的写 0;
     30 天以前的、别的项目的、原文改过之前那些题的答案不算; 同一题有几行时最后判的那一行算, 不看抽取器的名字怎么排;
     规则题只是这条的一部分(另有代码查的、编译时没全装进题、有只问评论的题)时守住几篇后面说只算了哪部分;
     代码查的(编出来的 code、人手设的 check)、只问评论 / 话题的、查不了的、还没编出题的、编不了的、撤了代码检查的、编出来
     用不了的、试用 / 停着的、项目没接查稿的写「这条查不到」并说是哪种, 不写 0;
  3. 一共被记过几次: memories.frequency;
  4. 读挂了、慢了只有受影响的那几项写「这次没读到」, 页面照出(过路由也是 200), 不等过截止(路由从请求开始算的那个);
     只读这个项目自己的稿子和它们的答案(owner 别的项目的稿子再多也不读、不占行数上限); 读的次数和规则条数无关; 只读;
  5. 所有项目通用的规则写「所有项目通用, 要改找负责人」; 「项目总要求」那一块改了名;
  6. 12-09 自查留下的五条疑点: 真跑 check_rules(假 Jev 照 write=true 落账本), 页面数的和 check_rules 自己数的对得上;
     疑点 2(check_rules 没等到回包、Jev 后来照样判完落了账本)页面照账本数, 同后台补查(当它查过了、不再查)。
  7. 2026-12-13(WD-3) 先看到规则本身: 页头下面只有一句「每条下面写着: …」(天数跟着页面数据); 状态和「用没用上」的两段长
     说明一字不少, 收进两块规则后面一个默认关着的 <details>(第一条规则总在它们前面); 两块规则的小字只留短的那半句。
规则原文、题目、稿子、编号全是合成的。
"""
from __future__ import annotations

import html
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
import requests

import config
from deskcore import core, rulecompile, store, viewpage
from tests.fakes import FakeClient
from tests.test_rule_compile import (Q_BODY, Q_COMMENT, Q_COMMENT_2, _questions_result, _Resp, code_result, jev_sha, mid,
                                     stored)
from tests.test_rules_page import GOOD, _rules_token, db, http, linked  # noqa: F401 — 路由那几个夹具
from tests.test_viewpage import _Doc

ME = "33333333-3333-4333-8333-333333333333"
PROJ = "aaaaaaaa-0000-4000-8000-0000000000e1"           # 示例项目丙(产品向)
PROJ_ELSE = "aaaaaaaa-0000-4000-8000-0000000000e2"      # 同一个 owner 的另一个项目: global 规则在那边也查
TV = "DEMO_phase9"
EXP = 1_800_000_000
NOW = datetime(2026, 12, 9, 4, 0, tzinfo=timezone.utc)  # 北京 12-09 12:00
SINCE = datetime(2026, 11, 9, 16, 0, tzinfo=timezone.utc)   # 往前第 29 天(11-10)的北京零点
CAP = 18


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)
    monkeypatch.setattr(config, "MAX_INJECTED_MEMORIES_PER_SCOPE", CAP)       # 默认值; 不受跑测试的机器上的环境变量影响
    monkeypatch.setattr(core, "_utcnow", lambda: NOW)
    monkeypatch.setattr(config, "JUDGE_URL", "http://judge.invalid")           # 接上了判定服务(假的地址, 这里不发请求)
    monkeypatch.setattr(config, "JUDGE_API_KEY", "k-test-only")


def rule(i: int, content: str, *, severity: str = "soft", scope: str = "project", applicability: str | None = None,
         status: str = "confirmed", created_at: str | None = None, frequency: int = 1, muted_until: str | None = None,
         rule_kind: str | None = None, rule_payload=None) -> dict:
    return {"id": mid(i), "content": content, "severity": severity, "scope": scope,
            "project_id": PROJ if scope == "project" else None, "user_id": ME, "status": status, "memory_type": "rule",
            "muted_until": muted_until, "rule_kind": rule_kind, "rule_payload": rule_payload,
            "created_at": created_at or f"2026-10-{(i % 28) + 1:02d}T00:00:00+00:00", "frequency": frequency,
            "applicability": applicability, "source_feedback": None}


def client(rules, *, compiles=(), answers=(), versions=(), maps=True, make=FakeClient, **kw) -> FakeClient:
    proj = {"id": PROJ, "name": "示例项目丙-产品向", "brand": "示例牌", "owner_id": ME, "calibration_notes": "",
            "tactics": "[]", "custom_roles": [], "system_prompt": "示例总要求第一句。\n第二句。"}
    return make(**kw, rows={
        "projects": [proj, {**proj, "id": PROJ_ELSE, "name": "示例项目丁"}],
        "memories": list(rules),
        "rule_compiles": list(compiles),
        "tv_project_map": [{"tv_project_id": TV, "project_id": PROJ, "ingest_target": True}] if maps else [],
        "versions": list(versions),
        "truth_vault.note_feature_answers": list(answers),
    })


def page(db) -> dict:
    return core.rules_page_data(db, PROJ, EXP)


def uses(db) -> dict[str, dict]:
    return {r["content"]: r["use"] for r in page(db)["rules"]}


def words(db) -> str:
    out = viewpage.render_rules(page(db), "n0nce")
    return "\n".join(text for tag, text in _Doc(out).text if tag not in ("style", "script", "title"))


def _row(db, content: str) -> str:
    """那条规则那一行的 HTML。"""
    out = viewpage.render_rules(page(db), "n0nce")
    (got,) = [x for x in re.findall(r"<article class=\"rule.*?</article>", out, re.S)
              if f"<span class=\"body\">{viewpage._e(content)}</span>" in x]
    return got


def use_line(db, content: str) -> str:
    """那条规则点开之后「用没用上」那一整句。右边那一格的 title 是同一句里说查稿的那一截(12-22, TV D-277)。"""
    row = _row(db, content)
    line = html.unescape(re.search(r"<p class=\"use\">(.*?)</p>", row, re.S).group(1))
    assert html.unescape(re.search(r"<p class=\"met[^>]*title=\"([^\"]*)\"", row).group(1)) in line
    return line


def cell(db, content: str) -> tuple[str, bool]:
    """右边那一格看得见的字、是不是标黄(没读到)。"""
    got = re.search(r"<p class=\"(met[^\"]*)\"[^>]*>(.*?)</p>", _row(db, content), re.S)
    return re.sub(r"<[^>]+>", "", got.group(2)), " un" in got.group(1)


def chips(db, content: str) -> list[str]:
    return re.findall(r"<span class=\"chip[^>]*>([^<]*)</span>", _row(db, content).split("</summary>", 1)[0])


# ── 1. 下一批会不会带上 ─────────────────────────────────────────────────────────────────────────────

def _crowded() -> list[dict]:
    """每一类都超过上限: 本项目的软规则 24 条旧的 + 2 条 7 天内新记的, 名下通用的 20 条, 另一个方向(流量向)的 20 条。"""
    recent = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()   # 排序看的是真的现在(db._rank_memories_for_injection)
    rows = [rule(1, "规则甲：标题不超过 20 字", severity="hard"),
            rule(2, "规则乙：只管流量贴的硬约束", severity="hard", applicability="流量向"),
            rule(3, "规则丙：所有项目都不写医疗功效", severity="hard", scope="global")]
    rows += [rule(100 + k, f"本项目软规则{k:03d}号", frequency=k % 5 + 1, created_at=f"2026-10-{k % 28 + 1:02d}T0{k % 10}:00:00+00:00")
             for k in range(24)]
    rows += [rule(200 + k, f"刚记下的软规则{k:03d}号", created_at=recent) for k in range(2)]
    rows += [rule(300 + k, f"通用软规则{k:03d}号", scope="global", frequency=k % 3 + 1) for k in range(20)]
    rows += [rule(400 + k, f"流量向软规则{k:03d}号", applicability="流量向", frequency=k % 4 + 1) for k in range(20)]
    rows += [rule(500, "试用档的软规则", status="candidate"),
             rule(501, "停着的软规则", muted_until="2099-01-05T00:00:00+00:00")]
    return rows


def test_next_batch_is_exactly_what_the_brief_carries_when_a_category_is_over_the_cap():
    db = client(_crowded())
    got = {c: u["next"] for c, u in uses(db).items()}
    brief = core.build_writing_brief(db, PROJ, user_id=ME)
    p0, p1 = brief["p0"], brief["p1"]
    cut = p1.find("[只管卡上写着")                                          # 另一个方向那一截(OTHER_DIRECTION_BLOCK)
    assert cut > 0
    main, other = p1[:cut], p1[cut:]
    hard = {r["content"] for r in _crowded() if r["severity"] == "hard"}
    for content, nxt in got.items():
        if content in hard:
            assert nxt == "carried" and content in p0, content
        elif nxt == "carried":
            assert content in main, content
        elif nxt == "other":
            assert content in other and content not in main, content
        else:
            assert nxt in ("squeezed", "other_squeezed", "off", "muted") and content not in p0 + p1, content
    # 每一类真的超了: 本项目的、通用的各带满 18 条, 剩下的挤不进去; 另一个方向那一截也满 18 条
    by = lambda prefix, code: sorted(c for c, n in got.items() if c.startswith(prefix) and n == code)   # noqa: E731
    assert len(by("本项目软规则", "carried")) + len(by("刚记下的软规则", "carried")) == CAP
    assert len(by("本项目软规则", "squeezed")) == 24 + 2 - CAP
    assert len(by("通用软规则", "carried")) == CAP and len(by("通用软规则", "squeezed")) == 2
    assert len(by("流量向软规则", "other")) == CAP and len(by("流量向软规则", "other_squeezed")) == 2
    assert by("刚记下的软规则", "carried") == ["刚记下的软规则000号", "刚记下的软规则001号"], "7 天内新记的不被老的挤掉"
    assert got["试用档的软规则"] == "off" and got["停着的软规则"] == "muted"
    assert got["规则乙：只管流量贴的硬约束"] == "carried", "硬约束每批都带, 标了另一个方向的也带"
    # 简报自己的计数也对得上
    assert brief["counts"]["soft_rules"] == sum(1 for n in got.values() if n == "carried") - len(hard)
    assert brief["counts"]["soft_rules_for_other_layers"] == CAP
    assert brief["counts"]["soft_rules_cap_per_scope"] == CAP == page(db)["use"]["cap"]


def test_the_page_says_it_in_words_and_says_once_what_is_not_counted():
    db = client(_crowded())
    w = words(db)
    assert w.count("还会再筛一道, 这里没算") == 1 and "按这批写什么(打法、题目)还会再筛一道" in w
    assert "挤不进去的可能因此补上" in w and "另一个方向的会分到「只管另一种贴」" in w, "说清再筛一道会怎样"
    assert f"各最多 {CAP} 条" in w
    assert use_line(db, "规则甲：标题不超过 20 字").startswith("下一批会带上; ")
    assert use_line(db, "试用档的软规则").startswith("现在不生效, 下一批不带; ")
    codes = {c: u["next"] for c, u in uses(db).items()}
    squeezed = next(c for c, n in codes.items() if n == "squeezed")
    other = next(c for c, n in codes.items() if n == "other")
    other_out = next(c for c, n in codes.items() if n == "other_squeezed")
    assert use_line(db, squeezed).startswith("现在挤不进去; ")
    assert use_line(db, other).startswith("只管另一种贴; "), "另一个方向的不算没用"
    assert use_line(db, other_out).startswith("只管另一种贴, 现在挤不进去; ")
    assert use_line(db, "停着的软规则").startswith("现在停着, 到期之前的批次不带; ")
    # 不用点开就看得见的: 挤不进去的有小标签, 会带上的什么都不标, 只管另一种贴的写管哪种, 停着的写到哪天
    assert chips(db, "规则甲：标题不超过 20 字") == [] and chips(db, squeezed) == ["挤不进下一批"]
    assert chips(db, other) == ["只管流量向"] and chips(db, other_out) == ["只管流量向", "挤不进下一批"]
    assert chips(db, "停着的软规则") == ["停到 1 月 5 日"] and chips(db, "试用档的软规则") == ["试用"]
    assert "这个项目不用" not in w, "方向不符的那句说明不再说成不用"
    # 「生效中」那句说明和「现在挤不进去」不打架; 方向不符的硬约束照守没标贴型的稿
    assert "生效中: 每次" not in w and "多了排不进上限的那几条标着「挤不进下一批」" in w
    assert "是硬约束的, 卡上没写是哪种贴的稿也照守" in w
    assert use_line(db, "规则乙：只管流量贴的硬约束").startswith("下一批会带上; ")


def test_a_mute_that_ends_soon_is_not_promised_away_from_the_next_batch():
    soon = (datetime.now(timezone.utc) + timedelta(minutes=3)).isoformat()
    db = client([rule(1, "规则甲：标题不超过 20 字", muted_until=soon),
                 rule(2, "规则乙：试用又停着", status="candidate", muted_until=soon)])
    assert use_line(db, "规则甲：标题不超过 20 字").startswith("现在停着, 到期之前的批次不带; ")
    assert use_line(db, "规则乙：试用又停着").startswith("现在不生效, 下一批不带; "), "试用的没升档之前哪一批都不带"
    assert "下一批不带" not in use_line(db, "规则甲：标题不超过 20 字")


def test_the_brief_and_the_page_call_the_same_selector(monkeypatch):
    """两处都走 core.select_soft_rules: 把它换掉, 两边一起变。"""
    calls = []
    real = core.select_soft_rules

    def spy(soft, **kw):
        calls.append(kw.get("soft_ctx", ""))
        return real(soft, **kw)
    monkeypatch.setattr(core, "select_soft_rules", spy)
    db = client(_crowded())
    page(db)
    core.build_writing_brief(db, PROJ, user_id=ME, brief={"draft_topic": "示例题目"})
    assert calls == ["", "示例题目"], "页面不带这批写什么(相关性那道不过), 简报带"


# ── 2. 近 30 天查了几篇、守住几篇 ─────────────────────────────────────────────────────────────────────

Q_TITLE = {"ask": "标题有没有超过二十个字？", "pass_if": "否", "scope": "title"}
Q_LASTS = {"ask": "正文有没有写出持续了多久？", "pass_if": "是", "scope": "body"}

R_A = rule(11, "规则甲：标题不超过 20 字, 正文不写虚构的示例宣称")
R_B = rule(12, "规则乙：正文写出持续了多久", severity="hard")
R_CODE = rule(13, "规则丙：标题不用示例禁词")
R_HAND = rule(14, "规则丁：正文不用人设禁词", severity="hard", rule_kind="forbidden_word",
              rule_payload={"words": ["人设禁词"], "where": ["body"]})
R_COMMENT = rule(15, "评论区：每条评论都带上示例牌")
R_PROCESS = rule(16, "规则戊：交付文件按日期命名")
R_NEW = rule(17, "规则己：刚记下还没编")
R_EDITED = rule(18, "规则庚：改过字的新原文")
R_GLOBAL = rule(19, "规则辛：所有项目都不写疗效", scope="global", severity="hard", frequency=3)
R_QUIET = rule(20, "规则壬：编好了题但这一个月没有稿子查过")

def _sha(r):
    return jev_sha(r["content"], r.get("applicability"))


RES_A = _questions_result(R_A["id"], _sha(R_A), Q_BODY, Q_TITLE)
RES_B = _questions_result(R_B["id"], _sha(R_B), Q_LASTS)
RES_EDITED_OLD = _questions_result(R_EDITED["id"], jev_sha("规则庚：改字之前的旧原文"), Q_BODY)
RES_GLOBAL = _questions_result(R_GLOBAL["id"], _sha(R_GLOBAL), Q_BODY)
RES_QUIET = _questions_result(R_QUIET["id"], _sha(R_QUIET), Q_BODY)
QA1, QA2 = (q["qid"] for q in RES_A["questions"])
QB = RES_B["questions"][0]["qid"]
Q_OLD = RES_EDITED_OLD["questions"][0]["qid"]
QG = RES_GLOBAL["questions"][0]["qid"]


def _compiles():
    return [stored(R_A, RES_A), stored(R_B, RES_B),
            stored(R_CODE, code_result(R_CODE["id"], _sha(R_CODE), {"kind": "forbidden_word", "words": ["示例禁词"],
                                                                     "where": ["title"]})),
            stored(R_COMMENT, _questions_result(R_COMMENT["id"], _sha(R_COMMENT), Q_COMMENT, Q_COMMENT_2)),
            stored(R_PROCESS, {"id": R_PROCESS["id"], "sha": _sha(R_PROCESS), "verdict": "not_checkable", "code": None,
                               "questions": [], "coverage": None, "uncovered": "", "why": "交付"}),
            {**stored(R_EDITED, RES_EDITED_OLD), "sha": RES_EDITED_OLD["sha"]},     # 只有改字之前那一版的编译结果
            stored(R_GLOBAL, RES_GLOBAL), stored(R_QUIET, RES_QUIET)]


def vid(n: int) -> str:
    return f"cccccccc-0000-4000-8000-{n:012x}"


def version(n: int, item: int, created: str, project: str = PROJ, params=None) -> dict:
    iid = f"dddddddd-0000-4000-8000-{item:012x}"
    return {"id": vid(n), "item_id": iid, "created_at": created, "title": "合成标题", "body": "合成正文",
            "items": {"id": iid, "batch_id": None, "batches": {"project_id": project, "params": params}}}


VERSIONS = [version(1, 1, "2026-11-20T00:00:00+00:00"), version(2, 2, "2026-11-21T00:00:00+00:00"),
            version(3, 2, "2026-11-22T00:00:00+00:00"),       # 第 2 篇改过一版
            version(4, 3, "2026-11-23T00:00:00+00:00"), version(5, 4, "2026-11-01T00:00:00+00:00"),
            version(6, 5, "2026-11-09T00:00:00+00:00"), version(7, 6, "2026-11-09T00:00:00+00:00"),
            version(9, 9, "2026-11-25T00:00:00+00:00", PROJ_ELSE)]


def ans(n: int, qid: str, answer, prob=0.9, *, at: str = "2026-12-01T00:00:00+00:00", reason=None,
        extractor: str = "jev:example") -> dict:
    return {"subject_type": "aw_version", "subject_id": vid(n), "question_id": qid, "question_version": 1,
            "bank_version": "rules-example", "bank_sha256": "0" * 8, "extractor": extractor, "run_tag": "shadow-rules",
            "answer": answer, "evidence": None, "prob": prob, "invalid_reason": reason, "extracted_at": at}


EDGE = SINCE.isoformat()
ANSWERS = [
    # 规则甲(两道题都是 pass_if 否)
    ans(1, QA1, "是", at="2026-11-20T01:00:00+00:00", extractor="jev:older"),   # 同一题更早那一行(换过模型), 不算
    ans(1, QA1, "否"), ans(1, QA2, "否", 0.95),                                  # 第 1 篇: 守住
    ans(2, QA1, "是"), ans(2, QA2, "否"),                                        # 第 2 篇第一版: 没守住
    ans(3, QA1, "否", 0.92), ans(3, QA2, "否"),                                  # 第 2 篇改过的那一版: 守住(算这一版)
    ans(4, QA1, "否", 0.6), ans(4, QA2, "否"),                                   # 第 3 篇: 拿不准, 不算守住
    ans(5, QA1, "否", at="2026-11-02T00:00:00+00:00"), ans(5, QA2, "否", at="2026-11-02T00:00:00+00:00"),  # 30 天以前
    ans(6, QA1, "否", at=EDGE), ans(6, QA2, "否", at=EDGE),                      # 正好北京 11-10 零点: 算
    ans(7, QA1, "否", at=(SINCE - timedelta(seconds=1)).isoformat()),            # 差一秒: 不算
    # 规则乙(pass_if 是): 第 1 篇没守住; 第 2 篇两版上规则甲的题判出来了(check_rules 那两版查完了), 规则乙的题没判出来:
    # 按改过的那一版算查了、不算守住
    ans(1, QB, "否"), ans(2, QB, None, None, reason="evidence_not_found"), ans(3, QB, None, None, reason="missing"),
    # 规则庚: 改字之前那几道题的答案, 不算现在这条
    ans(1, Q_OLD, "否"),
    # 规则辛(通用): 这个项目一篇守住; 另一个项目那篇不数
    ans(1, QG, "否"), ans(9, QG, "否"),
]


def checks_client(**kw) -> FakeClient:
    rules = [R_A, R_B, R_CODE, R_HAND, R_COMMENT, R_PROCESS, R_NEW, R_EDITED, R_GLOBAL, R_QUIET]
    return client(rules, compiles=kw.pop("compiles", _compiles()), answers=kw.pop("answers", ANSWERS),
                  versions=kw.pop("versions", VERSIONS), **kw)


def test_checked_and_held_come_from_the_rule_question_answers():
    got = {c: u["check"] for c, u in uses(checks_client()).items()}
    assert got[R_A["content"]] == {"checked": 4, "held": 3}, "第 1、2(改过的那版)、5 篇守住, 第 3 篇拿不准"
    assert got[R_B["content"]] == {"checked": 2, "held": 0}, "查了、一篇都没守住: 写 0; 那篇查完了、这条没判出来的算查了"
    assert got[R_GLOBAL["content"]] == {"checked": 1, "held": 1}, "通用规则只数这个项目的稿子"
    assert got[R_QUIET["content"]] == {"checked": 0, "held": 0}, "接了查稿、这一个月真没查过: 0 是真的 0"
    assert got[R_CODE["content"]] == got[R_HAND["content"]] == {"none": "code"}
    assert got[R_COMMENT["content"]] == {"none": "comments"}
    assert got[R_PROCESS["content"]] == {"none": "not_checkable"}
    assert got[R_NEW["content"]] == got[R_EDITED["content"]] == {"none": "uncompiled"}, "改字之前那些题的答案不算现在这条"


def test_the_counts_in_words():
    db = checks_client()
    assert use_line(db, R_A["content"]) == "下一批会带上; 近 30 天查了 4 篇、守住 3 篇; 一共被记过 1 次"
    assert use_line(db, R_B["content"]) == "下一批会带上; 近 30 天查了 2 篇、守住 0 篇; 一共被记过 1 次"
    assert use_line(db, R_GLOBAL["content"]) == "下一批会带上; 近 30 天查了 1 篇、守住 1 篇; 一共被记过 3 次"
    assert use_line(db, R_CODE["content"]).endswith("; 这条查不到(代码查的, 不留每条的结果); 一共被记过 1 次")
    assert "这条查不到(代码查的, 不留每条的结果)" in use_line(db, R_HAND["content"])
    assert "这条查不到(只看评论或话题, 不送去查)" in use_line(db, R_COMMENT["content"])
    assert "这条查不到(稿子本身查不了, 比如流程、交付)" in use_line(db, R_PROCESS["content"])
    assert "这条查不到(还没编成查稿的题)" in use_line(db, R_NEW["content"])
    for r in (R_CODE, R_HAND, R_COMMENT, R_PROCESS, R_NEW):
        assert "查了 0 篇" not in use_line(db, r["content"]), "查不到的不写 0"


@pytest.mark.parametrize("how", ["unmapped", "judge_off", "map_without_code"])
def test_a_project_not_connected_to_draft_checking_says_so(how, monkeypatch):
    if how == "judge_off":
        monkeypatch.setattr(config, "JUDGE_URL", "")
    db = checks_client(maps=(how != "unmapped"))
    if how == "map_without_code":                       # 对照行在, TV 代号是空的: 和没接一样
        db.rows["tv_project_map"] = [{"tv_project_id": None, "project_id": PROJ, "ingest_target": True}]
    got = {c: u["check"] for c, u in uses(db).items()}
    for r in (R_A, R_B, R_GLOBAL, R_QUIET, R_NEW, R_EDITED):
        assert got[r["content"]] == {"none": "not_connected"}, r["content"]
        assert "这条查不到(这个项目没接查稿)" in use_line(db, r["content"])
    assert got[R_CODE["content"]] == {"none": "code"}, "代码查的照旧是代码查的"
    assert got[R_PROCESS["content"]] == {"none": "not_checkable"} and got[R_COMMENT["content"]] == {"none": "comments"}
    assert not any(c["table"] == "truth_vault.note_feature_answers" for c in db.calls), "没接就不读账本"


def test_a_project_not_connected_says_so_even_when_nothing_was_ever_compiled():
    """没接查稿的项目, compile_rules 在发给 Jev 之前就停了(_judge_project_context): 它自己的规则一条编译结果都没有。
    这时写「没接查稿」, 不写「还没编成查稿的题」(那像是过一会儿就有)。"""
    db = checks_client(maps=False, compiles=[])
    got = {c: u["check"] for c, u in uses(db).items()}
    for r in (R_A, R_B, R_COMMENT, R_PROCESS, R_NEW, R_EDITED, R_GLOBAL, R_QUIET):
        assert got[r["content"]] == {"none": "not_connected"}, r["content"]
    assert got[R_HAND["content"]] == {"none": "code"}, "人手设的 check 由 score_drafts 查, 和接没接无关"
    assert "这条查不到(还没编成查稿的题)" not in words(db)


def _one(r, res, answers, versions=None):
    return client([r], compiles=[stored(r, res)], answers=answers,
                  versions=versions or [version(1, 1, "2026-11-20T00:00:00+00:00")])


def _mixed(kind: str):
    """几种「规则题只是这条的一部分」: 一道正文的题判了守住, 另一部分代码查的或没查。"""
    if kind == "code_too":                  # Jev 编成题 + code(标题那一半代码查, check_rules 跑)
        r = rule(31, "规则癸：标题不用示例禁词, 正文不写虚构的示例宣称")
        res = {**_questions_result(r["id"], _sha(r), Q_BODY),
               "code": {"kind": "forbidden_word", "words": ["示例禁词"], "where": ["title"]}}
    elif kind == "hand_set":                # 人手设了 check(score_drafts 查), 又编出了题
        r = rule(32, "规则子：标题不用人设禁词, 正文不写虚构的示例宣称", rule_kind="forbidden_word",
                 rule_payload={"words": ["人设禁词"], "where": ["title"]})
        res = _questions_result(r["id"], _sha(r), Q_BODY)
    elif kind == "coverage_partial":        # Jev 编译时没全装进题
        r = rule(33, "规则丑：正文不写虚构的示例宣称, 发布时间选在晚上")
        res = {**_questions_result(r["id"], _sha(r), Q_BODY), "coverage": "partial", "uncovered": "发布时间"}
    elif kind == "code_comments_only":      # 题 + 只看评论的 code(不跑, check_rules 数进 code_unavailable)
        r = rule(37, "规则亥：正文不写虚构的示例宣称, 评论里不用示例禁词")
        res = {**_questions_result(r["id"], _sha(r), Q_BODY),
               "code": {"kind": "forbidden_word", "words": ["示例禁词"], "where": ["comments"]}}
    elif kind == "code_refused":            # 题 + 形状不对的 code(spec_of 不收, check_rules 数进 code_refused)
        r = rule(38, "规则戌：正文不写虚构的示例宣称, 标题不用示例禁词")
        res = {**_questions_result(r["id"], _sha(r), Q_BODY),
               "code": {"kind": "forbidden_word", "words": [], "where": ["title"]}}
    elif kind == "code_withdrawn":          # 题 + code, 写手又撤了代码检查(code 不跑, check_rules 数进 rules.partial)
        r = rule(39, "规则撤：标题不用示例禁词, 正文不写虚构的示例宣称", rule_kind="free_text",
                 rule_payload={"code_check": "off"})
        res = {**_questions_result(r["id"], _sha(r), Q_BODY),
               "code": {"kind": "forbidden_word", "words": ["示例禁词"], "where": ["title"]}}
    elif kind == "comment_half":            # 一道只问评论(不发), 一道问正文
        r = rule(34, "规则寅：正文不写虚构的示例宣称, 评论里带上示例牌")
        res = _questions_result(r["id"], _sha(r), Q_COMMENT, Q_BODY)
    else:                                   # 一道形状不对(check_rules 拼题库时跳过)
        r = rule(35, "规则卯：正文不写虚构的示例宣称, 标题不超过 20 字")
        res = _questions_result(r["id"], _sha(r), Q_BODY, Q_TITLE)
        res["questions"][1] = {**res["questions"][1], "pass_if": "也许"}
    qid = next(q["qid"] for q in res["questions"] if q["ask"] == Q_BODY["ask"])
    return r, res, [ans(1, qid, "否")]


@pytest.mark.parametrize("kind, part", [("code_too", "code"), ("hand_set", "code"), ("coverage_partial", "unchecked"),
                                        ("comment_half", "unchecked"), ("malformed_half", "unchecked"),
                                        ("code_comments_only", "unchecked"), ("code_refused", "unchecked"),
                                        ("code_withdrawn", "unchecked")])
def test_a_rule_only_partly_sent_to_the_checker_says_the_count_is_only_that_part(kind, part):
    """check_rules 不说这种规则整条守住了(rules.partial; 代码那一半的结果不逐条留): 页面也不能光说「守住 1 篇」。"""
    r, res, answers = _mixed(kind)
    db = _one(r, res, answers)
    assert uses(db)[r["content"]]["check"] == {"checked": 1, "held": 1, "partial": part}
    assert use_line(db, r["content"]) == (f"下一批会带上; 近 30 天查了 1 篇、守住 1 篇({viewpage.USE_PARTIAL_WHY[part]}); "
                                          "一共被记过 1 次")


def test_a_rule_partly_checked_by_code_and_partly_not_at_all():
    r = rule(36, "规则辰：标题不用示例禁词, 正文不写虚构的示例宣称, 评论里带上示例牌")
    res = {**_questions_result(r["id"], _sha(r), Q_COMMENT, Q_BODY),
           "code": {"kind": "forbidden_word", "words": ["示例禁词"], "where": ["title"]}}
    db = _one(r, res, [ans(1, res["questions"][1]["qid"], "否")])
    assert uses(db)[r["content"]]["check"] == {"checked": 1, "held": 1, "partial": "both"}
    assert viewpage.USE_PARTIAL_WHY["both"] in use_line(db, r["content"])
    assert "partial" not in uses(checks_client())[R_A["content"]]["check"], "题就是整条的, 不加那句"


def test_drafts_the_checker_never_judged_are_not_counted():
    """Jev 一道都没判出来的那一版(text_too_short 之类, 账本里只有空答案): check_rules 记「没判完」, 页面不算查过;
    同一篇更早那一版判出来了的, 按那一版算。判出了一部分的照算查了(没判出来的那道不算守住)。"""
    r, res = R_A, RES_A
    versions = [version(1, 1, "2026-11-20T00:00:00+00:00"), version(2, 2, "2026-11-21T00:00:00+00:00"),
                version(3, 2, "2026-11-22T00:00:00+00:00"), version(4, 3, "2026-11-23T00:00:00+00:00")]
    answers = [ans(1, QA1, None, None, reason="text_too_short"), ans(1, QA2, None, None, reason="text_too_short"),
               ans(2, QA1, "否"), ans(2, QA2, "否"),                                   # 第 2 篇第一版: 守住
               ans(3, QA1, None, None, reason="missing"), ans(3, QA2, None, None, reason="missing"),   # 改过的那版没判出来
               ans(4, QA1, "否"), ans(4, QA2, None, None, reason="span_truncated")]   # 第 3 篇: 判出一道, 另一道没判出来
    db = _one(r, res, answers, versions)
    assert uses(db)[r["content"]]["check"] == {"checked": 2, "held": 1}


def test_an_answer_missing_from_the_ledger_is_not_held():
    db = _one(R_A, RES_A, [ans(1, QA1, "否")])
    assert uses(db)[R_A["content"]]["check"] == {"checked": 1, "held": 0}, "两道题只有一道有答案: 不能算守住"


def test_the_newest_answer_wins_whatever_the_extractor_name_sorts_like():
    """同一版同一题两行: 按判的时间取最后那一行。旧的那行抽取器名字排在前面(真实的 jev:1.13.0 / jev:1.14.0 就是旧的在前)。"""
    answers = [ans(1, QA1, "是", at="2026-11-20T01:00:00+00:00", extractor="jev:0-older"),
               ans(1, QA1, "否", at="2026-11-21T01:00:00+00:00", extractor="jev:1-newer"), ans(1, QA2, "否")]
    assert uses(_one(R_A, RES_A, answers))[R_A["content"]]["check"] == {"checked": 1, "held": 1}
    answers = [ans(1, QA1, "否", at="2026-11-20T01:00:00+00:00", extractor="jev:0-older"),
               ans(1, QA1, "是", at="2026-11-21T01:00:00+00:00", extractor="jev:1-newer"), ans(1, QA2, "否")]
    assert uses(_one(R_A, RES_A, answers))[R_A["content"]]["check"] == {"checked": 1, "held": 0}


def test_each_reason_says_what_really_happened():
    from deskcore import rulecheck
    from tests.test_rule_compile import code_result
    comment_code = rule(41, "评论区：评论里不出现示例禁词")
    withdrawn = rule(42, "规则巳：标题不用示例禁词", rule_kind="free_text", rule_payload=dict(rulecheck.WITHDRAWN))
    refused = rule(43, "规则午：标题不用空着的禁词")
    too_long = rule(44, "规" * (rulecompile.MAX_TEXT_CHARS + 1))
    candidate = rule(45, "规则未：试用档还没编", status="candidate")
    muted = rule(46, "规则申：停着的还没编", muted_until="2099-01-05T00:00:00+00:00")
    malformed = rule(47, "规则酉：编出来的题全不成形")
    bad_q = _questions_result(malformed["id"], _sha(malformed), Q_BODY)
    bad_q["questions"][0] = {**bad_q["questions"][0], "scope": "everywhere"}
    compiles = [stored(comment_code, code_result(comment_code["id"], _sha(comment_code),
                                                 {"kind": "forbidden_word", "words": ["示例禁词"], "where": ["comments"]})),
                stored(withdrawn, code_result(withdrawn["id"], _sha(withdrawn),
                                              {"kind": "forbidden_word", "words": ["示例禁词"], "where": ["title"]})),
                stored(refused, code_result(refused["id"], _sha(refused),
                                            {"kind": "forbidden_word", "words": [], "where": ["title"]})),
                stored(malformed, bad_q)]
    db = client([comment_code, withdrawn, refused, too_long, candidate, muted, malformed], compiles=compiles)
    got = {c: u["check"].get("none") for c, u in uses(db).items()}
    assert got == {comment_code["content"]: "comments", withdrawn["content"]: "withdrawn", refused["content"]: "broken",
                   too_long["content"]: "not_compilable", candidate["content"]: "inactive", muted["content"]: "inactive",
                   malformed["content"]: "broken"}
    for content, why in got.items():
        assert use_line(db, content).split("; ")[1] == f"这条查不到({viewpage.USE_NONE_WHY[why]})", content


def test_frequency_is_how_many_times_it_was_recorded():
    db = client([rule(1, "规则甲：标题不超过 20 字", frequency=4), rule(2, "规则乙：结尾不写总结句", frequency=None)])
    assert use_line(db, "规则甲：标题不超过 20 字").endswith("一共被记过 4 次")
    assert use_line(db, "规则乙：结尾不写总结句").endswith("一共被记过 1 次")


# ── 3. 读挂了、读的次数、只读 ────────────────────────────────────────────────────────────────────────

def _boom(*_a, **_k):
    raise RuntimeError("示例: 库这会儿读不出来")


@pytest.mark.parametrize("what", ["rule_answers_for_versions", "project_versions_since", "tv_projects_of", "too_many",
                                  "too_many_versions"])
def test_a_failed_check_read_only_blanks_the_counts(what, monkeypatch):
    if what == "too_many":
        monkeypatch.setattr(core, "RULES_PAGE_USE_MAX_ROWS", 3)
    elif what == "too_many_versions":
        monkeypatch.setattr(core, "RULES_PAGE_USE_MAX_VERSIONS", 3)
    else:
        monkeypatch.setattr(store, what, _boom)
    db = checks_client()
    got = {c: u for c, u in uses(db).items()}
    for r in (R_A, R_B, R_GLOBAL, R_QUIET):
        assert got[r["content"]]["check"] == {"unread": True}, r["content"]
        assert use_line(db, r["content"]) == "下一批会带上; 近 30 天查了几篇: 这次没读到; " + (
            "一共被记过 3 次" if r is R_GLOBAL else "一共被记过 1 次")
    assert got[R_CODE["content"]]["check"] == {"none": "code"}, "不靠这一读的照出"
    assert got[R_A["content"]]["next"] == "carried"


def test_a_failed_compile_read_blanks_every_count(monkeypatch):
    monkeypatch.setattr(store, "rule_compiles_for", _boom)
    db = checks_client()
    assert all(u["check"] == {"unread": True} for u in uses(db).values())
    assert {k: u["next"] for k, u in uses(db).items() if u["next"] != "carried"} == {R_COMMENT["content"]: "comments"}, \
        "只管评论的那条写内容时不带(§3.69), 别的照旧"


def test_a_failed_pool_read_blanks_only_the_next_batch_item(monkeypatch):
    monkeypatch.setattr(store, "shared_memories", _boom)
    db = checks_client()
    assert all(u["next"] == "unread" for u in uses(db).values())
    assert use_line(db, R_A["content"]) == "下一批带不带: 这次没读到; 近 30 天查了 4 篇、守住 3 篇; 一共被记过 1 次"


def test_out_of_time_reads_nothing_more_and_still_gives_the_page(monkeypatch):
    monkeypatch.setattr(core, "RULES_PAGE_USE_BUDGET_SEC", -1.0)
    db = checks_client()
    got = uses(db)
    assert all(u["next"] == "unread" and u["check"] == {"unread": True} for u in got.values())
    assert {c["table"] for c in db.calls} == {"projects", "memories"}, "只读了项目行和台账"
    assert "这次没读到" in words(db) and "项目总要求" in words(db)


def test_the_route_still_answers_200_when_the_usage_reads_fail(http, monkeypatch):  # noqa: F811
    monkeypatch.setattr(store, "shared_memories", _boom)
    monkeypatch.setattr(store, "rule_compiles_for", _boom)
    r = http.get(f"/v/{_rules_token()}")
    assert r.status_code == 200
    assert "下一批带不带: 这次没读到" in r.text and "近 30 天查了几篇: 这次没读到" in r.text
    assert "<form" not in r.text and "<button" not in r.text


def test_reads_do_not_grow_with_the_number_of_rules():
    def shape(n: int) -> list[tuple]:
        rules, compiles, answers = [], [], []
        for k in range(n):
            r = rule(600 + k, f"规则第{k:03d}号：正文不写虚构的示例宣称")
            res = _questions_result(r["id"], _sha(r), Q_BODY)
            rules.append(r)
            compiles.append(stored(r, res))
            answers.append(ans(1, res["questions"][0]["qid"], "否"))
        db = client(rules, compiles=compiles, answers=answers, versions=VERSIONS)
        assert all(u["check"] == {"checked": 1, "held": 1} for u in uses(db).values())
        return [(c["table"], c["op"]) for c in db.calls]       # range 里带着读到的行数, 不比
    assert shape(5) == shape(60)


def test_the_page_only_reads():
    db = checks_client()
    page(db)
    assert {c["op"] for c in db.calls} == {"select"}
    assert {c["table"] for c in db.calls} == {"projects", "memories", "rule_compiles", "tv_project_map",
                                              "truth_vault.note_feature_answers", "versions",
                                              "project_context"}, "12-11 起多读一次背景卡(§3.54)"
    asked = [c for c in db.calls if c["table"] == "truth_vault.note_feature_answers"]
    assert ("eq", "run_tag", "shadow-rules") in asked[0]["filters"] and "evidence" not in asked[0]["cols"]
    assert ("eq", "subject_type", "aw_version") in asked[0]["filters"]
    assert ("gte", "extracted_at", SINCE.isoformat()) in asked[0]["filters"], "北京日的 30 天"
    assert asked[0]["orders"] == ["subject_id", "question_id", "question_version", "extractor"], "按主键排, 翻页不漏不重"
    v = [c for c in db.calls if c["table"] == "versions"][0]
    assert "body" not in v["cols"] and "title" not in v["cols"], "版本只取 id 和时间"
    assert ("eq", "items.batches.project_id", PROJ) in v["filters"] and v["orders"] == ["created_at", "id"]
    assert ("gte", "created_at", (SINCE - timedelta(days=core.RULE_SWEEP_DAYS)).isoformat()) in v["filters"]
    assert {f[2] for f in asked[0]["filters"] if f[0] == "in"} == {tuple(sorted(
        x["id"] for x in VERSIONS if x["items"]["batches"]["project_id"] == PROJ))}, "账本只按这个项目的稿子问"


# ── 只读这个项目的稿子; 慢了不等过截止 ────────────────────────────────────────────────────────────────

def test_the_owners_other_projects_are_never_read_and_cannot_blank_this_one(monkeypatch):
    """owner 的 global 规则在 owner 别的项目上也查: 那些答案不读、不占行数上限, 别的项目稿子再多, 这一页读的次数也不变。"""
    monkeypatch.setattr(core, "RULES_PAGE_USE_MAX_ROWS", 10)

    def shape(n_else: int) -> list[tuple]:
        others = [version(100 + k, 100 + k, "2026-11-25T00:00:00+00:00", PROJ_ELSE) for k in range(n_else)]
        answers = ([ans(1, QA1, "否"), ans(1, QA2, "否"), ans(1, QG, "否")]
                   + [ans(100 + k, QG, "否") for k in range(n_else)])
        db = client([R_A, R_GLOBAL], compiles=[stored(R_A, RES_A), stored(R_GLOBAL, RES_GLOBAL)], answers=answers,
                    versions=[version(1, 1, "2026-11-20T00:00:00+00:00")] + others)
        got = {c: u["check"] for c, u in uses(db).items()}
        assert got[R_A["content"]] == {"checked": 1, "held": 1}, "别的项目的答案再多也不挤掉这个项目自己的规则"
        assert got[R_GLOBAL["content"]] == {"checked": 1, "held": 1}
        asked = {v for c in db.calls if c["table"] == "truth_vault.note_feature_answers"
                 for f in c["filters"] if f[0] == "in" for v in f[2]}
        assert asked == {vid(1)}
        return [(c["table"], c["op"]) for c in db.calls]
    assert shape(12) == shape(450)


def test_copies_brought_in_from_the_vault_are_not_drafts():
    """补录副本(从 TV 复制进来的笔记)不是写作台写的稿子: 同 delivered_versions_between, 不数。"""
    versions = [version(1, 1, "2026-11-20T00:00:00+00:00"),
                version(2, 2, "2026-11-21T00:00:00+00:00", params={"source": "ingest"}),
                version(3, 3, "2026-11-22T00:00:00+00:00", params='{"source": "ingest"}')]
    answers = [ans(n, q, "否") for n in (1, 2, 3) for q in (QA1, QA2)]
    assert uses(_one(R_A, RES_A, answers, versions))[R_A["content"]]["check"] == {"checked": 1, "held": 1}


def test_counts_are_the_same_when_the_server_clamps_every_page():
    """PostgREST 每次最多回几行(假件 max_rows): 两次读都按主键排序翻页, 不漏不重。"""
    assert ({c: u["check"] for c, u in uses(checks_client(max_rows=3)).items()}
            == {c: u["check"] for c, u in uses(checks_client()).items()})


def test_the_row_caps_are_exact():
    db = client([], answers=[ans(1, QA1, "否"), ans(1, QA2, "否")], versions=VERSIONS)

    def answers(cap):
        return store.rule_answers_for_versions(db, [vid(1)], EDGE, run_tag="shadow-rules", subject_type="aw_version",
                                               max_rows=cap)
    assert len(answers(2)) == 2 and answers(1) is None

    def versions(cap):
        return store.project_versions_since(db, PROJ, "2026-10-01T00:00:00+00:00", max_rows=cap)
    n = len(versions(100))
    assert n == 7 and len(versions(n)) == n and versions(n - 1) is None


class _SlowOn(FakeClient):
    """第一次读某一张表时卡 ``delay`` 秒(真的库慢、网络慢); 请求一发出就记下(``calls``), 卡完才回。"""

    def __init__(self, *, slow: str, delay: float, **kw):
        super().__init__(**kw)
        self.slow, self.delay, self.stalled = slow, delay, False

    def _execute(self, q):
        res = super()._execute(q)
        if q.table_name == self.slow and not self.stalled:
            self.stalled = True
            time.sleep(self.delay)
        return res


_READ_ORDER = ["rule_compiles", "tv_project_map", "versions", "truth_vault.note_feature_answers"]


@pytest.mark.parametrize("slow", _READ_ORDER)
def test_a_slow_read_never_holds_the_page_past_its_deadline_and_nothing_after_it_is_sent(slow, monkeypatch):
    """「用没用上」那几次读里有一次卡住: 页面到截止就出(不拖成「这会儿忙」那一页), 卡住之前读到的照用(下一批带不带),
    没读完的写「这次没读到」; 卡住的那次回来之后, 后面那几次读一次都不再发(每次请求前都看截止)。"""
    monkeypatch.setattr(core, "RULES_PAGE_USE_BUDGET_SEC", 0.4)
    db = checks_client(make=_SlowOn, slow=slow, delay=1.0)
    t0 = time.monotonic()
    got = uses(db)
    assert time.monotonic() - t0 < 0.9, "到截止就出页"
    assert got[R_A["content"]] == {"next": "carried", "check": {"unread": True}, "times": 1}
    assert got[R_CODE["content"]]["check"] == ({"unread": True} if slow == "rule_compiles" else {"none": "code"})
    time.sleep(1.3)                                     # 放下的那个线程手上那一次读回来
    later = _READ_ORDER[_READ_ORDER.index(slow) + 1:]
    assert not [c for c in db.calls if c["table"] in later], f"{slow} 卡住之后还接着读了"
    assert sum(1 for c in db.calls if c["table"] == slow) == 1, "卡住的那次回来之后不再翻下一页"


class _SlowPool(FakeClient):
    """「用没用上」的工作线程第一次读规则池(memories)时卡 ``delay`` 秒; 台账那一次(主线程)照常。请求一发出就记下。"""

    def __init__(self, *, delay: float, **kw):
        super().__init__(**kw)
        self.delay, self.stalled, self.pool_reads = delay, False, 0

    def _execute(self, q):
        res = super()._execute(q)
        if q.table_name == "memories" and threading.current_thread().name.startswith("rules-page-use"):
            self.pool_reads += 1
            if not self.stalled:
                self.stalled = True
                time.sleep(self.delay)
        return res


def test_a_slow_rule_pool_read_sends_nothing_after_the_deadline(monkeypatch):
    """规则池那一次读卡住(Codex on aw#201): 页面到截止就出, 下一批带不带写「这次没读到」; 卡住的那次回来之后池子不再翻
    下一页、也不再去读 global 那一份, 后面的读一次都不发 —— 不在路由的并发额度之外攒后台读。"""
    monkeypatch.setattr(core, "RULES_PAGE_USE_BUDGET_SEC", 0.4)
    db = checks_client(make=_SlowPool, delay=1.0, max_rows=2)    # 每页最多 2 行: 不停的话池子要翻好几页
    t0 = time.monotonic()
    got = uses(db)
    assert time.monotonic() - t0 < 0.9, "到截止就出页"
    assert got[R_A["content"]]["next"] == "unread"
    time.sleep(1.3)                                     # 放下的那个线程手上那一次读回来
    assert db.pool_reads == 1, "卡住的那次回来之后不再翻下一页"
    assert not [c for c in db.calls if c["table"] in _READ_ORDER], "池子卡住之后还接着读了"


def test_the_rule_pool_still_reads_every_page_when_there_is_time():
    """有时间的时候 stop 不碍事: 每页 2 行照样翻完, 结果和不钳位一样。"""
    assert ({c: u["next"] for c, u in uses(checks_client(max_rows=2)).items()}
            == {c: u["next"] for c, u in uses(checks_client()).items()})


def test_the_deadline_the_route_gives_cuts_the_usage_reads_short():
    db = checks_client()
    out = core.rules_page_data(db, PROJ, EXP, deadline=time.monotonic() - 1)
    assert all(r["use"]["next"] == "unread" and r["use"]["check"] == {"unread": True} for r in out["rules"])
    assert {c["table"] for c in db.calls} == {"projects", "memories"}, "只读了项目行和台账"


def test_the_route_counts_the_deadline_from_the_request(http, monkeypatch):  # noqa: F811
    import deskcore.app as A
    seen: dict = {}
    real = core.rules_page_data

    def spy(*a, **k):
        seen.update(k, at=time.monotonic())
        return real(*a, **k)
    monkeypatch.setattr(core, "rules_page_data", spy)
    t0 = time.monotonic()
    assert http.get(f"/v/{_rules_token()}").status_code == 200
    assert t0 + A._VIEW_TIMEOUT - A._VIEW_RULES_USE_MARGIN <= seen["deadline"] <= seen["at"] + A._VIEW_TIMEOUT - 1.0
    assert seen["deadline"] < t0 + A._VIEW_TIMEOUT


# ── 4. 所有项目通用的、改了名的那一块 ─────────────────────────────────────────────────────────────────

def test_rules_for_every_project_say_ask_the_owner_and_carry_no_sentence():
    db = checks_client()
    out = viewpage.render_rules(page(db), "n0nce")
    doc = _Doc(out)
    lines = [t for _tag, t in doc.text]
    at = lines.index(R_GLOBAL["content"])
    end = lines.index(R_B["content"]) if R_B["content"] in lines[at:] else len(lines)
    block = lines[at:end]
    assert viewpage.GLOBAL_RULE_NOTE in block and "所有项目通用, 要改找负责人。" in block
    assert not any(t.startswith("停用这条规则") for t in block)
    got = {r["content"]: r["copy"] for r in page(db)["rules"]}
    assert got[R_GLOBAL["content"]] == "" and got[R_A["content"]].startswith("停用这条规则"), "数据里就不带那一句"
    assert "所有项目通用的规则页面上没有这一句" in core.RULES_PAGE_NEXT_STEP, "给模型的那句也不说每条都有"
    assert not doc.named("button") and not doc.named("form")
    assert "项目总要求" in lines and "项目基线" not in out and "示例总要求第一句。…" in lines


def test_answer_verdict_is_the_one_the_checker_uses():
    v = rulecompile.answer_verdict
    assert v("否", 0.9, None, "否") == "held" and v("是", 0.9, None, "否") == "violated"
    assert v("否", 0.69, None, "否") == "unsure" and v("否", None, None, "否") == "unsure"
    assert v("否", rulecompile.SURE_P, None, "否") == "held" and v("是", rulecompile.SURE_P, None, "否") == "violated"
    assert v("否", 0.9, None, "否", ambiguous=True) == "unsure"
    assert v(None, None, "evidence_not_found", "是") == "unjudged" and v("否", 0.9, "missing", "否") == "unjudged"
    assert v("也许", 0.9, None, "否") == "unjudged"
    # read_answers(check_rules 读 Jev 回包)和页面读账本是同一个判法
    q = {"rule_id": "r", "severity": "soft", "ask": "示例题", "pass_if": "否", "note": ""}
    got = rulecompile.read_answers({"q1": q, "q2": q, "q3": q},
                                   {"q1": {"answer": "否", "p": 0.9}, "q2": {"answer": "否", "p": 0.6},
                                    "q3": {"answer": "是", "p": 0.95}})
    assert len(got["violations"]) == 1 and len(got["unsure"]) == 1 and not got["unjudged"]
    got = rulecompile.read_answers({"q1": q}, {"q1": {"answer": "是", "p": 0.95, "ambiguous": True}})
    assert not got["violations"] and len(got["unsure"]) == 1, "Jev 标了歧义的, 把握再高也是拿不准"


def test_sent_questions_drop_the_comment_only_ones_like_check_rules_does():
    res = _questions_result(mid(1), "0" * 12, Q_COMMENT, Q_BODY)
    assert rulecompile.sent_questions(res) == {res["questions"][1]["qid"]: "否"}
    assert rulecompile.sent_questions(_questions_result(mid(1), "0" * 12, Q_COMMENT, Q_COMMENT_2)) == {}
    assert rulecompile.sent_questions(None) == {} and rulecompile.sent_questions({"verdict": "code"}) == {}


# ── 5. 和 check_rules 自己数的对得上(12-09 自查留下的五条疑点) ─────────────────────────────────────────
# 能真跑的地方真跑 check_rules: 假 Jev 回 /judge_draft, 同时照 write=true 把这次发来的每道题在同一个假库的账本里落一行(同 Jev:
# 判不出来的那一行 answer 是 NULL、带 invalid_reason; 回包里没有的题记 missing), 再看页面数的和 check_rules 回包说的对不对得上。

def _jev_writes_the_ledger(db, monkeypatch, reply, *, reply_lost: bool = False) -> list[str]:
    """``reply(版本 id, 题号)`` → 回包里这道题的答案(None: 回包里没有这道题)。``reply_lost``: 账本先落好, 回包没等到
    (抛 ReadTimeout, judge_client 记 timeout, 同 check_rules 到点没等到; 不真睡, 不留还在跑的线程)。回: 发过 /judge_draft
    的版本 id。"""
    sent: list[str] = []

    def post(url, *, json=None, **_kw):
        assert url.endswith("/judge_draft") and json["write"] is True and json["run_tag"] == "shadow-rules"
        v, detail = json["subject_id"], {}
        sent.append(v)
        for q in json["project_bank"]["questions"]:
            item = reply(v, q["id"])
            if item is not None:
                detail[q["id"]] = item
            bad = (item or {}).get("invalid_reason") or (None if item else "missing")
            db.rows["truth_vault.note_feature_answers"].append({
                "subject_type": json["subject_type"], "subject_id": v, "question_id": q["id"], "question_version": 1,
                "bank_version": json["project_bank"]["bank_version"], "bank_sha256": "0" * 8, "extractor": "jev:example",
                "run_tag": json["run_tag"], "answer": None if bad else item.get("answer"), "evidence": None,
                "prob": None if bad else item.get("p"), "invalid_reason": bad, "extracted_at": NOW.isoformat()})
        if reply_lost:
            raise requests.ReadTimeout("synthetic: the ledger rows are written, the reply never comes back")
        return _Resp(200, {"subject_id": v, "passed": True, "plan": [], "detail": {"desk_rules": detail},
                           "written": len(json["project_bank"]["questions"]), "write_error": None})
    monkeypatch.setattr(requests, "post", post)
    return sent


KEPT = {"answer": "否", "p": 0.92, "ambiguous": False}                    # 这几道题 pass_if 都是「否」


def test_doubt1_a_draft_check_rules_finished_counts_as_checked_for_a_rule_whose_question_was_not_judged(monkeypatch):
    """疑点 1(复审用真的 check_rules 复现过): 同一次 /judge_draft 里别的规则的题判出来了, 只有这条的题没判出来(线上最多的
    是 evidence_not_found)。check_rules 那一篇算查完了(不是「没判完」), 这条记「没判出来」、不说守住 —— 页面原来整篇跳过,
    这条的「查了几篇」少数了。Jev 一道都没判出来的那一篇(check_rules 的「没判完」)照旧不算查过。"""
    db = client([R_A, R_QUIET], compiles=[stored(R_A, RES_A), stored(R_QUIET, RES_QUIET)],
                versions=[version(1, 1, "2026-11-20T00:00:00+00:00"), version(2, 2, "2026-11-21T00:00:00+00:00")])
    quiet = RES_QUIET["questions"][0]["qid"]
    _jev_writes_the_ledger(db, monkeypatch, lambda v, q: (
        None if v == vid(2) else
        {"answer": "是", "p": 0.88, "ambiguous": False, "evidence": None, "invalid_reason": "evidence_not_found"}
        if q == quiet else KEPT))
    out = core.check_rules(db, PROJ, [vid(1), vid(2)], user_id=ME)
    one, two = out["versions"]
    assert one["judge_status"] == "ok" and one["counts"]["unjudged"] == 1, "第 1 篇查完了, 这条那道题没判出来"
    assert two["judge_status"] == "not_judged" and out["summary"]["not_finished"] == 1, "第 2 篇一道都没判出来"
    got = uses(db)
    assert got[R_A["content"]]["check"] == {"checked": 1, "held": 1}
    assert got[R_QUIET["content"]]["check"] == {"checked": 1, "held": 0}, "查了(那一篇查完了), 没判出来不算守住"
    assert "拿不准的、没判出来的算查了、不算守住" in words(db), "页面顶上那句说明也说了"
    # 那一版上判出来的只有页面上不列的题(改字之前的旧题; 删掉的规则、别人的个人规则也一样): 同一次 /judge_draft, check_rules
    # 那一篇照样算查完了, 这条照样是查了、没守住
    lone = _one(R_QUIET, RES_QUIET, [ans(1, Q_OLD, "否"), ans(1, quiet, None, None, reason="evidence_not_found")])
    assert uses(lone)[R_QUIET["content"]]["check"] == {"checked": 1, "held": 0}, "页面上不列的题判出来了, 也算那一篇查完了"
    # 判没判完只看落这条答案的那一次(Jev 一次写账本的行 extracted_at 一样): 同一版以前那一次(改字之前的旧题)判出来的,
    # 不算后来那一次判完了 —— 后来那一次这条的题全没判出来, check_rules 那一次是「没判完」(Codex 复审)
    stale = _one(R_QUIET, RES_QUIET, [ans(1, Q_OLD, "否", at="2026-11-20T01:00:00+00:00"),
                                     ans(1, quiet, None, None, reason="evidence_not_found", at="2026-11-25T00:00:00+00:00")])
    assert uses(stale)[R_QUIET["content"]]["check"] == {"checked": 0, "held": 0}, "以前那一次判出来的不算这一次判完了"
    # 同一篇: 新那一版只有以前那一次的旧答案判出来了、这一次全没判出来 → 不算; 退回去数判完了的旧那一版(守住)
    back = _one(R_QUIET, RES_QUIET,
                [ans(1, quiet, "否", at="2026-11-20T01:00:00+00:00"),
                 ans(2, Q_OLD, "否", at="2026-11-21T01:00:00+00:00"),
                 ans(2, quiet, None, None, reason="evidence_not_found", at="2026-11-25T00:00:00+00:00")],
                versions=[version(1, 1, "2026-11-20T00:00:00+00:00"), version(2, 1, "2026-11-21T00:00:00+00:00")])
    assert uses(back)[R_QUIET["content"]]["check"] == {"checked": 1, "held": 1}, "退回判完了的那一版"
    # 同一题后来再写一次, extracted_at 跟着改成后来那一次的(Jev upsert 同一主键): 这条停着时重查过新那一版, 别的题判出来
    # 的那几行改成了更晚的时间, 只有这条没判出来的那一行还是原来那一次的。原来那一次是判完了的(查了、不算守住), 不因为
    # 别的行被重写就当没判完、退回旧那一版说守住了(复核)
    restamped = _one(R_QUIET, RES_QUIET,
                     [ans(1, quiet, "否", at="2026-11-20T01:00:00+00:00"),
                      ans(2, quiet, None, None, reason="evidence_not_found", at="2026-11-22T00:00:00+00:00"),
                      ans(2, Q_OLD, "否", at="2026-11-26T00:00:00+00:00")],
                     versions=[version(1, 1, "2026-11-20T00:00:00+00:00"), version(2, 1, "2026-11-21T00:00:00+00:00")])
    assert uses(restamped)[R_QUIET["content"]]["check"] == {"checked": 1, "held": 0}, "更晚重写的行也算那一次判完了"


def test_doubt2_a_draft_check_rules_timed_out_on_is_counted_from_the_ledger_like_the_sweep(monkeypatch):
    """疑点 2(12-10 定成照账本数): check_rules 没等到回包(到点、或回包丢了), 那一次记「没判完」、不说守住 —— 它手上
    没有答案。Jev 照 write=true 把这一篇判完、答案落了账本: 那一篇确实判完了, 后台补查也当它查过了、不会再查。页面照账本数
    (判出来了算查了, 全守住算守住); 不照账本数的话这一篇哪儿都不算进去, 查了几篇又少数(同疑点 1)。"""
    db = client([R_A], compiles=[stored(R_A, RES_A)], versions=[version(1, 1, "2026-11-20T00:00:00+00:00")])
    sent = _jev_writes_the_ledger(db, monkeypatch, lambda v, q: KEPT, reply_lost=True)
    out = core.check_rules(db, PROJ, [vid(1)], user_id=ME)
    (one,) = out["versions"]
    assert sent == [vid(1)] and one["judge_status"] == "timeout" and out["summary"]["not_finished"] == 1
    assert "都守住了" not in out["next_step"], "check_rules 那一次没拿到答案, 不说守住"
    assert {r["question_id"] for r in db.rows["truth_vault.note_feature_answers"]} == {QA1, QA2}, "账本照样落了"
    assert store.versions_with_answers(db, [vid(1)], run_tag="shadow-rules") == {vid(1)}, "补查当它查过了"
    assert uses(db)[R_A["content"]]["check"] == {"checked": 1, "held": 1}, "Jev 判完了、全守住: 照账本算查了、守住了"


R_MUTED = rule(51, "规则停：编好了题后来停了", muted_until="2099-01-05T00:00:00+00:00")
R_RETIRED = rule(52, "规则退：编好了题后来退回试用", status="candidate")
R_MUTED_USED = rule(53, "规则停用前：这个月前半段还在用", muted_until="2099-01-05T00:00:00+00:00")


def test_doubt3_a_rule_compiled_while_active_and_now_off_says_it_is_not_sent(monkeypatch):
    """疑点 3: 停着的、退回试用的规则, 编译结果还在(生效时编的)。check_rules 不问它们(池子里没有), 页面原来照数, 写成
    「近 30 天查了 0 篇」—— 查不到的不写 0, 改写「这条查不到(现在不生效, 不送去查)」。这个月生效那几天真查过的照数
    (那是 check_rules 当时数的), 不藏。"""
    rules_ = [R_A, R_MUTED, R_RETIRED, R_MUTED_USED]
    res = {r["id"]: _questions_result(r["id"], _sha(r), Q_BODY) for r in rules_[1:]}
    db = client(rules_, compiles=[stored(R_A, RES_A), *(stored(r, res[r["id"]]) for r in rules_[1:])],
                versions=[version(1, 1, "2026-11-20T00:00:00+00:00"), version(2, 2, "2026-11-21T00:00:00+00:00")],
                answers=[ans(1, res[R_MUTED_USED["id"]]["questions"][0]["qid"], "否")])    # 停之前查过的那一篇
    _jev_writes_the_ledger(db, monkeypatch, lambda v, q: KEPT)
    out = core.check_rules(db, PROJ, [vid(2)], user_id=ME)
    sent = {r["question_id"] for r in db.rows["truth_vault.note_feature_answers"] if r["subject_id"] == vid(2)}
    assert out["versions"][0]["judge_status"] == "ok" and sent == {QA1, QA2}, "check_rules 只问生效的那条"
    got = uses(db)
    assert got[R_A["content"]]["check"] == {"checked": 1, "held": 1}
    assert got[R_MUTED["content"]]["check"] == got[R_RETIRED["content"]]["check"] == {"none": "inactive"}
    assert got[R_MUTED_USED["content"]]["check"] == {"checked": 1, "held": 1}, "停之前查过的照数"
    for r in (R_MUTED, R_RETIRED):
        assert "这条查不到(现在不生效, 不送去查)" in use_line(db, r["content"]) and "查了 0 篇" not in use_line(db, r["content"])


R_MIXED_CODE = rule(54, "规则混：标题不用示例禁词, 正文不写虚构的示例宣称")
R_HAND_Q = rule(55, "规则手：正文不用人设禁词, 也不写虚构的示例宣称", rule_kind="forbidden_word",
                rule_payload={"words": ["人设禁词"], "where": ["body"]})
R_MIXED_ALL = rule(58, "规则全：标题不用示例禁词, 正文不写虚构的示例宣称, 评论里带上示例牌")


def test_doubt4_a_project_not_wired_to_checking_still_has_the_code_part_checked(monkeypatch):
    """疑点 4: 项目没接查稿(没有带 TV 项目号的对照行)时, check_rules 一道规则题都不发, 编出来的代码检查照跑(人手设的
    check 存档时 score_drafts 照查)。题 + 能跑的代码的那条, 页面原来写「这个项目没接查稿」, 像是什么都没查它; 也不能写成只有
    代码查的那条的「代码查的」(题那部分没人查): 写「代码查的那部分照查、不留每条的结果, 别的部分这个项目没接查稿」。另有一部分
    本来就不查的(partial = both)也一样。只有题的那条照旧是「没接查稿」; 编过题、现在停着的同没编过的那条写「现在不生效」。"""
    code = {"kind": "forbidden_word", "words": ["示例禁词"], "where": ["title"]}
    res_mixed = {**_questions_result(R_MIXED_CODE["id"], _sha(R_MIXED_CODE), Q_BODY), "code": code}
    res_all = {**_questions_result(R_MIXED_ALL["id"], _sha(R_MIXED_ALL), Q_COMMENT, Q_BODY), "code": code}
    res_hand = _questions_result(R_HAND_Q["id"], _sha(R_HAND_Q), Q_BODY)
    assert core._rule_check_plan(R_MIXED_ALL, res_all)["partial"] == "both"
    db = client([R_A, R_MIXED_CODE, R_MIXED_ALL, R_HAND_Q, R_MUTED], maps=False,
                compiles=[stored(R_A, RES_A), stored(R_MIXED_CODE, res_mixed), stored(R_MIXED_ALL, res_all),
                          stored(R_HAND_Q, res_hand),
                          stored(R_MUTED, _questions_result(R_MUTED["id"], _sha(R_MUTED), Q_BODY))],
                versions=[{**version(1, 1, "2026-11-20T00:00:00+00:00"), "title": "示例禁词也在这个标题里"}])
    sent = _jev_writes_the_ledger(db, monkeypatch, lambda v, q: KEPT)
    out = core.check_rules(db, PROJ, [vid(1)], user_id=ME)
    (one,) = out["versions"]
    assert sent == [] and one["judge_status"] == "not_configured"
    assert {e["rule_id"] for e in one["violations"]} == {R_MIXED_CODE["id"], R_MIXED_ALL["id"]}, "代码那部分照查"
    got = uses(db)
    for r in (R_MIXED_CODE, R_MIXED_ALL, R_HAND_Q):
        assert got[r["content"]]["check"] == {"none": "code_part"}, r["content"]
        assert use_line(db, r["content"]) == ("下一批会带上; 这条查不到(代码查的那部分照查、不留每条的结果, 别的部分这个项目"
                                              "没接查稿); 一共被记过 1 次"), r["content"]
    assert got[R_A["content"]]["check"] == {"none": "not_connected"}
    assert got[R_MUTED["content"]]["check"] == {"none": "inactive"}


R_CMT_BAD_Q = rule(56, "规则坏题：标题不超过 20 字, 评论里带上示例牌")
R_CMT_BAD_CODE = rule(57, "规则坏码：标题不用空着的禁词, 评论里带上示例牌")


def test_doubt5_a_broken_title_or_body_part_is_not_called_comments_only(monkeypatch):
    """疑点 5: 一道只问评论的题(不发) + 标题 / 正文那部分坏了(题的形状不对; 编出来的代码 rulecheck 不收)。check_rules 把
    前一条数进「缓存题目形状不对」(questions_unchecked)、不数进 code_unavailable, 后一条数进 code_refused —— 不是只看
    评论或话题。页面原来写「只看评论或话题」, 改写「编出来的检查用不了」。"""
    bad_q = _questions_result(R_CMT_BAD_Q["id"], _sha(R_CMT_BAD_Q), Q_COMMENT, Q_TITLE)
    bad_q["questions"][1] = {**bad_q["questions"][1], "pass_if": "也许"}
    bad_code = {**_questions_result(R_CMT_BAD_CODE["id"], _sha(R_CMT_BAD_CODE), Q_COMMENT),
                "code": {"kind": "forbidden_word", "words": [], "where": ["title"]}}
    db = client([R_A, R_CMT_BAD_Q, R_CMT_BAD_CODE], compiles=[stored(R_A, RES_A), stored(R_CMT_BAD_Q, bad_q),
                                                             stored(R_CMT_BAD_CODE, bad_code)],
                versions=[version(1, 1, "2026-11-20T00:00:00+00:00")])
    _jev_writes_the_ledger(db, monkeypatch, lambda v, q: KEPT)
    out = core.check_rules(db, PROJ, [vid(1)], user_id=ME)
    assert out["rules"]["questions_unchecked_rules"] == [R_CMT_BAD_Q["id"]] and out["rules"]["code_refused"] == 1
    assert out["rules"].get("code_unavailable") == 1, "只有坏码那条的题全是问评论的"
    got = uses(db)
    assert got[R_CMT_BAD_Q["content"]]["check"] == got[R_CMT_BAD_CODE["content"]]["check"] == {"none": "broken"}
    assert "这条查不到(编出来的检查用不了, 现在没查)" in use_line(db, R_CMT_BAD_Q["content"])
    assert uses(client([R_COMMENT], compiles=[stored(R_COMMENT, _questions_result(
        R_COMMENT["id"], _sha(R_COMMENT), Q_COMMENT, Q_COMMENT_2))]))[R_COMMENT["content"]]["check"] == \
        {"none": "comments"}, "题全是问评论的、别的什么都没有的照旧是「只看评论或话题」"


# ── 6. 先看到规则本身(2026-12-13, WD-3) ──────────────────────────────────────────────────────────────

def test_the_first_rule_comes_before_the_long_notes_which_sit_in_a_closed_details():
    """第一次用的写手打开页面先看到规则(12-13): 说明一句不少, 都在页尾一个默认关着的「口径和怎么改」里(12-22, TV D-277);
    规则前面只有有事才出的那几样。"""
    db = client(_crowded())
    pg = page(db)
    out = viewpage.render_rules(pg, "n0nce")
    assert "governance" in pg and pg["governance"]["total"] >= 30 and not pg["governance"]["duplicate_clusters"]
    assert "class=\"gov\"" not in out, "体检过、没有重复也没有冲突: 不占地方"
    rest = out
    between = rest.split("</header>", 1)[1].split("<section", 1)[0]
    assert not between.strip(), "页头和第一块规则之间什么都没有"
    use_hint = viewpage._e(viewpage.USE_HINT.format(cap=pg["use"]["cap"], days=pg["use"]["days"]))
    state_hint = viewpage._e(viewpage._RULE_STATE_HINT)
    first_rule = rest.index("<article class=\"rule")
    d0, d1 = rest.index("<details class=\"more\">"), rest.rindex("</details>")
    assert rest.count(use_hint) == 1 and rest.count(state_hint) == 1, "说明一字不少、只说一次"
    assert first_rule < rest.index("<h2>软规则") < rest.index("<h2>项目总要求") < d0, "放在最后"
    assert d0 < rest.index(state_hint) < rest.index(use_hint) < d1, "两段长说明都在 <details> 里"
    doc = _Doc(rest)
    assert not any("open" in a for a in doc.named("details")), "默认关着"
    assert [t for tag, t in doc.text if tag == "summary"] == [viewpage.MORE_SUMMARY] == ["口径和怎么改"]
    assert "硬约束是不能违反的要求" in state_hint and "软规则是调性和习惯上的偏好, 适用的时候用" in state_hint
    # 标题那一行只有名字、条数和右边那一列的列名; 列名在一块里只写一次, 不是每条下面写一遍
    heads = re.findall(r"<div class=\"hd\">(.*?)</div>", rest)[:2]
    for name, head in zip(("硬约束", "软规则"), heads):
        n = sum(1 for r in pg["rules"] if (r["severity"] == "hard") is (name == "硬约束"))
        assert head == f"<h2>{name}<span class=\"n\">{n}</span></h2><span class=\"n\">近 30 天守住几篇</span>"
    assert "\n用没用上\n" not in words(db).split("口径和怎么改", 1)[0]
    css = out.split("<style", 1)[1].split("</style>", 1)[0]
    assert ".more summary{" in css and "\nsummary:focus-visible{" in css


def test_with_no_hard_rule_the_first_soft_rule_still_comes_first():
    out = viewpage.render_rules(page(client([rule(1, "规则丁：只有软规则")])), "n0nce")
    assert "<h2>硬约束<span class=\"n\">—</span></h2>" in out
    assert out.index("<article class=\"rule") < out.index("<details class=\"more\">") < out.index(viewpage._e(viewpage._RULE_STATE_HINT))


def test_the_column_name_follows_the_days_and_only_shows_with_the_use_cell():
    base = {"project": "示例项目丙", "rules": [{"content": "合成规则", "state": "生效中", "severity": "soft",
                                              "scope": "project", "use": {"next": "carried", "check": {"checked": 1, "held": 1}}}]}
    out = viewpage.render_rules(dict(base, use={"cap": 8, "days": 7}), "n")
    assert out.count("<span class=\"n\">近 7 天守住几篇</span>") == 1
    assert "近 7 天(北京时间)查过的稿子" in out.split("<details class=\"more\">", 1)[1]
    # 没有「用没用上」的(12-09 之前的页面数据): 列名、那一格、那一段说明都不出
    old = viewpage.render_rules({"project": "示例项目丙", "rules": [dict(base["rules"][0], use=None)]}, "n")
    assert "天守住几篇" not in old and "<p class=\"use\">" not in old and "<p class=\"met" not in old
    details = old.split("<details class=\"more\">", 1)[1].split("</details>", 1)[0]
    assert viewpage._e(viewpage._RULE_STATE_HINT) in details and viewpage.USE_HINT[:20] not in details


def test_the_cell_draws_a_bar_a_dash_or_an_amber_dash_and_never_a_zero():
    """右边那一格(12-22, TV D-277): 有数的画条、写「守住/查过」; 查不到、没查过的是「—」; 没读到的「—」标黄, 规则前面另有一句。"""
    def one(**use):
        r = {"content": "合成规则", "state": "生效中", "severity": "soft", "scope": "project", "use": dict({"next": "carried"}, **use)}
        return viewpage.render_rules({"project": "示例项目丙", "use": {"cap": 8, "days": 30}, "rules": [r, dict(r, use={
            "next": "carried", "check": {"checked": 2, "held": 2}})]}, "n")
    got = one(check={"checked": 11, "held": 8})
    assert ("<p class=\"met\" title=\"近 30 天查了 11 篇、守住 8 篇\"><meter min=\"0\" max=\"11\" value=\"8\" "
            "aria-label=\"近 30 天查了 11 篇、守住 8 篇\"></meter><b>8/11</b></p>") in got and "class=\"note\"" not in got
    assert "<span class=\"chip\">部分</span><meter" in one(check={"checked": 3, "held": 3, "partial": "code"})
    for check in ({"checked": 0, "held": 0}, {"none": "code"}):
        got = one(check=check)
        assert "aria-label" in got and ">—</b>" in got and "met un" not in got and "0/0" not in got and "class=\"note\"" not in got
    got = one(check=None)
    assert "<p class=\"met un\"" in got and "<p class=\"note\">有 1 条规则近 30 天守住几篇, 这次没读到。刷新页面再看。</p>" in got
    got = one(next=None, check={"checked": 2, "held": 1})
    assert "<p class=\"note\">有 1 条规则下一批带不带, 这次没读到。刷新页面再看。</p>" in got and "met un" not in got
