"""deskcore 的 REST 适配层: 异常 → HTTP 状态码的映射。

这一层的价值全在**分类**。core 特意把三件事分成三个异常:

  · ``ProjectNotFound`` —— 项目 ID 打错了 / 项目已删。调用方该换个 ID。
  · ``PermissionError`` —— 项目在, 但不是你的。调用方该停手。
  · 其它 —— 查重真的挂了。调用方该重试, 我们该被叫醒。

适配层不映射就等于白分: 前两个一起掉进 500, 调用方(通常是个模型)被告知
"服务端故障、待会儿重试", 于是拿同一个错 ID 一直试; 而错误监控里堆满了
其实完全正常的"查无此项目"。

⚠️ ``raise_server_exceptions=False`` 是必需的 —— 否则 TestClient 会把 500
那一路的原始异常直接抛出来, 而这里要断言的正是**响应码**。
"""

from __future__ import annotations

import pytest

fastapi_testclient = pytest.importorskip("fastapi.testclient")

from deskcore import core                     # noqa: E402
from deskcore import tools                    # noqa: E402
import deskcore.app as A                      # noqa: E402


KEYS = ('{"k-test": {"user_id": "22222222-2222-2222-2222-222222222222",'
        ' "name": "t"}}')
AUTH = {"Authorization": "Bearer k-test"}


@pytest.fixture()
def client(monkeypatch):
    # 不配 key 时服务会一律 401(它宁可全拒也不匿名放行, 因为它持 service_role)。
    monkeypatch.setenv("DESKCORE_KEYS", KEYS)
    return fastapi_testclient.TestClient(A.app, raise_server_exceptions=False)


def _raises(exc):
    def _boom(name, args):
        raise exc
    return _boom


@pytest.mark.parametrize("exc, expected, why", [
    (core.ProjectNotFound("project not found: nope"), 404, "ID 打错/已删"),
    (PermissionError("project x 不属于当前调用者"), 403, "越权"),
    (tools.InvalidInput("一次最多 50 条"), 400, "调用方参数错(codex #81)"),
    (core.IngestBusy("另一个补录正在跑"), 409, "锁被别的进程持有(codex #81 P1)"),
    (RuntimeError("查重真的挂了"), 500, "真故障"),
])
def test_exception_maps_to_the_right_status(client, monkeypatch, exc, expected, why):
    monkeypatch.setattr(A, "_call_tool", _raises(exc))
    r = client.post("/tool/check_drafts", json={"project_id": "x"}, headers=AUTH)
    assert r.status_code == expected, f"{why}: 期望 {expected}, 实际 {r.status_code}"


def test_not_found_and_denied_are_not_the_same_status(client, monkeypatch):
    """两者不许塌成同一个码 —— 那就是 core 分两个异常之前的状态。"""
    monkeypatch.setattr(A, "_call_tool", _raises(core.ProjectNotFound("x")))
    a = client.post("/tool/check_drafts", json={}, headers=AUTH).status_code
    monkeypatch.setattr(A, "_call_tool", _raises(PermissionError("x")))
    b = client.post("/tool/check_drafts", json={}, headers=AUTH).status_code
    assert a != b, f"两者都是 {a} —— 分了异常却没分状态码"
    assert 400 <= a < 500 and 400 <= b < 500, (a, b)


# ══════════════════════════════════════════════════════════════════════
# live / ready 必须分开（跨库审计 2026-08-24 ROB-005）
# ══════════════════════════════════════════════════════════════════════

def _force_health(monkeypatch, ok: bool):
    """把健康计算按住, 只留下 ok 这一个变量。

    不去真的打库 —— 这几条测的是"状态码怎么跟着 ok 走", 不是"探测准不准"。
    """
    async def _fake():
        return {"ok": ok, "service": "deskcore", "config": {}}
    monkeypatch.setattr(A, "_collect_health", _fake)


