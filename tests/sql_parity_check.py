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
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from deskcore import fingerprint as fp     # noqa: E402
from deskcore import core                 # noqa: E402
from deskcore import flowinfo             # noqa: E402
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
-- 生产库的 service_role 有 BYPASSRLS, 这里刻意没有: 011 / 016 / 017 那几条要证明的正是「属主建的视图、
-- SECURITY DEFINER 的函数穿得过 RLS」, 有了它就白验了。要它的 025 那几例在自己的事务里临时打开、跟着回滚
-- (_check_rule_edits)。写成显式的一句: 角色是整个实例共用的, 本地重跑时不会从上一次带过来。
ALTER ROLE service_role NOBYPASSRLS;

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

-- pgvector 替身: 解析 '[x1,x2,...]' JSON 数组真算余弦距离 1 - cos(a, b), 让标题向量那一路在真 PG 上也被逐例核验。
CREATE DOMAIN extensions.vector AS text;
CREATE FUNCTION extensions."<=>"(a extensions.vector, b extensions.vector)
  RETURNS float8 LANGUAGE plpgsql IMMUTABLE AS $x$
DECLARE
  dot  float8 := 0.0;
  na   float8 := 0.0;
  nb   float8 := 0.0;
BEGIN
  IF a IS NULL OR b IS NULL THEN
    RETURN NULL;
  END IF;
  SELECT COALESCE(sum((va.val)::float8 * (vb.val)::float8), 0.0),
         COALESCE(sum((va.val)::float8 * (va.val)::float8), 0.0),
         COALESCE(sum((vb.val)::float8 * (vb.val)::float8), 0.0)
    INTO dot, na, nb
    FROM jsonb_array_elements_text(a::text::jsonb) WITH ORDINALITY AS va(val, ord)
    JOIN jsonb_array_elements_text(b::text::jsonb) WITH ORDINALITY AS vb(val, ord)
      ON va.ord = vb.ord;
  IF na <= 0.0 OR nb <= 0.0 THEN
    RETURN 1.0::float8;
  END IF;
  RETURN (1.0::float8 - (dot / (sqrt(na) * sqrt(nb))));
END;
$x$;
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


def _check_project_context() -> int:
    """024: 同一个项目最多一行 pending、最多一行 building(两条部分唯一索引真的挡); error_class 存不进句子;
    materials 超过 40000 字写不进去; hints(品类线索, 12-02 加)只能是对象。全在一个事务里做、最后回滚, 不留行。"""
    bad = 0
    pid = "44444444-4444-4444-4444-444444444444"

    def attempt(stmt: str) -> bool:
        """这一句在一个回滚掉的事务里能不能执行成功(先建项目和一行 pending)。"""
        body = ("BEGIN; "
                f"INSERT INTO autowriter.projects (id, owner_id, name) VALUES ('{pid}', '{UID}', '背景卡'); "
                "INSERT INTO autowriter.project_context (project_id, version, status, materials) "
                f"VALUES ('{pid}', 1, 'pending', 'x'); " + stmt + " ROLLBACK;")
        r = subprocess.run(_psql() + ["-q", "-c", body], capture_output=True, text=True)
        return r.returncode == 0

    cases = [
        ("第二行 pending", f"INSERT INTO autowriter.project_context (project_id, version, status) VALUES ('{pid}', 2, 'pending');", False),
        ("一行 pending + 一行 building", f"INSERT INTO autowriter.project_context (project_id, version, status) VALUES ('{pid}', 2, 'building');", True),
        ("第二行 building", f"INSERT INTO autowriter.project_context (project_id, version, status) VALUES ('{pid}', 2, 'building'), ('{pid}', 3, 'building');", False),
        ("同一个版本号", f"INSERT INTO autowriter.project_context (project_id, version, status) VALUES ('{pid}', 1, 'ready');", False),
        ("error_class 是一句话", f"UPDATE autowriter.project_context SET error_class = 'Timeout: 资料 abc' WHERE project_id = '{pid}';", False),
        ("error_class 是类别", f"UPDATE autowriter.project_context SET error_class = 'content_filter' WHERE project_id = '{pid}';", True),
        ("状态不在五种里", f"UPDATE autowriter.project_context SET status = 'done' WHERE project_id = '{pid}';", False),
        ("资料超过 40000 字", f"UPDATE autowriter.project_context SET materials = repeat('字', 40001) WHERE project_id = '{pid}';", False),
        ("资料正好 40000 字", f"UPDATE autowriter.project_context SET materials = repeat('字', 40000) WHERE project_id = '{pid}';", True),
        ("品类线索是对象", f"UPDATE autowriter.project_context SET hints = '{{\"tv\": \"教育\", \"basis\": \"brand\"}}'::jsonb WHERE project_id = '{pid}';", True),
        ("品类线索是数组", f"UPDATE autowriter.project_context SET hints = '[\"教育\"]'::jsonb WHERE project_id = '{pid}';", False),
        ("项目删了随项目级联删", f"DELETE FROM autowriter.projects WHERE id = '{pid}';", True),
    ]
    for why, stmt, want in cases:
        if attempt(stmt) is not want:
            print(f"  [FAIL] 024 project_context: {why} —— 期望{'能' if want else '不能'}写进去")
            bad += 1
    if sql(f"SELECT count(*) FROM autowriter.project_context WHERE project_id = '{pid}';") != "0":
        print("  [FAIL] 024 的检查留下了行(该全回滚)")
        bad += 1
    if not bad:
        print(f"  ✓ 024 project_context: {len(cases)} 种写法该挡的挡、该过的过(一个项目一行攒着、一行整理中; "
              "失败只存类别; 资料 ≤ 40000 字; 品类线索只能是对象; 随项目级联删)")
    return bad


def _check_knowledge() -> int:
    """029: 包代号 / 条目 key / 状态 / 类型 / 标题长度 / 名字长度的 CHECK 真的挡; 同一个包里 key 不重复; body 只能是对象;
    版本表的动作只有三种; 包删了条目和版本随包级联删。全在一个回滚掉的事务里做, 不留行。"""
    bad = 0

    def attempt(stmt: str) -> bool:
        body = ("BEGIN; "
                "INSERT INTO autowriter.knowledge_packs (pack, title) VALUES ('demo_pack', '示例包'); "
                "INSERT INTO autowriter.knowledge_entries (pack, entry_key, status, kind, title) "
                "VALUES ('demo_pack', 'a.one', 'reviewed', '方法', '示例'); " + stmt + " ROLLBACK;")
        r = subprocess.run(_psql() + ["-q", "-c", body], capture_output=True, text=True)
        return r.returncode == 0

    ins = "INSERT INTO autowriter.knowledge_entries (pack, entry_key, status, kind, title, body) VALUES "
    rev = "INSERT INTO autowriter.knowledge_revisions (pack, entry_key, revision, action, status, kind, title, by_name) VALUES "
    cases = [
        ("合格的一条", ins + "('demo_pack', 'a.two', 'draft', '误区', '示例', '{}'::jsonb);", True),
        ("同一个包同一个 key", ins + "('demo_pack', 'a.one', 'draft', '误区', '示例', '{}'::jsonb);", False),
        ("没有这个包", ins + "('nope_pack', 'a.two', 'draft', '误区', '示例', '{}'::jsonb);", False),
        ("key 带大写", ins + "('demo_pack', 'A.two', 'draft', '误区', '示例', '{}'::jsonb);", False),
        ("状态不在三种里", ins + "('demo_pack', 'a.two', 'done', '误区', '示例', '{}'::jsonb);", False),
        ("类型不在九种里", ins + "('demo_pack', 'a.two', 'draft', '百科', '示例', '{}'::jsonb);", False),
        ("标题超过 40 字", ins + "('demo_pack', 'a.two', 'draft', '误区', repeat('字', 41), '{}'::jsonb);", False),
        ("body 是数组", ins + "('demo_pack', 'a.two', 'draft', '误区', '示例', '[]'::jsonb);", False),
        ("revision 是 0", "UPDATE autowriter.knowledge_entries SET revision = 0 WHERE entry_key = 'a.one';", False),
        ("包代号带大写", "INSERT INTO autowriter.knowledge_packs (pack, title) VALUES ('Demo', '示例');", False),
        ("包名超过 20 字", "INSERT INTO autowriter.knowledge_packs (pack, title) VALUES ('demo_two', repeat('字', 21));", False),
        ("标签维度是对象", "INSERT INTO autowriter.knowledge_packs (pack, title, facets) VALUES ('demo_two', '示例', '{}'::jsonb);", False),
        ("改的人名字超过 20 字", "UPDATE autowriter.knowledge_entries SET updated_by = repeat('字', 21) WHERE entry_key = 'a.one';", False),
        ("建包的人名字超过 20 字", "UPDATE autowriter.knowledge_packs SET created_by = repeat('字', 21) WHERE pack = 'demo_pack';", False),
        ("合格的一版", rev + "('demo_pack', 'a.one', 1, 'save', 'reviewed', '方法', '示例', '示例人');", True),
        ("版本的动作不在三种里", rev + "('demo_pack', 'a.one', 1, 'delete', 'reviewed', '方法', '示例', '示例人');", False),
        ("版本号是 0", rev + "('demo_pack', 'a.one', 0, 'save', 'reviewed', '方法', '示例', '示例人');", False),
        ("版本的名字超过 20 字", rev + "('demo_pack', 'a.one', 1, 'save', 'reviewed', '方法', '示例', repeat('字', 21));", False),
        ("包删了条目随包级联删",
         "DELETE FROM autowriter.knowledge_packs WHERE pack = 'demo_pack'; "
         "DO $$ BEGIN IF EXISTS (SELECT 1 FROM autowriter.knowledge_entries WHERE pack = 'demo_pack') "
         "THEN RAISE EXCEPTION 'left behind'; END IF; END $$;", True),
        ("包删了版本随包级联删",
         rev + "('demo_pack', 'a.one', 1, 'save', 'reviewed', '方法', '示例', '示例人'); "
         "DELETE FROM autowriter.knowledge_packs WHERE pack = 'demo_pack'; "
         "DO $$ BEGIN IF EXISTS (SELECT 1 FROM autowriter.knowledge_revisions WHERE pack = 'demo_pack') "
         "THEN RAISE EXCEPTION 'left behind'; END IF; END $$;", True),
    ]
    for why, stmt, want in cases:
        if attempt(stmt) is not want:
            print(f"  [FAIL] 029 knowledge: {why} —— 期望{'能' if want else '不能'}写进去")
            bad += 1
    if sql("SELECT count(*) FROM autowriter.knowledge_packs WHERE pack = 'demo_pack';") != "0":
        print("  [FAIL] 029 的检查留下了行(该全回滚)")
        bad += 1
    for tbl in ("knowledge_packs", "knowledge_entries", "knowledge_revisions"):
        for role in ("anon", "authenticated"):
            if sql(f"SELECT has_table_privilege('{role}', 'autowriter.{tbl}', 'SELECT');") != "f":
                print(f"  [FAIL] {role} 能读 autowriter.{tbl}")
                bad += 1
    if not bad:
        print(f"  ✓ 029 knowledge: {len(cases)} 种写法该挡的挡、该过的过(包内 key 唯一; 状态 / 类型 / 长度 / 名字 / 形状 / "
              "版本动作都钉住; 条目和版本随包级联删; anon / authenticated 读不到)")
    return bad


def _check_knowledge_drafts() -> int:
    """030: 状态 / scope 长度 / want 范围 / 名字必填 / 形状的 CHECK 真的挡; 一个包同时最多一单在排队或起草(做完的不算);
    包删了单子随包级联删; anon / authenticated 读不到。全在一个回滚掉的事务里做, 不留行。"""
    bad = 0

    def attempt(stmt: str) -> bool:
        body = ("BEGIN; "
                "INSERT INTO autowriter.knowledge_packs (pack, title) VALUES ('demo_pack', '示例包'); "
                "INSERT INTO autowriter.knowledge_draft_jobs (pack, scope, requested_by) "
                "VALUES ('demo_pack', '示例范围', '示例人'); " + stmt + " ROLLBACK;")
        r = subprocess.run(_psql() + ["-q", "-c", body], capture_output=True, text=True)
        return r.returncode == 0

    ins = "INSERT INTO autowriter.knowledge_draft_jobs (pack, status, scope, seeds, want, material, requested_by) VALUES "
    done = "UPDATE autowriter.knowledge_draft_jobs SET status = 'done' WHERE pack = 'demo_pack'; "
    cases = [
        ("同一个包已经有一单在排队", ins + "('demo_pack', 'pending', '示例', '[]', 20, '{}', '示例人');", False),
        ("同一个包已经有一单在排队, 再来一单起草中", ins + "('demo_pack', 'running', '示例', '[]', 20, '{}', '示例人');", False),
        ("上一单做完了再下一单", done + ins + "('demo_pack', 'pending', '示例', '[]', 20, '{}', '示例人');", True),
        ("做完的单子可以有好几行", done + ins + "('demo_pack', 'done', '示例', '[]', 20, '{}', '示例人'); "
         + ins + "('demo_pack', 'failed', '示例', '[]', 20, '{}', '示例人');", True),
        ("状态不在四种里", done + ins + "('demo_pack', 'queued', '示例', '[]', 20, '{}', '示例人');", False),
        ("scope 是空的", done + ins + "('demo_pack', 'pending', '', '[]', 20, '{}', '示例人');", False),
        ("scope 超过 200 字", done + ins + "('demo_pack', 'pending', repeat('字', 201), '[]', 20, '{}', '示例人');", False),
        ("want 是 0", done + ins + "('demo_pack', 'pending', '示例', '[]', 0, '{}', '示例人');", False),
        ("want 超过 40", done + ins + "('demo_pack', 'pending', '示例', '[]', 41, '{}', '示例人');", False),
        ("搜索词是对象", done + ins + "('demo_pack', 'pending', '示例', '{}', 20, '{}', '示例人');", False),
        ("摘要是数组", done + ins + "('demo_pack', 'pending', '示例', '[]', 20, '[]', '示例人');", False),
        ("没填下单人", done + ins + "('demo_pack', 'pending', '示例', '[]', 20, '{}', '');", False),
        ("下单人名字超过 20 字", done + ins + "('demo_pack', 'pending', '示例', '[]', 20, '{}', repeat('字', 21));", False),
        ("没有这个包", ins + "('nope_pack', 'pending', '示例', '[]', 20, '{}', '示例人');", False),
        ("失败类别超过 40 字", "UPDATE autowriter.knowledge_draft_jobs SET error_class = repeat('x', 41);", False),
        ("结果是数组", "UPDATE autowriter.knowledge_draft_jobs SET result = '[]'::jsonb;", False),
        ("包删了单子随包级联删",
         "DELETE FROM autowriter.knowledge_packs WHERE pack = 'demo_pack'; "
         "DO $$ BEGIN IF EXISTS (SELECT 1 FROM autowriter.knowledge_draft_jobs WHERE pack = 'demo_pack') "
         "THEN RAISE EXCEPTION 'left behind'; END IF; END $$;", True),
    ]
    for why, stmt, want in cases:
        if attempt(stmt) is not want:
            print(f"  [FAIL] 030 knowledge_drafts: {why} —— 期望{'能' if want else '不能'}写进去")
            bad += 1
    if sql("SELECT count(*) FROM autowriter.knowledge_packs WHERE pack = 'demo_pack';") != "0":
        print("  [FAIL] 030 的检查留下了行(该全回滚)")
        bad += 1
    for role in ("anon", "authenticated"):
        if sql(f"SELECT has_table_privilege('{role}', 'autowriter.knowledge_draft_jobs', 'SELECT');") != "f":
            print(f"  [FAIL] {role} 能读 autowriter.knowledge_draft_jobs")
            bad += 1
    if not bad:
        print(f"  ✓ 030 knowledge_drafts: {len(cases)} 种写法该挡的挡、该过的过(一个包同时一单在排队或起草; 状态 / 长度 / "
              "范围 / 名字 / 形状都钉住; 随包级联删; anon / authenticated 读不到)")
    return bad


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
                "draft_snapshots",                                    # 018
                "project_context",                                    # 024
                "knowledge_packs", "knowledge_entries", "knowledge_revisions",   # 029
                "knowledge_draft_jobs"):                                  # 030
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
               "deskcore_strategy_current",                          # 026
               "deskcore_consume_angles",                            # 028
               "deskcore_supersede_snapshots",                       # 028
               "deskcore_check_drafts_excluding",                    # 031
               "flow_signals", "flow_snapshot"):                     # 032、033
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
    # 024 的 project_context 存的是客户资料原文: 故意只给 SELECT / INSERT / UPDATE(不要的版本改成 retired, 项目删了随项目
    # 级联删)。只有这一张例外, 而且反过来钉: 它必须有那三个、必须**没有** DELETE —— 谁顺手补了 DELETE, 这里一样红。
    no_delete = ("project_context",)
    rows = sql(
        "SELECT c.relname || '|' || "
        + " || ',' || ".join(
            f"(CASE WHEN has_table_privilege('service_role', c.oid, '{p}')"
            f" THEN '' ELSE '{p}' END)" for p in needed)
        + " FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
          "WHERE n.nspname='autowriter' AND c.relkind='r' "
          "AND c.relname NOT IN (" + ", ".join(f"'{t}'" for t in no_delete) + ") "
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
              "SELECT/INSERT/UPDATE/DELETE(建表 ≠ 能访问, 2026-08-26 的教训; "
              f"{', '.join(no_delete)} 故意没有 DELETE, 下一条单独查)")
    for tbl in no_delete:
        got = sql("SELECT string_agg(p || '=' || has_table_privilege('service_role', 'autowriter." + tbl + "', p)::text, ',' "
                  "ORDER BY p) FROM unnest(array['DELETE','INSERT','SELECT','UPDATE']) p;")
        if got != "DELETE=false,INSERT=true,SELECT=true,UPDATE=true":
            print(f"  [FAIL] autowriter.{tbl} 该是 SELECT/INSERT/UPDATE 有、DELETE 没有(024), 得到 {got!r}")
            bad += 1
        for role in ("anon", "authenticated"):
            if sql(f"SELECT has_table_privilege('{role}', 'autowriter.{tbl}', 'SELECT');") != "f":
                print(f"  [FAIL] {role} 能读 autowriter.{tbl}(客户资料原文)")
                bad += 1
    bad += _check_project_context()
    bad += _check_knowledge()
    bad += _check_knowledge_drafts()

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
    for fn in ("deskcore_check_drafts", "deskcore_commit_fingerprints", "deskcore_check_drafts_excluding"):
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
    bad += _check_rule_edits(None, "完整链条(含第二遍)", lock_case=True)
    bad += _check_rule_edits_prod_shape()
    bad += _check_writer_layers()
    bad += _check_card_i_batch_and_dedup_counterexamples(None, "完整链条(含第二遍)")
    bad += _check_dedup_excluding(None, "完整链条(含第二遍)")
    bad += _check_dedup_no_seqscan(None, "完整链条(含第二遍)")
    bad += _check_no_stale_overloads(files[0])
    bad += _check_flow_signals(files[0])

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
# 一个生产库上已经不存在的口径)。照抄自 truth-vault 仓 main 上的 schemas/strategy_v1.sql, 这个文件最后一次改是
# 063c3c4(2026-12-08)。核有没有漂: 在 truth-vault 里 git diff 063c3c4 main -- schemas/strategy_v1.sql, 没输出就是没变。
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
    给了 role 就先 SET SESSION AUTHORIZATION 成它(-q 不出 SET 那一行, 多行结果可以原样比): session_user 也跟着换, 不再是
    函数属主 postgres。生产上 PostgREST 以 authenticator 连进来, session_user 也不是属主; 只用 -c role= 切的话
    session_user 还是 postgres, 守卫里把 current_user 错写成 session_user 也照样绿。"""
    pre = ["-q", "-c", f"SET SESSION AUTHORIZATION {role}"] if role else []
    r = subprocess.run(_psql() + pre + ["-tAc", q], capture_output=True, text=True)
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
         strategy 或 v_current 换了属主就当没有(顺序反了时别人抢先建的同名视图不读); 函数属主不是 superuser、
         对别人建的 strategy 没有 USAGE 时也是回空, 不报错;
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
    # 生产上的函数属主 postgres 不是 superuser: strategy 是别的角色建的、又没给它 USAGE 时, to_regclass 不回 NULL、
    # 报 42501。本 harness 是 superuser 跑的, 看不到这一条, 借一个非 superuser 角色当一会儿函数属主
    sql("DO $r$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aw_strategy_fn_owner') "
        "THEN CREATE ROLE aw_strategy_fn_owner NOLOGIN; END IF; END $r$;")
    sql(f"ALTER FUNCTION {fn}(uuid) OWNER TO aw_strategy_fn_owner; ALTER SCHEMA strategy OWNER TO aw_strategy_other;")
    got = _try_sql(f"SELECT count(*) FROM {fn}('{PID_S}');")
    sql(f"ALTER SCHEMA strategy OWNER TO CURRENT_USER; ALTER FUNCTION {fn}(uuid) OWNER TO CURRENT_USER; "
        "DROP ROLE aw_strategy_fn_owner;")
    if got != (True, "0"):
        fail(f"函数属主不是 superuser、对别人建的 strategy 没有 USAGE 时该当没有、回空, 得到 {got!r}")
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
    sig = "autowriter.deskcore_save_style_cas(uuid,uuid,text,timestamptz,uuid[],uuid)"
    for role, expected in [("anon","f"),("authenticated","f"),("service_role","t")]:
        assert sql(f"SELECT has_function_privilege('{role}','{sig}','EXECUTE');") == expected
    sql(f"DELETE FROM autowriter.projects WHERE id='{pid}';")
    print("  ✓ 021: concurrent/stale tasks cannot overwrite notes; only owned pending edits are absorbed; "
          "note and edits roll back together; first save is atomic; service_role-only RPC")
    return 0


# ── 025: 规则改动留痕 ──────────────────────────────────────────────────────
# 夹具全是编出来的 id。每一例是一个 psql 脚本、一个事务, 最后 ROLLBACK, 库里什么都不留。
RE_IDS = {
    "P1": "00000000-0000-0000-0000-0000000025a1",   # 规则 R 和条目 N 所在的项目
    "P2": "00000000-0000-0000-0000-0000000025a2",   # 同一个身份的另一个项目
    "PK": "00000000-0000-0000-0000-0000000025ae",   # 把 P1 临时挪过去的 id(混删留痕的那一招)
    "U": "00000000-0000-0000-0000-0000000025b1",    # 两个项目的主人, 全局规则 G 的主人
    "U2": "00000000-0000-0000-0000-0000000025b2",   # 别的身份
    "R": "00000000-0000-0000-0000-0000000025c1",    # P1 的项目规则
    "G": "00000000-0000-0000-0000-0000000025c2",    # U 的全局规则
    "N": "00000000-0000-0000-0000-0000000025c3",    # P1 里的一条笔记(不是规则)
    "X": "00000000-0000-0000-0000-0000000025cf",    # 不存在
}
RE_KEY = "a1b2c3d4e5f60718"
RULE_EDITS_FUNCS = {
    "deskcore_rule_edits_append_only": "",
    "deskcore_rule_set_state": "uuid, uuid, uuid, jsonb, text, text, jsonb, text, uuid, boolean",
    "deskcore_rule_undo": "bigint, uuid, uuid, text, text, text, uuid, boolean",
}

# 025 文件头「跑完核」用的就是这一句: 生产库跑完 025 后的输出要和本地 harness 的逐字相同。只读, 只碰目录。
RULE_EDITS_FINGERPRINT_SQL = """
SELECT 'col ' || a.attnum || ' ' || a.attname || ' ' || format_type(a.atttypid, a.atttypmod)
       || CASE WHEN a.attnotnull THEN ' not null' ELSE '' END
       || coalesce(' default ' || pg_get_expr(d.adbin, d.adrelid), '')
       || CASE a.attidentity WHEN 'a' THEN ' identity always' WHEN 'd' THEN ' identity by default' ELSE '' END
  FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
 WHERE a.attrelid = 'autowriter.rule_edits'::regclass AND a.attnum > 0 AND NOT a.attisdropped
