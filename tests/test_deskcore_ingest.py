"""把已发未入库的稿子从飞书表读回来 —— 解析层。

背景见 deskcore/ingest.py 的模块说明: 09-11 起 78% 的稿子没走 commit, 指纹库
对它们一无所知, 下一批查重看不见。补救是从飞书表读回来补指纹。

这里盯: 两种表形状都认; 带 version_id 的行(已入库)跳过; 认不出形状要把表头
列出来而不是静默读成空; 列名与 exporter 那边一致。
"""

from __future__ import annotations

import pytest

from deskcore import fingerprint as fp
from deskcore import ingest

openpyxl = pytest.importorskip("openpyxl")


def _xlsx(tmp_path, header, rows, name="t.xlsx"):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(header)
    for r in rows:
        ws.append(r)
    p = tmp_path / name
    wb.save(p)
    return p


LINEAGE = ["_source_autowriter_project_id", "_source_autowriter_batch_id",
           "_source_autowriter_item_id", "_source_autowriter_version_id",
           "_ai_engine", "_exported_at"]


def test_export_shaped_sheet_is_parsed_and_committed_rows_are_skipped(tmp_path):
    p = _xlsx(tmp_path, ["内容", *LINEAGE], [
        ["标题：真走过 commit 的\n\n正文：它已经有指纹了",
         "p", "b", "i", "dddd0000-0000-0000-0000-00000000000a", "deskcore", "2026-09-15"],
        ["标题：没入库的一\n\n正文：第一段\n第二段", "", "", "", "", "", ""],
        ["标题：没入库的二\n\n正文：只有一段", None, None, None, None, None, None],
        [None, None, None, None, None, None, None],
    ])
    out = ingest.read_published_xlsx(p)
    assert out["shape"] == "export"
    assert out["skipped_with_lineage"] == 1, "带 version_id 的行已经在库里, 不许再补一份"
    assert out["skipped_empty"] == 1
    assert [(r.row, r.title, r.body) for r in out["rows"]] == [
        (3, "没入库的一", "第一段\n第二段"),
        (4, "没入库的二", "只有一段"),
    ]


def test_two_column_sheet_is_parsed(tmp_path):
    p = _xlsx(tmp_path, ["标题", "正文", "备注"], [
        ["甲", "甲的正文", "x"],
        ["", "", ""],
        ["乙", "乙的正文", None],
    ])
    out = ingest.read_published_xlsx(p)
    assert out["shape"] == "columns"
    assert [(r.title, r.body) for r in out["rows"]] == [("甲", "甲的正文"), ("乙", "乙的正文")]


def test_custom_column_names(tmp_path):
    p = _xlsx(tmp_path, ["笔记标题", "笔记正文"], [["a", "b"]])
    out = ingest.read_published_xlsx(p, title_col="笔记标题", body_col="笔记正文")
    assert [(r.title, r.body) for r in out["rows"]] == [("a", "b")]


def test_unrecognised_shape_names_the_headers_instead_of_reading_nothing(tmp_path):
    """静默读成 0 行最危险: 运营以为补完了, 指纹库照旧是空的。"""
    p = _xlsx(tmp_path, ["A", "B"], [["x", "y"]])
    with pytest.raises(ValueError) as e:
        ingest.read_published_xlsx(p)
    assert "A" in str(e.value) and "B" in str(e.value)
    assert "--title-col" in str(e.value)


def test_missing_custom_column_is_named(tmp_path):
    p = _xlsx(tmp_path, ["标题", "正文"], [["x", "y"]])
    with pytest.raises(ValueError) as e:
        ingest.read_published_xlsx(p, title_col="不存在的列")
    assert "不存在的列" in str(e.value)


@pytest.mark.parametrize("cell, expected", [
    ("标题：甲\n\n正文：一\n二", ("甲", "一\n二")),
    ("标题: 半角冒号\n正文: 也认", ("半角冒号", "也认")),
    ("标题：只有标题", ("只有标题", "")),
    ("运营手改过, 没有前缀的一整格", ("", "运营手改过, 没有前缀的一整格")),
    ("", ("", "")),
    (None, ("", "")),
])
def test_parse_content_cell(cell, expected):
    assert ingest.parse_content_cell(cell) == expected


