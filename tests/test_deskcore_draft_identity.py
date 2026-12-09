"""写作台的定稿必须在库里**有身份**（batch / item / version）。

在此之前 ``commit_drafts`` 只写 ``draft_fingerprints``、``version_id`` 留空。
``deskcore/core.py`` 里那段注释自己写着「WorkBuddy 写的稿子 version_id 为空、
根本不在 autowriter.versions 里」。三层后果, 一层比一层远:

  · 回填(走 items × versions)永远扫不到它们;
  · 角度台账的 ``consumed_version_id`` 只能塞一个 hash 出来的假 UUID;
  · **导出的 lineage 没有 version_id 可写** —— 而 Truth Vault 的
    ``v_model_comparison`` 正是 JOIN 在 ``autowriter.versions.id`` 上。于是
    「写作台写出去的稿子爆没爆」这件事在数据上根本问不出来, 那个 view 长期
    查出来是空集, 还不报错。

本文件盯四件事:

  1. 入了库的建身份, **被判撞车的不建**（否则审核页会多出没交付的孤儿）;
  2. 建出来的 item 是 ``pending`` 且**不带任何决策戳**（见下面那条用例, 这是
     整个文件里最要紧的一条）;
  3. 指纹行里的 version_id 和真的建出来的那一行**是同一个**;
  4. 身份建失败时**不谎报** —— 返回值里不许出现建不成的 id。
"""

from __future__ import annotations

import pytest

from deskcore import core, store
from tests.fakes import FakeClient

ME = "11111111-1111-1111-1111-111111111111"
PROJ = "aaaaaaaa-0000-0000-0000-000000000001"


def _client(**extra) -> FakeClient:
    rows = {"projects": [
        {"id": PROJ, "name": "项目", "brand": "A", "owner_id": ME,
         "calibration_notes": "", "tactics": "[]", "custom_roles": []},
    ]}
    rows.update(extra)
    return FakeClient(rows=rows)


def _commit(client, drafts, *, rpc=None):
    """跑一次 commit_drafts。默认让 RPC 全部判 inserted。"""
    if rpc is not None:
        client.rpc_impl["deskcore_commit_fingerprints"] = rpc
    else:
        client.rpc_impl["deskcore_commit_fingerprints"] = lambda args: [
            {"idx": i, "status": core.COMMIT_STATUS_INSERTED,
             "collided_with": None, "detail": None}
            for i in range(len(args.get("_rows") or []))
        ]
    return core.commit_drafts(client, PROJ, drafts, user_id=ME)


@pytest.fixture(autouse=True)
def _no_embeddings(monkeypatch):
    """向量不是这个文件关心的东西, 关掉免得测试去打真 API。"""
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)


DRAFT = {"title": "标题一", "body": "正文一二三四五六七八", "keywords": ["a"]}


# ══════════════════════════════════════════════════════════════════════
# 1 · 入了库的建身份
# ══════════════════════════════════════════════════════════════════════

def test_committed_draft_gets_a_batch_item_and_version():
    c = _client()
    out = _commit(c, [DRAFT])

    assert out["batch_id"], "没建 batch"
    assert len(out["version_ids"]) == 1

    vid = out["version_ids"][0]
    versions = c.rows["versions"]
    assert len(versions) == 1 and versions[0]["id"] == vid
    assert versions[0]["title"] == "标题一"
    assert versions[0]["body"] == DRAFT["body"]

    items = c.rows["items"]
    assert len(items) == 1
    assert items[0]["batch_id"] == out["batch_id"]
    # best 指针要指向唯一那一版 —— 导出和"挑代表版本"都按它取
    assert items[0]["best_version_id"] == vid


def _rpc_rows(c) -> list[dict]:
    """交给 deskcore_commit_fingerprints 的那批指纹行。

    ⚠️ 原子路径下指纹是**在 RPC 里面**写的, 假件的 rows 里不会出现
    ``draft_fingerprints`` 表。所以判据取的是"我们递进去的东西" —— 那本来就是
    契约点所在。
    """
    name, args = c.rpc_calls[-1]
    assert name == "deskcore_commit_fingerprints", name
    return args["_rows"]


def test_the_fingerprint_and_the_version_share_one_id():
    """指纹行里写的 version_id 必须就是真建出来的那一行。

    对不上的话没有任何报错: 查重照常工作(它不看 version_id), 只是回填的幂等
    判据(``existing_fingerprint_version_ids``)和导出的 lineage 一起指向空气。
    """
    c = _client()
    out = _commit(c, [DRAFT])
    rows = _rpc_rows(c)
    assert len(rows) == 1
    assert rows[0]["version_id"] == out["version_ids"][0]
    assert c.rows["versions"][0]["id"] == rows[0]["version_id"]


def test_rejected_drafts_get_no_identity():
    """被判撞车的**不建身份** —— 它没有交付。

    建了的话, 审核页会多出一条谁也没写过的待审稿, 而且它会进回填、进正例池的
    候选。这正是"先建 versions 再写指纹"那个顺序会留下的孤儿。
    """
    c = _client()
    out = _commit(c, [DRAFT, {"title": "标题二", "body": "另一篇正文"}],
                  rpc=lambda args: [
                      {"idx": 0, "status": core.COMMIT_STATUS_INSERTED,
                       "collided_with": None, "detail": None},
                      {"idx": 1, "status": "rejected",
                       "collided_with": "库里的老稿", "detail": "四字串重合过高"},
                  ])
    assert len(out["rejected"]) == 1
    assert len(out["version_ids"]) == 1
    assert len(c.rows["items"]) == 1
    assert len(c.rows["versions"]) == 1


def _seed_version(c, vid: str, project_id: str = PROJ, *, user_id: str = ME) -> None:
    """库里本来就有的一版(UI 生成的稿): batches → items → versions, 嵌好 items_for_versions 要的那层(假库没有真 join)。"""
    bid, iid = f"batch-{vid[:8]}-{project_id[-4:]}", f"item-{vid[:8]}-{project_id[-4:]}"
    c.rows.setdefault("batches", []).append({"id": bid, "project_id": project_id, "user_id": user_id})
    c.rows.setdefault("items", []).append({"id": iid, "batch_id": bid, "user_id": user_id,
                                           "status": "pending", "decision_source": None})
    c.rows.setdefault("versions", []).append({
        "id": vid, "item_id": iid, "version_num": 1, "title": "UI 生成的那版", "body": "",
        "items": {"id": iid, "user_id": user_id, "status": "pending", "decision_source": None, "batch_id": bid,
                  "batches": {"project_id": project_id}}})


