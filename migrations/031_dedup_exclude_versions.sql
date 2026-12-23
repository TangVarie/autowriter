-- ══════════════════════════════════════════════════════════════════════
-- 031 · 查重时排除指定的旧版, 在库里比(2026-12-22)
--
-- 为什么
-- ──────
-- 改稿查重(check_drafts 带 replaces_version_id)不许拿这篇和它自己存过档的旧版比。库里那条
-- deskcore_check_drafts 每一路只回最像的那一条的标题, 点不了名说哪几行不算 —— 于是命中的是旧版时(改稿几乎总是),
-- 写作台把整个项目的历史指纹拉回来(每条 400 个 hash + 768 维向量, 千条的项目十几 MB), 去掉旧版那几行再逐条比一遍。
--
-- 这次做什么
-- ──────────
-- 加一个新函数 autowriter.deskcore_check_drafts_excluding: 每篇带一份「这几行不比」(exclude_ids, 指纹行的 id),
-- 四字串(Jaccard / 包含度)和标题语义两路在库里比完, 每篇只回一行。写作台只在上面那一步用它(改稿、且命中的可能是旧版
-- 的那几篇); 查重的第一步仍是原来那条 deskcore_check_drafts, 开头精确撞车那一路也照旧。
--
-- 算法照抄 migrations/019 的 deskcore_check_drafts, 只有三处不同(tests/test_dedup_exclude_versions.py 反着换回去核):
--   · 多一个 exclude_ids 的条件, 放在读 cand 的那一层(取候选仍先走四字串的 GIN 索引)和标题那一路的 WHERE 里;
--   · 分数打平时取最近存的那条(created_at、id 倒序)。原函数按标题排; 这里要替换的是 Python 那一步, 它从新到旧
--     逐条比、严格大于才换, 照它的规矩, 报出来的「撞了哪一篇」才一篇不差;
--   · 不算开头那一路(写作台按开头哈希点查, 本来就只取几行)。
-- 判定公式、阈值、样本量的闸都没动。原来的 deskcore_check_drafts / deskcore_commit_fingerprints 一个字没碰, 新稿查重、
-- 存档那条路不受影响。
--
-- 结果和原来一样: 同一批稿子走「拉回来比」和「在库里比」, 每篇的结论、是哪一路判的、撞了哪一篇逐条相同
-- (tests/sql_parity_check.py 在真 PostgreSQL 上逐篇比)。两处说清楚:
--   · 标题相似度: 库里(pgvector)按单精度累加, Python 按双精度, 同一对能差 1e-7 上下 —— 新稿查重本来就是库里这个数;
--   · 一个项目的历史指纹超过 4000 条时, 原来那条路只比最近的 4000 条(并跟写手说一声), 这里比全量。
--     2026-12 最大的项目约 1,300 条, 眼下两边一样。
--
-- 权限与先后
-- ──────────
-- · SECURITY INVOKER, 只授 service_role; 只读, 不碰数据, 不建索引, 不锁表。
-- · 可降级, 先于或后于部署都行: 函数不在时写作台自动走原来那条路(拉回来比), 结果一样、只是慢;
--   跑完之后下一次改稿查重自动用上, 不用重新部署。
-- · 用函数属主跑(SQL Editor 的 postgres)。幂等: CREATE OR REPLACE + REVOKE / GRANT。
--   ⚠️ 同样一块也进了 000_baseline.sql(逐字节相同, tests/test_baseline_parity.py 守着)。
-- · ⚠️ 以后改 deskcore_check_drafts 的算法, 这一条要跟着改(上面那份测试会红)。
--
-- 跑完核(应当一行: enable_seqscan=off 在里面、service_role 是 t、anon 是 f):
--   select p.proconfig, has_function_privilege('service_role', p.oid, 'EXECUTE') as service_role,
--          has_function_privilege('anon', p.oid, 'EXECUTE') as anon
--     from pg_proc p join pg_namespace n on n.oid = p.pronamespace
--    where n.nspname = 'autowriter' and p.proname = 'deskcore_check_drafts_excluding';
--
-- 回滚(写作台下一次调用就自己退回原来那条路, 不用重新部署):
--   drop function if exists autowriter.deskcore_check_drafts_excluding(uuid, jsonb, integer);
-- ══════════════════════════════════════════════════════════════════════

