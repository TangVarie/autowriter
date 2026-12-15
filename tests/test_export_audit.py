"""export-audit 只读巡检（2026-12-15 加，P3）：活跃绑定项目导出目标普查 + DESKCORE_KEYS 名字核对。

全是合成数据：项目代号 LUMI/LKN/DEMO、表标识 bascDEMO / tblDEMO、钥匙用 k-... 合成串。
钉的几件事：只读、0 写；表标识只打前 4 位；原始 key 绝不打印；空名 / 占位名 / 跨钥匙重名自动标出；
未配导出目标的活跃项目代号清单能点出 LUMI / LKN；归档项目不算活跃。
"""
from __future__ import annotations

import json

from deskcore import cli, core, feishuexport
from tests.fakes import FakeClient

ENV = {"DESKCORE_KEYS": "{}", "SUPABASE_SERVICE_ROLE_KEY": "synthetic-secret"}


def _client():
    return FakeClient(rows={
        "tv_project_map": [
            {"tv_project_id": "LUMI_phase1", "project_id": "p-lumi-1", "ingest_target": True, "note": ""},
            {"tv_project_id": "LUMI_phase2", "project_id": "p-lumi-2", "ingest_target": False, "note": ""},
            {"tv_project_id": "LKN_phase1", "project_id": "p-lkn-1", "ingest_target": True, "note": ""},
            {"tv_project_id": "DEMO_phase1", "project_id": "p-demo", "ingest_target": True, "note": ""},
            {"tv_project_id": "OLD_phase1", "project_id": "p-old", "ingest_target": True, "note": ""},
        ],
        "projects": [
            {"id": "p-lumi-1", "name": "示例项目一", "brand": "示例牌甲",
             "default_params": json.dumps({"feishu_export": {
                 "app_token": "bascLUMISECRET", "table_id": "tblLUMISECRET", "content_column": "笔记"}})},
            {"id": "p-lumi-2", "name": "示例项目二", "brand": "示例牌甲",
             "default_params": "{}"},
            {"id": "p-lkn-1", "name": "示例项目三", "brand": "示例牌乙",
             "default_params": "{}"},
            {"id": "p-demo", "name": "示例项目四", "brand": "示例牌丙",
             "default_params": json.dumps({"archived": True})},
            {"id": "p-old", "name": "示例项目五", "brand": "示例牌丁",
             "default_params": json.dumps({"archived": True})},
        ],
    })


def _env(keys):
    return {"DESKCORE_KEYS": json.dumps(keys, ensure_ascii=False),
            "SUPABASE_SERVICE_ROLE_KEY": "synthetic-secret"}


def test_export_audit_projects_and_masking():
    client = _client()
    out = feishuexport.export_audit(client, env=_env({}))
    got = {p["tv_project_id"]: p for p in out["projects"]}
    assert "DEMO_phase1" not in got and "OLD_phase1" not in got, "归档项目不算活跃"
    assert got["LUMI_phase1"]["export_configured"] is True
    assert got["LUMI_phase1"]["app_token_masked"].startswith("basc") and got["LUMI_phase1"]["app_token_masked"].endswith("***")
    assert got["LUMI_phase1"]["table_id_masked"].startswith("tblL")
    assert got["LUMI_phase2"]["export_configured"] is False
    assert got["LKN_phase1"]["export_configured"] is False
    assert out["missing_export_codes"] == ["LKN", "LUMI"], "未配导出目标的活跃项目代号（去重、排序）"
    assert out["partial_export_codes"] == [], "LUMI 一个已配一个未配时不算：先看 by_tv"
    text = feishuexport.format_export_audit(out)
    assert "bascLUMISECRET" not in text and "tblLUMISECRET" not in text
    assert "尚未登记飞书导出目标的活跃项目代号清单" in text
    assert "[已配导出目标]" in text and "[未配导出目标]" in text
    # 只读：没有任何写调用
    assert all(c["op"] == "select" for c in client.calls)