UNION ALL
SELECT 'con ' || conname || ' ' || pg_get_constraintdef(oid)
  FROM pg_constraint WHERE conrelid = 'autowriter.rule_edits'::regclass
UNION ALL
SELECT 'idx ' || pg_get_indexdef(indexrelid) FROM pg_index WHERE indrelid = 'autowriter.rule_edits'::regclass
UNION ALL
SELECT 'trg ' || pg_get_triggerdef(oid) || ' enabled=' || tgenabled::text
  FROM pg_trigger WHERE tgrelid = 'autowriter.rule_edits'::regclass AND NOT tgisinternal
UNION ALL
SELECT 'ri-on-projects ' || count(*) FROM pg_trigger
 WHERE tgrelid = 'autowriter.projects'::regclass AND tgconstrrelid = 'autowriter.rule_edits'::regclass
UNION ALL
SELECT 'rel ' || c.relname || ' kind=' || c.relkind::text || ' owner=' || pg_get_userbyid(c.relowner)
       -- 不印 relacl 原文: PG17 给属主多了一个 MAINTAIN(m), 同样的授权在 17 上印出来不一样。按权限名列出、滤掉它
       || ' acl=' || coalesce((SELECT string_agg(e, ',' ORDER BY e) FROM (
                                   SELECT CASE x.grantee WHEN 0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee) END
                                          || ':' || x.privilege_type || '/' || pg_get_userbyid(x.grantor) AS e
                                     FROM aclexplode(c.relacl) x WHERE x.privilege_type <> 'MAINTAIN') s), '-')
       || ' rls=' || c.relrowsecurity || ' force=' || c.relforcerowsecurity
  FROM pg_class c
 WHERE c.oid IN ('autowriter.rule_edits'::regclass,
                 pg_get_serial_sequence('autowriter.rule_edits', 'id')::regclass)
UNION ALL
SELECT 'policies ' || count(*) FROM pg_policy WHERE polrelid = 'autowriter.rule_edits'::regclass
UNION ALL
SELECT 'fn ' || p.proname || '(' || pg_get_function_identity_arguments(p.oid) || ') -> '
       || pg_get_function_result(p.oid) || ' owner=' || pg_get_userbyid(p.proowner)
       || ' definer=' || p.prosecdef || ' config=' || coalesce(p.proconfig::text, '-')
       || ' acl=' || coalesce(p.proacl::text, '-') || ' md5=' || md5(p.prosrc)
  FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE n.nspname = 'autowriter'
   AND p.proname IN ('deskcore_rule_edits_append_only', 'deskcore_rule_set_state', 'deskcore_rule_undo')
ORDER BY 1;
"""


def _rule_edits_helpers() -> str:
    """每个脚本开头以属主身份建的几个 pg_temp 小函数(事务回滚时跟着没了)。

    预期的报错在 SQL 里断言(pg_temp.expect 在子事务里跑, 比对 SQLSTATE): 一个脚本里能连着验好几条拒绝,
    拒绝之后再验「什么都没变」也才有意义。psql 的 ON_ERROR_STOP 只负责「有一条没对上就整段失败」。
    改动编号用事务级的自定义参数在语句之间传(pg_temp.keep / pg_temp.got)。
    """
    ids = " ".join(f"WHEN '{k}' THEN '{v}'" for k, v in RE_IDS.items())
    key = (f"CASE _key WHEN 'auto' THEN CASE WHEN _via = 'page' THEN '{RE_KEY}' END "
           "WHEN 'none' THEN NULL ELSE _key END")
    return f"""
CREATE FUNCTION pg_temp.id(_k TEXT) RETURNS UUID LANGUAGE sql IMMUTABLE
    AS $f$ SELECT (CASE _k {ids} END)::uuid $f$;
CREATE FUNCTION pg_temp.ok(_cond BOOLEAN, _what TEXT) RETURNS VOID LANGUAGE plpgsql AS $f$
BEGIN
    IF _cond IS NOT TRUE THEN
        RAISE EXCEPTION 'check failed: %', _what;
    END IF;
END $f$;
CREATE FUNCTION pg_temp.expect(_state TEXT, _sql TEXT, _forbid TEXT DEFAULT NULL, _want TEXT DEFAULT NULL,
                               _hint TEXT DEFAULT NULL)
    RETURNS VOID
LANGUAGE plpgsql AS $f$
DECLARE
    got TEXT;
    msg TEXT;
    detail TEXT;
    hint TEXT;
BEGIN
    BEGIN
        EXECUTE _sql;
    EXCEPTION WHEN OTHERS THEN
        GET STACKED DIAGNOSTICS got = RETURNED_SQLSTATE, msg = MESSAGE_TEXT, detail = PG_EXCEPTION_DETAIL,
                                hint = PG_EXCEPTION_HINT;
    END;
    IF got IS DISTINCT FROM _state THEN
        RAISE EXCEPTION 'expected SQLSTATE %, got % (%) from: %', _state, coalesce(got, 'success'),
            coalesce(msg, '-'), _sql;
    END IF;
    -- store.rpc_missing 认这两句为「迁移没跑」; 第三个参数是这一条的报错里不许出现的字(规则原文、permission denied)
    IF msg ILIKE '%does not exist%' OR msg ILIKE '%could not find the function%'
       OR (_forbid IS NOT NULL AND strpos(msg || ' ' || coalesce(detail, ''), _forbid) > 0) THEN
        RAISE EXCEPTION 'error text must not say this: % / % (from: %)', msg, detail, _sql;
    END IF;
    -- 第四个参数: 报错里必须有的字。同一个 SQLSTATE 有几道关(几种 PT409)时, 靠它分清拦下的是哪一道
    IF _want IS NOT NULL AND strpos(coalesce(msg, ''), _want) = 0 THEN
        RAISE EXCEPTION 'expected the error to say "%", got: % (from: %)', _want, msg, _sql;
    END IF;
    -- 第五个参数: HINT 必须正好是这个词(PT409 的几种拒法给代码 PR 分措辞用的就是它)
    IF _hint IS NOT NULL AND hint IS DISTINCT FROM _hint THEN
        RAISE EXCEPTION 'expected HINT "%", got "%" (from: %)', _hint, hint, _sql;
    END IF;
END $f$;
CREATE FUNCTION pg_temp.keep(_k TEXT, _v BIGINT) RETURNS BIGINT LANGUAGE plpgsql AS $f$
BEGIN
    PERFORM set_config('aw025.' || _k, coalesce(_v::text, ''), true);
    RETURN _v;
END $f$;
CREATE FUNCTION pg_temp.got(_k TEXT) RETURNS BIGINT LANGUAGE sql STABLE
    AS $f$ SELECT nullif(current_setting('aw025.' || _k), '')::bigint $f$;
CREATE FUNCTION pg_temp.st(_m TEXT, _p TEXT, _f TEXT, _via TEXT, _u TEXT DEFAULT 'U', _expect TEXT DEFAULT NULL,
                           _name TEXT DEFAULT 'tester', _key TEXT DEFAULT 'auto') RETURNS BIGINT LANGUAGE sql
    AS $f$ SELECT edit_id FROM autowriter.deskcore_rule_set_state(pg_temp.id(_m), pg_temp.id(_p), pg_temp.id(_u),
                  _f::jsonb, _via, _name, _expect::jsonb, {key}) $f$;
CREATE FUNCTION pg_temp.un(_e BIGINT, _p TEXT, _via TEXT, _u TEXT DEFAULT 'U', _key TEXT DEFAULT 'auto')
    RETURNS BIGINT LANGUAGE sql
    AS $f$ SELECT edit_id FROM autowriter.deskcore_rule_undo(_e, pg_temp.id(_p), pg_temp.id(_u), _via, 'tester',
                  {key}) $f$;
"""


_RULE_EDITS_FIXTURE = """
INSERT INTO autowriter.projects (id, owner_id, name)
VALUES (pg_temp.id('P1'), pg_temp.id('U'), 'rule-edits-p1'), (pg_temp.id('P2'), pg_temp.id('U'), 'rule-edits-p2');
INSERT INTO autowriter.memories (id, scope, project_id, content, user_id, status, severity, memory_type, embedding)
VALUES (pg_temp.id('R'), 'project', pg_temp.id('P1'), 'synthetic project rule', pg_temp.id('U'),
        'confirmed', 'soft', 'rule', '[0.1,0.2]'),
       (pg_temp.id('G'), 'global', NULL, 'synthetic global rule', pg_temp.id('U'),
        'confirmed', 'soft', 'rule', '[0.1,0.2]'),
       (pg_temp.id('N'), 'project', pg_temp.id('P1'), 'synthetic note', pg_temp.id('U'),
        'confirmed', 'soft', 'note', NULL);
"""

# 每一例: (名字, 以 service_role 跑的步骤)。步骤里 RESET ROLE / SET LOCAL ROLE service_role 包着的是属主那几步。
_RULE_EDITS_CASES = [
    ("edit", r"""
-- 页面静音: 回编号、库里改了、正好记一行、这一行说清谁 / 从哪 / 哪个项目、两张整行快照不带向量
SELECT pg_temp.keep('e1', pg_temp.st('R', 'P1', '{"muted_until": "2030-01-01T00:00:00Z"}', 'page', _name => '  tester one '));
SELECT pg_temp.ok(pg_temp.got('e1') IS NOT NULL, 'page mute returns an edit id');
SELECT pg_temp.ok((SELECT muted_until = '2030-01-01T00:00:00Z'::timestamptz FROM autowriter.memories
                    WHERE id = pg_temp.id('R')), 'muted_until is written');
SELECT pg_temp.ok((SELECT count(*) = 1 FROM autowriter.rule_edits), 'one edit, one log row');
SELECT pg_temp.ok((SELECT target = 'rule' AND action = 'state' AND via = 'page' AND project_id = pg_temp.id('P1')
                          AND memory_id = pg_temp.id('R') AND by_name = 'tester one' AND by_key = '@KEY@'
                          AND undoes IS NULL
                     FROM autowriter.rule_edits WHERE id = pg_temp.got('e1')), 'the row says who, how and where');
SELECT pg_temp.ok((SELECT NOT before ? 'embedding' AND NOT after ? 'embedding'
                          AND before ->> 'content' = 'synthetic project rule'
                          AND before -> 'muted_until' = 'null'::jsonb AND after ->> 'muted_until' IS NOT NULL
                          AND before - 'muted_until' = after - 'muted_until'
                     FROM autowriter.rule_edits WHERE id = pg_temp.got('e1')),
                  'full images without embedding; only muted_until differs');
-- 「我看到的是这样」只有 muted_until 对不上, 也拒
SELECT pg_temp.expect('PT409', $$SELECT pg_temp.st('R', 'P1', '{"status": "candidate"}', 'chat',
                      _expect => '{"muted_until": "2031-01-01T00:00:00Z"}')$$, _hint => 'stale_read');
-- 回来的两张快照就是存下的那两张; 备注名截到 40 字
DO $c$
DECLARE
    r RECORD;
BEGIN
    SELECT * INTO r FROM autowriter.deskcore_rule_set_state(pg_temp.id('R'), pg_temp.id('P1'), pg_temp.id('U'),
        '{"status": "candidate"}', 'chat', repeat('n', 50));
    PERFORM pg_temp.ok((SELECT e.before = r.before AND e.after = r.after AND e.by_name = repeat('n', 40)
                               AND e.via = 'chat' AND e.by_key IS NULL
                          FROM autowriter.rule_edits e WHERE e.id = r.edit_id),
                       'returned images are the stored ones; by_name cut to 40');
END $c$;
-- 改成现在的样子: 不记、编号为空、两张快照都是当前行
SELECT pg_temp.ok((SELECT edit_id IS NULL AND before = after AND before ->> 'status' = 'candidate'
                     FROM autowriter.deskcore_rule_set_state(pg_temp.id('R'), pg_temp.id('P1'), pg_temp.id('U'),
                          '{"status": "candidate"}', 'chat', 'tester')), 'a no-op edit returns the row twice, no id');
SELECT pg_temp.ok((SELECT count(*) = 2 FROM autowriter.rule_edits), 'a no-op edit writes no row');
-- 备注名里的控制字符换成空格、去首尾空格
SELECT pg_temp.keep('e3', pg_temp.st('R', 'P1', '{"status": "confirmed"}', 'chat', _name => E'\ttab\nname '));
SELECT pg_temp.ok((SELECT by_name = 'tab name' FROM autowriter.rule_edits WHERE id = pg_temp.got('e3')),
                  'control characters become spaces');
-- 入参
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '{"status": "candidate"}', 'mail')$$);
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '{"status": "candidate"}', 'chat', _name => E' \t ')$$);
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '{"status": "candidate"}', 'chat', _key => 'NOT-HEX')$$);
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '{"status": "candidate"}', 'page', _key => 'none')$$);
SELECT pg_temp.expect('42501', $$SELECT pg_temp.st('R', 'P1', '{"status": "candidate"}', 'chat', _u => NULL)$$,
                      'permission denied');
-- 白名单: 对话 status / muted_until / severity / applicability; 页面只有前两个; _expect 的键也查
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '{"content": "x"}', 'chat')$$);
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '{}', 'chat')$$);
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '[]', 'chat')$$);
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '{"frequency": 5}', 'chat')$$);
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '{"severity": "hard"}', 'page')$$);
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '{"applicability": "x"}', 'page')$$);
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '{"status": "candidate"}', 'chat', _expect => '{"content": "x"}')$$);
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '{"status": "candidate"}', 'chat', _expect => '[]')$$);
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '{"x does not exist": 1}', 'chat')$$);
-- 取值: 拒成 22023, 报错里不带规则原文(memories 的 23514 / 23502 的 DETAIL 带整行)
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '{"status": "retired"}', 'chat')$$, 'synthetic project rule');
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '{"status": null}', 'chat')$$);
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '{"severity": "fatal"}', 'chat')$$, 'synthetic project rule');
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '{"severity": null}', 'chat')$$, 'synthetic project rule');
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '{"muted_until": "infinity"}', 'page')$$);
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '{"muted_until": "12000-01-01T00:00:00Z"}', 'page')$$);
-- 解析不了的值: 22023, 报错不回显传进来的值(值里带 "does not exist" 时 store.rpc_missing 会当成迁移没跑)
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '{"muted_until": "soon"}', 'page')$$);
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '{"muted_until": "relation x does not exist"}', 'page')$$,
                      'relation x');
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('R', 'P1', '{"status": "candidate"}', 'chat',
                      _expect => '{"muted_until": "function x does not exist"}')$$, 'function x');
-- 「我看到的是这样」: 对不上 PT409 什么都不改; 对得上就改(换个时区、换个偏移写同一时刻也算对得上)
SELECT pg_temp.expect('PT409', $$SELECT pg_temp.st('R', 'P1', '{"muted_until": null}', 'page', _expect => '{"status": "candidate"}')$$,
                      _want => 'changed since it was read', _hint => 'stale_read');
SET LOCAL TimeZone = 'Asia/Shanghai';
SELECT pg_temp.ok(pg_temp.st('R', 'P1', '{"muted_until": null}', 'page',
                  _expect => '{"status": "confirmed", "muted_until": "2030-01-01T08:00:00+08:00"}') IS NOT NULL,
                  'a matching expect passes in another time zone');
-- 只传 muted_until、而它本来就是这个值: 不记
SELECT pg_temp.ok(pg_temp.st('R', 'P1', '{"muted_until": null}', 'page') IS NULL, 'unmuting an unmuted rule is a no-op');
SELECT pg_temp.ok((SELECT count(*) = 4 FROM autowriter.rule_edits), 'four real edits, four rows; refusals write none');
SELECT pg_temp.ok((SELECT status = 'confirmed' AND muted_until IS NULL AND severity = 'soft' AND applicability IS NULL
                     FROM autowriter.memories WHERE id = pg_temp.id('R')), 'refused calls changed nothing');
"""),
    ("scope", r"""
-- 别的项目、没给项目、全局规则上页面、别人的全局规则: 42501, 不说 permission denied
SELECT pg_temp.expect('42501', $$SELECT pg_temp.st('R', 'P2', '{"status": "candidate"}', 'page')$$, 'permission denied');
SELECT pg_temp.expect('42501', $$SELECT pg_temp.st('R', 'P2', '{"status": "candidate"}', 'chat')$$, 'permission denied');
SELECT pg_temp.expect('42501', $$SELECT pg_temp.st('R', NULL, '{"status": "candidate"}', 'chat')$$, 'permission denied');
SELECT pg_temp.expect('42501', $$SELECT pg_temp.st('G', 'P1', '{"status": "candidate"}', 'page')$$, 'permission denied');
SELECT pg_temp.expect('42501', $$SELECT pg_temp.st('G', NULL, '{"status": "candidate"}', 'chat', _u => 'U2')$$, 'permission denied');
-- 先核归属再看类型: 别的项目里的条目不说它是什么
SELECT pg_temp.expect('42501', $$SELECT pg_temp.st('N', 'P2', '{"status": "candidate"}', 'chat')$$);
SELECT pg_temp.expect('22023', $$SELECT pg_temp.st('N', 'P1', '{"status": "candidate"}', 'chat')$$);
SELECT pg_temp.expect('PT404', $$SELECT pg_temp.st('X', 'P1', '{"status": "candidate"}', 'chat')$$);
SELECT pg_temp.expect('PT404', $$SELECT pg_temp.un(987654321, 'P1', 'chat')$$);
SELECT pg_temp.ok((SELECT count(*) = 0 FROM autowriter.rule_edits), 'refused calls write nothing');
-- 主人在对话里改自己的全局规则: 记一行, 不挂项目
SELECT pg_temp.keep('g1', pg_temp.st('G', 'P1', '{"status": "candidate"}', 'chat'));
SELECT pg_temp.ok((SELECT project_id IS NULL AND memory_id = pg_temp.id('G') FROM autowriter.rule_edits
                    WHERE id = pg_temp.got('g1')), 'a global edit is logged without a project');
SELECT pg_temp.keep('e1', pg_temp.st('R', 'P1', '{"status": "candidate"}', 'chat'));
-- 撤销: 不是这个项目 / 这个身份的改动一律「没有」, 页面看不见全局规则的改动
SELECT pg_temp.expect('PT404', $$SELECT pg_temp.un(pg_temp.got('g1'), 'P1', 'page')$$);
SELECT pg_temp.expect('PT404', $$SELECT pg_temp.un(pg_temp.got('g1'), NULL, 'chat', _u => 'U2')$$);
SELECT pg_temp.expect('PT404', $$SELECT pg_temp.un(pg_temp.got('e1'), 'P2', 'chat')$$);
SELECT pg_temp.expect('PT404', $$SELECT pg_temp.un(pg_temp.got('e1'), 'P2', 'page')$$);
SELECT pg_temp.expect('PT404', $$SELECT pg_temp.un(pg_temp.got('e1'), NULL, 'chat')$$);
-- 对话里总带着当前项目: 从 P2 的对话撤全局规则的改动照样行, 记下的这一行也不挂项目
SELECT pg_temp.keep('ug', pg_temp.un(pg_temp.got('g1'), 'P2', 'chat'));
SELECT pg_temp.ok(pg_temp.got('ug') IS NOT NULL, 'the owner undoes a global edit in chat');
SELECT pg_temp.ok((SELECT project_id IS NULL AND undoes = pg_temp.got('g1') FROM autowriter.rule_edits
                    WHERE id = pg_temp.got('ug')), 'a global undo is logged without a project');
SELECT pg_temp.ok((SELECT status = 'confirmed' FROM autowriter.memories WHERE id = pg_temp.id('G')),
                  'the global undo restored the status');
"""),
    ("undo", r"""
-- 撤销: 值回去了; 新的一行指着被撤的那次, 前后两张快照对调
SELECT pg_temp.keep('e1', pg_temp.st('R', 'P1', '{"muted_until": "2030-01-01T00:00:00Z"}', 'page'));
-- 回来的两张快照就是存下的那两张
DO $c$
DECLARE
    r RECORD;
BEGIN
    SELECT * INTO r FROM autowriter.deskcore_rule_undo(pg_temp.got('e1'), pg_temp.id('P1'), pg_temp.id('U'),
        'page', 'tester', '@KEY@');
    PERFORM pg_temp.keep('u1', r.edit_id);
    PERFORM pg_temp.ok((SELECT e.before = r.before AND e.after = r.after
                          FROM autowriter.rule_edits e WHERE e.id = r.edit_id),
                       'undo returns the stored images');
END $c$;
SELECT pg_temp.ok((SELECT muted_until IS NULL FROM autowriter.memories WHERE id = pg_temp.id('R')), 'undo restores');
SELECT pg_temp.ok((SELECT u.undoes = e.id AND u.action = 'state' AND u.via = 'page'
                          AND u.before = e.after AND u.after = e.before
                     FROM autowriter.rule_edits u JOIN autowriter.rule_edits e ON e.id = pg_temp.got('e1')
                    WHERE u.id = pg_temp.got('u1')), 'the undo row points at the edit, images swapped');
-- 撤过了的不能再撤; 撤「撤销」(重做)可以
SELECT pg_temp.expect('PT409', $$SELECT pg_temp.un(pg_temp.got('e1'), 'P1', 'page')$$, _want => 'already undone',
                      _hint => 'already_undone');
SELECT pg_temp.keep('r1', pg_temp.un(pg_temp.got('u1'), 'P1', 'page'));
SELECT pg_temp.ok((SELECT muted_until = '2030-01-01T00:00:00Z'::timestamptz FROM autowriter.memories
                    WHERE id = pg_temp.id('R')), 'undoing the undo puts the mute back');
-- 之后又改过: 拒
SELECT pg_temp.keep('e2', pg_temp.st('R', 'P1', '{"status": "candidate"}', 'chat'));
SELECT pg_temp.expect('PT409', $$SELECT pg_temp.un(pg_temp.got('r1'), 'P1', 'page')$$, _want => 'changed again',
                      _hint => 'changed_again');
-- 留痕之外改过(属主直接 UPDATE): 值对不上, 拒
RESET ROLE;
UPDATE autowriter.memories SET status = 'confirmed' WHERE id = pg_temp.id('R');
SET LOCAL ROLE service_role;
SELECT pg_temp.expect('PT409', $$SELECT pg_temp.un(pg_temp.got('e2'), 'P1', 'chat')$$, _want => 'outside the log',
                      _hint => 'outside_log');
