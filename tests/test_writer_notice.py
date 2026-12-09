"""deskcore/writernotice.py 全员更新通知回归测试(含写稿 + 评论写手, W-76 / D-208)。"""

from __future__ import annotations

import json

import pytest

from deskcore import core, tools, writernotice

ME = "11111111-1111-4000-8000-000000000001"
KEY_A = "aaaa1111bbbb2222"
KEY_B = "cccc3333dddd4444"


@pytest.fixture(autouse=True)
def _clean_notice(monkeypatch):
    monkeypatch.delenv(writernotice.ENV_VAR, raising=False)
    writernotice.reset()
    yield
    writernotice.reset()


def _env(cfg: dict) -> dict[str, str]:
    return {writernotice.ENV_VAR: json.dumps(cfg, ensure_ascii=False)}


def test_disabled_by_default():
    assert writernotice.for_entry("open_project", writer_key=KEY_A) is None
    assert writernotice.for_entry("comments_for", writer_key=KEY_A) is None
    assert writernotice.status() == {"enabled": False, "status": "off"}


def test_audiences_cover_posts_comments_and_all():
    env_all = _env({"id": "n-all", "message": "全员更新通知"})
    for idx, entry in enumerate(("list_projects", "open_project", "comments_for")):
        got = writernotice.for_entry(entry, writer_key=f"w-{idx}", now=1000.0, env=env_all)
        assert got is not None and got["id"] == "n-all" and got["message"] == "全员更新通知"
        assert got["action"] == writernotice.NOTICE_ACTION

    env_comments = _env({"id": "n-c", "message": "仅评论通知", "audience": "comments"})
    assert writernotice.for_entry("open_project", writer_key=KEY_A, now=1000.0, env=env_comments) is None
    assert writernotice.for_entry("list_projects", writer_key=KEY_A, now=1000.0, env=env_comments) is None
    assert writernotice.for_entry("comments_for", writer_key=KEY_A, now=1000.0, env=env_comments)["id"] == "n-c"

    env_posts = _env({"id": "n-p", "message": "仅写稿通知", "audience": "posts"})
    assert writernotice.for_entry("comments_for", writer_key=KEY_A, now=1000.0, env=env_posts) is None
    assert writernotice.for_entry("list_projects", writer_key=KEY_A, now=1000.0, env=env_posts)["id"] == "n-p"
    assert writernotice.for_entry("open_project", writer_key=KEY_B, now=1000.0, env=env_posts)["id"] == "n-p"


def test_per_writer_dedup_same_turn_grace_repeat_and_id_change():
    env = _env({"id": "w76-v1", "message": "更新内容"})
    # 写手 A 先 list_projects 再 30s 内 open_project → 宽限内两次都带
    assert writernotice.for_entry("list_projects", writer_key=KEY_A, now=1000.0, env=env) is not None
    assert writernotice.for_entry("open_project", writer_key=KEY_A, now=1030.0, env=env) is not None
    # 超过 60s 宽限且 repeat_hours=0 → 静默
    assert writernotice.for_entry("open_project", writer_key=KEY_A, now=1061.0, env=env) is None
    # 写手 B 独立计数, 照常收到
    assert writernotice.for_entry("comments_for", writer_key=KEY_B, now=1061.0, env=env) is not None

    # 换新 id → 写手 A 再收到一次
    env2 = _env({"id": "w76-v2", "message": "第二次通知"})
    assert writernotice.for_entry("open_project", writer_key=KEY_A, now=1070.0, env=env2)["id"] == "w76-v2"

    # repeat_hours=1 → 间隔满 1 小时再发一次
    env_rep = _env({"id": "w76-rep", "message": "周期提醒", "repeat_hours": 1})
    assert writernotice.for_entry("open_project", writer_key=KEY_A, now=2000.0, env=env_rep) is not None
    assert writernotice.for_entry("open_project", writer_key=KEY_A, now=2100.0, env=env_rep) is None
    assert writernotice.for_entry("open_project", writer_key=KEY_A, now=5600.0, env=env_rep) is not None


