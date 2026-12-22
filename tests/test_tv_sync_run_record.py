"""每晚对稿那一趟(``tv-sync --all``)跑没跑、成没成, 库里留一行(2026-12-22, cli._tv_sync_logged)。

原来只有 cron 服务的日志, Railway 只留 7 天: 哪晚没跑、哪个项目炸了, 没人盯着日志就没人知道。这里钉的是:

  · 开跑先记一行 running, 跑完把同一行改成结局 —— 中途被杀的那晚留着 running;
  · ok / partial / failed 分得开, 炸了的项目带异常类型, 有一步没做成的项目点名; 异常原文不进库;
  · 留痕写不进去不影响同步, 退出码不变; 开跑没记上的, 收尾时补一行;
  · 只记 --all 的真同步: 预演、只跑一个项目、补分数的不记。

项目名、标题都是合成的。
"""

from __future__ import annotations

import pytest

from deskcore import cli, core, store
from tests.test_tv_sync import NOTES, TV, _client

NIL = "00000000-0000-0000-0000-000000000000"
SECRET = "Failing row contains (一整行稿子)"


@pytest.fixture
def fake(monkeypatch):
    c = _client(NOTES)
    monkeypatch.setattr(core, "sb", lambda: c)
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)
    monkeypatch.delenv("RAILWAY_SERVICE_ID", raising=False)
    return c


def _runs(c) -> list[dict]:
    return [r for r in c.rows.get("batch_metrics", []) if (r.get("meta") or {}).get("mode") == "tv_sync_run"]


def test_a_good_night_is_one_row_that_starts_as_running(fake, monkeypatch):
    seen = []
    real = core.tv_sync

    def spy(*a, **k):
        seen.append([r["meta"]["status"] for r in _runs(fake)])
        return real(*a, **k)
    monkeypatch.setattr(core, "tv_sync", spy)
    monkeypatch.setenv("RAILWAY_SERVICE_ID", "x")
    assert cli.main(["tv-sync", "--all", "--write-tv"]) == 0
    assert seen == [["running"]], "开跑就要有一行: 中途被杀的那晚靠它认"
    (row,) = _runs(fake)
    meta = row["meta"]
    assert (meta["status"], meta["projects"], meta["crashed"], meta["warned"]) == ("ok", 1, {}, [])
    assert meta["write_tv"] is True and meta["railway"] is True and isinstance(meta["elapsed_s"], int)
    assert row["user_id"] == NIL and row["project_id"] is None and row["batch_id"] is None


def test_one_project_blowing_up_is_partial_and_named_without_its_message(fake, monkeypatch):
    fake.rows["tv_project_map"].append({**fake.rows["tv_project_map"][0], "tv_project_id": "AAA_phase1"})
    real = core.tv_sync

    def sync(sb, tv, **k):
        if tv == "AAA_phase1":
            raise RuntimeError(SECRET)
        return real(sb, tv, **k)
    monkeypatch.setattr(core, "tv_sync", sync)
    assert cli.main(["tv-sync", "--all"]) == 1
    (row,) = _runs(fake)
    meta = row["meta"]
    assert (meta["status"], meta["projects"], meta["crashed"], meta["warned"]) == ("partial", 2, {"AAA_phase1": "RuntimeError"}, [])
    assert SECRET not in str(row) and meta["railway"] is False


def test_a_project_with_a_failed_step_is_named_as_warned(fake, monkeypatch):
    monkeypatch.setattr(store, "write_fingerprints", lambda sb, rows: (_ for _ in ()).throw(RuntimeError(SECRET)))
    assert cli.main(["tv-sync", "--all"]) == 1
    (row,) = _runs(fake)
    assert (row["meta"]["status"], row["meta"]["crashed"], row["meta"]["warned"]) == ("partial", {}, [TV])


def test_a_failed_wrap_up_step_is_partial_too(fake, monkeypatch):
    monkeypatch.setattr(core, "prune_snapshots", lambda sb: (_ for _ in ()).throw(RuntimeError(SECRET)))
    assert cli.main(["tv-sync", "--all"]) == 1
    (row,) = _runs(fake)
    assert (row["meta"]["status"], row["meta"]["crashed"], row["meta"]["warned"]) == ("partial", {}, [])


def test_a_night_where_every_project_blew_up_is_failed(fake, monkeypatch):
    monkeypatch.setattr(core, "tv_sync", lambda *a, **k: (_ for _ in ()).throw(TimeoutError(SECRET)))
    assert cli.main(["tv-sync", "--all"]) == 1
    (row,) = _runs(fake)
    assert (row["meta"]["status"], row["meta"]["crashed"]) == ("failed", {TV: "TimeoutError"})


def test_a_run_that_never_got_going_is_failed_and_still_raises(fake, monkeypatch):
    monkeypatch.setattr(store, "tv_project_map", lambda sb: (_ for _ in ()).throw(RuntimeError(SECRET)))
    with pytest.raises(RuntimeError):
        cli.main(["tv-sync", "--all"])
    (row,) = _runs(fake)
    assert (row["meta"]["status"], row["meta"]["error"]) == ("failed", "RuntimeError") and SECRET not in str(row)


@pytest.mark.parametrize("fails", [1, 99])
def test_a_record_that_cannot_be_written_never_touches_the_sync(fake, monkeypatch, capsys, fails):
    left = [fails]
    real = store.insert_commit_metrics

    def insert(sb, **k):
        if left[0]:
            left[0] -= 1
            raise RuntimeError(SECRET)
        return real(sb, **k)
    monkeypatch.setattr(store, "insert_commit_metrics", insert)
    assert cli.main(["tv-sync", "--all"]) == 0, "留痕写不进去, 退出码不变"
    out = capsys.readouterr().out
    assert len(fake.rows["tv_note_links"]) == 3 and "没记进库: RuntimeError" in out and SECRET not in out
    assert [r["meta"]["status"] for r in _runs(fake)] == (["ok"] if fails == 1 else []), "开跑没记上的, 收尾时补一行"


@pytest.mark.parametrize("argv", [["--all", "--dry-run"], ["--tv-project", TV], ["--all", "--tv-project", TV],
                                  ["--all", "--rescore-misses"]])
def test_only_the_whole_real_sync_is_recorded(fake, argv):
    cli.main(["tv-sync", *argv])
    assert _runs(fake) == []