def test_export_audit_keys_flags_without_printing_raw_keys():
    keys = {
        "k-lumi-admin-0123456789": {"user_id": "u-admin", "team_id": "u-admin", "name": "写手甲", "team_rule_admin": True},
        "k-writer-a-0123456789": {"user_id": "u-a", "team_id": "u-team", "name": "写手甲"},
        "k-writer-b-0123456789": {"user_id": "u-b", "team_id": "u-team", "name": ""},
        "k-writer-c-0123456789": {"user_id": "u-c", "team_id": "u-team", "name": "default"},
        "k-writer-d-0123456789": {"user_id": "u-d", "team_id": "u-d", "name": "示例占位"},
    }
    out = feishuexport.export_audit(_client(), env=_env(keys))
    rows = out["keys"]["keys"]
    assert len(rows) == 5 and out["keys"]["configured"] is True
    assert all(len(r["fingerprint"]) == 16 for r in rows)
    admin = next(r for r in rows if r["name"] == "写手甲" and r["team_rule_admin"] is True)
    assert "跨钥匙重名" in admin["flags"]
    assert all("跨钥匙重名" in r["flags"] for r in rows if r["name"] == "写手甲")
    assert out["keys"]["duplicate_names"] == {"写手甲": 2}
    empty = next(r for r in rows if not r["name"])
    assert "名字为空" in empty["flags"]
    assert "疑似默认占位符" in next(r for r in rows if r["name"] == "default")["flags"]
    assert "疑似默认占位符" in next(r for r in rows if r["name"] == "示例占位")["flags"]
    text = feishuexport.format_export_audit(out)
    for raw in keys:
        assert raw not in text, "原始 key 绝不能出现在输出里"
    assert "跨钥匙重名" in text and "名字为空" in text and "team_rule_admin=True" in text


def test_export_audit_key_env_edge_cases():
    out = feishuexport.export_audit(_client(), env={})
    assert out["keys"]["configured"] is False and "DESKCORE_KEYS 未设置" in feishuexport.format_export_audit(out)
    bad = feishuexport.export_audit(_client(), env={"DESKCORE_KEYS": "{不是 JSON"})
    assert bad["keys"]["mode"] == "invalid" and bad["keys"]["keys"] == []
    assert "不是 JSON" not in feishuexport.format_export_audit(bad)
    single = feishuexport.export_audit(_client(), env={"DESKCORE_API_KEY": "k-single-0123456789",
                                                       "SUPABASE_SERVICE_ROLE_KEY": "synthetic-secret"})
    assert single["keys"]["mode"] == "single" and len(single["keys"]["keys"][0]["fingerprint"]) == 16
    assert "k-single-0123456789" not in feishuexport.format_export_audit(single)


