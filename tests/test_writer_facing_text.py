"""回给模型、要它转告写手的话里, 不许有工程指令(2026-10-30 发布收尾)。

写手的反馈是写作台"像没做完": 每场开头和每批交付都听到一串看不懂、也做不了的话 ——
「跑 `python -m deskcore.cli backfill --project <id>` 补上」「要运维配 JUDGE_URL」「要运维 tv-map add」
「服务端日志有堆栈」。模型照念, 因为那就写在它要转告的字段里(degraded_note / next_step / detail / note / warning)。
写手手里没有任何一步能补这些, 而且写作台本来就没有要写手做的那一步(D-120)。

所以这里钉的是**形态**: 把查重降级、规则没编译、判定没接上、存档半途失败这些路径都走一遍, 把返回值里
**每一个字符串值**(键名是机器字段, 不算)拿出来, 不许出现命令、环境变量、迁移号、表名或"找运维 / 工程侧"。
工程上要的那句补救照样有, 只是改进了日志(这里也顺手断言它还在, 免得"删掉"冒充"挪走")。

布尔 / 计数这些机器字段(semantic_degraded / uncompiled_reason / judge_status …)保持原样, 也在这里断言。
"""

from __future__ import annotations

import logging
import threading

import pytest

import config
from deskcore import core, store, tools as T
from tests.fakes import FakeClient
from tests.test_rule_compile import ME, PROJ, make_client, mem

import dedup

# 不许出现在念给写手的话里的东西。"reembed --" 带空格和横杠: 工具名 reembed_my_rules 是模型自己能调的, 不算。
FORBIDDEN = ("python -m", "deskcore.cli", "backfill", "tv-map", "reembed --", "compile-rules",
             "运维", "工程侧", "转给工程", "服务端日志", "服务日志", "堆栈", "migrations/",
             "GOOGLE_API_KEY", "JUDGE_URL", "JUDGE_API_KEY", "RULE_COMPILE_AUTO", "tv_project_map", "pgvector")

BODIES = [
    ("秋招投了六十份简历没回音", "投到第六十份的时候我开始怀疑是不是邮箱坏了, 后来发现坏的是简历第一行。" * 4),
    ("绩点二点八也拿到了终面", "绩点这东西在群面之后就没人再提了, 面试官只问我上一段实习做成了什么。" * 4),
]