-- 对话改的 severity: 页面撤不了(页面只管停用 / 恢复), 对话撤得了
SELECT pg_temp.keep('e3', pg_temp.st('R', 'P1', '{"severity": "hard"}', 'chat'));
SELECT pg_temp.expect('22023', $$SELECT pg_temp.un(pg_temp.got('e3'), 'P1', 'page')$$, _want => 'page cannot change');
SELECT pg_temp.ok(pg_temp.un(pg_temp.got('e3'), 'P1', 'chat') IS NOT NULL, 'chat undoes a severity edit');
SELECT pg_temp.ok((SELECT severity = 'soft' FROM autowriter.memories WHERE id = pg_temp.id('R')), 'severity restored');
-- 应用直接插的 create 行: 撤销还不支持
INSERT INTO autowriter.rule_edits (project_id, memory_id, action, after, via, by_name)
VALUES (pg_temp.id('P1'), pg_temp.id('R'), 'create', '{"content": "synthetic project rule"}', 'chat', 'tester');
SELECT pg_temp.expect('0A000', $$SELECT pg_temp.un((SELECT max(id) FROM autowriter.rule_edits), 'P1', 'chat')$$);
-- 绕过函数直接插第二条「撤销 e1」: 唯一索引兜住
SELECT pg_temp.expect('23505', $$INSERT INTO autowriter.rule_edits
    (project_id, memory_id, action, before, after, via, by_name, undoes)
    SELECT project_id, memory_id, 'state', after, before, 'chat', 'tester', id
      FROM autowriter.rule_edits WHERE id = pg_temp.got('e1')$$);
SELECT pg_temp.ok((SELECT count(*) = 7 FROM autowriter.rule_edits), 'e1 u1 r1 e2 e3, the undo of e3, the create row');
"""),
    ("outside_log_other_field", r"""
-- 页面静音之后, status 被不留痕的路子改了(没跑 027 时 core.set_rule_state 的 retire 退回 store.update_memory_fields,
-- 就是一句 UPDATE): 那次静音没动 status, 撤它照样拒(PT409 outside_log), 什么都不改、不记
SELECT pg_temp.keep('e1', pg_temp.st('R', 'P1', '{"muted_until": "2030-01-01T00:00:00Z"}', 'page'));
UPDATE autowriter.memories SET status = 'candidate' WHERE id = pg_temp.id('R');
SELECT pg_temp.expect('PT409', $$SELECT pg_temp.un(pg_temp.got('e1'), 'P1', 'page')$$, _want => 'outside the log',
                      _hint => 'outside_log');
SELECT pg_temp.ok((SELECT status = 'candidate' AND muted_until = '2030-01-01T00:00:00Z'::timestamptz
                     FROM autowriter.memories WHERE id = pg_temp.id('R'))
                  AND (SELECT count(*) = 1 FROM autowriter.rule_edits), 'the refused undo changed nothing, logged nothing');
"""),
    ("outside_log_muted", r"""
-- 页面只改了 status, 之后 muted_until 被不留痕的路子改了(Streamlit 的静音、没跑 027 时 core.set_rule_state 的
-- mute 退回的直写, 都是一句 UPDATE): 那次没动 muted_until, 撤它照样拒(PT409 outside_log), 什么都不改、不记
SELECT pg_temp.keep('e1', pg_temp.st('R', 'P1', '{"status": "candidate"}', 'page'));
UPDATE autowriter.memories SET muted_until = '2031-01-01T00:00:00Z' WHERE id = pg_temp.id('R');
SELECT pg_temp.expect('PT409', $$SELECT pg_temp.un(pg_temp.got('e1'), 'P1', 'page')$$, _want => 'outside the log',
                      _hint => 'outside_log');
SELECT pg_temp.ok((SELECT status = 'candidate' AND muted_until = '2031-01-01T00:00:00Z'::timestamptz
                     FROM autowriter.memories WHERE id = pg_temp.id('R'))
                  AND (SELECT count(*) = 1 FROM autowriter.rule_edits), 'the refused undo changed nothing, logged nothing');
"""),
    ("outside_log_severity", r"""
-- 对话只改了 status, 之后 severity / applicability 在留痕之外被改: 撤那次照样拒(比的是那次改完的四个值);
-- 都改回去、值又和留痕对得上, 就撤得了
SELECT pg_temp.keep('e1', pg_temp.st('R', 'P1', '{"status": "candidate"}', 'chat'));
UPDATE autowriter.memories SET severity = 'hard' WHERE id = pg_temp.id('R');
SELECT pg_temp.expect('PT409', $$SELECT pg_temp.un(pg_temp.got('e1'), 'P1', 'chat')$$, _want => 'outside the log',
                      _hint => 'outside_log');
UPDATE autowriter.memories SET severity = 'soft', applicability = 'synthetic scope' WHERE id = pg_temp.id('R');
SELECT pg_temp.expect('PT409', $$SELECT pg_temp.un(pg_temp.got('e1'), 'P1', 'chat')$$, _want => 'outside the log',
                      _hint => 'outside_log');
SELECT pg_temp.ok((SELECT status = 'candidate' AND severity = 'soft' AND applicability = 'synthetic scope'
                     FROM autowriter.memories WHERE id = pg_temp.id('R'))
                  AND (SELECT count(*) = 1 FROM autowriter.rule_edits), 'refused undos changed nothing, logged nothing');
UPDATE autowriter.memories SET applicability = NULL WHERE id = pg_temp.id('R');
SELECT pg_temp.ok(pg_temp.un(pg_temp.got('e1'), 'P1', 'chat') IS NOT NULL, 'values match the log again: undo goes through');
SELECT pg_temp.ok((SELECT status = 'confirmed' FROM autowriter.memories WHERE id = pg_temp.id('R')), 'status restored');
"""),
    ("outside_log_missing_key", r"""
-- 直接插的 state 行少了一个档位字段(两个函数写的行四个都有): 当对不上, 不拿规则现在的值去补
INSERT INTO autowriter.rule_edits (project_id, memory_id, action, before, after, via, by_name)
SELECT pg_temp.id('P1'), m.id, 'state',
       (to_jsonb(m) - 'embedding' - 'muted_until') || '{"status": "candidate"}', to_jsonb(m) - 'embedding' - 'muted_until',
       'chat', 'tester'
  FROM autowriter.memories m WHERE m.id = pg_temp.id('R');
SELECT pg_temp.expect('PT409', $$SELECT pg_temp.un((SELECT max(id) FROM autowriter.rule_edits), 'P1', 'chat')$$,
                      _want => 'outside the log', _hint => 'outside_log');
SELECT pg_temp.ok((SELECT status = 'confirmed' FROM autowriter.memories WHERE id = pg_temp.id('R'))
                  AND (SELECT count(*) = 1 FROM autowriter.rule_edits), 'the refused undo changed nothing, logged nothing');
"""),
    ("undo_untouched_fields", r"""
-- 那次没动的字段也比之后, 正常的撤销、重做照样过: 先静音(带小数秒), 再只改 status; 改的时候在 +08:00,
-- 撤的时候换了时区, 留痕里那个没动过的 muted_until 照样对得上
SET LOCAL TimeZone = 'Asia/Shanghai';
SELECT pg_temp.keep('e1', pg_temp.st('R', 'P1', '{"muted_until": "2030-01-01T08:00:00.123456+08:00"}', 'page'));
SELECT pg_temp.keep('e2', pg_temp.st('R', 'P1', '{"status": "candidate", "applicability": "synthetic scope"}', 'chat'));
SET LOCAL TimeZone = 'America/Los_Angeles';
SELECT pg_temp.keep('u2', pg_temp.un(pg_temp.got('e2'), 'P1', 'chat'));
SELECT pg_temp.ok((SELECT status = 'confirmed' AND applicability IS NULL
                          AND muted_until = '2030-01-01T00:00:00.123456Z'::timestamptz
                     FROM autowriter.memories WHERE id = pg_temp.id('R')), 'an undo right after the edit goes through');
-- 撤「撤销」(重做), 再撤一次
SET LOCAL TimeZone = 'UTC';
SELECT pg_temp.keep('r2', pg_temp.un(pg_temp.got('u2'), 'P1', 'chat'));
SELECT pg_temp.ok((SELECT status = 'candidate' AND applicability = 'synthetic scope'
                     FROM autowriter.memories WHERE id = pg_temp.id('R')), 'redo puts the edit back');
SELECT pg_temp.ok(pg_temp.un(pg_temp.got('r2'), 'P1', 'chat') IS NOT NULL, 'the redo can be undone too');
-- 页面那一路: 静音刚改完就撤
SELECT pg_temp.keep('e3', pg_temp.st('R', 'P1', '{"muted_until": null}', 'page'));
SELECT pg_temp.ok(pg_temp.un(pg_temp.got('e3'), 'P1', 'page') IS NOT NULL, 'page undoes an unmute right away');
SELECT pg_temp.ok((SELECT status = 'confirmed' AND muted_until = '2030-01-01T00:00:00.123456Z'::timestamptz
                     FROM autowriter.memories WHERE id = pg_temp.id('R')), 'the mute is back');
SELECT pg_temp.ok((SELECT count(*) = 7 FROM autowriter.rule_edits), 'e1 e2 u2 r2, the undo of r2, e3, the undo of e3');
"""),
    ("moved", r"""
-- 规则换了范围 / 项目之后, 撤它以前的改动: PT409; 那个项目照样删得掉, 全局规则的留痕还在
SELECT pg_temp.keep('e1', pg_temp.st('R', 'P1', '{"status": "candidate"}', 'chat'));
SELECT pg_temp.keep('g1', pg_temp.st('G', NULL, '{"status": "candidate"}', 'chat'));
RESET ROLE;
UPDATE autowriter.memories SET scope = 'global', project_id = NULL WHERE id = pg_temp.id('R');
SET LOCAL ROLE service_role;
SELECT pg_temp.expect('PT409', $$SELECT pg_temp.un(pg_temp.got('e1'), 'P1', 'chat')$$, _want => 'moved', _hint => 'moved');
RESET ROLE;
UPDATE autowriter.memories SET scope = 'project', project_id = pg_temp.id('P2') WHERE id = pg_temp.id('R');
SET LOCAL ROLE service_role;
SELECT pg_temp.expect('PT409', $$SELECT pg_temp.un(pg_temp.got('e1'), 'P1', 'chat')$$, _want => 'moved', _hint => 'moved');
SELECT pg_temp.expect('PT404', $$SELECT pg_temp.un(pg_temp.got('e1'), 'P2', 'chat')$$);
-- 全局规则在留痕之外换了主人: 原主人撤不了自己以前那次(按规则现在的主人核, 不按快照)
RESET ROLE;
UPDATE autowriter.memories SET user_id = pg_temp.id('U2') WHERE id = pg_temp.id('G');
SET LOCAL ROLE service_role;
SELECT pg_temp.expect('42501', $$SELECT pg_temp.un(pg_temp.got('g1'), NULL, 'chat')$$, 'permission denied',
                      _want => 'another identity');
DELETE FROM autowriter.projects WHERE id = pg_temp.id('P1');
SELECT pg_temp.ok((SELECT count(*) = 0 FROM autowriter.rule_edits WHERE memory_id = pg_temp.id('R')),
                  'the project deletes, its log rows go with it');
SELECT pg_temp.ok((SELECT count(*) = 1 FROM autowriter.rule_edits WHERE id = pg_temp.got('g1')),
                  'the global row stays');
"""),
    ("impersonate", r"""
-- 建一张冒名的临时表 pg_class 把属主说成自己, 再用「先挪走项目再删」那一招: 触发器查的是 pg_catalog.pg_class, 照样 55000。
-- 单独一例、在这个会话头一次触发删除之前建表: PL/pgSQL 的计划按会话缓存, 先触发过一次, 名字就已经解析好了
SELECT pg_temp.keep('e1', pg_temp.st('R', 'P1', '{"status": "candidate"}', 'chat'));
CREATE TEMP TABLE pg_class (oid OID, relowner OID);
INSERT INTO pg_temp.pg_class
SELECT 'autowriter.rule_edits'::regclass, r.oid FROM pg_catalog.pg_roles r WHERE r.rolname = current_user;
SELECT pg_temp.expect('55000', $$@PARK_AND_DELETE@$$, _want => 'append-only');
DROP TABLE pg_temp.pg_class;
SELECT pg_temp.ok((SELECT count(*) = 1 FROM autowriter.rule_edits WHERE id = pg_temp.got('e1')), 'the log row stays');
"""),
    ("append_only", r"""
SELECT pg_temp.keep('e1', pg_temp.st('R', 'P1', '{"muted_until": "2030-01-01T00:00:00Z"}', 'page'));
SELECT pg_temp.keep('u1', pg_temp.un(pg_temp.got('e1'), 'P1', 'page'));
SELECT pg_temp.keep('g1', pg_temp.st('G', NULL, '{"status": "candidate"}', 'chat'));
-- service_role: 改、删 55000(触发器); 清空 42501(本来就没有 TRUNCATE 权限)
SELECT pg_temp.expect('55000', $$UPDATE autowriter.rule_edits SET by_name = 'someone else' WHERE id = pg_temp.got('e1')$$);
SELECT pg_temp.expect('55000', $$DELETE FROM autowriter.rule_edits WHERE id = pg_temp.got('u1')$$);
SELECT pg_temp.expect('55000', $$DELETE FROM autowriter.rule_edits WHERE id = pg_temp.got('g1')$$);
SELECT pg_temp.expect('42501', $$TRUNCATE autowriter.rule_edits$$);
-- 一条语句里先把项目和规则挪到别的 id、再删留痕(触发器那一刻项目「不在」), 下一条再挪回来: 不是级联, 照样 55000
SELECT pg_temp.expect('55000', $$@PARK_AND_DELETE@$$, _want => 'append-only');
SELECT pg_temp.ok((SELECT count(*) = 3 FROM autowriter.rule_edits)
                  AND (SELECT count(*) = 1 FROM autowriter.projects WHERE id = pg_temp.id('P1')),
                  'the refused park-and-delete left the log and the project as they were');
-- 应用直接 INSERT 时 CHECK 钉着行的形状
SELECT pg_temp.expect('23514', $$INSERT INTO autowriter.rule_edits (memory_id, action, after, via, by_name)
    VALUES (pg_temp.id('R'), 'create', '{"embedding": "[0.1]"}', 'chat', 't')$$);
SELECT pg_temp.expect('23514', $$INSERT INTO autowriter.rule_edits (project_id, memory_id, target, action, before, after, via, by_name)
    VALUES (pg_temp.id('P1'), pg_temp.id('R'), 'requirement', 'text', '{}', '{}', 'chat', 't')$$);
SELECT pg_temp.expect('23514', $$INSERT INTO autowriter.rule_edits (memory_id, action, after, via, by_name, undoes)
    VALUES (pg_temp.id('R'), 'create', '{}', 'chat', 't', pg_temp.got('e1'))$$);
SELECT pg_temp.expect('23514', $$INSERT INTO autowriter.rule_edits (memory_id, action, after, via, by_name)
    VALUES (pg_temp.id('R'), 'create', '{}', 'chat', ' padded ')$$);
SELECT pg_temp.expect('23514', $$INSERT INTO autowriter.rule_edits (memory_id, action, after, via, by_name)
    VALUES (pg_temp.id('R'), 'create', '{}', 'page', 't')$$);
SELECT pg_temp.expect('23514', $$INSERT INTO autowriter.rule_edits (memory_id, action, via, by_name)
    VALUES (pg_temp.id('R'), 'create', 'chat', 't')$$);
-- 属主(表级授权挡不住它)也挡
RESET ROLE;
SELECT pg_temp.expect('55000', $$UPDATE autowriter.rule_edits SET by_name = 'x' WHERE id = pg_temp.got('e1')$$);
SELECT pg_temp.expect('55000', $$DELETE FROM autowriter.rule_edits WHERE id = pg_temp.got('u1')$$);
SELECT pg_temp.expect('55000', $$TRUNCATE autowriter.rule_edits$$);
-- 触发器开成 ALWAYS: session_replication_role = replica(恢复和修数常用)关不掉它们
SET LOCAL session_replication_role = replica;
SELECT pg_temp.expect('55000', $$UPDATE autowriter.rule_edits SET by_name = 'x' WHERE id = pg_temp.got('e1')$$);
SELECT pg_temp.expect('55000', $$DELETE FROM autowriter.rule_edits WHERE id = pg_temp.got('u1')$$);
SELECT pg_temp.expect('55000', $$TRUNCATE autowriter.rule_edits$$);
SET LOCAL session_replication_role = origin;
-- 一个不绕 RLS、看不见这个项目、却有 DELETE 和放行 policy 的角色: 照样 55000(不是属主, 也就不是级联)
CREATE ROLE aw025_rule_edits_probe NOLOGIN;
GRANT USAGE ON SCHEMA autowriter TO aw025_rule_edits_probe;
GRANT SELECT, DELETE ON autowriter.rule_edits TO aw025_rule_edits_probe;
GRANT SELECT ON autowriter.projects TO aw025_rule_edits_probe;
CREATE POLICY aw025_probe ON autowriter.rule_edits FOR ALL TO aw025_rule_edits_probe USING (true);
SET LOCAL ROLE aw025_rule_edits_probe;
SELECT pg_temp.ok((SELECT count(*) = 0 FROM autowriter.projects), 'the probe role cannot see the project');
SELECT pg_temp.ok((SELECT count(*) = 3 FROM autowriter.rule_edits), 'the probe role sees the log rows');
-- 删 u1 而不是 e1: 没有别的行指着 u1, 触发器一旦按调用者看(看不见项目就放行), 这里会直接删成功, 不会被外键挡成别的错
SELECT pg_temp.expect('55000', $$DELETE FROM autowriter.rule_edits WHERE id = pg_temp.got('u1')$$, _want => 'append-only');
RESET ROLE;
SET LOCAL ROLE service_role;
-- 删项目: 它的几行(含自引用的撤销)跟着走, 全局的那行留着
DELETE FROM autowriter.projects WHERE id = pg_temp.id('P1');
SELECT pg_temp.ok((SELECT count(*) = 1 AND min(id) = pg_temp.got('g1') FROM autowriter.rule_edits),
                  'project rows cascade away, the global row stays');
"""),
]


# service_role 混删留痕的那一招: 同一条语句里把项目和规则挪到别的 id、删项目的留痕; 触发器那一刻项目「不在」
_PARK_AND_DELETE = """
WITH u AS (UPDATE autowriter.projects SET id = pg_temp.id('PK') WHERE id = pg_temp.id('P1') RETURNING id),
     m AS (UPDATE autowriter.memories SET project_id = pg_temp.id('PK') WHERE project_id = pg_temp.id('P1') RETURNING id)
DELETE FROM autowriter.rule_edits
 WHERE project_id = pg_temp.id('P1') AND (SELECT count(*) FROM u) = 1 AND (SELECT count(*) FROM m) >= 0"""


def _run_rule_edits_case(db, label: str, name: str, steps: str, *, bypass: bool = True) -> int:
    marker = f"rule-edits-ok:{name}"
    script = "\n".join([
        r"\set VERBOSITY verbose",
        "BEGIN;",
        # 生产库的 service_role 有 BYPASSRLS(memories 的 policy 按 auth.uid() 筛, 没有它一行都看不见);
        # 只在这个事务里打开, ROLLBACK 时跟着撤掉, 不影响 011 / 016 / 017 那几条
        "ALTER ROLE service_role BYPASSRLS;" if bypass else "",
        "GRANT USAGE ON SCHEMA autowriter TO service_role;",
        _rule_edits_helpers(),
        _RULE_EDITS_FIXTURE,
        "SET LOCAL ROLE service_role;",
        steps.replace("@KEY@", RE_KEY).replace("@PARK_AND_DELETE@", _PARK_AND_DELETE),
        f"SELECT '{marker}';",
        "ROLLBACK;",
    ])
    r = subprocess.run(_psql(db), input=script, capture_output=True, text=True)
    if r.returncode or marker not in r.stdout:
        print(f"  [FAIL] 025 · {label} · {name}: rc={r.returncode}\n{r.stderr[-2000:]}")
        return 1
    return 0


def _check_rule_edits(db, label: str, *, lock_case: bool = False) -> int:
    """025: rule_edits 和两个函数的行为、授权、目录形状。在三种库上各跑一遍(完整链条 / 只跑基线 / 只跑 025)。

    每一例的预期报错都在 SQL 里比对 SQLSTATE(见 _rule_edits_helpers), 拒绝之后接着验「什么都没变」。
    """
    bad = 0
    for name, steps in _RULE_EDITS_CASES:
        bad += _run_rule_edits_case(db, label, name, steps)
    # 没有 BYPASSRLS 的 service_role 看不见规则(memories 的 policy): 回 PT404。记下这一层依赖
    bad += _run_rule_edits_case(db, label, "rls", """