def test_column_names_match_the_exporter():
    """列名手抄在 ingest 里(不想引 exporter 那一堆依赖) —— 那就得有人盯着两边一致,
    exporter 改了列名这里会静默读不到 lineage、把已入库的稿子再补一份。"""
    import exporter
    assert ingest.CONTENT_HEADER == exporter.CONTENT_HEADER
    assert ingest.VERSION_ID_HEADER in exporter.LINEAGE_HEADERS


# ══════════════════════════════════════════════════════════════════════
# 入库那一步(core.ingest_published): 身份 + 指纹, 不过闸
# ══════════════════════════════════════════════════════════════════════

from deskcore import core  # noqa: E402
from tests.fakes import FakeClient  # noqa: E402

ME = "11111111-1111-1111-1111-111111111111"
OTHER = "99999999-9999-9999-9999-999999999999"
PROJ = "aaaaaaaa-0000-0000-0000-000000000001"


def _client(owner=ME) -> FakeClient:
    return FakeClient(rows={"projects": [
        {"id": PROJ, "name": "TUGE", "brand": "TUGE", "owner_id": owner,
         "calibration_notes": "", "tactics": "[]", "custom_roles": []}]})


@pytest.fixture(autouse=True)
def _no_embeddings(monkeypatch):
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)


def test_ingest_mints_identity_with_provenance_and_writes_fingerprints():
    c = _client()
    out = core.ingest_published(c, PROJ, [
        {"title": "发出去的一", "body": "第一篇的正文, 已经在小红书上了。" * 5},
        {"title": "发出去的二", "body": "第二篇的正文, 也已经发了。" * 5},
        {"title": "", "body": ""},                    # 空行, 不写
    ], user_id=ME, source="TUGE-9月.xlsx")
    assert (out["received"], out["to_write"], out["minted"], out["fingerprinted"]) == (3, 2, 2, 2)
    assert out["identity_error"] is None and out["batch_id"]

    items = c.rows["items"]
    assert {i["status"] for i in items} == {"pending"}, "补进来的更不能盖决策戳"
    assert "decision_source" not in items[0]
    # ⚠️ items.external_source 是 TV 同步的标记('truth_vault'), TV 按它认自己
    #    的行 —— 补进来的稿子**不许**借用它记出处, 出处在 batch 上。
    assert all("external_source" not in i for i in items)

    versions = {v["id"]: v for v in c.rows["versions"]}
    fps = c.rows["draft_fingerprints"]
    assert {f["version_id"] for f in fps} == set(versions), "指纹指向真建出来的 version"
    assert all(f["angle_key"] is None for f in fps)
    assert all(f["opening_hash"] and f["ngram_hashes"] for f in fps)
    # client_mark(2026-11-17, deskcore/clientmark.py): 直接调 core, 没有 HTTP 调用方也不是 CLI → unknown
    assert c.rows["batches"][0]["params"] == {"source": "ingest", "file": "TUGE-9月.xlsx",
                                              "client_mark": {"app": "unknown", "basis": "none"}}, \
        "出处记在 batch 上, 以后分得清这批不是写作台当场写的"


def test_ingest_does_not_run_the_gate():
    """已经发出去的稿子跟库里谁重复都改变不了事实 —— 拦它没有意义, 拦了下一批
    照样撞它。所以一模一样的正文也要照收。"""
    c = _client(); c.rows["draft_fingerprints"] = []
    already = "库里早就有的那篇。" * 6
    from deskcore import fingerprint as fp_
    c.rows["draft_fingerprints"].append({
        "id": "h1", "project_id": PROJ, "title": "旧稿", "opening_hash": fp_.opening_hash(already),
        "ngram_hashes": fp_.ngram_hashes(already), "title_embedding": None, "embedding_model": None})
    # 一篇跟库里那篇**高度重合**(只改了一个字)的已发稿子: check_drafts 会判 reject,
    # 但 ingest 必须照收 —— 它已经发出去了, 拦它没有意义。
    near = already.replace("早就", "早已", 1)
    out = core.ingest_published(c, PROJ, [
        {"title": "近似的", "body": near}, {"title": "另一篇", "body": "完全不同的正文。" * 6},
    ], user_id=ME, source="x")
    assert out["fingerprinted"] == 2 and out["skipped_already_fingerprinted"] == 0
    assert not any(n in ("deskcore_commit_fingerprints", "deskcore_check_drafts")
                   for n, _ in c.rpc_calls)