def test_export_audit_triage_activity_and_by_code():
    """D-229 U7：pid[:8] / ingest_target / batch_count / last_batch_date / triage_hint / by_code 跨期汇总。"""
    from datetime import date

    rows = {
        "tv_project_map": [
            {"tv_project_id": "BJS_phase1", "project_id": "p-bjs-old-0001", "ingest_target": True, "note": ""},
            {"tv_project_id": "BJS_phase2", "project_id": "p-bjs-new-0002", "ingest_target": False, "note": ""},
            {"tv_project_id": "LUMI_phase1", "project_id": "p-lumi-000003", "ingest_target": True, "note": ""},
        ],
        "projects": [
            {"id": "p-bjs-old-0001", "name": "项目甲", "brand": "牌甲", "default_params": "{}"},
            {"id": "p-bjs-new-0002", "name": "项目乙", "brand": "牌乙",
             "default_params": json.dumps({"feishu_export": {
                 "app_token": "bascNEWSECRET", "table_id": "tblNEWSECRET", "content_column": "笔记内容"}})},
            {"id": "p-lumi-000003", "name": "项目丙", "brand": "牌丙", "default_params": "{}"},
        ],
        "batches": [
            {"id": "b1", "project_id": "p-bjs-new-0002", "created_at": "2026-12-10T08:00:00+00:00"},
            {"id": "b2", "project_id": "p-lumi-000003", "created_at": "2026-09-01T08:00:00+00:00"},
        ],
    }
    client = FakeClient(rows=rows)
    out = feishuexport.export_audit(client, env=_env({}), today=date(2026, 12, 15))
    got = {p["tv_project_id"]: p for p in out["projects"]}
    assert got["BJS_phase1"]["project_id_short"] == "p-bjs-ol"
    assert got["BJS_phase1"]["ingest_target"] is True
    assert got["BJS_phase2"]["ingest_target"] is False
    assert got["BJS_phase1"]["batch_count"] == 0 and "候选归档" in got["BJS_phase1"]["triage_hint"]
    assert got["LUMI_phase1"]["batch_count"] == 1
    assert got["LUMI_phase1"]["last_batch_date"] == "2026-09-01"
    assert "超 30 天" in got["LUMI_phase1"]["triage_hint"] and "核实停投归档" in got["LUMI_phase1"]["triage_hint"]
    # 已配行无 triage_hint，但有成稿活跃度
    assert got["BJS_phase2"]["triage_hint"] == "" and got["BJS_phase2"]["batch_count"] == 1
    # by_code 跨期合并：BJS 合计 1/2 → 部分已配（不再出现「完全未配」的误读）
    assert out["by_code"]["BJS"]["total"] == 2 and out["by_code"]["BJS"]["configured"] == 1
    assert out["by_code"]["BJS"]["state"] == "部分已配"
    assert len(out["by_code"]["BJS"]["phases"]) == 2
    assert out["by_code"]["LUMI"]["state"] == "未配"
    # 向后兼容：既有清单口径字段保留
    assert out["partial_export_codes"] == [] and out["missing_export_codes"] == ["BJS", "LUMI"]
    text = feishuexport.format_export_audit(out)
    assert "按短代号跨期汇总" in text and "BJS [部分已配] 1/2" in text
    assert "pid p-bjs-ol" in text and "候选归档" in text and "核实停投归档" in text
    assert "bascNEWSECRET" not in text and "tblNEWSECRET" not in text
    assert all(c["op"] == "select" for c in client.calls), "只读：不得有任何写调用"


def test_export_audit_batch_lookup_failure_is_unknown_not_zero():
    """Codex D-229 P2：批次查询失败不得把项目误报成「0 批 → 候选归档」。"""
    from datetime import date

    class _BoomBatches(FakeClient):
        def table(self, name):
            if name == "batches":
                raise RuntimeError("batches unavailable")
            return super().table(name)

    client = _BoomBatches(rows={
        "tv_project_map": [
            {"tv_project_id": "LUMI_phase1", "project_id": "p-lumi-000003", "ingest_target": True, "note": ""},
        ],
        "projects": [
            {"id": "p-lumi-000003", "name": "项目丙", "brand": "牌丙", "default_params": "{}"},
        ],
    })
    out = feishuexport.export_audit(client, env=_env({}), today=date(2026, 12, 15))
    row = out["projects"][0]
    assert row["batch_count"] is None and row["activity_known"] is False
    assert "暂缓归档" in row["triage_hint"] and "候选归档" not in row["triage_hint"]
    text = feishuexport.format_export_audit(out)
    assert "批次=未查到" in text and "候选归档" not in text
    assert all(c["op"] == "select" for c in client.calls)


def test_export_audit_cli_command_prints_and_returns_zero(monkeypatch, capsys):
    client = _client()
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps({
        "k-cli-test-0123456789": {"user_id": "u-1", "team_id": "u-1", "name": "写手乙"}}, ensure_ascii=False))
    rc = feishuexport.export_audit_cli(client, env=_env({
        "k-cli-test-0123456789": {"user_id": "u-1", "team_id": "u-1", "name": "写手乙"}}))
    text = capsys.readouterr().out
    assert rc == 0 and "[已配导出目标]" in text and "写手乙" in text and "k-cli-test-0123456789" not in text
    # 命令本身注册在 CLI（parser 接受 export-audit，不需要 --project）
    seen = []
    monkeypatch.setattr(core, "sb", lambda: client)
    monkeypatch.setattr(cli, "_dispatch", lambda ap, args: (seen.append(args), 0)[1])
    assert cli.main(["export-audit"]) == 0 and seen and seen[0].cmd == "export-audit"
