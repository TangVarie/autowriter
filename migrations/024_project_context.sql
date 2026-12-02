-- ══════════════════════════════════════════════════════════════════════
-- 024 · 项目背景卡: 团队贴的资料 → 简化的三省六部整理成这个项目自己的背景卡(2026-12-01 owner 定, D-193)
--
-- 为什么
-- ──────
-- 新项目开写时写作台什么都不知道: 产品是什么、能说哪些事实、哪些话不能说、往哪个方向写, 全靠写手每场对话重新讲一遍,
-- 或者模型凭常识补。owner 12-01: 在团队给了基本信息、背景和策略方向之后, 写作台要能起一个起步的作用 —— 把一个简化的
-- 三省六部接进去, 产出的不是提示词, 是这个项目的背景、信息、内容、调性。
--
-- 这次做什么
-- ──────────
-- autowriter.project_context: 一个项目一版一行。
--   · 写作台(deskcore)只存资料、只读卡, 一次模型都不调: project_context 工具 / CLI context-submit 把贴来的原文存进
--     materials(一段 ≤ 12000 字, 一版最多 4 段、合计 ≤ 40000 字; 按 sha 去重), 开一行 pending(或并进已有的 pending);
--     最后一段进来 90 秒(claimable_at)之后才轮得到整理, 分几段贴的资料攒成一版。
--   · 三省六部的 worker 把 pending 原子地改成 building(CAS: 只改 status 还是 pending、claimable_at 已到的那一行, 同时写
--     claimed_at)、整理、写回 card / review / run, 改成 ready 或 failed。写回也是 CAS: 只在 status 还是 building、
--     claimed_at 还是自己领的那个时刻时才写(UPDATE … WHERE id = … AND status = 'building' AND claimed_at = <自己的>),
--     写不进去就丢掉这次的结果 —— 负责人在整理中途 context-retire 退掉了这一版, 或者心跳停了被别的 worker 重领了,
--     都不能被旧的结果改回 ready。
--   · 简报读最新的一版 ready(retired 的不算); 一版不合适, 负责人 context-retire 退掉它, 简报回到上一版。
--   · hints: 品类线索 {"tv": TV 品类词, "basis": "brand"}。写作台存资料时按品牌表(deskcore/priors.py 的外部品类 →
--     TV 品类词)写上, 认不出就空着; 三省六部定品类时 TV 项目映射优先(它自己读 tv_project_map), 其次才是这一列。
--     12-02 加(D-193 补): 没有它, 没接 TV 的新项目只能靠模型猜品类, 受监管品类的红线基线可能挑错。
--   · 一个项目同一时刻最多一行 pending、最多一行 building(两条部分唯一索引): 资料并进 pending; worker 想把第二行改成
--     building 会撞唯一索引, 所以同一个项目不会两版同时整理。
--
-- 存的是客户资料原文: 只授 service_role 的 SELECT / INSERT / UPDATE(不授 DELETE: 一版不要了是改成 retired, 不删;
-- 项目删了随项目级联删), 开 RLS、不建 policy, 显式收回 anon / authenticated。日志、/health、CLI 清单只有计数和版本号。
-- error_class 只许小写字母和下划线(只存失败的类别, 存不进报错原文)。
--
-- 可降级, 先于或后于部署都行: 没跑时 open_project 的简报照旧(读不到这张表就当没有卡, 日志里警告一次), CLI 的
-- context-* 命令说表还没建、退出码 1。跑了之后不用重新部署。
--
-- 幂等: 表 / 索引 IF NOT EXISTS; GRANT / REVOKE / RLS 重复执行是 no-op。⚠️ 同样的表也进了 000_baseline.sql。
-- 跑完核(应当 3 行 true、1 行 false):
--   select p, has_table_privilege('service_role', 'autowriter.project_context', p)
--     from unnest(array['SELECT','INSERT','UPDATE','DELETE']) p;
-- 回滚(表里有卡的话先想清楚, 卡和资料一起没了): drop table if exists autowriter.project_context;
-- ══════════════════════════════════════════════════════════════════════

BEGIN;

CREATE TABLE IF NOT EXISTS autowriter.project_context (
    id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id     UUID NOT NULL REFERENCES autowriter.projects(id) ON DELETE CASCADE,
    version        INTEGER NOT NULL CHECK (version >= 1),
    status         TEXT NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending', 'building', 'ready', 'failed', 'retired')),
    materials      TEXT NOT NULL DEFAULT '' CHECK (char_length(materials) <= 40000),
    parts          JSONB NOT NULL DEFAULT '[]'::jsonb,
    direction      TEXT NOT NULL DEFAULT '' CHECK (char_length(direction) <= 2000),
    materials_sha  TEXT NOT NULL DEFAULT '',
    hints          JSONB CHECK (hints IS NULL OR jsonb_typeof(hints) = 'object'),
    claimable_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    card           JSONB,
    rendered       TEXT,
    review         JSONB,
    run            JSONB,
    attempts       INTEGER NOT NULL DEFAULT 0,
    claimed_at     TIMESTAMPTZ,
    heartbeat_at   TIMESTAMPTZ,
    error_class    TEXT CHECK (error_class IS NULL OR error_class ~ '^[a-z_]{1,40}$'),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    ready_at       TIMESTAMPTZ,
    retired_at     TIMESTAMPTZ,
    UNIQUE (project_id, version)
);
-- 同一个项目最多一行在攒资料、最多一行在整理
CREATE UNIQUE INDEX IF NOT EXISTS project_context_one_pending
    ON autowriter.project_context (project_id) WHERE status = 'pending';
CREATE UNIQUE INDEX IF NOT EXISTS project_context_one_building
    ON autowriter.project_context (project_id) WHERE status = 'building';
-- worker 的队列(到点的 pending、心跳停了的 building)
CREATE INDEX IF NOT EXISTS project_context_queue
    ON autowriter.project_context (claimable_at) WHERE status IN ('pending', 'building');
-- 简报读最新的一版 ready
CREATE INDEX IF NOT EXISTS project_context_ready
    ON autowriter.project_context (project_id, version DESC) WHERE status = 'ready';
-- 建出来 ≠ 能访问(migrations/README): service_role 不绕表级 GRANT。不给 DELETE(见文件头)。
GRANT SELECT, INSERT, UPDATE ON autowriter.project_context TO service_role;
REVOKE DELETE ON autowriter.project_context FROM service_role;
REVOKE ALL ON autowriter.project_context FROM anon, authenticated;
ALTER TABLE autowriter.project_context ENABLE ROW LEVEL SECURITY;

COMMIT;
