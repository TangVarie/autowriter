"""写作台不再要 Streamlit(2026-12-22, TV D-263)。

根目录的 config / db / memory / projects / image_handler 原来都 import Streamlit(老网页界面留下的), 写作台进程跟着把它整个
装进来。这里钉两件事:
  1. 没有代码再 import Streamlit; 没装它, 写作台要用的每个模块照样起得来。
  2. 写作台真的会调到、别处没有单独测过的那几个函数, 拿掉 Streamlit 分支后一个样。
     有专门测试的不重复: upsert_memory / backfill_memory_embeddings / is_memory_muted_now 见 test_rule_lifecycle,
     update_item_status 见 test_decision_provenance, create_project 见 test_create_project,
     build_layered_system_prompt 见 test_layer_rules, _bounded_number 见 test_config_bad_numbers。
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

import config
import db
import dedup
import memory
import projects
from tests.fakes import FakeClient

ROOT = Path(__file__).resolve().parent.parent
GONE = {"streamlit", "extra_streamlit_components"}


# ── 1. 不 import Streamlit, 没装也起得来 ─────────────────────────────────

def test_no_code_imports_streamlit():
    files = list(ROOT.glob("*.py")) + list((ROOT / "deskcore").rglob("*.py")) + list((ROOT / "scripts").rglob("*.py"))
    assert {"db.py", "core.py"} <= {p.name for p in files}, "没扫到, 守卫自己坏了"
    hits = []
    for path in files:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                     else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            hits += [f"{path.name}:{node.lineno} {n}" for n in names if n.split(".")[0] in GONE]
    assert not hits, hits


def test_no_leftover_cache_clearing():
    """db 的读函数不再有缓存外壳, 还去清它只会每次抛 AttributeError 再被吞掉。"""
    hits = [f"{path.name}:{node.lineno}" for path in list(ROOT.glob("*.py")) + list((ROOT / "deskcore").rglob("*.py"))
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(node, ast.Attribute) and node.attr == "clear" and isinstance(node.value, ast.Attribute)
            and isinstance(node.value.value, ast.Name) and node.value.value.id in ("db", "memory", "projects")]
    assert not hits, hits


_BOOT = """
import sys
for name in ("streamlit", "extra_streamlit_components"):
    sys.modules[name] = None          # 等于没装: 谁 import 谁就 ImportError
import deskcore.core, deskcore.store, deskcore.cli, deskcore.tools
import projects, image_handler        # core.py 用到时才 import 的, 和只剩测试在用的
if sys.argv[1] == "app":
    import deskcore.app
