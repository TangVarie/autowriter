"""改 ``projects.default_params`` 的七处排同一个队(core.params_write_lock, 2026-12-22, docs/deskcore.md 讲 set_comment_mix 的那一节)。

这一列是一整个 JSON, 谁改都是「读出来、换掉自己那个键、整列写回去」。原来七处里只有两处排队, 而且只在一个进程里排: 另一个
进程(负责人在自己机器上跑的命令)或面板那一路正好也在改, 后写的拿旧的一份盖回去, 先写的那一处就没了, 两边都报改成了。

钉住(七处逐处跑):
  · 这一处读完、还没写的时候, 另一个进程也要改同一个项目的另一个键: 它得等, 最后两个改动都在;
  · 这一处来的时候另一个进程正改着: 这一处等它写完, 在它写完的那份上改;
  · 一直等不到: 一个字不写, 照实说稍后再试(工具和内核抛 IngestBusy, 命令退出码 1, 面板说有几个项目没改上);
  · 源码里每一处写这一列的调用都在这把锁里 —— 以后加的写入方不拿锁会红。

「另一个进程」是假件: 只经库里那把锁(migrations/009)和这边打交道, 不碰这边的进程内锁。
"""
from __future__ import annotations

import ast
import json
from argparse import Namespace
from pathlib import Path

import pytest

from deskcore import cli, core, feishuexport, knowledge as K, knowledge_ops as KO, store
from tests.fakes import FakeClient
from tests.test_deskcore_ingest_lock import _LockTable
from tests.test_knowledge import ENTRIES, PACK

REPO = Path(__file__).resolve().parent.parent
ME = "11111111-1111-1111-1111-111111111111"
PROJ = "aaaaaaaa-0000-0000-0000-0000000000f2"
AT = "2026-12-22T08:00:00+00:00"
TPL = {"layout": "blocks", "tags": {"content": 4, "fixed": ["示例必买"], "conditional": []},
       "comments": {"min": 1, "max": 2, "label_reader": "读者：", "label_author": "作者回复：", "must_mention_any": ["示例品牌"]}}
BEFORE = {"isolation_terms": ["示例词"], "delivery": TPL, "comment_set": {"brand_max": 0.5}}
TABLE = "appSYNTHETIC0000000001:tblSYNTHETIC001"
OTHER_KEY = "other_process_key"


class _Desk:
    """一个项目 + 009 那把锁的假件。``other_writes()`` 是另一个进程读、改、写同一列(只加自己的键)。"""

    def __init__(self, monkeypatch, *, held_by_other=False):
        self.locks = _LockTable()
        self.pending = False                    # 另一个进程在等锁
        self.other_done = False
        self.held_by_other = held_by_other      # 一开始锁就在另一个进程手里
        self.finish_other_after = 0             # 它拿着的时候, 这边轮询到第几次它才写完放开(0 = 一直不放)
        self.polls = 0
        self.db = FakeClient(rows={
            "projects": [{"id": PROJ, "name": "示例项目", "brand": "示例品牌", "owner_id": ME, "calibration_notes": "",
                          "tactics": "[]", "custom_roles": [], "default_params": json.dumps(BEFORE, ensure_ascii=False)}],
            "tv_project_map": [{"tv_project_id": "DEMO", "project_id": PROJ, "ingest_target": True, "note": None}]},
            rpc_impl={"deskcore_ingest_lock": self.lock, "deskcore_ingest_unlock": self.unlock})
        K.import_pack(self.db, PACK, ENTRIES)
        if held_by_other:
            assert self.locks.lock({"_project_id": PROJ, "_holder": "other", "_ttl_seconds": 600})
        monkeypatch.setattr(core, "INGEST_LOCK_POLL_SEC", 0.01)

    def lock(self, args):
        self.polls += 1
        got = self.locks.lock(args)
        if not got and self.finish_other_after and self.polls >= self.finish_other_after:
            self.other_writes()                 # 它写完、放开; 这边下一次轮询拿到
            self.locks.unlock({"_project_id": PROJ, "_holder": "other"})
        return got

    def unlock(self, args):
        out = self.locks.unlock(args)
        if self.pending:                        # 等着的那个进程这时候才拿到锁
            self.pending = False
            self.other_writes()
        return out

    def other_writes(self):
        # 换一个新字典, 不就地改: 假库读出来的是同一个字典的引用, 就地改的话锁外读到的旧的一份也会跟着变新,
        # 「拿到锁之后没重新读」这种错就测不出来了
        row = self.db.rows["projects"][0]
        self.db.rows["projects"][0] = {**row, "default_params": json.dumps(
            {**json.loads(row["default_params"]), OTHER_KEY: 1}, ensure_ascii=False)}
        self.other_done = True

    def other_arrives(self):
        """另一个进程照规矩先去拿锁: 拿到就当场写完放开; 拿不到就等这边放开。"""
        if self.locks.lock({"_project_id": PROJ, "_holder": "other", "_ttl_seconds": 600}):
            self.other_writes()
            self.locks.unlock({"_project_id": PROJ, "_holder": "other"})
        else:
            self.pending = True

    def params(self) -> dict:
        raw = self.db.rows["projects"][0]["default_params"]
        assert isinstance(raw, str), "这一列一直存成 JSON 字符串"
        return json.loads(raw)