def test_caller_supplied_version_id_is_not_re_minted():
    """稿子是 UI 生成的(库里本来就有那一版)时, 不重新造 id、也不再建一遍身份。"""
    existing = "99999999-9999-9999-9999-999999999999"
    c = _client()
    _seed_version(c, existing)
    out = _commit(c, [{**DRAFT, "version_id": existing}])
    assert out["version_ids"] == []
    assert [v["id"] for v in c.rows["versions"]] == [existing], "没再建一遍身份: 只有本来就有的那一版"
    assert _rpc_rows(c)[0]["version_id"] == existing


# ══════════════════════════════════════════════════════════════════════
# 2 · 状态: 不许伪造一次人工审稿
# ══════════════════════════════════════════════════════════════════════

def test_minted_item_is_pending_with_no_decision_stamp():
    """⚠️ 这条是整个文件里最要紧的。

    truth-vault 的 ``sync_autowriter_decisions_to_prepublish.py`` 按
    ``status in ('approved', 'needs_revision')`` 捞行, 把捞到的**全部**写进
    ``prepublish_evaluations`` 且 ``evaluator_type='human'`` —— 它**不读**
    我们刚加的 ``decision_source``（跨库审计 COR-004 的三列, TV 侧还没接）。

    所以这里只要写 'approved', 每条写作台定稿都会立刻变成一条「人工评价」去
    校准 TV 的评估模型; 而写作台根本没有「打回」这个动作, 灌进去的会是清一色
    正例。COR-004 治的就是"机器判定被当人工反馈", 那样等于换个门重犯一次。

    pending + 决策三列全空 = 「这条稿子存在, 但没有任何审核决策」—— 是实话,
    而且 TV 的 ``.in_(...)`` 过滤天然把它排除在外。
    """
    c = _client()
    _commit(c, [DRAFT])
    item = c.rows["items"][0]
    assert item["status"] == "pending"
    for col in ("decision_source", "reviewer_id", "decided_at"):
        assert not item.get(col), f"写作台定稿不该带 {col}"


def test_the_status_constant_is_not_one_tv_syncs():
    """把上面那条的判据提到常量上: 改动 DESKCORE_ITEM_STATUS 就会红。

    这两个值是 TV 那边 ``_STATUS_TO_DECISION`` 的键 —— 手抄过来, 不从本仓读,
    否则就是自己和自己比。
    """
    assert store.DESKCORE_ITEM_STATUS not in ("approved", "needs_revision")


# ══════════════════════════════════════════════════════════════════════
# 3 · 角度台账用真 id
# ══════════════════════════════════════════════════════════════════════

def test_angle_ledger_consumes_with_the_real_version_id():
    """台账的 consumed_version_id 以前只能塞一个 hash 出来的假 UUID。"""
    c = _client(angle_ledger=[
        {"id": "led-1", "project_id": PROJ, "angle_key": "K1",
         "consumed_version_id": None, "consumed_at": None},
    ])
    out = _commit(c, [{**DRAFT, "angle_key": "K1"}])
    assert out["consumed_angles"] == 1
    assert c.rows["angle_ledger"][0]["consumed_version_id"] == out["version_ids"][0]


# ══════════════════════════════════════════════════════════════════════
# 4 · 建不成的时候不谎报
# ══════════════════════════════════════════════════════════════════════

def test_identity_failure_is_reported_and_no_ids_are_claimed(monkeypatch):
    """身份没建成时: 指纹照样算数, 但**不许**把没建成的 id 报出去。

    报出去的话调用方会拿它去导出, 而 TV 那边 JOIN 不到任何东西 —— 比不报更坏:
    表面上 lineage 齐全, 实际归因永远落空, 且没有任何地方会报错。
    """
    monkeypatch.setattr(
        store, "mint_draft_identity",
        lambda *a, **kw: {"batch_id": None, "versions": {},
                          "error": "RuntimeError: versions 表写不进去"})
    c = _client()
    out = _commit(c, [DRAFT])

    assert out["written"] == 1, "指纹是入了库的, 不该因为身份没建成就报失败"
    assert out["version_ids"] == []
    assert "identity_warning" in out
    assert "version_id" in out["identity_warning"]


def test_partial_mint_reports_the_ones_that_made_it(monkeypatch):
    """半途失败时, **已经建成的那几条要报出来**。

    5 条里前 2 条的 items/versions 已经在库里了。把整次 mint 当作没发生、连
    batch_id 一起丢掉的话, 那两条谁也找不回来 —— 它们的指纹指向真实存在的
    version, 却没有任何人知道该去导出它们。行在库里而调用方以为没有, 比
    "报了个建不成的 id"更难查。

    同时: 报出去的条数必须是**实际建成的**, 不是"这次打算建几条"。
    """
    good = "aaaa1111-0000-0000-0000-00000000aaaa"
    monkeypatch.setattr(
        store, "mint_draft_identity",
        lambda sb, pid, uid, tactic, entries, **kw: {
            "batch_id": "batch-9",
            # 只有第一条建成了
            "versions": {entries[0]["version_id"]: "item-1"},
            "error": "RuntimeError: 第二条炸了"})

    c = _client()
    out = _commit(c, [DRAFT, {"title": "标题二", "body": "另一篇正文"}])

    assert out["batch_id"] == "batch-9", "batch_id 丢了就等于那几条找不回来"
    assert len(out["version_ids"]) == 1
    w = out["identity_warning"]
    assert "只有 1 条建成" in w, w
    assert "batch-9" in w, "要告诉调用方已建成的是哪一批"
    assert "export_drafts" not in w, "D-120 撤了导出工具, 不许再指过去"


def test_angles_of_unminted_drafts_are_not_consumed(monkeypatch):
    """身份没建成的那条, 它的角度**不销账**(TV 审计 2026-10-08 B-20)。

    销了的话 consumed_version_id 指向一个不存在的 versions 行 —— 和当年的假 UUID
    一模一样: 台账说"这个角度产出了一篇", 而那一篇谁也找不到。留着不销, 坐标下一批
    还能被抽到; 这次指纹已入库, 同题重写会被闸挡下来并说清楚 —— 看得见。
    """
    monkeypatch.setattr(
        store, "mint_draft_identity",
        lambda sb, pid, uid, tactic, entries, **kw: {
            "batch_id": "batch-9",
            "versions": {entries[0]["version_id"]: "item-1"},     # 只有第一条建成
            "error": "RuntimeError: 第二条炸了"})
    c = _client(angle_ledger=[
        {"id": "led-1", "project_id": PROJ, "angle_key": "K1", "consumed_version_id": None, "consumed_at": None},
        {"id": "led-2", "project_id": PROJ, "angle_key": "K2", "consumed_version_id": None, "consumed_at": None},
    ])
    out = _commit(c, [{**DRAFT, "angle_key": "K1"},
                      {"title": "标题二", "body": "另一篇正文", "angle_key": "K2"}])
    led = {r["angle_key"]: r for r in c.rows["angle_ledger"]}
    assert led["K1"]["consumed_version_id"] == out["version_ids"][0], "建成的那条照常销账"
    assert led["K2"]["consumed_version_id"] is None, (
        f"身份没建成却销了账: {led['K2']['consumed_version_id']} 指不到任何 versions 行")
    assert out["consumed_angles"] == 1
    assert "angle_ledger_warning" not in out, "没销是故意的, 不该当成'台账里没这一行'报"
    assert "没销账" in out["identity_warning"], out["identity_warning"]


