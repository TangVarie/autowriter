"""`deskcore.cli doctor` 的回归 —— 上线前那一次"别信文档, 去查库"。

这条命令存在的理由写在 `core.migration_state` 的注释里, 一句话:
**迁移没跑这件事在运行期完全看不见**。004/005 缺席只埋一行 telemetry 就退回
慢路径; 006 缺席则是硬失败, 而报错文本是一句没人看得懂的 PostgREST 原话。
2026-08-26 实测生产库只跑了 001, 而 runbook 当时写的是"schema 也上了生产"。

用例分五组:

  1. **判据本身对** —— 全跑过 / 什么都没跑 / 停在 004 三种库各报什么;
  2. **不许把真故障当成"没跑迁移"** —— 这是 store.rpc_missing 那段注释一直在
     防的事, 探测器最容易在这儿犯错(它天生要吞异常);
  3. **探测必须只读** —— doctor 是上线前对着**生产库**跑的, 写一行都不行;
  4. **清单不许漏** —— migrations/ 下每个 .sql 都要被探到、且在三份部署文档里
     都出现。钉的是【被禁止的形态】(新增迁移漏进 doctor / 漏进文档), 不是
     "代码现在长这样";
  5. **缺列时的报错要看得懂** —— 006 没跑时 `db.update_item_status` 抛的是
     翻译过的话, 而不是 PostgREST 原文; 且只翻译这一种, 别的错原样上抛;
  6. **codex review 那六条** —— 每条先钉住"错的那个形态"再证明修好了。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

import fakes
from fakes import FakeClient
from deskcore import cli, core

REPO_ROOT = Path(__file__).resolve().parent.parent

PID = "11111111-1111-1111-1111-111111111111"

# 001 建的那四张表 + 一次 items 探测所需的行。行本身无所谓, 有表就行。
_TABLES = {
    "angle_ledger": [],
    "draft_fingerprints": [],
    "user_calibration_notes": [],
    "style_edits": [],
    # 009 的两张表
    "tv_project_map": [],
    "tv_note_links": [],
    "ingest_locks": [],
    # 011 的视图(发牌台账 → 版本 → TV 笔记 → tier)。假件里视图和表长得一样。
    "v_angle_outcomes": [],
    # 013 的两张表(改动差异 + 每周摘要看到哪儿了)
    "tv_edit_diffs": [],
    "tv_edit_digest_acks": [],
    # 015 的规则编译缓存
    "rule_compiles": [],
    # 025 的规则改动留痕
    "rule_edits": [],
    # 018 的查重底稿(W-38)
    "draft_snapshots": [],
    # 024 的项目背景卡
    "project_context": [],
    "knowledge_packs": [],          # 029
    "knowledge_entries": [],
    "knowledge_revisions": [],
    "knowledge_draft_jobs": [],     # 030
    # 027 探 memories 的 layer 列(多写手团队层 / 个人层)
    "memories": [],
    "items": [{"id": PID, "updated_at": "2026-08-26T00:00:00Z",
               "decision_source": None, "reviewer_id": None, "decided_at": None,
               # 012 的两列
               "decision_note": None, "decided_within_s": None}],
}

# 全部迁移都跑过的库: 五个 RPC 都在, 且 check/commit 都是新签名。
_ALL_RPCS = {
    "deskcore_save_style_cas": lambda a: [],
    # 001 装的。漏了它 doctor 会把 001 报成没跑 —— 这个夹具本身就是那条断言的
    # 反面教材: 加探测时忘了同步夹具, 别的用例会先红, 而那正是我们要的。
    "deskcore_reserve_angles": lambda a: [],
    "update_calibration_notes_cas": lambda a: [],
    "deskcore_fingerprint_counts": lambda a: [],
    "deskcore_check_drafts": lambda a: [],
    "deskcore_commit_fingerprints": lambda a: [],
    # 009: 读 TV 笔记的 RPC(库里没有 truth_vault 时它自己返回空集)
    "deskcore_tv_notes": lambda a: [],
    "deskcore_tv_backfill_lineage": lambda a: 0,
    "deskcore_ingest_unlock": lambda a: False,
    # 017: 撤回写作台自己写进 TV 的旧血缘(空 _links → 一行不碰)
    "deskcore_tv_clear_lineage": lambda a: [],
    # 025: 改档位 / 撤销。照真函数的第一句: via 不是 page / chat 就报 22023(见 _rule_fn_guard)
    "deskcore_rule_set_state": lambda a: _rule_fn_guard(a),
    "deskcore_rule_undo": lambda a: _rule_fn_guard(a),
    # 026: 写作台读 TV 的策略当前版(全零 UUID 对不上项目 → 空)
    "deskcore_strategy_current": lambda a: [],
    # 028: 存稿小批写入辅助 RPC(空数组入参 → 0 行, 不触表)
    "deskcore_consume_angles": lambda a: [],
    "deskcore_supersede_snapshots": lambda a: [],
    # 031: 改稿查重时排除旧版, 在库里比(空数组 → 0 行)
    "deskcore_check_drafts_excluding": lambda a: [],
    # 032: 首页工作流图要的数。探的是一个不认得的词 → 回空; 拿 desk / tv 去探等于把二十几张表扫一遍
    "flow_signals": lambda a: _flow_guard(a),
}


def _flow_guard(args):
    assert args.get("_part") not in ("desk", "tv"), f"doctor 真去算了一遍工作流图的数: {args}"
    return {}


class _PgError(RuntimeError):
    """形状同 postgrest 的 APIError: 带 code, str 里是那一整个报错(message 在里面)。"""

    def __init__(self, code: str, message: str):
        super().__init__(str({"code": code, "message": message, "hint": None, "details": None}))
        self.code = code


def _rule_fn_guard(args):
    """025 两个函数体的第一句: ``_via`` 为空或不是 page / chat → 22023, 在读、锁、写之前。

    过了这一句的调用这里一律当成错: doctor 只该拿得到这一句报错, 拿到别的说明探测参数变了。
    """
    if args.get("_via") not in ("page", "chat"):
        raise _PgError("22023", "via must be page or chat")
    raise AssertionError(f"doctor 用能过第一句检查的参数调了 025 的函数: {args}")


def _states(report: dict) -> dict[str, str]:
    """{探测项: state} —— 断言写起来比翻列表清楚。"""
    return {c["probe"]: c["state"] for c in report["checks"]}


# ══════════════════════════════════════════════════════════════════════
# 1 · 判据本身
# ══════════════════════════════════════════════════════════════════════

def test_fully_migrated_db_reports_ok():
    sb = FakeClient(rows=_TABLES, rpc_impl=_ALL_RPCS)
    report = core.migration_state(sb)

    assert report["ok"] is True, report["missing"]
    assert report["missing"] == []
    # 003 / 008 探不到, 但**不该**因此把整份报告判红 —— 永远报红的检查等于没有
    # 检查。两条探不到的理由不同: 003 建的是索引(PostgREST 看不见 pg_indexes),
    # 008 换的是函数体(签名一个字没动, 从调用侧看跑没跑过完全一样)。
    # 010 开的是 RLS: service_role 绕 RLS, 开没开从 PostgREST 读起来一模一样。
    # 016 同 008: 换的是 deskcore_tv_notes 的函数体, 签名没动。019 也是(查重两条函数取候选的那一步)。
    # 023 只给那两条函数加了计划器开关(proconfig), PostgREST 同样读不到。
    # 021 / 025 是触发器那一行(表和函数探得到, 触发器看不见)。
    # 033 换的是 flow_signals 里五个数的数法, 签名和键没动。
    assert report["unprobeable"] == ["003_versions_unique_num.sql",
                                     "008_embedding_model_isolation.sql",
                                     "010_tv_links_rls.sql",
                                     "016_tv_notes_skip_vanished.sql",
                                     "019_dedup_gin_first.sql",
                                     "021_style_distillation_cas.sql",
                                     "023_dedup_no_seqscan.sql",
                                     "025_rule_edits.sql",
                                     "033_flow_signals_counting.sql"]
    assert all(s in ("applied", "unprobeable") for s in _states(report).values())


def test_bare_001_db_reports_every_later_migration_missing():
    """2026-08-26 实测的生产库形状: 001 跑了, 002/004/005/006 都没有。"""
    sb = FakeClient(
        rows={**_TABLES,
              # 006 的三列还不存在
              "items": [{"id": PID, "updated_at": "2026-08-26T00:00:00Z"}]},
        rpc_impl={
            # 001 跑过 → 发牌 RPC 在
            "deskcore_reserve_angles": lambda a: [],
            # 005 没跑 → commit 只有 4 参那版
            "deskcore_commit_fingerprints": lambda a: []
            if "_contain_hard" not in a else (_ for _ in ()).throw(
                RuntimeError("PGRST202 Could not find the function"))},
        missing_columns={"items": {"decision_source", "reviewer_id", "decided_at",
                                   # 012 的两列同样不在
                                   "decision_note", "decided_within_s"},
                         # 027 的 layer 列同样不在
                         "memories": {"layer"}},
    )
    report = core.migration_state(sb)

    assert report["ok"] is False
    assert report["missing"] == [
        "002_calibration_cas.sql",
        "004_deskcore_check_pushdown.sql",
        "005_deskcore_containment.sql",
        "006_item_decision_provenance.sql",
        "009_tv_links.sql",           # 读 TV 的 RPC 不在 → 009 没跑
        "012_review_via_agent_provenance.sql",
        "017_tv_link_text_fp.sql",    # 撤回 TV 血缘的 RPC 不在 → 017 没跑
        "021_style_distillation_cas.sql",
        "025_rule_edits.sql",         # 改档位 / 撤销的两个函数不在 → 025 没跑
        "026_strategy_current.sql",   # 读策略当前版的 RPC 不在 → 026 没跑
        "027_writer_layers.sql",      # memories.layer 列 + 6 参 style_cas 都不在 → 027 没跑
        "028_batch_commit_helpers.sql",   # 存稿批量辅助 RPC 不在 → 028 没跑
        "031_dedup_exclude_versions.sql",   # 排除旧版的查重函数不在 → 031 没跑
        "032_flow_signals.sql",             # 工作流图的数的函数不在 → 032 没跑
    ]
    st = _states(report)
    assert st["表 draft_fingerprints"] == "applied"      # 001 在
    assert st["items 的决策出处三列"] == "missing"
    assert st["items 的 decision_note / decided_within_s 两列"] == "missing"
    # commit 只有 4 参那版 → 旧签名, 不是"函数不存在"。这两种要分开报:
    # 前者竞态窗口仍关着, 后者整条原子路径都退化了。
    assert st["deskcore_commit_fingerprints(6 参)"] == "old_signature"


def test_db_stopped_at_004_reports_old_signature_not_missing():
    """停在 004 的库最容易被误报成"001 都没跑"(审计 COR-014 记过这个坑)。

    PostgREST 对**参数对不上**的报错文本里也带 ``does not exist``, 只调一次
    就下结论会把"库停在 004"读成"函数压根不存在"。
    """
    def _only_narrow(narrow_keys):
        def impl(args):
            if set(args) != set(narrow_keys):
                raise RuntimeError("PGRST202 Could not find the function")
            return []
        return impl

    sb = FakeClient(
        rows=_TABLES,
        rpc_impl={
            "update_calibration_notes_cas": lambda a: [],
            "deskcore_fingerprint_counts": lambda a: [],
            "deskcore_check_drafts": _only_narrow({"_project_id", "_rows"}),
            "deskcore_commit_fingerprints": _only_narrow(
                {"_project_id", "_rows", "_user_id", "_ngram_hard"}),
        },
    )
    st = _states(core.migration_state(sb))

    assert st["deskcore_fingerprint_counts"] == "applied"          # 004 在
    assert st["deskcore_check_drafts(3 参)"] == "old_signature"     # 005 没跑
    assert st["deskcore_commit_fingerprints(6 参)"] == "old_signature"


def test_006_impact_says_it_is_a_hard_failure():
    """006 与 001~005 不是一类, 报告必须自己说出来。

    其余几个"不跑也不会坏"(降级 + 留痕); 006 不跑, 现有工作台每一次
    「通过 / 打回」都当场报错。把它混在同一句"建议尽快跑"里就是又一份
    "文档写着没事、实际会炸"。
    """
    sb = FakeClient(rows=_TABLES, rpc_impl=_ALL_RPCS)
    impact = next(c["impact"] for c in core.migration_state(sb)["checks"]
                  if c["migration"].startswith("006"))
    assert "硬失败" in impact
    assert "不是可选" in impact


# ══════════════════════════════════════════════════════════════════════
# 2 · 真故障不许被当成"没跑迁移"
# ══════════════════════════════════════════════════════════════════════

def test_real_failures_are_not_reported_as_missing_migration():
    """权限 / 库故障 → ``error``, 而不是 ``missing``。

    探测器天生要吞异常, 所以它天生有把真故障读成"没迁移"的倾向 —— 那正是
    ``store.rpc_missing`` 的 docstring 一直在防的事。报成 missing 的代价是
    有人会去重跑一遍迁移(无害但没用), 然后带着"迁移都在了"的结论继续查, 而
    真正的那条错误已经被抹掉了。
    """
    def _boom(_args):
        raise RuntimeError("permission denied for function")

    sb = FakeClient(rows=_TABLES, rpc_impl={**_ALL_RPCS,
                                            "deskcore_fingerprint_counts": _boom})
    report = core.migration_state(sb)
    st = _states(report)

    assert st["deskcore_fingerprint_counts"] == "error"
    assert report["ok"] is False          # error 照样判红 —— 只是原因不同
    note = next(c["note"] for c in report["checks"]
                if c["probe"] == "deskcore_fingerprint_counts")
    assert "不是「没跑迁移」" in note


# ══════════════════════════════════════════════════════════════════════
# 3 · 只读
# ══════════════════════════════════════════════════════════════════════

def test_probes_never_write():
    """doctor 是对着**生产库**跑的, 一行都不许写。

    两个写类 RPC 是老重点: ``update_calibration_notes_cas`` 用 nil UUID + 不可能
    匹配的 witness(UPDATE 命中 0 行), ``deskcore_commit_fingerprints`` 用空
    ``_rows``(函数体的 FOR 一次都不进)。

    007 的权限探测又加了三个**表级写操作**(codex review · #65 要求验全四个权限,
    而 SELECT 验不出 INSERT/UPDATE/DELETE)。它们的安全性不能是"nil UUID 大概
    没有对应行"这种概率论 —— 真有那么一行的话, UPDATE 会清空它的标题、DELETE
    会把它删掉。所以这里钉的是**逻辑上不可能生效**这个更强的性质:

      · INSERT  —— payload 违反 NOT NULL, 任何数据下都插不进(假件也模拟了这条
                   约束, 见 fakes.NOT_NULL_COLUMNS —— 否则这条断言守的是一个
                   不存在的世界);
      · UPDATE / DELETE —— 过滤是 ``id = X AND id <> X``, 对任何一行都是假。

    ⚠️ 这条用例守的正是"以后没人把矛盾条件改回普通过滤" —— 改了的话, 这个
    自检命令就成了删库命令。
    """
    sb = FakeClient(rows=_TABLES, rpc_impl=_ALL_RPCS)
    before = {t: list(rows) for t, rows in sb.rows.items()}
    core.migration_state(sb)

    # ① 最硬的那条: 跑完之后库里一行都没变。
    assert sb.rows == before, f"doctor 改动了数据: {sb.rows}"

    # ② 形态: 每一个非 select 的表操作都必须是三种"不可能生效"之一。
    for c in [c for c in sb.calls if c["op"] != "select"]:
        if c["op"] == "insert":
            nn = fakes.NOT_NULL_COLUMNS.get(c["table"]) or set()
            payload = c["payload"] if isinstance(c["payload"], dict) else {}
            assert any(payload.get(col) is None for col in nn), (
                f"INSERT 探测没有违反任何非空约束, 它可能真的写进去: {c}")
        elif c["op"] in ("update", "delete"):
            eqs = {(k, v) for kind, k, v in c["filters"] if kind == "eq"}
            neqs = {(k, v) for kind, k, v in c["filters"] if kind == "neq"}
            assert eqs & neqs, (
                f"{c['op'].upper()} 探测的过滤条件不是自相矛盾的 —— "
                f"它可能命中真实行并改/删掉它: {c}")
        else:
            raise AssertionError(f"doctor 出现了没预料到的写操作: {c}")

    for name, args in sb.rpc_calls:
        if name == "deskcore_commit_fingerprints":
            assert args["_rows"] == [], "commit 探测必须传空 _rows, 否则会真写指纹"
        if name == "update_calibration_notes_cas":
            assert args["_project_id"] == core._PROBE_NIL_UUID
            assert args["_expected_md5"] == core._PROBE_IMPOSSIBLE_MD5
        if name in ("deskcore_rule_set_state", "deskcore_rule_undo"):
            # 第一句就拒(via 为空), 其余也全是 NULL: 没有一个编号对得上任何一行
            assert all(v is None for v in args.values()), f"025 的探测只许传 NULL: {args}"
        if name == "deskcore_consume_angles":
            assert args["_items"] == [], f"028 consume 探测必须传空 _items: {args}"
        if name == "deskcore_supersede_snapshots":
            assert args["_pairs"] == [], f"028 supersede 探测必须传空 _pairs: {args}"


def test_the_insert_probe_really_cannot_write():
    """探 INSERT 权限那一句, 在一个**会拦非空**的库上必须插不进去。

    钉的是探测本身的安全性, 而不是它的结论。上一条查的是形态(payload 里有
    None), 这条查的是后果 —— 假件按 PG 的真实形态抛 23502, 而 doctor 仍然
    把它读成"有 INSERT 权限"。两件事都对, 这个探测才站得住。
    """
    sb = FakeClient(rows={**_TABLES}, rpc_impl=_ALL_RPCS)
    n_before = len(sb.rows["draft_fingerprints"])
    st = _states(core.migration_state(sb))

    assert len(sb.rows["draft_fingerprints"]) == n_before, "探测真的插进去了"
    assert st["draft_fingerprints 的 INSERT 权限"] == "applied", (
        "非空约束拦下 = 有权限, 不该报成故障")

    # 反面: 同一句在没有 INSERT 权限的库上要报 denied
    class _NoInsert(FakeClient):
        def table(self, name):
            q = super().table(name)
            if name == "draft_fingerprints":
                orig = q.insert

                def _boom(payload, _o=orig):
                    _o(payload)
                    raise RuntimeError(_DENIED)
                q.insert = _boom
            return q

    st2 = _states(core.migration_state(_NoInsert(rows=_TABLES, rpc_impl=_ALL_RPCS)))
    assert st2["draft_fingerprints 的 INSERT 权限"] == "denied", st2


def test_backfill_gap_uses_the_same_helpers_as_backfill():
    """回填缺口必须走 backfill 自己那两个函数, 不许另抄一份口径。

    runbook 原来给的是一段手写三表 join 的 SQL —— 那是把口径抄了第二份, 一旦
    漂开, 验收标准会在"主力项目还差几百条"的时候报绿。AST 钉的是【被禁止的
    形态】: 函数体里找不到这两个调用就红。
    """
    tree = ast.parse((REPO_ROOT / "deskcore" / "core.py").read_text(encoding="utf-8"))
    fn = next(n for n in tree.body
              if isinstance(n, ast.FunctionDef) and n.name == "backfill_gap")
    called = {sub.func.attr for sub in ast.walk(fn)
              if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)}
    assert {"existing_fingerprint_version_ids", "legacy_version_pages"} <= called


# ══════════════════════════════════════════════════════════════════════
# 4 · 清单不许漏
# ══════════════════════════════════════════════════════════════════════

def _migration_files() -> list[str]:
    return sorted(p.name for p in (REPO_ROOT / "migrations").glob("*.sql")
                  if p.name != "000_baseline.sql")


def test_doctor_probes_every_incremental_migration():
    """migrations/ 下每个增量 .sql 都要被 doctor 探到。

    钉的是【新增迁移忘了加探测】—— 而那不会报错, 只会让 doctor 对着一个缺
    迁移的库高高兴兴地报绿。基线 000 不在此列: 它是 fresh install 的源头,
    "跑没跑过 000" 等价于"这个库有没有表", 001 那几条探测已经覆盖。
    """
    sb = FakeClient(rows=_TABLES, rpc_impl=_ALL_RPCS)
    probed = {c["migration"] for c in core.migration_state(sb)["checks"]}
    missing = [f for f in _migration_files() if f not in probed]
    assert not missing, (
        f"这些迁移 doctor 探不到: {missing} —— 加迁移时要同时在 "
        "core.migration_state 里加一条探测(或显式标 unprobeable 并写明怎么查)")


def test_the_033_probe_tells_033_from_032():
    """交给人跑的那句 SQL 认的是 033 才有的写法: 032 里没有, 033 里有。"""
    mark = re.search(r"like '%(.+?)%'", core.MIGRATION_033_PROBE_SQL).group(1)
    old, new = ((REPO_ROOT / "migrations" / f).read_text(encoding="utf-8")
                for f in ("032_flow_signals.sql", core.MIGRATION_FLOW_COUNTING))
    assert mark in new and mark not in old


def test_the_001_probe_column_actually_exists_on_every_table():
    """探测取的那一列必须在 `migrations/001` 里真的建了。

    ⚠️ **这条是抓到过真 bug 的。** 第一版探测写的是 ``.select("id")``，而
    ``user_calibration_notes`` 的主键是 ``(project_id, user_id)`` ——
    **它没有 id 列**。PostgREST 会报 `column "id" does not exist`，那句话正好被
    ``store.rpc_missing`` 认成"迁移没跑"，于是在一个 `001` 明明跑过的库上报
    `missing`，把人打发去重跑一遍迁移。这个探测器存在的全部意义就是不出这种错。

    为什么假件没抓到：`FakeClient` 不校验列名（除非显式配 `missing_columns`），
    所以那一版测试全绿。**验证手段本身也要被验证** —— 与审计 §0.5 那条"录音机
    记得不够细，得到的绿是假的"是同一件事。所以这条断言不去问假件，去读真的 SQL。
    """
    sql = (REPO_ROOT / "migrations" / "001_deskcore.sql").read_text(encoding="utf-8")

    for table in core._MIGRATION_001_TABLES:
        m = re.search(
            r"CREATE TABLE IF NOT EXISTS autowriter\." + table + r"\s*\((.*?)\n\);",
            sql, re.S)
        assert m, f"001 里找不到 {table} 的建表语句 —— 改名了就同步改这份清单"
        body = m.group(1)
        cols = {line.strip().split()[0] for line in body.splitlines()
                if line.strip() and not line.strip().startswith(
                    ("PRIMARY", "UNIQUE", "FOREIGN", "CHECK", "CONSTRAINT", "--"))}
        assert core._MIGRATION_001_PROBE_COLUMN in cols, (
            f"{table} 没有 {core._MIGRATION_001_PROBE_COLUMN} 列, 探测会把一个"
            f"跑过 001 的库误报成 missing。该表实际有的列: {sorted(cols)}")


@pytest.mark.parametrize("doc", ["migrations/README.md", "docs/deskcore.md",
                                 "docs/deskcore-runbook.md"])
def test_every_migration_is_listed_in_the_deployment_docs(doc):
    """三份部署文档里都要出现每个迁移的文件名。

    这条断言的由来: `docs/deskcore.md` §4.1.1 一度写着"跑 001, 以及后续的
    002/003/004" —— 005 和 006 从来没被写进去。照着它部署的人会漏掉 005
    (短稿照搬长稿抓不到)和 006(现有工作台的审稿按钮直接报错), 而两边都不会
    有任何东西提醒他漏了。文档漂移在本仓是**反复发生**的失败(runbook §5 整
    节都是), 所以这里用断言钉住, 不靠自觉。
    """
    text = (REPO_ROOT / doc).read_text(encoding="utf-8")
    missing = [f for f in _migration_files() if f.split("_")[0] not in text
               or not re.search(re.escape(f.split(".")[0]), text)]
    assert not missing, f"{doc} 里没提到这些迁移: {missing}"


def test_the_migrations_readme_lists_them_in_file_order():
    """migrations/README.md「清单」那张表按编号排, 和目录里的文件一一对上(ROC1.0 审查: 原来 023 排在 022 前面,
    019 / 012 / 011 排在 024 后面, 照着表找状态容易看漏)。"""
    text = (REPO_ROOT / "migrations" / "README.md").read_text(encoding="utf-8")
    table = text.split("## 清单", 1)[1]
    listed = re.findall(r"^\| `(\d{3}_[^`]+\.sql)` \|", table, flags=re.M)
    assert listed == ["000_baseline.sql"] + _migration_files()


# ══════════════════════════════════════════════════════════════════════
# 5 · 缺列时的报错要看得懂
# ══════════════════════════════════════════════════════════════════════

def test_update_item_status_translates_the_missing_column_error():
    """`migrations/006` 没跑时, 点「通过」的人得看到一句能照着做的话。

    PostgREST 原样抛的是 `column "decision_source" of relation "items" does
    not exist`。**刻意不降级**(去掉三列重试一次就等于让机器判定继续伪装成人工
    反馈去污染 TV 的评估模型, COR-004 治的正是这件事), 只翻译。

    三个列名都要认: PostgREST 只报它撞上的第一个, 而那取决于 payload 的键序
    —— 键序是实现细节, 不是契约。
    """
    import db

    for absent in ("decision_source", "reviewer_id", "decided_at"):
        sb = FakeClient(rows={"items": [{"id": PID, "status": "pending"}]},
                        missing_columns={"items": {absent}})
        with pytest.raises(RuntimeError) as ei:
            db.update_item_status(sb, PID, "approved",
                                  source=db.DecisionSource.HUMAN,
                                  reviewer_id=PID)
        msg = str(ei.value)
        assert "006_item_decision_provenance.sql" in msg, msg
        assert "doctor" in msg, msg


def test_update_item_status_does_not_swallow_unrelated_failures():
    """只翻译缺列那一种。别的错原样上抛 —— 把库故障翻译成"去跑迁移"更坏。"""
    import db

    class _Boom(FakeClient):
        def table(self, name):
            raise RuntimeError("connection refused")

    with pytest.raises(RuntimeError, match="connection refused"):
        db.update_item_status(_Boom(), PID, "approved",
                              source=db.DecisionSource.SYSTEM)


# ══════════════════════════════════════════════════════════════════════
# 6 · codex review 的六条(#63) —— 每条都先钉住"错的那个形态"
# ══════════════════════════════════════════════════════════════════════

# PostgREST 的真实错误文本。2026-08-26 对着真实例打出来的, 不是照记忆写的:
#   GET /rest/v1/no_such_table  → PGRST205 Could not find the table '...' in the schema cache
#   GET /rest/v1/projects?select=no_such_col → 42703 column ... does not exist
#   POST /rest/v1/rpc/no_such_fn → PGRST202 Could not find the function ...
_PGRST205 = ('{"code":"PGRST205","message":"Could not find the table '
             "'autowriter.angle_ledger' in the schema cache\"}")
_PGRST204 = ('{"code":"PGRST204","message":"Could not find the '
             "'decision_source' column of 'items' in the schema cache\"}")

# 2026-08-26 生产库上真实回来的那一句(GRANT 没发时 PostgREST 的原文)。
_DENIED = ('{"code":"42501","message":"permission denied for table '
           'draft_fingerprints"}')


# ══════════════════════════════════════════════════════════════════════
# 7 · 建出来 ≠ 能访问 —— 007 那条 GRANT
#
# 首次真部署当天的形态: doctor 全绿、/health 全绿、六个迁移全核验过, 而
# deskcore 除 list_projects 外每个工具都回 42501。因为 001 只给两个**函数**
# 发了 EXECUTE, 四张表一行 GRANT 都没有 —— 而 service_role **绕过 RLS 但不
# 绕过表级 GRANT**。
# ══════════════════════════════════════════════════════════════════════

class _Denied(FakeClient):
    """四张表都在, 但一读就 42501。"""

    def table(self, name):
        if name in core._MIGRATION_001_TABLES:
            raise RuntimeError(_DENIED)
        return super().table(name)


def test_permission_denied_is_denied_not_error():
    """没发 GRANT 要报 `denied`, 并落进"还缺这些迁移"指向 007。

    钉的是【两个被禁止的形态】:

      · 报成 `error` —— 那句 note 会写"探测本身失败(不是「没跑迁移」)", 把人
        打发去查连通性, 而真正该做的是跑一条 GRANT;
      · 报成 `missing` 且只挂在 001 —— 那会让人对着一个**表明明都在**的库
        重跑一遍建表 SQL(幂等, 于是什么都不会变), 然后继续 42501。

    两种都是"自检工具给出与现实不符的结论", 与 codex #63 那条同一个道理。
    """
    report = core.migration_state(_Denied(rows=_TABLES, rpc_impl=_ALL_RPCS))
    st = _states(report)

    assert st["draft_fingerprints 的 SELECT 权限"] == "denied", st
    for t in core._MIGRATION_001_TABLES:
        assert st[f"表 {t}"] == "denied", f"缺 GRANT 被报成了 {st[f'表 {t}']}"

    assert "007_deskcore_table_grants.sql" in report["missing"]
    assert "007_deskcore_table_grants.sql" in report["denied"]
    assert report["errors"] == [], f"没发 GRANT 不是探测故障: {report['errors']}"
    assert report["ok"] is False


def test_function_permission_denied_is_still_an_error():
    """`permission denied for function` **不能**被认成 007 的事。

    两者都是 42501, 但补救的 SQL 完全不同 —— 007 一行函数权限都不管。认进来
    的话 doctor 会指挥人去跑一个解决不了问题的迁移。所以判据认的是
    "for table / for relation" 这句话, **不是**裸的错误码。
    """
    assert core.store.table_permission_denied(RuntimeError(_DENIED)) is True
    assert core.store.table_permission_denied(
        RuntimeError('{"code":"42501","message":"permission denied for '
                     'function deskcore_check_drafts"}')) is False

    def _boom(_args):
        raise RuntimeError("permission denied for function")

    report = core.migration_state(
        FakeClient(rows=_TABLES,
                   rpc_impl={**_ALL_RPCS, "deskcore_fingerprint_counts": _boom}))
    assert report["errors"] == ["004_deskcore_check_pushdown.sql"]
    assert report["denied"] == []


def test_grant_probe_stays_quiet_when_the_tables_are_not_there_yet():
    """001 都没跑时, 007 报 `unprobeable` 而不是 missing。

    001 里已经含着同一条 GRANT。这时再喊一句"007 也缺"只会让人以为要跑两个,
    而先跑 001 之后 007 本来就成了 no-op。
    """
    class _NoTables(FakeClient):
        def table(self, name):
            if name in core._MIGRATION_001_TABLES:
                raise RuntimeError(_PGRST205)
            return super().table(name)

    report = core.migration_state(_NoTables(rows=_TABLES, rpc_impl=_ALL_RPCS))
    assert _states(report)["draft_fingerprints 的 SELECT 权限"] == "unprobeable"
    assert "007_deskcore_table_grants.sql" not in report["missing"]
    assert "001_deskcore.sql" in report["missing"]


def test_doctor_says_the_table_is_there_and_the_grant_is_not(capsys):
    """`doctor` 的输出里要说清"表在, 缺的是 GRANT", 并且退出码 1。

    只打一行 `· migrations/007` 的话, 看的人没有任何线索知道这个和前面那些
    "建表"迁移不是一回事。
    """
    rc = cli._doctor(core, _Denied(rows=_TABLES, rpc_impl=_ALL_RPCS), None)
    out = capsys.readouterr().out
    assert rc == 1
    assert "007_deskcore_table_grants.sql" in out
    assert "缺的是 GRANT" in out, out
    assert "permission denied for table" in out, "原始报错要能看到"


def test_missing_table_is_missing_not_error():
    """缺表必须报 `missing`。

    ⚠️ **这条钉的是 codex 找出来的那个反向结论。** `store.rpc_missing` 只认
    "could not find the function" / "does not exist" / PGRST202 —— 而 PostgREST
    对缺表回的是 **PGRST205**，三个条件一个都不沾。于是一个**真的没跑 001**
    的库会被报成 `error` 并写着"不是「没跑迁移」"，正好说反，而这个命令存在的
    全部意义就是别说反。
    """
    class _NoTables(FakeClient):
        def table(self, name):
            if name in core._MIGRATION_001_TABLES:
                raise RuntimeError(_PGRST205)
            return super().table(name)

    report = core.migration_state(_NoTables(rows=_TABLES, rpc_impl=_ALL_RPCS))
    st = _states(report)
    for t in core._MIGRATION_001_TABLES:
        assert st[f"表 {t}"] == "missing", f"缺表被报成了 {st[f'表 {t}']}"
    assert "001_deskcore.sql" in report["missing"]
    assert "001_deskcore.sql" not in report["errors"]


def test_rpc_probes_keep_using_the_runtime_predicate():
    """RPC 那一路的判据必须仍然是 `store.rpc_missing` —— 与运行期同源。

    放宽是**只针对表/列**的：表/列没有运行期对应物（运行期不该因为缺表就降级）。
    RPC 有，所以那一路一放宽，就会出现"自检说 RPC 在、运行期判它不在"的分歧，
    而这个命令的立身之本就是不出这种分歧。
    """
    import inspect
    src = inspect.getsource(core.migration_state)
    # 三处 RPC 探测都不该显式传 predicate（默认就是 rpc_missing）
    rpc_calls = [ln for ln in src.splitlines() if "client.rpc(" in ln]
    assert len(rpc_calls) >= 3, rpc_calls
    assert "schema_object_missing" in src, "表/列那一路要用放宽后的判据"
    assert core.store.rpc_missing(RuntimeError(_PGRST205)) is False, (
        "rpc_missing 不该认缺表 —— 运行期缺表是真故障, 不是「该降级」")
    assert core.store.schema_object_missing(RuntimeError(_PGRST205)) is True
    assert core.store.schema_object_missing(RuntimeError(_PGRST204)) is True


def test_reserve_angles_rpc_is_probed():
    """001 装的 `deskcore_reserve_angles` 也要探。

    漏探它的代价是静默的：表都在 → doctor 报"001 到位"，而
    `store.reserve_angles` 每次判 RPC 不存在、降级成非原子发牌，于是两个人
    同时发牌能拿到同一组坐标，**两边都报成功**。
    """
    gone = {k: v for k, v in _ALL_RPCS.items() if k != "deskcore_reserve_angles"}
    st = _states(core.migration_state(FakeClient(rows=_TABLES, rpc_impl=gone)))
    assert "deskcore_reserve_angles" in st, "001 的发牌 RPC 没被探到"
    assert st["deskcore_reserve_angles"] == "missing"

    ok = FakeClient(rows=_TABLES, rpc_impl=_ALL_RPCS)
    assert _states(core.migration_state(ok))["deskcore_reserve_angles"] == "applied"

    # 探测必须是可证明的 no-op: _want=0 时函数体第一句就 RETURN, 连锁都不取。
    args = dict(next(a for n, a in ok.rpc_calls if n == "deskcore_reserve_angles"))
    assert args["_want"] == 0 and args["_candidates"] == []


def test_probe_errors_do_not_land_in_the_missing_list():
    """真故障不能进"还缺这些迁移"。

    进了的话 `_doctor()` 会打印"按这个顺序跑"，把人指去跑一遍根本不缺的 SQL
    —— 而同一份输出里那条 note 明明写着"不是「没跑迁移」"。**一个自检工具
    给出互相矛盾的结论，比它不存在更坏。**
    """
    def _boom(_args):
        raise RuntimeError("permission denied for function")

    sb = FakeClient(rows=_TABLES,
                    rpc_impl={**_ALL_RPCS, "deskcore_fingerprint_counts": _boom})
    report = core.migration_state(sb)

    assert report["errors"] == ["004_deskcore_check_pushdown.sql"]
    assert "004_deskcore_check_pushdown.sql" not in report["missing"]
    assert report["ok"] is False        # 照样判红, 只是补救方式不同


def test_doctor_prints_006_first_when_missing():
    """补救清单里 006 必须排最前 —— 与 runbook 的顺序一致。

    按字典序打印会把它排到最后，于是照着做的人会在"审稿按钮全报错"的状态下
    先跑完 002–005（其中 003 还要改 678 行数据）。**工具和文档给出不同的顺序，
    人只会信工具。**
    """
    import io, contextlib
    sb = FakeClient(
        rows={**_TABLES, "items": [{"id": PID, "updated_at": "t"}]},
        rpc_impl={},
        missing_columns={"items": {"decision_source", "reviewer_id", "decided_at"}})

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli._doctor(core, sb, None)
    out = buf.getvalue()

    assert rc == 1
    listed = [ln for ln in out.splitlines() if ln.strip().startswith("· migrations/")]
    assert listed, out
    assert core.MIGRATION_RUN_FIRST in listed[0], f"006 没排在第一条: {listed}"


def test_fingerprints_total_counts_every_row():
    """`fingerprints_total` 要数**全部**行，含 version_id 为空的那些。

    原来它是 `len(existing_fingerprint_version_ids(...))` —— 那个函数
    `.not_.is_("version_id","null")` 过滤掉空 version 的行、还去了重，也就是
    **恰恰数不到**写作台经 `commit_drafts` 写进来的那批（那批 version_id 就是
    空的），而 CLI 的说明文字还专门写着"含 commit_drafts 写进来的"。说反了。
    """
    rows = {
        **_TABLES,
        "draft_fingerprints": [
            {"id": "f1", "project_id": PID, "version_id": "v1"},
            {"id": "f2", "project_id": PID, "version_id": "v2"},
            # 写作台写进来的三行: version_id 为空
            {"id": "f3", "project_id": PID, "version_id": None},
            {"id": "f4", "project_id": PID, "version_id": None},
            {"id": "f5", "project_id": PID, "version_id": None},
        ],
        "items": [],
    }
    gap = core.backfill_gap(FakeClient(rows=rows), PID)
    assert gap["fingerprints_total"] == 5, (
        f"只数到 {gap['fingerprints_total']} —— 空 version_id 的那三行被漏掉了")
    assert gap["backfilled"] == 0        # items 是空的, 没有 eligible


def test_backfill_gap_scans_uncapped():
    """核对路径必须扫全量，不许沿用 backfill 的 5000 上限。

    沿用的话，一个 5000 条以上的项目在最新那 5000 条补齐之后就被报成
    "还差 0 / done"，而更老的历史稿从来没进过查重基线。**一个只看了前 5000 条
    的验收标准报出来的绿是假的。**
    """
    import inspect
    src = inspect.getsource(core.backfill_gap)
    assert "limit=None" in src, "backfill_gap 还在沿用默认上限"

    # 而且超过 backfill 自己的上限时要说出来, 不能默默报 done
    big = {**_TABLES, "draft_fingerprints": [], "items": [], "batches": []}
    gap = core.backfill_gap(FakeClient(rows=big), PID)
    assert "backfill_capped_warning" not in gap        # 小项目不该乱报
    assert core._BACKFILL_DEFAULT_CAP == 5000


def test_009_probes_cover_both_halves_and_cannot_write():
    """codex #81: 只探读的那一半, 部署了一半的库会被报成 applied, --write-tv 到运行时
    才炸。回填 RPC 用空 _links(UPDATE 一行不碰); 放锁 RPC 用 nil 项目 + 探针专用
    holder(那一行逻辑上不可能存在); 拿锁 RPC **不探** —— 探一次就真的写一行。"""
    sb = FakeClient(rows=_TABLES, rpc_impl=_ALL_RPCS)
    report = core.migration_state(sb)
    st = _states(report)
    for probe in ("deskcore_tv_notes", "deskcore_tv_backfill_lineage",
                  "表 ingest_locks", "deskcore_ingest_unlock"):
        assert st[probe] == "applied", probe
    calls = dict(sb.rpc_calls)
    assert calls["deskcore_tv_backfill_lineage"] == {"_links": []}
    assert calls["deskcore_ingest_unlock"]["_holder"] == "__doctor_probe__"
    assert calls["deskcore_ingest_unlock"]["_project_id"] == core._PROBE_NIL_UUID
    assert "deskcore_ingest_lock" not in calls, "拿锁 RPC 一探就会真写一行"

    # 少了回填 RPC → 009 报 missing, 不是 applied
    partial = {k: v for k, v in _ALL_RPCS.items() if k != "deskcore_tv_backfill_lineage"}
    report = core.migration_state(FakeClient(rows=_TABLES, rpc_impl=partial))
    assert "009_tv_links.sql" in report["missing"]


# ══════════════════════════════════════════════════════════════════════
# 8 · 011 的视图(发牌台账 → 版本 → TV 笔记 → tier, 2026-09-24)
# ══════════════════════════════════════════════════════════════════════

class _ViewFails(FakeClient):
    """其余都在, 只有 v_angle_outcomes 一读就报 ``err``。"""

    def __init__(self, err: str, **kw):
        super().__init__(**kw)
        self._err = err

    def table(self, name):
        if name == core._MIGRATION_011_VIEW:
            raise RuntimeError(self._err)
        return super().table(name)


def test_011_view_present_is_applied_and_absent_is_missing():
    st = _states(core.migration_state(FakeClient(rows=_TABLES, rpc_impl=_ALL_RPCS)))
    assert st["视图 v_angle_outcomes"] == "applied"

    gone = ('{"code":"PGRST205","message":"Could not find the table '
            "'autowriter.v_angle_outcomes' in the schema cache\"}")
    report = core.migration_state(_ViewFails(gone, rows=_TABLES, rpc_impl=_ALL_RPCS))
    assert "011_angle_outcomes_view.sql" in report["missing"]
    assert report["ok"] is False
    impact = next(c["impact"] for c in report["checks"]
                  if c["migration"] == "011_angle_outcomes_view.sql")
    # 视图不在最常见的原因之一是跑 011 时还没有 truth_vault —— 要写在 impact 里,
    # 否则人会以为 011 坏了。
    assert "truth_vault" in impact and "重跑 011" in impact


@pytest.mark.parametrize("err", [
    '{"code":"42501","message":"permission denied for view v_angle_outcomes"}',
    '{"code":"42501","message":"permission denied for relation v_angle_outcomes"}',
])
def test_011_view_without_grant_points_at_011_not_007(err):
    """视图在、GRANT 不在: 补救是重跑 011(它自己带 GRANT)。

    被禁止的两个形态: 报成 ``error``(PG 对视图说的是 "for view", 表那套判据不认,
    于是"探测本身失败"—— 把人打发去查连通性); 按"denied 一律记 007"聚合(007 一行
    视图权限都不管, 跑了也修不好)。
    """
    report = core.migration_state(_ViewFails(err, rows=_TABLES, rpc_impl=_ALL_RPCS))
    assert _states(report)["视图 v_angle_outcomes"] == "missing"
    assert "011_angle_outcomes_view.sql" in report["missing"]
    assert "007_deskcore_table_grants.sql" not in report["missing"], report["missing"]
    assert report["errors"] == [] and report["denied"] == []
    note = next(c["note"] for c in report["checks"]
                if c["migration"] == "011_angle_outcomes_view.sql")
    assert "重跑 011" in note


def test_rule_compiles_missing_grant_points_to_015():
    class DeniedCompiles(FakeClient):
        def _execute(self, q):
            if q.table_name == "rule_compiles":
                raise RuntimeError('42501 permission denied for table rule_compiles')
            return super()._execute(q)

    report = core.migration_state(DeniedCompiles(rows=_TABLES, rpc_impl=_ALL_RPCS))
    assert "015_rule_compiles.sql" in report["missing"]
    assert "007_deskcore_table_grants.sql" not in report["missing"]


def test_016_is_reported_unprobeable_with_the_sql_that_checks_it():
    """016 只换了 deskcore_tv_notes 的函数体(飞书里已删的篇不返回), 签名一个字没动 —— 009 那条 RPC 探测报
    applied 说明不了 016 跑过。被禁止的形态: 拿「RPC 在」冒充 016 applied(那样在 016 之前打开补录目标, 已删的篇
    会被补录成副本, 而 doctor 一片绿)。所以它必须是 unprobeable、交出查函数体和视图的那句 SQL, 且不让报告变红。"""
    sb = FakeClient(rows=_TABLES, rpc_impl=_ALL_RPCS)
    report = core.migration_state(sb)
    rows = [c for c in report["checks"] if c["migration"] == "016_tv_notes_skip_vanished.sql"]
    assert len(rows) == 1 and rows[0]["state"] == "unprobeable", rows
    assert core.MIGRATION_TV_NOTES_VANISHED == "016_tv_notes_skip_vanished.sql"
    assert core.MIGRATION_016_PROBE_SQL in rows[0]["note"]
    assert "v_notes_vanished" in core.MIGRATION_016_PROBE_SQL
    assert "to_regclass('truth_vault.v_notes_vanished')" in core.MIGRATION_016_PROBE_SQL
    assert "补录" in rows[0]["impact"]
    assert report["ok"] is True and "016_tv_notes_skip_vanished.sql" not in report["missing"]
    # 016 不多调一次 RPC: deskcore_tv_notes 只有 009 那一次(不存在的 TV 项目, 返回空)
    assert [n for n, _ in sb.rpc_calls].count("deskcore_tv_notes") == 1


def test_019_is_reported_unprobeable_with_the_sql_that_checks_both_tokens():
    """019 只换了 deskcore_check_drafts / deskcore_commit_fingerprints 取候选的那一步, 签名一个字没动 —— 004 / 005 那几条
    RPC 探测报 applied 说明不了 019 跑过。被禁止的形态: 拿「RPC 在」冒充 019 applied; 以及为了探它去调一次这两条函数
    (commit 那条会写库)。所以它必须是 unprobeable、交出查函数体的那句 SQL(两个记号都查、先剥注释), 且不让报告变红:
    缺席只是慢, 结论不变。"""
    sb = FakeClient(rows=_TABLES, rpc_impl=_ALL_RPCS)
    report = core.migration_state(sb)
    rows = [c for c in report["checks"] if c["migration"] == "019_dedup_gin_first.sql"]
    assert len(rows) == 1 and rows[0]["state"] == "unprobeable", rows
    assert core.MIGRATION_DEDUP_GIN_FIRST == "019_dedup_gin_first.sql"
    probe = core.MIGRATION_019_PROBE_SQL
    assert probe in rows[0]["note"]
    # 两个记号缺一个就退回慢路, 所以两列都要查; 注释里也写着这两个词, 不剥注释会报假的 true
    assert "cand AS MATERIALIZED (" in probe and "f.ngram_hashes && (SELECT ng)" in probe
    assert probe.count(r"regexp_replace(p.prosrc, '--[^\n]*', '', 'g')") == 2
    assert "deskcore_check_drafts" in probe and "deskcore_commit_fingerprints" in probe
    assert "结论不变" in rows[0]["impact"] and "慢" in rows[0]["impact"]
    assert report["ok"] is True and "019_dedup_gin_first.sql" not in report["missing"]
    # 019 不为自己多调一次这两条函数: 各只有 004 / 005 探签名的那一次
    calls = [n for n, _ in sb.rpc_calls]
    assert calls.count("deskcore_check_drafts") == 1 and calls.count("deskcore_commit_fingerprints") == 1


# ══════════════════════════════════════════════════════════════════════
# 9 · 025 的规则改动留痕(2026-12-08): 表 + 改档位 / 撤销两个函数, 只授 service_role。今天没有代码用它
# ══════════════════════════════════════════════════════════════════════

_025_PROBES = ("表 rule_edits",
               "deskcore_rule_set_state(via 为空的探测, 不写行)",
               "deskcore_rule_undo(via 为空的探测, 不写行)")
_025_TRIGGERS = "rule_edits 只追加的两个触发器(ALWAYS)"


class _RuleEditsFails(FakeClient):
    """其余都在, 只有 rule_edits 一读就报 ``err``。"""

    def __init__(self, err: str, **kw):
        super().__init__(**kw)
        self._err = err

    def table(self, name):
        if name == core._MIGRATION_025_TABLE:
            raise RuntimeError(self._err)
        return super().table(name)


def test_025_applied_reads_only_ids_and_each_function_once():
    sb = FakeClient(rows=_TABLES, rpc_impl=_ALL_RPCS)
    report = core.migration_state(sb)
    st = _states(report)
    for probe in _025_PROBES:
        assert st[probe] == "applied", (probe, st[probe])
    assert st[_025_TRIGGERS] == "unprobeable"
    assert report["ok"] is True and core.MIGRATION_RULE_EDITS not in report["missing"]
    assert core.MIGRATION_RULE_EDITS == "025_rule_edits.sql"
    # 表上只有一次读, 只取编号: before / after 里是规则原文, doctor 不读
    assert [(c["op"], c["cols"]) for c in sb.calls if c["table"] == "rule_edits"] == [("select", "id")]
    calls = [n for n, _ in sb.rpc_calls]
    # 各两次: 025 那一行(不带 _team_id)、027 那一行(set_state 10 参, 2026-12-10 规定页的停用 / 恢复调的就是它;
    # undo 8 参, 12-11 「最近改过的」里的撤销调的就是它)
    assert calls.count("deskcore_rule_set_state") == 2 and calls.count("deskcore_rule_undo") == 2
    rows = {c["probe"]: c for c in report["checks"] if c["migration"] == core.MIGRATION_RULE_EDITS}
    assert core.MIGRATION_025_PROBE_SQL in rows[_025_TRIGGERS]["note"]
    impact = rows["表 rule_edits"]["impact"]
    assert impact == core.RULE_EDITS_IMPACT
    assert "规定页的停用 / 恢复和「最近改过的」撤销用它" in impact and "这个链接现在不能改规则" in impact
    assert "「最近改过的」那一块写「这次没读到」" in impact and "对话里改" in impact
    assert not any("今天没有代码" in c["impact"] for c in report["checks"]), "12-10 起规定页用它了"


def test_025_missing_table_or_function_is_missing_not_error():
    """没跑 025 的库(12-08 之前的生产库)的形状: 表和两个函数都报 missing、进「还缺这些迁移」, 不是 error。"""
    gone = ('{"code":"PGRST205","message":"Could not find the table '
            "'autowriter.rule_edits' in the schema cache\"}")
    bare = {k: v for k, v in _ALL_RPCS.items() if k not in core._MIGRATION_025_RPC_ARGS}
    report = core.migration_state(_RuleEditsFails(gone, rows=_TABLES, rpc_impl=bare))
    st = _states(report)
    for probe in _025_PROBES:
        assert st[probe] == "missing", (probe, st[probe])
    # 函数不在, 027 那一行(规定页调的 10 参版)也是 missing
    assert report["missing"] == [core.MIGRATION_RULE_EDITS, core.MIGRATION_WRITER_LAYERS] and report["errors"] == []
    assert report["ok"] is False

    # 只少一个函数(删了、换了签名): 照样报 missing —— 只探表的话这里会是一片绿
    for fn in core._MIGRATION_025_RPC_ARGS:
        partial = {k: v for k, v in _ALL_RPCS.items() if k != fn}
        report = core.migration_state(FakeClient(rows=_TABLES, rpc_impl=partial))
        assert _states(report)[f"{fn}(via 为空的探测, 不写行)"] == "missing"
        # 027 那一段也各探一次这两个函数(规定页调的签名), 少了哪个 027 也是 missing
        assert report["missing"] == [core.MIGRATION_RULE_EDITS, core.MIGRATION_WRITER_LAYERS]


def test_025_table_without_grant_points_at_025_not_007():
    """表在、GRANT 不在: 补救是重跑 025(它自己带 GRANT), 同 015 / 018。"""
    err = '{"code":"42501","message":"permission denied for table rule_edits"}'
    report = core.migration_state(_RuleEditsFails(err, rows=_TABLES, rpc_impl=_ALL_RPCS))
    assert _states(report)["表 rule_edits"] == "missing"
    assert report["missing"] == [core.MIGRATION_RULE_EDITS]
    assert report["denied"] == [] and report["errors"] == []
    note = next(c["note"] for c in report["checks"] if c["probe"] == "表 rule_edits")
    assert "重跑 025" in note


@pytest.mark.parametrize("err", [
    _PgError("42501", "no caller identity"),               # 第一句挪走了, 先撞上身份那一句
    _PgError("22023", "by_name must not be empty"),        # 第一句挪走了, 先撞上名字那一句: 码一样, 话不一样
    _PgError("P0001", "via must be page or chat"),         # 话一样, 码不一样
    _PgError("42501", "permission denied for function deskcore_rule_undo"),   # EXECUTE 被收回
])
def test_025_only_the_via_guard_counts_as_present(err):
    """只认第一句那一个报错(22023 + 那句话)。别的报错既不是「在」, 也不是「没跑迁移」: 报 error。"""
    def boom(_args):
        raise err

    report = core.migration_state(FakeClient(rows=_TABLES,
                                             rpc_impl={**_ALL_RPCS, "deskcore_rule_undo": boom}))
    assert _states(report)["deskcore_rule_undo(via 为空的探测, 不写行)"] == "error"
    # 027 那一段探 8 参的同一个函数(2026-12-11 撤销调的), 同一个报错, 同样是 error
    assert report["errors"] == [core.MIGRATION_RULE_EDITS, core.MIGRATION_WRITER_LAYERS]
    assert core.MIGRATION_RULE_EDITS not in report["missing"]


def _025_sql() -> str:
    return (REPO_ROOT / "migrations" / core.MIGRATION_RULE_EDITS).read_text(encoding="utf-8")


def _final_sql_of(fn: str) -> str:
    """最后定义 ``fn`` 的那个增量(不算基线)。

    025 的文件头说后面的迁移会 CREATE OR REPLACE deskcore_rule_undo(签名不变); 那以后生产库上是最后那一版,
    探测要对着它核。判法同 test_baseline_parity 的 test_final_source_really_points_at_the_last_increment。
    """
    pat = re.compile(r"^CREATE (?:OR REPLACE )?FUNCTION (?:autowriter\.)?" + re.escape(fn) + r"\s*\(", re.M)
    files = [f for f in sorted((REPO_ROOT / "migrations").glob("0*.sql"))
             if f.name != "000_baseline.sql" and pat.search(f.read_text(encoding="utf-8"))]
    assert files, f"没有任何增量定义 {fn}"
    return files[-1].read_text(encoding="utf-8")


def test_025_probe_matches_the_real_sql():
    """表名、列名、参数名、「第一句就拒」都去真 SQL 里核, 不问假件(函数对着最后定义它的那个增量)。

    假件不校验列名和参数名(见 test_the_001_probe_column_actually_exists_on_every_table): 列名写错, PostgREST 报
    `column ... does not exist`; 参数名写错、或少了一个没有默认值的, PostgREST 找不到函数(PGRST202) —— 两种都被认成
    迁移没跑, 在一个跑过 025 的库上把人打发去重跑。第一句要是换了, 探测就认不出那句报错(报 error), 「不写行」也只剩
    后面的 NULL 撑着。
    """
    sql = _025_sql()
    m = re.search(r"CREATE TABLE IF NOT EXISTS autowriter\." + core._MIGRATION_025_TABLE + r"\s*\((.*?)\n\);",
                  sql, re.S)
    assert m, "025 里找不到 rule_edits 的建表语句 —— 改名了就同步改 core._MIGRATION_025_TABLE"
    cols = set(re.findall(r"^    ([a-z_]+)\s+[A-Z]", m.group(1), re.M))
    assert core._MIGRATION_025_PROBE_COLUMN in cols, sorted(cols)

    for fn, args in core._MIGRATION_025_RPC_ARGS.items():
        fm = re.search(r"CREATE OR REPLACE FUNCTION autowriter\." + fn + r"\((.*?)\)\nRETURNS.*?\nBEGIN\n(.*?)\n\$\$;",
                       _final_sql_of(fn), re.S)
        assert fm, f"最后定义 {fn} 的那个增量里找不到它(写法变了就同步改这条正则)"
        params = [ln.strip().rstrip(",") for ln in fm.group(1).splitlines() if ln.strip()]
        names = {p.split()[0] for p in params}
        required = {p.split()[0] for p in params if " DEFAULT " not in p}
        assert required <= set(args) <= names, (fn, sorted(args), sorted(required), sorted(names))
        first = [ln.strip() for ln in fm.group(2).splitlines() if ln.strip()][:2]
        assert first == ["IF _via IS NULL OR _via NOT IN ('page', 'chat') THEN",
                         f"RAISE EXCEPTION '{core._MIGRATION_025_GUARD}' USING ERRCODE = '22023';"], (fn, first)

    for trigger in ("rule_edits_append_only", "rule_edits_no_truncate"):
        assert f"'{trigger}'" in core.MIGRATION_025_PROBE_SQL
        assert f"CREATE OR REPLACE TRIGGER {trigger}\n" in sql
        assert f"\nALTER TABLE autowriter.rule_edits ENABLE ALWAYS TRIGGER {trigger};" in sql


# ══════════════════════════════════════════════════════════════════════
# 10 · 027 的多写手分层(2026-12-09, W-76 / D-208): memories.layer + 6 参 style_cas
# ══════════════════════════════════════════════════════════════════════

_027_PROBES = ("memories 的 layer 列",
               "deskcore_save_style_cas(6 参, 含 _team_id)")


def test_027_applied_reads_only_id_and_layer_and_probes_6_arg_style_cas():
    sb = FakeClient(rows=_TABLES, rpc_impl=_ALL_RPCS)
    report = core.migration_state(sb)
    st = _states(report)
    for probe in _027_PROBES:
        assert st[probe] == "applied", (probe, st[probe])
    assert core.MIGRATION_WRITER_LAYERS == "027_writer_layers.sql"
    assert core.MIGRATION_WRITER_LAYERS not in report["missing"]
    assert [(c["op"], c["cols"]) for c in sb.calls if c["table"] == "memories"] == [("select", "id,layer")]
    style_calls = [args for name, args in sb.rpc_calls if name == "deskcore_save_style_cas"]
    assert any("_team_id" in a and a.get("_notes") == "" for a in style_calls), style_calls


def test_027_missing_layer_column_or_old_5_arg_style_cas_reports_missing():
    # 缺 memories.layer 列
    sb1 = FakeClient(rows=_TABLES, rpc_impl=_ALL_RPCS, missing_columns={"memories": {"layer"}})
    rep1 = core.migration_state(sb1)
    assert _states(rep1)["memories 的 layer 列"] == "missing"
    assert core.MIGRATION_WRITER_LAYERS in rep1["missing"] and rep1["errors"] == []

    # 停在 021(5 参 style_cas, 不接受 _team_id)
    def old_style_cas(args):
        if "_team_id" in args:
            raise RuntimeError("PGRST202 Could not find the function autowriter.deskcore_save_style_cas(_team_id)")
        return []
    sb2 = FakeClient(rows=_TABLES, rpc_impl={**_ALL_RPCS, "deskcore_save_style_cas": old_style_cas})
    rep2 = core.migration_state(sb2)
    st2 = _states(rep2)
    assert st2["deskcore_save_style_cas(空笔记探测, 不写行)"] == "applied"
    assert st2["deskcore_save_style_cas(6 参, 含 _team_id)"] == "missing"
    assert rep2["missing"] == [core.MIGRATION_WRITER_LAYERS] and rep2["errors"] == []


_027_SET_STATE = "deskcore_rule_set_state(10 参, 含 _team_id / _team_rule_admin; via 为空的探测, 不写行)"


def test_027_probes_the_10_arg_rule_set_state_the_rules_page_calls():
    """2026-12-10 规定页上的停用 / 恢复调 027 的 10 参 deskcore_rule_set_state: doctor 另探一次, 带上 _by_key / _team_id /
    _team_rule_admin, 全是 NULL, 只认第一句 `_via` 为空的 22023(写不了东西)。只跑过 025 的库(7 参)上报 027 missing。"""
    sb = FakeClient(rows=_TABLES, rpc_impl=_ALL_RPCS)
    report = core.migration_state(sb)
    row = next(c for c in report["checks"] if c["probe"] == _027_SET_STATE)
    assert row["state"] == "applied" and row["migration"] == core.MIGRATION_WRITER_LAYERS
    assert row["impact"] == core.RULE_EDITS_IMPACT
    ten = [a for n, a in sb.rpc_calls if n == "deskcore_rule_set_state" and "_team_rule_admin" in a]
    assert len(ten) == 1 and set(ten[0]) == set(core._MIGRATION_027_RULE_SET_STATE_ARGS)
    assert {"_by_key", "_team_id", "_team_rule_admin"} <= set(ten[0]) and all(v is None for v in ten[0].values())

    def only_025(args):         # 7 参版: PostgREST 找不到带 _team_id 的签名
        if "_team_id" in args or "_team_rule_admin" in args:
            raise RuntimeError("PGRST202 Could not find the function autowriter.deskcore_rule_set_state(_team_id)")
        return _rule_fn_guard(args)
    rep = core.migration_state(FakeClient(rows=_TABLES, rpc_impl={**_ALL_RPCS, "deskcore_rule_set_state": only_025}))
    st = _states(rep)
    assert st[_027_SET_STATE] == "missing" and st["deskcore_rule_set_state(via 为空的探测, 不写行)"] == "applied"
    assert rep["missing"] == [core.MIGRATION_WRITER_LAYERS] and rep["errors"] == []

    # 过了第一句(参数变了能写东西)或者别的报错: error, 不是 applied
    def other(args):
        raise _PgError("42501", "permission denied")
    rep = core.migration_state(FakeClient(rows=_TABLES, rpc_impl={**_ALL_RPCS, "deskcore_rule_set_state": other}))
    assert _states(rep)[_027_SET_STATE] == "error"