SELECT pg_temp.expect('PT404', $$SELECT pg_temp.st('R', 'P1', '{"status": "candidate"}', 'chat')$$);
""", bypass=False)

    def want(q: str, expected: str, why: str) -> None:
        nonlocal bad
        got = sql(q, db=db)
        if got != expected:
            print(f"  [FAIL] 025 · {label} · {why}: 期望 {expected!r}, 得到 {got!r}")
            bad += 1

    for fn, args in RULE_EDITS_FUNCS.items():
        want("SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
             f"WHERE n.nspname = 'autowriter' AND p.proname = '{fn}';", "1", f"{fn} 正好一个")
        sig = f"'autowriter.{fn}({args})'"
        for role, exp in (("service_role", "t"), ("anon", "f"), ("authenticated", "f")):
            want(f"SELECT has_function_privilege('{role}', {sig}, 'EXECUTE');", exp, f"{role} 对 {fn} 的 EXECUTE")
        want(f"SELECT count(*) FROM aclexplode((SELECT proacl FROM pg_proc WHERE oid = {sig}::regprocedure)) "
             "WHERE grantee = 0;", "0", f"{fn} 没有给 PUBLIC 的 EXECUTE")
        # 触发器函数也是 INVOKER: 它要看当前身份是不是表的属主(级联), DEFINER 下永远是
        want(f"SELECT array_to_string(proconfig, ',') || ' ' || prosecdef FROM pg_proc "
             f"WHERE oid = {sig}::regprocedure;",
             "search_path=pg_catalog false", f"{fn} 的 search_path 只有 pg_catalog、SECURITY INVOKER")
    want("SELECT string_agg(tgname || ':' || tgenabled::text, ',' ORDER BY tgname) FROM pg_trigger "
         "WHERE tgrelid = 'autowriter.rule_edits'::regclass AND NOT tgisinternal;",
         "rule_edits_append_only:A,rule_edits_no_truncate:A", "正好两个触发器, 都开成 ALWAYS")
    want("SELECT string_agg(indexrelid::regclass::text, ',' ORDER BY indexrelid::regclass::text) FROM pg_index "
         "WHERE indrelid = 'autowriter.rule_edits'::regclass;",
         "autowriter.rule_edits_memory_idx,autowriter.rule_edits_pkey,autowriter.rule_edits_project_idx,"
         "autowriter.rule_edits_undone_once", "主键 + 三条索引")
    want("SELECT relrowsecurity::text || ' ' || (SELECT count(*) FROM pg_policy WHERE polrelid = c.oid) "
         "FROM pg_class c WHERE c.oid = 'autowriter.rule_edits'::regclass;", "true 0", "开 RLS、不建 policy")
    for role, exp in (("service_role", "true,true,true,true,false"), ("anon", "false,false,false,false,false"),
                      ("authenticated", "false,false,false,false,false")):
        want("SELECT " + " || ',' || ".join(
                 f"has_table_privilege('{role}', 'autowriter.rule_edits', '{p}')::text"
                 for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")) + ";",
             exp, f"{role} 对 rule_edits 的 SELECT/INSERT/UPDATE/DELETE/TRUNCATE")
    want("SELECT rolbypassrls::text FROM pg_roles WHERE rolname = 'service_role';", "false",
         "service_role 的 BYPASSRLS 跟着每一例的事务回滚了")
    if lock_case:
        bad += _check_rule_edits_lock_wait(db, label)
    want("SELECT count(*) FROM autowriter.rule_edits;", "0", "每一例都回滚了, 表里一行不留")
    if not bad:
        print(f"  ✓ 025 · {label}: 改档位记一行(整行快照不带向量)、白名单和取值拒成 22023、"
              "别的项目 / 全局规则上页面 42501、撤销只撤这个项目的(别的当没有)、之后又改过 / 值对不上 / 撤过 / "
              "挪过都 PT409(HINT 各一个词); 改删清空都挡(属主、看不见项目的角色、先挪走项目再删、replica 模式也挡), "
              "只随项目级联删; 只授 service_role"
              + ("; 并发撤销排在行锁后面再拒, 两次并发改动排队、后一次的改前就是前一次的改后" if lock_case else ""))
    return bad


def _check_rule_edits_lock_wait(db, label: str) -> int:
    """两个会话抢同一条规则, A 的事务开着(改完、记完, 睡 2 秒再提交)时 B 进来:

    1. B 撤 A 之前的一次改动: 排在规则的行锁后面; A 提交后它看到「之后又改过」, PT409 changed_again。
    2. B 也改同一条规则(A 停用、B 改 severity): 排在行锁后面, 读到 A 提交后的样子, 两次都生效,
       B 那一行的改前就是 A 那一行的改后。没有行锁时 B 读到旧行, 把 A 的停用悄悄改回去, 留痕的改前也是旧的;
       而 B 的 UPDATE 本来就会等 A 的锁, 光看「等过锁」分不出来, 要看结果。

    要提交过的夹具(两个会话都得看得见), 所以用一个一次性的项目和角色, 结束时删项目(级联带走留痕)、删角色。
    这个角色是 service_role 的成员、带 BYPASSRLS: 不去改 service_role 本身, 免得半路退出时留在实例上。
    """
    import os
    import time
    bad = 0
    role, uid = "aw025_rule_edits_tester", RE_IDS["U"]
    pid = "00000000-0000-0000-0000-0000000025a9"
    mid, mid2 = "00000000-0000-0000-0000-0000000025c9", "00000000-0000-0000-0000-0000000025ca"
    call = ("SELECT edit_id FROM autowriter.deskcore_rule_set_state('%s', "
            f"'{pid}', '{uid}', " "'{\"%s\": \"%s\"}', 'chat', '%s');")

    def session(app: str, script: str) -> subprocess.Popen:
        p = subprocess.Popen(_psql(db), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, env={**os.environ, "PGAPPNAME": app})
        p.stdin.write(script)
        p.stdin.close()
        return p

    def seen(app: str, cond: str) -> bool:
        return sql(f"SELECT count(*) FROM pg_stat_activity WHERE application_name = '{app}' AND {cond};",
                   db=db) == "1"

    def race(a_sql: str, b_sql: str):
        """A 开事务做 a_sql、睡 2 秒再提交; A 睡着时 B 做 b_sql。回 (A rc, B rc, B stderr, B 等过锁没有, B 用时)。"""
        a = session("aw025_lock_a", f"SET ROLE {role};\nBEGIN;\n{a_sql}\nSELECT pg_sleep(2);\nCOMMIT;\n")
        deadline = time.time() + 20
        while not seen("aw025_lock_a", "wait_event = 'PgSleep'") and time.time() < deadline:
            time.sleep(0.05)
        started = time.time()
        b = session("aw025_lock_b", f"\\set VERBOSITY verbose\nSET ROLE {role};\n{b_sql}\n")
        waited = False
        while b.poll() is None and time.time() < deadline:
            waited = waited or seen("aw025_lock_b", "wait_event_type = 'Lock'")
            time.sleep(0.05)
        b.wait(timeout=30)
        a.wait(timeout=30)
        b_err = b.stderr.read()     # 输出只有几行, 管道塞不满, 等完再读即可
        return a.returncode, b.returncode, b_err, waited, time.time() - started

    try:
        sql(f"DO $r$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN "
            f"CREATE ROLE {role} NOLOGIN BYPASSRLS IN ROLE service_role; END IF; END $r$;", db=db)
        sql(f"GRANT USAGE ON SCHEMA autowriter TO {role};", db=db)
        sql(f"INSERT INTO autowriter.projects (id, owner_id, name) VALUES ('{pid}', '{uid}', 'rule-edits-lock'); "
            "INSERT INTO autowriter.memories (id, scope, project_id, content, user_id, status, severity) "
            f"VALUES ('{mid}', 'project', '{pid}', 'synthetic lock rule', '{uid}', 'confirmed', 'soft'), "
            f"('{mid2}', 'project', '{pid}', 'synthetic lock rule two', '{uid}', 'confirmed', 'soft');", db=db)
        e0 = sql(f"SET ROLE {role}; " + call % (mid, "muted_until", "2030-01-01T00:00:00Z", "lock setup"),
                 db=db).splitlines()[-1]

        # 1. 改动开着时撤销
        a_rc, b_rc, b_err, waited, elapsed = race(
            call % (mid, "status", "candidate", "lock a"),
            f"SELECT * FROM autowriter.deskcore_rule_undo({e0}, '{pid}', '{uid}', 'chat', 'lock b');")
        state = sql(f"SELECT status || ' ' || (muted_until IS NOT NULL) || ' ' || "
                    f"(SELECT count(*) FROM autowriter.rule_edits WHERE memory_id = '{mid}') "
                    f"FROM autowriter.memories WHERE id = '{mid}';", db=db)
        if (a_rc != 0 or b_rc == 0 or "PT409" not in b_err or "changed_again" not in b_err or not waited
                or elapsed < 0.5 or state != "candidate true 2"):
            print(f"  [FAIL] 025 · {label} · 并发撤销: A rc={a_rc}; B rc={b_rc} 等过锁={waited} "
                  f"用时 {elapsed:.1f}s; 规则 {state!r}; B stderr={b_err[-300:]!r}")
            bad += 1

        # 2. 两次改动同时来
        a_rc, b_rc, b_err, waited, elapsed = race(call % (mid2, "status", "candidate", "lock a"),
                                                  call % (mid2, "severity", "hard", "lock b"))
        log = f"FROM autowriter.rule_edits WHERE memory_id = '{mid2}'"
        state = sql(f"SELECT status || ' ' || severity || ' ' || (SELECT count(*) {log}) || ' ' || "
                    f"((SELECT before {log} ORDER BY id DESC LIMIT 1) = (SELECT after {log} ORDER BY id LIMIT 1)) "
                    f"|| ' ' || (SELECT before ->> 'status' {log} ORDER BY id DESC LIMIT 1) "
                    f"FROM autowriter.memories WHERE id = '{mid2}';", db=db)
        if a_rc != 0 or b_rc != 0 or not waited or elapsed < 0.5 or state != "candidate hard 2 true candidate":
            print(f"  [FAIL] 025 · {label} · 并发改动: A rc={a_rc}; B rc={b_rc} 等过锁={waited} "
                  f"用时 {elapsed:.1f}s; 规则 / 留痕 {state!r}(应为 'candidate hard 2 true candidate'); "
                  f"B stderr={b_err[-300:]!r}")
            bad += 1
    finally:
        sql(f"DELETE FROM autowriter.projects WHERE id = '{pid}';", db=db)
        sql(f"DROP OWNED BY {role}; DROP ROLE IF EXISTS {role};", db=db)
    return bad


def _same_rule_edits_catalog(db, label: str) -> int:
    """这个库上 RULE_EDITS_FINGERPRINT_SQL 的输出和完整链条的库逐行相同。"""
    main, this = sql(RULE_EDITS_FINGERPRINT_SQL), sql(RULE_EDITS_FINGERPRINT_SQL, db=db)
    if main == this:
        print(f"  ✓ 025 · {label}: 列、约束、索引、触发器、属主、授权、函数体 md5 和完整链条逐行相同")
        return 0
    diff = sorted(set(main.splitlines()) ^ set(this.splitlines()))
    print(f"  [FAIL] 025 · {label} 的目录形状和完整链条不一样:\n    " + "\n    ".join(diff[:20]))
    return 1


def _check_rule_edits_prod_shape() -> int:
    """025→027 在生产库上走的那条路: 库里还没有 rule_edits, 先跑 025(两遍)再跑 027(两遍)。

    完整链条验不到它: 链条先跑 000, 表已经建好了, 025 的 CREATE TABLE IF NOT EXISTS 连 CHECK 都不解析就跳过,
    索引同名也跳过 —— 025 里那份建表语句写错了, 链条照样绿。这里另起一个库跑完整套, 把 025/027 的东西拿掉,
    再按生产顺序跑 025 + 027: 行为照样验一遍, 目录形状要和完整链条逐行相同。
    """
    db = "parity_025_prod_shape"
    sql(f"DROP DATABASE IF EXISTS {db};", db="postgres")
    sql(f"CREATE DATABASE {db};", db="postgres")
    run_sql_text(SHIMS, "Supabase shim(025 生产形状库)", db=db)
    for f in sorted((REPO / "migrations").glob("*.sql")):
        run_sql_text(_shim(f.read_text(encoding="utf-8")), f"{f.name}(025 生产形状库)", db=db)
    run_sql_text("""
        DROP TABLE autowriter.rule_edits;
        DROP FUNCTION autowriter.deskcore_rule_edits_append_only();
        DROP FUNCTION autowriter.deskcore_rule_set_state(UUID, UUID, UUID, JSONB, TEXT, TEXT, JSONB, TEXT, UUID, BOOLEAN);
        DROP FUNCTION autowriter.deskcore_rule_undo(BIGINT, UUID, UUID, TEXT, TEXT, TEXT, UUID, BOOLEAN);
    """, "拿掉 025/027 建的东西(回到生产库跑 025 之前的样子)", db=db)
    m025 = _shim((REPO / "migrations" / "025_rule_edits.sql").read_text(encoding="utf-8"))
    m027 = _shim((REPO / "migrations" / "027_writer_layers.sql").read_text(encoding="utf-8"))
    run_sql_text(m025, "025(生产形状库, 第一遍)", db=db)
    run_sql_text(m025, "025(生产形状库, 第二遍)", db=db)
    run_sql_text(m027, "027(生产形状库, 第一遍)", db=db)
    run_sql_text(m027, "027(生产形状库, 第二遍)", db=db)
    bad = _check_rule_edits(db, "025+027 升级路径(生产形状)")
    bad += _same_rule_edits_catalog(db, "025+027 升级路径(生产形状)")
    sql(f"DROP DATABASE {db};", db="postgres")
    return bad


def _check_writer_layers() -> int:
    """027: 多写手团队层 / 个人层隔离(memories.layer + 6 参 save_style_cas + 10/8 参 rule_edits RPC)。"""
    marker = "writer-layers-ok"
    script = r"""
\set VERBOSITY verbose
BEGIN;
ALTER ROLE service_role BYPASSRLS;
GRANT USAGE ON SCHEMA autowriter TO service_role;
""" + _rule_edits_helpers() + r"""
DO $t027$
DECLARE
    t_id    UUID := '00000000-0000-0000-0000-000000002700';
    t_other UUID := '00000000-0000-0000-0000-000000002799';
    w1      UUID := '00000000-0000-0000-0000-000000002701';
    w2      UUID := '00000000-0000-0000-0000-000000002702';
    w_adm   UUID := '00000000-0000-0000-0000-000000002703';
    pid     UUID := '00000000-0000-0000-0000-0000000027a1';
    r_team  UUID := '00000000-0000-0000-0000-0000000027c1';
    r_gteam UUID := '00000000-0000-0000-0000-0000000027c2';
    r_p1    UUID := '00000000-0000-0000-0000-0000000027c3';
    r_p2    UUID := '00000000-0000-0000-0000-0000000027c4';
    r_gp1   UUID := '00000000-0000-0000-0000-0000000027c5';
    e_w1    UUID := '00000000-0000-0000-0000-0000000027e1';
    e_w2    UUID := '00000000-0000-0000-0000-0000000027e2';
    rev1    TIMESTAMPTZ;
    rev2    TIMESTAMPTZ;
    abs1    INT;
    ed_id   BIGINT;
    ed_adm  BIGINT;
    ed_leg  BIGINT;
    got_st  TEXT;
BEGIN
    INSERT INTO autowriter.projects (id, owner_id, name) VALUES (pid, t_id, 'w76-team-project');
    -- 默认 layer = 'team'
    INSERT INTO autowriter.memories (id, scope, project_id, content, user_id, status, severity, memory_type)
    VALUES (r_team, 'project', pid, 'team project rule', t_id, 'confirmed', 'hard', 'rule'),
           (r_gteam, 'global', NULL, 'team global rule', t_id, 'confirmed', 'soft', 'rule');
    PERFORM pg_temp.ok((SELECT layer = 'team' FROM autowriter.memories WHERE id = r_team), 'default layer is team');
    -- 非法 layer 拒
    BEGIN
        INSERT INTO autowriter.memories (scope, project_id, content, user_id, layer)
        VALUES ('project', pid, 'bad', w1, 'bogus');
        RAISE EXCEPTION 'expected check violation on layer';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    -- 个人层规则
    INSERT INTO autowriter.memories (id, scope, project_id, content, user_id, status, severity, memory_type, layer)
    VALUES (r_p1, 'project', pid, 'w1 personal rule', w1, 'confirmed', 'soft', 'rule', 'personal'),
           (r_p2, 'project', pid, 'w2 personal rule', w2, 'confirmed', 'soft', 'rule', 'personal'),
           (r_gp1, 'global', NULL, 'w1 global personal rule', w1, 'confirmed', 'soft', 'rule', 'personal');

    -- style_edits 分别归 w1 / w2
    INSERT INTO autowriter.style_edits (id, project_id, user_id, ai_body, my_body)
    VALUES (e_w1, pid, w1, 'ai1', 'my1'), (e_w2, pid, w2, 'ai2', 'my2');

    SET LOCAL ROLE service_role;

    -- 1. deskcore_save_style_cas: w1 和 w2 在同一个团队项目下独立保存个人笔记、互不干扰
    SELECT revision, edits_absorbed INTO rev1, abs1
      FROM autowriter.deskcore_save_style_cas(pid, w1, 'w1 style v1', NULL, ARRAY[e_w1], t_id);
    PERFORM pg_temp.ok(rev1 IS NOT NULL AND abs1 = 1, 'w1 saves personal calibration notes on team project');

    SELECT revision, edits_absorbed INTO rev2, abs1
      FROM autowriter.deskcore_save_style_cas(pid, w2, 'w2 style v1', NULL, ARRAY[e_w2], t_id);
    PERFORM pg_temp.ok(rev2 IS NOT NULL AND abs1 = 1, 'w2 saves independent personal calibration notes');

    -- w1 不能用错误 team_id 写
    BEGIN
        PERFORM * FROM autowriter.deskcore_save_style_cas(pid, w1, 'wrong team', rev1, ARRAY[]::uuid[], t_other);
        RAISE EXCEPTION 'expected 42501 for wrong team';
    EXCEPTION WHEN SQLSTATE '42501' THEN NULL;
    END;

    -- 2. 普通写手 w1 不能改团队项目规则 / 团队全局规则 / w2 的个人规则
    BEGIN
        PERFORM * FROM autowriter.deskcore_rule_set_state(r_team, pid, w1, '{"status":"candidate"}'::jsonb,
            'chat', 'writer1', NULL, NULL, t_id, false);
        RAISE EXCEPTION 'ordinary writer edited team rule';
    EXCEPTION WHEN SQLSTATE '42501' THEN NULL;
    END;
    BEGIN
        PERFORM * FROM autowriter.deskcore_rule_set_state(r_gteam, pid, w1, '{"status":"candidate"}'::jsonb,
            'chat', 'writer1', NULL, NULL, t_id, false);
        RAISE EXCEPTION 'ordinary writer edited team global rule';
    EXCEPTION WHEN SQLSTATE '42501' THEN NULL;
    END;
    BEGIN
        PERFORM * FROM autowriter.deskcore_rule_set_state(r_p2, pid, w1, '{"status":"candidate"}'::jsonb,
            'chat', 'writer1', NULL, NULL, t_id, false);
        RAISE EXCEPTION 'w1 edited w2 personal rule';
    EXCEPTION WHEN SQLSTATE '42501' THEN NULL;
    END;

    -- 普通写手 w1 可以改 & 撤自己的个人项目规则和个人全局规则(对话)
    SELECT edit_id INTO ed_id FROM autowriter.deskcore_rule_set_state(
        r_p1, pid, w1, '{"status":"candidate"}'::jsonb, 'page', 'writer1', NULL, 'a1b2c3d4e5f60718', t_id, false);
    PERFORM pg_temp.ok(ed_id IS NOT NULL, 'w1 edits own personal project rule on page');

    -- w2(甚至管理员 w_adm) 都不能撤销 w1 的个人规则改动(PT404)
    BEGIN
        PERFORM * FROM autowriter.deskcore_rule_undo(ed_id, pid, w2, 'page', 'writer2', 'a1b2c3d4e5f60718', t_id, false);
        RAISE EXCEPTION 'w2 undid w1 personal edit';
    EXCEPTION WHEN SQLSTATE 'PT404' THEN NULL;
    END;
    BEGIN
        PERFORM * FROM autowriter.deskcore_rule_undo(ed_id, pid, w_adm, 'page', 'admin', 'a1b2c3d4e5f60718', t_id, true);
        RAISE EXCEPTION 'admin undid w1 personal edit';
    EXCEPTION WHEN SQLSTATE 'PT404' THEN NULL;
    END;

    -- w1 自己撤销成功
    PERFORM * FROM autowriter.deskcore_rule_undo(ed_id, pid, w1, 'page', 'writer1', 'a1b2c3d4e5f60718', t_id, false);
    PERFORM pg_temp.ok((SELECT status = 'confirmed' FROM autowriter.memories WHERE id = r_p1), 'w1 undid own personal rule');

    -- w1 改自己的个人全局规则(对话可、页面不可)
    SELECT edit_id INTO ed_id FROM autowriter.deskcore_rule_set_state(
        r_gp1, pid, w1, '{"status":"candidate"}'::jsonb, 'chat', 'writer1', NULL, NULL, t_id, false);
    PERFORM pg_temp.ok(ed_id IS NOT NULL, 'w1 edits own personal global rule in chat');
    PERFORM * FROM autowriter.deskcore_rule_undo(ed_id, pid, w1, 'chat', 'writer1', NULL, t_id, false);
    PERFORM pg_temp.ok((SELECT status = 'confirmed' FROM autowriter.memories WHERE id = r_gp1), 'w1 undid own personal global rule');

    -- 3. 团队规则管理员 w_adm 可以改 & 撤团队项目规则(页面+对话)和团队全局规则(仅对话), 但依然不能碰 w2 的个人规则
    BEGIN
        PERFORM * FROM autowriter.deskcore_rule_set_state(r_p2, pid, w_adm, '{"status":"candidate"}'::jsonb,
            'chat', 'admin', NULL, NULL, t_id, true);
        RAISE EXCEPTION 'admin edited w2 personal rule';
    EXCEPTION WHEN SQLSTATE '42501' THEN NULL;
    END;

    SELECT edit_id INTO ed_adm FROM autowriter.deskcore_rule_set_state(
        r_team, pid, w_adm, '{"status":"candidate"}'::jsonb, 'page', 'admin', NULL, 'a1b2c3d4e5f60718', t_id, true);
    PERFORM pg_temp.ok(ed_adm IS NOT NULL, 'team_rule_admin edits team project rule');

    -- 普通写手 w1 不能撤管理员的团队规则改动(42501)
    BEGIN
        PERFORM * FROM autowriter.deskcore_rule_undo(ed_adm, pid, w1, 'page', 'writer1', 'a1b2c3d4e5f60718', t_id, false);
        RAISE EXCEPTION 'ordinary writer undid team rule edit';
    EXCEPTION WHEN SQLSTATE '42501' THEN NULL;
    END;

    -- 管理员撤销团队项目规则改动成功
    PERFORM * FROM autowriter.deskcore_rule_undo(ed_adm, pid, w_adm, 'page', 'admin', 'a1b2c3d4e5f60718', t_id, true);
    PERFORM pg_temp.ok((SELECT status = 'confirmed' FROM autowriter.memories WHERE id = r_team), 'admin undid team rule');

    -- 管理员改 & 撤团队全局规则(仅对话)
    SELECT edit_id INTO ed_adm FROM autowriter.deskcore_rule_set_state(
        r_gteam, pid, w_adm, '{"status":"candidate"}'::jsonb, 'chat', 'admin', NULL, NULL, t_id, true);
    PERFORM pg_temp.ok(ed_adm IS NOT NULL, 'admin edits team global rule in chat');
    PERFORM * FROM autowriter.deskcore_rule_undo(ed_adm, pid, w_adm, 'chat', 'admin', NULL, t_id, true);
    PERFORM pg_temp.ok((SELECT status = 'confirmed' FROM autowriter.memories WHERE id = r_gteam), 'admin undid team global rule');

    -- 4. 规则改了 layer 后撤销旧改动应拒 PT409 (moved)
    SELECT edit_id INTO ed_id FROM autowriter.deskcore_rule_set_state(
        r_p1, pid, w1, '{"status":"candidate"}'::jsonb, 'chat', 'writer1', NULL, NULL, t_id, false);
    RESET ROLE;
    UPDATE autowriter.memories SET layer = 'team', user_id = t_id WHERE id = r_p1;
    SET LOCAL ROLE service_role;
    BEGIN
        PERFORM * FROM autowriter.deskcore_rule_undo(ed_id, pid, w1, 'chat', 'writer1', NULL, t_id, false);
        RAISE EXCEPTION 'expected PT409 moved when layer changed';
    EXCEPTION WHEN SQLSTATE 'PT409' THEN NULL;
    END;

    -- 5. 兼容 025 遗留留痕(after JSON 里没有 layer 键): 对 team 规则仍可正常撤销
    RESET ROLE;
    UPDATE autowriter.memories SET status = 'candidate' WHERE id = r_team;
    INSERT INTO autowriter.rule_edits (project_id, memory_id, target, action, before, after, via, by_name)
    SELECT pid, m.id, 'rule', 'state',
           (to_jsonb(m) - 'embedding' - 'layer') || '{"status": "confirmed"}'::jsonb,
           (to_jsonb(m) - 'embedding' - 'layer'),
           'chat', 'legacy'
      FROM autowriter.memories m WHERE m.id = r_team
    RETURNING id INTO ed_leg;
    SET LOCAL ROLE service_role;
    PERFORM * FROM autowriter.deskcore_rule_undo(ed_leg, pid, w_adm, 'chat', 'admin', NULL, t_id, true);
    SELECT status INTO got_st FROM autowriter.memories WHERE id = r_team;
    PERFORM pg_temp.ok(got_st = 'confirmed', 'pre-027 rule_edits row without layer key still undoes cleanly');
