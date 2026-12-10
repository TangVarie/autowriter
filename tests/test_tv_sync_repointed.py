"""改指之前配上的对照重对一次(AU-F02b, TV D-173 第 7 条, 2026-12)。

运营在飞书里把一行的发布链接和账号一起换成另一篇帖(「改指」, D-173 第 1 条), note_id 不变。改指之前配上的对照是按旧帖的
文字配的, 平时的同步重对不了: 补录的(ingested)是终态, 字没变的按内容的对照每晚只记 already_linked。tv_sync 的
recheck_repointed 读 TV 的 audit_log 挑出这几条, 按现在的正文重对: "dry" 只报, "apply" 挪(按内容的走 W-34 那条路)。

这里盯: 什么算改指(tvlink.repoint_times)、挑哪几条(补 lag 推了 updated_at 的照样挑)、补录的什么时候挪、按内容的带 TV 血缘
怎么挪(原来那版不在索引里 / 还在分不出的候选里 / 正文读空都不挪)、dry 一行不多写且全列、每晚上限(没挪成的补录照旧核 F07)、
audit_log 读不到(dry 退出码 0, apply 1)、认不出的开关值按 dry、备注不钉死对照、挪了的进回流闸的范围、不开就一行 audit_log 都不读。
假 TV 同 tests/test_tv_sync_drift.py(回填 / 撤回 RPC 真写笔记那一行)。链接、账号、正文全是编的。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from deskcore import cli, core, store, tvlink
from tests import test_tv_sync as T
from tests import test_tv_sync_drift as D

TV, P1 = T.TV, T.P1
OLD_UPD = "2026-09-20T00:00:00+00:00"         # 对照最后一次写: 改指之前
RP_AT = "2026-10-01T03:00:00"                  # audit_log.occurred_at: 不带时区, 库的 TimeZone 是 UTC
AFTER_RP = "2026-10-02T00:00:00+00:00"         # 改指之后又写过的对照
URL_A, URL_B = "https://example.invalid/p/aaa", "https://example.invalid/p/bbb"


@pytest.fixture(autouse=True)
def _no_embeddings(monkeypatch):
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)
    monkeypatch.delenv("TV_SYNC_RELINK_MAX", raising=False)
    monkeypatch.delenv(cli.TV_REPOINT_ENV, raising=False)


_AID = [0]


def _audit(nid, at=RP_AT, *, old=URL_A, new=URL_B, acct=("acc-1", "acc-2")) -> dict:
    """truth_vault.audit_log 的一行 notes UPDATE。``url`` / ``acct`` 是 PostgREST 按 store.TV_REPOINT_COLS 的别名回的样子
    (假件不算 select 里的别名, 这里照真库的回包摆好); 服务端的筛按 changed_cols 走。"""
    _AID[0] += 1
    changed = {"publish_url": [old, new]}
    if acct is not None:
        changed["account_id"] = list(acct)
    return {"audit_id": _AID[0], "schema_name": "truth_vault", "table_name": "notes", "operation": "UPDATE",
            "row_id": nid, "occurred_at": at, "changed_cols": changed,
            "url": [old, new], "acct": list(acct) if acct is not None else None}


def _age(c, nid, upd=OLD_UPD, *, repoint=True):
    """把 nid 的对照写成「改指之前配上的」: updated_at 拨回去, audit_log 里记一次改指。"""
    D._link(c, nid)["updated_at"] = upd
    if repoint:
        c.rows.setdefault("truth_vault.audit_log", []).append(_audit(nid))


def _audit_reads(c, since=0) -> int:
    return sum(1 for x in c.calls[since:] if x["table"] == "truth_vault.audit_log")


def _writes(c, since=0) -> list[tuple]:
    return [(x["table"], x["op"]) for x in c.calls[since:] if x["op"] != "select"]


def _upserted(c, nid, since=0) -> bool:
    for x in c.calls[since:]:
        if x["table"] != "tv_note_links" or x["op"] not in ("upsert", "insert", "update"):
            continue
        rows = x["payload"] if isinstance(x["payload"], list) else [x["payload"]]
        if any(isinstance(r, dict) and r.get("note_id") == nid for r in rows):
            return True
        if any(f[0] in ("eq", "in") and f[1] == "note_id" and (f[2] == nid or nid in (f[2] or ()))
               for f in x["filters"]) and x["op"] == "update":
            return True
    return False


def _ingested_fixture():
    """n2 当初对不上、补录了(ingested); 后来写作台里有了一版和它现在的正文逐字一样的稿(v3)。"""
    notes = [T._note("n2", "上周发的那篇", T.BODY_NEW)]
    c = D._tv(notes)
    core.tv_sync(c, TV)
    assert D._link(c, "n2")["match_kind"] == "ingested"
    D._add_version(c, "v3", "i3", "上周发的那篇", T.BODY_NEW)
    _age(c, "n2")
    return c, notes


# ── 什么算改指(D-173 第 1 条) ─────────────────────────────────────────────────────────────

def test_repoint_times_follows_d173_rule_one():
    utc = timezone.utc
    rows = [
        _audit("a"),                                                           # 是
        _audit("a", "2026-10-05T00:00:00", old=URL_B, new=URL_A),               # 同一篇再改一次: 取最后一次
        _audit("ws", old=URL_A + " ", new="\t" + URL_A + "\r\n"),                # 只差首尾空白: 不是
        _audit("noacct", acct=None),                                             # 只换链接没换账号: 不是
        _audit("empty_old", old="   "),                                          # 有一边是空的: 不是
        _audit("null_new", new=None),
        _audit("same", new=URL_A),
    ]
    got = tvlink.repoint_times(rows)
    assert got == {"a": datetime(2026, 10, 5, tzinfo=utc)}
    # occurred_at 不带时区, 按 UTC 读(库的 TimeZone 是 UTC): 按北京时间读会早 8 小时, 改指之后 5 小时写的对照就被挑进来
    assert tvlink.repoint_times([_audit("b", "2026-10-30T09:00:00")])["b"] == datetime(2026, 10, 30, 9, tzinfo=utc)
    assert tvlink.repoint_times(None) == {} and tvlink.repoint_times([{"row_id": "x"}]) == {}


def test_store_reads_only_the_two_columns_by_note_in_chunks():
    c = T._client([])
    c.rows["truth_vault.audit_log"] = [_audit("n7"), dict(_audit("n8"), table_name="comments")]
    ids = [f"n{i}" for i in range(250)]
    rows = store.tv_repoint_rows(c, ids)
    assert [r["row_id"] for r in rows] == ["n7"]
    reads = [x for x in c.calls if x["table"] == "truth_vault.audit_log"]
    chunks = {next(v for k, col, v in x["filters"] if k == "in") for x in reads}
    assert len(chunks) == 3, "每次 100 篇(有行的那一块按空页收工, 多读一次)"
    for x in reads:
        assert x["cols"] == store.TV_REPOINT_COLS
        f = set((k, col) for k, col, *_ in x["filters"])
        assert {("eq", "schema_name"), ("eq", "table_name"), ("eq", "operation"), ("in", "row_id"),
                ("isnot", "changed_cols->publish_url"), ("isnot", "changed_cols->account_id")} <= f
        assert max(len(v) for k, col, v in x["filters"] if k == "in") <= store.TV_REPOINT_CHUNK
    # 不取正文的前后值: select 里 changed_cols 只出现在这两个键上
    assert store.TV_REPOINT_COLS.count("changed_cols") == 2
    assert "changed_cols->publish_url" in store.TV_REPOINT_COLS and "changed_cols->account_id" in store.TV_REPOINT_COLS


# ── 挑哪几条 ──────────────────────────────────────────────────────────────────────────────

def test_an_ingested_link_whose_text_now_matches_a_desk_version_moves_on_apply():
    c, _ = _ingested_fixture()
    base = core.tv_sync(c, TV)                                       # 不开: 补录的是终态, 不重对
    assert D._link(c, "n2")["match_kind"] == "ingested" and "repoint_mode" not in base["drift"]
    _age(c, "n2", repoint=False)

    out = core.tv_sync(c, TV, recheck_repointed="apply")
    l = D._link(c, "n2")
    assert (l["match_kind"], l["version_id"], l["item_id"]) == ("body_exact", "v3", "i3")
    assert l["candidates"][0]["note"].startswith("AU-F02b ") and "原来 ingested" in l["candidates"][0]["note"]
    dr = out["drift"]
    assert (dr["repoint_selected"], dr["repoint_moved"], dr["repoint_kept"], dr["relinked"]) == (1, 1, 0, 1)
    assert out["counts"]["body_exact"] == 1
    # 挪了之后对照的 updated_at 是这晚: 下一次再开也不会再选上它
    again = core.tv_sync(c, TV, recheck_repointed="apply")
    assert again["drift"]["repoint_selected"] == 0 and D._link(c, "n2")["version_id"] == "v3"


def test_an_ingested_move_to_an_older_version_links_directly_even_when_snapshots_are_unreadable(monkeypatch):
    """重对出的是 item 存过的另一版(不是 best): 平时这种要先进补录名单让查重底稿看一遍(older_wait)。改指重对挪补录的不走那一步 ——
    底稿这晚一时读不出时, 补录名单里的一律记 unmatched 明晚再对, 那样补录的对照就丢了它的版本。"""
    notes = [T._note("n2", "上周发的那篇", T.BODY_NEW)]
    c = D._tv(notes)
    core.tv_sync(c, TV)
    later = "后来改成了另一篇: 讲的是周末去爬山, 半山腰下了雨, 躲在凉亭里和陌生人分了一包饼干。" * 2
    c.rows["items"].append({"id": "i4", "batch_id": "b1", "best_version_id": "v4b", "created_at": T._iso(0),
                            "user_id": T.ME, "status": "pending", "batches": {"project_id": P1},
                            "versions": [{"id": "v4a", "title": "上周发的那篇", "body": T.BODY_NEW,
                                          "version_num": 1, "created_at": T._iso(0)},
                                         {"id": "v4b", "title": "爬山那天", "body": later,
                                          "version_num": 2, "created_at": T._iso(1)}]})
    _age(c, "n2")

    def _flaky(*a, **k):
        raise RuntimeError("connection reset by peer")
    monkeypatch.setattr(store, "pending_draft_snapshots", _flaky)
    out = core.tv_sync(c, TV, recheck_repointed="apply")
    l = D._link(c, "n2")
    assert (l["match_kind"], l["version_id"], l["item_id"]) == ("body_exact", "v4a", "i4")
    assert out["older_version"] == 1 and out["drift"]["repoint_moved"] == 1


def test_an_ingested_link_with_no_desk_match_is_not_rewritten():
    notes = [T._note("n2", "上周发的那篇", T.BODY_NEW)]
    c = D._tv(notes)
    core.tv_sync(c, TV)
    _age(c, "n2")
    before = dict(D._link(c, "n2"))
    versions = len(c.rows["versions"])
    mark = len(c.calls)
    out = core.tv_sync(c, TV, recheck_repointed="apply")
    assert out["drift"]["repoint_selected"] == 1 and out["drift"]["repoint_kept"] == 1
    assert out["drift"]["repoint_moved"] == 0
    assert not _upserted(c, "n2", mark), "对不上写作台的版本: 一行都不写(不重记、不重新补录)"
    assert D._link(c, "n2") == before and len(c.rows["versions"]) == versions


def test_a_link_written_after_its_repoint_is_not_selected():
    c, _ = _ingested_fixture()
    D._link(c, "n2")["updated_at"] = AFTER_RP
    out = core.tv_sync(c, TV, recheck_repointed="apply")
    assert out["drift"]["repoint_selected"] == 0 and D._link(c, "n2")["match_kind"] == "ingested"
    D._link(c, "n2")["updated_at"] = RP_AT + "+00:00"              # 正好同一刻: 不算之前
    assert core.tv_sync(c, TV, recheck_repointed="apply")["drift"]["repoint_selected"] == 0
    # 补录的只看 updated_at(补录的不回填、也不补 lag): 留着一个早于改指的回填标记(tv-resolve 改成补录时不清它)也不挑
    D._link(c, "n2").update(updated_at=AFTER_RP, synced_to_tv_at=OLD_UPD)
    assert core.tv_sync(c, TV, recheck_repointed="apply")["drift"]["repoint_selected"] == 0


def _content_fixture(*, pin_note=None):
    """n1 的正文是 v1 的(BODY_A), 对照却连在 v2 上(body_exact, 改指之前按旧帖配的), 我们把 v2 写回过 TV, 指纹是现在的 ——
    平时的同步只记 already_linked。"""
    notes = [T._note("n1", "秋招投了六十份简历没回音", T.BODY_A,
                     source_autowriter_version_id="v2", source_autowriter_item_id="i2")]
    fp_now = tvlink.text_fp(tvlink.Note.from_row(notes[0]))
    link = {"note_id": "n1", "tv_project_id": TV, "project_id": P1, "version_id": "v2", "item_id": "i2",
            "match_kind": "body_exact", "score": 1.0, "lag_days": 2,
            "candidates": [{"note": pin_note}] if pin_note else None, "updated_at": OLD_UPD,
            "tv_text_fp": fp_now, "synced_to_tv_at": OLD_UPD}
    c = D._tv(notes, links=[link])
    c.rows["truth_vault.audit_log"] = [_audit("n1")]
    out = core.tv_sync(c, TV, write_tv=True)                         # 不开: 字没变, 不重对
    assert out["counts"]["already_linked"] == 1 and D._link(c, "n1")["version_id"] == "v2"
    return c, notes


def test_a_content_link_with_our_tv_lineage_is_deferred_without_write_tv():
    c, notes = _content_fixture()
    out = core.tv_sync(c, TV, recheck_repointed="apply")
    assert D._link(c, "n1")["version_id"] == "v2" and D._lineage(notes, "n1") == ("v2", "i2")
    assert out["drift"]["deferred"] == 1 and out["drift"]["repoint_moved"] == 0 and not c.tv_calls["clear"]


def test_a_content_link_with_our_tv_lineage_is_cleared_then_moved_with_write_tv():
    c, notes = _content_fixture()
    out = core.tv_sync(c, TV, recheck_repointed="apply", write_tv=True)
    assert c.tv_calls["clear"] and c.tv_calls["clear"][0][0]["version_id"] == "v2", "先撤回我们写的旧血缘"
    l = D._link(c, "n1")
    assert (l["match_kind"], l["version_id"]) == ("body_exact", "v1")
    assert l["candidates"][0]["note"].startswith("AU-F02b ") and "原来 body_exact v2" in l["candidates"][0]["note"]
    assert D._lineage(notes, "n1") == ("v1", "i1"), "撤回之后按新对照回填"
    assert (out["drift"]["repoint_moved"], out["drift"]["tv_cleared"]) == (1, 1)
    # 挪了之后 updated_at 是这晚、回填标记也是这晚: 下一次再开不会再选上它
    again = core.tv_sync(c, TV, recheck_repointed="apply", write_tv=True)
    assert again["drift"]["repoint_selected"] == 0 and D._link(c, "n1")["version_id"] == "v1"


def test_a_decision_pinned_link_is_untouched():
    c, notes = _content_fixture(pin_note="D-129: 人定的, 别动")
    out = core.tv_sync(c, TV, recheck_repointed="apply", write_tv=True)
    assert out["drift"]["repoint_selected"] == 0
    assert D._link(c, "n1")["version_id"] == "v2" and not c.tv_calls["clear"]
    c2, _ = _content_fixture(pin_note="人工判定: 就是这一版")
    assert core.tv_sync(c2, TV, recheck_repointed="apply", write_tv=True)["drift"]["repoint_selected"] == 0


# ── dry / 每晚上限 / 读不到 ─────────────────────────────────────────────────────────────────

def test_dry_lists_what_would_move_and_writes_exactly_what_an_off_night_writes():
    c_off, _ = _ingested_fixture()
    mark = len(c_off.calls)
    off = core.tv_sync(c_off, TV)
    c, _ = _ingested_fixture()
    mark_dry = len(c.calls)
    out = core.tv_sync(c, TV, recheck_repointed="dry")
    assert _writes(c, mark_dry) == _writes(c_off, mark), "dry 不因重对多写一行"
    assert not _upserted(c, "n2", mark_dry) and D._link(c, "n2")["match_kind"] == "ingested"
    dr = out["drift"]
    assert (dr["repoint_selected"], dr["repoint_would_move"], dr["repoint_moved"], dr["relinked"]) == (1, 1, 0, 0)
    smp = [s for s in dr["samples"] if "AU-F02b 预演" in s["why"]]
    assert [(s["note_id"], s["old_kind"], s["new_kind"], s["new_version"]) for s in smp] == [
        ("n2", "ingested", "body_exact", "v3")]
    assert out["counts"] == off["counts"]


def _many(count):
    """``count`` 条补录的对照(m1…), 每条后来都有一版逐字一样的稿(w1…), 都在改指之前配上。"""
    bodies = [f"第{k}号: " + ("这一篇讲的是第%d次去菜市场, 摊主记得我上次买过的青菜, 主动多给了一把葱。" % k) * 2
              for k in range(1, count + 1)]
    notes = [T._note(f"m{k}", f"菜市场第{k}次", b) for k, b in enumerate(bodies, 1)]
    links = []
    for n in notes:
        fp_now = tvlink.text_fp(tvlink.Note.from_row(n))
        links.append({"note_id": n["note_id"], "tv_project_id": TV, "project_id": P1, "version_id": f"ing-{n['note_id']}",
                      "item_id": None, "match_kind": "ingested", "score": 0.0, "lag_days": None, "candidates": None,
                      "updated_at": OLD_UPD, "tv_text_fp": fp_now, "synced_to_tv_at": None})
    c = D._tv(notes, links=links)
    for k, (n, b) in enumerate(zip(notes, bodies), 1):
        D._add_version(c, f"w{k}", f"j{k}", f"菜市场第{k}次", b)
        c.rows.setdefault("truth_vault.audit_log", []).append(_audit(n["note_id"]))
    return c


def _six():
    return _many(6)


def test_the_nightly_relink_cap_holds_for_repoint_moves(monkeypatch):
    c = _six()
    out = core.tv_sync(c, TV, recheck_repointed="apply")
    assert out["drift"]["repoint_selected"] == 6 and out["drift"]["over_cap"] == 6
    assert out["drift"]["repoint_moved"] == 0
    assert all(l["match_kind"] == "ingested" for l in c.rows["tv_note_links"]), "超了一条都不挪"
    monkeypatch.setenv("TV_SYNC_RELINK_MAX", "6")
    out = core.tv_sync(c, TV, recheck_repointed="apply")
    assert out["drift"]["repoint_moved"] == 6
    assert sorted(l["version_id"] for l in c.rows["tv_note_links"]) == [f"w{k}" for k in range(1, 7)]


def _result_without_repoint(out: dict) -> dict:
    out = dict(out, drift={k: v for k, v in out["drift"].items() if not k.startswith("repoint_")})
    out["gate"] = {k: v for k, v in (out.get("gate") or {}).items() if k != "elapsed_s"}
    return out


def test_an_unreadable_audit_log_skips_the_recheck_and_leaves_the_night_as_it_was(capsys, monkeypatch):
    c_off, _ = _ingested_fixture()
    off = core.tv_sync(c_off, TV)
    c, _ = _ingested_fixture()
    c.missing_columns = {"truth_vault.audit_log": {"row_id"}}       # 读挂(真库: 权限 / 视图没有等)
    out = core.tv_sync(c, TV, recheck_repointed="apply")
    assert out["drift"]["repoint_read_error"] and out["drift"]["repoint_selected"] == 0
    assert D._link(c, "n2")["match_kind"] == "ingested"
    assert _result_without_repoint(out) == _result_without_repoint(off)
    # 命令行 apply: 记一行 ⚠️、退出码 1, 别的照常出
    monkeypatch.setattr(core, "sb", lambda: c)
    rc = cli.main(["tv-sync", "--tv-project", TV, "--recheck-repointed", "apply"])
    text = capsys.readouterr().out
    assert rc == 1 and "改指重对(AU-F02b, apply)没做" in text and "写作台版本" in text
    # 默认的 dry 每晚都读: 读挂了只记一行 ⚠️、退出码 0 —— 一直读不到的原因不该让每晚的 cron 都红
    rc = cli.main(["tv-sync", "--tv-project", TV])
    text = capsys.readouterr().out
    assert rc == 0 and "改指重对(AU-F02b, dry)没做" in text and f"{cli.TV_REPOINT_ENV}=off" in text


# ── 备注不钉死 / 回流闸 / 不开不读 ────────────────────────────────────────────────────────────

def test_the_repoint_note_does_not_pin_the_link():
    note = core.TV_REPOINT_NOTE.format(day="2026-12-08", kind="body_exact", v8="abcdef12")
    assert not core._PIN_RE.search(note)
    c, _ = _ingested_fixture()
    core.tv_sync(c, TV, recheck_repointed="apply")
    l = D._link(c, "n2")
    assert l["match_kind"] == "body_exact" and not core._pinned(l) and not core._decision_pinned(l)


@pytest.fixture
def _gate_night(monkeypatch):
    night = [T.T0 + timedelta(days=10)]
    monkeypatch.setattr(core, "_gate_now", lambda: night[0])
    return night


def test_a_moved_link_is_rejudged_by_the_gate_even_when_older_than_the_window(_gate_night):
    from tests import test_tv_sync_gate as G
    notes = [T._note("n2", "上周发的那篇", T.BODY_NEW)]
    c = G._tv(notes)
    core.tv_sync(c, TV)
    assert G._gate(c)["n2"][:2] == ("elsewhere", "pass")
    _gate_night[0] = T.T0 + timedelta(days=200)                       # 发布早于 60 天, 结论是 pass: 平时不在范围里
    assert core.tv_sync(c, TV)["gate"]["judged"] == 0
    D._add_version(c, "v3", "i3", "上周发的那篇", T.BODY_NEW)
    D._link(c, "n2")["updated_at"] = OLD_UPD
    c.rows["truth_vault.audit_log"] = [_audit("n2")]
    out = core.tv_sync(c, TV, recheck_repointed="apply")
    assert D._link(c, "n2")["version_id"] == "v3"
    assert out["gate"]["judged"] == 1 and G._gate(c)["n2"][0] == "desk", "来源变了, 这晚就重判"


def test_a_moved_link_whose_gate_step_failed_is_rejudged_on_later_nights(_gate_night, monkeypatch):
    """挪的那晚回流闸这一步出错: 对照已经挪了, 结论还是挪之前的。之后几晚改指重对不再挑它(对照写在改指之后), 发布也早于
    60 天 —— 靠存着的来源和对照对不上(_gate_origin_stale)接着进范围, 判成了就不再进(codex review on aw#197)。"""
    from tests import test_tv_sync_gate as G
    notes = [T._note("n2", "上周发的那篇", T.BODY_NEW)]
    c = G._tv(notes)
    core.tv_sync(c, TV)
    assert G._gate(c)["n2"][:2] == ("elsewhere", "pass")
    _gate_night[0] = T.T0 + timedelta(days=200)
    D._add_version(c, "v3", "i3", "上周发的那篇", T.BODY_NEW)
    D._link(c, "n2")["updated_at"] = OLD_UPD
    c.rows["truth_vault.audit_log"] = [_audit("n2")]
    real = core._tv_gate

    def boom(*a, **k):
        raise RuntimeError("这晚读不到答案")
    monkeypatch.setattr(core, "_tv_gate", boom)
    out = core.tv_sync(c, TV, recheck_repointed="apply")
    assert D._link(c, "n2")["version_id"] == "v3" and out["gate"]["error"]
    assert G._gate(c)["n2"][:2] == ("elsewhere", "pass"), "回流闸这晚没跑成: 结论还是挪之前的"
    monkeypatch.setattr(core, "_tv_gate", real)
    D._link(c, "n2")["updated_at"] = "2099-01-01T00:00:00+00:00"   # 库里挪的那次写在改指之后: 改指重对不再挑它
    out = core.tv_sync(c, TV, recheck_repointed="apply")
    assert out["drift"]["repoint_selected"] == 0
    assert out["gate"]["judged"] == 1 and G._gate(c)["n2"][0] == "desk", "下一晚接着重判"
    assert core.tv_sync(c, TV)["gate"]["judged"] == 0, "判成了, 不再每晚进范围"


def test_gate_origin_stale_only_flags_a_source_the_link_can_no_longer_have():
    P = core.postgate
    desk = {"match_kind": "body_exact", "version_id": "v1", "score": 0.9, "lag_days": 1, "gate": "pass"}
    assert not core._gate_origin_stale({**desk, "origin": "desk"})
    assert core._gate_origin_stale({**desk, "origin": "elsewhere"})
    assert core._gate_origin_stale({**desk, "lag_days": -2, "origin": "desk"}), "lag 补成负的: copied_back"
    assert not core._gate_origin_stale({**desk, "origin": "elsewhere", "gate": None}), "没判过的本来就在范围里"
    miss = {"match_kind": "unmatched", "version_id": None, "score": 0.05, "gate": "fail"}
    for o in (P.ORIGIN_ELSEWHERE, P.ORIGIN_UNCLEAR):
        assert not core._gate_origin_stale({**miss, "origin": o}), "对不上的来源还看重合: 不凭 score 单独判"
    for o in (P.ORIGIN_DESK, P.ORIGIN_DESK_EDITED, P.ORIGIN_COPIED_BACK):
        assert core._gate_origin_stale({**miss, "origin": o})
    assert core._gate_origin_stale({"match_kind": "ambiguous", "origin": "desk", "gate": "pass"})
    assert not core._gate_origin_stale({"match_kind": "ambiguous", "origin": "unclear", "gate": "pass"})


def test_off_reads_no_audit_log_and_the_cli_defaults_to_dry(monkeypatch, capsys):
    c, _ = _ingested_fixture()
    mark = len(c.calls)
    core.tv_sync(c, TV)
    assert _audit_reads(c, mark) == 0, "不带 recheck_repointed: 一行 audit_log 都不读"
    monkeypatch.setattr(core, "sb", lambda: c)

    monkeypatch.setenv(cli.TV_REPOINT_ENV, "off")
    mark = len(c.calls)
    assert cli.main(["tv-sync", "--tv-project", TV]) == 0
    assert _audit_reads(c, mark) == 0

    monkeypatch.delenv(cli.TV_REPOINT_ENV)                           # 什么都不设: dry, 只报不挪
    capsys.readouterr()
    mark = len(c.calls)
    assert cli.main(["tv-sync", "--tv-project", TV]) == 0
    text = capsys.readouterr().out
    assert _audit_reads(c, mark) > 0 and not _upserted(c, "n2", mark)
    assert "改指重对(AU-F02b, 预演, 一条都不挪): 改指之前配上的对照 1 条, 会挪 1, 不挪 0" in text
    assert "AU-F02b 预演" in text and D._link(c, "n2")["match_kind"] == "ingested"

    monkeypatch.setenv(cli.TV_REPOINT_ENV, "apply")
    assert cli.main(["tv-sync", "--tv-project", TV, "--recheck-repointed", "dry"]) == 0, "命令行比环境变量优先"
    assert D._link(c, "n2")["match_kind"] == "ingested"
    assert cli.main(["tv-sync", "--tv-project", TV]) == 0
    assert D._link(c, "n2")["version_id"] == "v3"

    monkeypatch.setenv(cli.TV_REPOINT_ENV, "yes-please")             # 认不出: 按 dry, 提示一句
    capsys.readouterr()
    cli.main(["tv-sync", "--tv-project", TV])
    assert "认不出" in capsys.readouterr().out


def test_an_unknown_mode_is_refused():
    with pytest.raises(ValueError):
        core.tv_sync(T._client([]), TV, recheck_repointed="yes")


# ── 审稿那一轮补的(12-01): 挡住写错的那几道闸, 每条都有一个变异只有它抓得到 ──────────────────────────────────────

def test_a_lag_fill_after_the_repoint_does_not_hide_a_content_link():
    """补 lag(store.tv_links_set_lag)只改 lag_days 也推 updated_at, 不重对。12-01 TUGE 那条 title_exact 就是这样: 改指之后
    5 个多小时补了 lag, 光看 updated_at 就挑不出来了。回填标记 synced_to_tv_at 还早于改指 = 改指之后没重写过, 照样挑。"""
    c, notes = _content_fixture()
    D._link(c, "n1")["lag_days"] = None
    core.tv_sync(c, TV, write_tv=True)                               # 不开: 补了 lag, 没重对
    l = D._link(c, "n1")
    assert l["lag_days"] is not None and l["version_id"] == "v2" and l["synced_to_tv_at"] == OLD_UPD
    assert tvlink._as_dt(l["updated_at"]) > tvlink._as_dt(RP_AT), "补 lag 把 updated_at 推到了改指之后"
    out = core.tv_sync(c, TV, recheck_repointed="dry", write_tv=True)
    assert (out["drift"]["repoint_selected"], out["drift"]["repoint_would_move"]) == (1, 1)
    # 改指之后 tv_sync 真重写过这一行: 回填标记清空(没回填)或是那一晚(回填了), 都不再挑
    for synced in (AFTER_RP, None):
        D._link(c, "n1")["synced_to_tv_at"] = synced
        assert core.tv_sync(c, TV, recheck_repointed="dry")["drift"]["repoint_selected"] == 0


def _failing_clear(monkeypatch, *, commit=False):
    """撤回 RPC 抛错; commit=True: 库里真清了、客户端才超时(提交了却报错)。"""
    real = store.tv_clear_lineage

    def boom(client, links):
        if commit:
            real(client, links)
        raise RuntimeError("synthetic: clear lineage timed out")
    monkeypatch.setattr(store, "tv_clear_lineage", boom)
    return real


def test_a_failed_clear_keeps_a_link_picked_by_its_sync_mark_eligible(monkeypatch):
    """补过 lag(updated_at 晚于改指)、只靠回填标记挑出来的按内容对照: apply + --write-tv 那晚撤回失败, 回填标记不能先被清掉,
    不然明晚两个条件都不成立, 字又没变, 它就一直连在错的那版上(codex review on aw#197)。"""
    c, notes = _content_fixture()
    D._link(c, "n1")["updated_at"] = AFTER_RP
    real = _failing_clear(monkeypatch)
    out = core.tv_sync(c, TV, recheck_repointed="apply", write_tv=True)
    assert out["drift"]["clear_error"] and out["drift"]["deferred"] == 1 and out["drift"]["repoint_moved"] == 0
    l = D._link(c, "n1")
    assert (l["version_id"], l["synced_to_tv_at"]) == ("v2", OLD_UPD), "没挪成: 回填标记原样留着"
    monkeypatch.setattr(store, "tv_clear_lineage", real)
    dry = core.tv_sync(c, TV, recheck_repointed="dry", write_tv=True)
    assert (dry["drift"]["repoint_selected"], dry["drift"]["repoint_would_move"]) == (1, 1), "dry 那晚还挑得出来"
    assert D._link(c, "n1")["synced_to_tv_at"] == OLD_UPD
    out = core.tv_sync(c, TV, recheck_repointed="apply", write_tv=True)
    assert out["drift"]["repoint_moved"] == 1 and D._link(c, "n1")["version_id"] == "v1"
    assert D._lineage(notes, "n1") == ("v1", "i1")
    # 靠 updated_at 挑出来的(没补过 lag)照旧先标没回填(W-34 的做法不变), 明晚照样挑得出来
    c2, _ = _content_fixture()
    _failing_clear(monkeypatch)
    core.tv_sync(c2, TV, recheck_repointed="apply", write_tv=True)
    assert D._link(c2, "n1")["synced_to_tv_at"] is None and D._link(c2, "n1")["version_id"] == "v2"
    monkeypatch.setattr(store, "tv_clear_lineage", real)
    assert core.tv_sync(c2, TV, recheck_repointed="dry")["drift"]["repoint_selected"] == 1


def test_a_clear_that_committed_but_errored_is_moved_on_the_next_apply_night(monkeypatch):
    """撤回在库里提交了、客户端却报错: TV 那两列空了, 对照没挪。回填标记还在, 中间 dry 那晚不把错的那版回填回 TV; 下一个 apply
    夜还挑得出来, TV 里已经没有我们写的血缘, 不用再撤, 直接挪到对的那版、回填。"""
    c, notes = _content_fixture()
    D._link(c, "n1")["updated_at"] = AFTER_RP
    real = _failing_clear(monkeypatch, commit=True)
    core.tv_sync(c, TV, recheck_repointed="apply", write_tv=True)
    assert D._lineage(notes, "n1") == (None, None) and D._link(c, "n1")["version_id"] == "v2"
    monkeypatch.setattr(store, "tv_clear_lineage", real)
    core.tv_sync(c, TV, recheck_repointed="dry", write_tv=True)
    assert D._lineage(notes, "n1") == (None, None), "dry 那晚不回填错的那版"
    out = core.tv_sync(c, TV, recheck_repointed="apply", write_tv=True)
    assert (out["drift"]["repoint_selected"], out["drift"]["repoint_moved"]) == (1, 1)
    assert D._link(c, "n1")["version_id"] == "v1" and D._lineage(notes, "n1") == ("v1", "i1")


def test_a_dry_night_does_not_fill_lag_on_a_selected_link_so_apply_still_finds_it():
    """回填标记是空的(没回填过)、lag 也是空的按内容对照: dry 那晚要是补了 lag, updated_at 就推到改指之后, apply 那晚再也挑不出它
    (codex review on aw#197)。挑出来、这晚没定下来的不补 lag; 挪了的照常补。"""
    c, notes = _content_fixture()
    l = D._link(c, "n1")
    l.update(lag_days=None, synced_to_tv_at=None)
    notes[0].update(source_autowriter_version_id=None, source_autowriter_item_id=None)   # TV 里没有我们写的血缘
    out = core.tv_sync(c, TV, recheck_repointed="dry")
    assert (out["drift"]["repoint_selected"], out["drift"]["repoint_would_move"]) == (1, 1)
    assert D._link(c, "n1")["lag_days"] is None and D._link(c, "n1")["updated_at"] == OLD_UPD, "没定下来: 这晚不补 lag"
    out = core.tv_sync(c, TV, recheck_repointed="apply")
    assert (out["drift"]["repoint_selected"], out["drift"]["repoint_moved"]) == (1, 1)
    assert D._link(c, "n1")["version_id"] == "v1"
    # 不开的晚上照旧补(和以前一样)
    c2, notes2 = _content_fixture()
    D._link(c2, "n1").update(lag_days=None, synced_to_tv_at=None)
    core.tv_sync(c2, TV)
    assert D._link(c2, "n1")["lag_days"] is not None


def _saved_after_publication(c, vid, days=5):
    """把 ``vid`` 那一版的保存时间挪到发布之后(_note 默认 T0+2 发布): lag 算出来是负的, 是发了以后抄回来的那版。"""
    for v in c.rows["versions"]:
        if v["id"] == vid:
            v["created_at"] = T._iso(days)
    for it in c.rows["items"]:
        for v in it.get("versions") or ():
            if v["id"] == vid:
                v["created_at"] = T._iso(days)


@pytest.mark.parametrize("mode", [None, "dry"])
def test_a_held_link_still_counts_its_lag_when_deciding_whether_to_write_an_edit_diff(mode):
    """dry 那晚挑出来、没定下来的不往库里补 lag(见上一条), 但算差异时照样按现在算出的 lag 判(codex review on aw#197):
    连着的那版是发布之后才存的(lag < 0), 不该当「人在发布前改了什么」写一条差异 —— 和不开的晚上一样。"""
    rows = {}
    for m in (mode, None):
        c, notes = _content_fixture()
        D._link(c, "n1").update(lag_days=None, synced_to_tv_at=None)
        notes[0].update(source_autowriter_version_id=None, source_autowriter_item_id=None)
        _saved_after_publication(c, "v2")
        core.tv_sync(c, TV, recheck_repointed=m) if m else core.tv_sync(c, TV)
        rows[m] = (D._diff(c, "n1"), dict(D._link(c, "n1")))
    diff, link = rows[mode]
    # 固件头一晚按 lag 2 写过一条差异; 这晚算出 lag < 0, 要降回旧口径(diff_rev 0), 不能按当前口径留着 / 重写
    assert diff is None or int(diff.get("diff_rev") or 0) < tvlink.DIFF_REV, "发布之后才存的那版不算差异"
    key = lambda d: None if d is None else (d.get("version_id"), int(d.get("diff_rev") or 0))
    assert key(rows[mode][0]) == key(rows[None][0]), "和不开的晚上一样"
    if mode == "dry":
        assert link["lag_days"] is None and link["updated_at"] == OLD_UPD, "没定下来的照旧不往库里补 lag"
    else:
        assert link["lag_days"] is not None and link["lag_days"] < 0


def test_an_apply_night_fills_lag_on_a_link_it_rechecked_and_kept():
    """apply 重对过、还对回原来那版(定了不挪)的: 照常补 lag, 补了以后就不再挑它。"""
    notes = [T._note("n1", "秋招投了六十份简历没回音", T.BODY_A)]
    link = {"note_id": "n1", "tv_project_id": TV, "project_id": P1, "version_id": "v1", "item_id": "i1",
            "match_kind": "body_exact", "score": 1.0, "lag_days": None, "candidates": None, "updated_at": OLD_UPD,
            "tv_text_fp": tvlink.text_fp(tvlink.Note.from_row(notes[0])), "synced_to_tv_at": None}
    c = D._tv(notes, links=[link])
    c.rows["truth_vault.audit_log"] = [_audit("n1")]
    out = core.tv_sync(c, TV, recheck_repointed="apply")
    assert (out["drift"]["repoint_selected"], out["drift"]["repoint_kept"], out["drift"]["repoint_moved"]) == (1, 1, 0)
    assert D._link(c, "n1")["lag_days"] is not None and D._link(c, "n1")["version_id"] == "v1"
    assert core.tv_sync(c, TV, recheck_repointed="apply")["drift"]["repoint_selected"] == 0


def test_dry_never_lets_the_recheck_text_reach_the_normal_relink_paths(monkeypatch):
    """改指重对多取的旧版正文只给重对自己用: 选上的 title_exact、那一版不在索引里、存着的分数够、字没变 —— 不开的晚上不取那一版、
    不重对; dry 取了它算「会挪」, 但平时那几步(F04「只有标题对上」)看不到它, 一行不写(codex review on aw#197)。"""
    monkeypatch.setattr(store, "versions_in_project",
                        lambda sb, pid, ids: {"v-old": {"title": "秋招投了六十份简历没回音", "body": D.BODY_TENNIS}})
    for mode in (None, "dry"):
        c = _outside_index_fixture()
        D._link(c, "n1").update(match_kind="title_exact", score=0.7)
        mark = len(c.calls)
        out = core.tv_sync(c, TV, recheck_repointed=mode)
        assert D._link(c, "n1")["version_id"] == "v-old" and not _upserted(c, "n1", mark), mode
        assert out["drift"]["relinked"] == 0, mode
    assert (out["drift"]["repoint_selected"], out["drift"]["repoint_would_move"]) == (1, 1)
    c = _outside_index_fixture()
    D._link(c, "n1").update(match_kind="title_exact", score=0.7)
    out = core.tv_sync(c, TV, recheck_repointed="apply")
    assert out["drift"]["repoint_moved"] == 1 and D._link(c, "n1")["version_id"] == "v1", "apply 照常挪"


def _outside_index_fixture():
    """n1 的正文是 v1 的(BODY_A, v1 在对照索引里); 对照连着 v-old(fuzzy), 那一版不是哪个 item 的 best、不在索引里。
    字没变(指纹是现在的), 没有我们写回 TV 的血缘。"""
    notes = [T._note("n1", "秋招投了六十份简历没回音", T.BODY_A)]
    fp_now = tvlink.text_fp(tvlink.Note.from_row(notes[0]))
    link = {"note_id": "n1", "tv_project_id": TV, "project_id": P1, "version_id": "v-old", "item_id": "i1",
            "match_kind": "fuzzy", "score": 0.7, "lag_days": 2, "candidates": None, "updated_at": OLD_UPD,
            "tv_text_fp": fp_now, "synced_to_tv_at": OLD_UPD}
    c = D._tv(notes, links=[link])
    c.rows["truth_vault.audit_log"] = [_audit("n1")]
    return c


def test_a_content_link_outside_the_index_moves_only_when_its_old_version_is_read_and_is_another_post(monkeypatch):
    c = _outside_index_fixture()
    # 取不到那一版: 不挪(同 --rematch 的老规矩)
    monkeypatch.setattr(store, "versions_in_project", lambda sb, pid, ids: (_ for _ in ()).throw(RuntimeError("502")))
    out = core.tv_sync(c, TV, recheck_repointed="apply")
    assert (out["drift"]["repoint_selected"], out["drift"]["repoint_kept"], out["drift"]["repoint_moved"]) == (1, 1, 0)
    assert D._link(c, "n1")["version_id"] == "v-old"
    # 取得到、正文还是那一篇(still_same): 不挪
    monkeypatch.setattr(store, "versions_in_project",
                        lambda sb, pid, ids: {"v-old": {"title": "秋招投了六十份", "body": T.BODY_A}})
    out = core.tv_sync(c, TV, recheck_repointed="apply")
    assert out["drift"]["repoint_kept"] == 1 and D._link(c, "n1")["version_id"] == "v-old"
    # 字没变也要取那一版的正文(_linked_versions_outside_index 的 also): 取到了、是另一篇 → 挪到按内容对上的 v1
    monkeypatch.setattr(store, "versions_in_project",
                        lambda sb, pid, ids: {"v-old": {"title": "网球", "body": D.BODY_TENNIS}})
    out = core.tv_sync(c, TV, recheck_repointed="apply")
    l = D._link(c, "n1")
    assert out["drift"]["repoint_moved"] == 1 and (l["match_kind"], l["version_id"]) == ("body_exact", "v1")


def test_a_content_link_still_among_the_ambiguous_candidates_stays():
    notes = [T._note("n1", "秋招投了六十份简历没回音", T.BODY_A)]
    c = D._tv(notes)
    core.tv_sync(c, TV)
    assert D._link(c, "n1")["version_id"] == "v1"
    D._add_version(c, "v1b", "i1b", "秋招投了六十份(副本)", T.BODY_A)    # 同正文的第二版: 重对分不出
    _age(c, "n1")
    out = core.tv_sync(c, TV, recheck_repointed="apply")
    l = D._link(c, "n1")
    assert (l["match_kind"], l["version_id"]) == ("body_exact", "v1"), "分不出的候选里有原来那版: 不能挪成 ambiguous、丢掉版本"
    assert (out["drift"]["repoint_kept"], out["drift"]["repoint_moved"]) == (1, 0)


def test_an_empty_tv_body_keeps_a_content_link_and_our_lineage_on_an_apply_night():
    """飞书一时读空: 主路径有 no_body_kept 兜着, 重对这条路只靠 _repoint_recheck 开头那句。没它的话 apply + --write-tv 那晚
    先撤回我们写回 TV 的血缘, 再把对照写成没版本的 unmatched。"""
    c, notes = _content_fixture()
    notes[0]["raw_content"] = "【标题】秋招投了六十份简历没回音 【正文】"
    out = core.tv_sync(c, TV, recheck_repointed="apply", write_tv=True)
    l = D._link(c, "n1")
    assert (l["match_kind"], l["version_id"]) == ("body_exact", "v2") and D._lineage(notes, "n1") == ("v2", "i2")
    assert (out["drift"]["repoint_kept"], out["drift"]["repoint_moved"]) == (1, 0) and not c.tv_calls["clear"]


def test_a_tv_lineage_link_is_never_selected():
    """TV 自己带的来源(tv_lineage)不是我们配的, 不挑 —— 挑了就会撤回 TV 的血缘、把对照挪走。"""
    notes = [T._note("n1", "秋招投了六十份简历没回音", T.BODY_A,
                     source_autowriter_version_id="v2", source_autowriter_item_id="i2")]
    fp_now = tvlink.text_fp(tvlink.Note.from_row(notes[0]))
    link = {"note_id": "n1", "tv_project_id": TV, "project_id": P1, "version_id": "v2", "item_id": "i2",
            "match_kind": "tv_lineage", "score": None, "lag_days": 2, "candidates": None, "updated_at": OLD_UPD,
            "tv_text_fp": fp_now, "synced_to_tv_at": OLD_UPD}
    c = D._tv(notes, links=[link])
    c.rows["truth_vault.audit_log"] = [_audit("n1")]
    out = core.tv_sync(c, TV, recheck_repointed="apply", write_tv=True)
    assert out["drift"]["repoint_selected"] == 0 and not c.tv_calls["clear"]
    assert D._link(c, "n1")["version_id"] == "v2" and D._lineage(notes, "n1") == ("v2", "i2")


def test_an_unreadable_updated_at_skips_the_recheck(monkeypatch):
    c, _ = _ingested_fixture()
    monkeypatch.setattr(store, "tv_links_updated_at", lambda sb, ids: None)
    out = core.tv_sync(c, TV, recheck_repointed="apply")
    assert "updated_at" in (out["drift"]["repoint_read_error"] or "") and out["drift"]["repoint_selected"] == 0
    assert D._link(c, "n2")["match_kind"] == "ingested"


def test_an_unrecognized_env_value_writes_nothing(monkeypatch, capsys):
    c, _ = _ingested_fixture()
    monkeypatch.setattr(core, "sb", lambda: c)
    monkeypatch.setenv(cli.TV_REPOINT_ENV, "yes-please")
    mark = len(c.calls)
    assert cli.main(["tv-sync", "--tv-project", TV]) == 0
    text = capsys.readouterr().out
    assert "认不出" in text and "预演, 一条都不挪" in text
    assert not _upserted(c, "n2", mark) and D._link(c, "n2")["match_kind"] == "ingested"


def test_a_dry_night_lists_every_would_move_link_and_warns_when_apply_would_hit_the_cap(monkeypatch, capsys):
    c = _many(12)
    monkeypatch.setattr(core, "sb", lambda: c)
    assert cli.main(["tv-sync", "--tv-project", TV]) == 0
    text = capsys.readouterr().out
    assert "改指之前配上的对照 12 条, 会挪 12, 不挪 0" in text
    shown = [ln for ln in text.splitlines() if ln.lstrip().startswith("↻") and "AU-F02b 预演" in ln]
    assert len(shown) == 12, "预演全列(平时只列 10 条)"
    assert "超过每晚上限 5" in text and "TV_SYNC_RELINK_MAX" in text
    assert all(l["match_kind"] == "ingested" for l in c.rows["tv_note_links"])


@pytest.mark.parametrize("mode", [None, "dry", "apply"])
def test_f07_still_runs_for_ingested_links_queued_but_not_moved(mode):
    """apply 那晚超了每晚上限, 排进来的补录对照一条都没挪: F07(补录的帖改过字, 改后的字记进指纹库)照不开那晚一样做。"""
    c = _six()
    D._link(c, "m1")["tv_text_fp"] = "stale-fp"
    out = core.tv_sync(c, TV, recheck_repointed=mode)
    assert out["drift"]["over_cap"] == (6 if mode == "apply" else 0)
    assert out["drift"]["ingested_text_changed"] == 1
    assert D._link(c, "m1")["tv_text_fp"] != "stale-fp", "改后的字记上了才记指纹"
    assert all(l["match_kind"] == "ingested" for l in c.rows["tv_note_links"])