def test_health_is_liveness_and_stays_200_even_when_degraded(monkeypatch, client):
    """``/health`` 是 liveness, 残废时也必须 200。

    它是 Railway 服务设置里的 healthcheckPath, 而 Railway 对健康检查失败的反应是
    **重启容器**。库瞬断重启一遍既治不好也救不回来, 只会变成重启风暴。
    这条断言的是**被禁止的形态**（跟着 ok 变码），不是当前写法。
    """
    _force_health(monkeypatch, ok=False)
    r = client.get("/health")
    assert r.status_code == 200, "liveness 跟着 ok 变码了 —— 会引发重启风暴"
    assert r.json()["ok"] is False, "200 不代表可以谎报 ok"


def test_ready_is_503_when_not_ok(monkeypatch, client):
    """``/ready`` 不 ready 就必须是 503, 否则编排摘不掉流量。"""
    _force_health(monkeypatch, ok=False)
    assert client.get("/ready").status_code == 503


def test_ready_is_200_when_ok(monkeypatch, client):
    _force_health(monkeypatch, ok=True)
    r = client.get("/ready")
    assert r.status_code == 200 and r.json()["ok"] is True


def test_both_endpoints_report_the_same_ok(monkeypatch, client):
    """两个端点的 body 必须来自同一份计算 —— 各算一次迟早判据写岔。"""
    for ok in (True, False):
        _force_health(monkeypatch, ok=ok)
        assert client.get("/health").json()["ok"] is ok
        assert client.get("/ready").json()["ok"] is ok


# ══════════════════════════════════════════════════════════════════════
# 不要钥匙的 /health 不回库探测的异常原文(ROC1.0 审查, 同 X1a)
# ══════════════════════════════════════════════════════════════════════

def _health_with_probe_error(monkeypatch, exc):
    class _Dead:
        def table(self, *_a, **_k):
            raise exc
    monkeypatch.setattr(A, "_health_probe_client", lambda: _Dead())
    monkeypatch.setattr(core, "pipeline_leak", lambda *a, **k: {"ok": True})
    anon = fastapi_testclient.TestClient(A.app, raise_server_exceptions=False)
    return anon.get("/health").json()["config"]["supabase"]                 # 不带钥匙


def test_health_db_note_carries_only_the_exception_type_and_code(monkeypatch, client, caplog):
    class APIError(Exception):
        code = "42P01"
    for exc, label in (
        (OSError("[Errno -2] Name or service not known: db.secret-host.example:5432"), "OSError"),
        (APIError('relation "autowriter.secret_table" does not exist; hint: JWT expired'), "APIError code=42P01"),
    ):
        caplog.clear()
        sup = _health_with_probe_error(monkeypatch, exc)
        assert sup["ok"] is False
        assert sup["note"].endswith(label), sup["note"]
        for leaked in ("Errno", "secret-host", "secret_table", "JWT", "relation"):
            assert leaked not in sup["note"], (leaked, sup["note"])
            assert leaked not in caplog.text, "日志也只记类型 + 错误码 + 堆栈帧, 不记异常消息"
        assert "health db probe failed" in caplog.text


def test_health_db_note_keeps_the_fixed_missing_service_role_hint(monkeypatch, client):
    """db.get_service_client 自己那条「没配 service_role」是写死的文案, 运维靠它一眼看出缺了哪个变量 —— 原样回。"""
    import config
    import db
    monkeypatch.setattr(config, "SUPABASE_SERVICE_ROLE_KEY", "", raising=False)
    with pytest.raises(RuntimeError) as got:
        db.get_service_client()
    assert str(got.value).startswith(A._HEALTH_DB_CONFIG_HINT), "db.py 那句改了, app._HEALTH_DB_CONFIG_HINT 要一起改"
    sup = _health_with_probe_error(monkeypatch, got.value)
    assert sup["note"].startswith(A._HEALTH_DB_CONFIG_HINT)


