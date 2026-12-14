"""Card I · 存稿小批写入、逐篇回执回退与同域标题向量复用回归测试。

验证五组核心契约:
  1. 10 篇三段写入(建档 + 角度销账 + 底稿转正)数据库往返从 61 趟压至 ≤5 趟(实测 5 趟; 5/10/20 篇均为 5 趟,
     真实单篇保持单列 6 趟不发多余批量 RPC), 且最终库状态与逐篇路径 100% 一致;
  2. 生产库尚未执行 migrations/028(报 PGRST202 或无 rpc 方法)时, 自动无感降级到纯 PostgREST 路径, 结果完全一致;
  3. 任一阶段中途部分失败时, 仅对未完成条目切回逐篇路径, 绝不重放已成功条目, 且不留孤儿 item; 超时同版重试幂等;
  4. 严禁用底稿快照跳过锁内最终语义查重(同标题异正文并发提交必拦), 严禁用 max(UUID v4) 当游标(并发小 UUID 必拦);
  5. 标题向量短时复用严格隔离 (project_id, team_id, user_id, EMBEDDING_MODEL, EMBEDDING_DIM, 规范化标题),
     跨写手 / 跨团队 / 跨项目 / 换模型 / 超时 / 失败(None)绝不串用或缓存脏值。
"""
from __future__ import annotations

import hashlib
from typing import Any

import pytest

import dedup
from deskcore import core, fingerprint as fp, store
from tests.fakes import FakeClient

ME = "11111111-1111-4111-8111-111111111111"
MATE = "22222222-2222-4222-8222-222222222222"
TEAM_A = "aaaaaaaa-1111-4111-8111-111111111111"
TEAM_B = "bbbbbbbb-2222-4222-8222-222222222222"
PROJ = "cccccccc-0000-4000-8000-000000000001"
OTHER_PROJ = "cccccccc-0000-4000-8000-000000000002"


def _distinct_body(idx: int) -> str:
    alphabet = (
        "甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉戌亥"
        "乾坤震巽坎离艮兑金木水火土春夏秋冬山川湖海星辰日月"
    )
    h = hashlib.sha256(f"card-i-body-{idx}".encode("utf-8")).digest()
    chars = [alphabet[(h[j % len(h)] + j * 7 + idx * 13) % len(alphabet)] for j in range(180)]
    return f"第{idx}篇独立实测记录：" + "".join(chars) + f"。结论编号{idx * 97 + 13}。"


def _make_drafts(n: int, *, prefix: str = "测评") -> list[dict[str, Any]]:
    return [
        {
            "title": f"{prefix}标题_{i:02d}_客观对比",
            "body": _distinct_body(i),
            "angle_key": f"{(5000 + i):020x}",
            "keywords": [f"kw_{i}"],
        }
        for i in range(n)
    ]