def test_dry_run_writes_nothing():
    c = _client()
    out = core.ingest_published(c, PROJ, [{"title": "a", "body": "b" * 40}],
                                user_id=ME, source="x", dry_run=True)
    assert out["dry_run"] is True and out["to_write"] == 1 and out["minted"] == 0
    assert not c.rows.get("items") and not c.rows.get("draft_fingerprints")


def test_someone_elses_project_is_refused():
    with pytest.raises(PermissionError):
        core.ingest_published(_client(owner=OTHER), PROJ,
                              [{"title": "a", "body": "b" * 40}], user_id=ME, source="x")


# ══════════════════════════════════════════════════════════════════════
# code review 2026-09-17: 幂等 + 手改格子
# ══════════════════════════════════════════════════════════════════════

def test_rerun_is_a_noop_for_rows_already_fingerprinted():
    """⚠️ 运营看到一条警告就会再跑一遍 —— 重跑不幂等的话 234 条变 468 条。"""
    c = _client()
    rows = [{"title": "一", "body": "第一篇正文。" * 8}, {"title": "二", "body": "第二篇正文。" * 8}]
    first = core.ingest_published(c, PROJ, rows, user_id=ME, source="x")
    second = core.ingest_published(c, PROJ, rows, user_id=ME, source="x")
    assert first["minted"] == 2
    assert second["minted"] == 0 and second["fingerprinted"] == 0
    assert second["skipped_already_fingerprinted"] == 2
    assert len(c.rows["items"]) == 2 and len(c.rows["draft_fingerprints"]) == 2


def test_duplicate_rows_inside_one_sheet_are_written_once():
    c = _client()
    body = "同一篇粘了两次。" * 8
    out = core.ingest_published(c, PROJ, [
        {"title": "a", "body": body}, {"title": "a 又一次", "body": body},
    ], user_id=ME, source="x")
    assert out["minted"] == 1 and out["skipped_duplicate_in_sheet"] == 1


def test_dry_run_counts_the_already_fingerprinted_rows_too():
    c = _client()
    rows = [{"title": "一", "body": "正文。" * 8}]
    core.ingest_published(c, PROJ, rows, user_id=ME, source="x")
    dry = core.ingest_published(c, PROJ, rows, user_id=ME, source="x", dry_run=True)
    assert dry["to_write"] == 0 and dry["skipped_already_fingerprinted"] == 1


def test_body_without_the_prefix_is_still_the_body():
    """⚠️ 手改过的格子: 有「标题：」, 「正文：」前缀被删了。原来整段正文被丢掉,
    只剩标题去打指纹 —— 而 ingest 存在的唯一目的就是给正文打指纹。"""
    title, body = ingest.parse_content_cell("标题：甲\n\n这是正文的第一行\n第二行")
    assert title == "甲"
    assert body == "这是正文的第一行\n第二行"


# ══════════════════════════════════════════════════════════════════════
# codex review 2026-09-17 (P1): 按全文识别重复; 写指纹失败不抛
# ══════════════════════════════════════════════════════════════════════

