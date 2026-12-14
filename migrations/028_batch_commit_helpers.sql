-- ══════════════════════════════════════════════════════════════════════
-- 028 · 存稿小批写入辅助 RPC: 角度批量销账 + 查重底稿批量转正标记(2026-12-14, Card I)
--
-- 为什么
-- ──────
-- score_drafts / commit_drafts 入库段对 N 篇新稿原先在建档、角度销账、底稿转正三段共发出
-- 1 + 6N 次数据库请求(10 篇 = 61 趟):
--   · 建档(batches 1 + items N + versions N + items.best_version_id 更新 N = 31 趟)
--   · 角度销账(逐篇 select + update = 20 趟)
--   · 底稿转正(逐 text_fp update = 10 趟)
-- 建档在应用层改为批量 INSERT items(直接带 best_version_id) + 批量 INSERT versions(3 趟);
-- 角度销账和底稿转正因每条记录的目标 version_id 各不相同, 单条 PostgREST PATCH 无法一次携带
-- 多组 (目标条件 → 不同 version_id), 因此提供以下两个小批 RPC(各 1 趟, 三段合计 3 + 1 + 1 = 5 趟)。
--
-- 关键不变量
-- ──────────
-- 1. 本人角度优先 + 最早未消耗行优先 + 并发防双销:
--    deskcore_consume_angles 按 (drawn_by = _user_id 优先, drawn_at ASC, id ASC) 加
--    FOR UPDATE SKIP LOCKED 逐条锁定并更新单行, 绝不按 (project_id, angle_key) 整组盲改,
--    绝不用 UUID v4 最大值推断新旧。
-- 2. 超时重试幂等:
--    若同项目同 angle_key 下已存在 consumed_version_id = 本次 version_id 的台账行,
--    直接按幂等已销返回(reused_same_version = TRUE), 不再额外消耗第二张未销牌。
-- 3. 逐篇回执与安全降级:
--    两个函数均逐项返回结构化回执; 空数组入参在触表前直接返回 0 行(供 doctor 只读探测)。
--    生产库尚未执行本迁移时, 应用层通过 store.rpc_missing 自动回退到纯 PostgREST 路径,
--    中途异常仅对未完成项回退逐篇执行, 绝不重放已成功条目。
-- 4. 锁内最终语义查重完全不动:
--    本迁移不触碰 deskcore_check_drafts / deskcore_commit_fingerprints 的函数体或
--    migrations/023 的 enable_seqscan = off 配置。
--
-- 权限与幂等
-- ──────────
-- · SECURITY INVOKER, SET search_path = pg_catalog, autowriter;
-- · REVOKE ALL FROM PUBLIC, anon, authenticated; 只 GRANT EXECUTE TO service_role;
-- · CREATE OR REPLACE FUNCTION 幂等可重跑; 000_baseline.sql 同步携带逐字节相同定义。
-- · ⚠️ 生产库执行需负责人单独确认; 代码先于本迁移上线完全安全(自动降级)。
-- ══════════════════════════════════════════════════════════════════════

BEGIN;
SET LOCAL lock_timeout = '3s';

CREATE OR REPLACE FUNCTION autowriter.deskcore_consume_angles(
    _project_id UUID,
    _user_id    UUID,
    _items      JSONB
)
RETURNS TABLE(
    idx                 INT,
    consumed            BOOLEAN,
    ledger_id           UUID,
    layer               TEXT,
    drawn_by            UUID,
    reused_same_version BOOLEAN
)
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, autowriter
AS $$
DECLARE
    entry    JSONB;
    _pos     INT := -1;
    _idx     INT;
    _key     TEXT;
    _vid_raw TEXT;
    _vid     UUID;
    _lid     UUID;
    _ly      TEXT;
    _who     UUID;
    _now     TIMESTAMPTZ := pg_catalog.now();
