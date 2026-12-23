"""migrations/031: 改稿查重时点名排除旧版的那个函数, 算法不许和 deskcore_check_drafts 漂开(2026-12-22, docs/deskcore.md §3.63)。

031 的 ``deskcore_check_drafts_excluding`` 是照 019 的 ``deskcore_check_drafts`` 抄的, 两条函数各算各的: 以后谁只改了其中一条,
改稿和新稿就按两套口径查重, 而且哪边都不报错。这里把 031 相对 019 的改动一条条反着换回去, 剩下的必须逐字相同 —— 改了 019 那条
(或基线里的)没跟着改这条, 或者反过来, 都会红。另外钉: 迁移只加这一个函数, 不碰原来那两个; 开关、授权写全。
真库上算出来的结果和 Python 那条路逐篇一样, 由 ``tests/sql_parity_check.py`` 比。纯文本, 不需要数据库。
"""

from __future__ import annotations

import re

from tests.test_dedup_gin_first import MIGRATIONS, _block, _code

M031 = "031_dedup_exclude_versions.sql"
FN = "deskcore_check_drafts_excluding"

# 031 的代码(剥注释、压空白)→ 换回 019 的写法。(031 里的, 019 里的, 出现几次)
_REVERT = [
    ("deskcore_check_drafts_excluding(", "deskcore_check_drafts(", 1),
    ("_contain_min_sample INT )", "_contain_min_sample INT DEFAULT 15 )", 1),
    ("j_title TEXT, best_c NUMERIC", "j_title TEXT, open_exact BOOLEAN, open_title TEXT, best_c NUMERIC", 1),
    ("SET search_path = pg_catalog, extensions SET enable_seqscan = off AS",
     "SET search_path = pg_catalog, extensions AS", 1),
    # 排除旧版
    ("ex UUID[];", "oh TEXT;", 1),
    ("SELECT COALESCE(array_agg(x::uuid), '{}') INTO ex FROM jsonb_array_elements_text(COALESCE(r->'exclude_ids',"
     "'[]'::jsonb)) x;", "open_exact := FALSE; open_title := NULL; oh := NULLIF(r->>'opening_hash', '');", 1),
    (" AND NOT (c.id = ANY (ex))", "", 1),
    (" AND NOT (f.id = ANY (ex))", "", 1),
    # 打平取最近存的
    ("f.project_id AS pid, f.id, f.created_at FROM", "f.project_id AS pid FROM", 1),
    ("SELECT c.title, c.id, c.created_at,", "SELECT c.title,", 1),
    ("SELECT m.title, m.id, m.created_at,", "SELECT m.title,", 2),
    ("SELECT f.title, f.id, f.created_at,", "SELECT f.title,", 1),
    ("x.created_at DESC, x.id DESC", "x.title", 2),
    ("t.created_at DESC, t.id DESC", "t.title", 1),
]
_OPENING = ("IF oh IS NOT NULL THEN SELECT f.title INTO open_title FROM autowriter.draft_fingerprints f "
            "WHERE f.project_id = _project_id AND f.opening_hash = oh LIMIT 1; open_exact := open_title IS NOT NULL; END IF; ")


def test_the_algorithm_is_the_019_one_plus_the_listed_differences():
    code = _code(_block(M031, FN))
    for new, old, n in _REVERT:
        assert code.count(new) == n, (code.count(new), new)
        code = code.replace(new, old)
    original = _code(_block("000_baseline.sql", "deskcore_check_drafts"))
    assert original.count(_OPENING) == 1
    assert code == original.replace(_OPENING, "")


def test_the_migration_only_adds_this_one_function():
    text = _code((MIGRATIONS / M031).read_text(encoding="utf-8"))
    outside = text.replace(_code(_block(M031, FN)), "")
    sig = f"autowriter.{FN}(UUID, JSONB, INT)"
    assert outside.split() == (
        "BEGIN; SET LOCAL search_path TO autowriter, extensions, public; "
        f"REVOKE ALL ON FUNCTION {sig} FROM PUBLIC; REVOKE ALL ON FUNCTION {sig} FROM anon; "
        f"REVOKE ALL ON FUNCTION {sig} FROM authenticated; GRANT EXECUTE ON FUNCTION {sig} TO service_role; COMMIT;"
    ).split()
    body = _code(_block(M031, FN))
    assert not re.search(r"\b(INSERT|UPDATE|DELETE|TRUNCATE|EXECUTE|SECURITY DEFINER)\b", body), "只读、不提权"
    assert "SET enable_seqscan = off" in body.split("AS $$")[0], "开关写在函数头里, 重建时丢不了(migrations/023)"


def test_the_rollback_in_the_header_drops_exactly_this_signature():
    text = (MIGRATIONS / M031).read_text(encoding="utf-8")
    assert f"drop function if exists autowriter.{FN}(uuid, jsonb, integer);" in text