def test_caller_supplied_version_id_still_consumes_when_nothing_was_minted():
    """UI 生成的稿子(自带 version_id)不走 mint, minted['versions'] 是空的 —— 它的角度照常销。"""
    existing = "99999999-9999-9999-9999-999999999999"
    c = _client(angle_ledger=[
        {"id": "led-1", "project_id": PROJ, "angle_key": "K1", "consumed_version_id": None, "consumed_at": None},
    ])
    _seed_version(c, existing)
    out = _commit(c, [{**DRAFT, "version_id": existing, "angle_key": "K1"}])
    assert out["consumed_angles"] == 1
    assert c.rows["angle_ledger"][0]["consumed_version_id"] == existing


# ── 自带的 version_id 先按本项目核(外部审计 11-02 F05, 2026-11-02) ───────────────────────────────────
# 以前照单全收: 一个编出来的 UUID → written=1、销了 1 张牌、0 行 versions, 指纹和台账都挂在不存在的版本名下, identity_warning
# 也没有(审计复现 probes/test_probe_f05.py)。现在核不上的进 rejected(gate=version_lookup): 不写指纹、不销牌、不算 written。

OTHER_PROJ = "bbbbbbbb-0000-0000-0000-000000000002"
GHOST = "12345678-1234-1234-1234-123456789abc"


def _ledger_client():
    c = _client(angle_ledger=[
        {"id": "l1", "project_id": PROJ, "angle_key": "K1", "consumed_version_id": None, "consumed_at": None}])
    c.rpc_impl["deskcore_commit_fingerprints"] = lambda args: pytest.fail("核不上的 id 进了写指纹的 RPC")
    return c


@pytest.mark.parametrize("key, vid", [
    ("version_id", GHOST),                                   # 库里没有(审计复现那条)
    ("version_id", "99999999-9999-9999-9999-999999999999"),  # 别的项目的
    ("version_id", "not-a-uuid"),                            # 不是 UUID: 不送进查询
    ("_source_autowriter_version_id", GHOST),                # 补录表那一列的写法, 同样核
])
def test_an_unknown_or_foreign_version_id_is_rejected_and_nothing_is_written(key, vid):
    c = _ledger_client()
    _seed_version(c, "99999999-9999-9999-9999-999999999999", project_id=OTHER_PROJ)
    out = core.commit_drafts(c, PROJ, [{**DRAFT, key: vid, "angle_key": "K1"}], user_id=ME)
    assert (out["written"], out["consumed_angles"], out["version_ids"]) == (0, 0, [])
    assert [(r["index"], r["gate"]) for r in out["rejected"]] == [(0, "version_lookup")]
    assert key in out["rejected"][0]["reason"] and "replaces_version_id" in out["rejected"][0]["reason"]
    assert "version_id" in out["note"] and "不用重写" in out["note"]
    assert c.rows["angle_ledger"][0]["consumed_version_id"] is None, "牌销给了一个不存在 / 别人的版本"
    assert not c.rows.get("draft_fingerprints") and "identity_warning" not in out
    assert not [b for b in c.rows.get("batches", []) if b.get("project_id") == PROJ], "没东西入库, 不该建 batch"
    assert c.rows["batch_metrics"][0]["meta"]["rejected_by"] == {"version_lookup": 1}


def test_only_the_draft_with_the_bad_id_is_rejected():
    """一批里只有一篇带错 id: 那篇拒, 其余照常存、照常销牌; 指纹 / 台账里只有真建出来的那一版。"""
    c = _client(angle_ledger=[
        {"id": "l1", "project_id": PROJ, "angle_key": "K1", "consumed_version_id": None, "consumed_at": None},
        {"id": "l2", "project_id": PROJ, "angle_key": "K2", "consumed_version_id": None, "consumed_at": None}])
    out = _commit(c, [{**DRAFT, "version_id": GHOST, "angle_key": "K1"},
                      {"title": "标题二", "body": "另一篇正文, 和第一篇不一样的内容", "angle_key": "K2"}])
    assert out["written"] == 1 and out["consumed_angles"] == 1 and len(out["version_ids"]) == 1
    assert [(r["index"], r["gate"]) for r in out["rejected"]] == [(0, "version_lookup")]
    assert [r["version_id"] for r in _rpc_rows(c)] == out["version_ids"]
    led = {r["angle_key"]: r["consumed_version_id"] for r in c.rows["angle_ledger"]}
    assert led == {"K1": None, "K2": out["version_ids"][0]}


def test_a_draft_with_a_bad_id_does_not_block_its_twin_in_the_same_batch():
    """复审: 带错 id 的那篇也不进本批内的互查 —— 它反正不存, 进了的话和它一模一样的另一篇(模型把同一篇带 id、不带 id 各传
    了一次)会被判成撞上它, 两篇都没存(同 codex on aw#126 的空正文那条)。"""
    body = "秋招等回音的第三周, 我把投出去的四十份简历挨个复盘了一遍, 发现问题都出在项目经历那一段写得太空"
    c = _client()
    out = _commit(c, [{"title": "秋招等回音", "body": body, "version_id": GHOST}, {"title": "秋招等回音", "body": body}])
    assert out["written"] == 1 and len(out["version_ids"]) == 1
    assert [(r["index"], r["gate"]) for r in out["rejected"]] == [(0, "version_lookup")]
    assert c.rows["batch_metrics"][0]["meta"]["rejected_by"] == {"version_lookup": 1}


def test_a_bad_id_with_an_empty_body_is_reported_once():
    """一篇只报一个原因: id 带错又正文空的, 记 version_lookup 一次, 不再另记一条 empty_body(rejected_by 不重复数)。"""
    c = _client()
    out = _commit(c, [{"title": "秋招等回音", "body": "", "version_id": GHOST}])
    assert [(r["index"], r["gate"]) for r in out["rejected"]] == [(0, "version_lookup")]
    assert c.rows["batch_metrics"][0]["meta"]["rejected_by"] == {"version_lookup": 1}
    assert out["written"] == 0 and not c.rows.get("draft_fingerprints")