def _strings(obj, path="$"):
    """返回值里所有的字符串值, 连同它在哪。键名不算(那是机器字段)。"""
    if isinstance(obj, str):
        yield path, obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _strings(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            yield from _strings(v, f"{path}[{i}]")


def _assert_writer_safe(out, where: str) -> None:
    bad = [(p, f, s[:160]) for p, s in _strings(out) for f in FORBIDDEN if f in s]
    assert not bad, f"{where}: 念给写手的话里有工程指令: {bad}"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    """不接判定、不接 embedding、不起后台补编 —— 正好是这几条降级路径。"""
    monkeypatch.setattr(config, "JUDGE_URL", "")
    monkeypatch.setattr(config, "RULE_COMPILE_AUTO", False)
    monkeypatch.setattr(core, "_RULE_COMPILE_STATE", {})
    monkeypatch.setattr(core, "_RULE_COMPILE_FAILED", {})
    monkeypatch.setattr(core, "_RULE_COMPILE_SLOTS", threading.BoundedSemaphore(1))
    monkeypatch.setattr(core, "_RULE_COMPILE_JEV", {"slow_until": 0.0})
    monkeypatch.setattr(core, "_RULE_COMPILE_INFLIGHT", {})
    monkeypatch.setattr(dedup, "embeddings_available", lambda: False)


# ══════════════════════════════════════════════════════════════════════
# 1 · 一场写作从头走到尾: 开项目 → 发牌 → 查重 → 存档 → 规则检查
# ══════════════════════════════════════════════════════════════════════

def test_a_whole_session_in_degraded_mode_says_nothing_an_engineer_should_do(monkeypatch, caplog):
    """embedding 不可用(查重降级)、指纹库是空的、发牌 / 存档的 RPC 都不在(非原子)、判定没接、
    项目里有还没编译的规则 —— 每一个工具的返回都照样能念给写手听。"""
    c = make_client([mem(8, "示例硬规则: 刚记下还没编", severity="hard"), mem(9, "示例软规则: 也还没编")], [])
    monkeypatch.setattr(core, "sb", lambda: c)

    with caplog.at_level(logging.WARNING):
        brief = T.open_project(PROJ, _user_id=ME)
        _assert_writer_safe(brief, "open_project")
        assert brief["p0"], "简报本身照常"

        drawn = T.draw_angles(PROJ, 2, _user_id=ME)
        _assert_writer_safe(drawn, "draw_angles")
        keys = [a["angle_key"] for a in drawn["angles"]]
        drafts = [{"title": t, "body": b, "angle_key": k} for (t, b), k in zip(BODIES, keys)]

        checked = T.check_drafts(PROJ, drafts, _user_id=ME)
        _assert_writer_safe(checked, "check_drafts")
        s = checked["summary"]
        assert s["semantic_degraded"] is True, "机器字段照旧"
        assert s["degraded_note"] == "这次标题语义查重没跑全, 已记下; 交付照常, 不用你做什么。"
        assert s["empty_history_warning"]

        scored = T.score_drafts(PROJ, drafts, _user_id=ME)
        _assert_writer_safe(scored, "score_drafts")
        assert scored["written"] == 2
        assert scored["gate_summary"]["semantic_degraded"] is True
        assert scored["judge"]["summary"] == {"not_configured": 2}

        ruled = T.check_rules(PROJ, scored["check_rules_version_ids"], _user_id=ME)
        _assert_writer_safe(ruled, "check_rules")
        assert ruled["rules"]["uncompiled_reason"] == "judge_not_configured", ruled["rules"]
        assert "这次查不了" in ruled["next_step"]

    # 补救没丢: 挪进了日志
    assert "backfill --project" in caplog.text, "空指纹库的补救命令要进日志"
    assert "JUDGE_URL" in caplog.text, "没配 Jev 的原因要进日志"


# ══════════════════════════════════════════════════════════════════════
# 2 · 查重降级的几种来路
# ══════════════════════════════════════════════════════════════════════

def _fp(rid, *, vec=None):
    return {"id": rid, "project_id": PROJ, "title": f"历史标题{rid}", "opening": "",
            "title_embedding": list(vec) if vec else None,
            "embedding_model": dedup.EMBEDDING_MODEL if vec else None,
            "opening_hash": None, "ngram_hashes": [], "created_at": "2026-10-30T00:00:00Z"}


def _desk(history=()) -> FakeClient:
    return FakeClient(rows={"projects": [{"id": PROJ, "name": "p", "owner_id": ME, "calibration_notes": "",
                                          "tactics": "[]", "custom_roles": []}],
                            "draft_fingerprints": list(history)})


def test_history_rows_without_vectors_degrade_quietly(monkeypatch, caplog):
    """有标题的历史行没向量: degraded 照报(机器字段), 写手听到的是一句"没跑全、已记下"; reembed 的指路进日志。"""
    monkeypatch.setattr(dedup, "embeddings_available", lambda: True)
    monkeypatch.setattr(dedup, "embed_texts", lambda ts: [[0.3, 0.4] for _ in ts])
    c = _desk([_fp("a", vec=(0.4, -0.3)), _fp("no-vec")])
    with caplog.at_level(logging.WARNING, logger="deskcore.core"):
        out = core.check_drafts(c, PROJ, [{"title": t, "body": b} for t, b in BODIES], user_id=ME)
    _assert_writer_safe(out, "check_drafts")
    assert out["summary"]["semantic_degraded"] is True and out["summary"]["history_missing_embedding"] == 1
    assert out["summary"]["degraded_note"] == "这次标题语义查重没跑全, 已记下; 交付照常, 不用你做什么。"
    assert f"reembed --project {PROJ}" in caplog.text


def test_truncated_history_warning_is_writer_safe(monkeypatch, caplog):
    """Python 兜底路径撞到上限: 照样说"只比了最近这些", 但"下推到数据库 / migrations/004"只进日志。"""
    monkeypatch.setattr(store, "fingerprints", lambda sb, pid, limit=4000: ([_fp("a")], True))
    with caplog.at_level(logging.WARNING, logger="deskcore.core"):
        out = core.check_drafts(_desk(), PROJ, [{"title": BODIES[0][0], "body": BODIES[0][1]}], user_id=ME)
    _assert_writer_safe(out, "check_drafts")
    assert out["summary"]["history_truncated"] is True and out["summary"]["history_truncated_warning"]
    assert "migrations/004" in caplog.text


def test_score_drafts_embedding_failure_is_writer_safe(monkeypatch, caplog):
    """配了 embedding 却没拿到向量: 写手听到"这次没算出来、已记下", reembed 命令进日志。"""
    monkeypatch.setattr(dedup, "embeddings_available", lambda: True)
    monkeypatch.setattr(dedup, "embed_texts", lambda ts: None)
    c = _desk()
    c.rpc_impl["deskcore_commit_fingerprints"] = lambda args: [
        {"idx": i, "status": core.COMMIT_STATUS_INSERTED, "collided_with": None, "detail": None}
        for i in range(len(args.get("_rows") or []))]
    with caplog.at_level(logging.WARNING, logger="deskcore.core"):
        out = core.commit_drafts(c, PROJ, [{"title": BODIES[0][0], "body": BODIES[0][1]}], user_id=ME)
    _assert_writer_safe(out, "score_drafts")
    assert out["written"] == 1 and out["embedding_warning"]
    assert f"reembed --project {PROJ}" in caplog.text


# ══════════════════════════════════════════════════════════════════════
# 3 · 规则没编译 / 读不出来: next_step 只说"这次查不了", 不叫人去配什么
# ══════════════════════════════════════════════════════════════════════

V1 = "cccccccc-0000-4000-8000-0000000000c1"


def _version(vid=V1):
    return {"id": vid, "title": BODIES[0][0], "body": BODIES[0][1],
            "items": {"id": f"item-{vid[:8]}", "batches": {"project_id": PROJ}}}


def _rules_client(*, maps=True):
    return make_client([mem(8, "示例规则: 刚记下还没编", severity="hard")], [], maps=maps,
                       versions=[_version()])


@pytest.mark.parametrize("case, reason", [
    ("judge_not_configured", "judge_not_configured"),
    ("no_tv_map", "no_tv_map"),
    ("auto_off", "auto_off"),
])
def test_rules_not_compiled_paths_are_writer_safe(monkeypatch, caplog, case, reason):
    if case != "judge_not_configured":
        monkeypatch.setattr(config, "JUDGE_URL", "https://judge.example.invalid/")
        monkeypatch.setattr(config, "JUDGE_API_KEY", "jk-test")
    c = _rules_client(maps=case != "no_tv_map")
    with caplog.at_level(logging.WARNING, logger="deskcore.core"):
        out = core.check_rules(c, PROJ, [V1], user_id=ME)
    _assert_writer_safe(out, f"check_rules[{case}]")
    assert out["status"] == "nothing_to_check" and out["rules"]["uncompiled_reason"] == reason, out["rules"]
    assert "这次查不了" in out["next_step"] and "已记下" in out["next_step"]
    # 补救去了日志
    want = {"judge_not_configured": "JUDGE_URL", "no_tv_map": "tv-map add", "auto_off": "compile-rules"}[case]
    assert want in caplog.text, caplog.text


def test_unreadable_rule_compiles_is_writer_safe():
    c = _rules_client()
    c.missing_columns = {"rule_compiles": {"memory_id"}}
    out = core.check_rules(c, PROJ, [V1], user_id=ME)
    _assert_writer_safe(out, "check_rules[unreadable]")
    assert out["status"] == "error" and out["next_step"] == core.CHECK_RULES_UNREADABLE_STEP


def test_compile_rules_cli_keeps_the_remedy():
    """CLI 的 compile-rules 是工程侧自己看的: 没接 tv-map 时那句补救命令照样要在(ops_detail)。"""
    ctx = core._judge_project_context(_rules_client(maps=False), PROJ)
    assert ctx["project"] is None
    _assert_writer_safe({"detail": ctx["detail"]}, "judge detail")
    assert "tv-map add" in ctx["ops_detail"]


# ══════════════════════════════════════════════════════════════════════
# 4 · 其它直接念给写手的兜底话
# ══════════════════════════════════════════════════════════════════════

def test_safe_read_fallback_hint_is_writer_safe():
    out = T._safe(lambda: 1 / 0)
    assert out["error"].startswith("ZeroDivisionError")
    _assert_writer_safe({"hint": out["hint"]}, "_safe hint")


def test_safe_read_fallback_never_echoes_exception_text(caplog):
    # 同 app.py 的 X1a: 异常原文(PostgREST 的 "Failing row contains (…)" 就是整行稿子)不回给模型、也不进日志 —— 只回类型 + ref
    marker = "MARKER-整行稿子-不该出去"

    class FakeAPIError(Exception):
        code = "23514"

    def boom():
        raise FakeAPIError(f'Failing row contains ({marker})')

    with caplog.at_level(logging.DEBUG, logger="deskcore.tools"):
        out = T._safe(boom)
    assert out["error"].startswith("FakeAPIError (ref ") and marker not in out["error"]
    assert out["hint"] == "写稿可以继续, 但这次没拿到这部分数据; 已记下, 不用你做什么"
    ref = out["error"].split("(ref ", 1)[1].rstrip(")")
    assert len(ref) == 8
    logged = "\n".join(r.getMessage() + (r.exc_text or "") for r in caplog.records)
    assert marker not in logged, "异常消息不进日志"
    assert ref in logged and "FakeAPIError" in logged and "code=23514" in logged and "boom" in logged
    assert all(r.exc_info is None for r in caplog.records), "不带 exc_info(那会把 类型: 消息 那一行打出来)"
    # 归属校验的拒绝照旧原样上抛
    with pytest.raises(PermissionError):
        T._safe(lambda: (_ for _ in ()).throw(PermissionError("not yours")))


def test_safe_read_refusals_keep_their_next_step(monkeypatch, caplog):
    # ROC1.0 复审: 上面那条只管真故障。正常拒绝(同 app._EXPECTED_TOOL_ERRORS)的消息是写给模型的下一步, 不含库里的行,
    # 照旧回「类型: 消息」—— project_id 抄错时 my_rules / my_style / borrow_lessons 都要带上 PROJECT_NOT_FOUND_NEXT
    c = make_client([], [])
    monkeypatch.setattr(core, "sb", lambda: c)
    missing = "proj-not-in-desk"
    with caplog.at_level(logging.DEBUG, logger="deskcore.tools"):
        for name, call in (("my_rules", lambda: T.my_rules(missing, _user_id=ME)),
                           ("my_style", lambda: T.my_style(missing, _user_id=ME)),
                           ("borrow_lessons", lambda: T.borrow_lessons(missing, _user_id=ME))):
            out = call()
            assert out["error"].startswith("ProjectNotFound: "), (name, out)
            assert core.PROJECT_NOT_FOUND_NEXT in out["error"], (name, out)
            assert "(ref " not in out["error"], name
            _assert_writer_safe(out, name)
    refused = [r for r in caplog.records if "refused (degraded read)" in r.getMessage()]
    assert len(refused) == 3 and all(r.levelno == logging.WARNING for r in refused)
    assert all(r.exc_info is None for r in caplog.records), "正常拒绝不带堆栈"

    # my_style 读调校笔记的 CalibrationReadError: 「请用户找负责人看一下」这类提示同样原样回
    c.rows["user_calibration_notes"] = [{"project_id": PROJ, "user_id": ME, "notes": "旧笔记", "updated_at": None}]
    out = T.my_style(PROJ, _user_id=ME)
    assert out["error"].startswith("CalibrationReadError: 已有的调校笔记缺少版本"), out


def test_judge_draft_not_configured_is_writer_safe():
    out = core.judge_draft(_rules_client(), PROJ, BODIES[0][0], BODIES[0][1], user_id=ME)
    assert out["judge_status"] == "not_configured"
    _assert_writer_safe(out, "judge_draft")


# ══════════════════════════════════════════════════════════════════════
# 仿写比参考原文(2026-11-26, §3.39): 改判 warn 的 reason、本来就拦下的那篇多的那一句
# ══════════════════════════════════════════════════════════════════════

def test_reference_escalations_are_writer_safe(monkeypatch):
    from tests.test_check_drafts_reference import COPY, IMIT, MID, REF, REF_B
    c = _desk()
    monkeypatch.setattr(core, "sb", lambda: c)
    drafts = [{"title": "带爸妈出国没网", "body": COPY}, {"title": "换了个标题", "body": COPY},
              {"title": "东京那段路", "body": IMIT}]
    out = T.check_drafts(PROJ, drafts, reference_text=[REF_B, REF], _user_id=ME)
    assert [r["status"] for r in out["results"]] == ["warn", "reject", "pass"], "用例的前提: 改判、本批内拦下、没到线"
    assert "reference_note" in out["results"][1]
    _assert_writer_safe(out, "check_drafts[reference]")
    mild = T.check_drafts(PROJ, [{"title": "机场那一夜", "body": MID}], reference_text=REF, _user_id=ME)
    assert mild["results"][0]["decided_by"] == ["reference"]
    _assert_writer_safe(mild, "check_drafts[reference, mild]")
    over = T.check_drafts(PROJ, [{"title": "机场那一夜", "body": MID}], reference_text=[REF] * 4, _user_id=ME)
    assert over["summary"]["reference"]["skipped"] is True and "reference_skipped_note" in over
    _assert_writer_safe(over, "check_drafts[reference, over the limit]")
    for text in (T.REFERENCE_REASON, T.REFERENCE_REASON_STRONG, T.REFERENCE_NOTE, T.REFERENCE_NOTE_STRONG,
                 T.REFERENCE_SKIPPED_NOTE, T.CHECK_NEXT_STEP_WARN_REFERENCE):
        _assert_writer_safe({"text": text}, "tools.REFERENCE_* / CHECK_NEXT_STEP_WARN_REFERENCE")