BEGIN;

SET LOCAL search_path TO autowriter, extensions, public;

CREATE OR REPLACE FUNCTION autowriter.deskcore_check_drafts_excluding(
    _project_id UUID,
    -- [{ngram_hashes, title_embedding, embedding_model, exclude_ids}, ...]
    -- 哪一路不用比就传空: ngram_hashes 空数组 / title_embedding null, 那一路直接跳过。
    -- exclude_ids = 这一篇不比的指纹行(draft_fingerprints.id)。
    _rows       JSONB,
    -- 包含度那一路的有效样本量下限, 由 Python 侧传下来(fingerprint.CONTAIN_MIN_SAMPLE)。不给默认值。
    _contain_min_sample INT
)
RETURNS TABLE(
    idx          INT,
    best_sim     NUMERIC,   -- 标题语义余弦的最大值; 没有可比向量时 0
    sim_title    TEXT,
    best_j       NUMERIC,   -- 正文四字串 Jaccard 的最大值(bottom-k 无偏估计)
    j_title      TEXT,
    best_c       NUMERIC,   -- 正文四字串包含度的最大值(审计 COR-014)
    c_title      TEXT,
    c_sample     INT        -- 上面那次估计的有效样本量; 太小则调用方不采信
)
LANGUAGE plpgsql
STABLE
SET search_path = pg_catalog, extensions   -- ::vector 需要 extensions
SET enable_seqscan = off                   -- 同 023: 不走全表顺序扫描, 不然一篇要几秒
AS $$
DECLARE
    r      JSONB;
    i      INT := -1;
    ng     TEXT[];
    ng_max TEXT;
    ex     UUID[];
    v      vector;
    _model TEXT;