def test_a_known_source_autowriter_version_id_changes_nothing():
    """_source_autowriter_version_id 核得上(本项目的)就照旧: 存档只认 version_id, 这篇当新稿存、分配新 id。"""
    existing = "99999999-9999-9999-9999-999999999999"
    c = _client()
    _seed_version(c, existing)
    out = _commit(c, [{**DRAFT, "_source_autowriter_version_id": existing}])
    assert out["written"] == 1 and out["rejected"] == [] and len(out["version_ids"]) == 1
    assert out["version_ids"][0] != existing and _rpc_rows(c)[0]["version_id"] == out["version_ids"][0]


def test_a_failed_version_lookup_raises_before_anything_is_written(monkeypatch):
    """核不了就不能当作核过: 查库失败上抛(拿锁之前, 什么都还没写), 调用方重试。"""
    c = _ledger_client()

    def boom(*a, **k):
        raise RuntimeError("versions 查询 57014 canceling statement due to statement timeout")
    monkeypatch.setattr(store, "items_for_versions", boom)
    with pytest.raises(RuntimeError, match="57014"):
        core.commit_drafts(c, PROJ, [{**DRAFT, "version_id": GHOST, "angle_key": "K1"}], user_id=ME)
    assert not c.rows.get("draft_fingerprints") and c.rows["angle_ledger"][0]["consumed_version_id"] is None
    assert not c.rows.get("batches") and not c.rows.get("batch_metrics")


def test_a_failed_version_insert_leaves_no_orphan_item():
    """item 建完、version 没建成时, 那个 item 要被**收掉**。

    留着的话它会出现在审核页上: 一条没有任何版本的空待审稿, 谁也不知道它是什么,
    而且它会进回填、进正例池的候选。(codex review P1 的残留部分 —— 上一轮我只
    修了"已建成的那部分要报出来", 没管这半条建了一半的。)

    batch 本身**故意**留着: 它是已经建成的那几条的归属, 上一层要靠 batch_id 把
    它们交回给调用方。
    """
    class _VersionsExplode(FakeClient):
        def _execute(self, q):
            if q.table_name == "versions" and q.op == "insert":
                raise RuntimeError("versions 写不进去")
            return super()._execute(q)

    c = _VersionsExplode(rows=_client().rows)
    c.rpc_impl["deskcore_commit_fingerprints"] = lambda args: [
        {"idx": 0, "status": core.COMMIT_STATUS_INSERTED,
         "collided_with": None, "detail": None}]

    out = core.commit_drafts(c, PROJ, [DRAFT], user_id=ME)

    assert out["written"] == 1, "指纹入了库, 不该报失败"
    assert out["version_ids"] == []
    assert "identity_warning" in out
    assert not c.rows.get("items"), (
        f"留下了没有版本的孤儿 item: {c.rows.get('items')} —— "
        "它会出现在审核页上, 而谁也说不清它是什么")


def test_identity_failure_does_not_raise():
    """整个调用不许因此抛错。

    抛了的话调用方会重试, 而重试会被自己刚写进去的指纹判成撞车 —— 一次故障
    变成一次"你的稿子重复了", 现场完全对不上。
    """
    c = _client()
    c.rows["versions"] = []

    class _Explode(FakeClient):
        def table(self, name):
            if name == "versions":
                raise RuntimeError("boom")
            return super().table(name)

    ec = _Explode(rows=c.rows)
    ec.rpc_impl["deskcore_commit_fingerprints"] = lambda args: [
        {"idx": 0, "status": core.COMMIT_STATUS_INSERTED,
         "collided_with": None, "detail": None}]
    out = core.commit_drafts(ec, PROJ, [DRAFT], user_id=ME)
    assert out["written"] == 1
    assert "identity_warning" in out


# ══════════════════════════════════════════════════════════════════════
# 5 · 改稿替换旧版(2026-09-18, 交付即入库的配套)
# ══════════════════════════════════════════════════════════════════════
#
# 交付即入库之后, 用户让改某一条时, 新稿会撞上它自己旧版的指纹。带
# replaces_version_id 的稿子: 先摘旧指纹, 走同一套闸, 入了库就在旧 item 上加
# 一版; 没入库就把指纹放回。

from deskcore import fingerprint as _fp

BODY_X = ("今天下班路上想到一件事, 留学生秋招最费时间的其实不是投简历, "
          "而是等一个根本不会来的回音, 等到后来连刷新邮箱都成了一种自我安慰。") * 3
BODY_X2 = ("今天下班路上想到一件事, 留学生秋招最费时间的其实不是投简历, "
           "而是等一个根本不会来的回音, 等到后来连刷新邮箱都成了一种自我安慰。"
           "改了结尾: 后来我把邮箱关了三天, 反而收到了两个面试。") * 2
BODY_Y = ("绩点二点八的澳八大回国找工作, 我一开始也以为没人要, 后来发现问题"
          "出在简历的第一行, 那行字把面试官最想看的东西藏到了最后。") * 3


def _rpc_that_writes(c):
    """RPC 判 inserted 并把指纹行真的写进假库 —— 这里要看的正是"旧指纹没了、新的在"。"""
    def _impl(args):
        out = []
        for i, r in enumerate(args.get("_rows") or []):
            c.rows.setdefault("draft_fingerprints", []).append({
                "id": f"fp-{r['version_id']}", "project_id": PROJ, "user_id": ME,
                "version_id": r["version_id"], "title": r["title"],
                "opening": r["opening"], "opening_hash": r["opening_hash"],
                "ngram_hashes": r["ngram_hashes"], "title_embedding": None,
                "embedding_model": None, "angle_key": r.get("angle_key"),
                "created_at": "2026-09-18T00:00:00+00:00"})
            out.append({"idx": i, "status": core.COMMIT_STATUS_INSERTED,
                        "collided_with": None, "detail": None})
        return out
    return _impl


def _fps(c):
    return {r["version_id"]: r for r in c.rows.get("draft_fingerprints", [])}


def _embed(c):
    """假库没有真 join: items_for_versions 走 ``items!inner(…, batches!inner(project_id))``,
    行里得手动嵌上(同 test_deskcore_review)。每次替换前调一次, 嵌的是当前状态。"""
    items = {i["id"]: i for i in c.rows.get("items", [])}
    batches = {b["id"]: b for b in c.rows.get("batches", [])}
    for v in c.rows.get("versions", []):
        it = items.get(v.get("item_id"))
        if it:
            v["items"] = {"id": it["id"], "user_id": it.get("user_id"), "status": it.get("status"),
                          "decision_source": it.get("decision_source"),
                          "batch_id": it.get("batch_id"),
                          "batches": {"project_id": (batches.get(it.get("batch_id")) or {}).get("project_id", PROJ)}}
    return c