END $t027$;
SELECT '""" + marker + r"""';
ROLLBACK;
"""
    r = subprocess.run(_psql(), input=script, capture_output=True, text=True)
    if r.returncode or marker not in r.stdout:
        print(f"  [FAIL] 027 · writer layers: rc={r.returncode}\n{r.stderr[-2000:]}")
        return 1
    print("  ✓ 027: memories.layer 默认 team + CHECK; 6 参 save_style_cas 多写手按 team_id 核项目、按 user_id 独立存笔记; "
          "10/8 参 rule_set_state/undo 个人层仅本人可改、团队层仅 team_rule_admin 可改、层级迁移报 PT409、兼容 025 历史留痕")
    return 0


# 历史上出现过、又不在当前基线里的函数签名。基线必须能把它们清干净。
# 形状: (函数名, 旧签名的参数表, 这个签名从哪来)
LEGACY_SIGNATURES = [
    ("deskcore_check_drafts", "UUID, JSONB",
     "2026-09-16 之前的 000_baseline.sql; 链条上由 005 删掉"),
    ("deskcore_commit_fingerprints", "UUID, JSONB, UUID, NUMERIC",
     "migrations/001_deskcore.sql; 链条上由 005 删掉"),
    ("deskcore_save_style_cas", "UUID, UUID, TEXT, TIMESTAMPTZ, UUID[]",
     "migrations/021_style_distillation_cas.sql; 链条上由 027 删掉"),
    ("deskcore_rule_set_state", "UUID, UUID, UUID, JSONB, TEXT, TEXT, JSONB, TEXT",
     "migrations/025_rule_edits.sql; 链条上由 027 删掉"),
    ("deskcore_rule_undo", "BIGINT, UUID, UUID, TEXT, TEXT, TEXT",
     "migrations/025_rule_edits.sql; 链条上由 027 删掉"),
]


DEDUP_NO_SEQSCAN_FUNCS = ("deskcore_check_drafts", "deskcore_commit_fingerprints", "deskcore_check_drafts_excluding")


def _check_dedup_no_seqscan(db, label: str) -> int:
    """migrations/023: 查重函数的 proconfig 里必须带 enable_seqscan=off(031 那条写在函数头里, 一起查)。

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
        print(f"  ✓ {label}: {len(DEDUP_NO_SEQSCAN_FUNCS)} 个查重函数都带 enable_seqscan=off(migrations/023、031)")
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
    # 025: 只跑基线的新库走的是基线那一份建表语句, 行为和目录里的东西都要和完整链条一样
    bad += _check_rule_edits(db, "只跑基线的库")
    bad += _same_rule_edits_catalog(db, "只跑基线的库")
    bad += _check_card_i_batch_and_dedup_counterexamples(db, "只跑基线的库")
    bad += _check_dedup_excluding(db, "只跑基线的库")
    return bad




# ── 032: 首页工作流图要的数 ────────────────────────────────────────────────────────────────────────────────
# truth_vault / workbench 的替身: 只建 flow_signals 读到的那几张表和列(类型照 TV 的建表 SQL; 带不带时区一样要紧:
# TV 的老列是不带时区的 UTC)。first_image_candidates 和两个视图用最小的一份顶, 里面怎么挑归 TV 自己测。
_FLOW_TV_STUB = """
CREATE SCHEMA truth_vault;
CREATE TABLE truth_vault.note_sync_runs (run_id TEXT, project_id TEXT, started_at TIMESTAMPTZ, completed_at TIMESTAMPTZ, seen_count INT);
CREATE TABLE truth_vault.notes (note_id TEXT PRIMARY KEY, project_id TEXT, platform TEXT, ingested_at TIMESTAMP, publish_time TIMESTAMP,
    essence_annotated_at TIMESTAMP, last_seen_at TIMESTAMPTZ, last_seen_run_id TEXT, impressions INT, reads INT, interactions INT,
    raw_extra JSONB, data_quality_flags JSONB, body TEXT);
CREATE TABLE truth_vault.comments (project_id TEXT, created_at TIMESTAMP);
CREATE TABLE truth_vault.content_scores (project_id TEXT, scored_at TIMESTAMPTZ);
CREATE TABLE truth_vault.note_feature_answers (subject_type TEXT, subject_id TEXT, question_id TEXT, bank_version TEXT, extractor TEXT,
    run_tag TEXT, answer TEXT, extracted_at TIMESTAMPTZ);
CREATE TABLE truth_vault.first_image_bank_state (bank_version TEXT, excluded_projects TEXT[]);
CREATE TABLE truth_vault.note_first_image (note_id TEXT, bank_version TEXT, updated_at TIMESTAMPTZ);
CREATE FUNCTION truth_vault.first_image_candidates(b TEXT, since TIMESTAMP, ex TEXT[], cards_only BOOLEAN, lim INT)
    RETURNS TABLE (note_id TEXT) LANGUAGE sql STABLE AS $f$
    SELECT n.note_id FROM truth_vault.notes n WHERE n.ingested_at >= since AND n.project_id = 'fi_a' LIMIT lim $f$;
CREATE TABLE truth_vault.v_flywheel_lesson_cards (is_curated BOOLEAN, curated_at TIMESTAMP);
CREATE TABLE truth_vault.flywheel_librarian_cache (consumer TEXT, created_at TIMESTAMP, last_hit_at TIMESTAMP, select_ms INT);
CREATE TABLE truth_vault.external_notes (note_id TEXT, run_id TEXT, category TEXT, fetched_at TIMESTAMPTZ);
CREATE TABLE truth_vault.external_note_masks (note_id TEXT, masked_at TIMESTAMPTZ);
CREATE TABLE truth_vault.v_paid_boost_quarantine (class TEXT, first_seen_cn_day DATE, raw_elem TEXT);
CREATE TABLE truth_vault.audit_log (table_name TEXT, operation TEXT, row_id TEXT, changed_cols JSONB, occurred_at TIMESTAMP);
CREATE SCHEMA workbench;
CREATE TABLE workbench.snapshot_runs (day DATE, taken_at TIMESTAMPTZ, took_ms INT);
GRANT USAGE ON SCHEMA autowriter, truth_vault TO service_role;
GRANT SELECT ON ALL TABLES IN SCHEMA truth_vault TO service_role;
"""

# 写作台这边的假数据。项目 a / d 接上了 TV(d 是 2 小时前才接的), b / c 没接; 5 ~ 8 只用来核「暂时不用」的标记。时刻都从 now() 往回数; 按天算的几处钉在北京昨天、前天的白天。
_FLOW_DESK_DATA = """
CREATE FUNCTION pg_temp.p(c TEXT) RETURNS UUID LANGUAGE sql AS $f$ SELECT (repeat(c, 8) || '-0000-4000-8000-000000000000')::uuid $f$;
CREATE FUNCTION pg_temp.cn(d INT, h TEXT) RETURNS TIMESTAMPTZ LANGUAGE sql AS $f$
    SELECT ((now() AT TIME ZONE 'Asia/Shanghai')::date - d + h::time) AT TIME ZONE 'Asia/Shanghai' $f$;
INSERT INTO autowriter.projects (id, name, owner_id) SELECT pg_temp.p(c), '示例项目' || c, pg_temp.p('9') FROM unnest(array['a','b','c','d','5','6','7','8']) c;
INSERT INTO autowriter.tv_project_map (tv_project_id, project_id, created_at)
    VALUES ('demo_a', pg_temp.p('a'), now() - interval '20 days'), ('demo_d', pg_temp.p('d'), now() - interval '2 hours');

-- 调用留痕: 哪个工具、几分钟前、结局、花了多久、别的
CREATE FUNCTION pg_temp.call(tool TEXT, mins INT, outcome TEXT, ms INT, extra JSONB DEFAULT '{}', c TEXT DEFAULT 'a') RETURNS void LANGUAGE sql AS $f$
    INSERT INTO autowriter.batch_metrics (project_id, user_id, meta, created_at) VALUES (pg_temp.p(c), pg_temp.p('9'),
        jsonb_build_object('mode', 'tool_call', 'tool', tool, 'outcome', outcome, 'elapsed_ms', ms) || extra, now() - make_interval(mins => mins)) $f$;
SELECT pg_temp.call('draw_angles', 300, 'ok', 10), pg_temp.call('draw_angles', 120, 'failed', 30), pg_temp.call('draw_angles', 60, 'error_result', 20),
       pg_temp.call('draw_angles', 44640, 'failed', 9999);                              -- 31 天前的不算
SELECT pg_temp.call('draw_angles', 50, 'interrupted', 9), pg_temp.call('draw_angles', 45, 'refused', 9),      -- 断开、回绝都救不了连着失败的 2 次
       pg_temp.call('draw_angles', 1500, 'interrupted', 9);                             -- 25 小时前断的, 不在近 24 小时里
SELECT pg_temp.call('check_drafts', i * 10, CASE WHEN i = 1 THEN 'refused' ELSE 'ok' END, i * 100) FROM generate_series(1, 25) i;   -- 最近 20 次里慢的是 1900
SELECT pg_temp.call('comments_for', i, 'interrupted', 22000) FROM generate_series(20, 23) i;                  -- 有人来, 一次都没成
SELECT pg_temp.call('score_drafts', 60, 'ok', 5, '{"not_done": "nothing_written"}'), pg_temp.call('score_drafts', 2100, 'ok', 5, '{"not_done": "nothing_written"}'),
       pg_temp.call('score_drafts', 2220, 'ok', 5, '{"not_done": "nothing_written"}'),  -- 37 小时前的不算
       pg_temp.call('score_drafts', 45, 'interrupted', 5), pg_temp.call('score_drafts', 30, 'ok', 5, '{"part_done": "some_rejected"}');  -- 断过一次, 后来成了
SELECT pg_temp.call('record_rule', i, 'failed', 5) FROM generate_series(3, 5) i;        -- 名单外的只回一个最多连着几次, 断开、回绝同样不清零
SELECT pg_temp.call('record_rule', 2, 'interrupted', 5), pg_temp.call('record_rule', 1, 'refused', 5);
SELECT pg_temp.call('save_my_style', 5, 'failed', 5), pg_temp.call('save_my_style', 4, 'ok', 5);
-- 借卡: 该借的、按规定不给的、别的工具带着借卡结局的
SELECT pg_temp.call(t, m, 'ok', 5, jsonb_build_object('lessons', jsonb_build_object('st', st)), c) FROM (VALUES
    ('open_project', 300, 'borrowed', 'a'), ('open_project', 240, 'empty', 'a'), ('open_project', 180, 'timeout', 'a'),   -- 后来借到了, 前面的都翻篇
    ('open_project', 95, 'timeout', 'a'), ('borrow_lessons', 90, 'borrowed', 'a'),   -- 10 分钟内补借到: 算借到
    ('open_project', 60, 'timeout', 'b'), ('borrow_lessons', 45, 'followup_timeout', 'b'), ('open_project', 40, 'empty', 'a'),
    ('open_project', 35, 'withheld', 'a'), ('open_project', 34, 'withheld', 'b'), ('borrow_lessons', 33, 'withheld', 'b'),
    ('score_drafts', 20, 'timeout', 'a'), ('open_project', 5, 'timeout', 'b')) v(t, m, st, c);   -- 最后这次还没满 10 分钟, 先不判
SELECT pg_temp.call('open_project', 3, 'ok', 7);                                    -- 没有借卡结局的不算
-- 查违规: 0 条(后来好了, 翻篇) / 判全了 / 又 0 条(后来判出一部分, 也算好了) / 判了一部分 / 两次 0 条 / 一版都没有 / 项目没接上 / 那时还没接上、后来接上了 / 这次调用本身没成
SELECT pg_temp.call('check_rules', m, 'ok', 5, jsonb_build_object('rules', r::jsonb), c) FROM (VALUES
    (330, '{"versions": 1, "judged": 0}', 'a'), (300, '{"versions": 2, "judged": 4, "not_finished": 0}', 'a'),
    (270, '{"versions": 1, "judged": 0}', 'a'), (240, '{"versions": 2, "judged": 1, "not_finished": 1}', 'a'),
    (180, '{"versions": 1, "judged": 0}', 'a'), (120, '{"versions": 1}', 'a'), (60, '{"versions": 0, "judged": 0}', 'a'),
    (30, '{"versions": 1, "judged": 0}', 'b'), (150, '{"versions": 1, "judged": 0}', 'd')) v(m, r, c);
SELECT pg_temp.call('check_rules', 90, 'failed', 5);
SELECT pg_temp.call('score_comments', m, 'ok', 5, coalesce(jsonb_build_object('comments', jsonb_build_object('judge_status', s)), '{}')) FROM (VALUES
    (180, 'ok'), (120, 'timeout'), (60, 'not_configured'), (30, NULL)) v(m, s);

-- 存稿: 前天 3 篇全判; 昨天 2 篇判 1(1 篇没记上账)、4 篇里 1 篇没接判稿判了 2、2 篇全没接判稿; 一篇没存进去的不算。
-- 昨天早上 5 点那 1 篇按 UTC 还是前天: 写稿日要按北京算
INSERT INTO autowriter.batch_metrics (project_id, user_id, counters, meta, created_at)
SELECT pg_temp.p('a'), pg_temp.p('9'), c::jsonb, m::jsonb || '{"mode": "deskcore_commit"}', pg_temp.cn(d, h) FROM (VALUES
    (2, '10:00', '{"written": 3, "judge_ok": 3}', '{"judge": [{"status": "ok"}, {"status": "ok"}, {"status": "ok"}], "view": {"issued": true}}'),
    (1, '05:00', '{"written": 1, "judge_ok": 1}', '{"judge": [{"status": "ok"}], "view": {"issued": true}}'),
    (1, '10:00', '{"written": 2, "judge_ok": 1}', '{"judge": [{"status": "ok"}, {"status": "timeout", "ledger_error": "x"}], "view": {"issued": false}}'),
    (1, '11:00', '{"written": 4, "judge_ok": 2}', '{"judge": [{"status": "ok"}, {"status": "ok"}, {"status": "timeout"}, {"status": "not_configured"}], "view": {"issued": true}}'),
    (1, '12:00', '{"written": 2, "judge_ok": 0}', '{"judge": [{"status": "not_configured"}, {"status": "not_configured"}], "view": {"issued": true}}'),
    (1, '13:00', '{"written": 0, "judge_ok": 0}', '{}')) v(d, h, c, m);
INSERT INTO autowriter.draft_snapshots (project_id, check_id, text_fp, body, promoted_at) VALUES
    (pg_temp.p('a'), pg_temp.p('1'), 'f1', '  ', now() - interval '1 day'), (pg_temp.p('a'), pg_temp.p('1'), 'f2', repeat('字', 30), now() - interval '1 day'),
    (pg_temp.p('a'), pg_temp.p('1'), 'f3', '', now() - interval '8 days'), (pg_temp.p('a'), pg_temp.p('1'), 'f4', '', NULL);

-- 每晚对稿的留痕: 线上那趟跑砸了; 之后有人在自己电脑上跑, 一趟没成、一趟是试跑, 都不算
CREATE FUNCTION pg_temp.nightly(mins INT, m JSONB) RETURNS void LANGUAGE sql AS $f$
    INSERT INTO autowriter.batch_metrics (user_id, meta, created_at)
        VALUES (pg_temp.p('0'), m || '{"mode": "tv_sync_run"}', date_trunc('hour', now()) - make_interval(mins => mins)) $f$;
SELECT pg_temp.nightly(1440, '{"status": "ok", "railway": true, "write_tv": true, "elapsed_s": 60}'),
       pg_temp.nightly(600, '{"status": "failed", "railway": true, "write_tv": true, "elapsed_s": 90}'),
       pg_temp.nightly(300, '{"status": "failed", "railway": false, "write_tv": true, "elapsed_s": 5}'),
       pg_temp.nightly(240, '{"status": "ok", "railway": false, "write_tv": false, "elapsed_s": 5}');

-- 规则: 等了 1 小时、7 小时的各一条, 10 分钟的一条, 编过的一条, 15 天前的一条, 还没定的一条
INSERT INTO autowriter.memories (id, scope, content, status, memory_type, user_id, created_at)
SELECT pg_temp.p(c), 'project', '示例规则', st, 'rule', pg_temp.p('9'), now() - a::interval FROM (VALUES ('1', 'confirmed', '1 hour'), ('2', 'confirmed', '7 hours'),
    ('3', 'confirmed', '10 minutes'), ('4', 'confirmed', '8 hours'), ('5', 'confirmed', '15 days'), ('6', 'candidate', '9 hours')) v(c, st, a);
INSERT INTO autowriter.rule_compiles (memory_id, sha, result) VALUES (pg_temp.p('4'), 'x', '{}');
INSERT INTO autowriter.angle_ledger (project_id, angle_key, dims, drawn_at) SELECT pg_temp.p('a'), 'k' || i, d::jsonb, now() - make_interval(hours => i)
    FROM (VALUES (1, '{"_draw": {"ps": "live"}}'), (2, '{"_draw": {"ps": "live"}}'), (3, '{"_draw": {"ps": "snap"}}'), (4, '{"_draw": {"ps": "uniform"}}'), (5, '{}'), (400, '{}')) v(i, d);
INSERT INTO autowriter.draft_fingerprints (project_id, title, title_embedding, created_at) SELECT pg_temp.p('a'), '示例标题' || i, CASE WHEN i IN (2, 4, 6) THEN NULL ELSE '[1]' END,
    now() - make_interval(hours => i) FROM generate_series(1, 6) i;
INSERT INTO autowriter.draft_fingerprints (project_id, title, title_embedding, created_at) VALUES     -- 没写标题的: 没有向量是应该的, 不占那 5 篇的名额
    (pg_temp.p('a'), '', NULL, now() - interval '5 minutes'), (pg_temp.p('a'), '  ', NULL, now() - interval '10 minutes');
INSERT INTO autowriter.batches (project_id, user_id, params, created_at) SELECT pg_temp.p(c), pg_temp.p('9'), p::jsonb, now() - make_interval(days => d)
    FROM (VALUES ('a', '{}', 1), ('b', '{}', 2), ('c', '{}', 10), ('d', '{"source": "ingest"}', 1), ('d', '{}', 20)) v(c, p, d);

-- 背景卡: a 第 1 版有事实、第 2 版在排队; b 最新那张没有事实, 是备用那家审的; c 最新一版没做成(旧的那张没有事实); d 资料太少的薄卡
-- (没送审, 比最近一张送过审的晚出), 第 2 版正在做、第一家刚审完没成
-- 5 / 6 标了暂时不用(一个存成对象、一个存成一整段字), 没做成和缺事实都不算; 7 那一格写坏了、8 写的是字 "true", 都当没标
UPDATE autowriter.projects j SET default_params = v.d FROM (VALUES ('5', '{"archived": true}'::jsonb), ('6', to_jsonb('{"x": 1, "archived":true}'::text)),
    ('7', to_jsonb('{"archived": '::text)), ('8', to_jsonb('{"archived": "true"}'::text))) v(c, d) WHERE j.id = pg_temp.p(v.c);
INSERT INTO autowriter.project_context (project_id, version, status, card, run, claimable_at, claimed_at, heartbeat_at, ready_at, created_at)
SELECT pg_temp.p(c), v, st, card::jsonb, run::jsonb, now() - interval '20 minutes', now() - interval '9 minutes', now() - interval '3 minutes',
       now() - r::interval, now() - interval '1 hour' FROM (VALUES
    ('a', 1, 'ready', '{"facts": [{"id": "F1"}]}', '{"stages": [{"stage": "menxia", "model": "m1", "ok": true}]}', '1 day'),
    ('a', 2, 'pending', NULL, NULL, NULL),
    ('b', 1, 'retired', '{"facts": [{"id": "F1"}]}', '{"stages": [{"stage": "menxia", "model": "m1", "ok": true}]}', '9 days'),
    ('b', 2, 'ready', '{"facts": []}', '{"stages": [{"stage": "menxia", "model": "m1", "ok": false}, {"stage": "menxia", "model": "m2", "ok": true}]}', '2 hours'),
    ('c', 1, 'ready', '{}', '{"stages": [{"stage": "menxia", "model": "m1", "ok": false}, {"stage": "menxia", "model": "m1", "ok": true}]}', '10 days'),
    ('c', 2, 'failed', NULL, '{"stages": [{"stage": "zhongshu", "model": "m2", "ok": false}]}', NULL),
    ('d', 1, 'ready', '{"facts": []}', '{"stages": [], "mode": "thin"}', '1 hour'),
    ('d', 2, 'building', NULL, '{"stages": [{"stage": "menxia", "model": "m1", "ok": false}]}', NULL),
    ('5', 1, 'ready', '{"facts": []}', NULL, '20 days'), ('5', 2, 'failed', NULL, NULL, NULL),
    ('6', 1, 'ready', '{"facts": []}', NULL, '20 days'), ('6', 2, 'failed', NULL, NULL, NULL),
    ('7', 1, 'failed', NULL, NULL, NULL), ('8', 1, 'failed', NULL, NULL, NULL)) v(c, v, st, card, run, r);
INSERT INTO autowriter.knowledge_packs (pack, title) VALUES ('demo_a', '示例'), ('demo_b', '示例');
INSERT INTO autowriter.knowledge_entries (pack, entry_key, kind, title, sha, status, reviewed_at) VALUES
    ('demo_a', 'e1', '概念', '示例', 'x', 'draft', NULL), ('demo_a', 'e2', '概念', '示例', 'x', 'draft', NULL), ('demo_a', 'e3', '概念', '示例', 'x', 'reviewed', now());
INSERT INTO autowriter.knowledge_draft_jobs (pack, scope, requested_by, status, claimed_at, finished_at, error_class) VALUES
    ('demo_a', '示例', '示例', 'pending', NULL, NULL, ''), ('demo_b', '示例', '示例', 'failed', now(), now(), 'budget');

-- 对稿: 近 14 天对上 1、没对上 1、补录 1、一篇漏了对稿满 36 小时、一篇刚进来
INSERT INTO truth_vault.notes (note_id, project_id, ingested_at) SELECT 'ln' || i, 'lk', (now() AT TIME ZONE 'UTC') - a::interval
    FROM (VALUES (1, '2 days'), (2, '2 days'), (3, '2 days'), (4, '37 hours'), (5, '1 hour'), (6, '20 days')) v(i, a);
INSERT INTO autowriter.tv_note_links (note_id, tv_project_id, match_kind, synced_to_tv_at, gate_at, updated_at) VALUES
    ('ln1', 'lk', 'body_exact', now(), now(), now() - interval '2 days'), ('ln2', 'lk', 'unmatched', NULL, now(), now() - interval '2 days'),
    ('ln3', 'lk', 'ingested', NULL, NULL, now() - interval '2 days'), ('ln6', 'lk', 'fuzzy', NULL, NULL, now() - interval '27 hours');
"""

