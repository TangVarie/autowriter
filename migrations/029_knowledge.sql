-- ══════════════════════════════════════════════════════════════════════
-- 029 · 行业知识库: 按行业 / 领域攒的、核过的专业知识, 所有项目、所有出口共用(2026-12-18, D-238)
--
-- 为什么
-- ──────
-- 写作台给写手模型的资料原来只有规则(要守什么)和项目背景卡(这个项目的产品、事实、红线; 最多 12 条事实、进简报最多
-- 1200 字)。行业本身的专业知识(某门课怎么考、两种成分差在哪、某类人该怎么选、常见误区)没地方放: 团队 12-18 反馈
-- 「只知道名词, 方法论一窍不通, 评论浮于表面只有情绪」。这一层和行业无关: 一个行业 / 领域一个知识包, 项目订包
-- (projects.default_params.knowledge_packs, 不加列), 评论、写笔记、答疑都从同一份里取(docs/deskcore.md §3.60)。
--
-- 这次做什么
-- ──────────
-- autowriter.knowledge_packs: 一个包一行(代号、名字、标签维度)。
-- autowriter.knowledge_entries: 一条知识一行, (pack, entry_key) 唯一。
--   · status: draft(待核) / reviewed(已核) / retired(退役)。**只有 reviewed 会给写手模型**; 起草的先是 draft,
--     团队里懂行的人在面板上核过(填名字)才变 reviewed。不要的改成 retired, 不删。
--   · kind: 九种, 各行业通用(概念 / 规则 / 数据 / 对比 / 方法 / 决策 / 误区 / 分寸 / 场景)。
--   · body: 条目的其余字段(标签、别名、要点、注意、出处、能不能直接说、版本、核对人), 形状由写作台
--     (deskcore/knowledge.py 的 validate_entry)把关, 这里只要求是 JSON 对象。
--   · sha: 内容指纹, 导入时没变就不写; revision: 内容每变一次加 1。
-- autowriter.knowledge_revisions: 每改一次存一版(谁、什么时候、改成了什么), 只追加。
--   · 条目由团队在运营面板(/ops/knowledge, 12-18 owner: 「实时更新和编辑」「每一条不应该由总控决定」)上直接改、
--     核过、退役; 面板只有一道共用口令、不分人, 所以每次改都要填名字(created_by / updated_by / 版本表的 by),
--     改坏了能看出是谁、能照上一版改回去。
--   · 写作台面板那一头的接口: GET / POST /ops/knowledge(docs/deskcore.md §3.60); 批量导入照旧走 CLI。
-- 写作台读(三个出口)、面板改、CLI 导入, 一次模型都不调。
--
-- 存的是专业知识, 不是客户资料原文; 但条目里可能有客户专家给的方法论, 所以照样只授 service_role(四个权限, 守
-- tests/sql_parity_check.py 的不变量), 开 RLS、不建 policy, 显式收回 anon / authenticated。
--
-- 可降级, 先于或后于部署都行: 没跑时三个出口当没有知识库(开关 DESKCORE_KNOWLEDGE 默认也是关的),
-- CLI 的 knowledge-* 命令说表还没建、退出码 1。跑了之后不用重新部署。
--
-- 幂等: 表 / 索引 IF NOT EXISTS; GRANT / REVOKE / RLS 重复执行是 no-op。⚠️ 同样的两张表也进了 000_baseline.sql。
-- 跑完核(应当 12 行 true):
--   select t, p, has_table_privilege('service_role', 'autowriter.' || t, p)
--     from unnest(array['knowledge_packs','knowledge_entries','knowledge_revisions']) t,
--          unnest(array['SELECT','INSERT','UPDATE','DELETE']) p;
-- 回滚(表里有条目的话先 knowledge-export 存一份):
--   drop table if exists autowriter.knowledge_revisions; drop table if exists autowriter.knowledge_entries;
--   drop table if exists autowriter.knowledge_packs;
-- ══════════════════════════════════════════════════════════════════════