def _install_028_rpcs(c: FakeClient) -> None:
    """在 FakeClient 上安装与 migrations/028_batch_commit_helpers.sql 语义一致的两个批量 RPC。"""

    def _consume_rpc(args: dict[str, Any]) -> list[dict[str, Any]]:
        pid = str(args.get("_project_id") or "")
        uid = str(args.get("_user_id") or "") or None
        items = args.get("_items") or []
        if not items:
            return []
        now_s = store.iso_now()
        ledger = c.rows.setdefault("angle_ledger", [])
        out: list[dict[str, Any]] = []
        for entry in items:
            idx = int(entry["idx"])
            akey = str(entry.get("angle_key") or "")
            vid = str(entry.get("version_id") or "")
            already = next(
                (r for r in ledger
                 if r.get("project_id") == pid and r.get("angle_key") == akey
                 and vid and str(r.get("consumed_version_id") or "") == vid),
                None,
            )
            if already is not None:
                out.append({
                    "idx": idx,
                    "consumed": True,
                    "ledger_id": already.get("id"),
                    "layer": store._draw_layer(already.get("dims")),
                    "drawn_by": already.get("drawn_by"),
                    "reused_same_version": True,
                })
                continue
            cands = [
                r for r in ledger
                if r.get("project_id") == pid and r.get("angle_key") == akey
                and r.get("consumed_version_id") is None
            ]
            cands.sort(key=lambda r: (str(r.get("drawn_at") or ""), str(r.get("id") or "")))
            if not cands:
                out.append({
                    "idx": idx,
                    "consumed": False,
                    "ledger_id": None,
                    "layer": None,
                    "drawn_by": None,
                    "reused_same_version": False,
                })
                continue
            mine = [r for r in cands if uid and str(r.get("drawn_by") or "") == uid]
            target = (mine or cands)[0]
            target["consumed_version_id"] = vid
            target["consumed_at"] = now_s
            out.append({
                "idx": idx,
                "consumed": True,
                "ledger_id": target.get("id"),
                "layer": store._draw_layer(target.get("dims")),
                "drawn_by": target.get("drawn_by"),
                "reused_same_version": False,
            })
        return out

    def _supersede_rpc(args: dict[str, Any]) -> list[dict[str, Any]]:
        pid = str(args.get("_project_id") or "")
        pairs = args.get("_pairs") or []
        if not pairs:
            return []
        now_s = store.iso_now()
        snaps = c.rows.setdefault("draft_snapshots", [])
        out: list[dict[str, Any]] = []
        for p in pairs:
            tfp = str(p.get("text_fp") or "")
            vid = str(p.get("version_id") or "")
            cnt = 0
            for s in snaps:
                if s.get("project_id") == pid and s.get("text_fp") == tfp and s.get("promoted_at") is None:
                    s["version_id"] = vid
                    s["promoted_at"] = now_s
                    cnt += 1
            out.append({"text_fp": tfp, "updated_count": cnt})
        return out

    c.rpc_impl["deskcore_consume_angles"] = _consume_rpc
    c.rpc_impl["deskcore_supersede_snapshots"] = _supersede_rpc


def _install_commit_fp_rpc(c: FakeClient) -> None:
    def _commit_fp(args: dict[str, Any]) -> list[dict[str, Any]]:
        pid = args["_project_id"]
        uid = args["_user_id"]
        out = []
        fps = c.rows.setdefault("draft_fingerprints", [])
        for idx, r in enumerate(args.get("_rows") or []):
            oh = r.get("opening_hash") or ""
            hit = next((f for f in fps if f.get("project_id") == pid and oh and f.get("opening_hash") == oh), None)
            if hit is not None:
                out.append({"idx": idx, "status": "rejected", "collided_with": hit.get("title") or "",
                            "detail": "正文开头与库中已有稿件完全一致"})
                continue
            fps.append({
                "id": f"fp-{r['version_id']}",
                "project_id": pid,
                "user_id": uid,
                "version_id": r["version_id"],
                "title": r.get("title") or "",
                "opening": r.get("opening") or "",
                "opening_hash": oh,
                "ngram_hashes": list(r.get("ngram_hashes") or []),
                "title_embedding": r.get("title_embedding"),
                "embedding_model": r.get("embedding_model"),
                "angle_key": r.get("angle_key"),
            })
            out.append({"idx": idx, "status": core.COMMIT_STATUS_INSERTED, "collided_with": None, "detail": None})
        return out

    c.rpc_impl["deskcore_commit_fingerprints"] = _commit_fp


