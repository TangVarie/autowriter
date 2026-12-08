"""在**真的 PostgreSQL** 上把整套 schema 跑一遍, 并逐例比对 SQL 与 Python。

⚠️ 这个文件**不是 pytest 用例**(所以没叫 test_*.py, pytest 不会收集它)。
它需要一个活的 PostgreSQL, 由 CI 里那一步单独起。本地跑法见文件末尾。

── 它验的三件事 ──────────────────────────────────────────────────────────

**① 基线 DDL 真的跑得起来**(审计 SUP-010)。``migrations/000_baseline.sql``
原来是 db.py 里一个 1162 行的 Python 字符串, 从来没有任何代码执行过它 ——
所以也从来没有任何东西验证过它。代价是真实发生过的: 修 COR-014 时发现它里面
那份 ``deskcore_commit_fingerprints`` 还带着 ``migrations/001`` 早就修好的 bug,
于是每个**新环境**都会带着一个老 bug 出生, 而没人会发现。

**② 基线 + 增量迁移能叠在一起**。空库 → 000 → 001..005 全部执行成功。
这才是"消双写"真正的意思: 不是只留一份, 而是**让两份必须对得上, 对不上就报错**。

**③ 下推 SQL 与 Python 算出来的数一样**(审计 COR-014)。两条路径不一致是最坏的
失败形态 —— 各自看都正常, 只有对比才看得见。

写 COR-014 那个迁移时, "读代码 + 肉眼 review" 漏掉了两个 bug, 两个都是真跑一次
就当场炸的: ``WITH`` 的作用域只有一条语句; 两个 CTE 之间漏了逗号。plpgsql 的
函数体对 Python 来说只是个字符串, 没有任何静态检查够得着它。

── Supabase shim ─────────────────────────────────────────────────────────
裸 PostgreSQL 上没有 ``auth.uid()``、没有 ``anon``/``authenticated``/
``service_role`` 三个角色、也没有 pgvector。这里给最小替身让 DDL 跑得动。
**被 shim 掉的东西不算验过** —— 向量那一路本来就不在本文件的比对范围内。
"""

from __future__ import annotations

import datetime
import json
import os
import random
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from deskcore import fingerprint as fp     # noqa: E402
from deskcore import core                 # noqa: E402
import db as _awdb                        # noqa: E402

PGHOST = sys.argv[1] if len(sys.argv) > 1 else "/tmp/awpg"
PGPORT = sys.argv[2] if len(sys.argv) > 2 else "55432"
PSQL = ["psql", "-h", PGHOST, "-p", PGPORT, "-U", "postgres", "-v", "ON_ERROR_STOP=1"]

PID = "11111111-1111-1111-1111-111111111111"
UID = "22222222-2222-2222-2222-222222222222"
PID_OTHER = "33333333-3333-3333-3333-333333333333"     # 019: 别的项目里的稿子不许算进来

POOL = ("的一是在不了有和人这中大为上个国我以要他时来用们生到作地于出就分对成会"
        "可主发年动同工也能下过子说产种面而方后多定行学法所民得经十三之进着等部"
        "度家电力里如水化高自二理起小物现实加量都两体制机当使点从业本去把性好应")


def _psql(db: str | None = None) -> list[str]:
    """``db`` 留空 = 用连接串默认库。给 ``_check_no_stale_overloads`` 用的:
    它要另起一个只有历史签名的库, 不能污染主库。"""
    return PSQL + (["-d", db] if db else [])


def sql(text: str, db: str | None = None) -> str:
    r = subprocess.run(_psql(db) + ["-tAc", text], capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"SQL 失败:\n{r.stderr[-3000:]}")
    return r.stdout.strip()


# 每次 psql 调用都是一个新 session, 所以 search_path 要**逐文件**带上。
# Supabase 的 SQL Editor 默认就有 extensions 在 search_path 里, DDL 里那些
# 不带前缀的 uuid_generate_v4() / 裸表名靠的正是它。这里对齐同一条件。
_SEARCH_PATH = "SET search_path = autowriter, extensions, public;\n"


def run_sql_text(text: str, label: str, db: str | None = None) -> None:
    r = subprocess.run(_psql(db), input=_SEARCH_PATH + text,
                       capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"{label} 执行失败:\n{r.stderr[-4000:]}")


def _shim(text: str) -> str:
    """把 Supabase / pgvector 专有的东西换成裸 PG 上跑得动的最小替身。

    ⚠️ 每一处替换都意味着**那一部分没有被真的验证**。所以只换到"能跑"为止,
    不多换一行 —— 换得越多, 这个 harness 报的绿就越不值钱。
    """
    # pgvector: 装不了, 用 text 域顶替。带维度的 vector(768) 也一起换掉。
    text = re.sub(r"CREATE EXTENSION IF NOT EXISTS vector[^;]*;", "", text)
    text = re.sub(r"\bvector\(\d+\)", "extensions.vector", text)
    # ivfflat 索引需要真的 pgvector, 整条去掉(余弦那一路不在比对范围内)
    text = re.sub(r"CREATE INDEX[^;]*USING ivfflat[^;]*;", "", text)
    # migrations/001 里有个 DO $guard$ 块, 检查 vector 扩展确实装在 extensions
    # schema。**它是对的、而且很重要**(装错地方会让定稿入库在运行时才挂), 但这里
    # 根本没装真的 pgvector, 所以它必然触发。整块拿掉。
    # ⚠️ 也就是说"vector 装在哪"这件事**本 harness 验不了** —— 它只能靠真库上
    #    跑迁移时那个 guard 自己把关。
    text = re.sub(r"DO \$guard\$.*?\$guard\$;", "", text, flags=re.S)
    return text


SHIMS = """
DO $r$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='anon')
    THEN CREATE ROLE anon; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='authenticated')
    THEN CREATE ROLE authenticated; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='service_role')
    THEN CREATE ROLE service_role; END IF;
END $r$;

DROP SCHEMA IF EXISTS autowriter CASCADE;
DROP SCHEMA IF EXISTS extensions CASCADE;
DROP SCHEMA IF EXISTS auth CASCADE;
-- 上一次本地运行半路退出时会把 truth_vault 替身留下; 不清的话「没有 truth_vault
-- 时 RPC 返回空」那条会被上一次的残留判红。CI 每次是新库, 这行只对本地重跑有用。
DROP SCHEMA IF EXISTS truth_vault CASCADE;
-- 026 的 strategy 替身同理(TV 的 schema, 不归本仓建); 也只对本地重跑有用。
DROP SCHEMA IF EXISTS strategy CASCADE;
CREATE SCHEMA autowriter;
CREATE SCHEMA extensions;
CREATE SCHEMA auth;

CREATE EXTENSION IF NOT EXISTS "uuid-ossp" WITH SCHEMA extensions;

-- Supabase 的 auth.uid(): RLS policy 里到处在用。这里回 NULL 就够 ——
-- 本 harness 全程用 superuser 跑, policy 不会被求值。
CREATE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql STABLE
  AS $x$ SELECT NULL::uuid $x$;

-- pgvector 的最小替身。**向量那一路因此不算验过**。
CREATE DOMAIN extensions.vector AS text;
CREATE FUNCTION extensions."<=>"(extensions.vector, extensions.vector)
  RETURNS float8 LANGUAGE sql IMMUTABLE AS $x$ SELECT 1.0::float8 $x$;
CREATE OPERATOR extensions.<=> (
  LEFTARG = extensions.vector, RIGHTARG = extensions.vector,
  FUNCTION = extensions."<=>");

SET search_path = autowriter, extensions, public;
"""


def doc(rng: random.Random, n: int) -> str:
    return "".join(f"这一段说的是{''.join(rng.choice(POOL) for _ in range(18))}。"
                   for _ in range(n))


def prefix(text: str, n: int) -> str:
    return "。".join(text.split("。")[:n]) + "。"


def pg_array(hs) -> str:
    return "{" + ",".join(sorted(hs)) + "}"


def payload(hs) -> str:
    return json.dumps([{"opening_hash": "zz", "ngram_hashes": sorted(hs),
                        "title_embedding": None}], ensure_ascii=False)