_FLOW_TV_DATA = """
CREATE FUNCTION pg_temp.u(a TEXT) RETURNS TIMESTAMP LANGUAGE sql AS $f$ SELECT (now() AT TIME ZONE 'UTC') - a::interval $f$;
DELETE FROM truth_vault.notes;
-- 飞书表: s1 每天读完、今天也读完了; s2 天天开跑、一次都没读完(坏了 6 天也还在名单里); s3 上上周天天读、这周没开跑过;
-- s4 只开跑过两天, 还不算每天该读; s5 昨晚那趟过了零点才读完, 今天的还没读
INSERT INTO truth_vault.note_sync_runs SELECT 'r' || i, 's1', d.t - make_interval(days => i) + interval '3 hours', d.t - make_interval(days => i) + interval '3 hours 5 minutes', 7
    FROM generate_series(0, 6) i, (SELECT date_trunc('day', now()) t) d;
INSERT INTO truth_vault.note_sync_runs SELECT 'q' || i, 's2', date_trunc('day', now()) - make_interval(days => i) + interval '3 hours', NULL, NULL FROM generate_series(0, 6) i;
INSERT INTO truth_vault.note_sync_runs SELECT 'o' || i, 's3', date_trunc('day', now()) - make_interval(days => i) + interval '3 hours',
    date_trunc('day', now()) - make_interval(days => i) + interval '4 hours', 1 FROM generate_series(8, 12) i;
INSERT INTO truth_vault.note_sync_runs SELECT 'v' || i, 's4', date_trunc('day', now()) - make_interval(days => i) + interval '3 hours',
    date_trunc('day', now()) - make_interval(days => i) + interval '4 hours', 1 FROM generate_series(3, 4) i;
INSERT INTO truth_vault.note_sync_runs SELECT 'w' || i, 's5', date_trunc('day', now()) - make_interval(days => i) + interval '23 hours 50 minutes',
    date_trunc('day', now()) - make_interval(days => i) + interval '25 hours', 2 FROM generate_series(1, 4) i;
-- 帖子: 标了的 / 满 30 小时没标的 / 满 54 小时没标的 / 刚进来、进来 25 小时还没标的; 前三篇是 s1 最近那趟读到的
INSERT INTO truth_vault.notes (note_id, project_id, ingested_at, essence_annotated_at, last_seen_run_id, last_seen_at, raw_extra, data_quality_flags) VALUES
    ('n1', 's1', pg_temp.u('5 days'), pg_temp.u('4 days'), 'r0', now(), '{"_undeclared": {"示例列一": "x", "示例列二": "y"}}', '{"tier_unmapped": "x"}'),
    ('n2', 's1', pg_temp.u('31 hours'), NULL, 'r0', now(), '{"_undeclared": {"示例列一": "z"}}', NULL),
    ('n3', 's1', pg_temp.u('55 hours'), NULL, 'r0', now() - interval '4 days', '{"_undeclared": {"示例列三": "z"}}', '{"tier_unmapped": "x"}'),
    ('n4', 's1', pg_temp.u('1 hour'), NULL, NULL, NULL, '{"_undeclared": "坏的"}', NULL),
    ('n5', 's1', pg_temp.u('25 hours'), NULL, NULL, NULL, NULL, NULL);
INSERT INTO truth_vault.comments SELECT 'c1', pg_temp.u('6 days') - make_interval(days => i) FROM generate_series(0, 7) i;   -- 原来天天有、断了 6 天
INSERT INTO truth_vault.comments VALUES ('c2', pg_temp.u('2 hours')), ('c3', pg_temp.u('6 days')), ('c3', pg_temp.u('8 days'));      -- c3 本来就不是天天有
INSERT INTO truth_vault.content_scores VALUES ('s1', now() - interval '3 days');
INSERT INTO truth_vault.note_feature_answers VALUES ('note', 'n1', 'has_specific_time', 'v', 'llm:x', 'primary', 'yes', now() - interval '3 days'),
    ('note', 'n2', 'has_specific_time', 'v', 'code:v1', 'primary', 'yes', now());        -- 代码抽的不算
INSERT INTO truth_vault.note_feature_answers SELECT 'note', 'x' || i, q, 'fi-1', 'llm:x', 'primary', CASE WHEN q = 'img_b' AND i = 1 THEN 'yes' END, now()
    FROM generate_series(1, 30) i, unnest(array['img_a', 'img_b']) q;                    -- img_a 30 次一次没答成
-- 首图: 12 张在等, 其中 11 张满 54 小时
INSERT INTO truth_vault.first_image_bank_state VALUES ('fi-2', '{}');
INSERT INTO truth_vault.note_first_image VALUES ('y1', 'fi-1', now() - interval '2 hours'), ('y2', 'fi-1', now() - interval '3 days');
INSERT INTO truth_vault.notes (note_id, project_id, ingested_at, essence_annotated_at) SELECT 'f' || i, 'fi_a',
    date_trunc('hour', now() AT TIME ZONE 'UTC') - make_interval(hours => CASE WHEN i = 12 THEN 3 ELSE 100 - i END), now() AT TIME ZONE 'UTC' FROM generate_series(1, 12) i;
INSERT INTO truth_vault.v_flywheel_lesson_cards VALUES (true, pg_temp.u('1 day')), (true, pg_temp.u('2 days')), (false, NULL);
INSERT INTO truth_vault.flywheel_librarian_cache SELECT CASE WHEN i = 70 THEN 'other' ELSE 'autowriter' END, pg_temp.u('1 hour') - make_interval(hours => i),
    pg_temp.u('1 hour') - make_interval(hours => i * 12), CASE WHEN i <= 5 THEN 900 ELSE 100 END FROM generate_series(1, 70) i;
INSERT INTO truth_vault.external_notes SELECT 'e' || i, 'x1', CASE WHEN i <= 200 THEN '品类甲' ELSE '品类乙' END, now() - interval '9 days' FROM generate_series(1, 210) i;
INSERT INTO truth_vault.external_notes SELECT 'g' || i, 'x2', '品类甲', now() - interval '1 day' FROM generate_series(1, 5) i;
INSERT INTO truth_vault.external_note_masks SELECT 'e' || i, now() - interval '8 days' FROM generate_series(1, 210) i;
INSERT INTO truth_vault.v_paid_boost_quarantine VALUES ('marker_like_unrecognized', '2026-12-01', '示例写法'), ('marker_like_unrecognized', '2026-12-05', NULL),
    ('marker_like_unrecognized', '2026-11-20', '建议投流'), ('note', '2026-01-01', '示例写法');      -- 「建议投流」不算投过流, 不数它(TV D-292)
-- 数据列: 一张表 11 篇老帖一个数都没有; 小红书两篇满 7 天, 一篇空着
INSERT INTO truth_vault.notes (note_id, project_id, ingested_at, essence_annotated_at) SELECT 'm' || i, 'mt', pg_temp.u('10 days'), pg_temp.u('9 days') FROM generate_series(1, 11) i;
INSERT INTO truth_vault.notes (note_id, project_id, platform, ingested_at, essence_annotated_at, publish_time, reads) VALUES
    ('p1', 'px', 'xiaohongshu', pg_temp.u('10 days'), pg_temp.u('9 days'), pg_temp.u('10 days'), 5),
    ('p2', 'px', 'xiaohongshu', pg_temp.u('10 days'), pg_temp.u('9 days'), pg_temp.u('10 days'), NULL),
    ('p3', 'px', 'douyin', pg_temp.u('10 days'), pg_temp.u('9 days'), pg_temp.u('10 days'), NULL);
-- 一晚上 16 篇一起改档(另一张表只改了 1 篇); 两篇标好的被冲空、一篇只是改了标
INSERT INTO truth_vault.notes (note_id, project_id, ingested_at, essence_annotated_at) SELECT 't' || i, 'tj', pg_temp.u('90 days'), pg_temp.u('89 days') FROM generate_series(1, 16) i;
INSERT INTO truth_vault.audit_log SELECT 'notes', 'UPDATE', 't' || i, '{"tier": ["趴", "爆"]}', pg_temp.u('5 hours') FROM generate_series(1, 16) i;
INSERT INTO truth_vault.audit_log VALUES ('notes', 'UPDATE', 'p1', '{"tier": [null, "趴"]}', pg_temp.u('5 hours')),
    ('notes', 'UPDATE', 'p1', '{"intent": ["种草", null]}', pg_temp.u('5 hours')), ('notes', 'UPDATE', 'p2', '{"product_focus": ["甲", null], "intent": ["甲", null]}', pg_temp.u('5 hours')),
    ('notes', 'UPDATE', 'p3', '{"intent": ["甲", "乙"]}', pg_temp.u('5 hours')), ('notes', 'UPDATE', 'n1', '{"intent": ["甲", null]}', pg_temp.u('40 hours'));
INSERT INTO workbench.snapshot_runs VALUES ('2026-12-20', '2026-12-20 00:10+00', 900), ('2026-12-21', '2026-12-21 00:10+00', 1200);
"""

# 每一段该回什么。时刻不写死的写成「几小时前」("h:5" = 5 小时前, 差 2 分钟以内都算); 别的一个字不差。
_FLOW_DESK_WANT = {
    "tools": {
        "open_project": {"last_at": "h:0.05", "last_ok": "h:0.05", "last_bad": None, "bad_streak": 0, "cut_streak": 0, "cut_24h": 0, "ok_24h": 10, "p95_ms": 7},
        "draw_angles": {"last_at": "h:0.75", "last_ok": "h:5", "last_bad": "h:1", "bad_streak": 2, "cut_streak": 1, "cut_24h": 1, "ok_24h": 1, "p95_ms": 30},
        "check_drafts": {"last_at": "h:0.1667", "last_ok": "h:0.3333", "last_bad": None, "bad_streak": 0, "cut_streak": 0, "cut_24h": 0, "ok_24h": 24, "p95_ms": 1900},
        "comments_for": {"last_at": "h:0.3333", "last_ok": None, "last_bad": None, "bad_streak": 0, "cut_streak": 4, "cut_24h": 4, "ok_24h": 0, "p95_ms": 22000},
        "score_drafts": {"last_at": "h:0.3333", "last_ok": "h:0.3333", "last_bad": None, "bad_streak": 0, "cut_streak": 0, "cut_24h": 1, "ok_24h": 3, "p95_ms": 5,
                         "nothing_36h": 2},
        "check_rules": {"last_at": "h:0.5", "last_ok": "h:0.5", "last_bad": "h:1.5", "bad_streak": 0, "cut_streak": 0, "cut_24h": 0, "ok_24h": 9, "p95_ms": 5},
        "score_comments": {"last_at": "h:0.5", "last_ok": "h:0.5", "last_bad": None, "bad_streak": 0, "cut_streak": 0, "cut_24h": 0, "ok_24h": 4, "p95_ms": 5}},
    "tools_other": {"bad_streak": 3},
    "borrow": {"recent_ok": True, "bad_streak": 2, "none_streak": 1},
    "commits": {"last_at": "cn:1 12:00", "last3_written": 6, "last3_judged": 4, "day": "cn:1", "day_written": 6, "day_judged": 4, "ledger_lost_7d": 1,
                "last5": 5, "last5_page": 4, "days_4d": 2, "written_4d": 12, "empty_7d": 1},
    "judge_calls": {"rules": {"last_at": "h:2", "last_ok": "h:5", "dead_streak": 2, "partial_24h": 1},
                    "comments": {"last_at": "h:2", "last_ok": "h:3", "dead_streak": 1, "partial_24h": 0}},
    "compile": {"waiting_30m": 2, "waiting_6h": 1, "last_at": "h:0"},
    "draw": {"last_at": "h:1", "n": 5, "live": 2, "snap": 1, "none": 2},
    "embed": {"last_at": "h:1", "n": 5, "missing": 2},
    "wiring": {"active_7d": 2, "active_14d": 3, "unwired_7d": 1, "unwired_14d": 2},
    "links": {"last_gate": "h:0", "last_synced": "h:0", "unsynced_26h": 1, "last_diff": "h:0", "unlinked_36h": 1, "new_14d": 2, "matched_14d": 1,
              "nightly_run": {"at": "H:10", "state": "failed", "ended_at": "H:9.975"}},
    "context": {"waiting": 1, "oldest_wait": "h:0.3333", "building": 1, "oldest_beat": "h:0.05", "last_created": "h:1", "last_ready": "h:1", "latest_failed": 3,
                "fresh_n": 2, "fresh_ok": 1, "fresh_backup": 1, "last_review_sent": "h:2", "last_review_ok": "h:24", "no_facts": 3},
    "knowledge": {"jobs": 2, "waiting": 1, "oldest_wait": "h:0", "last_done": None, "last_failed": "h:0", "drafts": 2, "reviewed": 1, "oldest_draft": "h:0"},
}
_FLOW_TV_WANT = {
    "sync": {"expected": 3, "today": 1, "prev": 2, "dropped": 1, "oldest_last": "d:0 01:00", "last_at": "d:0 03:05", "rows_seen": 9, "rows_saved": 3},
    "label": {"unlabeled_30h": 2, "unlabeled_54h": 1, "last_label": "h:0", "last_note": "h:1", "last_note_30h": "h:31", "last_comment": "h:2", "comments_quiet": 1,
              "last_score": "h:72", "score_behind": 1, "notes_today": int},       # 今天几篇随几点跑变, 下面单独核
    "features": {"notes_30d": 31, "pending_30h": 27, "pending_54h": 26, "last_at": "h:72"},
    "first_image": {"pending": 12, "old_54h": 11, "over_since": "H:35", "last_at": "h:2", "done_36h": 1, "bank_new": True},
    "shelf": {"cards": 2, "uncurated": 1, "last_card": "h:24", "last_hit": "h:13", "hits_4d": 7, "last_select": "h:2"},
    "external": {"last_at": "h:24", "last_n": 5, "last_cats": 1, "last_full": "h:216", "cats": 2, "cats_8d": 1, "cats_14d": 2, "last_mask": "h:192", "unmasked": 5},
    "intake": {"undeclared_cols": 2, "undeclared_projects": 1, "tier_unmapped": 1, "boost_unread": 2, "boost_since": "2026-12-01"},
    "metrics": {"due": 2, "empty": 1, "oldest_empty": "u:240"},
    "quality": {"tier_jump": 1, "blanked": 2, "no_metrics": 1, "fi_dead": 1, "select_ms": 900, "select_ms_usual": 100},
    "snapshot": {"day": "2026-12-21", "taken_at": "2026-12-21T00:10:00+00:00", "took_ms": 1200},
}


def _flow_diff(want, got, now: datetime.datetime, path: str = "") -> list[str]:
    """该回的和真回的差在哪。键一个不许多、一个不许少。"""
    if isinstance(want, dict):
        if not isinstance(got, dict):
            return [f"{path}: 该是一组数, 得到 {got!r}"]
        out = [f"{path}.{k}: {'没有这个键' if k in want else '多出来的键'}" for k in sorted(want.keys() ^ got.keys())]
        return out + [line for k in want.keys() & got.keys() for line in _flow_diff(want[k], got[k], now, f"{path}.{k}")]
    if want is int:                                         # 只核是个数, 是几不核
        return [] if type(got) is int else [f"{path}: 该是个数, 得到 {got!r}"]
    if not (isinstance(want, str) and re.match(r"(h|H|u|d|cn):", want)):
        return [] if want == got and type(want) is type(got) else [f"{path}: 该是 {want!r}, 得到 {got!r}"]
    kind, rest = want.split(":", 1)
    if kind in ("d", "cn"):                                 # 几天前的几点: d 是 UTC, cn 是北京
        days, _, clock = rest.partition(" ")
        tz = datetime.timezone(datetime.timedelta(hours=8 if kind == "cn" else 0))
        day = (now.astimezone(tz) - datetime.timedelta(days=int(days))).date()
        if not clock:
            return [] if got == day.isoformat() else [f"{path}: 该是 {day}, 得到 {got!r}"]
        at = datetime.datetime.combine(day, datetime.time.fromisoformat(clock), tz)
    else:                                                   # 几小时前: H 从整点往回数
        base = now.replace(minute=0, second=0, microsecond=0) if kind == "H" else now
        at = base - datetime.timedelta(hours=float(rest))
    try:
        seen = datetime.datetime.fromisoformat(got)
    except (TypeError, ValueError):
        return [f"{path}: 该是个时刻, 得到 {got!r}"]
    if (seen.tzinfo is None) != (kind == "u"):              # 带不带时区也要对: 面板按带时区的读
        return [f"{path}: 时区不对, 得到 {got!r}"]
    seen = seen if seen.tzinfo else seen.replace(tzinfo=datetime.timezone.utc)
    return [] if abs((seen - at).total_seconds()) < 120 else [f"{path}: 该在 {at.isoformat()} 左右, 得到 {got!r}"]


def _flow_call(db: str, part: str, before: str = "") -> dict:
    """以 service_role 调一次。线上那个角色有 BYPASSRLS、这里平时没有: 在自己的事务里临时打开, 跟着回滚。"""
    out = sql("BEGIN; " + before + " ALTER ROLE service_role BYPASSRLS; SET LOCAL ROLE service_role; "
              f"SELECT autowriter.flow_signals('{part}'); ROLLBACK;", db)
    return json.loads(next(ln for ln in out.splitlines() if ln.startswith("{")))