def _seed_ledger_and_snapshots(drafts: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    ledger: list[dict[str, Any]] = []
    snaps: list[dict[str, Any]] = []
    for i, d in enumerate(drafts):
        # 队友更早抽的牌(P) + 本人较晚抽的牌(T/Q): 核验本人角度优先!
        ledger.append({
            "id": f"led-mate-{i}",
            "project_id": PROJ,
            "angle_key": d["angle_key"],
            "drawn_by": MATE,
            "drawn_at": f"2026-12-01T00:{i:02d}:00+00:00",
            "dims": {"_draw": {"ly": "P"}},
            "consumed_version_id": None,
            "consumed_at": None,
        })
        ledger.append({
            "id": f"led-mine-{i}",
            "project_id": PROJ,
            "angle_key": d["angle_key"],
            "drawn_by": ME,
            "drawn_at": f"2026-12-05T00:{i:02d}:00+00:00",
            "dims": {"_draw": {"ly": "T" if i % 2 == 0 else "Q"}},
            "consumed_version_id": None,
            "consumed_at": None,
        })
        snaps.append({
            "id": f"snap-{i}",
            "project_id": PROJ,
            "user_id": ME,
            "check_id": "check-01",
            "title": d["title"],
            "body": d["body"],
            "angle_key": d["angle_key"],
            "text_fp": core._draft_text_fp(d["title"], d["body"]),
            "status": "pass",
            "promoted_at": None,
            "version_id": None,
        })
    return ledger, snaps


# ══════════════════════════════════════════════════════════════════════
# 1 · 61 → ≤5 趟压缩与三路径状态 100% 一致
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("n,max_calls", [(1, 6), (5, 5), (10, 5), (20, 5)])
def test_three_stage_roundtrips_scale_within_budget_and_keep_single_draft_separate(n: int, max_calls: int):
    drafts = _make_drafts(n)
    ledger, snaps = _seed_ledger_and_snapshots(drafts)
    c = FakeClient(rows={"angle_ledger": ledger, "draft_snapshots": snaps})
    _install_028_rpcs(c)

    entries = [
        {
            "version_id": f"10000000-0000-4000-8000-{i:012d}",
            "title": d["title"],
            "body": d["body"],
            "keywords": d["keywords"],
        }
        for i, d in enumerate(drafts)
    ]
    minted = store.mint_draft_identity(c, PROJ, ME, "", entries)
    assert minted["error"] is None and len(minted["versions"]) == n

    ang_res = store.consume_angles(
        c,
        PROJ,
        [{"idx": i, "angle_key": d["angle_key"], "version_id": entries[i]["version_id"]} for i, d in enumerate(drafts)],
        user_id=ME,
    )
    assert len(ang_res) == n and all(r["consumed"] for r in ang_res)
    # 必须全部命中本人那一行(T/Q), 队友更早的 P 行一律不动
    assert [r["id"] for r in ang_res] == [f"led-mine-{i}" for i in range(n)]
    assert [r["layer"] for r in ang_res] == ["T" if i % 2 == 0 else "Q" for i in range(n)]
    assert all(r["consumed_version_id"] is None for r in c.rows["angle_ledger"] if r["id"].startswith("led-mate-"))

    receipts: dict[str, int] = {}
    sup_n = store.supersede_snapshots(
        c,
        PROJ,
        {core._draft_text_fp(d["title"], d["body"]): entries[i]["version_id"] for i, d in enumerate(drafts)},
        receipts=receipts,
    )
    assert sup_n == n and sum(receipts.values()) == n

    total_roundtrips = len(c.calls) + len(c.rpc_calls)
    assert total_roundtrips <= max_calls, f"n={n} 时发出 {total_roundtrips} 趟 > {max_calls}"
    if n == 1:
        assert c.rpc_calls == [], "真实单篇走单条路径, 不额外调批量 RPC"
    else:
        assert total_roundtrips == 5


def test_ten_draft_batch_rpc_pure_store_and_legacy_per_item_produce_identical_state():
    """10 篇批量 RPC 路径、028 未部署纯 PostgREST 降级路径、与逐篇调用的最终状态逐字段相等。"""
    drafts = _make_drafts(10)
    vids = [f"20000000-0000-4000-8000-{i:012d}" for i in range(10)]

    def _run_mode(mode: str) -> dict[str, Any]:
        ledger, snaps = _seed_ledger_and_snapshots(drafts)
        c = FakeClient(rows={"angle_ledger": ledger, "draft_snapshots": snaps})
        if mode == "rpc":
            _install_028_rpcs(c)
        entries = [
            {"version_id": vids[i], "title": d["title"], "body": d["body"], "keywords": d["keywords"]}
            for i, d in enumerate(drafts)
        ]
        if mode == "legacy":
            batch = store.db.create_batch(c, user_id=ME, project_id=PROJ, tactic="", params={"source": "deskcore"},
                                          ai_engines=[store.DESKCORE_AI_ENGINE])
            minted_map: dict[str, str] = {}
            for e in entries:
                store._mint_entry_single(c, batch["id"], ME, e, minted_map)
            layers = []
            for i, d in enumerate(drafts):
                hit: dict[str, Any] = {}
                assert store.consume_angle(c, PROJ, d["angle_key"], vids[i], user_id=ME, row=hit)
                layers.append((hit.get("id"), hit.get("layer")))
            sup = 0
            for i, d in enumerate(drafts):
                tfp = core._draft_text_fp(d["title"], d["body"])
                sup += store.supersede_snapshots(c, PROJ, {tfp: vids[i]})
        else:
            m = store.mint_draft_identity(c, PROJ, ME, "", entries)
            assert m["error"] is None and len(m["versions"]) == 10
            ang = store.consume_angles(
                c, PROJ,
                [{"idx": i, "angle_key": d["angle_key"], "version_id": vids[i]} for i, d in enumerate(drafts)],
                user_id=ME,
            )
            layers = [(r["id"], r["layer"]) for r in ang]
            sup = store.supersede_snapshots(
                c, PROJ, {core._draft_text_fp(d["title"], d["body"]): vids[i] for i, d in enumerate(drafts)}
            )

        return {
            "versions": sorted((v["id"], v["title"], v["body"], v["version_num"]) for v in c.rows["versions"]),
            "items": sorted((it["best_version_id"], it["status"], it["user_id"]) for it in c.rows["items"]),
            "ledger": sorted((r["id"], r["consumed_version_id"]) for r in c.rows["angle_ledger"]),
            "snaps": sorted((s["id"], s["version_id"], s["promoted_at"] is not None) for s in c.rows["draft_snapshots"]),
            "layers": layers,
            "sup": sup,
            "roundtrips": len(c.calls) + len(c.rpc_calls),
        }

    s_rpc = _run_mode("rpc")
    s_pure = _run_mode("pure_store")
    s_leg = _run_mode("legacy")

    assert s_rpc["roundtrips"] == 5
    for k in ("versions", "items", "ledger", "snaps", "layers", "sup"):
        assert s_rpc[k] == s_leg[k], f"rpc vs legacy mismatch on {k}"
        assert s_pure[k] == s_leg[k], f"pure_store vs legacy mismatch on {k}"


def test_end_to_end_commit_drafts_10_items_preserves_output_and_layers(monkeypatch):
    monkeypatch.setattr(dedup, "embeddings_available", lambda: False)
    drafts = _make_drafts(10)
    ledger, snaps = _seed_ledger_and_snapshots(drafts)
    c = FakeClient(rows={
        "projects": [{"id": PROJ, "name": "项目", "brand": "B", "owner_id": ME,
                      "calibration_notes": "", "tactics": "[]", "default_params": "{}"}],
        "angle_ledger": ledger,
        "draft_snapshots": snaps,
    })
    _install_028_rpcs(c)
    _install_commit_fp_rpc(c)

    out = core.commit_drafts(c, PROJ, drafts, user_id=ME)
    assert out["written"] == 10
    assert out["consumed_angles"] == 10
    assert out["rejected"] == []
    assert len(out["version_ids"]) == 10
    assert all(s["promoted_at"] is not None for s in c.rows["draft_snapshots"])
    consumed_mine = {r["id"]: r["consumed_version_id"] for r in c.rows["angle_ledger"] if r["id"].startswith("led-mine-")}
    assert set(consumed_mine.values()) == set(out["version_ids"])


# ══════════════════════════════════════════════════════════════════════
# 2 · 中途部分失败切回逐篇路径、绝不重放已成功条目、不留孤儿 item、超时重试幂等
# ══════════════════════════════════════════════════════════════════════

def test_mint_mid_batch_failure_cleans_batch_orphans_and_falls_back_without_replaying_succeeded():
    """批量 versions.insert 因第 3 条异常失败时:
    1) 批量建的 10 个未挂接 item 全部回收(0 孤儿 item);
    2) 回退逐条执行时其余 9 条全部建成, 第 3 条自己的临时 item 也回收;
    3) 若第 0..1 条早已在 minted 中(如前一块已成功), 回退绝不重放第 0..1 条。
    """
    drafts = _make_drafts(10)
    bad_vid = "30000000-0000-4000-8000-000000000003"
    entries = [
        {
            "version_id": f"30000000-0000-4000-8000-{i:012d}",
            "title": d["title"],
            "body": d["body"],
            "keywords": [],
        }
        for i, d in enumerate(drafts)
    ]

    inserted_vids: list[str] = []

    class _PartialFailClient(FakeClient):
        def _execute(self, q):
            if q.table_name == "versions" and q.op == "insert":
                rows = q.payload if isinstance(q.payload, list) else [q.payload]
                if any(r.get("id") == bad_vid for r in rows):
                    raise RuntimeError("poisoned version row #3")
                for r in rows:
                    inserted_vids.append(r["id"])
            return super()._execute(q)

    c = _PartialFailClient(rows={})
    # 预设第 0 条已在前序完成, 验证绝不被重放
    c.rows["batches"] = [{"id": "b-0", "project_id": PROJ, "user_id": ME}]
    c.rows["items"] = [{"id": "pre-item-0", "batch_id": "b-0", "user_id": ME,
                        "status": "pending", "best_version_id": entries[0]["version_id"]}]
    c.rows["versions"] = [{"id": entries[0]["version_id"], "item_id": "pre-item-0",
                           "version_num": 1, "ai_engine": "deskcore", "title": "t0", "body": "b0"}]
    minted: dict[str, str] = {entries[0]["version_id"]: "pre-item-0"}

    with pytest.raises(RuntimeError, match="poisoned version row #3"):
        store._mint_entries(c, "b-0", ME, entries, minted)

    assert entries[0]["version_id"] not in inserted_vids, "已成功的第 0 条绝不可重放"
    expected_ok = {e["version_id"] for e in entries if e["version_id"] != bad_vid}
    assert set(minted) == expected_ok
    assert len(inserted_vids) == 8, f"第 1,2,4..9 共 8 条各只写一次: {inserted_vids}"
    # 没有任何孤儿 item: 库里的每个 item 都有对应的 version 行
    version_item_ids = {v["item_id"] for v in c.rows["versions"]}
    all_item_ids = {it["id"] for it in c.rows["items"]}
    assert all_item_ids == version_item_ids, f"存在孤儿 item: {all_item_ids - version_item_ids}"


def test_mint_timeout_retry_23505_recovers_existing_owned_version_idempotently():
    """超时后重试同一 version_id 撞上 23505 主键冲突时, 仅在同项目、同写手、同内容下回收新建重复 item 并幂等返回已有 item_id;
    跨项目、跨写手或内容不同的 23505 一律拒绝恢复并如实报错。
    """
    vid = "31000000-0000-4000-8000-000000000001"

    class _UniquePKClient(FakeClient):
        def _execute(self, q):
            if q.table_name == "versions" and q.op == "insert":
                rows = q.payload if isinstance(q.payload, list) else [q.payload]
                existing = {v["id"] for v in self.rows.get("versions", [])}
                for r in rows:
                    if r.get("id") in existing:
                        raise RuntimeError('{"code":"23505","message":"duplicate key value violates unique constraint \\"versions_pkey\\""}')
            return super()._execute(q)

    c = _UniquePKClient(rows={
        "batches": [{"id": "b-orig", "project_id": PROJ, "user_id": ME}],
        "items": [{"id": "orig-item-1", "batch_id": "b-orig", "user_id": ME, "status": "pending", "best_version_id": vid}],
        "versions": [{"id": vid, "item_id": "orig-item-1", "version_num": 1, "ai_engine": "deskcore", "title": "t", "body": "b"}],
    })
    out = store.mint_draft_identity(c, PROJ, ME, "", [{"version_id": vid, "title": "t", "body": "b", "keywords": []}])
    assert out["error"] is None
    assert out["versions"] == {vid: "orig-item-1"}
    assert [it["id"] for it in c.rows["items"]] == ["orig-item-1"], "重试建出的多余 item 已被干净回收"

    # 反向对照: 跨项目、跨写手、或不同标题/正文撞上同一 version_id 时严禁跨界认领
    cross_proj = store.mint_draft_identity(c, OTHER_PROJ, ME, "", [{"version_id": vid, "title": "t", "body": "b", "keywords": []}])
    assert cross_proj["error"] is not None and cross_proj["versions"] == {}
    cross_user = store.mint_draft_identity(c, PROJ, MATE, "", [{"version_id": vid, "title": "t", "body": "b", "keywords": []}])
    assert cross_user["error"] is not None and cross_user["versions"] == {}
    diff_body = store.mint_draft_identity(c, PROJ, ME, "", [{"version_id": vid, "title": "t", "body": "tampered", "keywords": []}])
    assert diff_body["error"] is not None and diff_body["versions"] == {}
    assert [it["id"] for it in c.rows["items"]] == ["orig-item-1"]


def test_pure_store_consume_angles_timeout_retry_is_idempotent_without_consuming_teammate_card():
    """028 未部署的纯 PostgREST 路径下, 超时重试同一 (angle_key, version_id) 亦必须幂等返回原已销行, 绝不误销队友未销牌。"""
    drafts = _make_drafts(4)
    ledger, _ = _seed_ledger_and_snapshots(drafts)
    c = FakeClient(rows={"angle_ledger": ledger})  # 未安装 028 RPC, 走 _consume_angles_pure_store
    req = [{"idx": i, "angle_key": d["angle_key"], "version_id": f"v-pure-{i}"} for i, d in enumerate(drafts)]

    first = store.consume_angles(c, PROJ, req, user_id=ME)
    assert [r["id"] for r in first] == [f"led-mine-{i}" for i in range(4)]

    # 模拟超时重放同一批请求: 必须返回本人已销行, 队友的 led-mate-* 仍全部未销!
    retry = store.consume_angles(c, PROJ, req, user_id=ME)
    assert retry == first
    assert all(r["consumed_version_id"] is None for r in c.rows["angle_ledger"] if r["id"].startswith("led-mate-"))


def test_consume_angles_partial_rpc_failure_never_replays_already_consumed_items():
    """批量销账 RPC 完成了前 4 条回执但漏回/中断后 6 条时, 仅对后 6 条回退, 前 4 条绝不重放(不误销同 key 的队友牌)。"""
    drafts = _make_drafts(10)
    ledger, _ = _seed_ledger_and_snapshots(drafts)
    c = FakeClient(rows={"angle_ledger": ledger})

    def _partial_consume_rpc(args: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for entry in (args.get("_items") or [])[:4]:
            idx = int(entry["idx"])
            akey = entry["angle_key"]
            vid = entry["version_id"]
            target = next(r for r in c.rows["angle_ledger"] if r["angle_key"] == akey and r["drawn_by"] == ME)
            target["consumed_version_id"] = vid
            target["consumed_at"] = store.iso_now()
            out.append({
                "idx": idx, "consumed": True, "ledger_id": target["id"],
                "layer": store._draw_layer(target["dims"]), "drawn_by": ME, "reused_same_version": False,
            })
        return out

    c.rpc_impl["deskcore_consume_angles"] = _partial_consume_rpc
    req = [{"idx": i, "angle_key": d["angle_key"], "version_id": f"v-{i}"} for i, d in enumerate(drafts)]
    got = store.consume_angles(c, PROJ, req, user_id=ME)

    assert len(got) == 10 and all(r["consumed"] for r in got)
    assert [r["id"] for r in got] == [f"led-mine-{i}" for i in range(10)]
    # 关键验证: 若前 4 条被重放, 因 led-mine-0..3 已销, 重放会把队友的 led-mate-0..3 也误销掉!
    mate_rows = [r for r in c.rows["angle_ledger"] if r["id"].startswith("led-mate-")]
    assert all(r["consumed_version_id"] is None for r in mate_rows), "前 4 条被重放并误销了队友的未销牌!"


def test_supersede_snapshots_partial_rpc_failure_never_replays_succeeded_fingerprints():
    drafts = _make_drafts(6)
    _, snaps = _seed_ledger_and_snapshots(drafts)
    c = FakeClient(rows={"draft_snapshots": snaps})
    by_fp = {core._draft_text_fp(d["title"], d["body"]): f"40000000-0000-4000-8000-{i:012d}" for i, d in enumerate(drafts)}
    fps_list = list(by_fp.keys())

    def _partial_sup_rpc(args: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for p in (args.get("_pairs") or [])[:3]:
            tfp, vid = p["text_fp"], p["version_id"]
            for s in c.rows["draft_snapshots"]:
                if s["text_fp"] == tfp and s["promoted_at"] is None:
                    s["version_id"] = vid
                    s["promoted_at"] = "2026-12-14T00:00:00+00:00"
            out.append({"text_fp": tfp, "updated_count": 1})
        return out

    c.rpc_impl["deskcore_supersede_snapshots"] = _partial_sup_rpc
    receipts: dict[str, int] = {}
    total = store.supersede_snapshots(c, PROJ, by_fp, receipts=receipts)

    assert total == 6 and len(receipts) == 6
    table_updated_fps = [
        f[2]
        for call in c.calls if call["table"] == "draft_snapshots" and call["op"] == "update"
        for f in call["filters"] if f[0] == "eq" and f[1] == "text_fp"
    ]
    assert table_updated_fps == fps_list[3:], f"已由 RPC 完成的前 3 条被重放了: {table_updated_fps}"


# ══════════════════════════════════════════════════════════════════════
# 3 · 禁止捷径守卫: 锁内最终语义查重不可被底稿快照跳过 + 并发小 UUID v4 必拦
# ══════════════════════════════════════════════════════════════════════

def test_snapshot_pass_never_skips_final_semantic_dedup_on_same_title_different_body(monkeypatch):
    """写手甲先 check_drafts 记下 pass 底稿快照; 写手乙随后先提交了同标题异正文的稿子。
    写手甲接着调 commit_drafts 时, 绝不可因存在 pass 底稿快照而跳过最终语义查重, 必须按标题语义撞车拦截!
    """
    core._reset_title_embedding_cache()
    monkeypatch.setattr(dedup, "embeddings_available", lambda: True)
    monkeypatch.setattr(
        dedup,
        "embed_texts",
        lambda ts: [[1.0, 0.0, 0.0, 0.0] if "同标题爆款角度" in t else [0.0, 1.0, 0.0, 0.0] for t in ts],
    )

    c = FakeClient(rows={
        "projects": [{"id": PROJ, "name": "项目", "brand": "B", "owner_id": TEAM_A,
                      "calibration_notes": "", "tactics": "[]", "default_params": "{}"}],
    })
    _install_028_rpcs(c)
    _install_commit_fp_rpc(c)

    draft_a = {"title": "同标题爆款角度", "body": _distinct_body(101)}
    draft_b = {"title": "同标题爆款角度", "body": _distinct_body(202)}

    chk = core.check_drafts(c, PROJ, [draft_a], user_id=ME, team_id=TEAM_A, record_snapshot=True)
    assert chk["summary"]["pass"] == 1
    assert len(c.rows["draft_snapshots"]) == 1 and c.rows["draft_snapshots"][0]["status"] == "pass"

    # 并发写手乙抢先将同标题异正文入库(且分配到比之前更小的 UUID v4!)
    c.rows.setdefault("draft_fingerprints", []).append({
        "id": "ffffffff-ffff-4fff-8fff-ffffffffffff",
        "project_id": PROJ,
        "user_id": MATE,
        "version_id": "v-older",
        "title": "无关早期大UUID稿",
        "opening": "",
        "opening_hash": "oh_unrelated",
        "ngram_hashes": [],
        "title_embedding": "[0.0, 1.0, 0.0, 0.0]",
        "embedding_model": dedup.EMBEDDING_MODEL,
        "created_at": "2026-12-10T00:00:00+00:00",
    })
    out_b = core.commit_drafts(c, PROJ, [draft_b], user_id=MATE, team_id=TEAM_A)
    assert out_b["written"] == 1
    # 强制把乙刚入库行的 UUID 改成极小 v4 UUID, 令 max(id) 仍停留在无关旧稿
    c.rows["draft_fingerprints"][-1]["id"] = "00000000-0000-4000-8000-000000000001"
    assert max(r["id"] for r in c.rows["draft_fingerprints"]) == "ffffffff-ffff-4fff-8fff-ffffffffffff"

    # 写手甲此刻 commit_drafts(标题向量命中同域缓存, 但最终 _gate 比较仍完整执行!)
    out_a = core.commit_drafts(c, PROJ, [draft_a], user_id=ME, team_id=TEAM_A)
    assert out_a["written"] == 0
    assert len(out_a["rejected"]) == 1
    assert out_a["rejected"][0]["gate"] == "pre_commit"
    assert "title" in (out_a["rejected"][0].get("decided_by") or [])


# ══════════════════════════════════════════════════════════════════════
# 4 · 同授权 / 同规范化输入 / 同模型版本标题向量短时复用与严格隔离
# ══════════════════════════════════════════════════════════════════════

def test_scoped_title_embedding_reuses_within_same_auth_and_isolates_across_boundaries(monkeypatch):
    core._reset_title_embedding_cache()
    calls: list[list[str]] = []

    def _spy_embed(texts: list[str]) -> list[list[float] | None]:
        calls.append(list(texts))
        return [[float(len(t)), 1.0, 0.5, 0.25] if (t or "").strip() else None for t in texts]

    monkeypatch.setattr(dedup, "embeddings_available", lambda: True)
    monkeypatch.setattr(dedup, "embed_texts", _spy_embed)

    titles_10 = [f"  测试标题_{i:02d}  " for i in range(10)]
    norm_10 = [t.strip() for t in titles_10]

    # 1. 首次冷算: 1 次 API 调用(10 个规范化标题)
    v1 = core._embed_titles_scoped(titles_10, project_id=PROJ, user_id=ME, team_id=TEAM_A)
    assert v1 is not None and len(v1) == 10 and len(calls) == 1 and calls[-1] == norm_10

    # 原地篡改返回列表不得污染缓存
    v1[0][0] = -999.0

    # 2. 同项目 + 同团队 + 同写手 + 同模型(含首尾空白差异但规范化相同): 0 次 API 调用!
    v2 = core._embed_titles_scoped(norm_10, project_id=PROJ, user_id=ME, team_id=TEAM_A)
    assert len(calls) == 1, "同授权同规范化输入未命中缓存"
    assert v2 is not None and v2[0][0] == float(len(norm_10[0])), "调用方修改返回列表污染了缓存"

    # 3. 10 篇里只改了 2 篇标题: 只向 embed_texts 发送新改的那 2 篇!
    edited = list(norm_10)
    edited[2] = "改后新标题_A"
    edited[7] = "改后新标题_B"
    v3 = core._embed_titles_scoped(edited, project_id=PROJ, user_id=ME, team_id=TEAM_A)
    assert v3 is not None and len(v3) == 10
    assert len(calls) == 2 and calls[-1] == ["改后新标题_A", "改后新标题_B"]

    # 4. 换写手 user_id → 绝不共享缓存!
    core._embed_titles_scoped(norm_10[:2], project_id=PROJ, user_id=MATE, team_id=TEAM_A)
    assert len(calls) == 3

    # 5. 换团队 team_id → 绝不共享缓存!
    core._embed_titles_scoped(norm_10[:2], project_id=PROJ, user_id=ME, team_id=TEAM_B)
    assert len(calls) == 4

    # 6. 换项目 project_id → 绝不共享缓存!
    core._embed_titles_scoped(norm_10[:2], project_id=OTHER_PROJ, user_id=ME, team_id=TEAM_A)
    assert len(calls) == 5

    # 7. 换模型版本 EMBEDDING_MODEL → 绝不共享缓存!
    monkeypatch.setattr(dedup, "EMBEDDING_MODEL", "gemini-embedding-002-preview")
    core._embed_titles_scoped(norm_10[:2], project_id=PROJ, user_id=ME, team_id=TEAM_A)
    assert len(calls) == 6

    # 8. 缺少 user_id 或 project_id → 绝不读写缓存!
    core._embed_titles_scoped(norm_10[:2], project_id=PROJ, user_id=None, team_id=TEAM_A)
    core._embed_titles_scoped(norm_10[:2], project_id=PROJ, user_id=None, team_id=TEAM_A)
    assert len(calls) == 8


def test_scoped_title_embedding_never_caches_api_failures_and_respects_ttl(monkeypatch):
    core._reset_title_embedding_cache()
    should_fail = [True]
    api_hits = [0]

    def _flaky_embed(texts: list[str]) -> list[list[float]] | None:
        api_hits[0] += 1
        if should_fail[0]:
            return None
        return [[0.5, 0.5] for _ in texts]

    monkeypatch.setattr(dedup, "embeddings_available", lambda: True)
    monkeypatch.setattr(dedup, "embed_texts", _flaky_embed)

    # 失败返回 None: 不得写入缓存
    assert core._embed_titles_scoped(["标题甲"], project_id=PROJ, user_id=ME, team_id=TEAM_A) is None
    assert api_hits[0] == 1

    # 恢复正常后重调: 真实打 API 并缓存
    should_fail[0] = False
    got = core._embed_titles_scoped(["标题甲"], project_id=PROJ, user_id=ME, team_id=TEAM_A)
    assert got == [[0.5, 0.5]] and api_hits[0] == 2
    assert core._embed_titles_scoped(["标题甲"], project_id=PROJ, user_id=ME, team_id=TEAM_A) == [[0.5, 0.5]]
    assert api_hits[0] == 2

    # TTL 到期后重新计算
    fake_now = [core.time.monotonic() + core.TITLE_EMBED_CACHE_TTL_SEC + 1.0]
    monkeypatch.setattr(core.time, "monotonic", lambda: fake_now[0])
    assert core._embed_titles_scoped(["标题甲"], project_id=PROJ, user_id=ME, team_id=TEAM_A) == [[0.5, 0.5]]
    assert api_hits[0] == 3
