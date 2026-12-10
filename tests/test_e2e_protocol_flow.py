"""端到端: 用真实的 FastAPI app, 按协议的顺序把整条流程走一遍。

单测各盯各的函数; 这里盯的是**接线**: REST 层的参数透传(尤其 get_protocol 新加
的 local_version)、返回值里模型要看的那几个键真的在、跳过 check 直接 commit
真的进不了库、/health 真的带 pipeline 块、MCP 层的工具 schema 没把内部参数
漏出去。2026-09-17 那次塌方就是"每个零件都对、接起来不对"。
"""

from __future__ import annotations

import anyio
import pytest

from deskcore import core
from tests.fakes import FakeClient

fastapi_testclient = pytest.importorskip("fastapi.testclient")

ME = "22222222-2222-2222-2222-222222222222"
KEYS = '{"k-e2e": {"user_id": "%s", "name": "e2e"}}' % ME
H = {"X-Deskcore-Key": "k-e2e"}

BODIES = [
    ("秋招投了六十份简历没回音", "投到第六十份的时候我开始怀疑是不是邮箱坏了, 后来发现坏的是简历第一行。" * 4),
    ("绩点二点八也拿到了终面", "绩点这东西在群面之后就没人再提了, 面试官只问我上一段实习做成了什么。" * 4),
    ("签机构前我问了三个问题", "签之前我问了退费条款、导师是谁、上一届去了哪, 三个问题把销售问沉默了。" * 4),
]


@pytest.fixture
def env(monkeypatch):
    import deskcore.app as A_
    fake = FakeClient(rows={"projects": []})
    monkeypatch.setenv("DESKCORE_KEYS", KEYS)
    monkeypatch.setattr(core, "sb", lambda: fake)
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)
    monkeypatch.setattr(A_, "_health_probe_client", lambda: fake)
    A_._leak_cache.update(at=0.0, value=None)
    client = fastapi_testclient.TestClient(A_.app, raise_server_exceptions=False)

    def call(_tool, **args):
        r = client.post(f"/tool/{_tool}", json=args, headers=H)
        assert r.status_code == 200, f"{_tool}: {r.status_code} {r.text[:300]}"
        return r.json()["result"]
    return client, call, fake