def test_replacing_a_version_adds_a_new_version_to_the_same_item_and_swaps_the_fingerprint():
    c = _client()
    first = _commit(c, [{"title": "秋招等回音", "body": BODY_X, "angle_key": "k1"}],
                    rpc=_rpc_that_writes(c))
    v1 = first["version_ids"][0]
    item = c.rows["items"][0]
    assert item["best_version_id"] == v1 and len(c.rows["versions"]) == 1

    # 不带 replaces: 改了结尾的稿子撞上自己的旧版, 闸前就被拒 —— 这正是要治的病
    dup = _commit(c, [{"title": "秋招等回音", "body": BODY_X2, "angle_key": "k1"}],
                  rpc=_rpc_that_writes(c))
    assert dup["written"] == 0 and dup["rejected"][0]["gate"] == "pre_commit"

    _embed(c)
    out = _commit(c, [{"title": "秋招等回音", "body": BODY_X2, "angle_key": "k1",
                       "replaces_version_id": v1}], rpc=_rpc_that_writes(c))
    assert out["rejected"] == [] and out["written"] == 1
    assert out["replaced"] == [{"index": 0, "item_id": item["id"],
                                "old_version_id": v1, "version_id": out["version_ids"][0]}]
    v2 = out["version_ids"][0]
    assert v2 != v1
    assert len(c.rows["items"]) == 1, "替换不建新 item"
    assert out["batch_id"] is None, "替换不建新 batch"
    vs = {v["id"]: v for v in c.rows["versions"]}
    assert set(vs) == {v1, v2} and vs[v2]["item_id"] == item["id"] and vs[v2]["version_num"] == 2
    assert vs[v2]["body"] == BODY_X2
    assert item["best_version_id"] == v2
    assert "decision_source" not in item or item.get("decision_source") is None, "入库路径不许盖决策戳"
    assert set(_fps(c)) == {v2}, "旧指纹摘掉、新指纹在"
    assert out["unattributed"] == 0 and out["consumed_angles"] == 0, "替换不销角度也不算漏带"


def test_a_rejected_replacement_puts_the_old_fingerprint_back():
    c = _client()
    _commit(c, [{"title": "另一篇", "body": BODY_Y}], rpc=_rpc_that_writes(c))   # 历史里有 Y
    first = _commit(c, [{"title": "秋招等回音", "body": BODY_X}], rpc=_rpc_that_writes(c))
    v1 = first["version_ids"][0]
    before = dict(_fps(c)[v1])

    _embed(c)
    out = _commit(c, [{"title": "秋招等回音", "body": BODY_Y, "replaces_version_id": v1}],
                  rpc=_rpc_that_writes(c))            # 改成了和 Y 一样 → 闸前拒
    assert out["written"] == 0 and out["rejected"][0]["gate"] == "pre_commit"
    assert out["replaced"] == []
    assert _fps(c)[v1] == before, "旧指纹原样放回(连 id 都一样)"
    assert len(c.rows["versions"]) == 2 and c.rows["items"][1]["best_version_id"] == v1


def test_replacing_an_unknown_or_foreign_version_is_rejected_without_touching_anything():
    c = _client()
    first = _commit(c, [{"title": "秋招等回音", "body": BODY_X}], rpc=_rpc_that_writes(c))
    v1 = first["version_ids"][0]
    _embed(c)
    out = _commit(c, [{"title": "改稿", "body": BODY_X2,
                       "replaces_version_id": "99999999-0000-0000-0000-000000000000"}],
                  rpc=_rpc_that_writes(c))
    assert out["written"] == 0
    assert out["rejected"][0]["gate"] == "replace_lookup" and "不是本项目" in out["rejected"][0]["reason"]
    assert set(_fps(c)) == {v1} and len(c.rows["versions"]) == 1


def test_two_drafts_replacing_the_same_item_only_the_first_goes_through():
    c = _client()
    _embed(c)
    v1 = _commit(c, [{"title": "秋招等回音", "body": BODY_X}], rpc=_rpc_that_writes(c))["version_ids"][0]
    _embed(c)
    out = _commit(c, [{"title": "改一", "body": BODY_X2, "replaces_version_id": v1},
                      {"title": "改二", "body": BODY_Y, "replaces_version_id": v1}],
                  rpc=_rpc_that_writes(c))
    assert [r["index"] for r in out["rejected"]] == [1] and "同一篇" in out["rejected"][0]["reason"]
    assert len(out["replaced"]) == 1 and out["replaced"][0]["index"] == 0


def test_when_commit_blows_up_midway_the_stashed_fingerprint_is_restored():
    c = _client()
    v1 = _commit(c, [{"title": "秋招等回音", "body": BODY_X}], rpc=_rpc_that_writes(c))["version_ids"][0]
    before = dict(_fps(c)[v1])

    def _boom(args):
        raise RuntimeError("库挂了")
    _embed(c)
    with pytest.raises(RuntimeError):
        _commit(c, [{"title": "秋招等回音", "body": BODY_X2, "replaces_version_id": v1}], rpc=_boom)
    assert _fps(c)[v1] == before, "异常路径也要把指纹放回"


def test_replacement_whose_version_row_fails_is_reported_not_raised(monkeypatch):
    c = _client()
    v1 = _commit(c, [{"title": "秋招等回音", "body": BODY_X}], rpc=_rpc_that_writes(c))["version_ids"][0]

    def _fail(*a, **k):
        raise RuntimeError("versions 插不进去")
    monkeypatch.setattr(store, "add_version_to_item", _fail)
    _embed(c)
    out = _commit(c, [{"title": "秋招等回音", "body": BODY_X2, "replaces_version_id": v1}],
                  rpc=_rpc_that_writes(c))
    assert out["written"] == 1 and out["replaced"] == [] and out["version_ids"] == []
    assert "replace_warning" in out and "没能挂到旧稿上" in out["replace_warning"]
    assert c.rows["items"][0]["best_version_id"] == v1, "没接上就别动 best_version_id"


def test_replacing_a_reviewed_item_resets_it_to_pending_as_system():
    """旧版被人审过(approved): 新版是另一篇稿子, 那个结论不再成立 —— 重置回
    pending, 出处 SYSTEM(不是 human, 也不是入库路径自己盖的戳)。"""
    c = _client()
    v1 = _commit(c, [{"title": "秋招等回音", "body": BODY_X}], rpc=_rpc_that_writes(c))["version_ids"][0]
    item = c.rows["items"][0]
    item.update({"status": "approved", "decision_source": "human", "reviewer_id": ME,
                 "decided_at": "2026-09-17T00:00:00+00:00"})
    _embed(c)
    out = _commit(c, [{"title": "秋招等回音", "body": BODY_X2, "replaces_version_id": v1}],
                  rpc=_rpc_that_writes(c))
    assert out["replaced"]
    assert item["status"] == "pending" and item["decision_source"] == "system"
    assert item["reviewer_id"] is None and item["best_version_id"] == out["version_ids"][0]