def main() -> int:
    bad = 0

    # ── ① 基线 + ② 增量迁移 ────────────────────────────────────────────
    run_sql_text(SHIMS, "Supabase shim")
    print("  ✓ Supabase shim 就位(roles / auth.uid / uuid-ossp / vector 替身)")

    files = sorted((REPO / "migrations").glob("*.sql"))
    assert files, "migrations/ 下一个 .sql 都没有 —— 路径写错了?"
    for f in files:
        run_sql_text(_shim(f.read_text(encoding="utf-8")), f.name)
        print(f"  ✓ {f.name}")
    print(f"  ✓ 基线 + {len(files) - 1} 个增量迁移在空库上叠起来了(审计 SUP-010)")

    # 抽查几张表 / 几个函数真的建出来了 —— 免得 shim 把整段吃掉还报绿
    for tbl in ("projects", "items", "versions", "memories", "jobs",
                "draft_fingerprints", "angle_ledger",
                "tv_project_map", "tv_note_links", "ingest_locks",    # 009
                "rule_compiles",                                      # 015
                "draft_snapshots"):                                   # 018
        n = sql("SELECT count(*) FROM information_schema.tables "
                f"WHERE table_schema='autowriter' AND table_name='{tbl}';")
        if n != "1":
            print(f"  [FAIL] 表 {tbl} 没建出来")
            bad += 1
    for fn in ("deskcore_check_drafts", "deskcore_commit_fingerprints",
               "deskcore_reserve_angles", "claim_one_job",
               "update_calibration_notes_cas", "deskcore_fingerprint_counts",
               "deskcore_tv_notes", "deskcore_tv_backfill_lineage",
               "deskcore_ingest_lock", "deskcore_ingest_unlock",     # 009
               "deskcore_tv_clear_lineage",                          # 017
               "deskcore_strategy_current"):                         # 026
        n = sql("SELECT count(*) FROM pg_proc p JOIN pg_namespace ns "
                "ON ns.oid = p.pronamespace "
                f"WHERE ns.nspname='autowriter' AND p.proname='{fn}';")
        if n == "0":
            print(f"  [FAIL] 函数 {fn} 没建出来")
            bad += 1
    # 决策出处那三列(审计 COR-004 / COR-007)。**基线和增量都要有** ——
    # migrations/README 的规矩是加列两边都改, 而这个 harness 跑的正是
    # 000 → 001..N, 只改一边的话这里就该红。
    for col in ("decision_source", "reviewer_id", "decided_at",
                "decision_note", "decided_within_s"):          # 后两列: 012
        n = sql("SELECT count(*) FROM information_schema.columns "
                f"WHERE table_schema='autowriter' AND table_name='items' "
                f"AND column_name='{col}';")
        if n != "1":
            print(f"  [FAIL] items.{col} 没建出来 —— 000 与 006/012 只改了一边?")
            bad += 1
    # 020: 回流闸的四列。基线和增量都要有、类型一样、都可空(没有默认值: 没判过的行就是 NULL, 读的一方当「没有结论」)。
    for col, typ in (("origin", "text"), ("gate", "text"), ("gate_reasons", "jsonb"),
                     ("gate_at", "timestamp with time zone")):
        got = sql("SELECT data_type || '/' || is_nullable || '/' || coalesce(column_default, '-') "
                  "FROM information_schema.columns WHERE table_schema='autowriter' "
                  f"AND table_name='tv_note_links' AND column_name='{col}';")
        if got != f"{typ}/YES/-":
            print(f"  [FAIL] tv_note_links.{col} 该是 {typ}、可空、没有默认值, 得到 {got!r} —— 000 与 020 只改了一边?")
            bad += 1
    # 022: 底稿上的曝光记录那一列。基线和增量都要有、jsonb、可空、没有默认值(NULL = 那次查重时不知道)。
    got = sql("SELECT data_type || '/' || is_nullable || '/' || coalesce(column_default, '-') "
              "FROM information_schema.columns WHERE table_schema='autowriter' "
              "AND table_name='draft_snapshots' AND column_name='lesson_exposure';")
    if got != "jsonb/YES/-":
        print(f"  [FAIL] draft_snapshots.lesson_exposure 该是 jsonb、可空、没有默认值, 得到 {got!r} —— 000 与 022 只改了一边?")
        bad += 1
    # CHECK 的取值集合必须和 db.DecisionSource 对得上。两边各写一份迟早漂,
    # 而漂了的表现是"写进去被数据库拒", 出现在离现场很远的地方。
    for src in sorted(_awdb._DECISION_SOURCES):
        try:
            sql(f"INSERT INTO autowriter.items (id, user_id, status, decision_source) "
                f"VALUES (gen_random_uuid(), '{UID}', 'pending', '{src}');")
        except SystemExit:
            print(f"  [FAIL] db.DecisionSource 有 {src!r}, 但 006 的 CHECK 不认")
            bad += 1
    sql(f"DELETE FROM autowriter.items WHERE user_id='{UID}';")
    if not bad:
        print("  ✓ 抽查的 12 张表 + 12 个函数 + 决策出处三列都在, "
              "且 CHECK 与 db.DecisionSource 一致")

    # ── ①'' 009 的跨 schema RPC 在【没有 truth_vault】的库上要能调、且干净返回空 ──
    # 本地 harness 与 fresh install 都没有 truth_vault; 函数靠 to_regclass 守着。
    # 这里问的是"守卫真的生效"而不是"函数建出来了"(上面那条已经问过)。
    n = sql("SELECT count(*) FROM autowriter.deskcore_tv_notes('SPX_phase1', NULL, NULL, 5);")
    if n != "0":
        print(f"  [FAIL] deskcore_tv_notes 在没有 truth_vault 的库上应返回空, 得到 {n!r}")
        bad += 1
    n = sql("SELECT autowriter.deskcore_tv_backfill_lineage("
            "'[{\"note_id\":\"x\",\"version_id\":\"11111111-1111-1111-1111-111111111111\"}]'::jsonb);")
    if n != "0":
        print(f"  [FAIL] deskcore_tv_backfill_lineage 在没有 truth_vault 的库上应返回 0, 得到 {n!r}")
        bad += 1
    n = sql("SELECT autowriter.deskcore_tv_clear_lineage("
            "'[{\"note_id\":\"x\",\"version_id\":\"11111111-1111-1111-1111-111111111111\"}]'::jsonb) = '[]'::jsonb;")
    if n != "t":
        print(f"  [FAIL] deskcore_tv_clear_lineage(017) 在没有 truth_vault 的库上应返回 [], 得到 {n!r}")
        bad += 1
    if not bad:
        print("  ✓ 009 / 017 的跨 schema RPC 在没有 truth_vault 的库上干净返回空")

    # ── ①″ 再给它一个【有】truth_vault 的库: 读得到、回填只填 NULL 的行 ──
    # 只建 notes 里两个函数碰到的那几列 —— 这不是 TV 的 schema, 只是让守卫之外
    # 那条真正的路径也跑一次(动态 SQL 在 CREATE 时不解析, 拼错列名只会在这里炸)。
    # last_seen_* 往后那几列和 flywheel_lesson_annotations 是 TV 的 v_notes_vanished 视图要读的
    # (016 用它; 视图在 _check_tv_notes_skip_vanished 里才建), 类型照生产库; 默认 NULL, 上面
    # 这几条断言不受影响。
    run_sql_text("""
        DROP SCHEMA IF EXISTS truth_vault CASCADE;
        CREATE SCHEMA truth_vault;
        CREATE TABLE truth_vault.notes (
            note_id TEXT PRIMARY KEY, project_id TEXT, publish_time TIMESTAMP,
            tier TEXT, raw_content TEXT, title TEXT, body TEXT,
            source_autowriter_item_id UUID, source_autowriter_version_id UUID,
            created_at TIMESTAMP DEFAULT now(),
            publish_url TEXT, last_seen_run_id TEXT, last_seen_at TIMESTAMPTZ,
            synced_to_ssll_at TIMESTAMP, synced_to_aw_at TIMESTAMP,
            essence_annotated_at TIMESTAMP);
        CREATE TABLE truth_vault.flywheel_lesson_annotations (note_id TEXT);
        INSERT INTO truth_vault.notes (note_id, project_id, publish_time, tier, raw_content)
        VALUES ('a', 'SPX_phase1', '2026-09-10 08:00', '爆', '【标题】甲 【正文】正文甲'),
               ('b', 'SPX_phase1', '2026-09-11 08:00', '趴', '【标题】乙 【正文】正文乙'),
               ('c', 'OTHER', '2026-09-11 08:00', NULL, 'x');
        UPDATE truth_vault.notes SET source_autowriter_version_id = '22222222-2222-2222-2222-222222222222'
         WHERE note_id = 'b';
    """, "truth_vault 替身")
    n = sql("SELECT string_agg(note_id, ',' ORDER BY note_id) "
            "FROM autowriter.deskcore_tv_notes('SPX_phase1', NULL, NULL, 10);")
    if n != "a,b":
        print(f"  [FAIL] deskcore_tv_notes 该读到 a,b(按项目过滤), 得到 {n!r}")
        bad += 1
    n = sql("SELECT string_agg(note_id, ',') "
            "FROM autowriter.deskcore_tv_notes('SPX_phase1', NULL, 'a', 10);")
    if n != "b":
        print(f"  [FAIL] deskcore_tv_notes 的 keyset 翻页(_after='a')该只回 b, 得到 {n!r}")
        bad += 1
    n = sql('SELECT autowriter.deskcore_tv_backfill_lineage(\'['
            '{"note_id":"a","version_id":"11111111-1111-1111-1111-111111111111","item_id":null},'
            '{"note_id":"b","version_id":"33333333-3333-3333-3333-333333333333","item_id":null}'
            ']\'::jsonb);')
    if n != "1":
        print(f"  [FAIL] 回填该只更新 a(b 已有值不许覆盖), 报 1 行, 得到 {n!r}")
        bad += 1
    n = sql("SELECT source_autowriter_version_id::text FROM truth_vault.notes WHERE note_id='b';")
    if n != "22222222-2222-2222-2222-222222222222":
        print(f"  [FAIL] b 的 lineage 被覆盖了: {n!r}")
        bad += 1
    n = sql("SELECT source_autowriter_version_id::text FROM truth_vault.notes WHERE note_id='a';")
    if n != "11111111-1111-1111-1111-111111111111":
        print(f"  [FAIL] a 没回填上: {n!r}")
        bad += 1
    if not bad:
        print("  ✓ 有 truth_vault 时: 按项目读、keyset 翻页、回填只填 NULL 的行")

    # ── ①⁗ 011 的视图: 同一个 truth_vault 替身还在, 趁这时把它真建一次 ──
    # 迁移链上跑 011 时还没有 truth_vault(它只打 NOTICE 跳过), 所以视图的 SQL 在那一遍
    # 里根本没被解析过 —— 拼错列名只会在这里炸。
    bad += _check_angle_outcomes_view()

    # ── ①⁗' 016: 飞书里已删的篇(TV 的 v_notes_vanished)不再读给 tv-sync ──
    bad += _check_tv_notes_skip_vanished()

    # ── ①⁗'' 017: 撤回写作台自己写进 TV 的血缘(compare-and-swap) ──
    bad += _check_tv_clear_lineage()

    run_sql_text("DROP SCHEMA truth_vault CASCADE;", "truth_vault 替身清理")

    # ── ①⁵ 026: 写作台读 TV 的策略当前版(strategy.v_current), 只回摘要 ──
    bad += _check_strategy_current()

    # ── ①‴ 补录锁的语义: 拿到/拿不到/自己可重入/放锁只放自己的/到期可接管 ──
    sql(f"INSERT INTO autowriter.projects (id, owner_id, name) VALUES ('{PID}', '{UID}', '锁') "
        "ON CONFLICT (id) DO NOTHING;")
    steps = [
        (f"SELECT autowriter.deskcore_ingest_lock('{PID}', 'A', 600);", "t", "A 先拿: 该拿到"),
        (f"SELECT autowriter.deskcore_ingest_lock('{PID}', 'B', 600);", "f", "B 再拿: 该拿不到"),
        (f"SELECT autowriter.deskcore_ingest_lock('{PID}', 'A', 600);", "t", "A 重拿: 自己的锁可重入"),
        (f"SELECT autowriter.deskcore_ingest_unlock('{PID}', 'B');", "f", "B 放 A 的锁: 不许"),
        (f"SELECT autowriter.deskcore_ingest_unlock('{PID}', 'A');", "t", "A 放自己的锁"),
        (f"SELECT autowriter.deskcore_ingest_lock('{PID}', 'B', 1);", "t", "B 拿 1 秒的锁"),
        (f"SELECT pg_sleep(1.2); SELECT autowriter.deskcore_ingest_lock('{PID}', 'C', 600);", "t", "B 的锁到期, C 可接管"),
        (f"SELECT autowriter.deskcore_ingest_unlock('{PID}', 'B');", "f", "B 已被接管, 放不掉"),
        (f"SELECT autowriter.deskcore_ingest_unlock('{PID}', 'C');", "t", "C 放锁"),
    ]
    for stmt, want, why in steps:
        got = sql(stmt).splitlines()[-1].strip()
        if got != want:
            print(f"  [FAIL] 补录锁: {why} —— 期望 {want!r} 得到 {got!r}")
            bad += 1
    sql(f"DELETE FROM autowriter.projects WHERE id='{PID}';")
    if not bad:
        print("  ✓ 补录锁: 拿/拿不到/重入/只放自己的/到期接管, 九步全对")

    # ── ②' 每张表都要授权给 service_role ───────────────────────────────
    # 2026-08-26 首次真部署踩的坑, 值得完整记一遍。
    #
    # ``migrations/001_deskcore.sql`` 建了四张表, 只给两个**函数**发了 EXECUTE,
    # 表本身一行 GRANT 都没有。上线当天 deskcore 除 list_projects 外每个工具都挂:
    #     permission denied for table draft_fingerprints   (42501)
    #
    # 为什么没人发现: 直觉里 ``service_role`` 是"超级权限"。它确实**绕过 RLS**,
    # 但**不绕过表级 GRANT** —— 两套独立机制。它在 public schema 下看着无所不能,
    # 靠的是 Supabase 给 public 配的 default privileges; ``autowriter`` 是本仓
    # 自建 schema, 没有这份默认授权, 新表出生就是零权限。
    #
    # 上一条前置检查("表建出来了吗")是绿的 —— 表确实建出来了。**建出来 ≠ 能访问**,
    # 而这中间的缝隙是靠人肉 curl 打线上才发现的。不该是这样, 所以钉在这里。
    #
    # 断言的是【不变量】而不是名单: 问"autowriter 下还有谁漏了", 不问"我列的这
    # 几张对不对"。以后加表忘了发 GRANT, 这条自己会红, 不需要谁想起来更新名单。
    needed = ("SELECT", "INSERT", "UPDATE", "DELETE")
    rows = sql(
        "SELECT c.relname || '|' || "
        + " || ',' || ".join(
            f"(CASE WHEN has_table_privilege('service_role', c.oid, '{p}')"
            f" THEN '' ELSE '{p}' END)" for p in needed)
        + " FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
          "WHERE n.nspname='autowriter' AND c.relkind='r' "
          "AND NOT (" + " AND ".join(
              f"has_table_privilege('service_role', c.oid, '{p}')"
              for p in needed) + ") ORDER BY c.relname;")
    ungranted = [ln for ln in rows.splitlines() if ln.strip()]
    if ungranted:
        for ln in ungranted:
            tbl, missing = ln.split("|", 1)
            print(f"  [FAIL] autowriter.{tbl} 没授权给 service_role"
                  f"(缺 {','.join(p for p in missing.split(',') if p)}) —— "
                  "建了表没发 GRANT, 线上表现是 42501 permission denied")
        bad += len(ungranted)
    else:
        n_tbl = sql("SELECT count(*) FROM pg_class c JOIN pg_namespace n "
                    "ON n.oid=c.relnamespace WHERE n.nspname='autowriter' "
                    "AND c.relkind='r';")
        print(f"  ✓ autowriter 下全部 {n_tbl} 张表都对 service_role 有 "
              "SELECT/INSERT/UPDATE/DELETE(建表 ≠ 能访问, 2026-08-26 的教训)")

    # ── ②' 每张表都要开 RLS ───────────────────────────────────────
    # 009 建了三张表, 发了 GRANT, 忘了 ENABLE ROW LEVEL SECURITY —— 本 schema 其他
    # 每张表都开着, Supabase 的 advisor 对着生产库报出来(2026-09-18, 见 010)。
    # 不是漏洞(anon 对它们没 GRANT), 但和上一条同理: 断言不变量而不是名单, 以后
    # 再建表忘了开, 这条自己会红。
    rows = sql(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname='autowriter' AND c.relkind='r' AND NOT c.relrowsecurity "
        "ORDER BY c.relname;")
    no_rls = [ln.strip() for ln in rows.splitlines() if ln.strip()]
    if no_rls:
        for tbl in no_rls:
            print(f"  [FAIL] autowriter.{tbl} 没开 RLS —— 建表要带 ENABLE ROW LEVEL "
                  "SECURITY(009 漏了, 010 补的)")
        bad += len(no_rls)
    else:
        print("  ✓ autowriter 下每张表都开了 RLS(009 漏了三张, 010 补上, 以后不再漏)")

    # ── ②'' 008 的按模型过滤真的落在【最终】的函数体里 ─────────────────
    # 为什么单独验: 008 是 CREATE OR REPLACE, 签名和返回列一个字都没动 ——
    # 它有没有生效, 从调用侧**完全看不出来**, 直到某天有人换了 embedding 模型,
    # 才发现标题语义那一路一直在跨模型算余弦(噪声, 而且不报错)。
    #
    # 这里问的是最终状态而不是"008 跑没跑": 万一以后谁加了个 009 又把这个函数
    # REPLACE 回没有过滤的版本, 上面那句 "✓ 008_...sql" 照样是绿的, 而洞回来了。
    #
    # ⚠️ 本 harness 把 pgvector shim 掉了, 所以这条**只验过滤子句在不在**,
    # 验不了它算出来的数 —— 余弦那一路本来就不在本文件的比对范围内(见文件头)。
    src = sql("SELECT prosrc FROM pg_proc p JOIN pg_namespace n "
              "ON n.oid = p.pronamespace WHERE n.nspname='autowriter' "
              "AND p.proname='deskcore_check_drafts';")
    if "f.embedding_model = _model" not in src:
        print("  [FAIL] deskcore_check_drafts 的函数体里没有按 embedding 模型"
              "过滤那一句 —— migrations/008 没生效, 或者被后面的迁移覆盖回去了。"
              "后果: 换模型之后跨模型算余弦(噪声), 而 semantic_degraded 报 false")
        bad += 1
    else:
        print("  ✓ deskcore_check_drafts 的最终函数体带着按模型过滤"
              "(008 生效, 且没被后面的迁移覆盖)")

    # ── ②‴ 019 的两个记号落在【最终】的函数体里 ───────────────────────
    # 同 008: 019 是 CREATE OR REPLACE, 签名和返回列没动, 结论也不变 —— 记号丢了(或者被后面的迁移盖回
    # 旧写法)从调用侧完全看不出来, 只是悄悄慢回去。这里只验写法在不在; **不断言计划**: 本 harness 的表只有
    # 几行, 计划器对小表本来就选顺序扫描, 写法对不对都一样。计划在生产库上用 019 文件末尾那句 EXPLAIN 核。
    for fn in ("deskcore_check_drafts", "deskcore_commit_fingerprints"):
        code = re.sub(r"--[^\n]*", "", sql(
            "SELECT prosrc FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            f"WHERE n.nspname='autowriter' AND p.proname='{fn}';"))
        lost = [t for t in ("cand AS MATERIALIZED (", "f.ngram_hashes && (SELECT ng)") if t not in code]
        if lost:
            print(f"  [FAIL] {fn} 的函数体里没有 {lost} —— migrations/019 没生效, 或者被后面的迁移"
                  "覆盖回去了。后果: 结论不变, 但取候选退回按项目逐行比(或全表顺序扫描), 查重悄悄慢回去")
            bad += 1
        else:
            print(f"  ✓ {fn} 的最终函数体取候选先走 GIN(019 的两个记号都在)")

    # ── ③ SQL 与 Python 算出来的数一样 ─────────────────────────────────
    # 跑完整套 schema 之后 draft_fingerprints 上是有 FK 的, 先把 project 建出来。
    # (这本身也是个信号: 之前那个手搭的最小骨架没有 FK, 也就测不到这一层。)
    sql(f"INSERT INTO autowriter.projects (id, name, owner_id) "
        f"VALUES ('{PID}', 'parity-check', '{UID}') ON CONFLICT (id) DO NOTHING;")
    rng = random.Random(4242)
    long_a, long_b, same, mixed = doc(rng, 120), doc(rng, 300), doc(rng, 60), doc(rng, 60)
    cases = [
        ("短稿⊂长稿(12/120)", long_a, prefix(long_a, 12)),
        ("短稿⊂长稿(30/300)", long_b, prefix(long_b, 30)),
        ("完全相同(60/60)", same, same),
        ("完全无关(60/120)", doc(rng, 120), doc(rng, 60)),
        ("一半重合(60/60)", mixed, prefix(mixed, 30) + doc(rng, 30)),
        # 重名历史稿: 专验 LATERAL 没有按 title join 扇出成笛卡尔积
        ("重名历史稿", long_a, prefix(long_a, 12)),
    ]

    for n, (label, hist_body, draft_body) in enumerate(cases):
        sql(f"DELETE FROM autowriter.draft_fingerprints WHERE project_id='{PID}';")
        hist_hs = fp.ngram_hashes(hist_body)
        title = "重名的稿子" if label == "重名历史稿" else f"历史{n}"
        sql("INSERT INTO autowriter.draft_fingerprints"
            "(project_id,title,opening_hash,ngram_hashes) VALUES"
            f"('{PID}','{title}','oh{n}','{pg_array(hist_hs)}');")
        if label == "重名历史稿":
            sql("INSERT INTO autowriter.draft_fingerprints"
                "(project_id,title,opening_hash,ngram_hashes) VALUES"
                f"('{PID}','{title}','ohx{n}','{pg_array(fp.ngram_hashes(doc(rng, 40)))}');")

        d_hs = fp.ngram_hashes(draft_body)
        out = sql("SELECT best_j, best_c, c_sample FROM "
                  f"autowriter.deskcore_check_drafts('{PID}'::uuid, "
                  f"'{payload(d_hs)}'::jsonb);").split("|")
        s_j, s_c, s_m = float(out[0]), float(out[1]), int(out[2])
        p_j, p_c, p_m = fp.sketch_overlap(set(d_hs), set(hist_hs))

        ok = abs(s_j - p_j) < 1e-6 and abs(s_c - p_c) < 1e-6 and s_m == p_m
        if not ok:
            bad += 1
        print(f"  [{'ok  ' if ok else 'FAIL'}] {label:<20} "
              f"SQL(J={s_j:.4f} C={s_c:.4f} m={s_m:<4}) "
              f"Py(J={p_j:.4f} C={p_c:.4f} m={p_m})")

    # ── 写入侧的原子重查也要拦住, 且被拒的不许入库 ──────────────────────
    sql(f"DELETE FROM autowriter.draft_fingerprints WHERE project_id='{PID}';")
    long_c = doc(rng, 120)
    short_c = prefix(long_c, 12)
    sql("INSERT INTO autowriter.draft_fingerprints"
        "(project_id,title,opening_hash,ngram_hashes) VALUES"
        f"('{PID}','被照搬的长稿','ohc','{pg_array(fp.ngram_hashes(long_c))}');")
    rows = json.dumps([{"title": "短的那篇", "opening": "x", "opening_hash": "ohs",
                        "ngram_hashes": sorted(fp.ngram_hashes(short_c)),
                        "title_embedding": None, "version_id": "", "angle_key": ""}],
                      ensure_ascii=False)
    res = sql("SELECT status, coalesce(collided_with,'-') FROM "
              f"autowriter.deskcore_commit_fingerprints('{PID}'::uuid, '{rows}'::jsonb, "
              f"'{UID}'::uuid, {fp.NGRAM_JACCARD_HARD}, "
              f"{fp.NGRAM_CONTAIN_HARD}, {fp.CONTAIN_MIN_SAMPLE});")
    if not res.startswith("rejected|被照搬的长稿"):
        print(f"  [FAIL] commit 侧没拦住短稿照搬长稿: {res}")
        bad += 1
    else:
        print("  [ok  ] commit 侧也拦住了, 且归因到被照搬的那篇")

    n_rows = sql(f"SELECT count(*) FROM autowriter.draft_fingerprints "
                 f"WHERE project_id='{PID}';")
    if n_rows != "1":
        print(f"  [FAIL] 被拒的稿子写进库了(现在 {n_rows} 行)")
        bad += 1
    else:
        print("  [ok  ] 被拒的没入库")

    # ── 成功那一支的 status 字面量, 必须正是 core.py 数的那个 ────────────
    # ⚠️ 这一条是补上来的, 而它补的正是本 harness 自己的洞: 上面只断言了
    #    **rejected** 分支, 于是 005 把成功分支从 'inserted' 写成 'written'
    #    时整套测试照绿。core.py 按 'inserted' 计数并销角度台账, 结果是
    #    「每次成功 commit 都报 written=0, 一条角度都不销账」—— 静默的。
    #
    #    测有意思的分支、放过无聊的分支, 而契约恰恰长在无聊的那条上。
    sql(f"DELETE FROM autowriter.draft_fingerprints WHERE project_id='{PID}';")
    clean = json.dumps([{"title": "干净的稿子", "opening": "y", "opening_hash": "ohk",
                         "ngram_hashes": sorted(fp.ngram_hashes(doc(rng, 40))),
                         "title_embedding": None, "version_id": "", "angle_key": ""}],
                       ensure_ascii=False)
    st = sql("SELECT status FROM "
             f"autowriter.deskcore_commit_fingerprints('{PID}'::uuid, '{clean}'::jsonb, "
             f"'{UID}'::uuid, {fp.NGRAM_JACCARD_HARD}, "
             f"{fp.NGRAM_CONTAIN_HARD}, {fp.CONTAIN_MIN_SAMPLE});")
    if st != core.COMMIT_STATUS_INSERTED:
        print(f"  [FAIL] 成功分支返回 {st!r}, 而 core.py 只认 "
              f"{core.COMMIT_STATUS_INSERTED!r} —— written 会永远是 0, "
              f"角度台账永远不销账")
        bad += 1
    else:
        print(f"  [ok  ] 成功分支返回 {st!r}, 与 core.py 的计数口径一致")

    # ── 样本量不够的命中不许挤掉真命中 ──────────────────────────────────
    # 场景: 库里同时有「被照搬的长稿」(c 高、样本量够) 和一条毫不相关、只跟
    # 本稿撞上**一个**低位 hash 的稿子。后者的 c 是 1.0 但样本量只有 1。
    # 若先按 c 取最大再看样本量, 冠军是那条无关的, 随后因样本量不够被丢掉,
    # 真正的抄袭源根本没进过决赛 —— 两道闸都会放行。
    sql(f"DELETE FROM autowriter.draft_fingerprints WHERE project_id='{PID}';")
    src = doc(rng, 120)
    copied = prefix(src, 12) + doc(rng, 2)          # 照搬 + 掺一点自己的 → c<1
    d_hs = sorted(fp.ngram_hashes(copied))
    sql("INSERT INTO autowriter.draft_fingerprints"
        "(project_id,title,opening_hash,ngram_hashes) VALUES"
        f"('{PID}','被照搬的长稿','ohL','{pg_array(fp.ngram_hashes(src))}');")
    # 诱饵: 只有一个 hash, 取本稿最小的那个 → 受限子域里两边都只剩它 →
    # c=1.0 而样本量=1。
    sql("INSERT INTO autowriter.draft_fingerprints"
        "(project_id,title,opening_hash,ngram_hashes) VALUES"
        f"('{PID}','无关的诱饵','ohD','{{{d_hs[0]}}}');")

    out = sql("SELECT best_c, c_title, c_sample FROM "
              f"autowriter.deskcore_check_drafts('{PID}'::uuid, "
              f"'{payload(d_hs)}'::jsonb);").split("|")
    if out[1] != "被照搬的长稿" or int(out[2]) < fp.CONTAIN_MIN_SAMPLE:
        print(f"  [FAIL] check 侧被诱饵挤掉了: c={out[0]} 归因={out[1]!r} "
              f"样本量={out[2]}(下限 {fp.CONTAIN_MIN_SAMPLE})")
        bad += 1
    else:
        print(f"  [ok  ] check 侧跳过样本量不足的诱饵, 归因到 {out[1]!r} "
              f"(c={float(out[0]):.3f} 样本量={out[2]})")

    rows = json.dumps([{"title": "照搬的那篇", "opening": "z", "opening_hash": "ohz",
                        "ngram_hashes": d_hs, "title_embedding": None,
                        "version_id": "", "angle_key": ""}], ensure_ascii=False)
    res = sql("SELECT status, coalesce(collided_with,'-') FROM "
              f"autowriter.deskcore_commit_fingerprints('{PID}'::uuid, '{rows}'::jsonb, "
              f"'{UID}'::uuid, {fp.NGRAM_JACCARD_HARD}, "
              f"{fp.NGRAM_CONTAIN_HARD}, {fp.CONTAIN_MIN_SAMPLE});")
    if res != "rejected|被照搬的长稿":
        print(f"  [FAIL] commit 侧也被诱饵挤掉了: {res}")
        bad += 1
    else:
        print("  [ok  ] commit 侧同样跳过诱饵, 拦住并归因到被照搬的那篇")

    # ── 019: 项目条件挪到了读 cand 的那一层 —— 别的项目里的稿子不许算进来 ──
    # 019 之前项目条件和 && 写在同一层。019 先按 && 取全库的命中、再筛项目: 哪天谁改那一步时把
    # `c.pid = _project_id` 弄丢, 上面每一例照样全绿(夹具只有一个项目), 而查重会开始拿别的项目的稿子拦人。
    sql(f"DELETE FROM autowriter.draft_fingerprints WHERE project_id='{PID}';")
    sql(f"INSERT INTO autowriter.projects (id, name, owner_id) "
        f"VALUES ('{PID_OTHER}', 'parity-check-other', '{UID}') ON CONFLICT (id) DO NOTHING;")
    sql(f"DELETE FROM autowriter.draft_fingerprints WHERE project_id='{PID_OTHER}';")
    o_hs = sorted(fp.ngram_hashes(doc(rng, 60)))
    sql("INSERT INTO autowriter.draft_fingerprints"
        "(project_id,title,opening_hash,ngram_hashes) VALUES"
        f"('{PID_OTHER}','别的项目里的同一篇','ohO','{pg_array(o_hs)}');")
    out = sql("SELECT best_j, best_c, coalesce(j_title,'-'), coalesce(c_title,'-') FROM "
              f"autowriter.deskcore_check_drafts('{PID}'::uuid, '{payload(o_hs)}'::jsonb);").split("|")
    own = sql("SELECT best_j, coalesce(j_title,'-') FROM "
              f"autowriter.deskcore_check_drafts('{PID_OTHER}'::uuid, '{payload(o_hs)}'::jsonb);").split("|")
    rows = json.dumps([{"title": "和别的项目一样的那篇", "opening": "w", "opening_hash": "ohw",
                        "ngram_hashes": o_hs, "title_embedding": None,
                        "version_id": "", "angle_key": ""}], ensure_ascii=False)
    res = sql("SELECT status, coalesce(collided_with,'-') FROM "
              f"autowriter.deskcore_commit_fingerprints('{PID}'::uuid, '{rows}'::jsonb, "
              f"'{UID}'::uuid, {fp.NGRAM_JACCARD_HARD}, "
              f"{fp.NGRAM_CONTAIN_HARD}, {fp.CONTAIN_MIN_SAMPLE});")
    if float(out[0]) != 0 or float(out[1]) != 0 or out[2:] != ["-", "-"]:
        print(f"  [FAIL] check 侧把别的项目里的稿子算进来了: {out}")
        bad += 1
    elif abs(float(own[0]) - 1.0) > 1e-6 or own[1] != "别的项目里的同一篇":
        # 上面的 0 得是项目条件筛出来的, 不是 && 那一步什么都没取到
        print(f"  [FAIL] 同一篇在它自己的项目里没被认出来: {own}")
        bad += 1
    elif res != f"{core.COMMIT_STATUS_INSERTED}|-":
        print(f"  [FAIL] commit 侧被别的项目里的稿子拦住了: {res}")
        bad += 1
    else:
        print("  [ok  ] 别的项目里的同一篇: check 不算、commit 不拦; 在它自己的项目里照样认得出")

    # ── 迁移必须幂等: 整套再跑一遍不能报错 ──────────────────────────────
    for f in files:
        run_sql_text(_shim(f.read_text(encoding="utf-8")), f"{f.name}(第二遍)")
    print("  ✓ 整套迁移重复执行是干净 no-op(幂等)")

    bad += _check_style_distillation_cas()
    bad += _check_dedup_no_seqscan(None, "完整链条(含第二遍)")
    bad += _check_no_stale_overloads(files[0])

    print(f"\nschema + SQL/Python 一致性: {'全部通过' if not bad else f'{bad} 项不通过'}")
    return 1 if bad else 0


def _check_angle_outcomes_view() -> int:
    """011: 视图真的建得出来、口径对、权限对, 且非属主来建会当场报错而不是建出空视图。

    调用时 truth_vault 替身(notes: a=爆 / b=趴 / c)还在。四件事:

      1. 连跑两遍 011 不报错(有 truth_vault 时的幂等);
      2. 口径: 只列用掉了的坐标; 没对上笔记的留着(note/tier 为 NULL, 算分母要它);
         ingested 的对照不认(因果倒置);
      3. 权限: 以 **service_role** 身份(本 harness 里它【没有】BYPASSRLS, 三张底表 RLS
         全开且无 policy)读得到行 —— 证明「属主建 + security_invoker=false」这条路真通;
         anon / authenticated 读不了(明细视图不外放);
      4. 非属主、非 BYPASSRLS 的角色来跑 011 必须当场失败 —— 否则它会建出一个永远
         0 行、不报错的视图(设计审查 2026-09-23 §5 说的正是这个坑)。
    """
    bad = 0
    # 与 TV 同形: truth_vault.notes 开 RLS、无 policy(notes_v1_2.sql)。替身默认没开,
    # 不开的话「以属主身份读穿 RLS」这条只验了两张表。
    sql("ALTER TABLE truth_vault.notes ENABLE ROW LEVEL SECURITY;")
    f = REPO / "migrations" / "011_angle_outcomes_view.sql"
    text = _shim(f.read_text(encoding="utf-8"))
    run_sql_text(text, "011(有 truth_vault)")
    run_sql_text(text, "011(有 truth_vault, 第二遍)")

    p2, v1, v2 = ("33333333-3333-3333-3333-333333333333",
                  "44444444-4444-4444-4444-444444444444",
                  "55555555-5555-5555-5555-555555555555")
    sql(f"INSERT INTO autowriter.projects (id, owner_id, name) VALUES ('{p2}', '{UID}', '台账');")
    sql("INSERT INTO autowriter.versions (id, ai_engine, title, body) VALUES "
        f"('{v1}', 'deskcore', '甲', '正文甲'), ('{v2}', 'deskcore', '乙', '正文乙');")
    sql("INSERT INTO autowriter.angle_ledger (project_id, angle_key, consumed_version_id) VALUES "
        f"('{p2}', 'k-published', '{v1}'), ('{p2}', 'k-not-yet', '{v2}'), "
        f"('{p2}', 'k-drawn-only', NULL);")
    sql("INSERT INTO autowriter.tv_note_links (note_id, tv_project_id, project_id, version_id, match_kind) "
        f"VALUES ('a', 'SPX_phase1', '{p2}', '{v1}', 'body_exact'), "
        f"       ('b', 'SPX_phase1', '{p2}', '{v2}', 'ingested');")
    sql("GRANT USAGE ON SCHEMA autowriter TO service_role, anon, authenticated;")

    got = sql("SELECT string_agg(angle_key || ':' || coalesce(note_id, '-') || ':' || "
              "coalesce(tier, '-'), ',' ORDER BY angle_key) FROM autowriter.v_angle_outcomes "
              f"WHERE project_id = '{p2}';")
    want = "k-not-yet:-:-,k-published:a:爆"
    if got != want:
        print(f"  [FAIL] v_angle_outcomes 口径不对: 期望 {want!r}, 得到 {got!r}"
              "(只列用掉的坐标 / 没对上的留 NULL / ingested 不认)")
        bad += 1

    # 不走 sql(): 视图若是以调用者身份读(security_invoker=true), 这里会直接 42501 ——
    # 那也是失败, 但要记成 [FAIL] 往下走, 不能让整个 harness 半路退出、把 truth_vault
    # 替身留在库里污染下一次运行。
    r = subprocess.run(_psql() + ["-tAc", "SET ROLE service_role; SELECT count(*) FROM "
                                  f"autowriter.v_angle_outcomes WHERE project_id = '{p2}';"],
                       capture_output=True, text=True)
    got = (r.stdout.strip().splitlines() or [""])[-1] if r.returncode == 0 else r.stderr.strip()[-200:]
    if got != "2":
        print(f"  [FAIL] service_role 读 v_angle_outcomes 得到 {got!r} 行(应为 2)—— 底表 RLS"
              "无 policy, 视图若不是以属主身份读, 这里就是安静的 0")
        bad += 1
    for role, want_priv in (("service_role", "t"), ("anon", "f"), ("authenticated", "f")):
        got = sql(f"SELECT has_table_privilege('{role}', 'autowriter.v_angle_outcomes', 'SELECT');")
        if got != want_priv:
            print(f"  [FAIL] {role} 对 v_angle_outcomes 的 SELECT 权限是 {got!r}(应为 {want_priv!r})")
            bad += 1
    opts = sql("SELECT coalesce(array_to_string(reloptions, ','), '') FROM pg_class "
               "WHERE oid = 'autowriter.v_angle_outcomes'::regclass;")
    if "security_invoker=false" not in opts:
        print(f"  [FAIL] v_angle_outcomes 的 reloptions 是 {opts!r}, 没有显式 security_invoker=false")
        bad += 1

    # 非属主来建: 给它看得见 schema 的权限(否则它连 ::regclass 都过不去, 测不到守卫本身)。
    sql("DO $r$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='aw_not_owner') "
        "THEN CREATE ROLE aw_not_owner NOLOGIN; END IF; END $r$;")
    sql("GRANT USAGE, CREATE ON SCHEMA autowriter TO aw_not_owner; "
        "GRANT USAGE ON SCHEMA truth_vault TO aw_not_owner;")
    r = subprocess.run(_psql(), input=_SEARCH_PATH + "SET ROLE aw_not_owner;\n" + text,
                       capture_output=True, text=True)
    if r.returncode == 0 or "永远查出 0 行" not in r.stderr:
        print("  [FAIL] 非属主角色跑 011 没有被守卫拦下 —— 它会建出一个永远 0 行、不报错的视图。"
              f"\n         rc={r.returncode} stderr={r.stderr[-400:]!r}")
        bad += 1
    sql("DROP OWNED BY aw_not_owner; DROP ROLE aw_not_owner;")

    sql(f"DELETE FROM autowriter.projects WHERE id = '{p2}';")      # 级联带走台账与对照
    sql(f"DELETE FROM autowriter.versions WHERE id IN ('{v1}', '{v2}');")
    if not bad:
        print("  ✓ 011 的视图: 连跑两遍幂等; 只列用掉的坐标、没对上的留 NULL、ingested 不认; "
              "service_role(无 BYPASSRLS)读得到, anon/authenticated 读不了; "
              "非属主来建当场报错, 不留安静的空视图")
    return bad


# TV 的视图, 从 truth-vault 仓 schemas/notes_v1_21_vanished_notes.sql 逐字照抄(D-103)。2026-10-26 核过生产库
# pg_get_viewdef 是同一条。TV 改了判据要跟着改这里, 不然这里验的是一个生产库上已经不存在的口径。
_TV_VANISHED_VIEW = """
CREATE OR REPLACE VIEW truth_vault.v_notes_vanished AS
WITH latest AS (
    SELECT DISTINCT ON (project_id)
        project_id,
        last_seen_run_id AS latest_run_id,
        last_seen_at     AS latest_seen_at
    FROM truth_vault.notes
    WHERE last_seen_run_id IS NOT NULL
    ORDER BY project_id, last_seen_at DESC
)
SELECT
    n.note_id,
    n.project_id,
    n.tier,
    n.publish_url,
    n.last_seen_run_id,
    n.last_seen_at,
    l.latest_run_id,
    l.latest_seen_at,
    n.synced_to_ssll_at,
    n.synced_to_aw_at,
    n.essence_annotated_at,
    EXISTS (SELECT 1 FROM truth_vault.flywheel_lesson_annotations c WHERE c.note_id = n.note_id) AS has_lesson_card
FROM truth_vault.notes n
JOIN latest l ON l.project_id = n.project_id
WHERE n.last_seen_run_id IS NOT NULL
  AND n.last_seen_run_id <> l.latest_run_id;
"""


def _check_tv_notes_skip_vanished() -> int:
    """016: ``deskcore_tv_notes`` 不再返回飞书里已删的篇(TV 的 ``v_notes_vanished``)。

    为什么要它(2026-10-26, I-22): 运营把 79 篇成人藻油从 BJS_phase1 的飞书表挪去新表, TV 那 79 行留着、进了
    ``v_notes_vanished``。009 版的 RPC 照样把它们读给 tv-sync —— 其中 14 篇对不上, BJS_phase1 的补录目标一改回
    true, 下一晚就被当成新稿补录进儿童藻油那个写作台项目。HATHERINE_phase1 已经在每晚重写 6 条这样的
    unmatched。调用时 truth_vault 替身(notes: a / b 在 SPX_phase1, c 在 OTHER, 已开 RLS)还在。验:

      1. 视图不在(TV 还没建 / 新库): 照旧全给 —— 守卫只加不减;
      2. 视图在: 飞书删了的(盖过戳、不是本项目最近一次完整同步)不给; 从没盖过戳的照给(TV 口径: 那是没经历过
         完整同步, 不是消失);
      3. keyset 翻页: 删了的那篇不占一页的名额、也不让翻页提前停(tv-sync 靠"不满一页"收工);
      4. 按**本项目**最近一次完整同步判: 别的项目跑得更晚, 不会把这个项目的篇判成消失;
      5. 以 service_role(无 BYPASSRLS)调: SECURITY DEFINER 那条路穿过 notes 的 RLS 和视图; GRANT / REVOKE 在
         CREATE OR REPLACE 之后还在;
      6. 视图在的时候再跑一遍 016: 幂等, 结果不变。
    """
    bad = 0

    def got(args: str) -> str:
        return sql("SELECT coalesce(string_agg(note_id, ',' ORDER BY note_id), '') "
                   f"FROM autowriter.deskcore_tv_notes({args});")

    def expect(args: str, want: str, why: str) -> None:
        nonlocal bad
        g = got(args)
        if g != want:
            print(f"  [FAIL] 016 · {why}: deskcore_tv_notes({args}) 期望 {want!r}, 得到 {g!r}")
            bad += 1

    # SPX_phase1 最近一次完整同步是 r2(10-25): a 在里面 → 活的; b 只在 r1(10-20)里 → 飞书删了;
    # e 没盖过戳 → 不算消失。OTHER 最近一次是 r9(10-26, 比 SPX 的晚): c 活的, d 删了。
    sql("UPDATE truth_vault.notes SET last_seen_run_id = 'r2', last_seen_at = '2026-10-25 08:00+00' "
        " WHERE note_id = 'a';"
        "UPDATE truth_vault.notes SET last_seen_run_id = 'r1', last_seen_at = '2026-10-20 08:00+00' "
        " WHERE note_id = 'b';"
        "UPDATE truth_vault.notes SET last_seen_run_id = 'r9', last_seen_at = '2026-10-26 08:00+00' "
        " WHERE note_id = 'c';"
        "INSERT INTO truth_vault.notes (note_id, project_id, raw_content, last_seen_run_id, last_seen_at) "
        "VALUES ('d', 'OTHER', 'x', 'r8', '2026-10-21 08:00+00'), "
        "       ('e', 'SPX_phase1', '【标题】戊 【正文】正文戊', NULL, NULL);")

    expect("'SPX_phase1', NULL, NULL, 10", "a,b,e", "视图不在时照旧全给")

    run_sql_text(_TV_VANISHED_VIEW, "truth_vault.v_notes_vanished 替身(TV notes_v1_21 原文)")
    vanished = sql("SELECT string_agg(note_id, ',' ORDER BY note_id) FROM truth_vault.v_notes_vanished;")
    if vanished != "b,d":
        print(f"  [FAIL] 016 · 替身前提不对: v_notes_vanished 该是 b,d, 得到 {vanished!r}")
        bad += 1

    expect("'SPX_phase1', NULL, NULL, 10", "a,e", "飞书删了的(b)不给, 没盖过戳的(e)照给")
    expect("'SPX_phase1', NULL, NULL, 1", "a", "翻页第 1 页")
    expect("'SPX_phase1', NULL, 'a', 1", "e", "翻页第 2 页: 删了的 b 不占名额")
    expect("'SPX_phase1', NULL, 'e', 1", "", "翻页第 3 页: 到头")
    expect("'OTHER', NULL, NULL, 10", "c", "OTHER 删了的(d)不给")
    expect("'SPX_phase1', '2100-01-01', NULL, 10", "", "_since 照旧生效")

    sql("GRANT USAGE ON SCHEMA autowriter TO service_role;")
    r = subprocess.run(_psql() + ["-tAc", "SET ROLE service_role; SELECT coalesce(string_agg(note_id, ',' "
                                  "ORDER BY note_id), '') FROM autowriter.deskcore_tv_notes('SPX_phase1', "
                                  "NULL, NULL, 10);"], capture_output=True, text=True)
    g = (r.stdout.strip().splitlines() or [""])[-1] if r.returncode == 0 else r.stderr.strip()[-200:]
    if g != "a,e":
        print(f"  [FAIL] 016 · service_role 调 deskcore_tv_notes 得到 {g!r}(应为 'a,e')")
        bad += 1
    sig = "'autowriter.deskcore_tv_notes(text, timestamptz, text, integer)'"
    for role, want_priv in (("service_role", "t"), ("anon", "f"), ("authenticated", "f")):
        g = sql(f"SELECT has_function_privilege('{role}', {sig}, 'EXECUTE');")
        if g != want_priv:
            print(f"  [FAIL] 016 · {role} 对 deskcore_tv_notes 的 EXECUTE 是 {g!r}(应为 {want_priv!r})")
            bad += 1

    f = REPO / "migrations" / "016_tv_notes_skip_vanished.sql"
    if not f.exists():
        print(f"  [FAIL] 016 · {f.name} 不在")
        bad += 1
    else:
        run_sql_text(_shim(f.read_text(encoding="utf-8")), "016(视图在, 再跑一遍)")
        expect("'SPX_phase1', NULL, NULL, 10", "a,e", "视图在时重跑 016 之后")

    if not bad:
        print("  ✓ 016: 视图不在照旧全给; 视图在时飞书删了的不给、没盖过戳的照给; 翻页不被删了的篇占名额; "
              "按本项目最近一次完整同步判; service_role 调得通、anon/authenticated 调不了; 重跑幂等")
    return bad


def _check_tv_clear_lineage() -> int:
    """017: ``deskcore_tv_clear_lineage`` 只清 TV 里两列都还等于传进来那一对的行, 回清了的 note_id。

    为什么要它(2026-10-27, W-34): 运营在飞书里把一篇整篇换成另一篇, tv-sync 要把对照挪走; 挪之前得先撤回它当初
    写回 TV 的 source_autowriter_*(009 的回填只填 NULL, 不撤回的话新版本永远写不进去)。撤回必须是 compare-and-swap:
    TV 里已经是别人的值就不能动, 调用方也只挪真清掉的那几条。truth_vault 替身还在。验:

      1. 版本和 item 都对上才清; item 对不上(或版本对不上)不动; 链接带的 item 是 NULL 时按 IS NOT DISTINCT FROM 比;
      2. 回的是清了的 note_id(JSONB 数组, 按 note_id 排序); 重跑一次: 一行都不清, 回 [];
      3. 清完 009 的回填(只填 NULL)能把新版本和新 item 写进去 —— tv-sync 同一晚就是这么接上的;
      4. 以 service_role(无 BYPASSRLS)调得通; anon / authenticated 调不了。
    """
    bad = 0
    V1, V2, V3, V4, V9 = (f"{d * 8}-{d * 4}-{d * 4}-{d * 4}-{d * 12}" for d in "abcde")
    I1, I2, I4, I9 = (f"{d * 8}-{d * 4}-{d * 4}-{d * 4}-{d * 12}" for d in "1234")
    sql("INSERT INTO truth_vault.notes (note_id, project_id, raw_content, source_autowriter_version_id, "
        "source_autowriter_item_id) VALUES "
        f"('w1', 'W34', 'x', '{V1}', '{I1}'), ('w2', 'W34', 'x', '{V2}', '{I2}'), "
        f"('w3', 'W34', 'x', '{V3}', NULL), ('w4', 'W34', 'x', '{V4}', '{I4}');")

    def call(links: str, want: str, why: str) -> None:
        nonlocal bad
        g = sql(f"SELECT autowriter.deskcore_tv_clear_lineage('{links}'::jsonb)::text;")
        ok = sql(f"SELECT '{g}'::jsonb = '{want}'::jsonb;") if g else "f"
        if ok != "t":
            print(f"  [FAIL] 017 · {why}: 期望 {want}, 得到 {g!r}")
            bad += 1

    links = ("[" + ",".join([
        f'{{"note_id":"w1","version_id":"{V1}","item_id":"{I1}"}}',          # 两列都对上 → 清
        f'{{"note_id":"w2","version_id":"{V2}","item_id":"{I1}"}}',          # item 对不上 → 不动
        f'{{"note_id":"w3","version_id":"{V3}","item_id":null}}',            # item 两边都是 NULL → 清
        f'{{"note_id":"w4","version_id":"{V1}","item_id":"{I4}"}}',          # 版本对不上 → 不动
        '{"note_id":"nope","version_id":"' + V1 + '","item_id":null}',      # TV 里没有 → 不动
        '{"note_id":"w2","version_id":null,"item_id":null}',                 # 没带版本 → 不动
    ]) + "]")
    call(links, '["w1","w3"]', "只清两列都对上的, 回清了的 note_id")
    got = sql("SELECT string_agg(note_id || ':' || coalesce(source_autowriter_version_id::text, '-') || '/' "
              "|| coalesce(source_autowriter_item_id::text, '-'), ' ' ORDER BY note_id) "
              "FROM truth_vault.notes WHERE project_id = 'W34';")
    want = f"w1:-/- w2:{V2}/{I2} w3:-/- w4:{V4}/{I4}"
    if got != want:
        print(f"  [FAIL] 017 · 清完 TV 该是 {want!r}, 得到 {got!r}")
        bad += 1
    call(links, "[]", "重跑一次: 一行都不清")
    n = sql("SELECT autowriter.deskcore_tv_backfill_lineage("
            f"'[{{\"note_id\":\"w1\",\"version_id\":\"{V9}\",\"item_id\":\"{I9}\"}}]'::jsonb);")
    got = sql("SELECT source_autowriter_version_id::text || '/' || source_autowriter_item_id::text "
              "FROM truth_vault.notes WHERE note_id = 'w1';")
    if n != "1" or got != f"{V9}/{I9}":
        print(f"  [FAIL] 017 · 清完之后 009 的回填该写进新的一对: 回 {n!r}, TV 是 {got!r}")
        bad += 1

    sql("GRANT USAGE ON SCHEMA autowriter TO service_role;")
    r = subprocess.run(_psql() + ["-tAc", "SET ROLE service_role; SELECT autowriter.deskcore_tv_clear_lineage("
                                  f"'[{{\"note_id\":\"w1\",\"version_id\":\"{V9}\",\"item_id\":\"{I9}\"}}]'"
                                  "::jsonb)::text;"], capture_output=True, text=True)
    g = (r.stdout.strip().splitlines() or [""])[-1] if r.returncode == 0 else r.stderr.strip()[-200:]
    if g != '["w1"]':
        print(f"  [FAIL] 017 · service_role 调 deskcore_tv_clear_lineage 得到 {g!r}(应为 [\"w1\"])")
        bad += 1
    sig = "'autowriter.deskcore_tv_clear_lineage(jsonb)'"
    for role, want_priv in (("service_role", "t"), ("anon", "f"), ("authenticated", "f")):
        g = sql(f"SELECT has_function_privilege('{role}', {sig}, 'EXECUTE');")
        if g != want_priv:
            print(f"  [FAIL] 017 · {role} 对 deskcore_tv_clear_lineage 的 EXECUTE 是 {g!r}(应为 {want_priv!r})")
            bad += 1
    sql("DELETE FROM truth_vault.notes WHERE project_id = 'W34';")
    if not bad:
        print("  ✓ 017: 两列都对上才清(item 按 IS NOT DISTINCT FROM 比), 回清了的 note_id, 重跑不清; 清完回填写得进新的一对; "
              "service_role 调得通、anon/authenticated 调不了")
    return bad


# TV schemas/strategy_v1.sql 原文; TV 改了当前版的口径要跟着改这里(同 _TV_VANISHED_VIEW 的规矩: 不然这里验的是
# 一个生产库上已经不存在的口径)。
_TV_STRATEGY_CURRENT_VIEW = """
CREATE OR REPLACE VIEW strategy.v_current AS
SELECT DISTINCT ON (v.project_code)
       v.project_code,
       v.version_no,
       v.effective_on,
       v.weekly_until,
       v.content_direction,
       CASE WHEN v.weekly_until >= (now() AT TIME ZONE 'Asia/Shanghai')::date THEN v.weekly_direction END AS weekly_direction,
       (v.weekly_until < (now() AT TIME ZONE 'Asia/Shanghai')::date) IS TRUE AS weekly_expired,
       v.writer_notes,
       v.author_name,
       v.change_note,
       v.reverts_to,
       v.created_at
FROM strategy.versions v
WHERE v.effective_on <= (now() AT TIME ZONE 'Asia/Shanghai')::date
ORDER BY v.project_code, v.effective_on DESC, v.version_no DESC;
"""

# 026 的两个写作台项目。前缀别和上面几条撞(44444444 / 55555555 在 011 那条里是版本 id)。
PID_S = "5a000000-0000-0000-0000-000000000001"     # 对上 FAKE_phase1 和 FAKE_phase2
PID_S2 = "5a000000-0000-0000-0000-000000000002"    # 什么都没对上


def _try_sql(q: str, role: str | None = None) -> tuple[bool, str]:
    """跑一句, 报错不让整个 harness 退出(strategy 替身还在, 要走到清理那一步), 回 (False, 报错末尾)。
    给了 role 就用 PGOPTIONS 在连上的时候切角色: 输出里没有 SET 那一行(TV ci.yml 同一招), 多行结果可以原样比。"""
    env = {**os.environ, "PGOPTIONS": f"-c role={role}"} if role else None
    r = subprocess.run(_psql() + ["-tAc", q], capture_output=True, text=True, env=env)
    return (True, r.stdout.strip()) if r.returncode == 0 else (False, r.stderr.strip()[-300:])


def _strategy_exec_grants(db: str | None = None) -> list[str]:
    """``deskcore_strategy_current`` 的 EXECUTE 只给 service_role; anon / authenticated / PUBLIC 都没有。回对不上的那几条。"""
    out = []
    for role, want in (("service_role", "t"), ("anon", "f"), ("authenticated", "f"), ("public", "f")):
        g = sql(f"SELECT has_function_privilege('{role}', 'autowriter.deskcore_strategy_current(uuid)', 'EXECUTE');", db=db)
        if g != want:
            out.append(f"{role} 对 deskcore_strategy_current 的 EXECUTE 是 {g!r}(应为 {want!r})")
    return out


def _check_strategy_current() -> int:
    """026: ``deskcore_strategy_current`` 经 TV 的 ``strategy.v_current`` 读当前版, 只回摘要。

    为什么要它(2026-12-08, owner: 策略版本存在我们自己的库里, 写作台只拿摘要): 动态 SQL 在 CREATE 时不解析, 视图
    列名拼错只会在调用时炸; 「不回原文和文档链接」「service_role 只能经这个函数读」也只有真库上看得见。验:

      a. 没有 strategy 时干净地返回空;
      b. SECURITY DEFINER、STABLE、search_path 钉在 pg_catalog; 返回列正好是那六列(没有原文、链接、谁改的、几号起);
      c. 只有 service_role 能调, anon / authenticated / PUBLIC 不能;
      d. 照 TV 的样子搭 strategy 替身(13 列、开 RLS、视图用 TV 原文), service_role 对 strategy 没有 USAGE;
      e/f. 以 service_role 调: 每个对上的代号一行, 当前版按 TV 的口径(还没生效的不算、本周方向过期是 NULL),
         没有原文和链接;
      g. 没对上的项目回空; service_role 直接读 strategy.v_current 被拒(只有这个函数一条路);
         strategy 或 v_current 换了属主就当没有(顺序反了时别人抢先建的同名视图不读);
      h. 有替身时重跑 026 不报错, 结果不变;
      h2. 026 自己的 REVOKE / GRANT: 上面几遍里函数都是基线先建的, CREATE OR REPLACE 沿用基线那份 ACL, 026 的授权行
         一次也没单独起过作用; 生产上却是函数还不在时只跑 026。照那条路走一遍(先模拟 autowriter 里新建函数默认就给
         anon / authenticated EXECUTE, 裸 PG 没有这条默认授权), 再核 c 和 f。只跑基线那条路在 _check_no_stale_overloads 里核。
    """
    bad = 0
    fn = "autowriter.deskcore_strategy_current"

    def fail(msg: str) -> None:
        nonlocal bad
        print(f"  [FAIL] 026 · {msg}")
        bad += 1

    sql(f"INSERT INTO autowriter.projects (id, owner_id, name) VALUES "
        f"('{PID_S}', '{UID}', '策略'), ('{PID_S2}', '{UID}', '策略·没对上');")

    # a
    n = sql(f"SELECT count(*) FROM {fn}('{PID_S}');")
    if n != "0":
        fail(f"没有 strategy 时该返回空, 得到 {n!r} 行")

    # b
    got = sql("SELECT p.prosecdef::text || '|' || p.provolatile::text || '|' || array_to_string(p.proconfig, ',') "
              "|| '|' || array_to_string(p.proargnames, ',') FROM pg_proc p JOIN pg_namespace n "
              "ON n.oid = p.pronamespace WHERE n.nspname = 'autowriter' AND p.proname = 'deskcore_strategy_current';")
    want = ("true|s|search_path=pg_catalog|_project_id,tv_project_id,version_no,weekly_until,"
            "content_direction,weekly_direction,writer_notes")
    if got != want:
        fail(f"函数的属性或返回列不对: 期望 {want!r}, 得到 {got!r}")

    # c
    for m in _strategy_exec_grants():
        fail(m)

    # d
    run_sql_text("""
        CREATE SCHEMA strategy;
        CREATE TABLE strategy.versions (
            project_code      TEXT        NOT NULL,
            version_no        INT         NOT NULL,
            effective_on      DATE        NOT NULL,
            weekly_until      DATE,
            content_direction TEXT        NOT NULL,
            weekly_direction  TEXT,
            writer_notes      TEXT,
            original_text     TEXT,
            doc_link          TEXT,
            author_name       TEXT        NOT NULL,
            change_note       TEXT        NOT NULL,
            reverts_to        INT,
            created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (project_code, version_no));
        ALTER TABLE strategy.versions ENABLE ROW LEVEL SECURITY;
        REVOKE ALL ON SCHEMA strategy FROM PUBLIC;
    """ + _TV_STRATEGY_CURRENT_VIEW, "strategy 替身(TV strategy_v1 的表形 + v_current 原文)")
    if sql("SELECT has_schema_privilege('service_role', 'strategy', 'USAGE');") != "f":
        fail("strategy 替身上 service_role 有 USAGE —— 下面「只能经函数读」那条就验不到了")

    # e: 日期取库里的北京今天, 一次取定写成字面量; 离今天最近的边界也差一天, 跑到一半过了零点也不会误判
    d = datetime.date.fromisoformat(sql("SELECT (now() AT TIME ZONE 'Asia/Shanghai')::date;"))

    def day(k: int) -> str:
        return (d + datetime.timedelta(days=k)).isoformat()

    sql("INSERT INTO strategy.versions (project_code, version_no, effective_on, weekly_until, content_direction, "
        "weekly_direction, writer_notes, original_text, doc_link, author_name, change_note) VALUES "
        f"('FAKE_phase1', 1, '{day(-10)}', '{day(-4)}', '旧方向', '上上周', '要点一', 'ORIG_MARK_1', "
        "'https://example.invalid/1', '甲', '第一版'), "
        f"('FAKE_phase1', 2, '{day(-3)}', '{day(3)}', '现方向', '这周', '要点二', 'ORIG_MARK_2', "
        "'https://example.invalid/2', '乙', '换方向'), "
        f"('FAKE_phase1', 3, '{day(2)}', NULL, '后天的方向', NULL, '要点三', 'ORIG_MARK_3', NULL, '丙', '排到后天'), "
        f"('FAKE_phase2', 1, '{day(-2)}', '{day(-1)}', '二号', '过期的这周', NULL, NULL, "
        "'https://example.invalid/4', '丁', '第一版'), "
        f"('FAKE_other', 1, '{day(-1)}', NULL, '别的项目', NULL, '要点五', 'ORIG_MARK_5', "
        "'https://example.invalid/5', '戊', '第一版');")
    sql("INSERT INTO autowriter.tv_project_map (tv_project_id, project_id) VALUES "
        f"('FAKE_phase1', '{PID_S}'), ('FAKE_phase2', '{PID_S}');")

    # f
    sql("GRANT USAGE ON SCHEMA autowriter TO service_role;")
    want_rows = f"FAKE_phase1|2|{day(3)}|现方向|这周|要点二\nFAKE_phase2|1|{day(-1)}|二号||"

    def expect_summary(when: str) -> None:
        ok, out = _try_sql(f"SELECT * FROM {fn}('{PID_S}');", "service_role")
        if not ok or out != want_rows:
            fail(f"{when}: service_role 调该得到两行 {want_rows!r}(当前版、本周方向过期是 NULL), 得到 {out!r}")
        if "ORIG_MARK" in out or "example.invalid" in out:
            fail(f"{when}: 回包里带出了原文或文档链接: {out!r}")

    expect_summary("第一遍")

    # g
    ok, out = _try_sql(f"SELECT count(*) FROM {fn}('{PID_S2}');", "service_role")
    if (ok, out) != (True, "0"):
        fail(f"没对上 TV 代号的项目该回空, 得到 {(ok, out)!r}")
    ok, out = _try_sql("SELECT count(*) FROM strategy.v_current;", "service_role")
    if ok or "permission denied for schema strategy" not in out:
        fail(f"service_role 直接读 strategy.v_current 该被拒(permission denied for schema strategy), 得到 {(ok, out)!r}")
    # 别的角色建的: 给它读得到底表的权限和一条 policy(不然视图自己就报错或读出 0 行, 验不到守卫), 换属主以后函数该当没有
    sql("DO $r$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aw_strategy_other') "
        "THEN CREATE ROLE aw_strategy_other NOLOGIN; END IF; END $r$;")
    sql("GRANT USAGE ON SCHEMA strategy TO aw_strategy_other; GRANT SELECT ON strategy.versions TO aw_strategy_other; "
        "CREATE POLICY other_reads ON strategy.versions FOR SELECT TO aw_strategy_other USING (true);")
    for obj in ("VIEW strategy.v_current", "SCHEMA strategy"):
        sql(f"ALTER {obj} OWNER TO aw_strategy_other;")
        got = _try_sql(f"SELECT count(*) FROM {fn}('{PID_S}');")
        sql(f"ALTER {obj} OWNER TO CURRENT_USER;")
        if got != (True, "0"):
            fail(f"{obj} 换了属主以后该当没有、回空, 得到 {got!r}")
    sql("DROP POLICY other_reads ON strategy.versions; DROP OWNED BY aw_strategy_other; DROP ROLE aw_strategy_other;")

    # h
    text = _shim((REPO / "migrations" / "026_strategy_current.sql").read_text(encoding="utf-8"))
    run_sql_text(text, "026(有 strategy 替身)")
    expect_summary("有替身时重跑 026 之后")

    # h2: 函数不在、默认授权最坏时只跑 026(生产那条路)。删掉 026 里任何一句 REVOKE, 这里的 c 就红
    dp = "ALTER DEFAULT PRIVILEGES IN SCHEMA autowriter {} EXECUTE ON FUNCTIONS {} anon, authenticated;"
    sql(dp.format("GRANT", "TO"))
    sql(f"DROP FUNCTION {fn}(uuid);")
    run_sql_text(text, "026(函数不在、只跑 026)")
    sql(dp.format("REVOKE", "FROM"))
    for m in _strategy_exec_grants():
        fail(f"函数不在时只跑 026 之后: {m}")
    expect_summary("函数不在时只跑 026 之后")

    # i
    sql("DROP SCHEMA strategy CASCADE;")
    sql(f"DELETE FROM autowriter.projects WHERE id IN ('{PID_S}', '{PID_S2}');")    # 级联带走 tv_project_map
    if not bad:
        print("  ✓ 026: 没有 strategy 时回空; 有时每个对上的代号一行、按 TV 的口径取当前版、本周方向过期是 NULL, "
              "不带原文和文档链接; 只有 service_role 能调(只跑 026 时也是), 它直接读 strategy 被拒; 属主不对当没有; 重跑幂等")
    return bad


def _check_style_distillation_cas() -> int:
    """021: exercise concurrent tasks and atomic rollback on a real PostgreSQL server."""
    from concurrent.futures import ThreadPoolExecutor
    pid = "f1111111-1111-1111-1111-111111111111"
    e1, e2, e3 = [f"f2222222-2222-2222-2222-{n:012d}" for n in range(1, 4)]
    sql(f"INSERT INTO autowriter.projects(id, owner_id, name) VALUES ('{pid}', '{UID}', 'style-cas-test');")
    sql(f"INSERT INTO autowriter.user_calibration_notes(project_id,user_id,notes) "
        f"VALUES ('{pid}','{UID}','old rule');")
    sql("INSERT INTO autowriter.style_edits(id,project_id,user_id) VALUES "
        + ",".join(f"('{e}','{pid}','{UID}')" for e in (e1,e2,e3)) + ";")
    revision = sql(f"SELECT updated_at FROM autowriter.user_calibration_notes WHERE project_id='{pid}';")

    def call(note, rev, ids):
        expected = "NULL" if rev is None else "'" + rev + "'::timestamptz"
        edits = "ARRAY[" + ",".join("'" + e + "'::uuid" for e in ids) + "]::uuid[]"
        return (f"SELECT count(*) FROM autowriter.deskcore_save_style_cas('{pid}','{UID}',"
                f"'{note}',{expected},{edits});")

    # Both tasks read the same revision. Exactly one can save, and only its edits are absorbed.
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda pair: sql(call(pair[0],revision,[pair[1]])),
                                [("winner A",e1),("winner B",e2)]))
    assert sorted(results) == ["0","1"], results
    assert sql(f"SELECT count(*) FROM autowriter.style_edits WHERE project_id='{pid}' AND distilled;") == "1"
    current = sql(f"SELECT notes FROM autowriter.user_calibration_notes WHERE project_id='{pid}';")
    current_rev = sql(f"SELECT updated_at FROM autowriter.user_calibration_notes WHERE project_id='{pid}';")
    assert sql(call("replayed stale task",revision,[e1])) == "0"
    assert sql(f"SELECT notes FROM autowriter.user_calibration_notes WHERE project_id='{pid}';") == current

    # A missing/foreign/already absorbed edit makes the entire request a conflict, not a partial save.
    for ids in (["ffffffff-ffff-ffff-ffff-ffffffffffff"], [e1,e2]):
        assert sql(call("must not replace notes",current_rev,ids)) == "0"
    foreign_pid = "f3333333-3333-3333-3333-333333333333"
    sql(f"INSERT INTO autowriter.projects(id,owner_id,name) VALUES ('{foreign_pid}','{UID}','foreign style'); "
        f"UPDATE autowriter.style_edits SET project_id='{foreign_pid}' WHERE id='{e3}';")
    assert sql(call("foreign project edit",current_rev,[e3])) == "0"
    sql(f"UPDATE autowriter.style_edits SET project_id='{pid}' WHERE id='{e3}'; "
        f"DELETE FROM autowriter.projects WHERE id='{foreign_pid}';")
    sql(f"UPDATE autowriter.style_edits SET user_id='ffffffff-ffff-ffff-ffff-ffffffffffff' WHERE id='{e3}';")
    assert sql(call("foreign edit",current_rev,[e3])) == "0"
    sql(f"UPDATE autowriter.style_edits SET user_id='{UID}' WHERE id='{e3}';")

    # Inject a failure after the note UPDATE. PostgreSQL must roll back the note and edit together.
    sql("CREATE FUNCTION autowriter.audit_style_write_failure() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN RAISE EXCEPTION 'synthetic edit failure'; END; $$; "
        "CREATE TRIGGER audit_style_write_failure BEFORE UPDATE ON autowriter.style_edits "
        "FOR EACH ROW EXECUTE FUNCTION autowriter.audit_style_write_failure();")
    failed = subprocess.run(_psql() + ["-tAc",call("must roll back",current_rev,[e3])],capture_output=True,text=True)
    assert failed.returncode != 0 and "synthetic edit failure" in failed.stderr
    assert sql(f"SELECT notes FROM autowriter.user_calibration_notes WHERE project_id='{pid}';") == current
    assert sql(f"SELECT distilled FROM autowriter.style_edits WHERE id='{e3}';") == "f"
    sql("DROP TRIGGER audit_style_write_failure ON autowriter.style_edits; "
        "DROP FUNCTION autowriter.audit_style_write_failure();")

    # A no-edit manual save does not absorb pending edits; first-save races also have one winner.
    assert sql(call("manual notes",current_rev,[])) == "1"
    assert sql(f"SELECT distilled FROM autowriter.style_edits WHERE id='{e3}';") == "f"
    sql(f"DELETE FROM autowriter.user_calibration_notes WHERE project_id='{pid}';")
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = list(pool.map(lambda note: sql(call(note,None,[])), ["first A","first B"]))
    assert sorted(first) == ["0","1"], first
    # NOW() is constant within one transaction. A stale revision must still fail after the first call.
    sql(f"""DO $test$ DECLARE oldrev timestamptz; newrev timestamptz; n int; BEGIN
        SELECT updated_at INTO oldrev FROM autowriter.user_calibration_notes WHERE project_id='{pid}';
        PERFORM * FROM autowriter.deskcore_save_style_cas('{pid}','{UID}','same transaction A',oldrev,ARRAY[]::uuid[]);
        SELECT updated_at INTO newrev FROM autowriter.user_calibration_notes WHERE project_id='{pid}';
        IF newrev <= oldrev THEN RAISE EXCEPTION 'revision did not advance'; END IF;
        SELECT count(*) INTO n FROM autowriter.deskcore_save_style_cas('{pid}','{UID}','stale replay',oldrev,ARRAY[]::uuid[]);
        IF n <> 0 THEN RAISE EXCEPTION 'same-transaction stale revision accepted'; END IF;
        PERFORM * FROM autowriter.deskcore_save_style_cas('{pid}','{UID}','same transaction B',newrev,ARRAY[]::uuid[]);
        IF (SELECT updated_at <= newrev FROM autowriter.user_calibration_notes WHERE project_id='{pid}')
          THEN RAISE EXCEPTION 'second revision did not advance'; END IF;
        END; $test$;""")
    # Simulate a stored revision ahead of the wall clock: a later update still moves forward.
    sql(f"DELETE FROM autowriter.user_calibration_notes WHERE project_id='{pid}'; "
        f"INSERT INTO autowriter.user_calibration_notes(project_id,user_id,notes,updated_at) "
        f"VALUES ('{pid}','{UID}','future revision','2099-01-01T00:00:00Z');")
    assert sql(call("clock rollback safe","2099-01-01T00:00:00Z",[])) == "1"
    assert sql(f"SELECT updated_at > '2099-01-01T00:00:00Z'::timestamptz "
               f"FROM autowriter.user_calibration_notes WHERE project_id='{pid}';") == "t"
    sig = "autowriter.deskcore_save_style_cas(uuid,uuid,text,timestamptz,uuid[])"
    for role, expected in [("anon","f"),("authenticated","f"),("service_role","t")]:
        assert sql(f"SELECT has_function_privilege('{role}','{sig}','EXECUTE');") == expected
    sql(f"DELETE FROM autowriter.projects WHERE id='{pid}';")
    print("  ✓ 021: concurrent/stale tasks cannot overwrite notes; only owned pending edits are absorbed; "
          "note and edits roll back together; first save is atomic; service_role-only RPC")
    return 0