# 七处: 名字 → (怎么调, 改完之后哪个键该是什么样)
WRITERS = {
    "set_comment_mix": (
        lambda db: core.set_comment_mix(db, PROJ, user_id=ME, mix={"brand_max": 0.6}, by="示例写手", at=AT),
        lambda p: p["comment_set"]["brand_max"] == 0.6 and len(p[core.COMMENT_SET_LOG_KEY]) == 1),
    "set_delivery_tags": (
        lambda db: core.set_delivery_tags(db, PROJ, user_id=ME, content=9, by="示例写手", at=AT),
        lambda p: p["delivery"]["tags"]["content"] == 9 and len(p[core.DELIVERY_TAGS_LOG_KEY]) == 1),
    "delivery_format": (
        lambda db: core.delivery_format(db, PROJ, clear=True), lambda p: "delivery" not in p),
    "project_archive": (
        lambda db: core.project_archive(db, PROJ), lambda p: p[core.ARCHIVED_KEY] is True),
    "export_target": (
        lambda db: feishuexport.export_target(db, PROJ, table=TABLE, content_column="示例正文列"),
        lambda p: p[feishuexport.TARGET_KEY]["content_column"] == "示例正文列"),
    "cli_knowledge_subscribe": (
        lambda db: cli._knowledge_subscribe(core, db, Namespace(project=PROJ, pack=PACK["pack"], off=False)),
        lambda p: p["knowledge_packs"] == [PACK["pack"]]),
    "panel_subscribe": (
        lambda db: KO.act(db, {"action": "subscribe", "code": "DEMO", "pack": PACK["pack"], "on": True}),
        lambda p: p["knowledge_packs"] == [PACK["pack"]]),
}


@pytest.fixture(params=sorted(WRITERS))
def writer(request):
    return WRITERS[request.param]


def _kept(p: dict) -> bool:
    return p["isolation_terms"] == ["示例词"]


def test_a_write_from_another_process_in_the_middle_is_not_lost(monkeypatch, writer):
    """这一处读完、正要写的那一刻, 另一个进程来改同一列的另一个键。"""
    run, mine = writer
    desk = _Desk(monkeypatch)
    real = store.set_project_default_params

    def write(client, pid, params_json):
        desk.other_arrives()
        return real(client, pid, params_json)

    monkeypatch.setattr(store, "set_project_default_params", write)
    run(desk.db)
    after = desk.params()
    assert desk.other_done and mine(after) and _kept(after)
    assert after.get(OTHER_KEY) == 1, "另一个进程刚写的那个键被这边拿旧的一份盖掉了"
    assert desk.locks.rows == {}, "锁放开了"


def test_waiting_for_another_process_then_working_on_what_it_wrote(monkeypatch, writer):
    """来的时候另一个进程正拿着锁在改: 等它写完, 重新读一次, 在它写完的那份上改。"""
    run, mine = writer
    desk = _Desk(monkeypatch, held_by_other=True)
    desk.finish_other_after = 2
    run(desk.db)
    after = desk.params()
    assert desk.other_done and after.get(OTHER_KEY) == 1 and mine(after) and _kept(after)
    assert desk.locks.rows == {}


@pytest.mark.parametrize("name", ["set_comment_mix", "set_delivery_tags", "delivery_format", "project_archive",
                                  "export_target"])
def test_a_project_that_stays_busy_is_refused_and_nothing_is_written(monkeypatch, name):
    monkeypatch.setattr(core, "PARAMS_LOCK_WAIT_SEC", 0.05)
    desk = _Desk(monkeypatch, held_by_other=True)
    with pytest.raises(core.IngestBusy, match="稍后再试"):
        WRITERS[name][0](desk.db)
    assert desk.params() == BEFORE
    assert desk.locks.rows[PROJ][0] == "other", "别人的锁没动"