# ── codex #84 (2026-09-18) ────────────────────────────────────────────────
import time as _time


class _LockTable:
    def __init__(self):
        self.rows = {}
        self.calls = []

    def lock(self, a):
        self.calls.append("lock")
        pid, holder, ttl = a["_project_id"], a["_holder"], a["_ttl_seconds"]
        cur = self.rows.get(pid)
        if cur is None or cur[1] < _time.monotonic() or cur[0] == holder:
            self.rows[pid] = (holder, _time.monotonic() + ttl)
            return True
        return False

    def unlock(self, a):
        self.calls.append("unlock")
        cur = self.rows.get(a["_project_id"])
        if cur and cur[0] == a["_holder"]:
            del self.rows[a["_project_id"]]
            return True
        return False


def test_commit_holds_the_project_write_lock_and_is_busy_when_someone_else_has_it(monkeypatch):
    """P1: 摘旧指纹到原子写入之间不在一个事务里, 别的 commit 能在那一瞬把与旧稿相同
    的文字塞进来。所以 commit(有没有替换都一样)全程持 009 那把项目写锁 —— 和补录
    同一把, 两边排队。"""
    c = _client()
    lt = _LockTable()
    c.rpc_impl.update({"deskcore_ingest_lock": lt.lock, "deskcore_ingest_unlock": lt.unlock})
    out = _commit(c, [{"title": "秋招等回音", "body": BODY_X}], rpc=_rpc_that_writes(c))
    assert out["written"] == 1 and lt.calls == ["lock", "unlock"] and lt.rows == {}

    monkeypatch.setattr(core, "INGEST_LOCK_WAIT_SEC", 0.05)
    monkeypatch.setattr(core, "INGEST_LOCK_POLL_SEC", 0.01)
    lt.rows[PROJ] = ("someone-else", _time.monotonic() + 600)
    n_fp = len(c.rows["draft_fingerprints"])
    with pytest.raises(core.IngestBusy):
        _commit(c, [{"title": "另一篇", "body": BODY_Y}], rpc=_rpc_that_writes(c))
    assert len(c.rows["draft_fingerprints"]) == n_fp, "拿不到锁就什么都不写"


def test_a_malformed_replaces_id_rejects_only_that_entry_and_the_rest_commit():
    c = _client()
    v1 = _commit(c, [{"title": "秋招等回音", "body": BODY_X}], rpc=_rpc_that_writes(c))["version_ids"][0]
    _embed(c)
    out = _commit(c, [{"title": "改稿", "body": BODY_X2, "replaces_version_id": "not-a-uuid"},
                      {"title": "另一篇", "body": BODY_Y}], rpc=_rpc_that_writes(c))
    assert [r["index"] for r in out["rejected"]] == [0]
    assert out["rejected"][0]["gate"] == "replace_lookup" and "UUID" in out["rejected"][0]["reason"]
    assert out["written"] == 1 and len(out["version_ids"]) == 1, "同批里好的那条照常入库"
    assert v1 in _fps(c), "没碰旧指纹"
    assert "改对 id 再提交一次" in out["note"] and "重写后重新走" not in out["note"], \
        "id 给错不是撞车, 不该让人重写"


def test_a_replacement_that_also_carries_version_id_is_rejected_before_anything_moves():
    c = _client()
    v1 = _commit(c, [{"title": "秋招等回音", "body": BODY_X}], rpc=_rpc_that_writes(c))["version_ids"][0]
    _embed(c)
    # version_id 是本项目的(这里拿 v1 自己): 过了 F05 的核对, 由替换那一道拒
    out = _commit(c, [{"title": "改稿", "body": BODY_X2, "replaces_version_id": v1,
                       "version_id": v1}], rpc=_rpc_that_writes(c))
    assert out["written"] == 0 and out["rejected"][0]["gate"] == "replace_lookup"
    assert "不能同时带 version_id" in out["rejected"][0]["reason"]
    assert set(_fps(c)) == {v1} and len(c.rows["versions"]) == 1
    # version_id 库里没有(外部审计 11-02 F05): 先按 version_lookup 拒, 一篇只报一个原因; 同样什么都没动(旧指纹没摘)
    out = _commit(c, [{"title": "改稿", "body": BODY_X2, "replaces_version_id": v1,
                       "version_id": "12345678-0000-0000-0000-000000000000"}], rpc=_rpc_that_writes(c))
    assert out["written"] == 0 and [r["gate"] for r in out["rejected"]] == ["version_lookup"]
    assert set(_fps(c)) == {v1} and len(c.rows["versions"]) == 1


def test_version_ids_keep_the_callers_order_when_replacements_and_new_drafts_mix():
    c = _client()
    v1 = _commit(c, [{"title": "秋招等回音", "body": BODY_X}], rpc=_rpc_that_writes(c))["version_ids"][0]
    _embed(c)
    out = _commit(c, [{"title": "秋招等回音", "body": BODY_X2, "replaces_version_id": v1},
                      {"title": "另一篇", "body": BODY_Y}], rpc=_rpc_that_writes(c))
    assert out["rejected"] == [] and len(out["version_ids"]) == 2
    assert out["version_ids"][0] == out["replaced"][0]["version_id"], "第 0 条是替换稿, 它的 id 在第 0 位"
    new_ids = {v["id"] for v in c.rows["versions"] if v["item_id"] != out["replaced"][0]["item_id"]}
    assert out["version_ids"][1] in new_ids


def test_score_drafts_asks_for_check_rules_only_on_new_drafts():
    """2026-10-20 复审: 照 check_rules「必须改」改完带 replaces_version_id 重存时, 协议 5a 和 check_rules 都说「不用再调」,
    score_drafts 的 next_step 却每次都说「然后调一次 check_rules」—— 最新的那句话赢, 多花一轮钱、改 → 查 → 改地转。
    现在只让新稿去查: ``check_rules_version_ids`` 不含改稿重存的那几篇, 全是重存时 next_step 不再提调它。"""
    c = _client()
    first = _commit(c, [{"title": "秋招等回音", "body": BODY_X}], rpc=_rpc_that_writes(c))
    assert first["check_rules_version_ids"] == first["version_ids"]
    assert "然后调一次 check_rules" in first["next_step"]
    v1 = first["version_ids"][0]
    _embed(c)
    again = _commit(c, [{"title": "秋招等回音", "body": BODY_X2, "replaces_version_id": v1}], rpc=_rpc_that_writes(c))
    assert again["written"] == 1 and again["replaced"] and again["check_rules_version_ids"] == []
    assert "调一次 check_rules" not in again["next_step"] and "不用再调 check_rules" in again["next_step"]
    v2 = again["version_ids"][0]
    _embed(c)
    mixed = _commit(c, [{"title": "秋招等回音", "body": BODY_X2 + "又改了一句。", "replaces_version_id": v2},
                        {"title": "另一篇", "body": BODY_Y}], rpc=_rpc_that_writes(c))
    assert mixed["written"] == 2 and len(mixed["replaced"]) == 1
    assert mixed["check_rules_version_ids"] == [mixed["version_ids"][1]], "只有新稿要查"
    assert "只传 check_rules_version_ids" in mixed["next_step"]
    assert "tactic" not in first["next_step"] + mixed["next_step"], "没传 tactic 就不提"