BEGIN;

CREATE TABLE IF NOT EXISTS autowriter.knowledge_packs (
    pack        TEXT PRIMARY KEY CHECK (pack ~ '^[a-z][a-z0-9_]{0,31}$'),
    title       TEXT NOT NULL CHECK (char_length(title) BETWEEN 1 AND 20),
    facets      JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(facets) = 'array'),
    created_by  TEXT NOT NULL DEFAULT '' CHECK (char_length(created_by) <= 20),
    updated_by  TEXT NOT NULL DEFAULT '' CHECK (char_length(updated_by) <= 20),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS autowriter.knowledge_entries (
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    pack         TEXT NOT NULL REFERENCES autowriter.knowledge_packs(pack) ON DELETE CASCADE,
    entry_key    TEXT NOT NULL CHECK (entry_key ~ '^[a-z0-9][a-z0-9._-]{0,63}$'),
    status       TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'reviewed', 'retired')),
    kind         TEXT NOT NULL CHECK (kind IN ('概念', '规则', '数据', '对比', '方法', '决策', '误区', '分寸', '场景')),
    title        TEXT NOT NULL CHECK (char_length(title) BETWEEN 1 AND 40),
    body         JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(body) = 'object'),
    sha          TEXT NOT NULL DEFAULT '',
    revision     INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    created_by   TEXT NOT NULL DEFAULT '' CHECK (char_length(created_by) <= 20),
    updated_by   TEXT NOT NULL DEFAULT '' CHECK (char_length(updated_by) <= 20),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    reviewed_at  TIMESTAMPTZ,
    retired_at   TIMESTAMPTZ,
    UNIQUE (pack, entry_key)
);
-- 三个出口读一个包里核过的条目
CREATE INDEX IF NOT EXISTS knowledge_entries_reviewed
    ON autowriter.knowledge_entries (pack, entry_key) WHERE status = 'reviewed';
-- 每改一次一行(面板改、核过、退役、CLI 导入), 只追加; 条目随包删时一起删
CREATE TABLE IF NOT EXISTS autowriter.knowledge_revisions (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    pack        TEXT NOT NULL REFERENCES autowriter.knowledge_packs(pack) ON DELETE CASCADE,
    entry_key   TEXT NOT NULL CHECK (entry_key ~ '^[a-z0-9][a-z0-9._-]{0,63}$'),
    revision    INTEGER NOT NULL CHECK (revision >= 1),
    action      TEXT NOT NULL CHECK (action IN ('save', 'status', 'import')),
    status      TEXT NOT NULL CHECK (status IN ('draft', 'reviewed', 'retired')),
    kind        TEXT NOT NULL,
    title       TEXT NOT NULL,
    body        JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(body) = 'object'),
    by_name     TEXT NOT NULL DEFAULT '' CHECK (char_length(by_name) <= 20),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS knowledge_revisions_entry
    ON autowriter.knowledge_revisions (pack, entry_key, revision DESC);
-- 建出来 ≠ 能访问(migrations/README): service_role 不绕表级 GRANT。
GRANT SELECT, INSERT, UPDATE, DELETE ON autowriter.knowledge_packs TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON autowriter.knowledge_entries TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON autowriter.knowledge_revisions TO service_role;
REVOKE ALL ON autowriter.knowledge_packs FROM anon, authenticated;
REVOKE ALL ON autowriter.knowledge_entries FROM anon, authenticated;
REVOKE ALL ON autowriter.knowledge_revisions FROM anon, authenticated;
ALTER TABLE autowriter.knowledge_packs ENABLE ROW LEVEL SECURITY;
ALTER TABLE autowriter.knowledge_entries ENABLE ROW LEVEL SECURITY;
ALTER TABLE autowriter.knowledge_revisions ENABLE ROW LEVEL SECURITY;

COMMIT;