@pytest.mark.parametrize("url, said", [("", "supabase_url is required"), ("not-a-url", "Invalid URL")])
def test_health_db_note_keeps_supabase_url_config_errors(monkeypatch, client, url, said):
    """SUPABASE_URL 没配 / 写错时 create_client 抛的那几句是 supabase-py 写死的, 不带 URL 本身 —— 同上原样回(ROC1.0 复审)。
    走真的 _health_probe_client: create_client 在发任何请求之前就校验, 不碰网络。"""
    import config
    monkeypatch.setattr(config, "SUPABASE_SERVICE_ROLE_KEY", "fake-service-role", raising=False)
    monkeypatch.setattr(config, "SUPABASE_URL", url, raising=False)
    monkeypatch.setattr(A, "_HEALTH_PROBE_CLIENT", None)
    monkeypatch.setattr(core, "pipeline_leak", lambda *a, **k: {"ok": True})
    anon = fastapi_testclient.TestClient(A.app, raise_server_exceptions=False)
    sup = anon.get("/health").json()["config"]["supabase"]                  # 不带钥匙
    assert sup["ok"] is False
    assert sup["note"] == f"SupabaseException: {said}", sup["note"]
    assert A._HEALTH_PROBE_CLIENT is None, "没建成就不留单例, 配好之后下一次探测照常重建"
    # 别的 SupabaseException(消息不在那几句里)照旧只回类型
    class SupabaseException(Exception):
        pass
    sup = _health_with_probe_error(monkeypatch, SupabaseException("bad host db.secret-host.example"))
    assert "secret-host" not in sup["note"] and sup["note"].endswith("SupabaseException"), sup["note"]


# ══════════════════════════════════════════════════════════════════════
# REST /tool/{name}: 坏请求体、参数对不上签名 → 400, 不再吞成 {} 或掉成 500(ROC1.0 审查)
# ══════════════════════════════════════════════════════════════════════

def _tool_needs_project(project_id: str, tactic: str = "", _user_id=None):
    return {"project_id": project_id, "tactic": tactic}


def _tool_all_optional(include_archived: bool = False, _user_id=None):
    return {"include_archived": include_archived}


def _tool_buggy(_user_id=None):
    return len(None)                                    # 工具内部真出 bug 的 TypeError


@pytest.fixture()
def fake_tools(monkeypatch):
    monkeypatch.setitem(tools.TOOLS, "t_needs_project", (_tool_needs_project, True))
    monkeypatch.setitem(tools.TOOLS, "t_all_optional", (_tool_all_optional, True))
    monkeypatch.setitem(tools.TOOLS, "t_buggy", (_tool_buggy, True))


def test_empty_body_is_still_an_empty_argument_object(client, fake_tools):
    r = client.post("/tool/t_all_optional", headers=AUTH)
    assert r.status_code == 200 and r.json()["result"] == {"include_archived": False}
    r = client.post("/tool/t_all_optional", headers={**AUTH, "content-type": "application/json"}, content=b"  \n")
    assert r.status_code == 200, "只有空白也当空对象"


def test_a_body_that_is_not_json_is_400_not_silently_empty(client, fake_tools):
    for raw in (b'{"include_archived": tr', b"include_archived=true", "{\"x\": \"\xe4\"}".encode("latin-1")):
        r = client.post("/tool/t_all_optional", headers={**AUTH, "content-type": "application/json"}, content=raw)
        assert r.status_code == 400, (raw, r.status_code)
        assert r.json()["detail"] == "body must be valid JSON"


def test_argument_binding_errors_are_400_and_name_the_parameter(client, fake_tools):
    r = client.post("/tool/t_needs_project", json={}, headers=AUTH)
    assert r.status_code == 400 and "project_id" in r.json()["detail"], "缺必填"
    r = client.post("/tool/t_needs_project", json={"project_id": "p", "nope": 1}, headers=AUTH)
    assert r.status_code == 400 and "nope" in r.json()["detail"], "多了不认识的参数"
    r = client.post("/tool/t_needs_project", json={"project_id": "p", "_user_id": "冒名"}, headers=AUTH)
    assert r.status_code == 200, "注入参数照旧先摘掉再由服务端填, 不算多出来的参数"


def test_a_type_error_inside_the_tool_is_still_a_500(client, fake_tools):
    r = client.post("/tool/t_buggy", json={}, headers=AUTH)
    assert r.status_code == 500 and r.json()["detail"].startswith("TypeError (ref "), r.text