def test_expires_at_stops_delivery_and_updates_status():
    env = _env({"id": "w76-exp", "message": "限时通知", "expires_at": "2026-12-20T00:00:00Z"})
    before = 1797600000.0  # 2026-12-18T13:20:00Z
    after = 1797800000.0   # 2026-12-20T20:53:20Z
    assert writernotice.status(now=before, env=env) == {
        "enabled": True, "status": "active", "id": "w76-exp", "audience": "all",
    }
    assert writernotice.for_entry("open_project", writer_key=KEY_A, now=before, env=env) is not None
    assert writernotice.for_entry("open_project", writer_key=KEY_B, now=after, env=env) is None
    st_after = writernotice.status(now=after, env=env)
    assert st_after == {"enabled": False, "status": "expired", "id": "w76-exp"}
    assert "限时通知" not in json.dumps(st_after, ensure_ascii=False)


@pytest.mark.parametrize("raw", [
    "not json at all",
    "[]",
    json.dumps({"id": "", "message": "空 id"}),
    json.dumps({"id": "x", "message": "   "}),
    json.dumps({"id": 123, "message": "非字符串 id"}),
    json.dumps({"id": "x", "message": ["非字符串正文"]}),
    json.dumps({"id": "x", "message": "ok", "audience": "unknown"}),
    json.dumps({"id": "x", "message": "ok", "audience": 42}),
    json.dumps({"id": "x", "message": "ok", "expires_at": "not-a-date"}),
    json.dumps({"id": "x", "message": "ok", "expires_at": 1234567890}),
    json.dumps({"id": "x", "message": "ok", "repeat_hours": True}),
    json.dumps({"id": "x", "message": "ok", "repeat_hours": -1}),
    json.dumps({"id": "x", "message": "ok", "repeat_hours": "NaN"}),
    json.dumps({"id": "x", "message": "ok", "repeat_hours": "inf"}),
])
def test_bad_config_never_raises_and_reports_bad_config(raw):
    env = {writernotice.ENV_VAR: raw}
    assert writernotice.for_entry("open_project", writer_key=KEY_A, env=env) is None
    assert writernotice.status(env=env) == {"enabled": False, "status": "bad_config"}


def test_status_omits_message_and_long_message_is_truncated():
    secret_msg = "机密公告正文-" + ("甲" * (writernotice.MAX_MESSAGE_CHARS + 200))
    env = _env({"id": "w76-long", "message": secret_msg})
    st = writernotice.status(env=env)
    assert st["enabled"] is True and "message" not in st and "机密公告" not in json.dumps(st, ensure_ascii=False)
    got = writernotice.for_entry("open_project", writer_key=KEY_A, env=env)
    assert len(got["message"]) == writernotice.MAX_MESSAGE_CHARS


def test_entry_tools_and_health_integrate_writer_notice(monkeypatch):
    monkeypatch.setenv(writernotice.ENV_VAR, json.dumps({
        "id": "w76-live", "message": "写作台已升级为团队层与个人层隔离。", "audience": "all",
    }, ensure_ascii=False))
    monkeypatch.setattr(core, "sb", lambda: object())
    monkeypatch.setattr(core, "list_projects", lambda sb, **kw: [{"id": "p1", "name": "示例项目"}])
    monkeypatch.setattr(core, "build_writing_brief",
                        lambda sb, pid, *, user_id=None, team_id=None, brief=None: {"project_name": "示例项目"})
    monkeypatch.setattr(core, "edit_digest", lambda *a, **k: None)
    monkeypatch.setattr(core, "comments_for", lambda sb, **kw: {"resolved": True, "post": {"title": "示例帖"}})

    lp = tools.list_projects(_user_id=ME, _caller_key_fp=KEY_A)
    assert lp["writer_notice"]["id"] == "w76-live"

    op = tools.open_project("p1", _user_id=ME, _caller_key_fp=KEY_A)
    assert list(op)[0] == "desk_first", "desk_first 仍在最前面"
    assert op["writer_notice"]["id"] == "w76-live", "同轮 60s 宽限内 open_project 也带上通知"

    cf = tools.comments_for(link="https://example.invalid/x", _user_id=ME, _caller_key_fp=KEY_B)
    assert list(cf)[0] == "desk_first"
    assert cf["writer_notice"]["id"] == "w76-live", "纯评论写手也能收到通知"

    # /health 带 writer_notice 状态但不泄正文
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    import deskcore.app as A

    r = TestClient(A.app, raise_server_exceptions=False).get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["writer_notice"] == {"enabled": True, "status": "active", "id": "w76-live", "audience": "all"}
    assert "团队层与个人层" not in r.text