def test_score_drafts_reminds_to_pass_the_same_tactic_to_check_rules():
    """check_rules 的方向闸和 score_drafts 同一个判据(项目名 + tactic): 这批传了 tactic, 下一步就提醒原样带给 check_rules。"""
    c = _client()
    c.rpc_impl["deskcore_commit_fingerprints"] = _rpc_that_writes(c)
    out = core.commit_drafts(c, PROJ, [{"title": "秋招等回音", "body": BODY_X}], user_id=ME, tactic="示例战术")
    assert out["check_rules_version_ids"] and "tactic 也照这次传给 score_drafts 的原样带上" in out["next_step"]


def test_new_drafts_whose_identity_was_not_minted_are_not_called_revisions(monkeypatch):
    """底稿没建成(identity_warning)的新稿没有版本行, 不在 check_rules_version_ids 里。原来 version_ids 一空, next_step 就说
    「这几篇都是改过重存的, 不用再调 check_rules」—— 两篇都是新稿, 一篇都没查, 写手还被告知不用查(独立复审 on aw E)。"""
    monkeypatch.setattr(
        store, "mint_draft_identity",
        lambda *a, **kw: {"batch_id": None, "versions": {}, "error": "RuntimeError: 示例: versions 表写不进去"})
    out = _commit(_client(), [DRAFT, {"title": "标题二", "body": "另一篇正文"}])
    assert out["written"] == 2 and out["replaced"] == [] and out["check_rules_version_ids"] == []
    assert "都是改过重存的" not in out["next_step"]
    assert "另有 2 篇新稿底稿没建成" in out["next_step"] and "不能说这几篇守住了规则" in out["next_step"]

    # 建成了一篇: 那篇照查, 另一篇说清没查
    monkeypatch.setattr(
        store, "mint_draft_identity",
        lambda sb, pid, uid, tactic, entries, **kw: {"batch_id": "batch-9", "versions": {entries[0]["version_id"]: "item-1"},
                                                      "error": "RuntimeError: 第二条炸了"})
    out = _commit(_client(), [DRAFT, {"title": "标题二", "body": "另一篇正文"}])
    assert len(out["check_rules_version_ids"]) == 1 and "然后调一次 check_rules" in out["next_step"]
    assert "另有 1 篇新稿底稿没建成" in out["next_step"]


def test_a_failure_while_pulling_fingerprints_puts_the_already_pulled_ones_back(monkeypatch):
    """P1 的另一半: 两条替换, 第二条的删除炸了 —— 第一条已经删掉的指纹要放回, 不能
    让它在外层 try 拿到 stash 之前就永久消失。"""
    c = _client()
    a = _commit(c, [{"title": "稿一", "body": BODY_X}], rpc=_rpc_that_writes(c))["version_ids"][0]
    b = _commit(c, [{"title": "稿二", "body": BODY_Y}], rpc=_rpc_that_writes(c))["version_ids"][0]
    _embed(c)
    real = store.delete_fingerprints_for_versions
    calls = []

    def _flaky(sb, pid, ids):
        calls.append(list(ids))
        if len(calls) == 2:
            raise RuntimeError("第二次删炸了")
        return real(sb, pid, ids)
    monkeypatch.setattr(store, "delete_fingerprints_for_versions", _flaky)
    with pytest.raises(RuntimeError, match="第二次删炸了"):
        _commit(c, [{"title": "稿一改", "body": BODY_X2, "replaces_version_id": a},
                    {"title": "稿二改", "body": BODY_X2 + "。", "replaces_version_id": b}],
                rpc=_rpc_that_writes(c))
    assert set(_fps(c)) == {a, b}, "第一条摘掉的放回来了, 第二条本来就没删成"


# ══════════════════════════════════════════════════════════════════════
# 正文空的不存档(W-30, 10-26): 10-21 / 10-22 Hatherine 两批 15 篇只有标题、body 是空的,
# 照样写了指纹、销了角度、建了身份 —— 查重看不见、发出去也对不回来。
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("body", ["", "   \n\t ", None])
def test_an_empty_body_is_rejected_and_the_rest_of_the_batch_commits(body):
    c = _client(angle_ledger=[
        {"id": "led-1", "project_id": PROJ, "angle_key": "K1", "consumed_version_id": None, "consumed_at": None},
        {"id": "led-2", "project_id": PROJ, "angle_key": "K2", "consumed_version_id": None, "consumed_at": None},
    ])
    out = _commit(c, [{"title": "只有标题", "body": body, "angle_key": "K1"},
                      {"title": "秋招等回音", "body": BODY_X, "angle_key": "K2"}], rpc=_rpc_that_writes(c))
    assert out["written"] == 1 and out["consumed_angles"] == 1
    (r,) = out["rejected"]
    assert r["index"] == 0 and r["gate"] == "empty_body" and r["title"] == "只有标题"
    assert "body" in r["reason"] and "score_drafts" in r["reason"]
    assert [x["title"] for x in c.rows["versions"]] == ["秋招等回音"], "空正文不建身份"
    assert [x["title"] for x in _fps(c).values()] == ["秋招等回音"], "空正文不进指纹库"
    led = {x["angle_key"]: x for x in c.rows["angle_ledger"]}
    assert led["K1"]["consumed_version_id"] is None, "空正文那篇的角度不销账"
    assert led["K2"]["consumed_version_id"] == out["version_ids"][0]


def test_the_empty_body_reason_names_the_fields_but_not_their_contents():
    c = _client()
    out = _commit(c, [{"title": "标题", "content": "正文被放进了别的字段", "angle_key": "K1"}])
    reason = out["rejected"][0]["reason"]
    assert "angle_key, content, title" in reason
    assert "正文被放进了别的字段" not in reason
    assert out["written"] == 0 and not c.rows.get("versions")


