"""命令行两处口径(ROC1.0 审查)。

1. ``projects`` / ``open`` / ``draw`` / ``check`` / ``ingest`` 有了可选的 ``--team``(默认同 ``--user``): W-76 之后归属按团队核,
   ``user_id`` 只管「谁」(抽牌记在谁名下、个人层规则)。工具层分开传这两个; CLI 原来只有 ``--user``, 团队项目只能把团队 id
   当 ``--user`` 传, ``draw`` 抽的牌就记到了没有人的身份上。这里只看 argparse 那层把两个 id 原样分开传给了 core。
2. ``rule-audit`` 的输出写明规则池口径: 按 owner 取的 ``shared_memories``(团队层 + owner 本人的个人层),
   其他写手的个人规则不在里面。

全部是合成 id, 不连库。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from deskcore import cli, core, ruleaudit, store

WRITER = "11111111-1111-4111-8111-111111111111"
TEAM = "22222222-2222-4222-8222-222222222222"
PROJ = "aaaaaaaa-0000-4000-8000-000000000001"


@pytest.fixture
def seen(monkeypatch):
    calls: dict[str, dict] = {}
    monkeypatch.setattr(core, "sb", lambda: object())

    def rec(name, ret):
        def _fn(*_a, **kw):
            calls[name] = kw
            return ret
        return _fn
    monkeypatch.setattr(core, "list_projects", rec("list_projects", []))
    monkeypatch.setattr(core, "build_writing_brief", rec("build_writing_brief", {}))
    monkeypatch.setattr(core, "draw_angles", rec("draw_angles", {"prompt_block": ""}))
    monkeypatch.setattr(core, "check_drafts", rec("check_drafts", {}))
    monkeypatch.setattr(core, "ingest_published", rec("ingest_published", {
        "skipped_already_fingerprinted": 0, "skipped_duplicate_in_sheet": 0, "to_write": 0}))
    return calls


@pytest.mark.parametrize("argv, fn", [
    (["projects"], "list_projects"),
    (["open", "--project", PROJ], "build_writing_brief"),
    (["draw", "--project", PROJ, "-n", "1"], "draw_angles"),
    (["check", "--project", PROJ, "--file", "__DRAFTS__"], "check_drafts"),
    (["ingest", "--project", PROJ, "--xlsx", "x.xlsx", "--dry-run"], "ingest_published"),
])
def test_team_and_user_are_passed_separately_and_team_defaults_to_user(seen, monkeypatch, tmp_path, capsys, argv, fn):
    drafts = tmp_path / "drafts.json"
    drafts.write_text(json.dumps([{"title": "t", "body": "b"}]), encoding="utf-8")
    argv = [str(drafts) if a == "__DRAFTS__" else a for a in argv]
    from deskcore import ingest as I
    monkeypatch.setattr(I, "read_published_xlsx", lambda *a, **k: {
        "shape": "title_body", "rows": [], "skipped_with_lineage": 0, "skipped_empty": 0})

    assert cli.main(argv + ["--user", WRITER, "--team", TEAM]) == 0
    assert seen[fn]["user_id"] == WRITER, "抽牌 / 个人层看写手本人"
    assert seen[fn]["team_id"] == TEAM, "归属按团队核"

    seen.clear()
    assert cli.main(argv + ["--user", WRITER]) == 0
    assert seen[fn]["user_id"] == WRITER and seen[fn]["team_id"] == WRITER, "没给 --team 时同 --user(原来的行为)"
    capsys.readouterr()


def test_draw_help_says_it_writes_the_production_ledger(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    assert "真写生产台账" in capsys.readouterr().out


def test_rule_audit_output_states_the_pool_scope(monkeypatch, capsys):
    rule = {"id": "r-1", "content": "示例规则", "severity": "hard", "status": "confirmed",
            "memory_type": "rule", "rule_kind": None, "rule_payload": None}
    monkeypatch.setattr(store, "projects_with_rules",
                        lambda sb: [{"id": PROJ, "owner_id": TEAM}])
    monkeypatch.setattr(store, "project_row", lambda sb, pid: {"id": PROJ, "owner_id": TEAM})
    monkeypatch.setattr(store, "shared_memories", lambda sb, pid, owner, team_id=None: ([rule], []))
    monkeypatch.setattr(store, "rule_compiles_for", lambda sb, ids: {})

    assert cli._rule_audit(None, object(), SimpleNamespace(project=None, json=True)) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["scope"] == ruleaudit.POOL_SCOPE == "team+owner_personal"
    assert "不含其他写手的个人规则" in out["scope_note"]
    assert out["projects"][0]["total"] == 1

    assert cli._rule_audit(None, object(), SimpleNamespace(project=PROJ, json=True)) == 0
    one = json.loads(capsys.readouterr().out)
    assert one["scope"] == "team+owner_personal" and one["project_id8"] == PROJ[:8]

    assert cli._rule_audit(None, object(), SimpleNamespace(project=None, json=False)) == 0
    text = capsys.readouterr().out
    assert text.startswith("口径: ") and "不含其他写手的个人规则" in text
