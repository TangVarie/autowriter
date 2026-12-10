-- ══════════════════════════════════════════════════════════════════════
-- 026 · 写作台读 TV 的策略当前版, 只回摘要(2026-12-08, owner: 策略版本存在我们自己的库里, 写作台只拿摘要)
--
-- 为什么
-- ──────
-- 策略版本从飞书搬进库: TV 的 schemas/strategy_v1.sql 建 strategy.versions(只能新增)和 strategy.v_current
-- (每个项目当前那一版; 本周方向过了到期日是 NULL; 不出原文和文档链接)。写作台要在规定页和简报最前面带上
-- 「第几版、内容方向、本周方向、给写手的要点」(owner 12-08: 写作台只拿版本号、两个方向和要点), 别的不拿 ——
-- 写作台的回包会进模型的上下文。
--
-- 这次做什么
-- ──────────
-- 只建一个函数 deskcore_strategy_current(_project_id): 写作台项目 → tv_project_map → strategy.v_current。
-- 回 TV 代号、版本号、本周方向到哪天、内容方向、本周方向、给写手的要点。原文、文档链接不在返回列里, 也不在
-- 查询里; 谁改的、几号起也不回(写作台用不上, 谁改的是同事自己填的名字)。
--   · 一个写作台项目可能对上多个 TV 代号, 每个一行(按代号排); 调用方(2b / 2c)逐行带代号显示。
--     空 = 读不到: 没对上 TV 代号、还没有生效的版本、TV 那份还没跑, 都是空。
--   · 本周方向过了到期日, v_current 里已经是 NULL(TV 那边算), 这里原样带过来; weekly_until 照旧给日期。
--   · 「当前版」怎么算只在 TV 的 v_current 里写一处(生效日 ≤ 北京今天里生效日最晚的, 同一天取版本号大的),
--     这里不另写一份: 策略面板显示的第几版和写作台拿到的第几版是同一个口径。
--   · 只授 service_role; SECURITY DEFINER, search_path 钉在 pg_catalog, 照 009 读 truth_vault 的写法。
--     strategy 那边 anon / authenticated / service_role 一概没有授权, 只能经这个函数以属主身份读。
--   · 用 EXECUTE 动态 SQL + to_regclass 守卫: 库里没有 strategy(本地 harness、新库、TV 那份还没跑)时干净地
--     返回空, 不在 CREATE 或调用时炸。守卫还核 strategy 和 v_current 的属主就是本函数的属主: 顺序反了的
--     那段时间里, 别的角色抢先建一个同名视图, 本函数也不以属主身份去读它, 只返回空。
-- 这次不改 deskcore 的读法: 规定页和简报什么时候读它是后面的 PR(2b / 2c), 今天没有调用方。doctor 探这个 RPC
-- (全零的 UUID 对不上任何项目, 回空, 不写东西)。
--
-- ⚠️ 用 strategy.v_current 的属主跑: postgres(SQL Editor、execute_sql 或 MCP apply_migration 的默认身份), TV 那份也是 postgres 跑的。
--   三个属主(strategy 这个 schema、v_current、本函数)不是同一个角色时, 本函数一直返回空。
-- 顺序: 生产上先跑 TV 的 schemas/strategy_v1.sql, 再跑这份。反过来也不坏(读不到就返回空), 只是写作台一直读不到。
-- 幂等: CREATE OR REPLACE / REVOKE / GRANT, 重复执行干净 no-op。基线里有逐字节相同的函数块(tests/test_baseline_parity.py),
--   tests/sql_parity_check.py 用 TV 视图原文在真库上验(只回摘要、service_role 调得通、直接读 strategy 被拒)。
-- 回滚: DROP FUNCTION autowriter.deskcore_strategy_current(UUID);
-- ══════════════════════════════════════════════════════════════════════

BEGIN;

SET LOCAL search_path TO autowriter, extensions, public;

CREATE OR REPLACE FUNCTION autowriter.deskcore_strategy_current(_project_id UUID)
RETURNS TABLE(
    tv_project_id     TEXT,
    version_no        INT,
    weekly_until      DATE,
    content_direction TEXT,
    weekly_direction  TEXT,
    writer_notes      TEXT
)
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
-- 函数体里别加未限定的类型名 / 表名(DECLARE、::date 之类): 没写 pg_temp 时它排在最前面(只管表名和类型名),
-- 调用方在 pg_temp 里建的同名类型会被以属主身份用上。要加就改成 SET search_path = pg_catalog, pg_temp
SET search_path = pg_catalog
AS $$
BEGIN
    -- 先只查目录看 strategy 是不是本函数的属主建的(current_user 在这里就是属主), 不是就当没有。得在 to_regclass
    -- 前面: 属主不是 superuser、对别人建的 strategy 没有 USAGE 时, to_regclass 不回 NULL, 直接报 42501
    IF NOT EXISTS (
        SELECT 1
          FROM pg_catalog.pg_namespace n
          JOIN pg_catalog.pg_roles r ON r.rolname = current_user
         WHERE n.nspname = 'strategy'
           AND n.nspowner = r.oid
    ) THEN
        RETURN;
    END IF;
    IF to_regclass('strategy.v_current') IS NULL THEN
        RETURN;
    END IF;
    -- strategy 和 v_current 都得是本函数的属主建的(current_user 在这里就是属主), 不是就当没有
    IF NOT EXISTS (
        SELECT 1
          FROM pg_catalog.pg_class c
          JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
          JOIN pg_catalog.pg_roles r ON r.rolname = current_user
         WHERE c.oid = to_regclass('strategy.v_current')
           AND c.relowner = r.oid
           AND n.nspowner = r.oid
    ) THEN
        RETURN;
    END IF;
    -- 列一个一个点名: 原文、文档链接不在 v_current 里, 这里也不写 *, TV 以后给视图加列也带不过来
    RETURN QUERY EXECUTE
        'SELECT c.project_code, c.version_no, c.weekly_until, '
        '       c.content_direction, c.weekly_direction, c.writer_notes '
        '  FROM autowriter.tv_project_map m '
        '  JOIN strategy.v_current c ON c.project_code = m.tv_project_id '
        ' WHERE m.project_id = $1 '
        ' ORDER BY c.project_code'
        USING _project_id;
END;
$$;
REVOKE ALL ON FUNCTION autowriter.deskcore_strategy_current(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION autowriter.deskcore_strategy_current(UUID) FROM anon;
REVOKE ALL ON FUNCTION autowriter.deskcore_strategy_current(UUID) FROM authenticated;
GRANT EXECUTE ON FUNCTION autowriter.deskcore_strategy_current(UUID) TO service_role;

COMMIT;