print("ok")
"""


@pytest.mark.parametrize("what", ["core", "app"])
def test_service_starts_without_streamlit_installed(what):
    if what == "app":
        pytest.importorskip("fastapi")
        pytest.importorskip("mcp")
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    got = subprocess.run([sys.executable, "-c", _BOOT, what], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert got.returncode == 0 and got.stdout.strip().endswith("ok"), got.stderr[-1500:]


# ── 2. config ────────────────────────────────────────────────────────────

def test_get_secret_reads_env_and_treats_empty_as_unset(monkeypatch):
    monkeypatch.setenv("AW_TEST_KEY", "v")
    assert config._get_secret("AW_TEST_KEY", "d") == "v"
    monkeypatch.setenv("AW_TEST_KEY", "")
    assert config._get_secret("AW_TEST_KEY", "d") == "d"
    monkeypatch.delenv("AW_TEST_KEY")
    assert config._get_secret("AW_TEST_KEY") == ""


# ── 3. db ────────────────────────────────────────────────────────────────

def _writes(client, op):
    return [c for c in client.calls if c["op"] == op]


def test_create_batch_inserts_one_row_and_returns_it():
    client = FakeClient({"batches": []})
    row = db.create_batch(client, "u1", "p1", "战术甲", {"source": "deskcore"}, ["x"])
    want = {"project_id": "p1", "tactic": "战术甲", "params": {"source": "deskcore"}, "ai_engines": ["x"], "user_id": "u1"}
    assert {k: row[k] for k in want} == want
    assert len(client.rows["batches"]) == 1


def test_delete_items_deletes_only_these_ids_in_chunks():
    ids = [f"i{n}" for n in range(230)]
    client = FakeClient({"items": [{"id": i} for i in ids + ["keep"]]})
    db.delete_items(client, ids + [None, ""])
    assert [r["id"] for r in client.rows["items"]] == ["keep"]
    assert len(_writes(client, "delete")) == 3, "100 个一块"
    asked = [v for c in _writes(client, "delete") for f in c["filters"] if f[0] == "in" for v in f[2]]
    assert asked == ids, "空的 id 不能混进去: 真库里 id 是 uuid, 混进一个空串整块删除都会报错"
    db.delete_items(client, [])
    assert len(_writes(client, "delete")) == 3, "空名单一次库都不碰"


@pytest.mark.parametrize("label", ["positive", "negative", None])
def test_set_item_example_label_touches_one_item(label):
    client = FakeClient({"items": [{"id": "a", "example_label": "x"}, {"id": "b", "example_label": "x"}]})
    assert db.set_item_example_label(client, "a", label)["example_label"] == label
    assert client.rows["items"] == [{"id": "a", "example_label": label}, {"id": "b", "example_label": "x"}]


def test_set_item_example_label_says_so_when_the_item_is_gone():
    with pytest.raises(db.WriteReturnedNoRow):
        db.set_item_example_label(FakeClient({"items": []}), "nope", "positive")


def test_reads_are_not_cached():
    """老界面给读函数套了 30–120 秒的缓存; 写作台必须每次都真读库。"""
    client = FakeClient({"projects": [{"id": "p1", "owner_id": "u1", "created_at": "2026-01-01"}]})
    assert len(db.list_projects(client, "u1")) == 1
    client.rows["projects"].append({"id": "p2", "owner_id": "u1", "created_at": "2026-01-02"})
    assert [p["id"] for p in db.list_projects(client, "u1")] == ["p2", "p1"]


def test_get_service_client_uses_the_service_key_and_our_schema(monkeypatch):
    seen = {}
    monkeypatch.setattr(db, "create_client", lambda url, key, options: seen.update(url=url, key=key, schema=options.schema) or "client")
    monkeypatch.setattr(config, "SUPABASE_SERVICE_ROLE_KEY", "svc")
    monkeypatch.setattr(config, "SUPABASE_URL", "https://x.supabase.co")
    assert db.get_service_client() == "client"
    assert seen == {"url": "https://x.supabase.co", "key": "svc", "schema": "autowriter"}
    monkeypatch.setattr(config, "SUPABASE_SERVICE_ROLE_KEY", "")
    with pytest.raises(RuntimeError, match="SUPABASE_SERVICE_ROLE_KEY"):
        db.get_service_client()


def test_small_db_helpers():
    assert list(db._in_chunks(list(range(5)), 2)) == [[0, 1], [2, 3], [4]]
    assert db._parse_pgvector("[0.5,1]") == [0.5, 1.0]
    assert db._parse_pgvector([1.0]) == [1.0] and db._parse_pgvector("[]") is None and db._parse_pgvector("坏的") is None
    want = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    for raw in ("2026-01-02T03:04:05Z", "2026-01-02T03:04:05+00:00", "2026-01-02T03:04:05", datetime(2026, 1, 2, 3, 4, 5)):
        assert db.parse_ts(raw) == want, raw
    assert db.parse_ts("2026-01-02T03:04:05.1234567") == want.replace(microsecond=123456)
    assert db.parse_ts("") is None and db.parse_ts("昨天") is None
    assert db._is_rule_memory({}) and db._is_rule_memory({"memory_type": "rule"})
    assert not db._is_rule_memory({"memory_type": "session"})


def test_restore_negative_proposal_writes_back_only_the_proposal():
    client = FakeClient({"items": [{"id": "a", "example_label": None, "example_label_proposal": None}]})
    db.restore_negative_proposal(client, "a", "negative_batch_rejected")
    assert client.rows["items"] == [{"id": "a", "example_label": None, "example_label_proposal": "negative_batch_rejected"}]
    with pytest.raises(ValueError):
        db.restore_negative_proposal(client, "a", "")


# ── 4. memory ────────────────────────────────────────────────────────────

def test_soft_rules_are_filtered_by_relevance_and_hard_ones_always_stay(monkeypatch):
    monkeypatch.setattr(dedup, "embeddings_available", lambda: True)
    monkeypatch.setattr(dedup, "embed_texts", lambda texts: [[1.0, 0.0] for _ in texts])
    rules = [{"content": "近", "embedding": [1.0, 0.0]}, {"content": "远", "embedding": [0.0, 1.0]},
             {"content": "没向量"}, {"content": "硬", "severity": "hard", "embedding": [0.0, 1.0]}]
    report: dict = {}
    assert [r["content"] for r in memory.filter_soft_by_relevance(rules, "写什么", report_sink=report)] == ["近", "没向量", "硬"]
    assert report["soft_filter_mode"] == "active" and [d["content"] for d in report["filtered"]] == ["远"]

    monkeypatch.setattr(dedup, "embeddings_available", lambda: False)
    assert memory.prepare_soft_context("写什么") == memory.SoftContext(None, "no_embedding_api")
    assert memory.filter_soft_by_relevance(rules, "写什么") == rules


# ── 5. projects ──────────────────────────────────────────────────────────

def test_tactics_stored_as_json_text_are_read_back():
    project = {"tactics": '[{"name": "战术甲", "prompt_suffix": "先说场景"}, {"name": "战术乙"}]'}
    assert projects.get_tactic_prompt_suffix(project, "战术甲") == "先说场景"
    assert projects.get_tactic_prompt_suffix(project, "战术乙") == "" == projects.get_tactic_prompt_suffix(project, "没有这个")
    assert projects.get_tactic_prompt_suffix({}, "战术甲") == ""
    assert projects._parse_json_field('{"a": 1}', {}) == {"a": 1} == projects._parse_json_field({"a": 1}, {})
    assert projects._parse_json_field("坏的", []) == [] == projects._parse_json_field(None, [])