def test_same_template_opening_with_different_bodies_are_both_ingested():
    """小红书同一个模板开头能起一百篇不同的稿子。只按开头 25 个字去重, 后面
    九十九篇全被跳过、指纹永远进不了库 —— ingest 存在的目的正好被它自己废掉。"""
    c = _client()
    opening = "家人们谁懂啊, 秋招投到第六十份的时候我真的绷不住了。"
    a = opening + "后来发现问题出在简历第一行, 改完一周就有三个面试。" * 5
    b = opening + "后来我去报了个机构, 导师第一句话就是你简历没写成果。" * 5
    assert fp.opening_hash(a) == fp.opening_hash(b), "夹具前提: 两篇开头哈希相同"
    out = core.ingest_published(c, PROJ, [
        {"title": "一", "body": a}, {"title": "二", "body": b},
    ], user_id=ME, source="x")
    assert out["minted"] == 2 and out["fingerprinted"] == 2
    assert out["skipped_duplicate_in_sheet"] == 0
    # 重跑: 两篇都在库里了, 按全文认出来, 都跳过
    again = core.ingest_published(c, PROJ, [
        {"title": "一", "body": a}, {"title": "二", "body": b},
    ], user_id=ME, source="x")
    assert again["minted"] == 0 and again["skipped_already_fingerprinted"] == 2


def test_fingerprint_write_failure_is_reported_not_raised(monkeypatch):
    """身份已经建好了。这时抛出去, CLI 到不了"跑 backfill"那句; 运营自然地重跑,
    重跑看不到指纹, 会再建一份身份。"""
    c = _client()

    def _boom(sb, rows):
        raise RuntimeError("PostgREST 502")
    monkeypatch.setattr(core.store, "write_fingerprints", _boom)
    out = core.ingest_published(c, PROJ, [{"title": "a", "body": "正文。" * 10}],
                                user_id=ME, source="x")
    assert out["minted"] == 1 and out["fingerprinted"] == 0
    # X1a(D-235): 只带类型(+ 错误码), 异常原文可能是整行稿子, 不回调用方
    assert out["fingerprint_error"] == "RuntimeError" and "PostgREST 502" not in out["fingerprint_error"]
    assert len(c.rows["items"]) == 1, "身份建了就是建了, 要如实报"


def test_large_ingest_embeds_and_writes_fingerprints_in_chunks(monkeypatch):
    """真数据 dry-run: SPX 一次要补 461 条。embed_content 单次最多 100 条,
    几百行指纹一个请求体会顶到网关上限 —— 必须分批, 且分批之后计数仍是总数。"""
    c = _client()
    calls = {"embed": [], "write": []}
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: True)

    def _embed(texts):
        calls["embed"].append(len(texts))
        return [[0.1] * 3 for _ in texts]
    monkeypatch.setattr(core.dedup, "embed_texts", _embed)
    real_write = core.store.write_fingerprints

    def _write(sb, rows):
        calls["write"].append(len(rows))
        return real_write(sb, rows)
    monkeypatch.setattr(core.store, "write_fingerprints", _write)
    entries = [{"title": f"t{i}", "body": f"第 {i} 篇的正文各不相同, 长度都够二十个字以上。" * 3}
               for i in range(230)]
    out = core.ingest_published(c, PROJ, entries, user_id=ME, source="tv:SPX_phase1")
    assert (out["minted"], out["fingerprinted"]) == (230, 230) and out["embedded"] is True
    assert calls["embed"] == [100, 100, 30] and calls["write"] == [100, 100, 30]
    assert len(out["written"]) == 230 and {w["index"] for w in out["written"]} == set(range(230))


def test_fingerprint_failure_in_a_later_chunk_keeps_the_earlier_count(monkeypatch):
    c = _client()
    n = {"calls": 0}
    real_write = core.store.write_fingerprints

    def _write(sb, rows):
        n["calls"] += 1
        if n["calls"] == 2:
            raise RuntimeError("502")
        return real_write(sb, rows)
    monkeypatch.setattr(core.store, "write_fingerprints", _write)
    entries = [{"title": f"t{i}", "body": f"第 {i} 篇的正文各不相同, 长度都够二十个字以上。" * 3}
               for i in range(150)]
    out = core.ingest_published(c, PROJ, entries, user_id=ME, source="x")
    assert out["minted"] == 150 and out["fingerprinted"] == 100
    assert out["fingerprint_error"] == "RuntimeError"