def test_an_empty_body_replacement_puts_the_old_fingerprint_back():
    c = _client()
    first = _commit(c, [{"title": "秋招等回音", "body": BODY_X}], rpc=_rpc_that_writes(c))
    v1 = first["version_ids"][0]
    before = dict(_fps(c)[v1])
    _embed(c)
    out = _commit(c, [{"title": "秋招等回音", "body": "", "replaces_version_id": v1}], rpc=_rpc_that_writes(c))
    assert out["written"] == 0 and out["replaced"] == []
    assert out["rejected"][0]["gate"] == "empty_body"
    assert _fps(c)[v1] == before, "旧指纹原样放回"
    assert len(c.rows["versions"]) == 1 and c.rows["items"][0]["best_version_id"] == v1


def test_an_empty_body_draft_cannot_block_a_later_draft_with_the_same_title(monkeypatch):
    """codex review on aw#126: 空正文那篇要是进了闸, 本批内互比会拿标题向量把后面同标题的完整稿判成撞上它 ——
    两篇都没存。"""
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: True)
    monkeypatch.setattr(core.dedup, "embed_texts",      # 同标题 → 余弦 1, 不同标题 → 正交
                        lambda ts: [[1.0, 0.0, 0.0] if t == "秋招等回音" else [0.0, 1.0, 0.0] for t in ts])
    c = _client()
    out = _commit(c, [{"title": "秋招等回音", "body": "", "angle_key": "K1"},
                      {"title": "秋招等回音", "body": BODY_X, "angle_key": "K2"},
                      {"title": "另一篇", "body": BODY_Y}], rpc=_rpc_that_writes(c))
    assert [(r["index"], r["gate"]) for r in out["rejected"]] == [(0, "empty_body")]
    assert out["written"] == 2
    assert sorted(x["title"] for x in c.rows["versions"]) == ["另一篇", "秋招等回音"]


def test_gate_rejections_after_an_empty_body_draft_keep_the_callers_index():
    """闸只跑非空的那几篇, 回来的下标要翻回调用方列表里的位置。"""
    c = _client()
    out = _commit(c, [{"title": "空的", "body": ""},
                      {"title": "第一份", "body": BODY_X},
                      {"title": "第二份", "body": BODY_X}], rpc=_rpc_that_writes(c))
    assert [(r["index"], r["gate"]) for r in out["rejected"]] == [(0, "empty_body"), (2, "pre_commit")]
    assert out["rejected"][1]["title"] == "第二份" and out["rejected"][1]["collided_with"] == "第一份"
    assert out["written"] == 1


def test_an_empty_body_replacement_does_not_hide_the_old_version_from_the_gate():
    """codex review on aw#126: 先摘了空正文替换稿的旧指纹, 同批里和旧版重复的另一篇查重时就看不见旧版、照样入库。"""
    c = _client()
    first = _commit(c, [{"title": "秋招等回音", "body": BODY_X}], rpc=_rpc_that_writes(c))
    v1 = first["version_ids"][0]
    before = dict(_fps(c)[v1])
    _embed(c)
    out = _commit(c, [{"title": "秋招等回音", "body": "", "replaces_version_id": v1},
                      {"title": "换了个标题", "body": BODY_X}], rpc=_rpc_that_writes(c))
    assert [(r["index"], r["gate"]) for r in out["rejected"]] == [(0, "empty_body"), (1, "pre_commit")]
    assert out["rejected"][1]["collided_with"] == "秋招等回音"
    assert out["written"] == 0 and out["replaced"] == []
    assert _fps(c) == {v1: before}, "旧指纹一直在、没多出新指纹"


# ══════════════════════════════════════════════════════════════════════
# 被拒的原因进 batch_metrics(W-31, 10-27): 10-26 08:09 sportsix 一次 20 篇全拒(written 0), batch_metrics 只记了
# 总数, 事后查不出是闸前撞历史、本批内互撞还是正文放错了字段。只留数和字段名, 不留标题 / 正文 / 撞上的是哪篇。
# ══════════════════════════════════════════════════════════════════════

def _last_metrics(c) -> dict:
    rows = [r for r in c.rows.get("batch_metrics", []) if (r.get("meta") or {}).get("mode") == "deskcore_commit"]
    return rows[-1]


def test_a_fully_rejected_batch_records_why_in_batch_metrics():
    c = _client()
    _commit(c, [{"title": "秋招等回音", "body": BODY_X}], rpc=_rpc_that_writes(c))
    out = _commit(c, [{"title": "只有标题", "content": "正文被放进了别的字段", "angle_key": "K1"},
                      {"title": "换了个标题", "body": BODY_X}], rpc=_rpc_that_writes(c))
    assert out["written"] == 0 and len(out["rejected"]) == 2

    row = _last_metrics(c)
    assert row["counters"]["written"] == 0 and row["counters"]["rejected"] == 2
    meta = row["meta"]
    assert meta["rejected_by"] == {"empty_body": 1, "pre_commit": 1}
    assert meta["rejected_scope"] == {"history": 1}
    assert meta["rejected_signals"] and set(meta["rejected_signals"]) <= {"opening", "title", "ngram", "contain"}
    assert meta["empty_body_fields"] == ["angle_key", "content", "title"], "正文放错了字段: 字段名留下"
    blob = repr(meta)
    for text in ("只有标题", "正文被放进了别的字段", "换了个标题", "秋招等回音", BODY_X[:12]):
        assert text not in blob, f"batch_metrics 不留稿子: {text}"


def test_in_batch_collisions_are_told_apart_from_history():
    c = _client()
    out = _commit(c, [{"title": "第一份", "body": BODY_X}, {"title": "第二份", "body": BODY_X}],
                  rpc=_rpc_that_writes(c))
    assert out["written"] == 1
    meta = _last_metrics(c)["meta"]
    assert meta["rejected_by"] == {"pre_commit": 1} and meta["rejected_scope"] == {"in_batch": 1}
    assert "empty_body_fields" not in meta


def test_a_clean_batch_adds_no_rejection_keys():
    c = _client()
    _commit(c, [{"title": "秋招等回音", "body": BODY_X}], rpc=_rpc_that_writes(c))
    meta = _last_metrics(c)["meta"]
    assert not {"rejected_by", "rejected_signals", "rejected_scope", "empty_body_fields"} & set(meta)


def test_a_race_lost_at_write_time_is_counted_too():
    c = _client()
    out = _commit(c, [{"title": "甲", "body": BODY_X}], rpc=lambda args: [
        {"idx": 0, "status": "rejected", "collided_with": "队友刚存的", "detail": "撞了"}])
    assert out["written"] == 0
    meta = _last_metrics(c)["meta"]
    assert meta["rejected_by"] == {"atomic_recheck": 1} and meta["rejected_scope"] == {"history": 1}