def test_the_commands_print_one_line_and_exit_1_when_the_project_stays_busy(monkeypatch, capsys):
    monkeypatch.setattr(core, "PARAMS_LOCK_WAIT_SEC", 0.05)
    desk = _Desk(monkeypatch, held_by_other=True)
    monkeypatch.setattr(core, "sb", lambda: desk.db)
    for argv in (["delivery-format", "--project", PROJ, "--clear"], ["project-archive", "--project", PROJ],
                 ["export-target", "--project", PROJ, "--set", TABLE, "--content-column", "示例正文列"],
                 ["knowledge-subscribe", "--project", PROJ, "--pack", PACK["pack"]]):
        assert cli.main(argv) == 1, argv
        assert "稍后再试" in capsys.readouterr().out, argv
    assert desk.params() == BEFORE


def test_the_panel_says_how_many_projects_were_busy_and_does_not_hang(monkeypatch):
    """一个代号对上两个项目, 一个正忙: 不忙的照订, 忙的那个没改、话里说出来; 等锁有一个总的时限, 不会把面板拖到超时。"""
    monkeypatch.setattr(KO, "SUBSCRIBE_LOCK_BUDGET_SEC", 0.05)
    desk = _Desk(monkeypatch, held_by_other=True)
    free = dict(desk.db.rows["projects"][0], id="p-demo-free", default_params="{}")
    desk.db.rows["projects"].append(free)
    desk.db.rows["tv_project_map"].append({"tv_project_id": "DEMO_2", "project_id": "p-demo-free", "ingest_target": True,
                                           "note": None})
    form = {"action": "subscribe", "code": "DEMO", "pack": PACK["pack"], "on": True}
    out = KO.act(desk.db, form)
    assert out["changed"] == 1 and "1 个项目正在存稿或同步，这次没改上：过一会儿再点一次" in out["message"]
    assert desk.params() == BEFORE and K.project_packs(free) == [PACK["pack"]]
    assert KO.act(desk.db, form)["message"].startswith("DEMO 的项目一个都没改；1 个项目正在存稿"), "只剩忙的那个"
    assert KO.SUBSCRIBE_LOCK_BUDGET_SEC < 10, "面板那头 10 秒就不等了"


def test_no_lock_is_taken_when_nothing_will_be_written(monkeypatch):
    """只看的、已经是要的状态的、项目不存在的, 都不去占锁(别的写操作不用等它们)。"""
    desk = _Desk(monkeypatch, held_by_other=True)
    core.delivery_format(desk.db, PROJ)
    feishuexport.export_target(desk.db, PROJ)
    assert core.project_archive(desk.db, PROJ, archived=False)["changed"] is False
    assert KO.act(desk.db, {"action": "subscribe", "code": "DEMO", "pack": PACK["pack"], "on": False})["changed"] == 0
    for call in (lambda: core.delivery_format(desk.db, "no-such", clear=True),
                 lambda: core.project_archive(desk.db, "no-such"),
                 lambda: feishuexport.export_target(desk.db, "no-such", clear=True)):
        with pytest.raises(core.ProjectNotFound):
            call()
    assert desk.polls == 0


# ══════════════════════════════════════════════════════════════════════
# 源码: 写这一列的调用都在锁里
# ══════════════════════════════════════════════════════════════════════

def _call_name(node: ast.AST) -> str:
    f = node.func if isinstance(node, ast.Call) else None
    return f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""


def _calls(tree: ast.AST, target: str) -> list[tuple[str, bool]]:
    """``target`` 的每一处调用 → (最里面那个函数的名字, 外面有没有套 ``with ...params_write_lock(...)``)。"""
    found = []

    def walk(node, func, locked):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func, locked = node.name, False
        elif isinstance(node, ast.With):
            locked = locked or any(_call_name(i.context_expr) == "params_write_lock" for i in node.items)
        elif isinstance(node, ast.Call) and _call_name(node) == target:
            found.append((func, locked))
        for child in ast.iter_child_nodes(node):
            walk(child, func, locked)

    walk(tree, "", False)
    return found


def test_every_writer_of_the_column_holds_the_lock():
    trees = [ast.parse(p.read_text(encoding="utf-8")) for p in sorted((REPO / "deskcore").glob("*.py"))]
    writers = [w for t in trees for w in _calls(t, "set_project_default_params")]
    assert len(writers) == len(WRITERS), "多了或少了一个写入方: 上面那张七处的表跟着改"
    for func, locked in writers:
        if locked:
            continue
        assert func.endswith("_locked"), f"{func} 写 default_params 没拿 params_write_lock"
        callers = [c for t in trees for c in _calls(t, func)]
        assert callers and all(held for _, held in callers), f"调 {func} 的地方没在 params_write_lock 里"