def _check_flow_signals(baseline: Path) -> int:
    """032、033: 首页工作流图要的数。在一个只跑过 000 的新库上再跑 032、033, 造几行假数据, 每一段的数逐个核。

      1. 库里没有 truth_vault / workbench: 照样建得起来, 只有用到它们的那几段回五位码;
      2. 每一段的键和数都对(键多一个、少一个都红); 借卡那段恰好三个键, 写手工具那段没有借卡的工具; 写作台出门那道
         白名单(flowinfo.SHAPE)原样放行, 一个都不误扣;
      3. 缺一张表、缺一列、少一条授权: 只有那一段坏, 回的是五位码, 没有原文;
      4. 按规定不给卡的那些次, 有多少、在哪天, 借卡那段的回包一个字节都不变;
      5. 只有 service_role 能调, 两个函数的 search_path 都是空的, 读 workbench 的那个是 SECURITY DEFINER;
      6. 不认得的词回空 {};
      7. 033 改过数法的几个数, 两边都有场面: 不该算的不算, 真欠着、真没人接的照样看得出来。
    """
    bad, db = 0, "parity_flow"
    mig = (REPO / "migrations" / "032_flow_signals.sql").read_text(encoding="utf-8")
    sql(f"DROP DATABASE IF EXISTS {db};", db="postgres")
    sql(f"CREATE DATABASE {db};", db="postgres")
    run_sql_text(SHIMS, "Supabase shim(032)", db=db)
    # 默认授权最坏的情形: autowriter 里新建的函数默认给 anon / authenticated。REVOKE 少写一行这里就看得出来
    sql("ALTER DEFAULT PRIVILEGES IN SCHEMA autowriter GRANT EXECUTE ON FUNCTIONS TO anon, authenticated;", db=db)
    run_sql_text(_shim(baseline.read_text(encoding="utf-8")), "000_baseline.sql(032)", db=db)
    sql("GRANT USAGE ON SCHEMA autowriter TO service_role, anon, authenticated;", db=db)

    def fail(msg: str) -> None:
        nonlocal bad
        bad += 1
        print(f"  [FAIL] 032 flow_signals: {msg}")

    def rights(where: str) -> None:
        for fn in ("flow_signals(text)", "flow_snapshot()"):
            for role, want in (("service_role", "t"), ("anon", "f"), ("authenticated", "f")):
                if sql(f"SELECT has_function_privilege('{role}', 'autowriter.{fn}', 'EXECUTE');", db) != want:
                    fail(f"{where}: {role} {'调不了' if want == 't' else '能调'} {fn}")

    rights("只跑基线")                                      # 逐字节比对只管到函数体, 基线里那几行 REVOKE 在这里核
    run_sql_text(mig, "032_flow_signals.sql", db=db)
    run_sql_text((REPO / "migrations" / "033_flow_signals_counting.sql").read_text(encoding="utf-8"), "033_flow_signals_counting.sql", db=db)

    def errs(part: dict) -> dict:
        return {k: v["err"] for k, v in part.items() if isinstance(v, dict) and "err" in v}

    # 1. TV 那边还没有
    if (got := errs(_flow_call(db, "desk"))) != {"links": "42P01"}:
        fail(f"库里没有 truth_vault 时 desk 只该坏 links 一段, 得到 {got}")
    if (got := errs(_flow_call(db, "tv"))) != dict.fromkeys(_FLOW_TV_WANT, "42P01"):
        fail(f"库里没有 truth_vault / workbench 时 tv 每一段都该回 42P01, 得到 {got}")

    # 2. 逐段核数
    run_sql_text(_FLOW_TV_STUB + _FLOW_DESK_DATA, "032 假数据(写作台)", db=db)
    now = datetime.datetime.now(datetime.timezone.utc)
    desk = _flow_call(db, "desk")
    for line in _flow_diff(_FLOW_DESK_WANT, desk, now, "desk"):
        fail(line)
    run_sql_text(_FLOW_TV_DATA, "032 假数据(TV)", db=db)
    now = datetime.datetime.now(datetime.timezone.utc)
    for line in _flow_diff(_FLOW_TV_WANT, _flow_call(db, "tv"), now, "tv"):
        fail(line)
    if sorted(desk["borrow"]) != ["bad_streak", "none_streak", "recent_ok"]:
        fail(f"借卡那段该恰好三个键, 得到 {sorted(desk['borrow'])}")
    if "borrow_lessons" in json.dumps(desk):
        fail("写手工具那段出现了借卡的工具")
    for text in ("示例", "demo", "品类", "0000-4000"):        # 名字、代号、编号、格子里写的字都不许出来
        if text in json.dumps([desk, _flow_call(db, "tv")], ensure_ascii=False):
            fail(f"回包里有不该出来的字: {text}")

    # 工具先连着失败 6 次、再断开 4 次: 断开的不许把它洗成好了; 之后真成了一次才清零
    calls = ("INSERT INTO autowriter.batch_metrics (user_id, meta, created_at) SELECT gen_random_uuid(), jsonb_build_object('mode', 'tool_call', 'tool', 'score_comments', "
             "'outcome', o, 'elapsed_ms', 5), now() - make_interval(secs => s) FROM unnest(array[%s]) WITH ORDINALITY x(o, n), LATERAL (SELECT 60 - n) y(s); ")
    down = ["'failed'"] * 6 + ["'interrupted'"] * 4
    for outcomes, want in ((down, (6, 4)), (down + ["'refused'"], (6, 4)), (down + ["'ok'"], (0, 0))):
        got = _flow_call(db, "desk", calls % ", ".join(outcomes))["tools"]["score_comments"]
        if (seen := (got.get("bad_streak"), got.get("cut_streak"))) != want:
            fail(f"score_comments 按先后 {outcomes} 之后, 连着失败和断开该是 {want}, 得到 {seen}")

    # 借到过的那几次都退回 5 天前: 近 4 天没借到过, 之后没借到的全数进来(最后那次还没满 10 分钟, 不算)
    got = _flow_call(db, "desk", "UPDATE autowriter.batch_metrics SET created_at = now() - interval '5 days' WHERE meta->'lessons'->>'st' = 'borrowed'; ")["borrow"]
    if got != {"recent_ok": False, "bad_streak": 4, "none_streak": 2}:
        fail(f"5 天前借到、之后没再借到的, 借卡那段不对: {got}")

    # 今天进来几篇按北京的一天算: 零点前一分钟那篇不算, 零点整和后一分钟的算
    day0 = "((now() AT TIME ZONE 'Asia/Shanghai')::date::timestamp AT TIME ZONE 'Asia/Shanghai' AT TIME ZONE 'UTC')"
    got = _flow_call(db, "tv", "DELETE FROM truth_vault.notes; INSERT INTO truth_vault.notes (note_id, project_id, ingested_at) SELECT 'd' || m, 's1', "
                     f"{day0} + make_interval(mins => m) FROM unnest(array[-1, 0, 1]) m; ")["label"].get("notes_today")
    if got != 2:
        fail(f"北京今天进来的该是 2 篇, 得到 {got}")

    # 每晚对稿: 线上那趟还在跑(没有结束时刻); 之后有人手动补跑成了, 就算补上; 一行都没有是 null。
    # 补跑那一行的时刻是 now()、又写着跑了 10 分钟(开跑没记上、收尾才补的就是这样): 结束时刻不许落到将来
    run = "INSERT INTO autowriter.batch_metrics (user_id, meta, created_at) VALUES (gen_random_uuid(), '{\"mode\": \"tv_sync_run\", %s}', now()); "
    for before, want in ((run % '"railway": true, "status": "running"', {"at": "h:0", "state": "running", "ended_at": None}),
                         (run % '"railway": true, "status": "failed"', {"at": "h:0", "state": "failed", "ended_at": None}),       # 没写跑了多久: 不许编一个
                         (run % '"railway": false, "write_tv": true, "status": "ok", "elapsed_s": 600', {"at": "h:0", "state": "ok", "ended_at": "h:0"}),
                         ("DELETE FROM autowriter.batch_metrics; ", None)):
        for line in _flow_diff(want, _flow_call(db, "desk", before)["links"]["nightly_run"], now, "desk.links.nightly_run"):
            fail(line)

    # 3. 缺表、缺列、少授权: 只坏那一段
    whole = {"desk": desk, "tv": _flow_call(db, "tv")}
    for part, got in whole.items():                         # 出门那道白名单(flowinfo.SHAPE)一个键、一个数都不会误扣
        for line in _flow_diff(got, flowinfo.clean(flowinfo.SHAPE[part], got), now, f"出门之后 {part}"):
            fail(line)
    for part, before, want in (
            ("desk", "ALTER TABLE autowriter.knowledge_entries RENAME TO gone; ", {"knowledge": "42P01"}),
            ("desk", "ALTER TABLE autowriter.angle_ledger RENAME COLUMN dims TO gone; ", {"draw": "42703"}),
            ("desk", "REVOKE SELECT ON autowriter.rule_compiles FROM service_role; ", {"compile": "42501"}),
            ("desk", "UPDATE autowriter.batch_metrics SET meta = jsonb_set(meta, '{elapsed_ms}', '\"坏的数\"') WHERE meta->>'tool' = 'draw_angles'; ",
             {"tools": "22P02", "tools_other": "22P02"}),
            ("tv", "DROP TABLE truth_vault.external_note_masks; ", {"external": "42P01"}),
            ("tv", "DROP FUNCTION truth_vault.first_image_candidates; ", {"first_image": "42883"}),
            ("tv", "ALTER TABLE truth_vault.note_sync_runs DROP COLUMN seen_count; ", {"sync": "42703"}),
            ("tv", "ALTER TABLE workbench.snapshot_runs RENAME COLUMN took_ms TO gone; ", {"snapshot": "42703"})):
        got = _flow_call(db, part, before)
        if errs(got) != want:
            fail(f"{before.strip()} 之后该只坏 {want}, 得到 {errs(got)}")
        if any(got[k] != {"err": v} for k, v in want.items() if k in got):
            fail(f"坏掉的那一段除了五位码还回了别的: {[got.get(k) for k in want]}")
        if {k for k in whole[part] if k not in want} - got.keys():
            fail(f"{before.strip()} 之后别的段也没了: {sorted(whole[part].keys() - got.keys())}")

    # 4. 按规定不给卡的那些次
    more = ("INSERT INTO autowriter.batch_metrics (project_id, user_id, meta, created_at) SELECT project_id, user_id, "
            "jsonb_set(meta, '{lessons,st}', '\"withheld\"'), now() - make_interval(hours => i * 7) FROM autowriter.batch_metrics, generate_series(1, 20) i "
            "WHERE meta->'lessons'->>'st' = 'borrowed'; ")
    if (got := _flow_call(db, "desk", more)["borrow"]) != desk["borrow"]:
        fail(f"多了几十次按规定不给卡的, 借卡那段就变了: {desk['borrow']} → {got}")

    # 5. 权限
    rights("跑完 033")
    for name, definer in (("flow_signals", "false"), ("flow_snapshot", "true")):
        got = sql("SELECT p.prosecdef::text || '|' || array_to_string(p.proconfig, ',') || '|' || p.provolatile::text FROM pg_proc p JOIN pg_namespace n "
                  f"ON n.oid = p.pronamespace WHERE n.nspname = 'autowriter' AND p.proname = '{name}';", db)
        if got != f"{definer}|search_path=\"\"|s":
            fail(f"{name} 的 SECURITY / search_path / STABLE 不对: {got}")
    if sql("SELECT has_schema_privilege('service_role', 'workbench', 'USAGE');", db) != "f":
        fail("替身给了 service_role 读 workbench 的权限, 快照那一段等于没验")

    # 6. 不认得的词
    if sql("SELECT autowriter.flow_signals('x')::text || autowriter.flow_signals(NULL)::text || autowriter.flow_signals('DESK')::text;", db) != "{}{}{}":
        fail("不认得的 _part 该回空 {}")

    # 7. 033 改过的数法。改稿对比: 一条对比算于 3 天前, 之后又写回了一篇 —— 该比的没比就停在 3 天前, 按规矩不用比的就算做齐了
    def pair(kind: str = "fuzzy", lag: str = "1", params: str = "{}", draft: str = "示例正文", note: str = "示例正文改过", diff: str = "") -> str:
        return ("DELETE FROM autowriter.tv_note_links; DELETE FROM autowriter.tv_edit_diffs; "
                "INSERT INTO autowriter.batches (id, project_id, user_id, params) SELECT gen_random_uuid(), id, owner_id, '" + params + "' FROM autowriter.projects LIMIT 1; "
                "INSERT INTO autowriter.items (batch_id, user_id) SELECT id, user_id FROM autowriter.batches ORDER BY created_at DESC LIMIT 1; "
                f"INSERT INTO autowriter.versions (item_id, ai_engine, title, body) SELECT id, 'x', '示例', '{draft}' FROM autowriter.items ORDER BY created_at DESC LIMIT 1; "
                f"INSERT INTO truth_vault.notes (note_id, project_id, ingested_at, body) VALUES ('w1', 'lk', now() AT TIME ZONE 'UTC', '{note}'); "
                "INSERT INTO autowriter.tv_edit_diffs (note_id, tv_project_id, match_kind, changed, title_changed, draft_chars, published_chars, removed_count, added_count, computed_at) "
                "VALUES ('w0', 'lk', 'fuzzy', false, false, 1, 1, 0, 0, now() - interval '3 days'); "
                "INSERT INTO autowriter.tv_note_links (note_id, tv_project_id, version_id, match_kind, lag_days, synced_to_tv_at, gate_at, updated_at) "
                f"SELECT 'w1', 'lk', id, '{kind}', {lag}, now(), now(), now() FROM autowriter.versions ORDER BY created_at DESC LIMIT 1; " + diff)
    same = ("INSERT INTO autowriter.tv_edit_diffs (note_id, tv_project_id, version_id, match_kind, changed, title_changed, draft_chars, published_chars, removed_count, added_count, computed_at) "
            "SELECT 'w1', 'lk', version_id, 'fuzzy', false, false, 1, 1, 0, 0, now() - interval '9 days' FROM autowriter.tv_note_links; ")
    for what, before, want in (
            ("该比的没比", pair(), "h:72"), ("没记隔了几天的也该比", pair(lag="NULL"), "h:72"),
            ("写手自己改的那版", pair(params='{"via": "record_edit"}'), "h:0"), ("发了以后才存的那版", pair(lag="-1"), "h:0"),
            ("补录的", pair(kind="ingested"), "h:0"), ("写作台那版只有话题", pair(draft="#示例 #话题\n"), "h:0"), ("帖子没有正文", pair(note=""), "h:0"),
            ("早就比过、后来又写回一次", pair(diff=same), "h:0"),
            ("一篇都没写回过", "DELETE FROM autowriter.tv_note_links; DELETE FROM autowriter.tv_edit_diffs; ", None)):
        for line in _flow_diff(want, _flow_call(db, "desk", before)["links"]["last_diff"], now, f"改稿对比 {what}: links.last_diff"):
            fail(line)

    # 自动起草: (状态, 出错类别, 写出几条, 几分钟前做完, 几分钟前有动静, 几分钟前下的单) → 跑成过几点、等到几点了
    def jobs(*rows: tuple) -> str:
        out = "DELETE FROM autowriter.knowledge_draft_jobs; "
        for n, (state, code, added, done, beat, made) in enumerate(rows):
            at = [f"now() - interval '{m} minutes'" if m is not None else "NULL" for m in (done, beat, made)]
            out += (f"INSERT INTO autowriter.knowledge_packs (pack, title) VALUES ('job{n}', '示例'); "
                    "INSERT INTO autowriter.knowledge_draft_jobs (pack, scope, requested_by, status, error_class, result, claimed_at, finished_at, heartbeat_at, created_at) "
                    f"VALUES ('job{n}', '示例', '示例', '{state}', '{code}', '{added}', {'NULL' if state == 'pending' else at[2]}, {at[0]}, {at[1]}, {at[2]}); ")
        return out
    wait40 = ("pending", "", "{}", None, None, 40)
    for what, rows, want in (
            ("花到上限、写出了 20 条", [("done", "budget", '{"added": 20}', 60, 60, 90)], {"last_done": "h:1", "oldest_wait": None}),
            ("花到上限、一条都没写出来", [("done", "budget", '{"added": 0}', 60, 60, 90)], {"last_done": None, "oldest_wait": None}),
            ("写了几条那一格是坏的", [("done", "budget", '{"added": "坏的"}', 60, 60, 90)], {"last_done": None, "oldest_wait": None}),
            ("没做成的写出过几条也不算", [("failed", "auth", '{"added": 3}', 60, 60, 90)], {"last_done": None, "oldest_wait": None}),
            ("没人接", [wait40], {"last_done": None, "oldest_wait": "h:0.6667"}),
            ("前一单还在做", [("running", "", "{}", None, 1, 90), wait40], {"last_done": None, "oldest_wait": None}),
            ("前一单没动静了", [("running", "", "{}", None, 11, 90), wait40], {"last_done": None, "oldest_wait": "h:0.6667"}),
            ("前一单刚做完", [("done", "", "{}", 6, 6, 90), wait40], {"last_done": "h:0.1", "oldest_wait": "h:0.1"})):
        got = _flow_call(db, "desk", jobs(*rows))["knowledge"]
        for line in _flow_diff(want, {k: got.get(k) for k in want}, now, f"自动起草 {what}: knowledge"):
            fail(line)
        if got.get("waiting") != sum(r[0] == "pending" for r in rows):
            fail(f"自动起草 {what}: 排着几单该照回, 得到 {got}")

    if not bad:
        sql(f"DROP DATABASE {db};", db="postgres")
        print(f"  ✓ 032、033 flow_signals: {len(_FLOW_DESK_WANT) + len(_FLOW_TV_WANT)} 段的键和数逐个对得上; 缺表 / 缺列 / 少授权 8 种各坏各的、只回五位码; "
              "借卡那段恰好三个键, 按规定不给卡的那些次加多少都不变; 改稿对比、自动起草该报的照报、不该报的不报; 只有 service_role 能调, search_path 是空的")
    return bad


def _sql_in(text: str, db: str | None = None) -> str:
    """同 ``sql()``, 走标准输入: 一批稿子的 hash 和向量超过一个命令行参数能放的长度。"""
    r = subprocess.run(_psql(db) + ["-qtA"], input=text, capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"SQL 失败:\n{r.stderr[-3000:]}")
    return r.stdout.strip()