BEGIN
    FOR r IN SELECT * FROM jsonb_array_elements(_rows) LOOP
        i := i + 1;
        idx := i;
        best_sim := 0; sim_title := NULL;
        best_j := 0;   j_title := NULL;
        best_c := 0;   c_title := NULL;  c_sample := 0;

        SELECT COALESCE(array_agg(x::uuid), '{}') INTO ex
          FROM jsonb_array_elements_text(COALESCE(r->'exclude_ids','[]'::jsonb)) x;
        SELECT COALESCE(array_agg(x), '{}') INTO ng
          FROM jsonb_array_elements_text(COALESCE(r->'ngram_hashes','[]'::jsonb)) x;
        ng_max := (SELECT max(x) FROM unnest(ng) x);
        v := CASE
                WHEN r->'title_embedding' IS NULL
                  OR jsonb_typeof(r->'title_embedding') = 'null'
                THEN NULL
                ELSE (r->>'title_embedding')::vector
             END;
        _model := NULLIF(r->>'embedding_model', '');

        -- ① 正文四字串: Jaccard 与包含度**同一次扫描**算完, 各取各的最佳命中。
        --    GIN 的 && 先粗筛 —— 没有交集的行两个指标都是 0, 不可能成为最大值。
        IF ng_max IS NOT NULL THEN
            -- 写法和里面每一步为什么这么写见 deskcore_check_drafts(migrations/019):
            -- MATERIALIZED 与 (SELECT ng) 缺一不可。排除旧版放在读 cand 的那一层。
            WITH cand AS MATERIALIZED (
                SELECT f.title, f.ngram_hashes AS hs, f.project_id AS pid,
                       f.id, f.created_at
                  FROM autowriter.draft_fingerprints f
                 WHERE f.ngram_hashes && (SELECT ng)
            ),
            metrics AS (
                SELECT c.title, c.id, c.created_at,
                       m.inter::numeric   AS inter,
                       m.uni::numeric     AS uni,
                       m.smaller::numeric AS smaller
                  FROM cand c
                  -- t = min(两个 sketch 各自的最大值)。定长十六进制,
                  -- 字典序即数值序。
                  CROSS JOIN LATERAL (
                      SELECT LEAST(ng_max,
                                   (SELECT max(x) FROM unnest(c.hs) x)) AS t
                  ) tt
                  CROSS JOIN LATERAL (
                      SELECT count(*) FILTER (WHERE g.in_a AND g.in_b) AS inter,
                             count(*)                                  AS uni,
                             LEAST(count(*) FILTER (WHERE g.in_a),
                                   count(*) FILTER (WHERE g.in_b))     AS smaller
                        FROM (
                            SELECT z.h,
                                   bool_or(z.src = 'a') AS in_a,
                                   bool_or(z.src = 'b') AS in_b
                              FROM (SELECT x AS h, 'a' AS src
                                      FROM unnest(ng) x WHERE x <= tt.t
                                    UNION ALL
                                    SELECT y, 'b'
                                      FROM unnest(c.hs) y WHERE y <= tt.t) z
                             GROUP BY z.h
                        ) g
                  ) m
                 WHERE c.pid = _project_id
                   AND array_length(c.hs, 1) IS NOT NULL
                   AND NOT (c.id = ANY (ex))
            ),
            -- 分数打平取最近存的那条(created_at、id 倒序), 与 Python 逐行比时一样。
            jbest AS (
                SELECT x.title, x.j FROM (
                    SELECT m.title, m.id, m.created_at, m.inter / NULLIF(m.uni, 0) AS j
                      FROM metrics m WHERE m.uni >= _contain_min_sample
                ) x WHERE x.j IS NOT NULL
                  ORDER BY x.j DESC, x.created_at DESC, x.id DESC LIMIT 1
            ),
            -- 样本量先过闸再取最大, 不能反过来(理由见 migrations/005)。
            cbest AS (
                SELECT x.title, x.c, x.smaller FROM (
                    SELECT m.title, m.id, m.created_at,
                           m.inter / NULLIF(m.smaller, 0) AS c,
                           m.smaller::int AS smaller
                      FROM metrics m
                ) x WHERE x.c IS NOT NULL AND x.smaller >= _contain_min_sample
                  ORDER BY x.c DESC, x.created_at DESC, x.id DESC LIMIT 1
            )
            SELECT (SELECT b.j FROM jbest b), (SELECT b.title FROM jbest b),
                   (SELECT b.c FROM cbest b), (SELECT b.title FROM cbest b),
                   (SELECT b.smaller FROM cbest b)
              INTO best_j, j_title, best_c, c_title, c_sample;
            best_j := COALESCE(best_j, 0);
            best_c := COALESCE(best_c, 0);
            c_sample := COALESCE(c_sample, 0);
        END IF;

        -- ② 标题语义余弦。见 migrations/004 的文件头: ORDER BY 的是别名 sim,
        --    不是距离算子 —— 刻意绕开 ivfflat 的近似最近邻。
        IF v IS NOT NULL THEN
            SELECT t.title, t.sim INTO sim_title, best_sim
              FROM (
                SELECT f.title, f.id, f.created_at, 1 - (f.title_embedding <=> v) AS sim
                  FROM autowriter.draft_fingerprints f
                 WHERE f.project_id = _project_id
                   AND f.title_embedding IS NOT NULL
                   AND NOT (f.id = ANY (ex))
                   -- 只比同一个模型产的向量(migrations/008); embedding_model 为 NULL 的行一起排除。
                   AND (_model IS NULL OR f.embedding_model = _model)
              ) t
             ORDER BY t.sim DESC, t.created_at DESC, t.id DESC
             LIMIT 1;
            -- 全负分时报 0, 同 deskcore_check_drafts。
            IF best_sim IS NULL OR best_sim <= 0 THEN
                best_sim := 0; sim_title := NULL;
            END IF;
        END IF;

        RETURN NEXT;
    END LOOP;
END;
$$;

REVOKE ALL ON FUNCTION autowriter.deskcore_check_drafts_excluding(UUID, JSONB, INT) FROM PUBLIC;
REVOKE ALL ON FUNCTION autowriter.deskcore_check_drafts_excluding(UUID, JSONB, INT) FROM anon;
REVOKE ALL ON FUNCTION autowriter.deskcore_check_drafts_excluding(UUID, JSONB, INT) FROM authenticated;
GRANT EXECUTE ON FUNCTION autowriter.deskcore_check_drafts_excluding(UUID, JSONB, INT) TO service_role;

COMMIT;