def test_the_whole_protocol_end_to_end(env):
    client, call, fake = env
    from deskcore import tools as T

    # ── 0. 开场核版本: 三种分支都要在 REST 上打得通 ──────────────────────
    _, current = T.protocol_text()
    r = call("get_protocol", local_version=current)
    assert r["up_to_date"] is True and "protocol" not in r, "版本一致时不许再发全文"
    r = call("get_protocol", local_version="<!-- protocol_version: deadbeefcafe -->")
    assert r["up_to_date"] is False and r["protocol"] and "重新导入" in r["warning"]
    r = call("get_protocol")
    assert r["up_to_date"] is None and r["protocol"]

    # ── 1. 建项目 → 打开 ────────────────────────────────────────────────
    r = call("create_project", name="e2e-TUGE-D9", brand="TUGE")
    assert r["created"] is True
    pid = r["project_id"]
    brief = call("open_project", project_id=pid)
    assert "counts" in brief and "p0" in brief

    # ── 2. 发牌 ─────────────────────────────────────────────────────────
    r = call("draw_angles", project_id=pid, n=3)
    assert r["delivered"] == 3 and r["prompt_block"]
    keys = [a["angle_key"] for a in r["angles"]]
    assert len(set(keys)) == 3

    # ── 3. 查重 → 存档 + 参考分(带坐标) ─────────────────────────────────
    drafts = [{"title": t, "body": b, "angle_key": k} for (t, b), k in zip(BODIES, keys)]
    r = call("check_drafts", project_id=pid, drafts=drafts)
    assert r["summary"]["total"] == 3 and r["summary"]["reject"] == 0
    r = call("score_drafts", project_id=pid, drafts=drafts)
    assert r["written"] == 3 and r["rejected"] == []
    assert r["unattributed"] == 0 and "unattributed_warning" not in r
    assert r["consumed_angles"] == 3, r
    assert len(r["version_ids"]) == 3 and r["batch_id"]
    assert "gate_summary" in r
    assert r["judge"]["visible"] is True and "飞书" in r["next_step"], "D-120: 分数给写手看, 下一步是贴飞书"
    batch_id, vids = r["batch_id"], r["version_ids"]

    # ── 4. 跳过 check 直接再提交同一批: 一条都进不去(旧名 commit_drafts 走的是同一条路) ──────
    r = call("commit_drafts", project_id=pid, drafts=[{**d, "angle_key": None} for d in drafts])
    assert r["written"] == 0
    assert [x["index"] for x in r["rejected"]] == [0, 1, 2]
    assert {x["gate"] for x in r["rejected"]} == {"pre_commit"}
    assert "check_drafts" in r["note"]
    assert len(fake.rows["draft_fingerprints"]) == 3, "指纹库不许多出一条"

    # ── 4b. 运营从 WorkBuddy 粘来已发未入库的稿子: 不过闸, 幂等 ──────────
    published = [{"title": "上周发的一", "body": "上周已经发在小红书上的第一篇, 当时没入库。" * 4},
                 {"title": "上周发的二", "body": "上周已经发在小红书上的第二篇, 同样没入库。" * 4},
                 {"title": BODIES[0][0], "body": BODIES[0][1], "version_id": vids[0]}]  # 表里带 lineage 的行
    r = call("ingest_published", project_id=pid, drafts=published, dry_run=True)
    assert r["to_write"] == 2 and r["skipped_already_committed"] == 1 and r["minted"] == 0
    assert len(fake.rows["draft_fingerprints"]) == 3, "dry-run 不写"
    r = call("ingest_published", project_id=pid, drafts=published, source="TUGE-9月.xlsx")
    assert (r["minted"], r["fingerprinted"], r["skipped_already_committed"]) == (2, 2, 1), r
    assert len(fake.rows["draft_fingerprints"]) == 5
    assert r["batch_id"] != batch_id
    prov = next(b for b in fake.rows["batches"] if b["id"] == r["batch_id"])["params"]
    assert prov["source"] == "ingest" and prov["file"] == "TUGE-9月.xlsx"
    r = call("ingest_published", project_id=pid, drafts=published)
    assert r["minted"] == 0 and r["skipped_already_fingerprinted"] == 2, "重复调不翻倍"
    assert len(fake.rows["draft_fingerprints"]) == 5
    # 补进来的历史现在挡得住新稿子了
    r = call("check_drafts", project_id=pid, drafts=[published[0]])
    assert r["summary"]["reject"] == 1
    # 台账不受影响: 补历史不销角度, 漏斗块下面还是 3 发 3 销
    r = call("score_drafts", project_id=pid, drafts=[published[1]])
    assert r["written"] == 0, "同一篇已在指纹库里, 存档也塞不进去"

    # ── 5. 导出 / 人审已经撤了(D-120): 两个工具名都是 404, 不是悄悄成功 ─────────
    for gone in ("export_drafts", "review_drafts"):
        r = client.post(f"/tool/{gone}", json={"project_id": pid}, headers=H)
        assert r.status_code == 404, (gone, r.status_code, r.text[:200])

    # ── 6. /health 带漏斗块, 且这一批全销账 → 不红 ───────────────────────
    h = client.get("/health").json()
    pipe = h["config"]["pipeline"]
    assert pipe["ok"] is True and pipe["drawn"] == 3 and pipe["consumed"] == 3, pipe
    assert "projects" not in pipe and "e2e-TUGE-D9" not in client.get("/health").text, \
        "/health 不鉴权, 项目名单不许出现在里面"
    assert "pipeline" not in h or h["ok"] == (h["config"]["supabase"]["ok"]
                                             and h["config"]["vendored_vocab"]["ok"]
                                             and h["config"]["auth"]["ok"])


def test_mcp_tool_surface_matches_the_protocol():
    """MCP 层暴露给模型的 schema: get_protocol 有 local_version, 内部参数一个
    不许漏出去; instructions 说的是"核版本"而不是"取全文"。"""
    import deskcore.app as A_
    assert A_._mcp is not None, "mcp SDK 没装, /mcp 不存在"
    tools_ = anyio.run(A_._mcp.list_tools)
    by = {t.name: t for t in tools_}
    from deskcore import tools as T
    assert set(by) == set(T.TOOLS)
    gp = by["get_protocol"].inputSchema["properties"]
    assert "local_version" in gp and "_user_id" not in gp
    for t in tools_:
        assert not any(k.startswith("_") for k in t.inputSchema.get("properties", {})), t.name
    assert "protocol_version" in (A_._mcp.instructions or "")
    assert "取完整协议" not in (A_._mcp.instructions or "")
    # score_drafts 的说明要提到新键 —— 模型只看这个
    assert "unattributed" in by["score_drafts"].description
    assert "pre_commit" in by["score_drafts"].description
    assert "replaces_version_id" in by["score_drafts"].description and "飞书" in by["score_drafts"].description
    assert "score_drafts" in by["commit_drafts"].description, "旧名要指向新名"
    assert "不过闸" in by["ingest_published"].description
    # D-120: 人审 / 导出不再暴露给模型
    assert "review_drafts" not in by and "export_drafts" not in by
    cf = by["comments_for"].inputSchema["properties"]
    assert "link" in cf and "skill_version" in cf and "_user_id" not in cf
    # 2026-11-26 (§3.39): 仿写的参考原文是 check_drafts 可选的顶层参数, 在 schema 里看得见; 不叫 reference(发牌卡上的
    # 「参考结构」已经用了这个名字), 也不是必填 —— 不传的调用和以前一模一样
    cd = by["check_drafts"].inputSchema
    assert "reference_text" in cd["properties"] and "reference_text" not in cd.get("required", [])
    assert "reference" not in cd["properties"] and set(cd["required"]) == {"project_id", "drafts"}
    assert "reference_text" in by["check_drafts"].description and "哪一轮都一样" in by["check_drafts"].description