def _check_dedup_excluding(db: str | None, label: str, *, rows: int = 120, dims: int = 6, batches: int = 12) -> int:
    """031: 改稿查重排除旧版, 「在库里比」和「把历史拉回来在 Python 里比」逐篇一样(W-62 期间查重口径不能动)。

    造一个项目: 有重名的、正文一样标题不同的(打平)、标题向量一样的、照抄一段的、只剩一两个 hash 的、
    别的模型产的向量、没有向量的; 其中一部分是存过档的稿(一篇几版, 有的旧版下另有一行发布文字)。再造几十批查重(一次改一篇、一次改几篇夹着新稿、改成照抄别人的、照抄
    这一次要换掉的旧版、正文空的), 每批用同一个 check_drafts 跑两遍, 只差库里有没有 031。比三样:
      ① 重比的每一篇、每一路: 分数、撞了哪一篇、样本量(相似度允许差 1e-6: 库里可能按单精度算);
      ② 整份回执逐项相同;
      ③ 真值: 把旧版那几行真删掉再跑原来那条 deskcore_check_drafts, 四个分数一样。
    另查权限。``rows`` / ``dims`` 调大可以拿真 pgvector 的库、照生产的规模跑一遍。"""
    from deskcore import store as _store
    from tests.fakes import FakeClient as _FakeClient

    bad = 0
    sig = "autowriter.deskcore_check_drafts_excluding(UUID, JSONB, INT)"
    got = [sql(f"SELECT has_function_privilege('{r}', '{sig}', 'EXECUTE');", db=db)
           for r in ("service_role", "anon", "authenticated", "public")]
    if got != ["t", "f", "f", "f"]:
        print(f"  [FAIL] {label}: {sig} 的权限不对(service_role / anon / authenticated / public): {got}")
        bad += 1

    pid, me = "99999999-1111-4111-8111-111111111111", "99999999-2222-4222-8222-222222222222"
    rng = random.Random(20261222)
    model = core.dedup.EMBEDDING_MODEL

    def uid() -> str:
        return str(uuid.UUID(int=rng.getrandbits(128), version=4))

    # ── 造稿子: 几十个「题」, 同题的标题向量相近、正文可能是同一篇改出来的 ──
    def new_topic() -> tuple[list[float], list[str]]:
        return [rng.gauss(0, 1) for _ in range(dims)], [doc(rng, 1) for _ in range(rng.randint(14, 40))]

    topics = [new_topic() for _ in range(max(10, rows // 12))]
    vecs: dict[str, list[float]] = {}

    def title_of(k: int, fresh: bool = False) -> str:
        t = f"第{k}题的第{rng.randint(1000, 9999) if fresh else rng.randint(1, 5)}种标题"
        if t not in vecs:
            twin = next((v for name, v in vecs.items() if name.startswith(f"第{k}题") and rng.random() < 0.15), None)
            spread = rng.choice([0.05, 0.3, 0.5, 0.7])
            vecs[t] = twin or [x + rng.gauss(0, spread) for x in topics[k][0]]
        return t

    def body_of(k: int) -> str:
        own = topics[k][1]
        how = rng.random()
        if how < 0.15:
            return "".join(own)                                    # 一模一样: 打平
        if how < 0.35:
            return "".join(own[:rng.randint(8, len(own))])          # 照抄开头一段: 包含度
        keep = rng.choice([0.0, 0.3, 0.5, 0.6, 0.8])
        return "".join(s if rng.random() < keep else doc(rng, 1) for s in own)

    def fp_row(title: str, body: str, version_id: str | None, at: int) -> dict:
        kind, grams = rng.random(), fp.ngram_hashes(body)
        if version_id is None and rng.random() < 0.12:
            grams = sorted(grams)[:rng.randint(1, 3)]               # 退化行: 只剩一两个 hash, 包含度算出来是 1、样本量不够
        return {"id": uid(), "version_id": version_id, "title": title, "opening_hash": fp.opening_hash(body),
                "ngram_hashes": grams, "title_embedding": vecs[title] if kind > 0.06 else None,
                "embedding_model": (model if kind > 0.25 else "retired-other-model") if kind > 0.06 else None,
                "created_at": f"2026-11-{1 + at % 25:02d}T{at % 3:02d}:00:00+00:00"}

    hist, versions, archived = [], [], []
    while len(hist) < rows:
        k = rng.randrange(len(topics))
        if rng.random() < 0.35:                                     # 存过档的一篇, 一到三版
            if rng.random() < 0.4:                                  # 有的题只有它自己写过: 去掉旧版就没得撞
                k = len(topics)
                topics.append(new_topic())
            item, title, body = uid(), title_of(k), body_of(k)
            names = []
            for n in range(1, rng.randint(1, 3) + 1):
                vid = uid()
                names.append(vid)
                versions.append({"id": vid, "item_id": item, "version_num": n, "created_at": "2026-12-20T00:00:00+00:00",
                                 "items": {"id": item, "user_id": me, "status": "pending", "decision_source": None,
                                           "batch_id": f"b-{item}", "created_at": "2026-12-20T00:00:00+00:00",
                                           "batches": {"project_id": pid}}})
                hist.append(fp_row(title, body + doc(rng, n), vid, len(hist)))
                if rng.random() < 0.3:
                    hist.append(fp_row(title_of(k), body, vid, len(hist)))      # 旧版下的发布文字
            archived.append((k, title, body, names[-1]))
        else:
            hist.append(fp_row(title_of(k), body_of(k), None, len(hist)))

    sql(f"DELETE FROM autowriter.projects WHERE id = '{pid}'; "
        f"INSERT INTO autowriter.projects (id, owner_id, name) VALUES ('{pid}', '{me}', 'dedup-excluding');", db=db)
    cols = "id, version_id, title, opening_hash, ngram_hashes, embedding_model, created_at"
    for start in range(0, len(hist), 100):
        chunk = json.dumps([{**r, "title_embedding": json.dumps(r["title_embedding"]) if r["title_embedding"] else None}
                            for r in hist[start:start + 100]], ensure_ascii=False)
        _sql_in(f"INSERT INTO autowriter.draft_fingerprints (project_id, {cols}, title_embedding) "
                f"SELECT '{pid}', {cols}, title_embedding::extensions.vector FROM jsonb_to_recordset($j${chunk}$j$) AS t("
                "id uuid, version_id uuid, title text, opening_hash text, ngram_hashes text[], embedding_model text, "
                "created_at timestamptz, title_embedding text);", db)
    # 假库里的行从真库读回来: 向量的写法、时间的写法和 PostgREST 回的一样
    stored = json.loads(_sql_in(
        f"SELECT json_agg(t) FROM (SELECT project_id, user_id, opening, angle_key, {cols}, title_embedding::text "
        f"FROM autowriter.draft_fingerprints WHERE project_id = '{pid}') t;", db))

    def rpc(fn: str):
        return lambda a: json.loads(_sql_in(
            f"SELECT coalesce(json_agg(t ORDER BY t.idx), '[]') FROM autowriter.{fn}('{pid}', "
            f"$j${json.dumps(a['_rows'], ensure_ascii=False)}$j$::jsonb, {a['_contain_min_sample']}) t;", db))

    c = _FakeClient(rows={"projects": [{"id": pid, "name": "dedup-excluding", "brand": "x", "owner_id": me}],
                          "versions": versions, "draft_fingerprints": stored})
    c.rpc_impl["deskcore_check_drafts"] = rpc("deskcore_check_drafts")

    # ── 造查重: 改稿 + 新稿 ──
    def revision(k: int, title: str, body: str, vid: str) -> dict:
        how = rng.random()
        if how < 0.45:
            new = body + doc(rng, 1)                                # 小改: 最像的就是旧版
        elif how < 0.7:
            new = body_of(k)                                        # 改成和同题的别的稿子像
        elif how < 0.8:
            new = rng.choice(archived)[2]                           # 照抄别的存档稿(可能这一次也要换掉)
        elif how < 0.85:
            new = ""                                                # 存档不收: 旧版照旧算
        else:
            new = doc(rng, 12)
        return {"title": title if rng.random() < 0.5 else title_of(k, fresh=True), "body": new, "replaces_version_id": vid}

    seen = {"drafts": 0, "rechecked": 0, "status": set()}
    raw_diffs, truth_diffs, diffs = [], [], []
    real_recheck, real_available, real_embed = core._recheck_in_db, core.dedup.embeddings_available, core.dedup.embed_texts

    def compared(client, project_id, redo, own_ids, grams, new_vecs):
        """① 和 ③: 真去库里比一遍, 顺手拿 Python 逐行比、拿「真删掉再查」各算一遍。"""
        out = real_recheck(client, project_id, redo, own_ids, grams, new_vecs)
        if out is None:
            return None
        prepped = core._sketch_rows(_store.fingerprints(client, project_id)[0])
        asked = []
        for i, h in out.items():
            vec = core._vec_at(new_vecs, i) if "title" in redo[i] else None
            want = core._best_hits([x for x in prepped if str(x[0]["id"]) not in own_ids[i]], "", grams[i], vec)
            seen["rechecked"] += 1
            if ("title" in redo[i] and (abs(h.sim - want.sim) > 1e-6 or h.sim_title != want.sim_title)
                    or redo[i] & {"ngram", "contain"}
                    and (abs(h.jac - want.jac) > 1e-12 or abs(h.contain - want.contain) > 1e-12
                         or (h.j_title, h.contain_title, h.contain_sample)
                         != (want.j_title, want.contain_title, want.contain_sample))):
                raw_diffs.append((sorted(redo[i]), h, want))
            gone = ",".join(f"'{x}'" for x in sorted(own_ids[i]))
            row = json.dumps([{"opening_hash": None, "ngram_hashes": sorted(grams[i]),
                               "title_embedding": json.dumps(vec) if vec else None,
                               "embedding_model": model if vec else None}])
            asked.append(f"BEGIN; DELETE FROM autowriter.draft_fingerprints WHERE id IN ({gone}); "
                         f"SELECT row_to_json(t) FROM autowriter.deskcore_check_drafts('{pid}', $j${row}$j$::jsonb, "
                         f"{fp.CONTAIN_MIN_SAMPLE}) t; ROLLBACK;")
        for (i, h), line in zip(out.items(), _sql_in("\n".join(asked), db).splitlines(), strict=True):
            truth = json.loads(line)
            if ("title" in redo[i] and abs(h.sim - truth["best_sim"]) > 1e-9
                    or redo[i] & {"ngram", "contain"} and (abs(h.jac - truth["best_j"]) > 1e-12
                                                           or abs(h.contain - truth["best_c"]) > 1e-12)):
                truth_diffs.append((sorted(redo[i]), h, truth))
        return out

    try:
        core.logger.disabled = True                                 # 夹具里故意有没向量的行, 每批都会响一句, 免得刷屏
        core.dedup.embeddings_available = lambda: True
        core.dedup.embed_texts = lambda ts: [vecs.get(t) for t in ts]
        for b in range(batches):
            picked = rng.sample(archived, min(len(archived), 1 if b % 3 == 0 else rng.randint(2, 6)))
            drafts = [revision(*one) for one in picked]
            for _ in range(rng.randint(0, 2)):                      # 夹几篇新稿, 有的照抄这一次要换掉的旧版
                k = rng.randrange(len(topics))
                drafts.append({"title": title_of(k), "body": rng.choice(picked)[2] if rng.random() < 0.5 else body_of(k)})
            rng.shuffle(drafts)
            c.rpc_impl.pop("deskcore_check_drafts_excluding", None)
            before = core.check_drafts(c, pid, drafts, user_id=me)
            c.rpc_impl["deskcore_check_drafts_excluding"] = rpc("deskcore_check_drafts_excluding")
            core._recheck_in_db = compared
            core._reset_title_embedding_cache()
            after = core.check_drafts(c, pid, drafts, user_id=me)
            core._recheck_in_db = real_recheck
            core._reset_title_embedding_cache()
            seen["drafts"] += len(drafts)
            seen["status"] |= {r["status"] for r in after["results"]}
            if before != after:
                diffs.append((before, after))
    finally:
        core.logger.disabled = False
        core._recheck_in_db = real_recheck
        core.dedup.embeddings_available, core.dedup.embed_texts = real_available, real_embed
        core._reset_title_embedding_cache()
        sql(f"DELETE FROM autowriter.projects WHERE id = '{pid}';", db=db)

    for what, found in (("库里比出来的和 Python 逐行比的", raw_diffs), ("和真删掉旧版再查的", truth_diffs),
                        ("整份查重回执", diffs)):
        if found:
            print(f"  [FAIL] {label}: 031 {what}对不上, {len(found)} 处, 头一处: {found[0]}")
            bad += 1
    if seen["rechecked"] < batches or seen["status"] != {"pass", "warn", "reject"}:
        print(f"  [FAIL] {label}: 031 的比对没比到东西(重比 {seen['rechecked']} 篇, 结论 {sorted(seen['status'])}) —— 夹具坏了")
        bad += 1
    if not bad:
        print(f"  ✓ {label}: 031 改稿查重排除旧版, 在库里比和拉回来比逐篇一样({batches} 批 {seen['drafts']} 篇, 其中 "
              f"{seen['rechecked']} 篇次重比过, 历史 {len(hist)} 行; 通过 / 警告 / 拦下都有); 只有 service_role 能调")
    return bad


def _check_card_i_batch_and_dedup_counterexamples(db: str | None, label: str) -> int:
    """Card I (migrations/028 + 查重反例真库核验):
      1. 028 两个批量辅助函数最小权限(service_role 可执行, PUBLIC / anon / authenticated 均不可执行);
      2. 实际向量余弦分支 + 008 模型隔离 + 负余弦钳零: SQL 与 Python dedup.cosine_similarity 逐例一致;
      3. 同标题异正文反例: 无向量时 pass, 有向量时 reject(['title']) —— 证明底稿快照绝不可跳过锁内最终语义查重;
      4. 并发插入较小 UUID v4 反例 + 原地改指纹反例: max(id) 不变时 deskcore_check_drafts / deskcore_commit_fingerprints 均 100% 命中;
      5. 跨项目隔离与 items/versions/batches 外键级联引用核验;
      6. deskcore_consume_angles / deskcore_supersede_snapshots 10 篇批量回执与 Python store 逐篇结果完全一致(含本人优先、转交、同批重 key、超时同版幂等)。
    """
    from deskcore import store as _store
    import dedup as _dedup
    from tests.fakes import FakeClient as _FakeClient

    bad = 0
    # ① 028 函数最小权限核验
    for fn_sig in (
        "autowriter.deskcore_consume_angles(UUID, UUID, JSONB)",
        "autowriter.deskcore_supersede_snapshots(UUID, JSONB)",
    ):
        privs = sql(
            "SELECT string_agg(r || '=' || has_function_privilege(r, '" + fn_sig + "', 'EXECUTE')::text, ',' ORDER BY r) "
            "FROM unnest(array['anon','authenticated','service_role']) r"
            + ", (SELECT has_function_privilege('public', '" + fn_sig + "', 'EXECUTE') AS pub) x;",
            db=db,
        )
        pub_exec = sql(f"SELECT has_function_privilege('public', '{fn_sig}', 'EXECUTE');", db=db)
        if privs != "anon=false,authenticated=false,service_role=true" or pub_exec != "f":
            print(f"  [FAIL] {label}: {fn_sig} 权限不符: {privs!r} public={pub_exec!r}")
            bad += 1

    p_main = "77777777-1111-4111-8111-111111111111"
    p_other = "77777777-2222-4222-8222-222222222222"
    u_me = "88888888-1111-4111-8111-111111111111"
    u_mate = "88888888-2222-4222-8222-222222222222"

    run_sql_text(f"""
        DELETE FROM autowriter.projects WHERE id IN ('{p_main}', '{p_other}');
        INSERT INTO autowriter.projects (id, owner_id, name) VALUES
            ('{p_main}', '{u_me}', 'card-i-main'),
            ('{p_other}', '{u_me}', 'card-i-other');
    """, f"Card I 项目准备({label})", db=db)

    try:
        # ② 实际向量余弦分支 + 模型隔离 + 负余弦钳零 + ③ 同标题异正文反例
        rng = random.Random(20261214)
        body_hist = doc(rng, 45)
        body_disjoint = ("完全不重合的另一套独立汉字序列甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉戌亥" * 8)
        v_hist = [0.6, 0.8, 0.0, 0.0]
        v_same = [0.6, 0.8, 0.0, 0.0]
        v_near = [0.8, 0.6, 0.0, 0.0]      # cos = 0.96
        v_neg = [-0.6, -0.8, 0.0, 0.0]     # cos = -1.0 -> SQL & Py 均钳为 0
        run_sql_text(f"""
            INSERT INTO autowriter.draft_fingerprints
                (project_id, title, opening_hash, ngram_hashes, title_embedding, embedding_model)
            VALUES
                ('{p_main}', '同标题历史稿', 'oh_vec_1', '{pg_array(fp.ngram_hashes(body_hist))}',
                 '{json.dumps(v_hist)}', 'gemini-embedding-001'),
                ('{p_main}', '旧模型噪音稿', 'oh_vec_old', '{{}}',
                 '[0.0, 0.0, 1.0, 0.0]', 'retired-other-model'),
                ('{p_main}', '无模型标记稿', 'oh_vec_null', '{{}}',
                 '[0.0, 0.0, 1.0, 0.0]', NULL),
                ('{p_other}', '跨项目同向量稿', 'oh_vec_cross', '{{}}',
                 '[0.0, 0.0, 1.0, 0.0]', 'gemini-embedding-001');
        """, f"Card I 向量夹具({label})", db=db)

        d_grams = sorted(fp.ngram_hashes(body_disjoint))
        check_rows = json.dumps([
            # idx 0: 同标题异正文, 无向量 -> best_sim=0, pass
            {"opening_hash": fp.opening_hash(body_disjoint), "ngram_hashes": d_grams,
             "title_embedding": None, "embedding_model": None},
            # idx 1: 同标题异正文, 完全同向量 -> best_sim=1.0, reject(['title'])
            {"opening_hash": fp.opening_hash(body_disjoint), "ngram_hashes": d_grams,
             "title_embedding": json.dumps(v_same), "embedding_model": "gemini-embedding-001"},
            # idx 2: 相近向量 cos=0.96 -> 与 Python cosine_similarity 对齐
            {"opening_hash": "oh_none", "ngram_hashes": [],
             "title_embedding": json.dumps(v_near), "embedding_model": "gemini-embedding-001"},
            # idx 3: 全负余弦 -> 钳为 0, sim_title 为空
            {"opening_hash": "oh_none", "ngram_hashes": [],
             "title_embedding": json.dumps(v_neg), "embedding_model": "gemini-embedding-001"},
            # idx 4: 撞向与 v_hist 正交的 [0,0,1,0] —— 旧模型、NULL 模型、跨项目均必须被过滤, best_sim=0
            {"opening_hash": "oh_none", "ngram_hashes": [],
             "title_embedding": "[0.0, 0.0, 1.0, 0.0]", "embedding_model": "gemini-embedding-001"},
        ], ensure_ascii=False)
        vec_out = sql(
            "SELECT idx || '|' || round(best_sim, 6) || '|' || coalesce(sim_title, '-') || '|' || round(best_j, 6) || '|' || open_exact::text "
            f"FROM autowriter.deskcore_check_drafts('{p_main}'::uuid, '{check_rows}'::jsonb, {fp.CONTAIN_MIN_SAMPLE}) ORDER BY idx;",
            db=db,
        ).splitlines()
        parsed_vec = [ln.split("|") for ln in vec_out if ln.strip()]
        py_cos_near = _dedup.cosine_similarity(v_hist, v_near)
        if len(parsed_vec) != 5:
            print(f"  [FAIL] {label}: 向量分支返回行数异常: {parsed_vec}")
            bad += 1
        else:
            s0 = float(parsed_vec[0][1])
            s1 = float(parsed_vec[1][1])
            s2 = float(parsed_vec[2][1])
            s3 = float(parsed_vec[3][1])
            s4 = float(parsed_vec[4][1])
            v_no_emb = fp.deciding_signals(s0, parsed_vec[0][4] in ("t", "true"), float(parsed_vec[0][3]), 0.0, 0)
            v_with_emb = fp.deciding_signals(s1, parsed_vec[1][4] in ("t", "true"), float(parsed_vec[1][3]), 0.0, 0)
            if not (s0 == 0.0 and v_no_emb[0] == "pass"
                    and abs(s1 - 1.0) < 1e-5 and parsed_vec[1][2] == "同标题历史稿" and v_with_emb[0] == "reject" and v_with_emb[2] == ["title"]
                    and abs(s2 - py_cos_near) < 1e-5 and parsed_vec[2][2] == "同标题历史稿"
                    and s3 == 0.0 and parsed_vec[3][2] == "-"
                    and s4 == 0.0 and parsed_vec[4][2] == "-"):
                print(f"  [FAIL] {label}: 实际向量分支或同标题异正文反例对不上: {parsed_vec}, py_near={py_cos_near}")
                bad += 1

        # ④ 并发插入较小 UUID v4 反例 + 原地改指纹反例
        sql(f"DELETE FROM autowriter.draft_fingerprints WHERE project_id='{p_main}';", db=db)
        big_uuid = "ffffffff-ffff-4fff-8fff-ffffffffffff"
        small_uuid = "00000000-0000-4000-8000-000000000001"
        body_old = doc(rng, 40)
        body_race = doc(rng, 42)
        body_mutated = doc(rng, 44)
        run_sql_text(f"""
            INSERT INTO autowriter.draft_fingerprints (id, project_id, title, opening_hash, ngram_hashes)
            VALUES ('{big_uuid}', '{p_main}', '早先大UUID稿', 'oh_big', '{pg_array(fp.ngram_hashes(body_old))}');
            -- 后插入的一行随机分配到更小的 UUID v4, max(id::text) 仍等于 big_uuid
            INSERT INTO autowriter.draft_fingerprints (id, project_id, title, opening_hash, ngram_hashes)
            VALUES ('{small_uuid}', '{p_main}', '并发小UUID稿', 'oh_small', '{pg_array(fp.ngram_hashes(body_race))}');
        """, f"Card I 小UUID夹具({label})", db=db)
        max_id = sql(f"SELECT max(id::text) FROM autowriter.draft_fingerprints WHERE project_id='{p_main}';", db=db)
        race_payload = json.dumps([{
            "title": "撞上并发小UUID的新稿", "opening": "x", "opening_hash": "oh_new_1",
            "ngram_hashes": sorted(fp.ngram_hashes(body_race)),
            "title_embedding": None, "version_id": "", "angle_key": "",
        }], ensure_ascii=False)
        race_commit = sql(
            "SELECT status || '|' || coalesce(collided_with, '-') FROM "
            f"autowriter.deskcore_commit_fingerprints('{p_main}'::uuid, '{race_payload}'::jsonb, '{u_me}'::uuid, "
            f"{fp.NGRAM_JACCARD_HARD}, {fp.NGRAM_CONTAIN_HARD}, {fp.CONTAIN_MIN_SAMPLE});",
            db=db,
        )
        if max_id != big_uuid or race_commit != "rejected|并发小UUID稿":
            print(f"  [FAIL] {label}: 并发较小 UUID v4 反例未拦住: max_id={max_id} res={race_commit!r}")
            bad += 1

        # 原地改指纹(id 不变, UPDATE 现有行的 ngram_hashes / opening_hash)
        run_sql_text(f"""
            UPDATE autowriter.draft_fingerprints
               SET opening_hash = 'oh_mutated',
                   ngram_hashes = '{pg_array(fp.ngram_hashes(body_mutated))}'
             WHERE id = '{big_uuid}';
        """, f"Card I 原地改指纹({label})", db=db)
        mut_payload = json.dumps([{
            "title": "撞上原地更新指纹的新稿", "opening": "y", "opening_hash": "oh_mutated",
            "ngram_hashes": [], "title_embedding": None, "version_id": "", "angle_key": "",
        }], ensure_ascii=False)
        mut_commit = sql(
            "SELECT status || '|' || coalesce(collided_with, '-') FROM "
            f"autowriter.deskcore_commit_fingerprints('{p_main}'::uuid, '{mut_payload}'::jsonb, '{u_me}'::uuid, "
            f"{fp.NGRAM_JACCARD_HARD}, {fp.NGRAM_CONTAIN_HARD}, {fp.CONTAIN_MIN_SAMPLE});",
            db=db,
        )
        if mut_commit != "rejected|早先大UUID稿":
            print(f"  [FAIL] {label}: 原地修改指纹后未拦住: {mut_commit!r}")
            bad += 1

        # ⑤ batches → items → versions 引用与项目级联核验 + ⑥ 028 两个批量 RPC 与 Python store 10 篇逐项比对
        p_cascade = "77777777-3333-4333-8333-333333333333"
        b_cascade = "77777777-3333-4333-8333-333333333334"
        i_cascade = "77777777-3333-4333-8333-333333333335"
        v_cascade = "77777777-3333-4333-8333-333333333336"
        run_sql_text(f"""
            DELETE FROM autowriter.projects WHERE id = '{p_cascade}';
            INSERT INTO autowriter.projects (id, owner_id, name) VALUES ('{p_cascade}', '{u_me}', 'cascade-test');
            INSERT INTO autowriter.batches (id, project_id, user_id, tactic) VALUES ('{b_cascade}', '{p_cascade}', '{u_me}', '');
            INSERT INTO autowriter.items (id, batch_id, user_id, status, best_version_id)
            VALUES ('{i_cascade}', '{b_cascade}', '{u_me}', 'pending', '{v_cascade}');
            INSERT INTO autowriter.versions (id, item_id, version_num, ai_engine, title, body)
            VALUES ('{v_cascade}', '{i_cascade}', 1, 'deskcore', 't', 'b');
            DELETE FROM autowriter.projects WHERE id = '{p_cascade}';
        """, f"Card I 引用级联({label})", db=db)
        rem_ver = sql(f"SELECT count(*) FROM autowriter.versions WHERE id = '{v_cascade}';", db=db)
        if rem_ver != "0":
            print(f"  [FAIL] {label}: 删除项目后 versions 未经 batches→items 外键级联清理: {rem_ver}")
            bad += 1

        # ⑥ 10 项混合场景比对 deskcore_consume_angles vs Python store.consume_angle:
        #   0..5: 既有队友更早抽的行(P), 又有本人较晚抽的行(T/Q) → 必须优先销本人行!
        #   6:    只有队友抽的行(J) → 坐标转交, 销队友最早行
        #   7, 8: 同一个 key(只有 1 张未销牌 P) → 第 7 篇销成, 第 8 篇回 consumed=false
        #   9:    台账不存在的 key → 回 consumed=false
        ledger_seed: list[dict] = []
        for k in range(6):
            akey = f"{(900 + k):020x}"
            ledger_seed.append({
                "id": f"90000000-0000-4000-8000-0000000000{k:02d}",
                "project_id": p_main, "angle_key": akey, "drawn_by": u_mate,
                "drawn_at": f"2026-12-01T00:{k:02d}:00+00:00",
                "dims": {"_draw": {"ly": "P"}}, "consumed_version_id": None, "consumed_at": None,
            })
            ledger_seed.append({
                "id": f"90000000-0000-4000-8000-0000000001{k:02d}",
                "project_id": p_main, "angle_key": akey, "drawn_by": u_me,
                "drawn_at": f"2026-12-05T00:{k:02d}:00+00:00",
                "dims": {"_draw": {"ly": "T" if k % 2 == 0 else "Q"}}, "consumed_version_id": None, "consumed_at": None,
            })
        ledger_seed.append({
            "id": "90000000-0000-4000-8000-000000000206",
            "project_id": p_main, "angle_key": f"{906:020x}", "drawn_by": u_mate,
            "drawn_at": "2026-12-02T00:00:00+00:00",
            "dims": {"_draw": {"ly": "J"}}, "consumed_version_id": None, "consumed_at": None,
        })
        ledger_seed.append({
            "id": "90000000-0000-4000-8000-000000000207",
            "project_id": p_main, "angle_key": f"{907:020x}", "drawn_by": u_me,
            "drawn_at": "2026-12-03T00:00:00+00:00",
            "dims": {"_draw": {"ly": "P"}}, "consumed_version_id": None, "consumed_at": None,
        })
        # 跨项目同名 key: 绝不可被 p_main 销掉
        ledger_seed.append({
            "id": "90000000-0000-4000-8000-000000000299",
            "project_id": p_other, "angle_key": f"{999:020x}", "drawn_by": u_me,
            "drawn_at": "2026-12-01T00:00:00+00:00",
            "dims": {"_draw": {"ly": "T"}}, "consumed_version_id": None, "consumed_at": None,
        })

        ins_lines = []
        for r in ledger_seed:
            ins_lines.append(
                f"('{r['id']}', '{r['project_id']}', '{r['angle_key']}', "
                f"'{json.dumps(r['dims'])}'::jsonb, '{r['drawn_by']}', '{r['drawn_at']}')"
            )
        run_sql_text(
            "INSERT INTO autowriter.angle_ledger (id, project_id, angle_key, dims, drawn_by, drawn_at) VALUES "
            + ",\n".join(ins_lines) + ";",
            f"Card I 台账夹具({label})", db=db,
        )

        req_10 = [
            *[{"idx": k, "angle_key": f"{(900 + k):020x}", "version_id": f"91000000-0000-4000-8000-0000000000{k:02d}"}
              for k in range(6)],
            {"idx": 6, "angle_key": f"{906:020x}", "version_id": "91000000-0000-4000-8000-000000000006"},
            {"idx": 7, "angle_key": f"{907:020x}", "version_id": "91000000-0000-4000-8000-000000000007"},
            {"idx": 8, "angle_key": f"{907:020x}", "version_id": "91000000-0000-4000-8000-000000000008"},
            {"idx": 9, "angle_key": f"{999:020x}", "version_id": "91000000-0000-4000-8000-000000000009"},
        ]

        # Python 逐篇基线参照
        fake_py = _FakeClient(rows={"angle_ledger": [dict(r) for r in ledger_seed]})
        py_expected = []
        for item in req_10:
            hit: dict = {}
            ok = _store.consume_angle(fake_py, p_main, item["angle_key"], item["version_id"], user_id=u_me, row=hit)
            py_expected.append((item["idx"], ok, hit.get("id") if ok else "-", hit.get("layer") or "-"))

        sql_rows = sql(
            "SELECT idx || '|' || consumed::text || '|' || coalesce(ledger_id::text, '-') || '|' || coalesce(layer, '-') "
            f"FROM autowriter.deskcore_consume_angles('{p_main}'::uuid, '{u_me}'::uuid, '{json.dumps(req_10)}'::jsonb) "
            "ORDER BY idx;",
            db=db,
        ).splitlines()
        sql_got = [
            (int(p[0]), p[1] in ("t", "true"), p[2], p[3])
            for p in (ln.split("|") for ln in sql_rows if ln.strip())
        ]
        if sql_got != py_expected:
            print(f"  [FAIL] {label}: deskcore_consume_angles 与 Python 逐篇结果不一致:\n    SQL={sql_got}\n     Py={py_expected}")
            bad += 1

        # 超时重试幂等: 对 idx=0 同一个 (project_id, angle_key, version_id) 重放, 应返回原台账行且不误销队友未销行!
        retry_one = json.dumps([req_10[0]])
        retry_res = sql(
            "SELECT consumed::text || '|' || coalesce(ledger_id::text, '-') || '|' || reused_same_version::text "
            f"FROM autowriter.deskcore_consume_angles('{p_main}'::uuid, '{u_me}'::uuid, '{retry_one}'::jsonb);",
            db=db,
        )
        mate_still_open = sql(
            "SELECT consumed_version_id IS NULL FROM autowriter.angle_ledger WHERE id = '90000000-0000-4000-8000-000000000000';",
            db=db,
        )
        cross_still_open = sql(
            "SELECT consumed_version_id IS NULL FROM autowriter.angle_ledger WHERE id = '90000000-0000-4000-8000-000000000299';",
            db=db,
        )
        if retry_res != "true|90000000-0000-4000-8000-000000000100|true" or mate_still_open != "t" or cross_still_open != "t":
            print(f"  [FAIL] {label}: 超时重试幂等或跨项目隔离失守: retry={retry_res!r} mate_open={mate_still_open} cross_open={cross_still_open}")
            bad += 1

        # deskcore_supersede_snapshots 10 项批量回执与 Python store 比对(含同一 text_fp 两行底稿、已转正底稿不覆盖、跨项目不碰)
        cid = "92000000-0000-4000-8000-000000000001"
        snap_values = []
        for k in range(10):
            snap_values.append(f"('{p_main}', '{u_me}', '{cid}', 'fp_card_i_{k:02d}', NULL, NULL)")
            if k == 0:
                snap_values.append(f"('{p_main}', '{u_me}', '{cid}', 'fp_card_i_{k:02d}', NULL, NULL)")
        # 已转正过的一行 + 跨项目的一行: 均不得被改写
        old_vid = "93000000-0000-4000-8000-000000000099"
        snap_values.append(f"('{p_main}', '{u_me}', '{cid}', 'fp_card_i_01', '{old_vid}', '2026-12-01T00:00:00+00:00')")
        snap_values.append(f"('{p_other}', '{u_me}', '{cid}', 'fp_card_i_02', NULL, NULL)")
        run_sql_text(
            "INSERT INTO autowriter.draft_snapshots (project_id, user_id, check_id, text_fp, version_id, promoted_at) VALUES "
            + ",\n".join(snap_values) + ";",
            f"Card I 底稿夹具({label})", db=db,
        )
        pairs_10 = [
            {"text_fp": f"fp_card_i_{k:02d}", "version_id": f"94000000-0000-4000-8000-0000000000{k:02d}"}
            for k in range(10)
        ]
        sup_rows = sql(
            "SELECT text_fp || '|' || updated_count::text "
            f"FROM autowriter.deskcore_supersede_snapshots('{p_main}'::uuid, '{json.dumps(pairs_10)}'::jsonb) "
            "ORDER BY text_fp;",
            db=db,
        ).splitlines()
        sup_map = {ln.split("|")[0]: int(ln.split("|")[1]) for ln in sup_rows if ln.strip()}
        kept_old = sql(
            f"SELECT count(*) FROM autowriter.draft_snapshots WHERE project_id='{p_main}' AND version_id='{old_vid}';",
            db=db,
        )
        other_unpromoted = sql(
            f"SELECT count(*) FROM autowriter.draft_snapshots WHERE project_id='{p_other}' AND promoted_at IS NULL;",
            db=db,
        )
        want_sup = {f"fp_card_i_{k:02d}": (2 if k == 0 else 1) for k in range(10)}
        if sup_map != want_sup or kept_old != "1" or other_unpromoted != "1":
            print(f"  [FAIL] {label}: deskcore_supersede_snapshots 结果不符: got={sup_map} kept_old={kept_old} other={other_unpromoted}")
            bad += 1

    finally:
        run_sql_text(f"DELETE FROM autowriter.projects WHERE id IN ('{p_main}', '{p_other}');",
                     f"Card I 清理({label})", db=db)

    if not bad:
        print(f"  ✓ {label}: Card I 实际向量分支、同标题异正文、并发较小 UUID v4、原地改指纹、跨项目引用级联及 028 批量 RPC 与 Python 逐篇一致")
    return bad


if __name__ == "__main__":
    # 本地跑法(需要 postgresql-16 客户端与服务端):
    #   B=/tmp/awpg && rm -rf $B && mkdir -p $B
    #   initdb -D $B/data -A trust -U postgres
    #   pg_ctl -D $B/data -o "-k $B -p 55432 -c listen_addresses=" -l $B/pg.log start
    #   python tests/sql_parity_check.py $B 55432
    sys.exit(main())
