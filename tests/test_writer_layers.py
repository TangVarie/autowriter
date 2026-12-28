"""W-76 / D-208: 多写手团队层 vs 个人层隔离回归测试。

验证点:
  1. identity: DESKCORE_KEYS 的 team_id / team_rule_admin / key_fp 与 DESKCORE_DEFAULT_TEAM_ID、类型校验 fail-closed;
  2. 项目共享归属: 两位独立 user_id 的写手共享 team_id 项目, 外部人 403;
  3. 规则分层与权限:
     · record_rule 默认 layer="personal"(即使管理员也默认写个人层);
     · 普通写手写 layer="team" 或改/停用团队规则被拒(PermissionError), 零写入;
     · 团队规则管理员可写/改团队规则, 但也不能改另一位写手的个人规则;
     · 写手 A 的个人规则在写手 B 的 my_rules / build_writing_brief / rules_page_data 中完全不可见;
     · 缺 memories.layer 列(027 未跑)时, 独立写手写 personal 规则必须 fail-closed 报错, 绝不静默混进团队层;
  4. 规则展示页令牌 v3 与旧 v2 兼容性(v2 只看团队层, 不泄露任何写手个人规则);
  5. 个人调校笔记 / 精修 / 正负例各自独立, 同时共享 projects.calibration_notes 基线;
  6. 防撞车去重全队共享(仅返标题), 待归档账单按写手独立隔离;
  7. feishuexport 按 team_id 核项目归属;
  8. HTTP/MCP _inject_caller 剥离全部 5 个注入参数, 防客户端伪造 _team_rule_admin / _team_id / _user_id。
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone

import pytest

import db as aw_db
from deskcore import core, feishuexport, identity, viewpage
from tests.fakes import FakeClient

TEAM = "10000000-0000-4000-8000-000000000000"
WRITER_A = "20000000-0000-4000-8000-00000000000a"
WRITER_B = "20000000-0000-4000-8000-00000000000b"
OUTSIDER = "90000000-0000-4000-8000-000000000009"
PROJ = "30000000-0000-4000-8000-000000000001"
ITEM_A = "40000000-0000-4000-8000-00000000000a"
ITEM_B = "40000000-0000-4000-8000-00000000000b"


class _LayerFakeClient(FakeClient):
    """补充 style_edits 的 DB 默认值(distilled=False / created_at), 其余与 FakeClient 相同。"""

    def _execute(self, q):
        if q.table_name == "style_edits" and q.op == "insert":
            q.payload.setdefault("distilled", False)
            q.payload.setdefault("created_at", "2026-12-09T09:30:00+00:00")
        return super()._execute(q)


def _team_db(**extra_tables) -> FakeClient:
    rows = {
        "projects": [{
            "id": PROJ,
            "name": "示例项目",
            "brand": "示例品牌",
            "owner_id": TEAM,
            "system_prompt": "示例团队背景与总要求",
            "calibration_notes": "团队共享基线：整体克制真诚，不夸张。",
            "default_params": "{}",
            "created_at": "2026-10-01T00:00:00+00:00",
        }],
        "memories": [],
        "user_calibration_notes": [],
        "style_edits": [],
        "items": [],
        "versions": [],
        "batches": [],
        "draft_fingerprints": [],
        "angle_ledger": [],
        "rule_compiles": [],
        "tv_project_map": [],
        "tv_note_links": [],
        "tv_edit_diffs": [],
        "tv_edit_digest_acks": [],
        "project_context": [],
        "batch_metrics": [],
        "draft_snapshots": [],
    }
    rows.update(extra_tables)
    return _LayerFakeClient(rows=rows)


# ══════════════════════════════════════════════════════════════════════
# 1 · identity: team_id / team_rule_admin / key_fp / fail-closed 校验
# ══════════════════════════════════════════════════════════════════════

def test_identity_resolves_team_id_admin_and_key_fp(monkeypatch):
    monkeypatch.delenv("DESKCORE_ALLOW_ANONYMOUS", raising=False)
    monkeypatch.delenv("DESKCORE_API_KEY", raising=False)
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps({
        "k-writer-a-12345": {"user_id": WRITER_A, "team_id": TEAM, "name": "写手 A", "team_rule_admin": True},
        "k-writer-b-67890": {"user_id": WRITER_B, "team_id": TEAM, "name": "写手 B"},
        "k-legacy-single1": {"user_id": TEAM, "name": "兼容单人"},
    }))
    ok, msg = identity.auth_health()
    assert ok is True, msg

    ca = identity.resolve("k-writer-a-12345")
    assert ca.user_id == WRITER_A and ca.team_id == TEAM and ca.team_rule_admin is True
    assert ca.name == "写手 A" and ca.authenticated is True
    assert isinstance(ca.key_fp, str) and len(ca.key_fp) == 16 and "k-writer-a" not in ca.key_fp

    cb = identity.resolve("k-writer-b-67890")
    assert cb.user_id == WRITER_B and cb.team_id == TEAM and cb.team_rule_admin is False
    assert cb.key_fp and cb.key_fp != ca.key_fp

    cl = identity.resolve("k-legacy-single1")
    assert cl.user_id == TEAM and cl.team_id == TEAM and cl.team_rule_admin is True


def test_identity_default_team_id_for_single_key_and_anonymous(monkeypatch):
    monkeypatch.delenv("DESKCORE_KEYS", raising=False)
    monkeypatch.setenv("DESKCORE_DEFAULT_USER_ID", WRITER_B)
    monkeypatch.setenv("DESKCORE_DEFAULT_TEAM_ID", TEAM)
    monkeypatch.setenv("DESKCORE_API_KEY", "single-secret-key-999")
    monkeypatch.delenv("DESKCORE_ALLOW_ANONYMOUS", raising=False)
    c = identity.resolve("single-secret-key-999")
    assert c.user_id == WRITER_B and c.team_id == TEAM and c.team_rule_admin is False and c.key_fp

    monkeypatch.delenv("DESKCORE_API_KEY", raising=False)
    monkeypatch.setenv("DESKCORE_ALLOW_ANONYMOUS", "1")
    dev = identity.resolve(None)
    assert dev.user_id == WRITER_B and dev.team_id == TEAM and dev.team_rule_admin is False


@pytest.mark.parametrize("bad_entry, health_frag", [
    ({"user_id": WRITER_A, "team_id": "   ", "name": "写手 A"}, "team_id"),
    ({"user_id": WRITER_A, "team_id": 123, "name": "写手 A"}, "team_id"),
    ({"user_id": WRITER_A, "team_id": TEAM, "team_rule_admin": "true", "name": "写手 A"}, "team_rule_admin"),
    ({"user_id": WRITER_A, "team_id": TEAM, "team_rule_admin": 1, "name": "写手 A"}, "team_rule_admin"),
])
def test_identity_rejects_malformed_team_or_admin_fields_fail_closed(monkeypatch, bad_entry, health_frag):
    monkeypatch.delenv("DESKCORE_ALLOW_ANONYMOUS", raising=False)
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps({"k-bad-entry-12345": bad_entry}))
    ok, msg = identity.auth_health()
    assert ok is False and health_frag in msg
    with pytest.raises(identity.AuthError) as err:
        identity.resolve("k-bad-entry-12345")
    assert err.value.reason == "misconfigured"


# ══════════════════════════════════════════════════════════════════════
# 2 · 项目共享归属 + 规则团队层 / 个人层隔离与权限
# ══════════════════════════════════════════════════════════════════════

def test_project_access_shared_within_team_and_blocked_for_outsider():
    c = _team_db()
    c.rpc_impl["deskcore_fingerprint_counts"] = lambda a: []
    for w in (WRITER_A, WRITER_B):
        projs = core.list_projects(c, user_id=w, team_id=TEAM)
        assert [p["project_id"] for p in projs] == [PROJ]
        assert core.assert_project_access(c, PROJ, user_id=w, team_id=TEAM)["id"] == PROJ

    assert core.list_projects(c, user_id=OUTSIDER, team_id=OUTSIDER) == []
    with pytest.raises(PermissionError):
        core.assert_project_access(c, PROJ, user_id=OUTSIDER, team_id=OUTSIDER)


def test_rules_layer_isolation_and_permissions(monkeypatch):
    monkeypatch.setattr(core, "_kick_rule_compile", lambda *a, **k: "off")
    c = _team_db()

    # 写手 A(非管理员)默认记入个人层
    ra = core.record_rule(c, PROJ, "写手 A 个人习惯：开头直接讲具体场景",
                          user_id=WRITER_A, team_id=TEAM, team_rule_admin=False)
    assert ra["layer"] == "personal"
    assert c.rows["memories"][0]["user_id"] == WRITER_A
    assert c.rows["memories"][0]["layer"] == "personal"

    # 普通写手尝试写团队规则 → PermissionError，不落库
    with pytest.raises(PermissionError):
        core.record_rule(c, PROJ, "尝试偷写团队规则", layer="team",
                         user_id=WRITER_A, team_id=TEAM, team_rule_admin=False)
    assert len(c.rows["memories"]) == 1

    # 非法 layer 值 → RuleInputError
    with pytest.raises(core.RuleInputError):
        core.record_rule(c, PROJ, "非法层级", layer="org",
                         user_id=WRITER_A, team_id=TEAM, team_rule_admin=True)
    assert len(c.rows["memories"]) == 1

    # 团队规则管理员默认也写个人层，显式 layer="team" 才写团队层
    adm_personal = core.record_rule(c, PROJ, "管理员个人习惯：少用反问句",
                                    user_id=WRITER_A, team_id=TEAM, team_rule_admin=True)
    assert adm_personal["layer"] == "personal"
    rt = core.record_rule(c, PROJ, "团队底线：禁止医疗功效宣称",
                          severity="hard", layer="team",
                          user_id=WRITER_A, team_id=TEAM, team_rule_admin=True)
    assert rt["layer"] == "team"
    team_row = next(r for r in c.rows["memories"] if r["id"] == rt["memory_id"])
    assert team_row["user_id"] == TEAM and team_row["layer"] == "team"

    # 写手 B 记一条自己的个人规则
    rb = core.record_rule(c, PROJ, "写手 B 个人习惯：结尾给三条清单",
                          user_id=WRITER_B, team_id=TEAM, team_rule_admin=False)
    assert rb["layer"] == "personal"

    # 可见性隔离: A 看团队 + A 个人; B 看团队 + B 个人
    rules_a = core.my_rules(c, PROJ, user_id=WRITER_A, team_id=TEAM, team_rule_admin=True)
    rules_b = core.my_rules(c, PROJ, user_id=WRITER_B, team_id=TEAM, team_rule_admin=False)
    ids_a = {r["memory_id"] for r in rules_a["rules"]}
    ids_b = {r["memory_id"] for r in rules_b["rules"]}
    assert {rt["memory_id"], ra["memory_id"], adm_personal["memory_id"]} == ids_a
    assert {rt["memory_id"], rb["memory_id"]} == ids_b
    assert ra["memory_id"] not in ids_b and rb["memory_id"] not in ids_a

    # editable 标记准确性
    by_id_a = {r["memory_id"]: r for r in rules_a["rules"]}
    by_id_b = {r["memory_id"]: r for r in rules_b["rules"]}
    assert by_id_a[rt["memory_id"]]["editable"] is True
    assert by_id_b[rt["memory_id"]]["editable"] is False
    assert by_id_b[rb["memory_id"]]["editable"] is True

    # 简报也严格隔离个人规则
    monkeypatch.setattr(core, "_borrow_for_brief_bounded", lambda *a, **k: {
        "lessons": [], "status": "not_configured", "count": 0, "elapsed_ms": 0, "detail": "", "flywheel_arm": None})
    brief_b = core.build_writing_brief(c, PROJ, user_id=WRITER_B, team_id=TEAM)
    brief_b_json = json.dumps(brief_b, ensure_ascii=False)
    assert "团队底线：禁止医疗功效宣称" in brief_b_json
    assert "写手 B 个人习惯" in brief_b_json
    assert "写手 A 个人习惯" not in brief_b_json
    assert "管理员个人习惯" not in brief_b_json

    # set_rule_state 权限矩阵:
    # 1) B 改自己个人规则 → 成功
    out_b = core.set_rule_state(c, rb["memory_id"], "mute", days=7,
                                user_id=WRITER_B, team_id=TEAM, team_rule_admin=False)
    assert out_b["layer"] == "personal" and out_b["now"]["muted_until"]
    # 2) B 改团队规则 → PermissionError
    with pytest.raises(PermissionError):
        core.set_rule_state(c, rt["memory_id"], "mute", days=7,
                            user_id=WRITER_B, team_id=TEAM, team_rule_admin=False)
    # 3) B 改 A 的个人规则 → PermissionError
    with pytest.raises(PermissionError):
        core.set_rule_state(c, ra["memory_id"], "mute", days=7,
                            user_id=WRITER_B, team_id=TEAM, team_rule_admin=False)
    # 4) 管理员改 B 的个人规则 → PermissionError (管理员也不碰他人个人层!)
    with pytest.raises(PermissionError):
        core.set_rule_state(c, rb["memory_id"], "unmute",
                            user_id=WRITER_A, team_id=TEAM, team_rule_admin=True)
    # 5) 管理员改团队规则 → 成功
    out_adm = core.set_rule_state(c, rt["memory_id"], "mute", days=7,
                                  user_id=WRITER_A, team_id=TEAM, team_rule_admin=True)
    assert out_adm["layer"] == "team" and out_adm["now"]["muted_until"]


def test_personal_and_team_rules_with_same_content_do_not_collide(monkeypatch):
    monkeypatch.setattr(core, "_kick_rule_compile", lambda *a, **k: "off")
    c = _team_db()

    r_team = core.record_rule(c, PROJ, "段落控制在三行内", layer="team",
                              user_id=WRITER_A, team_id=TEAM, team_rule_admin=True)
    r_pers = core.record_rule(c, PROJ, "段落控制在三行内", layer="personal",
                              user_id=WRITER_A, team_id=TEAM, team_rule_admin=True)
    assert r_team["memory_id"] != r_pers["memory_id"]
    assert len(c.rows["memories"]) == 2
    # 同层同写手再记一次 → 原地更新不重复建行
    r_pers2 = core.record_rule(c, PROJ, "段落控制在三行内", severity="hard", layer="personal",
                               user_id=WRITER_A, team_id=TEAM, team_rule_admin=True)
    assert r_pers2["memory_id"] == r_pers["memory_id"] and len(c.rows["memories"]) == 2


def test_missing_layer_column_fails_closed_for_personal_rule(monkeypatch):
    monkeypatch.setattr(core, "_kick_rule_compile", lambda *a, **k: "off")
    c = _team_db()
    c.missing_columns["memories"] = {"layer"}
    with pytest.raises(RuntimeError, match="个人层规则"):
        core.record_rule(
            c, PROJ, "不该混进团队层的个人规则", layer="personal",
            user_id=WRITER_A, team_id=TEAM, team_rule_admin=False,
        )
    assert c.rows["memories"] == []
    # 直接调 db.upsert_memory(..., strict_layer=True) 同样拒绝降级
    with pytest.raises(RuntimeError, match="个人层规则"):
        aw_db.upsert_memory(
            c, scope="project", project_id=PROJ, user_id=WRITER_A,
            content="不该混进团队层的个人规则", source_feedback="deskcore",
            layer="personal", strict_layer=True,
        )
    assert c.rows["memories"] == []


# ══════════════════════════════════════════════════════════════════════
# 3 · 规则展示页 v3 令牌与 v2 向后兼容不泄露个人规则
# ══════════════════════════════════════════════════════════════════════

def test_viewpage_v3_token_and_rules_page_isolation():
    key = viewpage.derive_key("unit-test-secret-key")
    now = int(time.time())
    exp = now + 3600

    tok_v3 = viewpage.make_rules_writer_token(PROJ, WRITER_B, exp, key, team_rule_admin=False)
    opened = viewpage.open_rules_viewer_token(tok_v3, key, now)
    assert opened == {
        "project_id": PROJ, "expires_at": exp,
        "viewer_user_id": WRITER_B, "team_rule_admin": False, "key_fp": None, "version": 3,
    }

    tok_v2 = viewpage.make_rules_token(PROJ, exp, key)
    opened_v2 = viewpage.open_rules_viewer_token(tok_v2, key, now)
    assert opened_v2 == {
        "project_id": PROJ, "expires_at": exp,
        "viewer_user_id": None, "team_rule_admin": None, "key_fp": None, "version": 2,
    }

    # v4(2026-12-10, 规定页上停用 / 恢复): v3 那几样 + 钥匙指纹, 不带管理员标记(看现在的钥匙记录)
    tok_v4 = viewpage.make_rules_edit_token(PROJ, WRITER_B, "0123456789abcdef", exp, key)
    assert viewpage.open_rules_viewer_token(tok_v4, key, now) == {
        "project_id": PROJ, "expires_at": exp,
        "viewer_user_id": WRITER_B, "team_rule_admin": None, "key_fp": "0123456789abcdef", "version": 4,
    }
    assert tok_v4 != tok_v3 and viewpage.open_token(tok_v4, key, now) is None

    c = _team_db(memories=[
        {"id": "11111111-0000-4000-8000-000000000001", "project_id": PROJ, "scope": "project",
         "user_id": TEAM, "layer": "team", "memory_type": "rule", "status": "confirmed",
         "rule_kind": "hard", "content": "团队共用规则一条", "created_at": "2026-10-01T00:00:00+00:00"},
        {"id": "11111111-0000-4000-8000-00000000000a", "project_id": PROJ, "scope": "project",
         "user_id": WRITER_A, "layer": "personal", "memory_type": "rule", "status": "confirmed",
         "rule_kind": "soft", "content": "写手 A 私密个人规则", "created_at": "2026-10-02T00:00:00+00:00"},
        {"id": "11111111-0000-4000-8000-00000000000b", "project_id": PROJ, "scope": "project",
         "user_id": WRITER_B, "layer": "personal", "memory_type": "rule", "status": "confirmed",
         "rule_kind": "soft", "content": "写手 B 私密个人规则", "created_at": "2026-10-03T00:00:00+00:00"},
    ])
    c.rows["memories"].append({**c.rows["memories"][0], "id": "11111111-0000-4000-8000-0000000000ff", "severity": "hard",
                               "content": "团队硬约束一条"})
    # v3 以写手 B 查看: 只看到团队 + B 个人
    page_b = core.rules_page_data(c, PROJ, exp, viewer_user_id=WRITER_B, team_rule_admin=False)
    texts_b = {r["content"] for r in page_b["rules"]}
    assert texts_b == {"团队共用规则一条", "团队硬约束一条", "写手 B 私密个人规则"}
    by_text_b = {r["content"]: r for r in page_b["rules"]}
    assert by_text_b["团队硬约束一条"]["copy"] == "" and by_text_b["团队硬约束一条"].get("readonly") is True
    assert by_text_b["团队共用规则一条"]["copy"] and "readonly" not in by_text_b["团队共用规则一条"], "软的写手自己就能停(§3.69)"
    assert by_text_b["写手 B 私密个人规则"]["copy"], "本人个人规则可复制改动句"

    # v2 旧链接(viewer_user_id=None): 只看到团队层, 不泄露任何写手个人规则
    page_v2 = core.rules_page_data(c, PROJ, exp, viewer_user_id=None, team_rule_admin=False)
    texts_v2 = {r["content"] for r in page_v2["rules"]}
    assert texts_v2 == {"团队共用规则一条", "团队硬约束一条"}

    # v4 以写手 B 查看(现在的钥匙记录: 不是团队规则管理员): 看到的同 v3, 团队的硬约束只读, 软的只对自己关掉
    writer_b = identity.Caller(WRITER_B, "写手乙", True, team_id=TEAM, team_rule_admin=False, key_fp="0123456789abcdef")
    page_b4 = core.rules_page_data(c, PROJ, exp, viewer_user_id=WRITER_B, editor=writer_b)
    by_text_b4 = {r["content"]: r for r in page_b4["rules"]}
    assert set(by_text_b4) == texts_b
    assert by_text_b4["写手 B 私密个人规则"]["edit"]["op"] == "mute"
    assert "edit" not in by_text_b4["团队硬约束一条"] and by_text_b4["团队硬约束一条"].get("readonly") is True
    assert by_text_b4["团队共用规则一条"]["edit"]["op"] == "off_me"
    # 同一个人的钥匙记录变成团队规则管理员: 团队规则也有按钮(看现在的记录, 不看令牌)
    admin_b = identity.Caller(WRITER_B, "写手乙", True, team_id=TEAM, team_rule_admin=True, key_fp="0123456789abcdef")
    page_admin = core.rules_page_data(c, PROJ, exp, viewer_user_id=WRITER_B, editor=admin_b)
    assert {r["content"]: r for r in page_admin["rules"]}["团队硬约束一条"]["edit"]["op"] == "mute"
    # 钥匙记录已经换到别的团队: 同一张出错页
    moved = identity.Caller(WRITER_B, "写手乙", True, team_id=OUTSIDER, team_rule_admin=True, key_fp="0123456789abcdef")
    with pytest.raises(core.ViewNotFound):
        core.rules_page_data(c, PROJ, exp, viewer_user_id=WRITER_B, editor=moved)


# ══════════════════════════════════════════════════════════════════════
# 4 · 调校笔记 / 精修 / 正负例独立 + 共享项目基线
# ══════════════════════════════════════════════════════════════════════

def test_personal_calibration_edits_and_examples_isolated_with_shared_baseline():
    cas_calls: list[dict] = []

    def fake_style_cas(args):
        cas_calls.append(dict(args))
        uid = args["_user_id"]
        pid = args["_project_id"]
        existing = [r for r in c.rows["user_calibration_notes"]
                    if r["project_id"] == pid and r["user_id"] == uid]
        rev = "2026-12-09T10:00:00+00:00"
        if existing:
            existing[0]["notes"] = args["_notes"]
            existing[0]["updated_at"] = rev
        else:
            c.rows["user_calibration_notes"].append({
                "project_id": pid, "user_id": uid, "notes": args["_notes"], "updated_at": rev,
            })
        absorbed = 0
        for e in c.rows["style_edits"]:
            if e["id"] in (args.get("_edit_ids") or []) and e["user_id"] == uid and not e.get("distilled"):
                e["distilled"] = True
                absorbed += 1
        return [{"revision": rev, "edits_absorbed": absorbed}]

    batch_a = "50000000-0000-4000-8000-00000000000a"
    batch_b = "50000000-0000-4000-8000-00000000000b"
    c = _team_db(
        batches=[
            {"id": batch_a, "project_id": PROJ, "user_id": WRITER_A, "params": {}},
            {"id": batch_b, "project_id": PROJ, "user_id": WRITER_B, "params": {}},
        ],
        items=[
            {"id": ITEM_A, "batch_id": batch_a, "project_id": PROJ, "user_id": WRITER_A,
             "title": "A 的稿", "body": "正文 A", "batches.project_id": PROJ,
             "batches": {"project_id": PROJ, "params": {}},
             "versions": [{"id": "60000000-0000-4000-8000-00000000000a", "version_num": 1,
                           "title": "A 的稿", "body": "正文 A"}]},
            {"id": ITEM_B, "batch_id": batch_b, "project_id": PROJ, "user_id": WRITER_B,
             "title": "B 的稿", "body": "正文 B", "batches.project_id": PROJ,
             "batches": {"project_id": PROJ, "params": {}},
             "versions": [{"id": "60000000-0000-4000-8000-00000000000b", "version_num": 1,
                           "title": "B 的稿", "body": "正文 B"}]},
        ],
        versions=[
            {"id": "60000000-0000-4000-8000-00000000000a", "item_id": ITEM_A, "version_num": 1, "title": "A 的稿", "body": "正文 A"},
            {"id": "60000000-0000-4000-8000-00000000000b", "item_id": ITEM_B, "version_num": 1, "title": "B 的稿", "body": "正文 B"},
        ],
    )
    c.rpc_impl["deskcore_save_style_cas"] = fake_style_cas

    # 写手 A 喂精修并保存个人调校笔记
    ed = core.record_edit(c, PROJ, user_id=WRITER_A, team_id=TEAM,
                          ai_title="AI 标题", ai_body="AI 原文正文" * 10,
                          my_title="写手 A 改后标题", my_body="写手 A 改后口语化正文" * 10, note="更口语")
    task = ed["distillation_task"]
    # ROC1.0 审查(D-208): 多写手时笔记按写手各记一份, 提炼口径不再说「写这个项目的人共用这一份」「改稿的可能不止一个人」
    assert task["instruction"] == core._CALIB_SYSTEM_PERSONAL
    assert "共用这一份" not in task["instruction"] and "不止一个人" not in task["instruction"]
    saved = core.save_my_style(c, PROJ, "写手 A 个人偏好：短句口语化",
                               user_id=WRITER_A, team_id=TEAM,
                               edit_ids=task["edit_ids"], expected_revision=task["expected_revision"])
    assert saved["saved"] is True
    assert cas_calls[-1]["_team_id"] == TEAM and cas_calls[-1]["_user_id"] == WRITER_A

    # 写手 A 只能标自己的正例, 标 B 的稿被拒
    core.label_example(c, ITEM_A, "positive", user_id=WRITER_A)
    with pytest.raises(PermissionError):
        core.label_example(c, ITEM_B, "positive", user_id=WRITER_A)

    # 双方都看到项目共享基线, 个人资产互不串台
    sa = core.my_style(c, PROJ, user_id=WRITER_A, team_id=TEAM)
    sb = core.my_style(c, PROJ, user_id=WRITER_B, team_id=TEAM)
    assert sa["shared_calibration"] == sb["shared_calibration"] == "团队共享基线：整体克制真诚，不夸张。"
    assert sa["my_calibration"] == "写手 A 个人偏好：短句口语化"
    assert sa["my_positive_examples"] == 1 and sa["edits_fed"] == 1
    assert sb["my_calibration"] == "" and sb["my_positive_examples"] == 0 and sb["edits_fed"] == 0


# ══════════════════════════════════════════════════════════════════════
# 5 · 防撞车团队共享 + 待归档账单按写手隔离
# ══════════════════════════════════════════════════════════════════════

def test_dedup_shared_across_team_while_archive_pending_is_per_writer():
    body = "这是一篇足够长的合成示例小红书正文，讨论日常通勤轻装出行怎么选双肩包，肩带减压和分隔收纳都很重要。" * 3
    c = _team_db(angle_ledger=[
        {"id": "ang-a", "project_id": PROJ, "angle_key": "通勤双肩包", "drawn_by": WRITER_A,
         # 相对时间: archive_pending 只数近 ARCHIVE_PENDING_DAYS 天的牌, 写死日期过一天就红
         "drawn_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
         "status": "drawn", "batch_id": None},
    ])

    # 待归档账单只提醒抽了牌的写手 A, 不打扰写手 B
    pend_a = core.archive_pending(c, PROJ, user_id=WRITER_A)
    pend_b = core.archive_pending(c, PROJ, user_id=WRITER_B)
    assert pend_a is not None and pend_a["cards"] == 1
    assert pend_b is None

    # 写手 A 存档 → items/batches 记 WRITER_A, 指纹入项目共享库
    committed = core.commit_drafts(
        c, PROJ, [{"title": "通勤双肩包避坑指南", "body": body, "angle_key": "通勤双肩包"}],
        user_id=WRITER_A, team_id=TEAM,
    )
    assert committed["written"] == 1
    assert c.rows["batches"][0]["user_id"] == WRITER_A
    assert c.rows["items"][0]["user_id"] == WRITER_A
    assert len(c.rows["draft_fingerprints"]) == 1

    # 写手 B 拿同题/同开头查重 → 团队共享防撞车命中(只回标题)
    chk = core.check_drafts(
        c, PROJ, [{"title": "通勤双肩包避坑指南", "body": body}],
        user_id=WRITER_B, team_id=TEAM,
    )
    assert chk["results"][0]["status"] == "reject"
    assert chk["results"][0]["collided_with"] == "通勤双肩包避坑指南"


# ══════════════════════════════════════════════════════════════════════
# 6 · feishuexport team_id 门禁 + HTTP 注入防伪造
# ══════════════════════════════════════════════════════════════════════

def test_feishuexport_uses_team_id_for_project_access():
    c = _team_db()
    with pytest.raises(PermissionError):
        feishuexport.export_to_feishu(c, PROJ, user_id=OUTSIDER, team_id=OUTSIDER, version_ids=["v1"])
    # 团队内写手通过归属门禁(即使项目未绑定飞书目标, 返回结构化结果而非 PermissionError)
    res = feishuexport.export_to_feishu(c, PROJ, user_id=WRITER_B, team_id=TEAM, version_ids=[])
    assert isinstance(res, dict) and res.get("ok") is False


def test_http_strips_spoofed_admin_and_team_params(monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    import deskcore.app as A

    c = _team_db()
    monkeypatch.setattr(core, "sb", lambda: c)
    monkeypatch.setattr(core, "_kick_rule_compile", lambda *a, **k: "off")
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps({
        "k-writer-b-normal": {"user_id": WRITER_B, "team_id": TEAM, "name": "写手 B", "team_rule_admin": False},
    }))

    client = TestClient(A.app, raise_server_exceptions=False)
    r = client.post(
        "/tool/record_rule",
        headers={"X-Deskcore-Key": "k-writer-b-normal"},
        json={
            "project_id": PROJ,
            "content": "试图冒充管理员写团队规则",
            "layer": "team",
            "_team_rule_admin": True,
            "_user_id": TEAM,
            "_team_id": TEAM,
            "_caller_name": "冒充管理员",
            "_caller_key_fp": "deadbeefdeadbeef",
        },
    )
    assert r.status_code == 403, r.text
    assert c.rows["memories"] == []


# ══════════════════════════════════════════════════════════════════════
# 7 · Codex Review 回归(PR #202: 2×P1 + 2×P2)
# ══════════════════════════════════════════════════════════════════════

def test_writer_b_cannot_replace_or_claim_writer_a_draft_version():
    """P1: 多写手共享 team_id 时, 写手 B 不得通过 replaces_version_id 或 version_id 覆盖/挂靠写手 A 的稿子。"""
    body_a = "写手 A 独立完成的合成通勤收纳正文，讲的是双肩包肩带减压与电脑仓缓冲设计，适合每天背电脑的上班族。" * 3
    body_b = "写手 B 试图替换写手 A 稿件的新正文，完全不同的写法与内容，讲的是周末短途徒步轻量化装备选择。" * 3
    c = _team_db()

    # 写手 A 先存档
    first = core.commit_drafts(
        c, PROJ, [{"title": "写手 A 的通勤包笔记", "body": body_a}],
        user_id=WRITER_A, team_id=TEAM,
    )
    assert first["written"] == 1
    vid_a = first["version_ids"][0]
    # 模拟真实 PG inner join: items_for_versions 从 versions → items!inner(user_id) → batches!inner(project_id)
    it_a = c.rows["items"][0]
    c.rows["versions"][0]["items"] = {
        "id": it_a["id"], "user_id": it_a["user_id"], "status": it_a.get("status"),
        "decision_source": it_a.get("decision_source"), "batch_id": it_a["batch_id"],
        "batches": {"project_id": PROJ},
    }
    fp_before = [dict(r) for r in c.rows["draft_fingerprints"]]
    vers_before = len(c.rows["versions"])

    # 写手 B 在 check_drafts 尝试替换写手 A 的版本 → 立即被 replace_lookup 拒掉
    chk = core.check_drafts(
        c, PROJ, [{"title": "写手 B 的替换标题", "body": body_b, "replaces_version_id": vid_a}],
        user_id=WRITER_B, team_id=TEAM,
    )
    assert chk["results"][0]["status"] == "reject" and chk["results"][0].get("gate") == "replace_lookup"
    assert "不属于当前写手" in (chk["results"][0].get("reason") or "")

    # 写手 B 在 commit_drafts 尝试替换写手 A 的版本 → 拒写, A 的指纹与版本原样不动
    rep = core.commit_drafts(
        c, PROJ, [{"title": "写手 B 的替换标题", "body": body_b, "replaces_version_id": vid_a}],
        user_id=WRITER_B, team_id=TEAM,
    )
    assert rep["written"] == 0 and len(rep["rejected"]) == 1
    assert "不属于当前写手" in rep["rejected"][0]["reason"]
    assert c.rows["draft_fingerprints"] == fp_before, "写手 A 的指纹一根未动"
    assert len(c.rows["versions"]) == vers_before, "写手 A 的 item 未新增版本"

    # 写手 B 直接带写手 A 的 version_id 也拒写
    claim = core.commit_drafts(
        c, PROJ, [{"title": "冒领版本", "body": body_b, "version_id": vid_a}],
        user_id=WRITER_B, team_id=TEAM,
    )
    assert claim["written"] == 0 and "不属于当前写手" in claim["rejected"][0]["reason"]

    # 写手 A 自己替换自己的版本 → 正常放行
    own_rep = core.commit_drafts(
        c, PROJ, [{"title": "写手 A 改后标题", "body": body_b, "replaces_version_id": vid_a}],
        user_id=WRITER_A, team_id=TEAM,
    )
    assert own_rep["written"] == 1 and len(own_rep["replaced"]) == 1


def test_rule_sweep_groups_drafts_by_author_and_check_rules_excludes_foreign_writer(monkeypatch):
    """P1: 写手 B 触发后台补查时, 写手 A 的旧稿按写手 A 的身份(团队+A个人规则)查, 绝不套写手 B 的个人规则;
    且写手 B 直接调 check_rules 传写手 A 的 version_id 时被排除。"""
    from datetime import datetime, timedelta, timezone

    va = "70000000-0000-4000-8000-00000000000a"
    vb = "70000000-0000-4000-8000-00000000000b"
    old_ts = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    c = _team_db(versions=[
        {"id": va, "item_id": ITEM_A, "version_num": 1, "created_at": old_ts,
         "title": "写手 A 旧稿", "body": "写手 A 正文",
         "items": {"id": ITEM_A, "user_id": WRITER_A, "best_version_id": va, "batch_id": "b-a",
                   "batches": {"project_id": PROJ, "params": {"source": "deskcore"}}}},
        {"id": vb, "item_id": ITEM_B, "version_num": 1, "created_at": old_ts,
         "title": "写手 B 旧稿", "body": "写手 B 正文",
         "items": {"id": ITEM_B, "user_id": WRITER_B, "best_version_id": vb, "batch_id": "b-b",
                   "batches": {"project_id": PROJ, "params": {"source": "deskcore"}}}},
    ])

    # 1) 写手 B 直接调 check_rules 传写手 A 的版本 → 被排除, 不评估也不泄露
    monkeypatch.setattr(core, "_kick_rule_compile", lambda *a, **k: "off")
    direct = core.check_rules(c, PROJ, [va], user_id=WRITER_B, team_id=TEAM)
    assert direct["versions"] == []
    assert [e["version_id"] for e in direct.get("excluded") or []] == [va]

    # 2) 写手 B 触发后台 _rule_sweep → 分别以 WRITER_A 和 WRITER_B 调 check_rules
    calls: list[tuple[str | None, str | None, list[str]]] = []

    def spy_check_rules(client, pid, vids, *, user_id=None, team_id=None, tactic=""):
        calls.append((user_id, team_id, list(vids)))
        return {"status": "checked", "versions": [{"version_id": v, "judge_status": "ok"} for v in vids]}

    monkeypatch.setattr(core, "_rule_sweep_on", lambda: True)
    monkeypatch.setattr(core.store, "versions_with_answers", lambda *a, **k: set())
    monkeypatch.setattr(core, "check_rules", spy_check_rules)
    core._RULE_SWEEP_SEEN.clear()

    out = core._rule_sweep(c, PROJ, WRITER_B, team_id=TEAM)
    assert out["checked"] == 2
    assert calls == [
        (WRITER_A, TEAM, [va]),
        (WRITER_B, TEAM, [vb]),
    ]


def test_legacy_v2_rules_page_excludes_owner_personal_rules():
    """P2: 旧 v2 令牌(无 viewer_user_id)严格只放行 layer='team', 连项目 owner 自己后记的 personal 规则也不暴露。"""
    exp = int(time.time()) + 3600
    c = _team_db(memories=[
        {"id": "11111111-0000-4000-8000-000000000011", "project_id": PROJ, "scope": "project",
         "user_id": TEAM, "layer": "team", "memory_type": "rule", "status": "confirmed",
         "rule_kind": "hard", "content": "团队共享规则", "created_at": "2026-10-01T00:00:00+00:00"},
        {"id": "11111111-0000-4000-8000-000000000012", "project_id": PROJ, "scope": "project",
         "user_id": TEAM, "layer": "personal", "memory_type": "rule", "status": "confirmed",
         "rule_kind": "soft", "content": "项目属主自己后记的个人规则",
         "source_feedback": core.RULE_SAID_PREFIX + "这是属主的私密原话",
         "created_at": "2026-12-09T00:00:00+00:00"},
    ])
    page_v2 = core.rules_page_data(c, PROJ, exp, viewer_user_id=None)
    assert [r["content"] for r in page_v2["rules"]] == ["团队共享规则"]
    assert "属主的私密原话" not in json.dumps(page_v2, ensure_ascii=False)
    next_v2 = core._rules_page_next(c, c.rows["projects"][0], TEAM, viewer_user_id=None)
    assert "11111111-0000-4000-8000-000000000012" not in next_v2

    # 属主持 v3 令牌本人查看则看得到自己的个人规则
    page_v3 = core.rules_page_data(c, PROJ, exp, viewer_user_id=TEAM, team_rule_admin=True)
    assert {r["content"] for r in page_v3["rules"]} == {"团队共享规则", "项目属主自己后记的个人规则"}


def test_upsert_memory_schema_fallback_preserves_layer_and_enforces_strict_layer():
    """P2: 剥离无关缺失列(如 severity)时必须保留 layer; 若重试后发现 layer 也缺失且 strict_layer=True 仍必须拒写。"""
    # 1) 缺 severity 但有 layer 列 → 剥 severity 后保留 layer="personal" 写入
    c1 = _team_db()
    c1.missing_columns["memories"] = {"severity"}
    row = aw_db.upsert_memory(
        c1, scope="project", project_id=PROJ, user_id=WRITER_A,
        content="保留层级的个人规则", source_feedback="deskcore",
        severity="hard", layer="personal", strict_layer=True,
    )
    assert row["layer"] == "personal"
    assert c1.rows["memories"][0]["layer"] == "personal"

    # 2) 同时缺 severity 和 layer, 且库先报 severity → 剥完 severity 重试碰到 layer 缺失时仍严格拒写
    class _SeverityThenLayerMissing(FakeClient):
        def _execute(self, q):
            if q.table_name == "memories" and q.op == "insert":
                if "severity" in q.payload:
                    raise RuntimeError('column "severity" of relation "memories" does not exist')
                if "layer" in q.payload:
                    raise RuntimeError('column "layer" of relation "memories" does not exist')
            return super()._execute(q)

    c2 = _SeverityThenLayerMissing(rows=_team_db().rows)
    with pytest.raises(RuntimeError, match="个人层规则"):
        aw_db.upsert_memory(
            c2, scope="project", project_id=PROJ, user_id=WRITER_A,
            content="不该绕过拒写的个人规则", source_feedback="deskcore",
            severity="hard", layer="personal", strict_layer=True,
        )
    assert c2.rows["memories"] == []


def test_rule_compile_preserves_every_queued_writer_and_per_caller_cooldown(monkeypatch):
    """P2: 写手 A 编译期间, 写手 B / C / D 依次入队(含重复)时, 每位排队写手的个人规则池都必须被编到,
    且不会因单个 pending_caller 被覆盖而漏编, 也不会被其他写手的冷却挡住。"""
    import threading
    import config

    WRITER_C = "20000000-0000-4000-8000-00000000000c"
    WRITER_D = "20000000-0000-4000-8000-00000000000d"
    WRITER_E = "20000000-0000-4000-8000-00000000000e"

    monkeypatch.setattr(core, "_RULE_COMPILE_STATE", {})
    monkeypatch.setattr(core, "_RULE_COMPILE_FAILED", {})
    monkeypatch.setattr(core, "_RULE_COMPILE_SLOTS", threading.BoundedSemaphore(1))
    monkeypatch.setattr(core, "_RULE_COMPILE_JEV", {"slow_until": 0.0})
    monkeypatch.setattr(config, "RULE_COMPILE_AUTO", True)
    monkeypatch.setattr(core.judge_client, "configured", lambda: True)

    entered_first = threading.Event()
    release_first = threading.Event()
    compiled_callers: list[tuple[str | None, str | None]] = []

    def fake_compile(client, pid, **kw):
        compiled_callers.append((kw.get("user_id"), kw.get("team_id")))
        if len(compiled_callers) == 1:
            entered_first.set()
            assert release_first.wait(timeout=5.0)
        return {"status": "ok", "pool": 1, "cached": 0, "compiled": 1, "errors": []}

    monkeypatch.setattr(core, "compile_rules", fake_compile)
    c = _team_db()

    # A 启动第一轮编译
    assert core._kick_rule_compile(c, PROJ, reason="record_rule", bypass_cooldown=True,
                                   user_id=WRITER_A, team_id=TEAM) == "started"
    assert entered_first.wait(timeout=5.0)

    # A 还在跑时: B、C、B(重复)、D 依次入队
    assert core._kick_rule_compile(c, PROJ, reason="record_rule", bypass_cooldown=True,
                                   user_id=WRITER_B, team_id=TEAM) == "queued"
    assert core._kick_rule_compile(c, PROJ, reason="record_rule", bypass_cooldown=True,
                                   user_id=WRITER_C, team_id=TEAM) == "queued"
    assert core._kick_rule_compile(c, PROJ, reason="record_rule", bypass_cooldown=True,
                                   user_id=WRITER_B, team_id=TEAM) == "queued"
    assert core._kick_rule_compile(c, PROJ, reason="record_rule", bypass_cooldown=True,
                                   user_id=WRITER_D, team_id=TEAM) == "queued"

    release_first.set()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        st = core._RULE_COMPILE_STATE.get(PROJ)
        if st is not None and not st["running"]:
            break
        time.sleep(0.01)
    assert core._RULE_COMPILE_STATE[PROJ]["running"] is False

    # A、B、C、D 全部按 FIFO 去重编过一遍, B 未被 C/D 覆盖
    assert compiled_callers == [
        (WRITER_A, TEAM),
        (WRITER_B, TEAM),
        (WRITER_C, TEAM),
        (WRITER_D, TEAM),
    ]

    # 冷却按调用者隔离: B 刚编过 → cooldown, 新写手 E 不受 B 冷却阻塞 → started
    assert core._kick_rule_compile(c, PROJ, reason="open_project",
                                   user_id=WRITER_B, team_id=TEAM) == "cooldown"
    assert core._kick_rule_compile(c, PROJ, reason="open_project",
                                   user_id=WRITER_E, team_id=TEAM) == "started"
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if not core._RULE_COMPILE_STATE[PROJ]["running"]:
            break
        time.sleep(0.01)
    assert compiled_callers[-1] == (WRITER_E, TEAM)


def test_same_team_writer_can_replace_and_check_pre_1209_legacy_drafts_while_post_1209_stays_isolated(monkeypatch):
    """W-76 存量老稿策略:
    · 2026-12-09T15:43:00Z 之前入库、挂在旧写手编号或团队共享 user_id 下的本团队存量老稿, 同团队(team_id 相同)写手均可
      replaces_version_id 查重/替换(含升出 v2 后继续改 v3 及 check_rules 单查), 跨团队外部人仍 403, 跨项目版本仍拒;
    · 2026-12-09T15:43:00Z 及之后入库的个人新稿严格按 items.user_id 隔离, 同团队其他写手不得替换或单查。
    """
    monkeypatch.setattr(core, "_kick_rule_compile", lambda *a, **k: "off")

    OLD_WRITER = "50000000-0000-4000-8000-000000000005"
    OTHER_PROJ = "30000000-0000-4000-8000-000000000099"
    VID_LEGACY = "60000000-0000-4000-8000-000000000001"
    VID_TEAM_SHARED = "60000000-0000-4000-8000-000000000002"
    VID_POST_A = "60000000-0000-4000-8000-000000000003"
    VID_OTHER_PROJ = "60000000-0000-4000-8000-000000000004"
    ITEM_LEGACY = "40000000-0000-4000-8000-000000000011"
    ITEM_TEAM_SHARED = "40000000-0000-4000-8000-000000000012"
    ITEM_POST_A = "40000000-0000-4000-8000-000000000013"
    ITEM_OTHER_PROJ = "40000000-0000-4000-8000-000000000014"

    pre_ts = "2026-12-09T15:00:00+00:00"
    post_ts = "2026-12-09T15:43:01+00:00"

    body_legacy = "十一月存下的合成旧稿正文，围绕秋冬桌面暖光灯与阅读护眼角度展开，字数充足且不涉及真实品牌。" * 3
    body_rev1 = "写手 B 在同团队接手修改后的第一版正文，调整了桌面灯摆位与色温分段建议，保持与别的稿件完全不同。" * 3
    body_rev2 = "写手 A 继续在存量老稿第二版基础上微调出的第三版正文，补充了夜间屏幕反光排查小贴士。" * 3
    body_post_a = "十二月九日分层上线后写手 A 新写的个人稿件正文，讨论折叠雨伞骨架抗风结构与通勤收纳细节。" * 3
    body_post_try = "写手 B 试图覆盖写手 A 分层后新稿的正文，讲述完全无关的厨房沥水架防锈涂层挑选经验。" * 3

    c = _team_db(
        batches=[
            {"id": "b-legacy", "project_id": PROJ, "user_id": OLD_WRITER, "created_at": pre_ts, "params": {"source": "deskcore"}},
            {"id": "b-shared", "project_id": PROJ, "user_id": TEAM, "created_at": pre_ts, "params": {"source": "deskcore"}},
            {"id": "b-post-a", "project_id": PROJ, "user_id": WRITER_A, "created_at": post_ts, "params": {"source": "deskcore"}},
            {"id": "b-other", "project_id": OTHER_PROJ, "user_id": OLD_WRITER, "created_at": pre_ts, "params": {"source": "deskcore"}},
        ],
        items=[
            {"id": ITEM_LEGACY, "batch_id": "b-legacy", "user_id": OLD_WRITER, "status": "pending",
             "best_version_id": VID_LEGACY, "created_at": pre_ts},
            {"id": ITEM_TEAM_SHARED, "batch_id": "b-shared", "user_id": TEAM, "status": "pending",
             "best_version_id": VID_TEAM_SHARED, "created_at": pre_ts},
            {"id": ITEM_POST_A, "batch_id": "b-post-a", "user_id": WRITER_A, "status": "pending",
             "best_version_id": VID_POST_A, "created_at": post_ts},
            {"id": ITEM_OTHER_PROJ, "batch_id": "b-other", "user_id": OLD_WRITER, "status": "pending",
             "best_version_id": VID_OTHER_PROJ, "created_at": pre_ts},
        ],
        versions=[
            {"id": VID_LEGACY, "item_id": ITEM_LEGACY, "version_num": 1, "ai_engine": "deskcore",
             "title": "存量老稿标题", "body": body_legacy, "created_at": pre_ts,
             "items": {"id": ITEM_LEGACY, "user_id": OLD_WRITER, "created_at": pre_ts, "status": "pending",
                       "decision_source": None, "batch_id": "b-legacy",
                       "batches": {"project_id": PROJ, "created_at": pre_ts}}},
            {"id": VID_TEAM_SHARED, "item_id": ITEM_TEAM_SHARED, "version_num": 1, "ai_engine": "deskcore",
             "title": "共号期老稿标题", "body": body_legacy + "共号补充。", "created_at": pre_ts,
             "items": {"id": ITEM_TEAM_SHARED, "user_id": TEAM, "created_at": pre_ts, "status": "pending",
                       "decision_source": None, "batch_id": "b-shared",
                       "batches": {"project_id": PROJ, "created_at": pre_ts}}},
            {"id": VID_POST_A, "item_id": ITEM_POST_A, "version_num": 1, "ai_engine": "deskcore",
             "title": "分层后写手 A 新稿", "body": body_post_a, "created_at": post_ts,
             "items": {"id": ITEM_POST_A, "user_id": WRITER_A, "created_at": post_ts, "status": "pending",
                       "decision_source": None, "batch_id": "b-post-a",
                       "batches": {"project_id": PROJ, "created_at": post_ts}}},
            {"id": VID_OTHER_PROJ, "item_id": ITEM_OTHER_PROJ, "version_num": 1, "ai_engine": "deskcore",
             "title": "外项目老稿", "body": body_legacy, "created_at": pre_ts,
             "items": {"id": ITEM_OTHER_PROJ, "user_id": OLD_WRITER, "created_at": pre_ts, "status": "pending",
                       "decision_source": None, "batch_id": "b-other",
                       "batches": {"project_id": OTHER_PROJ, "created_at": pre_ts}}},
        ],
    )

    # 1) 同团队写手 B 可对旧写手编号名下的 12-09 前老稿过 check_drafts + commit_drafts 替换 + check_rules 单查
    chk_legacy = core.check_drafts(
        c, PROJ, [{"title": "存量老稿改一版", "body": body_rev1, "replaces_version_id": VID_LEGACY}],
        user_id=WRITER_B, team_id=TEAM,
    )
    assert chk_legacy["results"][0]["status"] in ("pass", "warn"), chk_legacy
    assert chk_legacy["results"][0]["replaces_version_id"] == VID_LEGACY

    rules_legacy = core.check_rules(c, PROJ, [VID_LEGACY, VID_TEAM_SHARED], user_id=WRITER_B, team_id=TEAM)
    assert (rules_legacy.get("excluded") or []) == []

    rep1 = core.commit_drafts(
        c, PROJ, [{"title": "存量老稿改一版", "body": body_rev1, "replaces_version_id": VID_LEGACY}],
        user_id=WRITER_B, team_id=TEAM,
    )
    assert rep1["written"] == 1 and len(rep1["replaced"]) == 1
    vid_v2 = rep1["replaced"][0]["version_id"]

    # 模拟真实 PG inner join: 新建 v2 的 created_at 在分界线之后, 但挂在 pre_ts 的老 item 下
    v2_row = next(v for v in c.rows["versions"] if v["id"] == vid_v2)
    v2_row["created_at"] = "2026-12-15T02:00:00+00:00"
    v2_row["items"] = {
        "id": ITEM_LEGACY, "user_id": OLD_WRITER, "created_at": pre_ts, "status": "pending",
        "decision_source": None, "batch_id": "b-legacy",
        "batches": {"project_id": PROJ, "created_at": pre_ts},
    }

    # 2) 老 item 升出 v2 后, 同团队写手仍可对 v2 单查规则并继续替换升 v3
    rules_v2 = core.check_rules(c, PROJ, [vid_v2], user_id=WRITER_B, team_id=TEAM)
    assert (rules_v2.get("excluded") or []) == []
    rep2 = core.commit_drafts(
        c, PROJ, [{"title": "存量老稿改二版", "body": body_rev2, "replaces_version_id": vid_v2}],
        user_id=WRITER_A, team_id=TEAM,
    )
    assert rep2["written"] == 1 and rep2["replaced"][0]["item_id"] == ITEM_LEGACY

    # 3) 跨团队外部人仍 403; 跨项目的 12-09 前老稿仍被拒
    with pytest.raises(PermissionError):
        core.check_drafts(
            c, PROJ, [{"title": "外部人试改", "body": body_rev1, "replaces_version_id": VID_LEGACY}],
            user_id=OUTSIDER, team_id=OUTSIDER,
        )
    other_chk = core.check_drafts(
        c, PROJ, [{"title": "跨项目老稿", "body": body_rev1, "replaces_version_id": VID_OTHER_PROJ}],
        user_id=WRITER_B, team_id=TEAM,
    )
    assert other_chk["results"][0]["status"] == "reject" and other_chk["results"][0].get("gate") == "replace_lookup"
    assert "不是本项目里的版本" in (other_chk["results"][0].get("reason") or "")

    # 4) 分界线(2026-12-09T15:43:00Z)之后写手 A 新写的稿子, 同团队写手 B 替换或单查一律被拒
    post_chk = core.check_drafts(
        c, PROJ, [{"title": "试图改分层后新稿", "body": body_post_try, "replaces_version_id": VID_POST_A}],
        user_id=WRITER_B, team_id=TEAM,
    )
    assert post_chk["results"][0]["status"] == "reject" and post_chk["results"][0].get("gate") == "replace_lookup"
    assert "不属于当前写手" in (post_chk["results"][0].get("reason") or "")

    post_rep = core.commit_drafts(
        c, PROJ, [{"title": "试图改分层后新稿", "body": body_post_try, "replaces_version_id": VID_POST_A}],
        user_id=WRITER_B, team_id=TEAM,
    )
    assert post_rep["written"] == 0 and "不属于当前写手" in post_rep["rejected"][0]["reason"]

    post_rules = core.check_rules(c, PROJ, [VID_POST_A], user_id=WRITER_B, team_id=TEAM)
    assert [e["version_id"] for e in post_rules.get("excluded") or []] == [VID_POST_A]