# 历史上出现过、又不在当前基线里的函数签名。基线必须能把它们清干净。
# 形状: (函数名, 旧签名的参数表, 这个签名从哪来)
LEGACY_SIGNATURES = [
    ("deskcore_check_drafts", "UUID, JSONB",
     "2026-09-16 之前的 000_baseline.sql; 链条上由 005 删掉"),
    ("deskcore_commit_fingerprints", "UUID, JSONB, UUID, NUMERIC",
     "migrations/001_deskcore.sql; 链条上由 005 删掉"),
]


DEDUP_NO_SEQSCAN_FUNCS = ("deskcore_check_drafts", "deskcore_commit_fingerprints")


def _check_dedup_no_seqscan(db, label: str) -> int:
    """migrations/023: 两个查重函数的 proconfig 里必须带 enable_seqscan=off。

    `CREATE OR REPLACE FUNCTION` 会把 proconfig 换成新语句里写的 SET —— 以后谁照 019 / 基线的
    写法重建这两个函数、又没再加这个开关, 它就悄悄没了: 查重结论不变, 只是大一点的批又会超过
    PostgREST 的 8 秒上限(2026-11-23 的 57014)。纯文本的测试看不出「重建之后又丢了」, 所以在
    真库上问终态: 完整链条(跑两遍之后)和只跑基线的库都要有。
    """
    bad = 0
    for fn in DEDUP_NO_SEQSCAN_FUNCS:
        got = sql("SELECT coalesce(array_to_string(p.proconfig, ','), '') FROM pg_proc p "
                  "JOIN pg_namespace n ON n.oid = p.pronamespace "
                  f"WHERE n.nspname = 'autowriter' AND p.proname = '{fn}';", db=db)
        if "enable_seqscan=off" not in got.split(","):
            print(f"  [FAIL] {label}: {fn} 的 proconfig 里没有 enable_seqscan=off({got!r}) —— "
                  "重建这个函数的迁移要再加一次开关(见 migrations/023)")
            bad += 1
    if not bad:
        print(f"  ✓ {label}: 两个查重函数都带 enable_seqscan=off(migrations/023)")
    return bad


