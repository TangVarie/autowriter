"""规定页本周方向并轨背景卡 + 个人层评论规则提醒 + 已配导出项目 next_step 提示（2026-12-15 加，P3）。

全是合成数据：项目名、方向、规则原文都是示例；不连真库、不发请求。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from deskcore import core, identity
from tests.fakes import FakeClient

ME = "44444444-4444-4444-8444-444444444444"
PROJ = "aaaaaaaa-0000-4000-8000-0000000000c1"
EXP = 1_900_000_000
NOW = datetime(2026, 12, 15, 4, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    monkeypatch.setattr(core, "_utcnow", lambda: NOW)
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)
    monkeypatch.delenv(core.CONTEXT_CARD_ENV, raising=False)


def _db(contexts=(), rules=()):
    proj = {"id": PROJ, "name": "示例项目丙-产品向", "owner_id": ME, "system_prompt": "示例总要求",
            "calibration_notes": "", "default_params": "{}"}
    return FakeClient(rows={"projects": [proj], "memories": list(rules), "project_context": list(contexts)})


def _fresh(db):
    return core.rules_page_data(db, PROJ, EXP)["freshness"]


def test_weekly_direction_falls_back_to_background_card_only_when_card_switch_on(monkeypatch):
    ready = {"id": "cccccccc-0000-4000-8000-000000000001", "project_id": PROJ, "version": 2,
             "status": "ready", "direction": "示例方向",
             "card": {"direction": "示例卡内方向"}}
    no_dir = {"id": "cccccccc-0000-4000-8000-000000000002", "project_id": PROJ, "version": 2,
              "status": "ready", "card": {"direction": "   "}}
    # 开关关着: 即使有卡有方向也不出本周方向
    got = _fresh(_db(contexts=[ready]))
    assert got["card_in_brief"] is False and got["has_background_card"] is True
    assert "weekly_direction" not in got
    monkeypatch.setenv(core.CONTEXT_CARD_ENV, "1")
    got = _fresh(_db(contexts=[ready]))
    assert got["weekly_direction"] == core.RULES_PAGE_WEEKLY_CARD_DIRECTION
    assert got["weekly_direction"] == "已随项目背景卡同步（见本页「我的背景卡」）"
    assert "weekly_direction" not in _fresh(_db(contexts=[no_dir])), "卡里 direction 空着不算"
    assert "weekly_direction" not in _fresh(_db(contexts=[]))
    # 只在 direction 列、card 里没有也算卡内方向非空
    col_only = {"id": "cccccccc-0000-4000-8000-000000000003", "project_id": PROJ, "version": 3,
                "status": "ready", "direction": "只写在 direction 列"}
    assert _fresh(_db(contexts=[col_only]))["weekly_direction"] == core.RULES_PAGE_WEEKLY_CARD_DIRECTION


def test_team_weekly_rule_still_wins_over_card(monkeypatch):
    monkeypatch.setenv(core.CONTEXT_CARD_ENV, "1")
    ready = {"id": "cccccccc-0000-4000-8000-000000000001", "project_id": PROJ, "version": 2,
             "status": "ready", "card": {"direction": "示例卡内方向"}}
    rule = {"id": "11111111-2222-4222-8222-000000000001", "content": "评论区：本周方向：看这里",
            "severity": "soft", "scope": "project", "project_id": PROJ, "user_id": ME,
            "status": "confirmed", "memory_type": "rule", "muted_until": None, "rule_kind": None,
            "rule_payload": None, "created_at": "2026-12-01T03:00:00+00:00", "frequency": 1,
            "applicability": None, "embedding": [0.1], "source_feedback": "deskcore", "layer": "team"}
    got = _fresh(_db(contexts=[ready], rules=[rule]))
    assert got["weekly_direction"] == core.RULES_PAGE_WEEKLY_DIRECTION


def test_personal_comment_rule_gets_layer_reminder_but_team_rule_does_not():
    db = _db()
    out = core.record_rule(db, PROJ, "评论区：不要带外链", user_id=ME)
    assert out["layer"] == "personal"
    assert "个人层" in out["warning"] and "其他写评论的同事看不到" in out["warning"]
    assert "share 分享给他们" in out["warning"], "想让同事也用, 自己分享, 不找负责人(§3.69)"
    team = core.record_rule(db, PROJ, "评论区：不要刷屏", user_id=ME, layer="team")
    assert "warning" not in team or "个人层" not in str(team.get("warning"))
    plain = core.record_rule(db, PROJ, "标题不超过二十字", user_id=ME)
    assert "warning" not in plain or "个人层" not in str(plain.get("warning"))


def test_personal_comment_check_where_comments_also_reminds():
    db = _db()
    out = core.record_rule(db, PROJ, "回复里不要提及价格",
                           check={"kind": "forbidden_word", "words": ["示例价格"], "where": ["comments"]},
                           user_id=ME)
    assert out["layer"] == "personal" and out["given_when_writing_comments"] is True
    assert "个人层" in out.get("warning", "")


def test_export_hint_only_for_configured_project_with_credentials(monkeypatch):
    def client(target=True):
        params = {"feishu_export": {"app_token": "bascDEMOAPP", "table_id": "tblDEMOHERE",
                                    "content_column": "笔记"}} if target else {}
        c = FakeClient(rows={"projects": [{"id": PROJ, "name": "示例项目丙-产品向", "owner_id": ME,
                                           "system_prompt": "示例总要求",
                                           "default_params": json.dumps(params, ensure_ascii=False)}]})
        return c

    monkeypatch.setattr(core, "_kick_rule_compile", lambda *a, **k: "off")
    # 凭证没配: 配了导出目标也不加提示
    monkeypatch.delenv("DESKCORE_FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("DESKCORE_FEISHU_APP_SECRET", raising=False)
    import deskcore.feishuexport as fx
    monkeypatch.setattr(core, "_judge_committed", lambda *a, **k: {"results": []})
    monkeypatch.setattr(core, "_shadow_human", lambda *a, **k: None)
    monkeypatch.setattr(core, "_rule_sweep", lambda *a, **k: None)
    monkeypatch.setattr(core, "_revision_rule_recheck", lambda *a, **k: None)
    monkeypatch.setattr(core, "_cross_project_shadow_bounded", lambda *a, **k: {})
    monkeypatch.setattr(core, "_record_commit_metrics", lambda *a, **k: (None, {}))
    monkeypatch.setattr(core, "_schedule_revision_recheck", lambda *a, **k: None)
    monkeypatch.setattr(core, "_schedule_shadow_human", lambda *a, **k: None)
    monkeypatch.setattr(core, "_schedule_rule_sweep", lambda *a, **k: None)
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)
    assert fx.credentials() is None
    out = core.commit_drafts(client(), PROJ, [{"title": "示例标题甲", "body": "这是一段完全合成的正文内容" * 4}], user_id=ME)
    assert "导出到飞书" not in (out.get("next_step") or "")
    assert core.PASTE_TO_FEISHU_STEP in out["next_step"], "导不了的照旧叫用户自己贴"
    monkeypatch.setenv("DESKCORE_FEISHU_APP_ID", "cli_demo")
    monkeypatch.setenv("DESKCORE_FEISHU_APP_SECRET", "sec_demo")
    out_cfg = core.commit_drafts(client(True), PROJ, [{"title": "示例标题乙", "body": "另一段完全合成的正文内容" * 4}], user_id=ME)
    assert core.FEISHU_EXPORT_NEXT_STEP_HINT in (out_cfg.get("next_step") or "")
    assert core.PASTE_TO_FEISHU_STEP not in out_cfg["next_step"], "同一条里不能又说自己贴、又说能导出"
    out_plain = core.commit_drafts(client(False), PROJ, [{"title": "示例标题丙", "body": "第三段完全合成的正文内容" * 4}], user_id=ME)
    assert "导出到飞书" not in (out_plain.get("next_step") or "")
    assert core.PASTE_TO_FEISHU_STEP in out_plain["next_step"]


def test_the_model_is_told_to_remind_once_and_why():
    """2026-12-29(§3.70): 上线三周只有试导的那两次。原来协议写「他没说就不调，也不问」, 能导出只写在给模型看的 next_step 里,
    写手从没见过这句。现在协议叫模型提醒一次, 那一句话由写作台给, 说得出为什么要导。"""
    from deskcore import tools as T
    said, hint = core.FEISHU_EXPORT_REMINDER, core.FEISHU_EXPORT_NEXT_STEP_HINT
    assert "「导出到飞书」" in said and "稿件编号" in said and "哪条帖是哪篇稿写的" in said
    assert not [w for w in ("next_step", "version", "export", "存档", "对回") if w in said], "工程的说法不念给写手"
    assert said in hint and "提醒用户一次" in hint and "不用等他回答" in hint and "点了头才调 export_to_feishu" in hint
    body = T.PROTOCOL_PATH.read_text(encoding="utf-8")
    part = body[body.index("**导出到飞书。**"):body.index("返回值里 `unattributed` 非零")]
    for must in ("说这个项目能导出时", "提醒用户一次", "哪条帖是哪篇稿写的", "到此为止", "没说能导出的项目也不提", "他没说就不调"):
        assert must in part, must
    for doc in (body, T.score_drafts.__doc__, T.export_to_feishu.__doc__):
        assert "不调，也不问" not in doc and "也不主动问" not in doc, "老说法还在的话, 模型会照它不提醒"
