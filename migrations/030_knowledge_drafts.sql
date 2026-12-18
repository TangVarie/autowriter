-- ══════════════════════════════════════════════════════════════════════
-- 030 · 自动起草知识包的单子(2026-12-18, D-238 续)
--
-- 为什么
-- ──────
-- 029 的知识包要靠团队一条条在面板上填, owner 12-18: 「一个知识包基础知识从哪里来？能不能直接从网络或者小红书进行一些
-- 搜索来奠基, 总不能直接让运营一条条手填, 运营是核实以及补充」; 「网页搜索用模型自带搜索, 然后小红书用我们的 linkcheck
-- 的实时端口」。所以: 运营面板(linkcheck)在一个包下面下一单, 用它自己的小红书实时端口采一份「大家在问什么、怎么说」的
-- 摘要一起交来; 写作台只存单(这张表); 三省六部的 worker 认领, 用模型自带的网页搜索查出处起草, 只新增**待核**条目
-- (deskcore/knowledge.py 的 add_drafts), 结果写回这一行。起草的条目照旧要有人在面板上核过才给写手。
--
-- 这次做什么
-- ──────────
-- autowriter.knowledge_draft_jobs: 一单一行。
--   · status: pending(排队) → running(worker 认领, 带心跳) → done / failed。
--   · 一个包同时最多一单在排队或起草(部分唯一索引 knowledge_draft_jobs_one_open), 写作台先查、这里兜底。
--   · scope(要覆盖什么, ≤ 200 字)、seeds(小红书搜索词, 数组)、want(想要几条, 1～40)、requested_by(下单人的名字, 必填)。
--   · material: 面板采的小红书摘要(只有标题、正文开头、点赞数、热评; 不收作者、笔记号、链接), 形状和上限由写作台
--     (deskcore/knowledge_drafts.py 的 clean_material)把关, 这里只要求是 JSON 对象; material_notes 是里面几条笔记(面板看单子
--     时不读摘要原文)。
--   · result: worker 写回的计数(新增几条、包里已有几条、不合格几条、出处没对上丢了几条、定了几个题、搜了几次、花了多少);
--     error_class: 失败只存类别(写作台翻成中文), 不存原文。
--   · claimed_at / heartbeat_at / attempts: worker 认领(条件更新)、心跳、回收用。
-- 写作台存单、读单, 一次模型都不调。
--
-- 存的是公开笔记的摘要和团队写的要求, 没有客户资料; 照样只授 service_role(四个权限, 守 tests/sql_parity_check.py 的不变量),
-- 开 RLS、不建 policy, 显式收回 anon / authenticated。
--
-- 可降级, 先于或后于部署都行: 没跑时面板的「自动起草」说表还没建(503), 看条目、手动改条目照常; worker 的认领线程读不到表
-- 就空转、记一行警告。跑了之后不用重新部署。要先有 029(外键指向 knowledge_packs)。
--
-- 幂等: 表 / 索引 IF NOT EXISTS; GRANT / REVOKE / RLS 重复执行是 no-op。⚠️ 同样的表也进了 000_baseline.sql。
-- 跑完核(应当 4 行 true):
--   select p, has_table_privilege('service_role', 'autowriter.knowledge_draft_jobs', p)
--     from unnest(array['SELECT','INSERT','UPDATE','DELETE']) p;
-- 回滚: drop table if exists autowriter.knowledge_draft_jobs;(只丢单子; 已经起草进 knowledge_entries 的条目不受影响)
-- ══════════════════════════════════════════════════════════════════════

BEGIN;

CREATE TABLE IF NOT EXISTS autowriter.knowledge_draft_jobs (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    pack            TEXT NOT NULL REFERENCES autowriter.knowledge_packs(pack) ON DELETE CASCADE,
    status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'running', 'done', 'failed')),
    scope           TEXT NOT NULL CHECK (char_length(scope) BETWEEN 1 AND 200),
    seeds           JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(seeds) = 'array'),
    want            INTEGER NOT NULL DEFAULT 20 CHECK (want BETWEEN 1 AND 40),
    material        JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(material) = 'object'),
    material_notes  INTEGER NOT NULL DEFAULT 0 CHECK (material_notes >= 0),
    requested_by    TEXT NOT NULL CHECK (char_length(requested_by) BETWEEN 1 AND 20),
    attempts        INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    claimed_at      TIMESTAMPTZ,
    heartbeat_at    TIMESTAMPTZ,
    finished_at     TIMESTAMPTZ,
    result          JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(result) = 'object'),
    error_class     TEXT NOT NULL DEFAULT '' CHECK (char_length(error_class) <= 40),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- 一个包同时最多一单在排队或起草
CREATE UNIQUE INDEX IF NOT EXISTS knowledge_draft_jobs_one_open
    ON autowriter.knowledge_draft_jobs (pack) WHERE status IN ('pending', 'running');
-- worker 按先来后到认领
CREATE INDEX IF NOT EXISTS knowledge_draft_jobs_queue
    ON autowriter.knowledge_draft_jobs (created_at) WHERE status IN ('pending', 'running');
-- 面板看一个包最近几单
CREATE INDEX IF NOT EXISTS knowledge_draft_jobs_pack
    ON autowriter.knowledge_draft_jobs (pack, created_at DESC);
-- 建出来 ≠ 能访问(migrations/README): service_role 不绕表级 GRANT。
GRANT SELECT, INSERT, UPDATE, DELETE ON autowriter.knowledge_draft_jobs TO service_role;
REVOKE ALL ON autowriter.knowledge_draft_jobs FROM anon, authenticated;
ALTER TABLE autowriter.knowledge_draft_jobs ENABLE ROW LEVEL SECURITY;

COMMIT;