def _check_no_stale_overloads(baseline) -> int:
    """在一个**先有历史签名**的库上跑基线, 跑完必须只剩一个重载。

    这条守的是 2026-09-16 真的漏掉过的那个场景, 而且它**不在完整链条上**:

      旧基线建 2 参 `deskcore_check_drafts` → 库停在这儿(或停在 001..004)
      → 有人照 migrations/README「已有库跑了也不坏」重跑新基线
      → 新基线的 `CREATE OR REPLACE` 是 3 参的

    关键在于 `CREATE OR REPLACE` 在**参数表变了**的时候【不报错】—— 实测
    PG 16.13: 返回类型变了才报 `cannot change return type`, 参数变了它安静地
    新建一个重载。于是库里同时有 2 参和 3 参两版, 而两参调用当场
    `is not unique`。

    完整链条发现不了, 因为链条一定会跑到 005, 而 005 把旧签名 DROP 了。
    所以这里单独造一个"只有旧签名"的库来问。

    判据刻意写成"基线跑完只剩 1 个重载", 而不是"基线里有没有那句 DROP" ——
    后者是在测实现, 前者是在测行为。
    """
    bad = 0
    db = "parity_legacy"
    sql(f"DROP DATABASE IF EXISTS {db};", db="postgres")
    sql(f"CREATE DATABASE {db};", db="postgres")
    run_sql_text(SHIMS, "Supabase shim(旧签名库)", db=db)
    # 026: 基线里 deskcore_strategy_current 自己的 REVOKE 也要在这条路上起作用。先模拟最坏的默认授权
    # (autowriter 里新建的函数默认给 anon / authenticated EXECUTE), 不然删掉基线里收它们的那两行也看不出来
    sql("ALTER DEFAULT PRIVILEGES IN SCHEMA autowriter GRANT EXECUTE ON FUNCTIONS TO anon, authenticated;", db=db)

    # 造出历史签名。函数体无所谓, 这里问的只是"基线会不会把它清掉"。
    for fn, args, _why in LEGACY_SIGNATURES:
        run_sql_text(
            f"CREATE FUNCTION autowriter.{fn}({args}) RETURNS void "
            f"LANGUAGE sql AS $legacy$ SELECT NULL::void $legacy$;",
            f"造历史签名 {fn}({args})", db=db)

    run_sql_text(_shim(baseline.read_text(encoding="utf-8")),
                 "000_baseline.sql(落在旧签名之上)", db=db)

    for fn, args, why in LEGACY_SIGNATURES:
        n = sql("SELECT count(*) FROM pg_proc p JOIN pg_namespace n "
                "ON n.oid = p.pronamespace WHERE n.nspname = 'autowriter' "
                f"AND p.proname = '{fn}';", db=db)
        if n != "1":
            print(f"  [FAIL] 基线落在旧签名之上后 {fn} 有 {n} 个重载(该是 1 个)。"
                  f"旧签名 ({args}) 来自 {why} —— 基线里缺一句 "
                  f"DROP FUNCTION IF EXISTS autowriter.{fn}({args});")
            bad += 1
    bad += _check_dedup_no_seqscan(db, "只跑基线的库")
    for m in _strategy_exec_grants(db):
        print(f"  [FAIL] 只跑基线的库(默认授权最坏): {m} —— 基线里 deskcore_strategy_current 的 REVOKE / GRANT 少了或写错了")
        bad += 1
    if not bad:
        print("  ✓ 基线落在历史签名之上仍然只剩一个重载"
              "(CREATE OR REPLACE 换参数表不报错、只加重载, 所以必须自己 DROP)")
    return bad


if __name__ == "__main__":
    # 本地跑法(需要 postgresql-16 客户端与服务端):
    #   B=/tmp/awpg && rm -rf $B && mkdir -p $B
    #   initdb -D $B/data -A trust -U postgres
    #   pg_ctl -D $B/data -o "-k $B -p 55432 -c listen_addresses=" -l $B/pg.log start
    #   python tests/sql_parity_check.py $B 55432
    sys.exit(main())