BEGIN
    IF _items IS NULL
       OR pg_catalog.jsonb_typeof(_items) <> 'array'
       OR pg_catalog.jsonb_array_length(_items) = 0 THEN
        RETURN;
    END IF;

    FOR entry IN SELECT value FROM pg_catalog.jsonb_array_elements(_items) LOOP
        _pos := _pos + 1;
        BEGIN
            _idx := COALESCE((entry->>'idx')::INT, _pos);
        EXCEPTION WHEN invalid_text_representation THEN
            _idx := _pos;
        END;
        _key := NULLIF(entry->>'angle_key', '');
        _vid_raw := NULLIF(entry->>'version_id', '');

        IF _project_id IS NULL OR _key IS NULL OR _vid_raw IS NULL THEN
            idx := _idx;
            consumed := FALSE;
            ledger_id := NULL;
            layer := NULL;
            drawn_by := NULL;
            reused_same_version := FALSE;
            RETURN NEXT;
            CONTINUE;
        END IF;

        BEGIN
            _vid := _vid_raw::UUID;
        EXCEPTION WHEN invalid_text_representation THEN
            idx := _idx;
            consumed := FALSE;
            ledger_id := NULL;
            layer := NULL;
            drawn_by := NULL;
            reused_same_version := FALSE;
            RETURN NEXT;
            CONTINUE;
        END;

        _lid := NULL;
        _ly := NULL;
        _who := NULL;

        -- ① 超时重试幂等: 已销给同一个 version_id 时直接回原台账行, 不重复销第二张牌
        SELECT a.id,
               CASE
                   WHEN pg_catalog.jsonb_typeof(a.dims) = 'object'
                    AND pg_catalog.jsonb_typeof(a.dims->'_draw') = 'object'
                    AND (a.dims->'_draw'->>'ly') IN ('P', 'T', 'Q', 'J')
                   THEN a.dims->'_draw'->>'ly'
                   ELSE NULL
               END,
               a.drawn_by
          INTO _lid, _ly, _who
          FROM autowriter.angle_ledger a
         WHERE a.project_id = _project_id
           AND a.angle_key = _key
           AND a.consumed_version_id = _vid
         ORDER BY a.consumed_at ASC NULLS LAST, a.drawn_at ASC, a.id ASC
         LIMIT 1;

        IF FOUND THEN
            idx := _idx;
            consumed := TRUE;
            ledger_id := _lid;
            layer := _ly;
            drawn_by := _who;
            reused_same_version := TRUE;
            RETURN NEXT;
            CONTINUE;
        END IF;

        -- ② 本人角度优先、按 drawn_at 最早优先(id 仅作同时间戳确定性次序), 行锁跳过并发占用行
        SELECT a.id,
               CASE
                   WHEN pg_catalog.jsonb_typeof(a.dims) = 'object'
                    AND pg_catalog.jsonb_typeof(a.dims->'_draw') = 'object'
                    AND (a.dims->'_draw'->>'ly') IN ('P', 'T', 'Q', 'J')
                   THEN a.dims->'_draw'->>'ly'
                   ELSE NULL
               END,
               a.drawn_by
          INTO _lid, _ly, _who
          FROM autowriter.angle_ledger a
         WHERE a.project_id = _project_id
           AND a.angle_key = _key
           AND a.consumed_version_id IS NULL
         ORDER BY CASE WHEN _user_id IS NOT NULL AND a.drawn_by = _user_id THEN 0 ELSE 1 END,
                  a.drawn_at ASC,
                  a.id ASC
         FOR UPDATE SKIP LOCKED
         LIMIT 1;

        IF NOT FOUND OR _lid IS NULL THEN
            idx := _idx;
            consumed := FALSE;
            ledger_id := NULL;
            layer := NULL;
            drawn_by := NULL;
            reused_same_version := FALSE;
            RETURN NEXT;
            CONTINUE;
        END IF;

        UPDATE autowriter.angle_ledger a
           SET consumed_version_id = _vid,
               consumed_at = _now
         WHERE a.id = _lid
           AND a.consumed_version_id IS NULL;

        IF NOT FOUND THEN
            idx := _idx;
            consumed := FALSE;
            ledger_id := NULL;
            layer := NULL;
            drawn_by := NULL;
            reused_same_version := FALSE;
            RETURN NEXT;
            CONTINUE;
        END IF;

        idx := _idx;
        consumed := TRUE;
        ledger_id := _lid;
        layer := _ly;
        drawn_by := _who;
        reused_same_version := FALSE;
        RETURN NEXT;
    END LOOP;
END;
$$;

REVOKE ALL ON FUNCTION autowriter.deskcore_consume_angles(UUID, UUID, JSONB) FROM PUBLIC;
REVOKE ALL ON FUNCTION autowriter.deskcore_consume_angles(UUID, UUID, JSONB) FROM anon;
REVOKE ALL ON FUNCTION autowriter.deskcore_consume_angles(UUID, UUID, JSONB) FROM authenticated;
GRANT EXECUTE ON FUNCTION autowriter.deskcore_consume_angles(UUID, UUID, JSONB) TO service_role;


CREATE OR REPLACE FUNCTION autowriter.deskcore_supersede_snapshots(
    _project_id UUID,
    _pairs      JSONB
)
RETURNS TABLE(
    text_fp       TEXT,
    updated_count INT
)
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, autowriter
AS $$
DECLARE
    entry    JSONB;
    _fp      TEXT;
    _vid_raw TEXT;
    _vid     UUID;
    _cnt     INT;
    _now     TIMESTAMPTZ := pg_catalog.now();
BEGIN
    IF _pairs IS NULL
       OR pg_catalog.jsonb_typeof(_pairs) <> 'array'
       OR pg_catalog.jsonb_array_length(_pairs) = 0 THEN
        RETURN;
    END IF;

    FOR entry IN SELECT value FROM pg_catalog.jsonb_array_elements(_pairs) LOOP
        _fp := NULLIF(entry->>'text_fp', '');
        _vid_raw := NULLIF(entry->>'version_id', '');
        IF _project_id IS NULL OR _fp IS NULL OR _vid_raw IS NULL THEN
            text_fp := COALESCE(entry->>'text_fp', '');
            updated_count := 0;
            RETURN NEXT;
            CONTINUE;
        END IF;

        BEGIN
            _vid := _vid_raw::UUID;
        EXCEPTION WHEN invalid_text_representation THEN
            text_fp := _fp;
            updated_count := 0;
            RETURN NEXT;
            CONTINUE;
        END;

        UPDATE autowriter.draft_snapshots s
           SET version_id = _vid,
               promoted_at = _now
         WHERE s.project_id = _project_id
           AND s.text_fp = _fp
           AND s.promoted_at IS NULL;

        GET DIAGNOSTICS _cnt = ROW_COUNT;
        text_fp := _fp;
        updated_count := _cnt;
        RETURN NEXT;
    END LOOP;
END;
$$;

REVOKE ALL ON FUNCTION autowriter.deskcore_supersede_snapshots(UUID, JSONB) FROM PUBLIC;
REVOKE ALL ON FUNCTION autowriter.deskcore_supersede_snapshots(UUID, JSONB) FROM anon;
REVOKE ALL ON FUNCTION autowriter.deskcore_supersede_snapshots(UUID, JSONB) FROM authenticated;
GRANT EXECUTE ON FUNCTION autowriter.deskcore_supersede_snapshots(UUID, JSONB) TO service_role;

COMMIT;
