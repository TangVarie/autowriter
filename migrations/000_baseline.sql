-- ════════════════════════════════════════════════════════════════════
-- migrations/000_baseline.sql — schema 的**源头**, fresh install 一把建全
-- ════════════════════════════════════════════════════════════════════
--
-- 这份 DDL 原来是 db.py 里一个 1162 行的 Python 字符串(``CREATE_TABLES_SQL``)。
-- 挪出来的理由不是"文件太大"(虽然 db.py 确实因此从 4438 行降到 3276), 而是
-- 一件更具体的事: **没有任何代码执行过它, 所以也没有任何东西验证过它**。
-- 审计 SUP-010。
--
-- 代价是真实发生过的。2026-08-24 修 COR-014 时发现: db.py 里那份
-- ``deskcore_commit_fingerprints`` 还带着"空开头的 title-only 稿会互相精确
-- 撞车"这个 bug —— 而 ``migrations/001`` 里同一个函数早就修好了。也就是说
-- 任何一个**新环境**都会带着一个老 bug 出生, 而没人会发现, 因为那份 SQL
-- 从来没被跑过。
--
-- 变成 .sql 文件之后:
--   · ``psql -f`` 跑得动, CI 里真的在一个空库上跑一遍(见 tests/sql_parity_check.py);
--   · 跑完再叠 001..005, 两边不一致会当场红 —— 这才是"消双写"真正的意思:
--     不是只留一份, 而是**让两份必须对得上, 对不上就报错**。
--
-- ⚠️ 加表 / 加列 / 改函数仍然要两边都改(本文件 + 对应的增量迁移)。区别在于
--    现在漏改会被 CI 抓到, 而不是等到某次 fresh install。
--
-- ⚠️ 这份是 Supabase 上的 schema: 用到 ``auth.uid()``、``extensions`` schema、
--    ``anon`` / ``authenticated`` / ``service_role`` 三个角色, 以及 pgvector。
--    在裸 PostgreSQL 上跑要先建这些(CI 的 harness 里有最小 shim)。
--
-- 幂等: 全文都是 IF NOT EXISTS / CREATE OR REPLACE / DROP+CREATE, 重复执行
-- 是干净 no-op。
-- ════════════════════════════════════════════════════════════════════
-- Enable UUID extension
CREATE EXTENSION IF NOT EXISTS "uuid-ossp" WITH SCHEMA extensions;

-- Projects
CREATE TABLE IF NOT EXISTS projects (
    id           UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    name         TEXT NOT NULL,
    brand        TEXT,
    system_prompt TEXT,
    system_prompt_tone TEXT,
    system_prompt_exec TEXT,
    tactics      JSONB DEFAULT '[]'::jsonb,
    reference_files JSONB DEFAULT '[]'::jsonb,
    default_params  JSONB DEFAULT '{}'::jsonb,
    owner_id     UUID NOT NULL,
    created_at   TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE projects ENABLE ROW LEVEL SECURITY;
-- PostgreSQL 不支持 CREATE POLICY IF NOT EXISTS；用 DROP + CREATE 实现幂等
-- R-029 (2026-05-22 audit): 本文件所有 policy 里的 auth.uid() 都包成
-- (select auth.uid())。PG 对 auth.uid() 这种 STABLE 函数, 直接写在 policy 里
-- 会每行求值一次; 包成子查询后 planner 当 initplan 全表只算一次——消除
-- Supabase auth_rls_initplan 告警, 大表显著更快。返回值与裸 auth.uid()
-- 完全一致, 零行为改变。Supabase 上已即时修复; 这里同步源码防 bootstrap 覆盖回。
DROP POLICY IF EXISTS projects_owner ON projects;
CREATE POLICY projects_owner ON projects
    USING (owner_id = (select auth.uid()));
-- Migration: add dual-prompt columns if upgrading from older schema
ALTER TABLE projects ADD COLUMN IF NOT EXISTS system_prompt_tone TEXT;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS system_prompt_exec TEXT;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS calibration_notes TEXT;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS custom_roles JSONB DEFAULT '[]'::jsonb;
-- 2026-05 Day 2: 项目级语义去重阈值与队列策略（NULL = 用 config 全局默认）
ALTER TABLE projects ADD COLUMN IF NOT EXISTS
    semantic_dedup_threshold REAL NULL
    CHECK (semantic_dedup_threshold IS NULL
           OR (semantic_dedup_threshold >= 0.80 AND semantic_dedup_threshold <= 0.99));
ALTER TABLE projects ADD COLUMN IF NOT EXISTS
    queue_strategy TEXT NULL
    CHECK (queue_strategy IS NULL OR queue_strategy IN ('stable','throughput'));

-- Batches
CREATE TABLE IF NOT EXISTS batches (
    id             UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    project_id     UUID REFERENCES projects(id) ON DELETE CASCADE,
    tactic         TEXT,
    params         JSONB DEFAULT '{}'::jsonb,
    ai_engines     JSONB DEFAULT '["claude"]'::jsonb,
    user_id        UUID NOT NULL,
    created_at     TIMESTAMPTZ DEFAULT NOW()
);
-- 2026-05 Day 14: 太子自动学习的批次维度幂等标记。NULL = 这批次从没被
-- "全部通过 → 自动调教笔记反思" 触发过；非 NULL = 已经反思过（带时间戳便于
-- 审计 / 调试）。审核页用它来决定要不要再跑一次，避免每次刷新都重复学习
-- 同一批次（之前只用 st.session_state，浏览器刷新 / 重登就丢，重新打开同一
-- 批次又会再跑一次 generate_calibration_notes，每次都是一次 Claude 调用）。
ALTER TABLE batches
    ADD COLUMN IF NOT EXISTS auto_calibrated_at TIMESTAMPTZ NULL;
ALTER TABLE batches ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS batches_owner ON batches;
CREATE POLICY batches_owner ON batches
    USING (user_id = (select auth.uid()));

-- Items (one per generated copy slot)
CREATE TABLE IF NOT EXISTS items (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    batch_id        UUID REFERENCES batches(id) ON DELETE CASCADE,
    status          TEXT DEFAULT 'pending' CHECK (status IN ('pending','approved','needs_revision')),
    best_version_id UUID,
    user_id         UUID NOT NULL,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE items ADD COLUMN IF NOT EXISTS ai_review_notes TEXT;
-- Persist a user's typed iteration feedback BEFORE running the AI call so
-- it survives crashes (token expiry, network drop, server error).  Cleared
-- on successful iteration; restored into the textarea on next render.
ALTER TABLE items ADD COLUMN IF NOT EXISTS feedback_draft TEXT;
-- Same idea for the "✏️ 手动精修" form: {title, body, keywords_raw,
-- base_version_id} so we can restore precisely against the version the
-- user was editing and not against an unrelated newly-selected best.
ALTER TABLE items ADD COLUMN IF NOT EXISTS manual_edit_draft JSONB;
-- Marks an item as a positive / negative example for the project. Must be
-- declared AFTER items CREATE TABLE, otherwise冷启动新库会跑到这里时表还
-- 不存在 → "relation items does not exist" → 整段 DDL 中断。
ALTER TABLE items ADD COLUMN IF NOT EXISTS example_label TEXT
    CHECK (example_label IN ('positive', 'negative'));
-- 决策出处(审计 COR-004 / COR-007)。status 一个字段同时装"人工审稿意见"和
-- "机器检测结果", 而 TV 的决策同步把两者**全部**当人工反馈灌进
-- prepublish_evaluations 去校准模型 —— 机器自己的判定被当成人的判断喂回给
-- 模型学。这三列让消费方不必再推断。完整说明见 migrations/006。
-- ⚠️ 与 006 保持一致: 两边都要有(README: 加列必须两边都改)。
-- ⚠️ 与 012 保持一致: human_via_agent 是「用户给了结论、经 deskcore 工具写入」,
--    'human' 留给 Streamlit 里真的点了按钮的那条路(审计 A-01)。
ALTER TABLE items ADD COLUMN IF NOT EXISTS decision_source TEXT
    CONSTRAINT items_decision_source_check CHECK (decision_source IN
           ('human', 'human_via_agent', 'auto_hard_rule', 'auto_dedup', 'system'));
ALTER TABLE items ADD COLUMN IF NOT EXISTS reviewer_id UUID;
ALTER TABLE items ADD COLUMN IF NOT EXISTS decided_at TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS items_human_decision_idx
    ON items (decided_at)
    WHERE decision_source = 'human';
-- 012: 经代理转述的人审要留下原话和「离批次创建多少秒」, 给人复核用。
ALTER TABLE items ADD COLUMN IF NOT EXISTS decision_note TEXT
    CONSTRAINT items_decision_note_len_check CHECK (char_length(decision_note) <= 200);
ALTER TABLE items ADD COLUMN IF NOT EXISTS decided_within_s INTEGER;
CREATE INDEX IF NOT EXISTS items_human_via_agent_decision_idx
    ON items (decided_at)
    WHERE decision_source = 'human_via_agent';
-- 2026-05-21: TV 飞轮接入相关列。等价于 autowriter-migrations/002+003 的
-- bootstrap 路径——operator 在已部署 Supabase 上跑迁移即可；fresh 部署直接
-- 走这段 DDL 就有列。
--   external_source / external_source_id：标记从 TV 同步进来的 item
--     (external_source='truth_vault' + external_source_id=<TV uuid>)，
--     配合下面的 UNIQUE INDEX 防止重复 ingest。
--   example_label_proposal：TV 推荐的负例标签（3 个来源置信度等级），由人工在
--     autowriter Memory Manager 审核 → 升级写到正式的 example_label，避免污
--     染飞轮 prompt。build_system_prompt 只读 example_label，不读 proposal。
ALTER TABLE items ADD COLUMN IF NOT EXISTS external_source TEXT;
ALTER TABLE items ADD COLUMN IF NOT EXISTS external_source_id TEXT;
ALTER TABLE items ADD COLUMN IF NOT EXISTS example_label_proposal TEXT
    CHECK (example_label_proposal IS NULL OR example_label_proposal IN (
        'negative_manual_rewrite',   -- A: 用户手动重写过 AI 版（高置信）
        'negative_feedback_iter',    -- B: 用户给 feedback 后 AI 重生成过（中）
        'negative_batch_rejected'    -- C: 同 batch 有 approved，本 item 卡（低）
    ));
-- 唯一索引必须按 user_id 分租户：UNIQUE 是表级约束，RLS 不参与判定。如果
-- 索引键只有 (external_source, external_source_id)，两个用户同步同一条上游
-- 记录时第二个会直接撞键失败，TV → autowriter 的跨租户 sync 整条断掉。
-- 把 user_id 放在前缀既隔离了租户，又保留了 (user_id, external_source[, id])
-- 的覆盖查询能力。
-- 旧版（PR 初版）写过一个全局索引 items_external_source_uniq；这里显式
-- DROP，否则 CREATE INDEX IF NOT EXISTS 同名时会原地跳过、保留错误的全局
-- 约束。新名字 _per_user 让已部署环境的 operator 一眼看出迁移已生效。
DROP INDEX IF EXISTS items_external_source_uniq;
CREATE UNIQUE INDEX IF NOT EXISTS items_external_source_per_user_uniq
    ON items (user_id, external_source, external_source_id)
    WHERE external_source IS NOT NULL;
CREATE INDEX IF NOT EXISTS items_proposal_idx
    ON items (example_label_proposal)
    WHERE example_label_proposal IS NOT NULL;
ALTER TABLE items ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS items_owner ON items;
CREATE POLICY items_owner ON items
    USING (user_id = (select auth.uid()));

-- Versions (each AI generation or iteration)
CREATE TABLE IF NOT EXISTS versions (
    id          UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    item_id     UUID REFERENCES items(id) ON DELETE CASCADE,
    version_num INTEGER NOT NULL DEFAULT 1,
    ai_engine   TEXT NOT NULL,
    title       TEXT,
    body        TEXT,
    keywords    JSONB DEFAULT '[]'::jsonb,
    feedback    TEXT,
    images      JSONB DEFAULT '[]'::jsonb,
    token_usage JSONB DEFAULT '{}'::jsonb,
    created_at  TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE versions ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS versions_owner ON versions;
CREATE POLICY versions_owner ON versions
    USING (
        item_id IN (SELECT id FROM items WHERE user_id = (select auth.uid()))
    );
-- 审计 COR-004 / migrations/003: 版本号在同一个 item 内唯一。
-- db.create_version 是「读 max → +1 → INSERT」, 并发迭代同一个 item 会双双
-- 写入同一个号。那不会报错, 但挑"代表版本"的地方(list_approved_versions_for
-- _sync 的 _pick_version、deskcore 的 labeled_examples / legacy_versions)都按
-- max(version_num, created_at, id) 排序 —— 并列时选中哪条要看 tie-break,
-- best 指针可能指向被覆盖的那一版, 导出与避重参照拿到的都是旧文, 全程无声。
-- 有了这条约束, 并发写入必有一方撞 23505, create_version 捕获后重读 max 重试。
-- (已有库走 migrations/003, 那边会先把历史重复对子重编号再建索引。)
CREATE UNIQUE INDEX IF NOT EXISTS versions_item_version_uniq
    ON versions (item_id, version_num);
-- Semantic-similarity embedding for cross-batch duplicate detection.
-- Requires the pgvector extension (Supabase: Database → Extensions → enable
-- "vector" once).  Nullable so legacy rows stay readable; a backfill helper
-- populates them lazily.
CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA extensions;
ALTER TABLE versions ADD COLUMN IF NOT EXISTS embedding vector(768);
CREATE INDEX IF NOT EXISTS versions_embedding_idx
    ON versions USING ivfflat (embedding vector_cosine_ops);

-- Memories (project-level or account-level — 'global' scope is per-user across projects)
CREATE TABLE IF NOT EXISTS memories (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    scope           TEXT NOT NULL CHECK (scope IN ('project','global')),
    project_id      UUID REFERENCES projects(id) ON DELETE CASCADE,
    content         TEXT NOT NULL,
    source_feedback TEXT,
    frequency       INTEGER DEFAULT 1,
    status          TEXT DEFAULT 'candidate' CHECK (status IN ('candidate','confirmed')),
    user_id         UUID NOT NULL,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);
-- Additive schema upgrades for session-level instructions + memory typing.
-- Idempotent so existing deployments can re-run this block safely.
ALTER TABLE memories
    ADD COLUMN IF NOT EXISTS memory_type TEXT NOT NULL DEFAULT 'rule'
        CHECK (memory_type IN ('rule','note','session'));
ALTER TABLE memories
    ADD COLUMN IF NOT EXISTS source_batch_id UUID REFERENCES batches(id) ON DELETE SET NULL;
ALTER TABLE memories
    ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ NULL;
-- Severity: hard rules feed the P0 tier of the system prompt (100% must
-- satisfy: compliance / brand lines), soft rules feed P1 (apply when
-- relevant).  Legacy rows default to 'soft' so they keep being injected
-- but no longer drown the P0 tier.
ALTER TABLE memories
    ADD COLUMN IF NOT EXISTS severity TEXT NOT NULL DEFAULT 'soft'
        CHECK (severity IN ('hard','soft'));
-- Applicability: short free-text hint about where the rule applies
-- ("标题" / "正文开头" / "全局" / specific tactic name).  Used by the
-- ranker to skip rules unrelated to the current generation.
ALTER TABLE memories
    ADD COLUMN IF NOT EXISTS applicability TEXT NULL;
-- Optional silence flag: user-driven temporary mute (24h tag).  NULL
-- means no mute; future-dated value means "skip injection until then".
ALTER TABLE memories
    ADD COLUMN IF NOT EXISTS muted_until TIMESTAMPTZ NULL;
CREATE INDEX IF NOT EXISTS memories_session_idx
    ON memories(user_id, memory_type, expires_at)
    WHERE memory_type = 'session';
-- Embedding for soft-rule relevance filtering.  The injection ranker
-- keeps every hard rule and only filters soft rules whose embedding is
-- semantically far from the current generation context; rows without an
-- embedding (legacy / backfill-pending) pass through unchanged.
ALTER TABLE memories ADD COLUMN IF NOT EXISTS embedding vector(768);

-- 2026-05 Day 3: 硬规则结构化字段（rule_kind 决定 rule_payload 的解释）
ALTER TABLE memories ADD COLUMN IF NOT EXISTS
    rule_kind TEXT NULL
    CHECK (rule_kind IS NULL OR rule_kind IN
        ('forbidden_word','required_phrase','max_len','forbidden_regex','free_text'));
ALTER TABLE memories ADD COLUMN IF NOT EXISTS rule_payload JSONB NULL;
CREATE INDEX IF NOT EXISTS memories_rule_kind_idx
    ON memories(user_id, rule_kind) WHERE rule_kind IS NOT NULL;
-- 2026-12-09 (027_writer_layers.sql): 团队共享层('team') vs 写手个人层('personal')
ALTER TABLE memories
    ADD COLUMN IF NOT EXISTS layer TEXT NOT NULL DEFAULT 'team';
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_catalog.pg_constraint c
          JOIN pg_catalog.pg_class t ON t.oid = c.conrelid
          JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace
         WHERE n.nspname = 'autowriter'
           AND t.relname = 'memories'
           AND c.conname = 'memories_layer_ck'
    ) THEN
        ALTER TABLE autowriter.memories
            ADD CONSTRAINT memories_layer_ck CHECK (layer IN ('team', 'personal'));
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS memories_team_project_layer_idx
    ON autowriter.memories (project_id, layer)
    WHERE scope = 'project' AND memory_type = 'rule';
CREATE INDEX IF NOT EXISTS memories_personal_user_layer_idx
    ON autowriter.memories (user_id, scope, project_id)
    WHERE layer = 'personal' AND memory_type = 'rule';

-- 调教笔记审计：每次写入都留底（before / append_lines / after），方便
-- 排查"为什么这条观察突然出现/消失了"。RLS 按 project_id 关联到用户。
CREATE TABLE IF NOT EXISTS calibration_note_audit (
    id            UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    project_id    UUID REFERENCES projects(id) ON DELETE CASCADE,
    source        TEXT,                    -- iteration / manual_edit / batch_reflection / merger_taste / user_manual / unknown
    before_text   TEXT,                    -- 写入前的全文
    append_lines  JSONB DEFAULT '[]'::jsonb, -- 本次新增的观察行列表
    after_text    TEXT,                    -- 写入后的全文
    created_at    TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE calibration_note_audit ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS calibration_note_audit_owner ON calibration_note_audit;
CREATE POLICY calibration_note_audit_owner ON calibration_note_audit
    USING (
        project_id IN (SELECT id FROM projects WHERE owner_id = (select auth.uid()))
    );
CREATE INDEX IF NOT EXISTS calibration_note_audit_project_idx
    ON calibration_note_audit(project_id, created_at DESC);
ALTER TABLE memories ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS memories_owner ON memories;
CREATE POLICY memories_owner ON memories
    USING (user_id = (select auth.uid()));

-- 2026-05 Day 5: 批次指标持久化（phase_ms / counters / injection summary）
-- 历史页查"哪一批慢/重/违规多"，免去每次都翻 stdout 日志。
CREATE TABLE IF NOT EXISTS batch_metrics (
    id           UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    batch_id     UUID REFERENCES batches(id) ON DELETE CASCADE,
    project_id   UUID REFERENCES projects(id) ON DELETE CASCADE,
    user_id      UUID NOT NULL,
    phase_ms     JSONB DEFAULT '{}'::jsonb,
    counters     JSONB DEFAULT '{}'::jsonb,
    meta         JSONB DEFAULT '{}'::jsonb,
    injection    JSONB DEFAULT '{}'::jsonb,
    created_at   TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE batch_metrics ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS batch_metrics_owner ON batch_metrics;
CREATE POLICY batch_metrics_owner ON batch_metrics
    USING (user_id = (select auth.uid()));
CREATE INDEX IF NOT EXISTS batch_metrics_project_idx
    ON batch_metrics(project_id, created_at DESC);

-- 2026-05 Phase 2: 跨批 prompt caching 的"对话会话"持久化
--
-- 设计动机：Phase 1 让 Claude 单批之内 / 5min 内连续生成命中 cache。Phase 2
-- 把"已审核通过"的历史生成内容作为 conversation history (messages prefix)
-- 喂给下一批,让模型基于自己的过往输出继续创作——比当前每批塞 20 条历史
-- 标题进 user prompt 末尾(每批都变破坏 cache)信号强 N 倍。
--
-- session 切分维度: (project_id, engine, model_id, base_prompt_hash)。
-- 同项目同模型在 base_prompt 不变时继续累积; 跨模型 / base 改了 / 撞窗口
-- 才开新 session。RLS 跟 batches/items 一致按 user_id 隔离。
CREATE TABLE IF NOT EXISTS generation_sessions (
    id                    UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    project_id            UUID REFERENCES projects(id) ON DELETE CASCADE,
    engine                TEXT NOT NULL,                    -- 'claude' / 'gemini'
    model_id              TEXT NOT NULL,                    -- e.g. 'claude-sonnet-4-6'
    base_prompt_hash      TEXT NOT NULL,                    -- sha256 of project.system_prompt
    status                TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active','sealed','archived')),
    seal_reason           TEXT
        CHECK (seal_reason IS NULL OR seal_reason IN
            ('window_full','context_error','base_changed','manual')),
    -- 累积 input tokens(粗略,跨批 SUM): 每次 LLM 调用后追加 usage.input +
    -- cache_create + cache_read。Phase 2.3 起它只当"本会话累计消耗"统计——
    -- 因为是跨批累加,不能当"当前窗口占用"用(几批就虚高到接近上限)。
    running_input_tokens  BIGINT NOT NULL DEFAULT 0,
    -- Phase 2.3: 当前窗口占用 = 最近一批单次主调用的 prefix 大小(SET 非累加)。
    -- 这才是"这个 session 现在多满",用于 UI 进度条 + 自动封窗阈值判断。
    last_prefix_tokens    BIGINT NOT NULL DEFAULT 0,
    -- session 建立时 snapshot 一份 model 的 context window(避免后续 config
    -- 改了 window 数让本 session 进度条跳变)。
    window_limit          BIGINT NOT NULL,
    user_id               UUID NOT NULL,
    created_at            TIMESTAMPTZ DEFAULT NOW(),
    last_used_at          TIMESTAMPTZ DEFAULT NOW(),
    sealed_at             TIMESTAMPTZ NULL
);
-- Phase 2.3: 给已部署环境补 last_prefix_tokens 列(当前窗口占用)。
ALTER TABLE generation_sessions
    ADD COLUMN IF NOT EXISTS last_prefix_tokens BIGINT NOT NULL DEFAULT 0;
ALTER TABLE generation_sessions ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS generation_sessions_owner ON generation_sessions;
CREATE POLICY generation_sessions_owner ON generation_sessions
    USING (user_id = (select auth.uid()));
-- 路由 UNIQUE partial index: 防止并发 worker 同时为同一 routing key 各自
-- insert 一条 active session(后续 get_or_create_active_session 用 .limit(1)
-- 无 order,可能交替绑到不同 session, 撕裂对话历史)。两个 insert race 时
-- 一条会撞 23505 unique violation, helper 内部 catch 后重 lookup 拿到先
-- 成功那条。已部署环境通过 ALTER 迁移过(旧版叫 generation_sessions_route
-- _idx,这里用新名 _uniq 表达约束变化,部署脚本 DROP 旧名 + CREATE 新名)。
CREATE UNIQUE INDEX IF NOT EXISTS generation_sessions_route_uniq
    ON generation_sessions(project_id, engine, model_id, base_prompt_hash)
    WHERE status = 'active';
-- 按项目列 session 的索引(UI 面板用)。Key 用 last_used_at 跟 list_project
-- _sessions 的 ORDER BY 一致, 避免 extra sort。
CREATE INDEX IF NOT EXISTS generation_sessions_project_idx
    ON generation_sessions(project_id, last_used_at DESC);

-- session_messages: 每条 turn 一行(user / assistant 交替)
--
-- ``content`` 用 JSONB 而不是 TEXT,为了承载 Claude/Gemini 的 multi-block
-- 格式(list[{type,text}]) + 未来扩展(image / tool_use)。当前只用 text 块。
-- user role: 本批的指令文本; assistant role: 本批通过审核的版本聚合。
--
-- ``batch_id`` ON DELETE SET NULL: 删 batch 不应级联删除已经入 session 的
-- 消息——它已经是"模型对话历史"的一部分,删了反而让前缀错位。SET NULL 后
-- 仍能从 session 走出"哪条 turn 来自哪个 batch"的回溯关系(NULL = 来源
-- batch 已被删除)。
CREATE TABLE IF NOT EXISTS session_messages (
    id            UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    session_id    UUID NOT NULL REFERENCES generation_sessions(id) ON DELETE CASCADE,
    turn_idx      INTEGER NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('user','assistant')),
    content       JSONB NOT NULL,
    batch_id      UUID REFERENCES batches(id) ON DELETE SET NULL,
    committed_at  TIMESTAMPTZ DEFAULT NOW()
);
-- Phase 2.2: item_id 标记"这条 turn 来自哪个已审核 item",懒同步时按
-- item_id 去重(同一 approved item 只进 session 一次)。ON DELETE SET NULL:
-- 删 item 不删历史(同 batch_id 哲学)。
ALTER TABLE session_messages
    ADD COLUMN IF NOT EXISTS item_id UUID REFERENCES items(id) ON DELETE SET NULL;
ALTER TABLE session_messages ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS session_messages_owner ON session_messages;
-- 跟 versions 一样,通过外键到 generation_sessions.user_id 来做 RLS,避免
-- 重复存 user_id(session 一改用户/被搬就乱套)。
CREATE POLICY session_messages_owner ON session_messages
    USING (
        session_id IN (SELECT id FROM generation_sessions WHERE user_id = (select auth.uid()))
    );
-- 按 (session, turn) 顺序读取是热路径(每批生成前要拉完整历史拼 prefix)。
CREATE UNIQUE INDEX IF NOT EXISTS session_messages_session_turn_uniq
    ON session_messages(session_id, turn_idx);
-- 懒同步幂等 + 并发防重: (session_id, item_id) 唯一(item_id 非空)。
-- 一个 approved item 在一个 session 只能有一条带 item_id 的 turn(assistant);
-- user 占位 turn 的 item_id 为 NULL 不受约束。并发同步时第二个 insert 撞约束
-- 失败 → 本次跳过, 不产生重复历史(Phase 2.2 review #4)。
CREATE UNIQUE INDEX IF NOT EXISTS session_messages_session_item_uniq
    ON session_messages(session_id, item_id)
    WHERE item_id IS NOT NULL;

-- 2026-05: 登录审计——识别"一号多人共享"
-- 每次成功 sign_in 落一行；token_refresh / sign_up 不入表（避免噪音）。
-- 客户端 IP / UA 由 Streamlit ``st.context.headers`` 抓取（X-Forwarded-For
-- 经过 Streamlit Cloud 代理后保留真实客户端 IP）。
-- 单账号短期出现多个 distinct IP/UA → 共享嫌疑。
CREATE TABLE IF NOT EXISTS user_logins (
    id          UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    user_id     UUID NOT NULL,
    ip          TEXT,
    user_agent  TEXT,
    created_at  TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE user_logins ENABLE ROW LEVEL SECURITY;
-- 审计表 append-only：用户只能 SELECT/INSERT 自己的行，UPDATE/DELETE 一律
-- 禁止——否则被检测出"一号多人"的用户能直接 DELETE 掉自己的登录历史，
-- 整张表的可信度就没了。拆成两条独立 policy（FOR SELECT / FOR INSERT），
-- 不写 UPDATE / DELETE policy = PG 默认 deny。GRANT 块里也单独把 user_logins
-- 拎出来只授 SELECT, INSERT 给 authenticated（防 GRANT/RLS 双层失效）。
DROP POLICY IF EXISTS user_logins_owner ON user_logins;
DROP POLICY IF EXISTS user_logins_select_own ON user_logins;
DROP POLICY IF EXISTS user_logins_insert_own ON user_logins;
CREATE POLICY user_logins_select_own ON user_logins
    FOR SELECT USING (user_id = (select auth.uid()));
CREATE POLICY user_logins_insert_own ON user_logins
    FOR INSERT WITH CHECK (user_id = (select auth.uid()));
CREATE INDEX IF NOT EXISTS user_logins_user_idx
    ON user_logins(user_id, created_at DESC);

-- ── Data API grants ──────────────────────────────────────────────────────
-- Forward-compat for Supabase's May/Oct 2026 change: new tables in "public"
-- will no longer be auto-exposed to PostgREST/supabase-js/GraphQL without an
-- explicit GRANT.  Existing tables keep their pre-change grants forever, so
-- running this block on the current project is a harmless idempotent
-- re-grant; a fresh provisioning of a new Supabase project after the cutoff
-- gets working grants out of the box.
--
-- We grant nothing to ``anon`` — every row in every table is user-scoped and
-- gated by RLS, and there's no public-read use case in this app.  ``service_
-- role`` keeps full access for any admin scripts; ``authenticated`` gets the
-- standard CRUD set and RLS does the per-user filtering.
--
-- ⚠️ 这个块只覆盖【它上面已经建出来的表】。文件后面还有 jobs 和 deskcore 那
-- 四张表, 它们各自在自己那一段末尾发 GRANT —— 加新表时别忘了那一步。
-- CI 会替你记着: tests/sql_parity_check.py 里有一条断言, autowriter schema 下
-- 【每一张】表都必须至少对 service_role 有 SELECT/INSERT/UPDATE/DELETE。
GRANT SELECT, INSERT, UPDATE, DELETE ON
    projects, batches, items, versions, memories, batch_metrics,
    generation_sessions, session_messages
    TO authenticated;
-- ── 两张审计表：authenticated 只给 append + 读 ─────────────────────────
-- user_logins 是审计表：only SELECT + INSERT for authenticated（append-only），
-- 防止用户改/删自己的登录历史。service_role 走 SQL Editor 看全部 / 必要时清理。
--
-- calibration_note_audit 是同一类东西、同一个待遇。它存的是调教笔记每次写入的
-- before / append / after 三份全文，用途就是回答"为什么这条观察突然出现/消失
-- 了"——**能被改写或删除的审计流水回答不了这个问题**。它的 RLS 只有一条不分
-- 命令的 owner policy，把用户限制在自己的项目里，但拦不住他改写自己项目的历史；
-- 真正该拦住这件事的是这里少发两个权限。(codex review · aw#65)
--
-- ⚠️ 代码侧核对过：db.py 对这张表只有 insert / select / count，
-- **没有任何 update 或 delete**。删项目时的清理走 projects 的
-- ON DELETE CASCADE，而外键的级联动作是以**表 owner** 的权限执行的，
-- 不需要调用者持有 DELETE。所以收紧它不影响任何现有路径。
GRANT SELECT, INSERT ON user_logins            TO authenticated;
GRANT SELECT, INSERT ON calibration_note_audit TO authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON
    projects, batches, items, versions, memories, batch_metrics, user_logins,
    calibration_note_audit, generation_sessions, session_messages
    TO service_role;
-- ⚠️ ``calibration_note_audit`` 是 2026-08-26 补进来的 —— 它建于本块之前却一直
-- 不在名单里。现存的生产库看不出来(那张表建于 Supabase 授权口径变更前, 带着
-- 历史 GRANT), 坏的只有【新开的库】: db.py::log_calibration_audit 的写入是
-- ``except Exception: pass``, 于是新库上调教笔记的审计流水会**静默地一条都
-- 不留**, 没有任何东西报错。增量那一路见 migrations/007。

-- ─────────────────────────────────────────────────────────────────────────
-- 服务端聚合 RPC：batch_item_counts
--
-- 历史上 ``get_batch_item_counts`` 走 PostgREST 的 ``select("batch_id, status")
-- .in_("batch_id", batch_ids)``，把全部行拉到 client 在 Python 里 GROUP BY。
-- N 个 batch × 平均 5 个 item = 5N 行 payload；进入历史页时每次 rerun 都拉一
-- 次，浪费明显。改走 RPC 让 PG 服务端做 GROUP BY，只回 N 行聚合结果。
--
-- SECURITY INVOKER（默认）：函数以调用者身份执行，RLS 自动按 user_id 过滤；
-- 不需要在 SQL 里显式写 ``WHERE user_id = auth.uid()``。
-- ``STABLE``：同一事务内多次调用同参返回相同结果，PG 优化器可以缓存。
CREATE OR REPLACE FUNCTION batch_item_counts(batch_ids UUID[])
RETURNS TABLE(
    batch_id        UUID,
    total           BIGINT,
    approved        BIGINT,
    pending         BIGINT,
    needs_revision  BIGINT
)
LANGUAGE sql
STABLE
SECURITY INVOKER
AS $$
    SELECT
        i.batch_id,
        COUNT(*)                                                AS total,
        COUNT(*) FILTER (WHERE i.status = 'approved')           AS approved,
        COUNT(*) FILTER (WHERE i.status = 'pending')            AS pending,
        COUNT(*) FILTER (WHERE i.status = 'needs_revision')     AS needs_revision
    FROM items i
    WHERE i.batch_id = ANY(batch_ids)
    GROUP BY i.batch_id;
$$;
GRANT EXECUTE ON FUNCTION batch_item_counts(UUID[]) TO authenticated, service_role;

-- ─────────────────────────────────────────────────────────────────────────
-- R-029 (2026-05-22 audit · unindexed_foreign_keys): 给外键列补覆盖索引。
-- FK 列无索引时, 父表删除的级联清理 + 按 FK 的 JOIN/过滤要全表扫描, 大表会
-- 明显变慢。全部 IF NOT EXISTS 幂等。常用且基本非空的列用普通索引; 频繁为
-- NULL 且 ON DELETE SET NULL 的列用 partial(WHERE ... IS NOT NULL)缩小体积,
-- 仍覆盖"按该 FK 找引用行"的级联/JOIN 场景。
-- 当时数据量小(items~3.7k / versions~4.4k)收益不大, 提前建防患于未然。
CREATE INDEX IF NOT EXISTS batches_project_idx     ON batches(project_id);
CREATE INDEX IF NOT EXISTS items_batch_idx         ON items(batch_id);
CREATE INDEX IF NOT EXISTS versions_item_idx       ON versions(item_id);
CREATE INDEX IF NOT EXISTS batch_metrics_batch_idx ON batch_metrics(batch_id);
CREATE INDEX IF NOT EXISTS memories_project_idx
    ON memories(project_id) WHERE project_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS memories_source_batch_idx
    ON memories(source_batch_id) WHERE source_batch_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS session_messages_batch_idx
    ON session_messages(batch_id) WHERE batch_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS session_messages_item_idx
    ON session_messages(item_id) WHERE item_id IS NOT NULL;

-- ═════════════════════════════════════════════════════════════════════════
-- R-018 (2026-05-22 audit): DB-backed job 队列 —— 取代 Streamlit 进程内
-- daemon thread。daemon thread 在进程 reload / 容器滚动 / OOM 被 kill 时会把
-- 正在跑的 batch 丢掉（UI 显示 running 实际已死）。jobs 表 + 独立 worker 进程
-- 让任务跨进程重启存活: worker 用 claim_one_job()（FOR UPDATE SKIP LOCKED）
-- 原子领取, 心跳超时由 sweeper 退回重试。Phase 1 仅 'noop' handler 验证连通性,
-- 'generate_batch' / 'quick_gen' 留 Phase 2。详见 worker.py。
CREATE TABLE IF NOT EXISTS jobs (
    id               UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    kind             TEXT NOT NULL,                  -- 'generate_batch' / 'quick_gen' / 'noop'
    payload          JSONB NOT NULL DEFAULT '{}'::jsonb,
    status           TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','claimed','running','success','failed','cancelled')),
    priority         INTEGER NOT NULL DEFAULT 0,     -- 高优先先领（用户触发 > 后台任务）
    attempts         INTEGER NOT NULL DEFAULT 0,
    max_attempts     INTEGER NOT NULL DEFAULT 3,
    progress_pct     INTEGER NOT NULL DEFAULT 0,
    progress_message TEXT,
    result           JSONB,
    error_text       TEXT,
    claimed_by       TEXT,                           -- worker id
    claimed_at       TIMESTAMPTZ,
    started_at       TIMESTAMPTZ,
    heartbeat_at     TIMESTAMPTZ,
    finished_at      TIMESTAMPTZ,
    next_retry_at    TIMESTAMPTZ,                    -- 退避重试: 早于此不领
    -- user_id / project_id 是裸 UUID（不设 FK，同 R-012 跨表松耦合哲学）:
    -- jobs 是瞬时表, 不需要随项目级联删; 也省掉又一个 FK-without-index。
    user_id          UUID NOT NULL,
    project_id       UUID,
    created_at       TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE jobs ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS jobs_owner ON jobs;
-- 用户只能看/插/改/删自己的 job（UI 取消 = UPDATE status='cancelled'）。
-- worker 用 service_role 绕 RLS, 能领取任意用户的 pending job。
-- auth.uid() 包成 (select ...) 同 R-029, 避免每行重算。
CREATE POLICY jobs_owner ON jobs
    USING (user_id = (select auth.uid()))
    WITH CHECK (user_id = (select auth.uid()));
-- 领取热路径: 只扫 pending, 按 priority 高→低、created_at 早→晚。
CREATE INDEX IF NOT EXISTS jobs_pending_idx
    ON jobs(priority DESC, created_at) WHERE status = 'pending';
-- sweeper 扫心跳超时的 claimed/running 行。
CREATE INDEX IF NOT EXISTS jobs_active_heartbeat_idx
    ON jobs(heartbeat_at) WHERE status IN ('claimed','running');
-- UI 列某用户的 job。
CREATE INDEX IF NOT EXISTS jobs_user_idx ON jobs(user_id, created_at DESC);
GRANT SELECT, INSERT, UPDATE, DELETE ON jobs TO authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON jobs TO service_role;

-- claim_one_job: 原子领取一个待处理 job。FOR UPDATE SKIP LOCKED 保证多 worker
-- 副本并发领取不会抢到同一行（撞锁的直接跳过该行往下找）。领到后置 running +
-- attempts+1 + 记 worker / 时间戳。无可领时返回 0 行。
-- 仅授予 service_role（worker 身份）; 普通用户不能领 job。
CREATE OR REPLACE FUNCTION claim_one_job(_worker_id TEXT, _kinds TEXT[] DEFAULT NULL)
RETURNS SETOF jobs
LANGUAGE plpgsql
AS $$
DECLARE
    v_job jobs;
BEGIN
    SELECT * INTO v_job
    FROM jobs
    WHERE status = 'pending'
      AND (next_retry_at IS NULL OR next_retry_at <= now())
      AND (_kinds IS NULL OR kind = ANY(_kinds))
    ORDER BY priority DESC, created_at ASC
    FOR UPDATE SKIP LOCKED
    LIMIT 1;

    IF NOT FOUND THEN
        RETURN;
    END IF;

    UPDATE jobs
    SET status       = 'running',
        attempts     = attempts + 1,
        claimed_by   = _worker_id,
        claimed_at   = now(),
        started_at   = COALESCE(started_at, now()),
        heartbeat_at = now()
    WHERE id = v_job.id
    RETURNING * INTO v_job;

    RETURN NEXT v_job;
END;
$$;
REVOKE ALL ON FUNCTION claim_one_job(TEXT, TEXT[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION claim_one_job(TEXT, TEXT[]) TO service_role;

-- ══════════════════════════════════════════════════════════════════════
-- deskcore(写作台内核 MCP 服务)的四张表 —— TV D-041 / R-034
--
-- Streamlit 界面停用后, 写作能力经 deskcore 挂到 WorkBuddy / Claude Code /
-- CodeBuddy。这四张表是外置后【新增】的能力, 现有 8 张表一行不动。
-- 增量迁移见 migrations/001_deskcore.sql(给已存在的库)。
-- ══════════════════════════════════════════════════════════════════════

-- 发牌台账: 记录每个项目抽过哪些创作坐标组合, 供跨批次避重。
-- 根因: generator._assign_slot_coordinates(:1301) 只在单批内去重, 且已被移除
-- 成死代码(:1576-1584)。跨批次没有任何"用过没有"的持久记录 —— 模型是无状态的,
-- 光靠提示词让它"注意不要重复"做不到。
CREATE TABLE IF NOT EXISTS angle_ledger (
    id                  UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    project_id          UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    angle_key           TEXT NOT NULL,
    dims                JSONB NOT NULL DEFAULT '{}'::jsonb,
    drawn_by            UUID,
    drawn_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    -- NULL = 抽了但没写成稿(占位, 按时间自然过期);
    -- 非 NULL = 真产出了稿子, 是"用掉了"的强证据。两者避重时效不同。
    consumed_version_id UUID,
    consumed_at         TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS angle_ledger_project_key_idx
    ON angle_ledger (project_id, angle_key);
CREATE INDEX IF NOT EXISTS angle_ledger_project_drawn_idx
    ON angle_ledger (project_id, drawn_at DESC);
ALTER TABLE angle_ledger ENABLE ROW LEVEL SECURITY;

-- 成稿指纹库: 持久 / 全量 / 跨人 / 跨批次的查重底座。
-- 根因: app.py:1024 的 queue_embeddings 是 worker 进程内的内存字典, 进程一重启
-- 就空了(jobs 表那条迁移的存在本身就说明进程重启很频繁); 而且只比标题。
CREATE TABLE IF NOT EXISTS draft_fingerprints (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    project_id      UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    version_id      UUID,
    user_id         UUID,
    title           TEXT NOT NULL DEFAULT '',
    opening         TEXT NOT NULL DEFAULT '',
    -- 与 versions.embedding 同一个模型(见 dedup.EMBEDDING_MODEL), 可互比
    title_embedding vector(768),
    -- 产出上面那个向量的模型名。NULL = 这行没有向量。
    -- ⚠️ 换 embedding 供应商时唯一的救命稻草: 跨模型算余弦是垃圾且【不报错】,
    -- 没有这一列, 迁移期新旧向量混在一张表里, 查重会安静地失灵。
    -- 完整理由见 migrations/001_deskcore.sql 里这一列的 COMMENT。
    embedding_model TEXT,
    -- 正文首个非空行前 25 字规范化后的 sha256 前 16 位。标题换了也能抓。
    -- 空开头存空串而不是 sha16("") —— 否则所有 title-only 的行会互相"精确撞车"。
    opening_hash    TEXT,
    -- 正文四字串 shingle 的 hash 采样, 抓"换了词还是同一篇"的换皮改写
    ngram_hashes    TEXT[] NOT NULL DEFAULT '{}',
    angle_key       TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE draft_fingerprints ADD COLUMN IF NOT EXISTS embedding_model TEXT;
CREATE INDEX IF NOT EXISTS draft_fp_project_created_idx
    ON draft_fingerprints (project_id, created_at DESC);
CREATE INDEX IF NOT EXISTS draft_fp_embedding_model_idx
    ON draft_fingerprints (project_id, embedding_model)
    WHERE title_embedding IS NOT NULL;
CREATE INDEX IF NOT EXISTS draft_fp_opening_hash_idx
    ON draft_fingerprints (project_id, opening_hash) WHERE opening_hash IS NOT NULL;
CREATE INDEX IF NOT EXISTS draft_fp_ngram_gin_idx
    ON draft_fingerprints USING GIN (ngram_hashes);
CREATE INDEX IF NOT EXISTS draft_fp_embedding_idx
    ON draft_fingerprints USING ivfflat (title_embedding vector_cosine_ops)
    WITH (lists = 100);
ALTER TABLE draft_fingerprints ENABLE ROW LEVEL SECURITY;

-- 个人调校笔记(私有层)。projects.calibration_notes 保留为【项目级共享基线】,
-- 本表是【个人叠加层】—— 隔离口径: 项目规则团队共享 + 个人风格私有。
CREATE TABLE IF NOT EXISTS user_calibration_notes (
    project_id  UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    user_id     UUID NOT NULL,
    notes       TEXT NOT NULL DEFAULT '',
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (project_id, user_id)
);
ALTER TABLE user_calibration_notes ENABLE ROW LEVEL SECURITY;

-- 手动精修 diff 的原始存放处(私有层)。
-- 为什么存原始 diff 而不只存蒸馏后的笔记: memory.generate_calibration_notes(:1154)
-- 的【信号 A · 手动精修差异】是最高权重信号。只留蒸馏结果的话, 换了蒸馏 prompt
-- 或想重算就没有料了 —— 笔记是导出物, diff 才是事实。
-- 只收【人真的动手改了】的对子; 未改就通过的稿子不算教学材料(memory.py:1191-1194
-- 明确拒绝从那里学, 否则模型会从偶然选择里编造风格规则)。
CREATE TABLE IF NOT EXISTS style_edits (
    id          UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    project_id  UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    user_id     UUID NOT NULL,
    ai_title    TEXT NOT NULL DEFAULT '',
    ai_body     TEXT NOT NULL DEFAULT '',
    my_title    TEXT NOT NULL DEFAULT '',
    my_body     TEXT NOT NULL DEFAULT '',
    note        TEXT,
    distilled   BOOLEAN NOT NULL DEFAULT FALSE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS style_edits_owner_idx
    ON style_edits (project_id, user_id, created_at DESC);
ALTER TABLE style_edits ENABLE ROW LEVEL SECURITY;

-- ── 上面四张表的表级 GRANT ───────────────────────────────────────────
-- 2026-08-26 补, 与 migrations/001_deskcore.sql:4.5 / migrations/007 同一条。
-- 原来这四张表**一行 GRANT 都没有**, 而生产库上的症状是 deskcore 除
-- list_projects 外每个工具都挂在 42501: permission denied for table
-- draft_fingerprints。
--
-- 为什么会漏: ``service_role`` 绕过 RLS 但**不绕过表级 GRANT**, 两套独立机制。
-- 它在 public schema 下看着无所不能, 是因为 Supabase 给 public 配了 default
-- privileges; ``autowriter`` 是本仓自建 schema, 没有这份默认授权。
--
-- 只给 service_role: 这四张表唯一的调用方是 deskcore(service key 连库, 归属
-- 隔离在 deskcore/core.py::assert_project_access 做)。Streamlit 界面已停用,
-- authenticated 一行都不需要。
GRANT SELECT, INSERT, UPDATE, DELETE ON
    angle_ledger, draft_fingerprints, user_calibration_notes, style_edits
    TO service_role;

-- items.updated_at: 人工决策(status / example_label)的最后变更时间。
-- 补 TV scripts/sync_autowriter_decisions_to_prepublish.py:36-40 记的缺陷 ——
-- 没这列只能按 created_at 过滤, 迟到的人工决策会漏收。
ALTER TABLE items ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ DEFAULT NOW();
CREATE INDEX IF NOT EXISTS items_updated_at_idx ON items (updated_at DESC);

CREATE OR REPLACE FUNCTION _deskcore_touch_updated_at()
RETURNS TRIGGER LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
    NEW.updated_at := NOW();
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS deskcore_user_calib_updated_at ON user_calibration_notes;
CREATE TRIGGER deskcore_user_calib_updated_at
    BEFORE UPDATE ON user_calibration_notes
    FOR EACH ROW EXECUTE FUNCTION _deskcore_touch_updated_at();

-- WHEN 条件必须和 migrations/001_deskcore.sql 保持一致(那边有完整理由):
-- items 上还有 save_feedback_draft/save_manual_edit_draft 这类【打字即写】的
-- 路径, 无条件触发会让 updated_at 变成"最后一次自动存草稿", 而不是这一列
-- 定义的"人工决策最后变更时间"。
DROP TRIGGER IF EXISTS deskcore_items_updated_at ON items;
CREATE TRIGGER deskcore_items_updated_at
    BEFORE UPDATE ON items
    FOR EACH ROW
    WHEN (OLD.status IS DISTINCT FROM NEW.status
       OR OLD.example_label IS DISTINCT FROM NEW.example_label)
    EXECUTE FUNCTION _deskcore_touch_updated_at();

-- ── deskcore 发牌的原子预留 ──────────────────────────────────────────
-- 为什么需要它: draw_angles 原本是"读避重集 → Python 里挑 → 插入"三步。
-- 两个队友同时给同一项目发牌, 会各自读到"这个组合没用过"、各自插入成功,
-- 同一个角度被两批同时用掉 —— 而两边都报告成功, 跨批次唯一性的承诺破了。
-- 台账上只有非唯一索引, 拦不住。
--
-- 这里把三步收进一个事务, 用事务级 advisory lock 把【同一项目】的发牌串行化
-- (不同项目互不阻塞, 事务结束自动释放)。与 claim_one_job 的
-- FOR UPDATE SKIP LOCKED 是同一思路: 并发正确性交给数据库, 不靠应用层自觉。
--
-- _candidates: [{"angle_key": "...", "dims": {...}}, ...] 按优先级排好序,
--              过量供给(调用方给远多于 _want 的候选), 函数取前 _want 个可用的。
CREATE OR REPLACE FUNCTION deskcore_reserve_angles(
    _project_id UUID,
    _candidates JSONB,
    _drawn_by   UUID,
    _want       INT,
    _avoid_days INT DEFAULT 30
)
RETURNS TABLE(reserved_key TEXT, reserved_dims JSONB)
LANGUAGE plpgsql
-- 与 migrations/001_deskcore.sql 保持一致。fresh install 走本文件、已有库走
-- migrations/ —— 只改一边的话, 新建的库照旧 function_search_path_mutable
-- 且保留可变 search_path。(codex aw#57 review; migrations/README 也写了
-- "加表/加列必须两边都改", 函数同理)
SET search_path = pg_catalog, autowriter, extensions
-- ⚠️ autowriter 必须在里面(codex review 2026-08-24)。本文件里的表名一律**不带
-- schema 前缀**(整段 SQL 靠 search_path 解析), 而函数自己的 SET search_path
-- 会覆盖调用方的 —— 只写 pg_catalog+extensions 的话, 函数体里的 draft_fingerprints
-- 在【运行时】解析不到, 报 relation ... does not exist。
-- 最坏的是它怎么失败: 那句报错里带 "does not exist", 而 store.rpc_missing 的判据
-- 正好认这个词 —— 于是 check_drafts 会把"函数在、只是找不到表"当成"迁移没跑",
-- 静默退回 Python 慢路径, 永远不报警。
-- (migrations/*.sql 走的是另一条路: 那边表名全限定成 autowriter.*, 所以只需
--  pg_catalog+extensions。两边各自自洽即可, 但不能混。)
AS $$
DECLARE
    cand  JSONB;
    k     TEXT;
    taken INT := 0;
BEGIN
    IF _want <= 0 THEN
        RETURN;
    END IF;

    PERFORM pg_advisory_xact_lock(hashtext('deskcore_draw:' || _project_id::text));

    FOR cand IN SELECT * FROM jsonb_array_elements(_candidates) LOOP
        EXIT WHEN taken >= _want;
        k := cand->>'angle_key';
        CONTINUE WHEN k IS NULL OR k = '';

        -- 已产出成稿且仍在避重窗内 → 跳过。按 consumed_at 而不是 drawn_at:
        -- 审稿定稿常拖几天, 按 drawn_at 会让刚定稿的角度立刻可被重用。
        CONTINUE WHEN EXISTS (
            SELECT 1 FROM angle_ledger al
             WHERE al.project_id = _project_id
               AND al.angle_key  = k
               AND al.consumed_version_id IS NOT NULL
               AND al.consumed_at >= now() - make_interval(days => _avoid_days));

        -- 抽了还没写的占位, 1 天内 → 跳过。占位不该长期占坑, 否则连点几次
        -- 发牌就把组合空间锁死。
        CONTINUE WHEN EXISTS (
            SELECT 1 FROM angle_ledger al
             WHERE al.project_id = _project_id
               AND al.angle_key  = k
               AND al.consumed_version_id IS NULL
               AND al.drawn_at >= now() - interval '1 day');

        INSERT INTO angle_ledger (project_id, angle_key, dims, drawn_by)
        VALUES (_project_id, k, COALESCE(cand->'dims', '{}'::jsonb), _drawn_by);

        taken         := taken + 1;
        reserved_key  := k;
        reserved_dims := COALESCE(cand->'dims', '{}'::jsonb);
        RETURN NEXT;
    END LOOP;
END;
$$;

-- 只给 service_role。deskcore 是唯一调用方; 不加约束的话任何能访问 PostgREST
-- RPC 的角色都能往别人项目的台账里塞行(同 claim_one_job 的权限处理)。
REVOKE ALL ON FUNCTION deskcore_reserve_angles(UUID, JSONB, UUID, INT, INT) FROM PUBLIC;
REVOKE ALL ON FUNCTION deskcore_reserve_angles(UUID, JSONB, UUID, INT, INT) FROM anon;
REVOKE ALL ON FUNCTION deskcore_reserve_angles(UUID, JSONB, UUID, INT, INT) FROM authenticated;
GRANT EXECUTE ON FUNCTION deskcore_reserve_angles(UUID, JSONB, UUID, INT, INT) TO service_role;

-- ── deskcore 定稿入库的原子查重 ────────────────────────────────────────
-- 为什么需要: check_drafts 和 commit_drafts 是两次独立调用。两个队友各自 check
-- 时都看到同一份旧指纹集、双双 pass, 然后各自 commit —— 两篇撞车的稿子都进了库,
-- 跨人硬闸形同虚设。发牌那边已经用 advisory lock 串行化了, 这边不能留着。
--
-- 本函数在同一个事务里【重新查一遍 + 插入】, 用与 draw 相同的 project 级
-- advisory lock 串行化。只做【确定性】信号(开头精确 + 四字串 Jaccard)——
-- 标题语义那一路要 pgvector 距离算子, 且历史行可能没有向量, 留在 Python 侧的
-- check_drafts 里做; 这里挡住的是竞态窗口里最可能撞的那两类。
--
-- 返回每条的结果: inserted / rejected + 撞了谁。调用方据此告诉用户哪几条要重写。
-- ⚠️ **先 DROP 掉历史签名, 再 CREATE。** `CREATE OR REPLACE` 在参数表变了的时候
--    【不报错】—— 它安静地新建一个重载(实测 PG 16.13: 返回类型变了才报
--    `cannot change return type`, 参数变了一句话都不说)。migrations/001 建的是
--    4 参版, 链条上由 005:259 删掉; 但一个停在 001..004 的库重跑本文件时, 那一版
--    还在, 于是库里同时有 4 参和 6 参两个重载, 4 参调用当场 `is not unique`。
--    这句在全新库上是干净 no-op。
DROP FUNCTION IF EXISTS autowriter.deskcore_commit_fingerprints(UUID, JSONB, UUID, NUMERIC);

-- ⚠️ 下面这一整块与 migrations/019_dedup_gin_first.sql 里的**字节级相同**, 是原样复制过来的
--    (005 那一版, 019 只换了取候选的那一步)。
--    改那边就把整块重新复制过来, 不要只补差异 —— tests/test_baseline_parity.py
--    用字符串相等来守这件事, 漏一处它会红。(2026-09-16: 基线曾停在旧形态,
--    而完整链条上后面的增量会把它盖掉, 所以 sql_parity_check 发现不了。)
-- ⚠️ 重建这个函数会冲掉 023 的 enable_seqscan = off: 本文件在 deskcore_check_drafts 的授权后面再加一次(见那里)。
CREATE OR REPLACE FUNCTION autowriter.deskcore_commit_fingerprints(
    _project_id         UUID,
    _rows               JSONB,
    _user_id            UUID,
    _ngram_hard         NUMERIC DEFAULT 0.35,
    _contain_hard       NUMERIC DEFAULT 0.60,
    _contain_min_sample INT     DEFAULT 15
)
RETURNS TABLE(idx INT, status TEXT, collided_with TEXT, detail TEXT)
LANGUAGE plpgsql
SET search_path = pg_catalog, extensions   -- ::vector 需要 extensions
AS $$
DECLARE
    r        JSONB;
    i        INT := -1;
    ng       TEXT[];
    ng_max   TEXT;
    oh       TEXT;
    hit      RECORD;
    best_j   NUMERIC;
    best_t   TEXT;
    best_c   NUMERIC;
    best_ct  TEXT;
    best_cs  INT;
    open_hit BOOLEAN;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('deskcore_draw:' || _project_id::text));

    FOR r IN SELECT * FROM jsonb_array_elements(_rows) LOOP
        i := i + 1;
        oh := r->>'opening_hash';
        SELECT COALESCE(array_agg(x), '{}') INTO ng
          FROM jsonb_array_elements_text(COALESCE(r->'ngram_hashes','[]'::jsonb)) x;
        ng_max := (SELECT max(x) FROM unnest(ng) x);

        -- ① 开头精确撞车
        -- ⚠️ 空开头(正文为空的 title-only 稿)不参与这一条。Python 侧
        -- fp.opening_hash 现在对空开头返回空串, 这里把空串和 NULL 一起排除 ——
        -- 否则所有 title-only 的行会互相"精确撞车", 而 opening_exact 是单独
        -- 就判死的强信号, 没有任何东西兜得住这个误伤。(codex review)
        open_hit := FALSE;
        IF oh IS NOT NULL AND oh <> '' THEN
            SELECT TRUE, f.title INTO open_hit, best_t
              FROM autowriter.draft_fingerprints f
             WHERE f.project_id = _project_id
               AND f.opening_hash = oh
               AND f.opening_hash <> ''
             LIMIT 1;
            -- 撞上的那行标题本身可能为空, 所以判据用 open_hit 而不是 best_t。
            open_hit := COALESCE(open_hit, FALSE);
        END IF;
        IF open_hit THEN
            idx := i; status := 'rejected';
            collided_with := best_t; detail := '正文开头与库中已有稿件完全一致';
            RETURN NEXT;
            CONTINUE;
        END IF;

        -- ② 四字串: Jaccard 与包含度同一次扫描算完, 口径与 deskcore_check_drafts
        --    完全一致(受限子域 + bottom-k 标准估计式)。
        best_j := 0; best_t := NULL;
        best_c := 0; best_ct := NULL; best_cs := 0;
        IF ng_max IS NOT NULL THEN
            FOR hit IN
                -- ⚠️ 候选先走 GIN、再筛项目(migrations/019): MATERIALIZED 和
                --    (SELECT ng) 缺一不可, 理由见 deskcore_check_drafts 的 cand。
                WITH cand AS MATERIALIZED (
                    SELECT f.title, f.ngram_hashes AS hs, f.project_id AS pid
                      FROM autowriter.draft_fingerprints f
                     WHERE f.ngram_hashes && (SELECT ng)
                )
                SELECT c.title,
                       m.inter::numeric / NULLIF(m.uni, 0)     AS j,
                       m.inter::numeric / NULLIF(m.smaller, 0) AS c,
                       m.smaller::int                          AS smaller,
                       m.uni::int                              AS uni
                  FROM cand c
                  CROSS JOIN LATERAL (
                      SELECT LEAST(ng_max, (SELECT max(x) FROM unnest(c.hs) x)) AS t
                  ) tt
                  CROSS JOIN LATERAL (
                      SELECT count(*) FILTER (WHERE g.in_a AND g.in_b) AS inter,
                             count(*)                                  AS uni,
                             LEAST(count(*) FILTER (WHERE g.in_a),
                                   count(*) FILTER (WHERE g.in_b))     AS smaller
                        FROM (
                            SELECT z.h, bool_or(z.src = 'a') AS in_a,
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
            LOOP
                -- Jaccard 看并集样本量, 包含度看 min —— 两个下限用同一个数,
                -- 但量的是不同的东西。见 check 侧 jbest 上面那段注释。
                IF hit.j IS NOT NULL AND hit.uni >= _contain_min_sample
                   AND hit.j > best_j THEN
                    best_j := hit.j; best_t := hit.title;
                END IF;
                -- 包含度记它自己的最佳命中: 抄袭源和"用词最像的那篇"经常不是
                -- 同一条, 报错时要指对人。
                -- ⚠️ 样本量先过闸再比大小(与 check 侧的 cbest、Python 侧
                --    core.py 同一口径)。否则一条只撞上一个低位 hash 的无关
                --    历史稿会以 c=1.0/样本量=1 当选, 把真正的抄袭源挤掉,
                --    随后又因样本量不足被下面那个 IF 放行。
                IF hit.c IS NOT NULL AND hit.smaller >= _contain_min_sample
                   AND hit.c > best_c THEN
                    best_c := hit.c; best_ct := hit.title; best_cs := hit.smaller;
                END IF;
            END LOOP;
        END IF;
        IF best_j >= _ngram_hard THEN
            idx := i; status := 'rejected'; collided_with := best_t;
            detail := format('正文与库中已有稿件大面积重合(四字串 Jaccard=%s)', round(best_j, 3));
            RETURN NEXT;
            CONTINUE;
        END IF;
        -- 样本量不够就不发言 —— 与 Python 侧 CONTAIN_MIN_SAMPLE 同一口径。
        -- 这一路刻意 fail-open: 样本量小的时候无关稿子也能撞出高包含度,
        -- 按硬闸处理就是误杀。理由见 deskcore/fingerprint.py 的注释。
        IF best_cs >= _contain_min_sample AND best_c >= _contain_hard THEN
            idx := i; status := 'rejected'; collided_with := best_ct;
            detail := format('正文有 %s%% 的四字串出现在库中已有稿件里(照搬长稿)',
                             round(best_c * 100, 1));
            RETURN NEXT;
            CONTINUE;
        END IF;

        INSERT INTO autowriter.draft_fingerprints
            (project_id, version_id, user_id, title, opening,
             title_embedding, embedding_model, opening_hash, ngram_hashes, angle_key)
        VALUES (
            _project_id,
            NULLIF(r->>'version_id','')::uuid,
            _user_id,
            COALESCE(r->>'title',''),
            COALESCE(r->>'opening',''),
            CASE WHEN r->'title_embedding' IS NULL OR jsonb_typeof(r->'title_embedding') = 'null'
                 THEN NULL ELSE (r->>'title_embedding')::vector END,
            NULLIF(r->>'embedding_model',''),
            oh,
            ng,
            NULLIF(r->>'angle_key','')
        );

        -- ⚠️ 这个字面量是**跨语言契约**: deskcore/core.py 按
        --    COMMIT_STATUS_INSERTED('inserted') 数 written、并据此给角度台账
        --    销账。曾经这里写成 'written', 后果不是报错 —— 是每次成功入库都
        --    报 written=0、一条角度都不销账(同一坐标可以被无限次抽到), 全程
        --    没有任何异常。改这个词之前先改 core.py 的那个常量。
        idx := i; status := 'inserted'; collided_with := NULL; detail := NULL;
        RETURN NEXT;
    END LOOP;
END;
$$;

REVOKE ALL ON FUNCTION autowriter.deskcore_commit_fingerprints(UUID, JSONB, UUID, NUMERIC, NUMERIC, INT) FROM PUBLIC;
REVOKE ALL ON FUNCTION autowriter.deskcore_commit_fingerprints(UUID, JSONB, UUID, NUMERIC, NUMERIC, INT) FROM anon;
REVOKE ALL ON FUNCTION autowriter.deskcore_commit_fingerprints(UUID, JSONB, UUID, NUMERIC, NUMERIC, INT) FROM authenticated;
GRANT EXECUTE ON FUNCTION autowriter.deskcore_commit_fingerprints(UUID, JSONB, UUID, NUMERIC, NUMERIC, INT) TO service_role;

-- ── deskcore 查重比对下推(审计 SUP-002 / ROB-004 / ROB-011) ─────────────
-- 原来是把整个项目的指纹(4000 行 × 768 维)拉进 Python 再逐对算余弦: 百 MB 级
-- 传输 + 三千万次乘加, 单次数十秒, 而且占着 uvicorn 线程池的一个槽 ——
-- 池子占满 /health 就跟着排队, 平台健康检查超时重启容器, 正在跑的调用全断。
-- 三条审计发现是同一个根因。
--
-- ⚠️ 余弦这一路刻意【不走 draft_fp_embedding_idx】(上面那个 ivfflat)。
-- ivfflat 是近似最近邻(默认 probes=1 只扫一个桶), 对查重硬闸是致命的 ——
-- 漏掉的那条正是要拦下的重复稿, 且不报错。这里 ORDER BY 的是子查询算好的
-- 别名 sim, 不是 `title_embedding <=> v` —— pgvector 的索引只认后一种形态,
-- 换成前者规划器必然走顺序扫描, 精确且可预期。完整理由见 migrations/004。
-- ⚠️ **先 DROP 掉 2 参旧签名, 再 CREATE。** 同上: 参数表变了时 `CREATE OR REPLACE`
--    不报错, 只是多一个重载。2026-09-16 之前的基线建的正是 2 参版, 所以**任何一个
--    用旧基线起过、又没跑到 005 的库**(包括 migrations/README 承诺的「只跑 000」那条
--    fresh install 路径)重跑本文件之后, 库里会同时有 2 参和 3 参两个
--    `deskcore_check_drafts` —— 实测两参调用当场
--    `function autowriter.deskcore_check_drafts(uuid, jsonb) is not unique`。
--    链条上 005:63 删的就是它, 但那条只有跑到 005 才生效。这句在全新库上是干净 no-op。
DROP FUNCTION IF EXISTS autowriter.deskcore_check_drafts(UUID, JSONB);

-- ⚠️ 下面这一整块与 migrations/019_dedup_gin_first.sql 里的**字节级相同**, 是原样复制过来的
--    (008 那一版, 019 只换了取候选的那一步)。
--    改那边就把整块重新复制过来, 不要只补差异 —— tests/test_baseline_parity.py
--    用字符串相等来守这件事, 漏一处它会红。(2026-09-16: 基线曾停在旧形态,
--    而完整链条上后面的增量会把它盖掉, 所以 sql_parity_check 发现不了。)
-- ⚠️ 重建这个函数会冲掉 023 的 enable_seqscan = off: 本文件在 deskcore_check_drafts 的授权后面再加一次(见那里)。
CREATE OR REPLACE FUNCTION autowriter.deskcore_check_drafts(
    _project_id UUID,
    -- [{opening_hash, ngram_hashes, title_embedding}, ...]
    -- title_embedding 可以是 null(本批算不出向量), 那一路直接跳过。
    _rows       JSONB,
    -- 包含度那一路的有效样本量下限。真正生效的值由 Python 侧传下来
    -- (fingerprint.CONTAIN_MIN_SAMPLE), 这里的 DEFAULT 只是让手动在 SQL
    -- 控制台里调用时不至于报缺参 —— 两边写死两份就迟早对不上。
    _contain_min_sample INT DEFAULT 15
)
RETURNS TABLE(
    idx          INT,
    best_sim     NUMERIC,   -- 标题语义余弦的最大值; 没有可比向量时 0
    sim_title    TEXT,
    best_j       NUMERIC,   -- 正文四字串 Jaccard 的最大值(bottom-k 无偏估计)
    j_title      TEXT,
    open_exact   BOOLEAN,   -- 正文开头精确撞车
    open_title   TEXT,
    best_c       NUMERIC,   -- 正文四字串包含度的最大值(审计 COR-014)
    c_title      TEXT,
    c_sample     INT        -- 上面那次估计的有效样本量; 太小则调用方不采信
)
LANGUAGE plpgsql
STABLE
SET search_path = pg_catalog, extensions   -- ::vector 需要 extensions
AS $$
DECLARE
    r      JSONB;
    i      INT := -1;
    ng     TEXT[];
    ng_max TEXT;
    oh     TEXT;
    v      vector;
    -- 产出本批向量的模型名。NULL = 调用方没带(老客户端), 走兼容路径。
    _model TEXT;
BEGIN
    FOR r IN SELECT * FROM jsonb_array_elements(_rows) LOOP
        i := i + 1;
        idx := i;
        best_sim := 0; sim_title := NULL;
        best_j := 0;   j_title := NULL;
        best_c := 0;   c_title := NULL;  c_sample := 0;
        open_exact := FALSE; open_title := NULL;

        oh := NULLIF(r->>'opening_hash', '');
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

        -- ① 开头精确撞车。oh 为空 = 这篇没有正文开头, 空 == 空【不算撞车】
        --    (否则所有 title-only 的稿子会互相"精确撞车", 见 fp.opening_hash)。
        IF oh IS NOT NULL THEN
            SELECT f.title INTO open_title
              FROM autowriter.draft_fingerprints f
             WHERE f.project_id = _project_id AND f.opening_hash = oh
             LIMIT 1;
            open_exact := open_title IS NOT NULL;
        END IF;

        -- ② 正文四字串: Jaccard 与包含度**同一次扫描**算完, 各取各的最佳命中。
        --    GIN 的 && 先粗筛 —— 没有交集的行两个指标都是 0, 不可能成为最大值。
        IF ng_max IS NOT NULL THEN
            -- ⚠️ 逐行用 LATERAL 往下传, **不要**把中间结果拆成两个 CTE 再按
            --    title join 回去 —— title 不唯一(同一个项目里重名的历史稿很
            --    常见), 那样会扇出成笛卡尔积, 指标全错而且不报错。
            -- ⚠️ 候选先走 GIN(draft_fp_ngram_gin_idx)、再筛项目(migrations/019)。
            --    下面两样缺一不可, 别"简化"回去:
            --    · MATERIALIZED —— 不让项目条件推回这一层。推回去的话计划器按
            --      项目索引取出整个项目的行、再逐行比 &&(千行的项目一篇 0.4 秒)。
            --    · (SELECT ng) —— 把数组的值对计划器藏起来。直接写 ng 的话, 每条
            --      连接头几次执行按实际数组估行数、选全表顺序扫描(一篇要几秒);
            --      用 OFFSET 0 当栅栏同样会走到顺序扫描。
            --    候选集不变: 还是同一个 && 条件、同一个项目条件, 只是先后换了。
            WITH cand AS MATERIALIZED (
                SELECT f.title, f.ngram_hashes AS hs, f.project_id AS pid
                  FROM autowriter.draft_fingerprints f
                 WHERE f.ngram_hashes && (SELECT ng)
            ),
            metrics AS (
                SELECT c.title,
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
            ),
            -- ⚠️ 两路的最佳命中必须在【同一条语句】里取完。WITH 的作用域只有
            --    一条语句 —— 拆成两条 SELECT 的话第二条会报 relation "metrics"
            --    does not exist。(在真 PostgreSQL 上跑才发现的; 光看代码
            --    和 py_compile 都看不出来。)
            -- Jaccard 自己的样本量下限是**并集**大小(而不是包含度用的
            -- min(|a|,|b|)) —— 两者不能混用, 理由见 fingerprint.sketch_overlap
            -- 的注释: 短稿 vs 超长历史稿时 min 只有两三个但 union 有几百,
            -- 那是正常形态; 真正不可用的是**两边都塌到个位数**的时候。
            jbest AS (
                SELECT x.title, x.j FROM (
                    SELECT m.title, m.inter / NULLIF(m.uni, 0) AS j
                      FROM metrics m WHERE m.uni >= _contain_min_sample
                ) x WHERE x.j IS NOT NULL ORDER BY x.j DESC, x.title LIMIT 1
            ),
            -- ⚠️ 样本量的判据必须在 ORDER BY 之前。原来是先按 c 取冠军、把
            --    冠军的样本量一起返回给调用方事后判断 —— 一条毫不相关、只跟
            --    本稿撞上一个低位 hash 的历史稿能拿到 c=1.0 / 样本量=1, 压过
            --    真正的抄袭源(c=0.9 / 样本量>=15); 冠军随后因样本量不足被丢掉,
            --    真命中根本没进过决赛, 照搬长稿的稿子就这么放行了。
            --    Python 侧 core.py 的两处 `if s >= CONTAIN_MIN_SAMPLE` 同口径。
            cbest AS (
                SELECT x.title, x.c, x.smaller FROM (
                    SELECT m.title, m.inter / NULLIF(m.smaller, 0) AS c,
                           m.smaller::int AS smaller
                      FROM metrics m
                ) x WHERE x.c IS NOT NULL AND x.smaller >= _contain_min_sample
                  ORDER BY x.c DESC, x.title LIMIT 1
            )
            SELECT (SELECT b.j FROM jbest b), (SELECT b.title FROM jbest b),
                   (SELECT b.c FROM cbest b), (SELECT b.title FROM cbest b),
                   (SELECT b.smaller FROM cbest b)
              INTO best_j, j_title, best_c, c_title, c_sample;
            best_j := COALESCE(best_j, 0);
            best_c := COALESCE(best_c, 0);
            c_sample := COALESCE(c_sample, 0);
        END IF;

        -- ③ 标题语义余弦。见 migrations/004 的文件头: ORDER BY 的是别名 sim,
        --    不是距离算子 —— 刻意绕开 ivfflat 的近似最近邻。
        IF v IS NOT NULL THEN
            SELECT t.title, t.sim INTO sim_title, best_sim
              FROM (
                SELECT f.title, 1 - (f.title_embedding <=> v) AS sim
                  FROM autowriter.draft_fingerprints f
                 WHERE f.project_id = _project_id
                   AND f.title_embedding IS NOT NULL
                   -- ⚠️ 按模型隔离(migrations/008)。跨模型算余弦出来的数是
                   --    噪声, 而且【不报错】—— 既会放过真重复, 也会误杀无关稿,
                   --    同时 semantic_degraded 还报 false。
                   --    `=` 而不是 IS NOT DISTINCT FROM: embedding_model 为
                   --    NULL 的行是"来路不明", 必须一起排除, 而 NULL = X 恰好
                   --    就是 NULL(不匹配)。
                   --    _model 为 NULL(老调用方没带)时整句退化为 TRUE, 保持
                   --    008 之前的行为 —— 见文件头对这条兼容路径的说明。
                   AND (_model IS NULL OR f.embedding_model = _model)
              ) t
             ORDER BY t.sim DESC, t.title
             LIMIT 1;
            -- 全负分时报 0 —— 与 Python 侧"累加器从 0.0 起、严格大于才顶替"
            -- 的口径一致(dedup.find_near_duplicates 同款处理)。
            IF best_sim IS NULL OR best_sim <= 0 THEN
                best_sim := 0; sim_title := NULL;
            END IF;
        END IF;

        RETURN NEXT;
    END LOOP;
END;
$$;

REVOKE ALL ON FUNCTION autowriter.deskcore_check_drafts(UUID, JSONB, INT) FROM PUBLIC;
REVOKE ALL ON FUNCTION autowriter.deskcore_check_drafts(UUID, JSONB, INT) FROM anon;
REVOKE ALL ON FUNCTION autowriter.deskcore_check_drafts(UUID, JSONB, INT) FROM authenticated;
GRANT EXECUTE ON FUNCTION autowriter.deskcore_check_drafts(UUID, JSONB, INT) TO service_role;

-- ── 023: 查重的两个函数不许走全表顺序扫描(2026-11-23) ─────────────────────
-- 指纹表长到约 8,000 行之后, 计划器估全表顺序扫描比走 draft_fp_ngram_gin_idx 便宜(没算逐行
-- 解压大数组的开销), 实际一篇 3.5 秒、走索引 0.16 秒, 5 篇一批超过 PostgREST 的 8 秒上限。
-- 只加计划器开关, 函数体不动; 与 migrations/023_dedup_no_seqscan.sql 相同。
ALTER FUNCTION autowriter.deskcore_check_drafts(UUID, JSONB, INT)
    SET enable_seqscan = off;
ALTER FUNCTION autowriter.deskcore_commit_fingerprints(UUID, JSONB, UUID, NUMERIC, NUMERIC, INT)
    SET enable_seqscan = off;

-- ── 031: 改稿查重时排除指定的旧版, 在库里比(2026-12-22) ────────────────────────
-- 为什么、和 deskcore_check_drafts 差在哪三处见 migrations/031_dedup_exclude_versions.sql 的文件头; 下面这一块与它
-- 字节级相同(tests/test_baseline_parity.py 守着)。计划器开关写在函数头里, 不用另外 ALTER。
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

-- ── list_projects 的指纹批量计数(审计 SUP-004) ──────────────────────────
-- PostgREST 不会 GROUP BY, 没有这个函数就只能每个项目发一次 count=exact:
-- 40 个项目 41 次往返, 而 list_projects 是模型最常调的第一个工具。
CREATE OR REPLACE FUNCTION deskcore_fingerprint_counts(_project_ids UUID[])
RETURNS TABLE(project_id UUID, n BIGINT)
LANGUAGE sql
STABLE
SET search_path = pg_catalog, autowriter, extensions
-- 固定 search_path 的三段各自的作用见上面 deskcore_reserve_angles 那段说明;
-- extensions 是给 ::vector 用的, autowriter 是给不带前缀的表名用的。
AS $$
    SELECT f.project_id, count(*)::bigint
      FROM draft_fingerprints f
     WHERE f.project_id = ANY(_project_ids)
     GROUP BY f.project_id;
$$;

REVOKE ALL ON FUNCTION deskcore_fingerprint_counts(UUID[]) FROM PUBLIC;
REVOKE ALL ON FUNCTION deskcore_fingerprint_counts(UUID[]) FROM anon;
REVOKE ALL ON FUNCTION deskcore_fingerprint_counts(UUID[]) FROM authenticated;
GRANT EXECUTE ON FUNCTION deskcore_fingerprint_counts(UUID[]) TO service_role;

-- ── 调教笔记的 CAS 写入（审计 COR-003 / migrations/002）────────────────────
-- 为什么必须是 RPC: memory.save_calibration_notes 的乐观并发原本写成
--   .eq("calibration_notes", expected_before_text)
-- PostgREST 把过滤条件放在 **URL query string** 里, 而 calibration_notes 的软
-- 上限是 4000 字(memory.py:_dedup_calibration_lines)。中文 URL-encode 后一个字
-- 变 9 个字符 —— 4000 字 ≈ 36KB 的查询串, 远超网关(nginx/Kong)对单行请求头的
-- 上限。越线之后每一次 CAS 写入都 414/400, 而 memory._append_new_observations
-- 的 `except Exception: return None` 把它吞掉:
--   迭代 / 手动精修 / 整批反思 / merger_taste 四条自动学习路径【全部静默停写】,
--   用户以为在学、其实笔记早就不动了, 且没有任何告警。
--
-- 改成把 witness 压成 md5 送进 body: 请求大小与笔记长度解耦, 32 字节定长。
-- md5 在这里【只做变更检测】, 不是安全用途 —— 冲突的后果是多重试一轮。
--
-- 空 witness 的语义是"我读到的是没有笔记": COALESCE 让 NULL 与 '' 都落到
-- md5('') 上, 顺带把 R-036 那个 `.eq("", ...)` 匹配不到 NULL 行的特例消掉了
-- (从未写过笔记的项目该列是 NULL 而不是 '')。
--
-- SECURITY INVOKER(默认): 以调用者身份跑, projects_owner 那条 RLS 照常生效,
-- 用户改不了别人的项目。search_path 固定, 同 deskcore 两个 RPC 的处理。
CREATE OR REPLACE FUNCTION update_calibration_notes_cas(
    _project_id   UUID,
    _expected_md5 TEXT,
    _notes        TEXT
)
RETURNS TABLE(id UUID, calibration_notes TEXT)
LANGUAGE sql
SECURITY INVOKER
SET search_path = pg_catalog, autowriter
AS $$
    UPDATE autowriter.projects p
       SET calibration_notes = _notes
     WHERE p.id = _project_id
       AND md5(COALESCE(p.calibration_notes, '')) = _expected_md5
    RETURNING p.id, p.calibration_notes;
$$;
REVOKE ALL ON FUNCTION update_calibration_notes_cas(UUID, TEXT, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION update_calibration_notes_cas(UUID, TEXT, TEXT) FROM anon;
GRANT EXECUTE ON FUNCTION update_calibration_notes_cas(UUID, TEXT, TEXT)
    TO authenticated, service_role;

-- ══════════════════════════════════════════════════════════════════════
-- 写作台 ↔ TV 的稿子对照 (migrations/009_tv_links.sql)
-- 为什么、怎么用见 009 的文件头。下面整段与 009 逐字相同 —— 基线不许再从
-- 增量上漂开(tests/test_baseline_parity.py 守函数块, sql_parity_check 守
-- 表与 GRANT)。例外: deskcore_tv_notes 是 016 的最终形态(见那一块上方)。
-- ══════════════════════════════════════════════════════════════════════
CREATE TABLE IF NOT EXISTS autowriter.tv_project_map (
    tv_project_id  TEXT NOT NULL,
    project_id     UUID NOT NULL REFERENCES autowriter.projects(id) ON DELETE CASCADE,
    ingest_target  BOOLEAN NOT NULL DEFAULT FALSE,
    note           TEXT NOT NULL DEFAULT '',
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tv_project_id, project_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS tv_project_map_one_target
    ON autowriter.tv_project_map (tv_project_id) WHERE ingest_target;
CREATE INDEX IF NOT EXISTS tv_project_map_project_idx
    ON autowriter.tv_project_map (project_id);

CREATE TABLE IF NOT EXISTS autowriter.tv_note_links (
    note_id        TEXT PRIMARY KEY,
    tv_project_id  TEXT NOT NULL,
    project_id     UUID REFERENCES autowriter.projects(id) ON DELETE CASCADE,
    version_id     UUID REFERENCES autowriter.versions(id) ON DELETE SET NULL,
    item_id        UUID,
    -- 'edited': 包含度 0.30~0.60 且领先第二名 ≥0.15(013, D-120)
    match_kind     TEXT NOT NULL CONSTRAINT tv_note_links_match_kind_check CHECK (match_kind IN (
                       'body_exact', 'title_exact', 'fuzzy', 'edited', 'ingested',
                       'ambiguous', 'unmatched', 'tv_lineage')),
    score          REAL,
    lag_days       INTEGER,
    candidates     JSONB,
    synced_to_tv_at TIMESTAMPTZ,
    matched_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS tv_note_links_project_kind_idx
    ON autowriter.tv_note_links (project_id, match_kind);
CREATE INDEX IF NOT EXISTS tv_note_links_version_idx
    ON autowriter.tv_note_links (version_id);

-- 建出来 ≠ 能访问(migrations/README): service_role 不绕表级 GRANT。
GRANT SELECT, INSERT, UPDATE, DELETE ON
    autowriter.tv_project_map,
    autowriter.tv_note_links
    TO service_role;
-- 017: 最近一次核对时 TV 正文的指纹(W-34, tv-sync 每晚只核指纹变了的对照)
ALTER TABLE autowriter.tv_note_links
    ADD COLUMN IF NOT EXISTS tv_text_fp TEXT;
COMMENT ON COLUMN autowriter.tv_note_links.tv_text_fp IS
    'W-34: 最近一次核对时 TV 正文的指纹(tvlink.text_fp: 标题 + 剥话题正文, fp.normalize 后 sha1 前 16 位)。NULL = 017 之前的对照, 或还没核过';
-- 020: 每篇已发帖的来源和回流闸结论(回流闸 v1; tv-sync 每晚最后一步只 UPDATE 这四列, 取值在 deskcore/postgate.py)
ALTER TABLE autowriter.tv_note_links
    ADD COLUMN IF NOT EXISTS origin       TEXT,
    ADD COLUMN IF NOT EXISTS gate         TEXT,
    ADD COLUMN IF NOT EXISTS gate_reasons JSONB,
    ADD COLUMN IF NOT EXISTS gate_at      TIMESTAMPTZ;
COMMENT ON COLUMN autowriter.tv_note_links.origin IS
    '回流闸 v1: 帖的来源(deskcore/postgate.py)。desk = 写作台的稿发出去的; desk_edited = 写作台的稿改得多; copied_back = 发了之后才存进写作台的那版; elsewhere = 别处写的(和发布前写作台里的文字重合不到 0.15); unclear = 判不出。只是标签, 不参与 gate。NULL = 还没判过';
COMMENT ON COLUMN autowriter.tv_note_links.gate IS
    '回流闸 v1: 这篇已发的帖能不能拿来学(deskcore/postgate.py)。pass / fail / unsure / hold / withdrawn。NULL = 还没判过, 读的一方照没有闸时的口径';
COMMENT ON COLUMN autowriter.tv_note_links.gate_reasons IS
    '回流闸 v1: {"reasons": [原因名], "hold": [暂缓的细项名], "overlap": 和发布前写作台里的文字的重合(只在对不上的行)}。原因名: withdrawn / hold / not_clean / risk / efficacy / unsure。只有名字和数字, 没有帖的文字';
COMMENT ON COLUMN autowriter.tv_note_links.gate_at IS
    '回流闸 v1: 最近一次判这一行的时刻(tv-sync 每晚; 结论没变也刷新)';

-- ── 补录锁: 按项目一行, 到期可被接管 ──
CREATE TABLE IF NOT EXISTS autowriter.ingest_locks (
    project_id   UUID PRIMARY KEY REFERENCES autowriter.projects(id) ON DELETE CASCADE,
    holder       TEXT NOT NULL,
    acquired_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at   TIMESTAMPTZ NOT NULL
);
GRANT SELECT, INSERT, UPDATE, DELETE ON autowriter.ingest_locks TO service_role;

-- 拿锁: 没人持有 / 持有已过期 / 就是自己 → 拿到(TRUE); 别人还持有 → FALSE。
-- INSERT … ON CONFLICT DO UPDATE … WHERE 在同一条语句里判断并写入, 两个进程同时
-- 来只有一个能改到那一行(行锁), 不需要额外的事务控制。
CREATE OR REPLACE FUNCTION autowriter.deskcore_ingest_lock(
    _project_id  UUID,
    _holder      TEXT,
    _ttl_seconds INT DEFAULT 600
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $$
DECLARE
    _got BOOLEAN := FALSE;
BEGIN
    -- clock_timestamp() 而不是 now(): now() 是事务开始时间, 在一个长事务里
    -- (或 harness 把几条语句塞进同一次 psql 调用时)会让"到期"永远判不出来。
    INSERT INTO autowriter.ingest_locks (project_id, holder, acquired_at, expires_at)
    VALUES (_project_id, _holder, clock_timestamp(),
            clock_timestamp() + make_interval(secs => GREATEST(_ttl_seconds, 1)))
    ON CONFLICT (project_id) DO UPDATE
       SET holder = EXCLUDED.holder, acquired_at = clock_timestamp(),
           expires_at = EXCLUDED.expires_at
     WHERE autowriter.ingest_locks.expires_at < clock_timestamp()
        OR autowriter.ingest_locks.holder = EXCLUDED.holder
    RETURNING TRUE INTO _got;
    RETURN COALESCE(_got, FALSE);
END;
$$;
REVOKE ALL ON FUNCTION autowriter.deskcore_ingest_lock(UUID, TEXT, INT) FROM PUBLIC;
REVOKE ALL ON FUNCTION autowriter.deskcore_ingest_lock(UUID, TEXT, INT) FROM anon;
REVOKE ALL ON FUNCTION autowriter.deskcore_ingest_lock(UUID, TEXT, INT) FROM authenticated;
GRANT EXECUTE ON FUNCTION autowriter.deskcore_ingest_lock(UUID, TEXT, INT) TO service_role;

-- 放锁: 只放自己持有的那一行。别人的锁(或已被接管的)不动, 返回 FALSE。
CREATE OR REPLACE FUNCTION autowriter.deskcore_ingest_unlock(_project_id UUID, _holder TEXT)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $$
DECLARE
    _got BOOLEAN := FALSE;
BEGIN
    DELETE FROM autowriter.ingest_locks
     WHERE project_id = _project_id AND holder = _holder
    RETURNING TRUE INTO _got;
    RETURN COALESCE(_got, FALSE);
END;
$$;
REVOKE ALL ON FUNCTION autowriter.deskcore_ingest_unlock(UUID, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION autowriter.deskcore_ingest_unlock(UUID, TEXT) FROM anon;
REVOKE ALL ON FUNCTION autowriter.deskcore_ingest_unlock(UUID, TEXT) FROM authenticated;
GRANT EXECUTE ON FUNCTION autowriter.deskcore_ingest_unlock(UUID, TEXT) TO service_role;

-- ── 读 TV 的笔记(keyset 翻页; PostgREST 的 db-max-rows 对 RPC 同样生效) ──
-- ⚠️ 下面这一整块与 migrations/016_tv_notes_skip_vanished.sql 里的**字节级相同**(016 让它不返回飞书里已删的篇,
--    TV 的 v_notes_vanished)。改那边就把整块重新复制过来 —— tests/test_baseline_parity.py 用字符串相等守着。
CREATE OR REPLACE FUNCTION autowriter.deskcore_tv_notes(
    _tv_project_id TEXT,
    _since         TIMESTAMPTZ DEFAULT NULL,
    _after         TEXT DEFAULT NULL,
    _limit         INT DEFAULT 500
)
RETURNS TABLE(
    note_id TEXT, publish_time TIMESTAMPTZ, tier TEXT, raw_content TEXT,
    title TEXT, body TEXT, source_autowriter_version_id UUID,
    created_at TIMESTAMPTZ
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $$
DECLARE
    _skip_vanished TEXT := '';
BEGIN
    IF to_regclass('truth_vault.notes') IS NULL THEN
        RETURN;
    END IF;
    -- 016: 飞书里已删的篇(TV 的 v_notes_vanished)不返回; 视图不在就照旧全给。
    -- v.project_id = $1 让项目过滤下推进视图的 DISTINCT ON, 不能省。
    IF to_regclass('truth_vault.v_notes_vanished') IS NOT NULL THEN
        _skip_vanished :=
            '   AND NOT EXISTS (SELECT 1 FROM truth_vault.v_notes_vanished v '
            '                    WHERE v.project_id = $1 AND v.note_id = n.note_id) ';
    END IF;
    RETURN QUERY EXECUTE
        'SELECT n.note_id, n.publish_time::timestamptz, n.tier, n.raw_content, '
        '       n.title, n.body, n.source_autowriter_version_id, '
        '       n.created_at::timestamptz '
        '  FROM truth_vault.notes n '
        ' WHERE n.project_id = $1 '
        '   AND ($2 IS NULL OR n.created_at >= $2) '
        '   AND ($3 IS NULL OR n.note_id > $3) '
        || _skip_vanished ||
        ' ORDER BY n.note_id '
        ' LIMIT $4'
        USING _tv_project_id, _since, _after, GREATEST(_limit, 1);
END;
$$;
REVOKE ALL ON FUNCTION autowriter.deskcore_tv_notes(TEXT, TIMESTAMPTZ, TEXT, INT) FROM PUBLIC;
REVOKE ALL ON FUNCTION autowriter.deskcore_tv_notes(TEXT, TIMESTAMPTZ, TEXT, INT) FROM anon;
REVOKE ALL ON FUNCTION autowriter.deskcore_tv_notes(TEXT, TIMESTAMPTZ, TEXT, INT) FROM authenticated;
GRANT EXECUTE ON FUNCTION autowriter.deskcore_tv_notes(TEXT, TIMESTAMPTZ, TEXT, INT) TO service_role;

-- ── 把对照写回 TV: 只填 NULL 的行, 返回实际更新的行数 ──
CREATE OR REPLACE FUNCTION autowriter.deskcore_tv_backfill_lineage(_links JSONB)
RETURNS INT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $$
DECLARE
    _n INT := 0;
BEGIN
    IF to_regclass('truth_vault.notes') IS NULL THEN
        RETURN 0;
    END IF;
    EXECUTE
        'UPDATE truth_vault.notes t '
        '   SET source_autowriter_version_id = l.version_id, '
        '       source_autowriter_item_id    = COALESCE(t.source_autowriter_item_id, l.item_id) '
        '  FROM jsonb_to_recordset($1) AS l(note_id TEXT, version_id UUID, item_id UUID) '
        ' WHERE t.note_id = l.note_id '
        '   AND l.version_id IS NOT NULL '
        '   AND t.source_autowriter_version_id IS NULL'
        USING _links;
    GET DIAGNOSTICS _n = ROW_COUNT;
    RETURN _n;
END;
$$;
REVOKE ALL ON FUNCTION autowriter.deskcore_tv_backfill_lineage(JSONB) FROM PUBLIC;
REVOKE ALL ON FUNCTION autowriter.deskcore_tv_backfill_lineage(JSONB) FROM anon;
REVOKE ALL ON FUNCTION autowriter.deskcore_tv_backfill_lineage(JSONB) FROM authenticated;
GRANT EXECUTE ON FUNCTION autowriter.deskcore_tv_backfill_lineage(JSONB) TO service_role;

-- ── 撤回写作台自己写进 TV 的血缘: 两列都还等于传进来的那一对才清, 返回清了的 note_id ──
CREATE OR REPLACE FUNCTION autowriter.deskcore_tv_clear_lineage(_links JSONB)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $$
DECLARE
    _ids JSONB;
BEGIN
    IF to_regclass('truth_vault.notes') IS NULL THEN
        RETURN '[]'::jsonb;
    END IF;
    EXECUTE
        'WITH u AS ( '
        '  UPDATE truth_vault.notes t '
        '     SET source_autowriter_version_id = NULL, '
        '         source_autowriter_item_id    = NULL '
        '    FROM jsonb_to_recordset($1) AS l(note_id TEXT, version_id UUID, item_id UUID) '
        '   WHERE t.note_id = l.note_id '
        '     AND l.version_id IS NOT NULL '
        '     AND t.source_autowriter_version_id = l.version_id '
        '     AND t.source_autowriter_item_id IS NOT DISTINCT FROM l.item_id '
        '  RETURNING t.note_id) '
        'SELECT COALESCE(jsonb_agg(note_id ORDER BY note_id), ''[]''::jsonb) FROM u'
        INTO _ids USING _links;
    RETURN _ids;
END;
$$;
REVOKE ALL ON FUNCTION autowriter.deskcore_tv_clear_lineage(JSONB) FROM PUBLIC;
REVOKE ALL ON FUNCTION autowriter.deskcore_tv_clear_lineage(JSONB) FROM anon;
REVOKE ALL ON FUNCTION autowriter.deskcore_tv_clear_lineage(JSONB) FROM authenticated;
GRANT EXECUTE ON FUNCTION autowriter.deskcore_tv_clear_lineage(JSONB) TO service_role;

-- ══════════════════════════════════════════════════════════════════════
-- 009 那三张表开 RLS (migrations/010_tv_links_rls.sql)
-- 为什么见 010 的文件头: 本 schema 每张表都开 RLS 是惯例, 009 漏了。service_role
-- 绕 RLS, 对 deskcore / CLI 零影响; sql_parity_check 守"每张表都开了"这条不变量。
-- ══════════════════════════════════════════════════════════════════════
ALTER TABLE autowriter.tv_project_map ENABLE ROW LEVEL SECURITY;
ALTER TABLE autowriter.tv_note_links  ENABLE ROW LEVEL SECURITY;
ALTER TABLE autowriter.ingest_locks   ENABLE ROW LEVEL SECURITY;

-- 人在发布前改了什么 + 每周摘要看到哪儿了 (migrations/013_tv_edits.sql, D-120 / W-23)
CREATE TABLE IF NOT EXISTS autowriter.tv_edit_diffs (
    note_id            TEXT PRIMARY KEY,
    tv_project_id      TEXT NOT NULL,
    project_id         UUID REFERENCES autowriter.projects(id) ON DELETE CASCADE,
    version_id         UUID REFERENCES autowriter.versions(id) ON DELETE CASCADE,
    match_kind         TEXT NOT NULL,
    changed            BOOLEAN NOT NULL,
    title_changed      BOOLEAN NOT NULL,
    draft_title        TEXT NOT NULL DEFAULT '',
    published_title    TEXT NOT NULL DEFAULT '',
    draft_chars        INTEGER NOT NULL,
    published_chars    INTEGER NOT NULL,
    removed_count      INTEGER NOT NULL,
    added_count        INTEGER NOT NULL,
    edited_count       INTEGER NOT NULL DEFAULT 0,      -- 还在、但里面改了字的句子
    removed_sentences  TEXT[] NOT NULL DEFAULT '{}',
    added_sentences    TEXT[] NOT NULL DEFAULT '{}',
    edited_sentences   JSONB NOT NULL DEFAULT '[]'::jsonb,   -- [[原句, 改后], ...] 最多 8 对
    brand_draft        INTEGER,
    brand_published    INTEGER,
    publish_time       TIMESTAMPTZ,
    computed_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- 第一版 013 建的表没有这两列(建表 IF NOT EXISTS 不会补列): 重跑时补上
ALTER TABLE autowriter.tv_edit_diffs
    ADD COLUMN IF NOT EXISTS edited_count     INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS edited_sentences JSONB NOT NULL DEFAULT '[]'::jsonb;
-- 014: 差异的口径版本(话题标签不算正文之后, 旧口径的行由 tv-sync 重算)
ALTER TABLE autowriter.tv_edit_diffs
    ADD COLUMN IF NOT EXISTS diff_rev SMALLINT NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS tv_edit_diffs_project_idx
    ON autowriter.tv_edit_diffs (project_id, computed_at);
GRANT SELECT, INSERT, UPDATE, DELETE ON autowriter.tv_edit_diffs TO service_role;
ALTER TABLE autowriter.tv_edit_diffs ENABLE ROW LEVEL SECURITY;

CREATE TABLE IF NOT EXISTS autowriter.tv_edit_digest_acks (
    project_id      UUID PRIMARY KEY REFERENCES autowriter.projects(id) ON DELETE CASCADE,
    acked_through   TIMESTAMPTZ NOT NULL,
    acked_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    acked_by        UUID,
    rules_recorded  INTEGER NOT NULL DEFAULT 0
);
GRANT SELECT, INSERT, UPDATE, DELETE ON autowriter.tv_edit_digest_acks TO service_role;
ALTER TABLE autowriter.tv_edit_digest_acks ENABLE ROW LEVEL SECURITY;

-- 规则编译结果的缓存 (migrations/015_rule_compiles.sql, 2026-10-20, D-121): 按 (规则 id, sha) 一行,
-- result 是 Jev /compile_rules 回的那一条; 不复用 memories.rule_payload(那是人手设的代码检查)
CREATE TABLE IF NOT EXISTS autowriter.rule_compiles (
    memory_id    UUID NOT NULL REFERENCES autowriter.memories(id) ON DELETE CASCADE,
    sha          TEXT NOT NULL,
    result       JSONB NOT NULL,
    model        TEXT,
    compiled_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (memory_id, sha)
);
GRANT SELECT, INSERT, UPDATE, DELETE ON autowriter.rule_compiles TO service_role;
ALTER TABLE autowriter.rule_compiles ENABLE ROW LEVEL SECURITY;

-- 查重时记下的底稿 (migrations/018_draft_snapshots.sql, 2026-10-29, W-38): check_drafts 每查一篇记一行, 不进
-- draft_fingerprints(不挡后面的稿子); tv-sync 对不上写作台版本的帖拿它再对, 对上了转成真的版本
CREATE TABLE IF NOT EXISTS autowriter.draft_snapshots (
    id                   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id           UUID NOT NULL REFERENCES autowriter.projects(id) ON DELETE CASCADE,
    user_id              UUID,
    check_id             UUID NOT NULL,
    title                TEXT NOT NULL DEFAULT '',
    body                 TEXT NOT NULL DEFAULT '',
    angle_key            TEXT,
    text_fp              TEXT NOT NULL,
    status               TEXT,
    flywheel_arm         TEXT,
    flywheel_arm_source  TEXT,
    checked_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    version_id           UUID,
    promoted_at          TIMESTAMPTZ,
    note_id              TEXT
);
-- migrations/022_lesson_exposure.sql (2026-11-15): 这次查重的那一场看到了哪几张经验卡、哪几条规律(曝光记录, 可空)
ALTER TABLE autowriter.draft_snapshots
    ADD COLUMN IF NOT EXISTS lesson_exposure JSONB;
COMMENT ON COLUMN autowriter.draft_snapshots.lesson_exposure IS
    '这次查重的那一场(项目, 身份)近 12 小时拿到过的经验卡和已验证规律: {"cards": [source_note_id], "patterns": [规律标识], "borrows", "first_at", "last_at"}。NULL = 不知道。是曝光记录, 不是用了这张卡的证明(deskcore/core.py lesson_exposure)';
CREATE INDEX IF NOT EXISTS draft_snapshots_pending_idx
    ON autowriter.draft_snapshots (project_id, checked_at DESC) WHERE promoted_at IS NULL;
CREATE INDEX IF NOT EXISTS draft_snapshots_user_key_idx
    ON autowriter.draft_snapshots (project_id, user_id, checked_at DESC) WHERE angle_key IS NOT NULL;
GRANT SELECT, INSERT, UPDATE, DELETE ON autowriter.draft_snapshots TO service_role;
ALTER TABLE autowriter.draft_snapshots ENABLE ROW LEVEL SECURITY;

-- 项目背景卡 (migrations/024_project_context.sql, 2026-12-01 owner 定): 团队贴的资料一版一行, 三省六部的 worker 整理成卡;
-- 写作台只存资料、只读卡。客户资料原文: 只授 service_role 的 SELECT/INSERT/UPDATE(不授 DELETE), 开 RLS、不建 policy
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

-- 行业知识库 (migrations/029_knowledge.sql, 2026-12-18, D-238): 按行业 / 领域攒的、核过的专业知识, 所有项目、所有出口共用;
-- 只有 status = reviewed 的给写手模型; 团队在运营面板上改, 每一版进 knowledge_revisions。照样授 service_role 四个权限, 开 RLS、不建 policy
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

-- 自动起草知识包的单子 (migrations/030_knowledge_drafts.sql, 2026-12-18, D-238 续): 面板下单(带小红书摘要)、写作台存单、
-- 三省六部的 worker 上网查出处起草, 只新增待核条目; 一个包同时最多一单在排队或起草。照样授 service_role 四个权限, 开 RLS、不建 policy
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
CREATE UNIQUE INDEX IF NOT EXISTS knowledge_draft_jobs_one_open
    ON autowriter.knowledge_draft_jobs (pack) WHERE status IN ('pending', 'running');
CREATE INDEX IF NOT EXISTS knowledge_draft_jobs_queue
    ON autowriter.knowledge_draft_jobs (created_at) WHERE status IN ('pending', 'running');
CREATE INDEX IF NOT EXISTS knowledge_draft_jobs_pack
    ON autowriter.knowledge_draft_jobs (pack, created_at DESC);
GRANT SELECT, INSERT, UPDATE, DELETE ON autowriter.knowledge_draft_jobs TO service_role;
REVOKE ALL ON autowriter.knowledge_draft_jobs FROM anon, authenticated;
ALTER TABLE autowriter.knowledge_draft_jobs ENABLE ROW LEVEL SECURITY;

-- ══════════════════════════════════════════════════════════════════════
-- 发牌台账接上结果: autowriter.v_angle_outcomes (migrations/011_angle_outcomes_view.sql)
-- 为什么、权限为什么非得「属主建 + 显式 GRANT」见 011 的文件头。下面的 DO 块与 011
-- 逐字相同(tests/test_angle_outcomes_view.py 守着)。新库多半还没有 truth_vault ——
-- 那时它只打一行 NOTICE 跳过, TV 落库之后重跑 011 即可。
-- ══════════════════════════════════════════════════════════════════════
DO $v011$
DECLARE
    _blind TEXT;
BEGIN
    IF to_regclass('autowriter.angle_ledger') IS NULL
       OR to_regclass('autowriter.tv_note_links') IS NULL THEN
        RAISE EXCEPTION '011: 缺 autowriter.angle_ledger(001)或 autowriter.tv_note_links(009) —— 先按编号跑完前面的迁移';
    END IF;
    IF to_regclass('truth_vault.notes') IS NULL THEN
        RAISE NOTICE '011: 库里没有 truth_vault.notes, 跳过 autowriter.v_angle_outcomes(本地 harness / 新库的正常形态); TV 落库之后重跑本文件即可';
        RETURN;
    END IF;

    -- 以当前角色为属主建视图时, 哪几张底表会被 RLS 挡成空集。
    -- 表属主(含继承其权限的成员)在没开 FORCE 时不受 RLS 约束; superuser / BYPASSRLS 全不受。
    SELECT string_agg(c.oid::regclass::text, ', ' ORDER BY c.oid::regclass::text)
      INTO _blind
      FROM pg_catalog.pg_class c
     WHERE c.oid IN ('autowriter.angle_ledger'::regclass,
                     'autowriter.tv_note_links'::regclass,
                     'truth_vault.notes'::regclass)
       AND c.relrowsecurity
       AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles r
                        WHERE r.rolname = current_user AND (r.rolsuper OR r.rolbypassrls))
       AND NOT (pg_has_role(current_user, c.relowner, 'USAGE') AND NOT c.relforcerowsecurity);
    IF _blind IS NOT NULL THEN
        RAISE EXCEPTION '011: 当前角色 % 不是 % 的属主、也不能绕过 RLS —— 以它为属主建的 v_angle_outcomes 会永远查出 0 行且不报错。换底表属主(Supabase 上是 postgres, 即 SQL Editor / apply_migration 的默认身份)来跑', current_user, _blind;
    END IF;

    EXECUTE $view$
        CREATE OR REPLACE VIEW autowriter.v_angle_outcomes
        WITH (security_invoker = false) AS
        SELECT a.id                  AS ledger_id,
               a.project_id,
               a.angle_key,
               a.dims,
               a.drawn_by,
               a.drawn_at,
               a.consumed_version_id,
               a.consumed_at,
               l.note_id,
               l.tv_project_id,
               l.match_kind,
               l.lag_days,
               n.tier,
               n.publish_time
          FROM autowriter.angle_ledger a
          LEFT JOIN autowriter.tv_note_links l
                 ON l.version_id = a.consumed_version_id
                AND l.match_kind IN ('body_exact', 'title_exact', 'fuzzy', 'tv_lineage')
          LEFT JOIN truth_vault.notes n
                 ON n.note_id = l.note_id
         WHERE a.consumed_version_id IS NOT NULL
    $view$;

    EXECUTE 'COMMENT ON VIEW autowriter.v_angle_outcomes IS '
         || quote_literal('发牌台账 → 那一版 → TV 笔记 → tier(migrations/011)。只列用掉了的坐标; '
                          '还没对上笔记的 note_id / tier 为 NULL。明细视图, 只授权给 service_role。');

    -- 角色用 IF EXISTS 包着: Supabase 上三个都有, 裸 PostgreSQL(CI / 自托管)没有,
    -- 直接 GRANT 会报 role does not exist(同 TV dashboard_views_v1.sql 的写法)。
    REVOKE ALL ON autowriter.v_angle_outcomes FROM PUBLIC;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL ON autowriter.v_angle_outcomes FROM anon;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL ON autowriter.v_angle_outcomes FROM authenticated;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'service_role') THEN
        GRANT SELECT ON autowriter.v_angle_outcomes TO service_role;
    END IF;
END;
$v011$;

-- 013 把 'edited' 也算作对上(D-120 / W-23); 整段与 013 逐字相同(tests/test_angle_outcomes_view.py)
DO $v013$
BEGIN
    IF to_regclass('autowriter.v_angle_outcomes') IS NULL THEN
        RAISE NOTICE '013: 没有 autowriter.v_angle_outcomes(011 跳过了), 不改视图';
        RETURN;
    END IF;
    EXECUTE $view$
        CREATE OR REPLACE VIEW autowriter.v_angle_outcomes
        WITH (security_invoker = false) AS
        SELECT a.id                  AS ledger_id,
               a.project_id,
               a.angle_key,
               a.dims,
               a.drawn_by,
               a.drawn_at,
               a.consumed_version_id,
               a.consumed_at,
               l.note_id,
               l.tv_project_id,
               l.match_kind,
               l.lag_days,
               n.tier,
               n.publish_time
          FROM autowriter.angle_ledger a
          LEFT JOIN autowriter.tv_note_links l
                 ON l.version_id = a.consumed_version_id
                AND l.match_kind IN ('body_exact', 'title_exact', 'fuzzy', 'edited', 'tv_lineage')
          LEFT JOIN truth_vault.notes n
                 ON n.note_id = l.note_id
         WHERE a.consumed_version_id IS NOT NULL
    $view$;
END;
$v013$;


-- 2026-11-14 external audit F01: old-note reads must succeed before distillation.
-- Compare the task's revision, replace notes and mark only its edits in one transaction.
-- Run once, any time (before or after the deskcore deploy). Until it is applied the service
-- saves notes the way it did before 021 and logs one warning; afterwards it uses this function
-- without a redeploy. Rerunning is safe; no existing notes/edits are rewritten.

-- A revision must change even for two updates in one transaction, or after clock rollback.
CREATE OR REPLACE FUNCTION autowriter.deskcore_style_revision()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, autowriter
AS $$
BEGIN
    NEW.updated_at := GREATEST(clock_timestamp(), OLD.updated_at + INTERVAL '1 microsecond');
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS deskcore_user_calib_updated_at ON autowriter.user_calibration_notes;
CREATE TRIGGER deskcore_user_calib_updated_at
    BEFORE UPDATE ON autowriter.user_calibration_notes
    FOR EACH ROW EXECUTE FUNCTION autowriter.deskcore_style_revision();
REVOKE ALL ON FUNCTION autowriter.deskcore_style_revision() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION autowriter.deskcore_style_revision() TO service_role;

DROP FUNCTION IF EXISTS autowriter.deskcore_save_style_cas(UUID, UUID, TEXT, TIMESTAMPTZ, UUID[]);

CREATE OR REPLACE FUNCTION autowriter.deskcore_save_style_cas(
    _project_id UUID,
    _user_id UUID,
    _notes TEXT,
    _expected_updated_at TIMESTAMPTZ,
    _edit_ids UUID[],
    _team_id UUID DEFAULT NULL
)
RETURNS TABLE(revision TIMESTAMPTZ, edits_absorbed INT)
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, autowriter
AS $$
DECLARE
    effective_team UUID := COALESCE(_team_id, _user_id);
    current_revision TIMESTAMPTZ;
    note_exists BOOLEAN;
    wanted INT;
    available INT;
    absorbed INT;
    next_revision TIMESTAMPTZ;
BEGIN
    IF _notes IS NULL OR btrim(_notes) = '' THEN
        RAISE EXCEPTION 'notes must not be empty' USING ERRCODE = '22023';
    END IF;
    -- Also serializes first saves: SELECT FOR UPDATE alone cannot lock an absent row.
    PERFORM pg_advisory_xact_lock(hashtextextended(_project_id::TEXT || ':' || _user_id::TEXT, 0));
    SELECT n.updated_at INTO current_revision
      FROM autowriter.user_calibration_notes n
     WHERE n.project_id = _project_id AND n.user_id = _user_id
     FOR UPDATE;
    note_exists := FOUND;
    IF (note_exists AND current_revision IS DISTINCT FROM _expected_updated_at)
       OR (NOT note_exists AND _expected_updated_at IS NOT NULL) THEN
        RETURN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM autowriter.projects p
                    WHERE p.id = _project_id AND p.owner_id = effective_team) THEN
        RAISE EXCEPTION 'project access denied' USING ERRCODE = '42501';
    END IF;
    SELECT count(DISTINCT e) INTO wanted FROM unnest(COALESCE(_edit_ids, ARRAY[]::UUID[])) e;
    PERFORM 1 FROM autowriter.style_edits e
     WHERE e.id = ANY(COALESCE(_edit_ids, ARRAY[]::UUID[]))
       AND e.project_id = _project_id AND e.user_id = _user_id AND NOT e.distilled
     FOR UPDATE;
    SELECT count(*) INTO available FROM autowriter.style_edits e
     WHERE e.id = ANY(COALESCE(_edit_ids, ARRAY[]::UUID[]))
       AND e.project_id = _project_id AND e.user_id = _user_id AND NOT e.distilled;
    IF available <> wanted THEN
        RETURN;
    END IF;
    IF note_exists THEN
        UPDATE autowriter.user_calibration_notes n SET notes = btrim(_notes)
         WHERE n.project_id = _project_id AND n.user_id = _user_id
         RETURNING n.updated_at INTO next_revision;
    ELSE
        -- A legacy writer does not take our advisory lock. Do not overwrite a first
        -- note it inserted after our missing-row read.
        INSERT INTO autowriter.user_calibration_notes (project_id, user_id, notes)
        VALUES (_project_id, _user_id, btrim(_notes))
        ON CONFLICT (project_id, user_id) DO NOTHING
        RETURNING updated_at INTO next_revision;
        IF NOT FOUND THEN
            RETURN;
        END IF;
    END IF;
    UPDATE autowriter.style_edits e SET distilled = TRUE
     WHERE e.id = ANY(COALESCE(_edit_ids, ARRAY[]::UUID[]))
       AND e.project_id = _project_id AND e.user_id = _user_id AND NOT e.distilled;
    GET DIAGNOSTICS absorbed = ROW_COUNT;
    RETURN QUERY SELECT next_revision, absorbed;
END;
$$;

REVOKE ALL ON FUNCTION autowriter.deskcore_save_style_cas(UUID, UUID, TEXT, TIMESTAMPTZ, UUID[], UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION autowriter.deskcore_save_style_cas(UUID, UUID, TEXT, TIMESTAMPTZ, UUID[], UUID) FROM anon;
REVOKE ALL ON FUNCTION autowriter.deskcore_save_style_cas(UUID, UUID, TEXT, TIMESTAMPTZ, UUID[], UUID) FROM authenticated;
GRANT EXECUTE ON FUNCTION autowriter.deskcore_save_style_cas(UUID, UUID, TEXT, TIMESTAMPTZ, UUID[], UUID) TO service_role;

-- ══════════════════════════════════════════════════════════════════════
-- 规则改动留痕 (migrations/025_rule_edits.sql, 2026-12-08)
-- 为什么、错误码、只追加怎么做到的见 025 的文件头。下面整段与 025 去掉 BEGIN / lock_timeout / COMMIT 之后
-- 逐字节相同(tests/test_baseline_parity.py 守着); 新库不用 lock_timeout, 没有别人在写 projects。
-- ══════════════════════════════════════════════════════════════════════
CREATE TABLE IF NOT EXISTS autowriter.rule_edits (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id  UUID REFERENCES autowriter.projects(id) ON DELETE CASCADE,   -- 全局规则为 NULL
    memory_id   UUID,                          -- 不建外键: 规则删了, 留痕(和以后的撤回)还要在
    target      TEXT NOT NULL DEFAULT 'rule',  -- 'rule'; 以后还有 'requirement'(项目总要求 = projects.system_prompt)
    action      TEXT NOT NULL,                 -- 这次对规则做了什么; 撤销看 undoes, 不另起动作名
    before      JSONB,                         -- 改前整行, 不带 embedding
    after       JSONB,                         -- 改后整行, 不带 embedding
    via         TEXT NOT NULL,                 -- 'page' | 'chat'
    by_name     TEXT NOT NULL,                 -- 钥匙备注名, 1~40 字
    by_key      TEXT,                          -- 钥匙短指纹(HMAC 截断), 页面改动必带
    undoes      BIGINT REFERENCES autowriter.rule_edits(id),   -- 撤销的是哪一次
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),            -- 事务时间, 只给人看; 先后看 id
    CONSTRAINT rule_edits_target_ck CHECK (
        (target = 'rule' AND memory_id IS NOT NULL)
        OR (target = 'requirement' AND memory_id IS NULL AND project_id IS NOT NULL AND action = 'text')),
    CONSTRAINT rule_edits_action_ck CHECK (action IN ('create', 'merge', 'state', 'text', 'delete', 'restore')),
    CONSTRAINT rule_edits_images_ck CHECK (
        (before IS NULL OR (jsonb_typeof(before) = 'object' AND NOT before ? 'embedding'))
        AND (after IS NULL OR (jsonb_typeof(after) = 'object' AND NOT after ? 'embedding'))
        AND (action <> 'create' OR before IS NULL)
        AND (action NOT IN ('create', 'merge', 'restore') OR after IS NOT NULL)
        AND (action <> 'delete' OR (before IS NOT NULL AND after IS NULL))
        AND (action NOT IN ('state', 'text') OR (before IS NOT NULL AND after IS NOT NULL))),
    CONSTRAINT rule_edits_who_ck CHECK (
        via IN ('page', 'chat')
        AND char_length(by_name) BETWEEN 1 AND 40
        AND by_name = btrim(by_name)
        AND by_name !~ '[[:cntrl:]]'
        AND (by_key IS NULL OR by_key ~ '^[0-9a-f]{8,16}$')
        AND (via <> 'page' OR by_key IS NOT NULL)),
    CONSTRAINT rule_edits_undoes_ck CHECK (undoes IS NULL OR action IN ('state', 'text', 'delete', 'restore'))
);
-- 页面列「这个项目最近 20 次」; 删项目时级联也走它
CREATE INDEX IF NOT EXISTS rule_edits_project_idx
    ON autowriter.rule_edits (project_id, id DESC) WHERE project_id IS NOT NULL;
-- 一条规则的改动史; 撤销前判「之后又改过没有」
CREATE INDEX IF NOT EXISTS rule_edits_memory_idx
    ON autowriter.rule_edits (memory_id, id DESC) WHERE memory_id IS NOT NULL;
-- 一次改动最多被撤一次(函数在行锁下先判, 这里兜直接 INSERT); 也给自引用外键用
CREATE UNIQUE INDEX IF NOT EXISTS rule_edits_undone_once
    ON autowriter.rule_edits (undoes) WHERE undoes IS NOT NULL;
-- 建出来 ≠ 能访问(migrations/README): autowriter 没有默认授权。只给 service_role, 开 RLS、不建 policy。
GRANT SELECT, INSERT, UPDATE, DELETE ON autowriter.rule_edits TO service_role;
REVOKE ALL ON autowriter.rule_edits FROM anon, authenticated;
ALTER TABLE autowriter.rule_edits ENABLE ROW LEVEL SECURITY;

-- 只追加: 改、删、清空一律拒, 只放行删项目时级联带过来的删除。
-- 级联的认法: 当前身份是这张表的属主(PG 做外键级联时切成引用表的属主), 并且项目已经不在了; 两条缺一不可,
-- 光看项目在不在, 先把项目挪到别的 id 再删就混过去了。所以是 SECURITY INVOKER: DEFINER 下当前身份永远是属主。
-- pg_class 写全 pg_catalog.: 临时表排在 search_path 前面, 调用方建一张冒名的 pg_class 就能把属主说成自己。
CREATE OR REPLACE FUNCTION autowriter.deskcore_rule_edits_append_only()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog
AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF OLD.project_id IS NOT NULL
           AND current_user = (SELECT pg_catalog.pg_get_userbyid(c.relowner)
                                 FROM pg_catalog.pg_class c WHERE c.oid = TG_RELID) THEN
            IF NOT EXISTS (SELECT 1 FROM autowriter.projects p WHERE p.id = OLD.project_id) THEN
                RETURN OLD;
            END IF;
        END IF;
    END IF;
    RAISE EXCEPTION 'rule_edits is append-only: % refused', TG_OP
        USING ERRCODE = '55000', HINT = 'rows only go away with their project (ON DELETE CASCADE)';
END;
$$;
CREATE OR REPLACE TRIGGER rule_edits_append_only
    BEFORE UPDATE OR DELETE ON autowriter.rule_edits
    FOR EACH ROW EXECUTE FUNCTION autowriter.deskcore_rule_edits_append_only();
CREATE OR REPLACE TRIGGER rule_edits_no_truncate
    BEFORE TRUNCATE ON autowriter.rule_edits
    FOR EACH STATEMENT EXECUTE FUNCTION autowriter.deskcore_rule_edits_append_only();
-- 开成 ALWAYS: session_replication_role = replica 也照样触发。CREATE OR REPLACE TRIGGER 每次都会改回 ORIGIN,
-- 所以这两句要跟在它后面、每次都跑
ALTER TABLE autowriter.rule_edits ENABLE ALWAYS TRIGGER rule_edits_append_only;
ALTER TABLE autowriter.rule_edits ENABLE ALWAYS TRIGGER rule_edits_no_truncate;
-- 授法同 021 的触发器函数。触发时不查 EXECUTE; 是 INVOKER, 挂到自己的表上也只是以自己的身份跑
REVOKE ALL ON FUNCTION autowriter.deskcore_rule_edits_append_only() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION autowriter.deskcore_rule_edits_append_only() TO service_role;

DROP FUNCTION IF EXISTS autowriter.deskcore_rule_set_state(UUID, UUID, UUID, JSONB, TEXT, TEXT, JSONB, TEXT);

CREATE OR REPLACE FUNCTION autowriter.deskcore_rule_set_state(
    _memory_id       UUID,
    _project_id      UUID,
    _user_id         UUID,
    _fields          JSONB,
    _via             TEXT,
    _by_name         TEXT,
    _expect          JSONB   DEFAULT NULL,
    _by_key          TEXT    DEFAULT NULL,
    _team_id         UUID    DEFAULT NULL,
    _team_rule_admin BOOLEAN DEFAULT NULL
)
RETURNS TABLE(edit_id BIGINT, before JSONB, after JSONB)
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog
AS $$
DECLARE
    -- 对话能改的档位字段; 页面只能停用 / 恢复
    allowed        CONSTANT TEXT[] := ARRAY['status', 'muted_until', 'severity', 'applicability'];
    page_allowed   CONSTANT TEXT[] := ARRAY['status', 'muted_until'];
    who            TEXT := btrim(left(btrim(regexp_replace(coalesce(_by_name, ''), '[[:cntrl:]]', ' ', 'g')), 40));
    effective_team UUID;
    is_admin       BOOLEAN;
    bad            TEXT;
    pid            UUID;
    cur            autowriter.memories;
    want           autowriter.memories;
    seen           autowriter.memories;
    saved          autowriter.memories;
    new_id         BIGINT;
BEGIN
    IF _via IS NULL OR _via NOT IN ('page', 'chat') THEN
        RAISE EXCEPTION 'via must be page or chat' USING ERRCODE = '22023';
    END IF;
    IF who = '' THEN
        RAISE EXCEPTION 'by_name must not be empty' USING ERRCODE = '22023';
    END IF;
    IF _by_key IS NOT NULL AND _by_key !~ '^[0-9a-f]{8,16}$' THEN
        RAISE EXCEPTION 'by_key must be 8-16 lowercase hex characters' USING ERRCODE = '22023';
    END IF;
    IF _via = 'page' AND _by_key IS NULL THEN
        RAISE EXCEPTION 'page edits need by_key' USING ERRCODE = '22023';
    END IF;
    IF _user_id IS NULL THEN
        RAISE EXCEPTION 'no caller identity' USING ERRCODE = '42501';
    END IF;
    effective_team := COALESCE(_team_id, _user_id);
    is_admin := COALESCE(_team_rule_admin, (_team_id IS NULL OR _team_id = _user_id));

    IF _fields IS NULL OR jsonb_typeof(_fields) <> 'object' OR _fields = '{}'::jsonb THEN
        RAISE EXCEPTION 'fields must be a non-empty object' USING ERRCODE = '22023';
    END IF;
    IF _expect IS NOT NULL AND jsonb_typeof(_expect) <> 'object' THEN
        RAISE EXCEPTION 'expect must be an object' USING ERRCODE = '22023';
    END IF;
    -- 报错只回显像字段名的键, 别的打成 ?: 调用方传来的键要是带着 "does not exist",
    -- store.rpc_missing 会当成迁移没跑
    SELECT string_agg(CASE WHEN k ~ '^[a-z_]{1,40}$' THEN k ELSE '?' END, ', ' ORDER BY k) INTO bad
      FROM jsonb_object_keys(_fields) AS k
     WHERE k <> ALL (CASE WHEN _via = 'page' THEN page_allowed ELSE allowed END);
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION 'fields not editable via %: %', _via, bad USING ERRCODE = '22023';
    END IF;
    SELECT string_agg(CASE WHEN k ~ '^[a-z_]{1,40}$' THEN k ELSE '?' END, ', ' ORDER BY k) INTO bad
      FROM jsonb_object_keys(coalesce(_expect, '{}'::jsonb)) AS k
     WHERE k <> ALL (allowed);
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION 'expect keys outside the whitelist: %', bad USING ERRCODE = '22023';
    END IF;

    -- 只改非键列, 用 NO KEY UPDATE: 改动和撤销照样互相排队, 但不挡别的表插指向这条规则的外键(rule_compiles)
    SELECT m.* INTO cur FROM autowriter.memories m WHERE m.id = _memory_id FOR NO KEY UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'rule not found' USING ERRCODE = 'PT404';
    END IF;
    -- 先核归属和分层权限再看类型: 别的项目 / 别人的条目是什么, 一个字都不回
    IF cur.scope = 'global' THEN
        IF _via = 'page' THEN
            RAISE EXCEPTION 'global rule: not editable on the page' USING ERRCODE = '42501';
        END IF;
        IF cur.layer = 'personal' THEN
            IF cur.user_id IS DISTINCT FROM _user_id THEN
                RAISE EXCEPTION 'personal rule of another identity' USING ERRCODE = '42501';
            END IF;
        ELSE
            IF cur.user_id IS DISTINCT FROM effective_team THEN
                RAISE EXCEPTION 'global rule of another identity' USING ERRCODE = '42501';
            END IF;
            IF NOT is_admin THEN
                RAISE EXCEPTION 'team rule requires team_rule_admin' USING ERRCODE = '42501';
            END IF;
        END IF;
    ELSIF _project_id IS NULL OR cur.project_id IS DISTINCT FROM _project_id THEN
        RAISE EXCEPTION 'rule outside this project' USING ERRCODE = '42501';
    ELSIF NOT EXISTS (SELECT 1 FROM autowriter.projects p
                       WHERE p.id = cur.project_id AND p.owner_id = effective_team) THEN
        RAISE EXCEPTION 'rule outside this team' USING ERRCODE = '42501';
    ELSIF cur.layer = 'personal' THEN
        IF cur.user_id IS DISTINCT FROM _user_id THEN
            RAISE EXCEPTION 'personal rule of another identity' USING ERRCODE = '42501';
        END IF;
    ELSE
        IF NOT is_admin THEN
            RAISE EXCEPTION 'team rule requires team_rule_admin' USING ERRCODE = '42501';
        END IF;
    END IF;
    IF cur.memory_type IS DISTINCT FROM 'rule' THEN
        RAISE EXCEPTION 'not a writing rule' USING ERRCODE = '22023';
    END IF;
    pid := CASE WHEN cur.scope = 'global' THEN NULL ELSE cur.project_id END;

    -- 取值解析失败的报错会回显传进来的值(值里要是带着 "does not exist", 同上), 换成固定的一句
    BEGIN
        IF _expect IS NOT NULL THEN
            seen := jsonb_populate_record(cur, _expect);
        END IF;
        want := jsonb_populate_record(cur, _fields);
    EXCEPTION WHEN data_exception THEN
        RAISE EXCEPTION 'value not allowed for this rule field' USING ERRCODE = '22023';
    END;
    IF _expect IS NOT NULL
       AND (cur.status, cur.muted_until, cur.severity, cur.applicability)
           IS DISTINCT FROM (seen.status, seen.muted_until, seen.severity, seen.applicability) THEN
        RAISE EXCEPTION 'rule changed since it was read' USING ERRCODE = 'PT409', HINT = 'stale_read';
    END IF;
    -- memories 的 CHECK 放过 NULL, 而 status 为 NULL 的规则不进简报、也不报错
    IF _fields ? 'status' AND (want.status IS NULL OR want.status NOT IN ('candidate', 'confirmed')) THEN
        RAISE EXCEPTION 'status must be candidate or confirmed' USING ERRCODE = '22023';
    END IF;
    -- 读的一方(db.parse_ts)认不了 infinity 和五位数的年份, 会当成没静音、照样带上
    IF _fields ? 'muted_until' AND want.muted_until IS NOT NULL
       AND (NOT isfinite(want.muted_until) OR want.muted_until >= '9999-01-01 00:00:00+00'::TIMESTAMPTZ) THEN
        RAISE EXCEPTION 'muted_until out of range' USING ERRCODE = '22023';
    END IF;
    IF (cur.status, cur.muted_until, cur.severity, cur.applicability)
       IS NOT DISTINCT FROM (want.status, want.muted_until, want.severity, want.applicability) THEN
        RETURN QUERY SELECT NULL::BIGINT, to_jsonb(cur) - 'embedding', to_jsonb(cur) - 'embedding';
        RETURN;
    END IF;
    -- memories 的 CHECK / NOT NULL 报错的 DETAIL 带整行(连规则原文), 会进 PostgREST 的报错和日志
    BEGIN
        UPDATE autowriter.memories m
           SET status = want.status, muted_until = want.muted_until,
               severity = want.severity, applicability = want.applicability
         WHERE m.id = cur.id
        RETURNING m.* INTO saved;
    EXCEPTION WHEN check_violation OR not_null_violation THEN
        RAISE EXCEPTION 'value not allowed for this rule field' USING ERRCODE = '22023';
    END;
    INSERT INTO autowriter.rule_edits AS e
           (project_id, memory_id, target, action, before, after, via, by_name, by_key)
    VALUES (pid, cur.id, 'rule', 'state', to_jsonb(cur) - 'embedding',
            to_jsonb(saved) - 'embedding', _via, who, _by_key)
    RETURNING e.id INTO new_id;
    RETURN QUERY SELECT new_id, to_jsonb(cur) - 'embedding', to_jsonb(saved) - 'embedding';
END;
$$;
REVOKE ALL ON FUNCTION autowriter.deskcore_rule_set_state(UUID, UUID, UUID, JSONB, TEXT, TEXT, JSONB, TEXT, UUID, BOOLEAN) FROM PUBLIC;
REVOKE ALL ON FUNCTION autowriter.deskcore_rule_set_state(UUID, UUID, UUID, JSONB, TEXT, TEXT, JSONB, TEXT, UUID, BOOLEAN) FROM anon;
REVOKE ALL ON FUNCTION autowriter.deskcore_rule_set_state(UUID, UUID, UUID, JSONB, TEXT, TEXT, JSONB, TEXT, UUID, BOOLEAN) FROM authenticated;
GRANT EXECUTE ON FUNCTION autowriter.deskcore_rule_set_state(UUID, UUID, UUID, JSONB, TEXT, TEXT, JSONB, TEXT, UUID, BOOLEAN) TO service_role;

DROP FUNCTION IF EXISTS autowriter.deskcore_rule_undo(BIGINT, UUID, UUID, TEXT, TEXT, TEXT);

CREATE OR REPLACE FUNCTION autowriter.deskcore_rule_undo(
    _edit_id         BIGINT,
    _project_id      UUID,
    _user_id         UUID,
    _via             TEXT,
    _by_name         TEXT,
    _by_key          TEXT    DEFAULT NULL,
    _team_id         UUID    DEFAULT NULL,
    _team_rule_admin BOOLEAN DEFAULT NULL
)
RETURNS TABLE(edit_id BIGINT, before JSONB, after JSONB)
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog
AS $$
DECLARE
    allowed        CONSTANT TEXT[] := ARRAY['status', 'muted_until', 'severity', 'applicability'];
    page_allowed   CONSTANT TEXT[] := ARRAY['status', 'muted_until'];
    who            TEXT := btrim(left(btrim(regexp_replace(coalesce(_by_name, ''), '[[:cntrl:]]', ' ', 'g')), 40));
    effective_team UUID;
    is_admin       BOOLEAN;
    ed             autowriter.rule_edits;
    ed_snap        JSONB;
    ed_layer       TEXT;
    pid            UUID;
    back_to        JSONB;
    was            JSONB;
    cur            autowriter.memories;
    seen           autowriter.memories;
    want           autowriter.memories;
    saved          autowriter.memories;
    new_id         BIGINT;
BEGIN
    IF _via IS NULL OR _via NOT IN ('page', 'chat') THEN
        RAISE EXCEPTION 'via must be page or chat' USING ERRCODE = '22023';
    END IF;
    IF who = '' THEN
        RAISE EXCEPTION 'by_name must not be empty' USING ERRCODE = '22023';
    END IF;
    IF _by_key IS NOT NULL AND _by_key !~ '^[0-9a-f]{8,16}$' THEN
        RAISE EXCEPTION 'by_key must be 8-16 lowercase hex characters' USING ERRCODE = '22023';
    END IF;
    IF _via = 'page' AND _by_key IS NULL THEN
        RAISE EXCEPTION 'page edits need by_key' USING ERRCODE = '22023';
    END IF;
    IF _user_id IS NULL THEN
        RAISE EXCEPTION 'no caller identity' USING ERRCODE = '42501';
    END IF;
    effective_team := COALESCE(_team_id, _user_id);
    is_admin := COALESCE(_team_rule_admin, (_team_id IS NULL OR _team_id = _user_id));

    -- 编号是连号的: 不是这个项目的改动(个人规则: 不是本人; 全局的: 不是对应身份或从页面来)一律当没有,
    -- 不让人挨个试出别的项目/别人改过什么, 也不去锁别的项目的规则
    SELECT e.* INTO ed FROM autowriter.rule_edits e WHERE e.id = _edit_id;
    ed_snap := coalesce(ed.after, ed.before);
    ed_layer := coalesce(ed_snap ->> 'layer', 'team');
    IF NOT FOUND
       OR (ed.project_id IS NOT NULL AND ed.project_id IS DISTINCT FROM _project_id)
       OR (ed.project_id IS NOT NULL AND ed_layer = 'personal'
           AND ed_snap ->> 'user_id' IS DISTINCT FROM _user_id::TEXT)
       OR (ed.project_id IS NULL
           AND (_via = 'page'
                OR (ed_layer = 'personal' AND ed_snap ->> 'user_id' IS DISTINCT FROM _user_id::TEXT)
                OR (ed_layer <> 'personal' AND ed_snap ->> 'user_id' IS DISTINCT FROM effective_team::TEXT))) THEN
        RAISE EXCEPTION 'edit not found' USING ERRCODE = 'PT404';
    END IF;
    IF ed.target <> 'rule' OR ed.action <> 'state' THEN
        RAISE EXCEPTION 'undo of a % % edit is not supported yet', ed.target, ed.action USING ERRCODE = '0A000';
    END IF;
    -- back_to 只取那次改了的字段(撤销只改回这几样); was 取那次改完的四个字段都在内, 后面拿它核规则现在的样子
    SELECT jsonb_object_agg(k, ed.before -> k) FILTER (WHERE (ed.before -> k) IS DISTINCT FROM (ed.after -> k)),
           jsonb_object_agg(k, ed.after -> k) FILTER (WHERE ed.after ? k)
      INTO back_to, was
      FROM unnest(allowed) AS k;
    IF back_to IS NULL THEN
        RAISE EXCEPTION 'edit changed nothing' USING ERRCODE = '22023';
    END IF;
    IF _via = 'page' AND EXISTS (SELECT 1 FROM jsonb_object_keys(back_to) AS k WHERE k <> ALL (page_allowed)) THEN
        RAISE EXCEPTION 'edit changed fields the page cannot change' USING ERRCODE = '22023';
    END IF;

    SELECT m.* INTO cur FROM autowriter.memories m WHERE m.id = ed.memory_id FOR NO KEY UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'rule not found' USING ERRCODE = 'PT404';
    END IF;
    pid := CASE WHEN cur.scope = 'global' THEN NULL ELSE cur.project_id END;
    -- 规则换过项目、范围或层级: 撤销那一行和被撤的那一行不在同一个口径/项目
    IF cur.scope IS DISTINCT FROM ed.after ->> 'scope'
       OR pid IS DISTINCT FROM ed.project_id
       OR cur.layer IS DISTINCT FROM coalesce(ed.after ->> 'layer', 'team') THEN
        RAISE EXCEPTION 'rule moved since this edit' USING ERRCODE = 'PT409', HINT = 'moved';
    END IF;
    IF cur.scope = 'global' THEN
        IF _via = 'page' THEN
            RAISE EXCEPTION 'global rule: not editable on the page' USING ERRCODE = '42501';
        END IF;
        IF cur.layer = 'personal' THEN
            IF cur.user_id IS DISTINCT FROM _user_id THEN
                RAISE EXCEPTION 'personal rule of another identity' USING ERRCODE = '42501';
            END IF;
        ELSE
            IF cur.user_id IS DISTINCT FROM effective_team THEN
                RAISE EXCEPTION 'global rule of another identity' USING ERRCODE = '42501';
            END IF;
            IF NOT is_admin THEN
                RAISE EXCEPTION 'team rule requires team_rule_admin' USING ERRCODE = '42501';
            END IF;
        END IF;
    ELSIF _project_id IS NULL OR cur.project_id IS DISTINCT FROM _project_id THEN
        RAISE EXCEPTION 'rule outside this project' USING ERRCODE = '42501';
    ELSIF NOT EXISTS (SELECT 1 FROM autowriter.projects p
                       WHERE p.id = cur.project_id AND p.owner_id = effective_team) THEN
        RAISE EXCEPTION 'rule outside this team' USING ERRCODE = '42501';
    ELSIF cur.layer = 'personal' THEN
        IF cur.user_id IS DISTINCT FROM _user_id THEN
            RAISE EXCEPTION 'personal rule of another identity' USING ERRCODE = '42501';
        END IF;
    ELSE
        IF NOT is_admin THEN
            RAISE EXCEPTION 'team rule requires team_rule_admin' USING ERRCODE = '42501';
        END IF;
    END IF;

    -- 下面三条都在规则的行锁下判: 同一条规则上的改动和撤销排着队来
    IF EXISTS (SELECT 1 FROM autowriter.rule_edits u WHERE u.undoes = ed.id) THEN
        RAISE EXCEPTION 'edit already undone' USING ERRCODE = 'PT409', HINT = 'already_undone';
    END IF;
    IF EXISTS (SELECT 1 FROM autowriter.rule_edits l WHERE l.memory_id = ed.memory_id AND l.id > ed.id) THEN
        RAISE EXCEPTION 'rule changed again after this edit' USING ERRCODE = 'PT409', HINT = 'changed_again';
    END IF;
    -- 值取自留痕; 应用直接插的行里可能有解析不了的值, 报错同样不回显
    BEGIN
        seen := jsonb_populate_record(cur, was);
        want := jsonb_populate_record(cur, back_to);
    EXCEPTION WHEN data_exception THEN
        RAISE EXCEPTION 'value not allowed for this rule field' USING ERRCODE = '22023';
    END;
    -- 留痕之外改过(Streamlit、没留痕的合并): 现在的值和那次改完的值对不上。四个字段都比, 不只比那次改了的:
    -- 静音之后 status 在留痕之外被改了, 撤静音也要拒。留痕里缺哪个字段也算对不上(两个函数写的行四个都有)
    IF (ed.after ?& allowed) IS NOT TRUE
       OR (cur.status, cur.muted_until, cur.severity, cur.applicability)
          IS DISTINCT FROM (seen.status, seen.muted_until, seen.severity, seen.applicability) THEN
        RAISE EXCEPTION 'rule changed outside the log since this edit' USING ERRCODE = 'PT409', HINT = 'outside_log';
    END IF;
    BEGIN
        UPDATE autowriter.memories m
           SET status = want.status, muted_until = want.muted_until,
               severity = want.severity, applicability = want.applicability
         WHERE m.id = cur.id
        RETURNING m.* INTO saved;
    EXCEPTION WHEN check_violation OR not_null_violation THEN
        RAISE EXCEPTION 'value not allowed for this rule field' USING ERRCODE = '22023';
    END;
    INSERT INTO autowriter.rule_edits AS e
           (project_id, memory_id, target, action, before, after, via, by_name, by_key, undoes)
    VALUES (pid, cur.id, 'rule', 'state', to_jsonb(cur) - 'embedding',
            to_jsonb(saved) - 'embedding', _via, who, _by_key, ed.id)
    RETURNING e.id INTO new_id;
    RETURN QUERY SELECT new_id, to_jsonb(cur) - 'embedding', to_jsonb(saved) - 'embedding';
END;
$$;
REVOKE ALL ON FUNCTION autowriter.deskcore_rule_undo(BIGINT, UUID, UUID, TEXT, TEXT, TEXT, UUID, BOOLEAN) FROM PUBLIC;
REVOKE ALL ON FUNCTION autowriter.deskcore_rule_undo(BIGINT, UUID, UUID, TEXT, TEXT, TEXT, UUID, BOOLEAN) FROM anon;
REVOKE ALL ON FUNCTION autowriter.deskcore_rule_undo(BIGINT, UUID, UUID, TEXT, TEXT, TEXT, UUID, BOOLEAN) FROM authenticated;
GRANT EXECUTE ON FUNCTION autowriter.deskcore_rule_undo(BIGINT, UUID, UUID, TEXT, TEXT, TEXT, UUID, BOOLEAN) TO service_role;

-- ══════════════════════════════════════════════════════════════════════
-- 写作台读 TV 策略当前版 (migrations/026_strategy_current.sql, 2026-12-08): 只回摘要, 不回原文和文档链接。
-- 为什么、属主为什么要一致见 026 的文件头。下面这一块与 026 字节级相同(tests/test_baseline_parity.py 守着)。
-- 新库多半还没有 TV 的 strategy —— 那时它返回空, TV 那份跑了以后不用重跑这里。
-- ══════════════════════════════════════════════════════════════════════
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

-- ══════════════════════════════════════════════════════════════════════
-- 存稿小批写入辅助 RPC (migrations/028_batch_commit_helpers.sql, 2026-12-14, Card I):
-- 角度批量销账与查重底稿批量转正标记。下面两块与 028 字节级相同(tests/test_baseline_parity.py 守着)。
-- ══════════════════════════════════════════════════════════════════════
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

-- ── 032: 首页工作流图要的数(2026-12-22) ─────────────────────────────────────
-- 为什么、回什么、不回什么见 migrations/032_flow_signals.sql 的文件头; 下面这一块与它逐字节相同
-- (tests/test_baseline_parity.py 守着)。库里没有 truth_vault / workbench 时用到的那几段各自回 err。
-- flow_signals 是 033 改过数法的那一版(2026-12-30), 改了哪五处见 migrations/033_flow_signals_counting.sql 的文件头。
CREATE OR REPLACE FUNCTION autowriter.flow_snapshot()
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v jsonb;
BEGIN
  SELECT jsonb_build_object('day', s.day, 'taken_at', s.taken_at, 'took_ms', s.took_ms) INTO v
    FROM workbench.snapshot_runs s ORDER BY s.taken_at DESC LIMIT 1;
  RETURN v;
END;
$$;

REVOKE ALL ON FUNCTION autowriter.flow_snapshot() FROM PUBLIC;
REVOKE ALL ON FUNCTION autowriter.flow_snapshot() FROM anon;
REVOKE ALL ON FUNCTION autowriter.flow_snapshot() FROM authenticated;
GRANT EXECUTE ON FUNCTION autowriter.flow_snapshot() TO service_role;

CREATE OR REPLACE FUNCTION autowriter.flow_signals(_part text)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path TO '' AS $$
DECLARE v jsonb; r jsonb := '{}'::jsonb;
BEGIN
  IF _part = 'desk' THEN
    BEGIN  -- tools: 名单里的写手工具: 最近成功/失败、连着失败几次、最近 20 次里慢的有多慢。名单外的只回一个「最多连着失败几次」(tools_other)。借卡那个工具不在名单里, 不回它的时刻
           -- 断在半路的 (interrupted: 服务端把那次调用取消了) 和按规矩回绝的 (refused) 不算成功也不算失败: 都没做成, 算成功会把前面的失败洗掉;
           -- 算失败的话, 填错一格也报警。断在半路的另数两个: 近 24 小时几次 (cut_24h)、上次成功以后几次 (cut_streak)。
           -- 写手那头等不及先走了不在这里面: 服务端照样跑完、记 ok, 只看得出那次用了很久 (p95_ms)
      WITH m AS (
        SELECT b.meta->>'tool' tool, b.created_at at, (b.meta->>'elapsed_ms')::numeric ms, b.meta->>'not_done' nd, b.meta->>'outcome' oc,
               (b.meta->>'outcome') IN ('failed', 'error_result') bad
          FROM autowriter.batch_metrics b
         WHERE b.created_at > now() - interval '30 days' AND b.meta->>'mode' = 'tool_call'),
      c AS (SELECT m.*, max(m.at) FILTER (WHERE m.oc = 'ok') OVER (PARTITION BY m.tool) ok_at,
                   row_number() OVER (PARTITION BY m.tool ORDER BY m.at DESC) rn FROM m),
      t AS (SELECT c.tool,
                   jsonb_build_object('last_at', max(c.at), 'last_ok', max(c.ok_at),
                     'last_bad', max(c.at) FILTER (WHERE c.bad),
                     'bad_streak', count(*) FILTER (WHERE c.bad AND c.at > coalesce(c.ok_at, '-infinity')),
                     'cut_streak', count(*) FILTER (WHERE c.oc = 'interrupted' AND c.at > coalesce(c.ok_at, '-infinity')),
                     'cut_24h', count(*) FILTER (WHERE c.oc = 'interrupted' AND c.at > now() - interval '24 hours'),
                     'ok_24h', count(*) FILTER (WHERE c.oc = 'ok' AND c.at > now() - interval '24 hours'),
                     'p95_ms', percentile_disc(0.95) WITHIN GROUP (ORDER BY c.ms) FILTER (WHERE c.rn <= 20))
                   || CASE WHEN c.tool = 'score_drafts' THEN jsonb_build_object('nothing_36h',   -- 存稿正常返回、却一篇都没存进去的次数
                        count(*) FILTER (WHERE c.nd = 'nothing_written' AND c.at > now() - interval '36 hours')) ELSE '{}'::jsonb END j
              FROM c GROUP BY c.tool)
      SELECT coalesce(jsonb_object_agg(t.tool, t.j) FILTER (WHERE t.tool IN ('open_project', 'draw_angles', 'check_drafts',
                 'score_drafts', 'check_rules', 'comments_for', 'score_comments')), '{}'::jsonb) INTO v FROM t;
      r := r || jsonb_build_object('tools_other', (SELECT jsonb_build_object('bad_streak', coalesce(max(q.n), 0)) FROM (
             SELECT count(*) FILTER (WHERE z.bad AND z.at > coalesce(z.ok_at, '-infinity')) n FROM (
               SELECT b.meta->>'tool' tool, b.created_at at, (b.meta->>'outcome') IN ('failed', 'error_result') bad,
                      max(b.created_at) FILTER (WHERE b.meta->>'outcome' = 'ok') OVER (PARTITION BY b.meta->>'tool') ok_at
                 FROM autowriter.batch_metrics b
                WHERE b.created_at > now() - interval '30 days' AND b.meta->>'mode' = 'tool_call'
                  AND b.meta->>'tool' NOT IN ('open_project', 'draw_angles', 'check_drafts', 'score_drafts', 'check_rules', 'comments_for', 'score_comments')) z
              GROUP BY z.tool) q));
      r := r || jsonb_build_object('tools', v);
    EXCEPTION WHEN OTHERS THEN r := r || jsonb_build_object('tools', jsonb_build_object('err', SQLSTATE), 'tools_other', jsonb_build_object('err', SQLSTATE)); END;

    BEGIN  -- borrow: 该借卡的那几次借到没有 (按规定不给卡的那些次先去掉, 不回它们的数)
      WITH e AS (
        SELECT b.created_at at, b.meta->'lessons'->>'st' st
          FROM autowriter.batch_metrics b
         WHERE b.created_at > now() - interval '30 days' AND b.meta->>'mode' = 'tool_call'
           AND b.meta->>'tool' IN ('open_project', 'borrow_lessons')
           AND coalesce(b.meta->'lessons'->>'st', 'withheld') <> 'withheld'),
      f AS (   -- 没借到的那次, 过后补借到了就不算: 补借到的更晚, 下面只数最近一次借到以后的。还没满 10 分钟的先不判, 可能正在补
        SELECT e.at, CASE e.st WHEN 'borrowed' THEN 'ok' WHEN 'empty' THEN 'none' ELSE 'bad' END k
          FROM e WHERE e.st IN ('borrowed', 'empty') OR e.at < now() - interval '10 minutes'),
      g AS MATERIALIZED (   -- 先算好这一个时刻。不写 MATERIALIZED, 它会对每一行重算一遍, 用时按次数的平方涨
        SELECT coalesce(max(f.at) FILTER (WHERE f.k = 'ok'), '-infinity'::timestamptz) ok_at FROM f)
      SELECT jsonb_build_object(   -- 只回这三个数。不回时刻、不回总次数: 回了就能倒推出按规定不给卡的是哪些天
               'recent_ok', coalesce(bool_or(f.k = 'ok' AND f.at > now() - interval '4 days'), false),
               'bad_streak', count(*) FILTER (WHERE f.k = 'bad' AND f.at > g.ok_at),
               'none_streak', count(*) FILTER (WHERE f.k = 'none' AND f.at > g.ok_at)) INTO v FROM f, g;
      r := r || jsonb_build_object('borrow', v);
    EXCEPTION WHEN OTHERS THEN r := r || jsonb_build_object('borrow', jsonb_build_object('err', SQLSTATE)); END;

    BEGIN  -- commits: 最近一个写稿日和最近 3 次存稿判了几篇 (没接上判稿的先去掉, 那种归 wiring); 排版页出来没有; 有没有存进空正文
      WITH c AS (
        SELECT b.created_at at, (b.created_at AT TIME ZONE 'Asia/Shanghai')::date d,
               coalesce((b.counters->>'written')::int, 0) w0, coalesce((b.counters->>'judge_ok')::int, 0) jok,
               coalesce((b.meta->'view'->>'issued') = 'true', false) issued,
               (SELECT count(*) FROM jsonb_array_elements(CASE WHEN jsonb_typeof(b.meta->'judge') = 'array'
                       THEN b.meta->'judge' ELSE '[]'::jsonb END) x WHERE x->>'status' = 'not_configured') nocfg,
               (SELECT count(*) FROM jsonb_array_elements(CASE WHEN jsonb_typeof(b.meta->'judge') = 'array'
                       THEN b.meta->'judge' ELSE '[]'::jsonb END) x WHERE coalesce(x->>'ledger_error', '') <> '') lost,
               row_number() OVER (ORDER BY b.created_at DESC) rn
          FROM autowriter.batch_metrics b
         WHERE b.created_at > now() - interval '30 days' AND b.meta->>'mode' = 'deskcore_commit'
           AND coalesce((b.counters->>'written')::int, 0) > 0),
      w AS (SELECT c.at, c.d, c.w0 - c.nocfg n, c.jok, row_number() OVER (ORDER BY c.at DESC) k FROM c WHERE c.w0 > c.nocfg)
      SELECT jsonb_build_object('last_at', max(c.at),
               'last3_written', (SELECT sum(w.n) FROM w WHERE w.k <= 3), 'last3_judged', (SELECT sum(w.jok) FROM w WHERE w.k <= 3),
               'day', (SELECT max(w.d) FROM w),
               'day_written', (SELECT sum(w.n) FROM w WHERE w.d = (SELECT max(x.d) FROM w x)),
               'day_judged', (SELECT sum(w.jok) FROM w WHERE w.d = (SELECT max(x.d) FROM w x)),
               'ledger_lost_7d', sum(c.lost) FILTER (WHERE c.at > now() - interval '7 days'),
               'last5', count(*) FILTER (WHERE c.rn <= 5), 'last5_page', count(*) FILTER (WHERE c.rn <= 5 AND c.issued),
               'days_4d', count(DISTINCT c.d) FILTER (WHERE c.at > now() - interval '4 days'),
               'written_4d', coalesce(sum(c.w0) FILTER (WHERE c.at > now() - interval '4 days'), 0),
               'empty_7d', (SELECT count(*) FROM autowriter.draft_snapshots s
                             WHERE s.promoted_at > now() - interval '7 days' AND length(btrim(coalesce(s.body, ''))) < 20))
        INTO v FROM c;
      r := r || jsonb_build_object('commits', v);
    EXCEPTION WHEN OTHERS THEN r := r || jsonb_build_object('commits', jsonb_build_object('err', SQLSTATE)); END;

    BEGIN  -- judge_calls: 查违规、评论打分最近几次真判了没有 (看判了几条, 不看状态字; 那一刻项目还没接上的不算)
      WITH k AS (
        SELECT b.created_at at, 'rules' k,
               coalesce((b.meta->'rules'->>'judged')::int, 0) > 0 AND coalesce((b.meta->'rules'->>'not_finished')::int, 0) = 0 ok,
               coalesce((b.meta->'rules'->>'judged')::int, 0) = 0 dead
          FROM autowriter.batch_metrics b
         WHERE b.created_at > now() - interval '30 days' AND b.meta->>'mode' = 'tool_call' AND b.meta->>'tool' = 'check_rules'
           AND b.meta->>'outcome' = 'ok' AND coalesce((b.meta->'rules'->>'versions')::int, 1) > 0
           AND EXISTS (SELECT 1 FROM autowriter.tv_project_map t WHERE t.project_id = b.project_id AND t.created_at <= b.created_at)
        UNION ALL
        SELECT b.created_at, 'comments', b.meta->'comments'->>'judge_status' = 'ok', b.meta->'comments'->>'judge_status' <> 'ok'
          FROM autowriter.batch_metrics b
         WHERE b.created_at > now() - interval '30 days' AND b.meta->>'mode' = 'tool_call' AND b.meta->>'tool' = 'score_comments'
           AND b.meta->>'outcome' = 'ok' AND coalesce(b.meta->'comments'->>'judge_status', 'not_configured') <> 'not_configured'),
      c AS (SELECT k.*, max(k.at) FILTER (WHERE NOT k.dead) OVER (PARTITION BY k.k) live_at FROM k)
      SELECT coalesce(jsonb_object_agg(q.k, q.j), '{}'::jsonb) INTO v FROM (
        SELECT c.k, jsonb_build_object('last_at', max(c.at), 'last_ok', max(c.at) FILTER (WHERE c.ok),
                 'dead_streak', count(*) FILTER (WHERE c.dead AND c.at > coalesce(c.live_at, '-infinity')),
                 'partial_24h', count(*) FILTER (WHERE NOT c.ok AND NOT c.dead AND c.at > now() - interval '24 hours')) j
          FROM c GROUP BY c.k) q;
      r := r || jsonb_build_object('judge_calls', v);
    EXCEPTION WHEN OTHERS THEN r := r || jsonb_build_object('judge_calls', jsonb_build_object('err', SQLSTATE)); END;

    BEGIN  -- compile: 新规则编成检查没有
      SELECT jsonb_build_object(
               'waiting_30m', count(*) FILTER (WHERE m.created_at < now() - interval '30 minutes'),
               'waiting_6h', count(*) FILTER (WHERE m.created_at < now() - interval '6 hours'),
               'last_at', (SELECT max(c.compiled_at) FROM autowriter.rule_compiles c)) INTO v
        FROM autowriter.memories m
       WHERE m.status = 'confirmed' AND m.memory_type = 'rule' AND m.created_at > now() - interval '14 days'
         AND NOT EXISTS (SELECT 1 FROM autowriter.rule_compiles c WHERE c.memory_id = m.id);
      r := r || jsonb_build_object('compile', v);
    EXCEPTION WHEN OTHERS THEN r := r || jsonb_build_object('compile', jsonb_build_object('err', SQLSTATE)); END;

    BEGIN  -- draw: 发角度时参考数据是现算的 (live)、快照 (snap) 还是没有 (uniform)
      SELECT jsonb_build_object('last_at', max(a.drawn_at), 'n', count(*),
               'live', count(*) FILTER (WHERE a.dims #>> '{_draw,ps}' = 'live'),
               'snap', count(*) FILTER (WHERE a.dims #>> '{_draw,ps}' = 'snap'),
               'none', count(*) FILTER (WHERE coalesce(a.dims #>> '{_draw,ps}', 'uniform') NOT IN ('live', 'snap')))
        INTO v FROM (SELECT x.dims, x.drawn_at FROM autowriter.angle_ledger x
                      WHERE x.drawn_at > now() - interval '14 days' ORDER BY x.drawn_at DESC LIMIT 60) a;
      r := r || jsonb_build_object('draw', v);
    EXCEPTION WHEN OTHERS THEN r := r || jsonb_build_object('draw', jsonb_build_object('err', SQLSTATE)); END;

    BEGIN  -- embed: 最近 5 篇有标题的存稿, 标题向量算出来没有。没写标题的不算: 本来就没有标题可比 (补录进来的老帖有这种), 一篇就能让这一格黄好几天
      SELECT jsonb_build_object('last_at', max(q.created_at), 'n', count(*), 'missing', count(*) FILTER (WHERE q.novec)) INTO v
        FROM (SELECT f.created_at, f.title_embedding IS NULL novec FROM autowriter.draft_fingerprints f
               WHERE coalesce(btrim(f.title), '') <> '' ORDER BY f.created_at DESC LIMIT 5) q;
      r := r || jsonb_build_object('embed', v);
    EXCEPTION WHEN OTHERS THEN r := r || jsonb_build_object('embed', jsonb_build_object('err', SQLSTATE)); END;

    BEGIN  -- wiring: 在写的项目接没接上判稿和经验卡 (只回个数)
      SELECT jsonb_build_object('active_7d', count(*) FILTER (WHERE p.last_at > now() - interval '7 days'), 'active_14d', count(*),
               'unwired_7d', count(*) FILTER (WHERE NOT p.wired AND p.last_at > now() - interval '7 days'),
               'unwired_14d', count(*) FILTER (WHERE NOT p.wired)) INTO v
        FROM (SELECT b.project_id, max(b.created_at) last_at,
                     EXISTS (SELECT 1 FROM autowriter.tv_project_map t WHERE t.project_id = b.project_id) wired
                FROM autowriter.batches b
               WHERE b.created_at > now() - interval '14 days' AND b.params->>'source' IS DISTINCT FROM 'ingest'
               GROUP BY b.project_id) p;
      r := r || jsonb_build_object('wiring', v);
    EXCEPTION WHEN OTHERS THEN r := r || jsonb_build_object('wiring', jsonb_build_object('err', SQLSTATE)); END;

    BEGIN  -- links: 每晚对稿、写回、改稿对比; 新帖漏没漏过对稿; 近 14 天对上几篇 (补录的不算); 最近一趟跑成没有 (nightly_run)
      WITH u AS (SELECT now() AT TIME ZONE 'UTC' t),
      nn AS (SELECT n.ingested_at i, l.match_kind mk FROM truth_vault.notes n LEFT JOIN autowriter.tv_note_links l ON l.note_id = n.note_id, u
              WHERE n.ingested_at > u.t - interval '14 days'),
      df AS MATERIALIZED (SELECT max(d.computed_at) at FROM autowriter.tv_edit_diffs d),
      -- 比最近一条对比更晚写回、该比却还没比的。哪些该比照 deskcore/core.py 的 _tv_edit_diffs: 发了以后才存的、写手自己改的那版 (record_edit)、
      -- 两边有一边没有正文的, 都不比
      owed AS (SELECT 1 FROM df, autowriter.tv_note_links o
                 JOIN autowriter.versions w ON w.id = o.version_id JOIN autowriter.items i ON i.id = w.item_id JOIN autowriter.batches b ON b.id = i.batch_id
                 JOIN truth_vault.notes n ON n.note_id = o.note_id
                WHERE o.synced_to_tv_at > coalesce(df.at, '-infinity') AND o.match_kind IN ('body_exact', 'title_exact', 'fuzzy', 'edited', 'tv_lineage')
                  AND coalesce(o.lag_days, 0) >= 0 AND b.params->>'via' IS DISTINCT FROM 'record_edit'
                  AND regexp_replace(coalesce(w.body, ''), '#[^[:space:]#]+|[[:space:]]', '', 'g') <> '' AND coalesce(n.body, '') <> ''
                  AND NOT EXISTS (SELECT 1 FROM autowriter.tv_edit_diffs d WHERE d.note_id = o.note_id AND d.version_id = o.version_id) LIMIT 1)
      SELECT jsonb_build_object('last_gate', max(l.gate_at), 'last_synced', max(l.synced_to_tv_at),
               'unsynced_26h', count(*) FILTER (WHERE l.synced_to_tv_at IS NULL AND l.match_kind NOT IN ('unmatched', 'ingested')
                                                 AND l.updated_at < now() - interval '26 hours'),
               -- 改稿对比做齐到几点。没有欠着的, 就是做齐到最近一次写回; 欠着, 就停在最近一条对比那一刻。只回最近一条对比的时刻的话, 新对上的恰好是
               -- 不用比的那种, 面板就当对比停了
               'last_diff', (SELECT CASE WHEN EXISTS (SELECT 1 FROM owed) THEN df.at
                                         ELSE greatest(df.at, (SELECT max(s.synced_to_tv_at) FROM autowriter.tv_note_links s)) END FROM df),
               'unlinked_36h', (SELECT count(*) FROM nn, u WHERE nn.mk IS NULL AND nn.i < u.t - interval '36 hours'),
               'new_14d', (SELECT count(*) FROM nn WHERE nn.mk <> 'ingested'),
               'matched_14d', (SELECT count(*) FROM nn WHERE nn.mk NOT IN ('unmatched', 'ingested')),
               -- 线上那条定时跑的才算数; 人在自己电脑上补跑, 跑成了算补上, 没跑成不算线上坏。结束时刻是开跑加耗时, 半路被杀的没有;
               -- 开跑那一下没记上的, 收尾才补一行, 那一行的时刻已经是跑完了, 再加一遍耗时就落到将来, 所以不许晚过现在。没写耗时的也没有:
               -- least 不管空的那个, 会把「现在」当成结束时刻
               'nightly_run', (SELECT jsonb_build_object('at', b.created_at, 'state', b.meta->>'status', 'ended_at',
                                        CASE WHEN b.meta->>'status' <> 'running' AND b.meta->>'elapsed_s' IS NOT NULL
                                             THEN least(b.created_at + make_interval(secs => (b.meta->>'elapsed_s')::int), now()) END)
                                 FROM autowriter.batch_metrics b
                                WHERE b.meta->>'mode' = 'tv_sync_run' AND b.created_at > now() - interval '30 days'
                                  AND (b.meta->>'railway' = 'true' OR (b.meta->>'status' = 'ok' AND b.meta->>'write_tv' = 'true'))
                                ORDER BY b.created_at DESC LIMIT 1)) INTO v
        FROM autowriter.tv_note_links l;
      r := r || jsonb_build_object('links', v);
    EXCEPTION WHEN OTHERS THEN r := r || jsonb_build_object('links', jsonb_build_object('err', SQLSTATE)); END;

    BEGIN  -- context: 背景卡排队、整理; 近 3 天出的卡, 审稿第一家真审过几张、靠备用那家几张 (资料太少的卡本来就不送审, 不算); 几个项目最新那张卡一条事实都没有
           -- 标了「暂时不用」的项目不算没做成、也不算缺事实: 没人会去重做。标记在 default_params 里, 有的行存成一整段字, 有的存成对象, 所以按字找;
           -- 只认 true, 写坏的那一格按没标算 (同 deskcore/core.py 的 project_archived)
      WITH used AS (SELECT p.* FROM autowriter.project_context p
                     WHERE NOT EXISTS (SELECT 1 FROM autowriter.projects j WHERE j.id = p.project_id AND (j.default_params #>> '{}') ~ '"archived"\s*:\s*true')),
      latest AS (SELECT DISTINCT ON (p.project_id) p.status FROM used p
                  WHERE p.status <> 'retired' ORDER BY p.project_id, p.version DESC),
      cards AS (SELECT DISTINCT ON (p.project_id) p.card->'facts' facts FROM used p
                 WHERE p.status = 'ready' ORDER BY p.project_id, p.version DESC),
      s AS (SELECT p.run->'stages' s, p.ready_at, coalesce(p.ready_at, p.heartbeat_at) at FROM autowriter.project_context p
             WHERE jsonb_typeof(p.run->'stages') = 'array'),
      m AS (SELECT s.s, s.ready_at, s.at, (SELECT f.x->>'model' FROM jsonb_array_elements(s.s) WITH ORDINALITY f(x, n)
                          WHERE f.x->>'stage' = 'menxia' ORDER BY f.n LIMIT 1) m1 FROM s),
      rv AS (SELECT m.at, m.ready_at > now() - interval '3 days' fresh,
                    EXISTS (SELECT 1 FROM jsonb_array_elements(m.s) e(x) WHERE e.x->>'stage' = 'menxia' AND e.x->>'ok' = 'true' AND e.x->>'model' = m.m1) a,
                    EXISTS (SELECT 1 FROM jsonb_array_elements(m.s) e(x) WHERE e.x->>'stage' = 'menxia' AND e.x->>'ok' = 'true' AND e.x->>'model' <> m.m1) b FROM m WHERE m.m1 IS NOT NULL)
      SELECT jsonb_build_object(
               'waiting', count(*) FILTER (WHERE p.status = 'pending' AND p.claimable_at < now()),
               'oldest_wait', min(p.claimable_at) FILTER (WHERE p.status = 'pending' AND p.claimable_at < now()),
               'building', count(*) FILTER (WHERE p.status = 'building'),
               'oldest_beat', min(coalesce(p.heartbeat_at, p.claimed_at)) FILTER (WHERE p.status = 'building'),
               'last_created', max(p.created_at), 'last_ready', max(p.ready_at),
               'latest_failed', (SELECT count(*) FROM latest WHERE status = 'failed'),
               'fresh_n', (SELECT count(*) FROM rv WHERE fresh), 'fresh_ok', (SELECT count(*) FROM rv WHERE fresh AND a),
               'fresh_backup', (SELECT count(*) FROM rv WHERE fresh AND b AND NOT a),
               -- 最近一张送过审的卡几点出的: 和 last_review_ok 比要拿它, 不能拿 last_ready (资料太少的卡不送审, 也算在那里面)。正在做的不算, 还没审完
               'last_review_sent', (SELECT max(m.ready_at) FROM m WHERE m.m1 IS NOT NULL),
               'last_review_ok', (SELECT max(rv.at) FROM rv WHERE a),
               'no_facts', (SELECT count(*) FROM cards WHERE coalesce(jsonb_typeof(cards.facts), '') <> 'array' OR cards.facts = '[]'::jsonb)) INTO v
        FROM autowriter.project_context p;
      r := r || jsonb_build_object('context', v);
    EXCEPTION WHEN OTHERS THEN r := r || jsonb_build_object('context', jsonb_build_object('err', SQLSTATE)); END;

    BEGIN  -- knowledge: 自动起草的单子、等人核的条数
           -- 花到上限、重试满了才停的单子 (带着 error_class), 写出过草稿就算跑成过; 一条都没写出来的不算。比 '0' 用 jsonb 比, 写坏的那一格不会让整段报错
           -- 后台一次做一单, 一单能做一两个小时: 前面那单还在做 (10 分钟内有动静) 时, 后面排着的不算没人接, oldest_wait 是空的 (排着几单照回);
           -- 它做完了, 从轮到的那一刻起算
      SELECT jsonb_build_object('jobs', count(*),
               'waiting', count(*) FILTER (WHERE j.claimed_at IS NULL AND j.finished_at IS NULL),
               'oldest_wait', CASE WHEN count(*) FILTER (WHERE j.claimed_at IS NULL AND j.finished_at IS NULL) > 0
                                    AND count(*) FILTER (WHERE j.status = 'running' AND j.heartbeat_at > now() - interval '10 minutes') = 0
                                   THEN greatest(min(j.created_at) FILTER (WHERE j.claimed_at IS NULL AND j.finished_at IS NULL), max(j.finished_at)) END,
               'last_done', max(j.finished_at) FILTER (WHERE coalesce(j.error_class, '') = '' OR (j.status = 'done' AND j.result->'added' > '0'::jsonb)),
               'last_failed', max(coalesce(j.finished_at, j.claimed_at, j.created_at)) FILTER (WHERE j.status = 'failed'),
               'drafts', (SELECT count(*) FROM autowriter.knowledge_entries e WHERE e.status = 'draft'),
               'reviewed', (SELECT count(*) FROM autowriter.knowledge_entries e WHERE e.reviewed_at IS NOT NULL),
               'oldest_draft', (SELECT min(e.created_at) FROM autowriter.knowledge_entries e WHERE e.status = 'draft')) INTO v
        FROM autowriter.knowledge_draft_jobs j;
      r := r || jsonb_build_object('knowledge', v);
    EXCEPTION WHEN OTHERS THEN r := r || jsonb_build_object('knowledge', jsonb_build_object('err', SQLSTATE)); END;
  END IF;

  IF _part = 'tv' THEN
    BEGIN  -- sync: 每天该读的飞书表今天读全了没有 (该读 = 近 7 天有 3 天以上「开跑过」; 按「读完过」算的话, 一张表坏 5 天就掉出名单、自己变绿); 读到几行、进库几行
      WITH d0 AS (SELECT date_trunc('day', now()) t),
      n AS (SELECT s.project_id, max(s.completed_at) last_done,
                   count(DISTINCT (s.started_at AT TIME ZONE 'UTC')::date) FILTER (WHERE s.started_at >= d0.t - interval '7 days' AND s.started_at < d0.t) d7,
                   count(DISTINCT (s.started_at AT TIME ZONE 'UTC')::date) FILTER (WHERE s.started_at >= d0.t - interval '14 days' AND s.started_at < d0.t - interval '7 days') d14,
                   coalesce(bool_or(s.completed_at >= d0.t + interval '2 hours'), false) today,
                   coalesce(bool_or(s.completed_at >= d0.t - interval '22 hours' AND s.completed_at < d0.t + interval '2 hours'), false) prev
              FROM truth_vault.note_sync_runs s, d0 GROUP BY 1),
      l AS (SELECT DISTINCT ON (s.project_id) s.project_id, s.run_id, s.seen_count FROM truth_vault.note_sync_runs s
             WHERE s.completed_at > now() - interval '30 hours' ORDER BY s.project_id, s.started_at DESC)
      SELECT jsonb_build_object('expected', count(*) FILTER (WHERE d7 >= 3), 'today', count(*) FILTER (WHERE d7 >= 3 AND today),
               'prev', count(*) FILTER (WHERE d7 >= 3 AND prev), 'dropped', count(*) FILTER (WHERE d14 >= 3 AND d7 < 3),
               'oldest_last', min(last_done) FILTER (WHERE d7 >= 3), 'last_at', max(last_done),
               'rows_seen', (SELECT sum(l.seen_count) FROM l),
               'rows_saved', (SELECT count(*) FROM l JOIN truth_vault.notes x ON x.project_id = l.project_id AND x.last_seen_run_id = l.run_id)) INTO v FROM n;
      r := r || jsonb_build_object('sync', v);
    EXCEPTION WHEN OTHERS THEN r := r || jsonb_build_object('sync', jsonb_build_object('err', SQLSTATE)); END;

    BEGIN  -- label: 打标签、评论、打分
      WITH u AS (SELECT now() AT TIME ZONE 'UTC' t),
      cq AS (SELECT c.project_id, max(c.created_at) z, count(DISTINCT c.created_at::date) FILTER (WHERE c.created_at < u.t - interval '5 days') act
               FROM truth_vault.comments c, u WHERE c.created_at > u.t - interval '19 days' GROUP BY 1)
      SELECT jsonb_build_object('unlabeled_30h', count(*) FILTER (WHERE n.essence_annotated_at IS NULL AND n.ingested_at < u.t - interval '30 hours'),
               'unlabeled_54h', count(*) FILTER (WHERE n.essence_annotated_at IS NULL AND n.ingested_at < u.t - interval '54 hours'),
               'last_label', max(n.essence_annotated_at) AT TIME ZONE 'UTC', 'last_note', max(n.ingested_at) AT TIME ZONE 'UTC',
               'last_note_30h', max(n.ingested_at) FILTER (WHERE n.ingested_at < u.t - interval '30 hours') AT TIME ZONE 'UTC',
               'notes_today', count(*) FILTER (WHERE (n.ingested_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Shanghai')::date = (now() AT TIME ZONE 'Asia/Shanghai')::date),
               'last_comment', (SELECT max(c.created_at) AT TIME ZONE 'UTC' FROM truth_vault.comments c),
               'comments_quiet', (SELECT count(*) FROM cq, u x WHERE cq.act >= 7 AND cq.z < x.t - interval '5 days'),
               'last_score', (SELECT max(c.scored_at) FROM truth_vault.content_scores c),
               'score_behind', (SELECT count(*) FROM (SELECT project_id, max(scored_at) z FROM truth_vault.content_scores GROUP BY 1) sc
                                  JOIN (SELECT project_id, max(ingested_at) z FROM truth_vault.notes GROUP BY 1) ld USING (project_id)
                                 WHERE ld.z - interval '30 hours' > (sc.z AT TIME ZONE 'UTC'))) INTO v
        FROM truth_vault.notes n, u;
      r := r || jsonb_build_object('label', v);
    EXCEPTION WHEN OTHERS THEN r := r || jsonb_build_object('label', jsonb_build_object('err', SQLSTATE)); END;

    BEGIN  -- features: 近 30 天入库、满 30 小时还没抽内容特征的
      SELECT jsonb_build_object('notes_30d', count(*), 'pending_30h', count(*) FILTER (WHERE q.at IS NULL AND q.ing < u.t - interval '30 hours'),
               'pending_54h', count(*) FILTER (WHERE q.at IS NULL AND q.ing < u.t - interval '54 hours'), 'last_at', max(q.at)) INTO v
        FROM (SELECT n.ingested_at ing, (SELECT max(a.extracted_at) FROM truth_vault.note_feature_answers a
                       WHERE a.subject_type = 'note' AND a.subject_id = n.note_id AND a.question_id = 'has_specific_time'
                         AND a.run_tag = 'primary' AND a.extractor LIKE 'llm:%') at
                FROM truth_vault.notes n WHERE n.ingested_at > (now() AT TIME ZONE 'UTC') - interval '30 days') q,
             (SELECT now() AT TIME ZONE 'UTC' t) u;
      r := r || jsonb_build_object('features', v);
    EXCEPTION WHEN OTHERS THEN r := r || jsonb_build_object('features', jsonb_build_object('err', SQLSTATE)); END;

    BEGIN  -- first_image: 首图压了几张、从什么时候起压着超过 10 张、一天半认了几张、题库是不是刚换。2026-11-16 要和 truth-vault scripts/first_image_pass.py 的 NEW_SINCE 一样, 那边改了这里跟着改
      WITH p AS (SELECT n.ingested_at i FROM truth_vault.first_image_bank_state s,
                        LATERAL truth_vault.first_image_candidates(s.bank_version, timestamp '2026-11-16 00:00:00', s.excluded_projects, false, 500) c
                        JOIN truth_vault.notes n USING (note_id)),
      u AS (SELECT now() AT TIME ZONE 'UTC' t)
      SELECT jsonb_build_object('pending', (SELECT count(*) FROM p), 'old_54h', (SELECT count(*) FROM p, u WHERE p.i < u.t - interval '54 hours'),
               'over_since', (SELECT (p.i + interval '54 hours') AT TIME ZONE 'UTC' FROM p ORDER BY p.i OFFSET 10 LIMIT 1),
               'last_at', max(f.updated_at), 'done_36h', count(*) FILTER (WHERE f.updated_at > now() - interval '36 hours'),
               'bank_new', (SELECT count(*) > 0 FROM truth_vault.first_image_bank_state s
                             WHERE s.bank_version IS DISTINCT FROM (SELECT x.bank_version FROM truth_vault.note_first_image x ORDER BY x.updated_at DESC LIMIT 1))) INTO v
        FROM truth_vault.note_first_image f;
      r := r || jsonb_build_object('first_image', v);
    EXCEPTION WHEN OTHERS THEN r := r || jsonb_build_object('first_image', jsonb_build_object('err', SQLSTATE)); END;

    BEGIN  -- shelf: 经验卡书架; 有没有人来挑过卡 (4 天合计, 不按天、不按项目)
      SELECT jsonb_build_object('cards', count(*) FILTER (WHERE c.is_curated), 'uncurated', count(*) FILTER (WHERE NOT c.is_curated),
               'last_card', max(c.curated_at) AT TIME ZONE 'UTC') INTO v FROM truth_vault.v_flywheel_lesson_cards c;
      v := v || (SELECT jsonb_build_object('last_hit', max(b.last_hit_at) AT TIME ZONE 'UTC',
               'hits_4d', count(*) FILTER (WHERE b.last_hit_at > (now() AT TIME ZONE 'UTC') - interval '4 days'),
               'last_select', max(b.created_at) FILTER (WHERE b.select_ms IS NOT NULL) AT TIME ZONE 'UTC')
        FROM truth_vault.flywheel_librarian_cache b WHERE b.consumer IN ('autowriter', 'deskcore'));
      r := r || jsonb_build_object('shelf', v);
    EXCEPTION WHEN OTHERS THEN r := r || jsonb_build_object('shelf', jsonb_build_object('err', SQLSTATE)); END;

    BEGIN  -- external: 外部爆款样本最近几趟进了多少、几个品类新鲜、遮名字
      WITH run AS (SELECT e.run_id, max(e.fetched_at) at, count(*) n, count(DISTINCT e.category) cats
                     FROM truth_vault.external_notes e WHERE e.fetched_at > now() - interval '40 days' GROUP BY 1),
      cat AS (SELECT e.category, max(e.fetched_at) at FROM truth_vault.external_notes e GROUP BY 1),
      day AS (SELECT (run.at AT TIME ZONE 'UTC')::date d, sum(run.n) n, max(run.cats) cats FROM run GROUP BY 1 ORDER BY 1 DESC LIMIT 1)
      SELECT jsonb_build_object('last_at', (SELECT max(at) FROM run), 'last_n', (SELECT n FROM day), 'last_cats', (SELECT cats FROM day),
               'last_full', (SELECT max(at) FROM run WHERE n >= 200),
               'cats', count(*), 'cats_8d', count(*) FILTER (WHERE cat.at > now() - interval '8 days'),
               'cats_14d', count(*) FILTER (WHERE cat.at > now() - interval '14 days'),
               'last_mask', (SELECT max(m.masked_at) FROM truth_vault.external_note_masks m),
               'unmasked', (SELECT count(*) FROM truth_vault.external_notes e
                             WHERE NOT EXISTS (SELECT 1 FROM truth_vault.external_note_masks m WHERE m.note_id = e.note_id))) INTO v
        FROM cat;
      r := r || jsonb_build_object('external', v);
    EXCEPTION WHEN OTHERS THEN r := r || jsonb_build_object('external', jsonb_build_object('err', SQLSTATE)); END;

    BEGIN  -- intake: 没登记过的列 (记在帖子自己那一行的 _undeclared 里; 那张隔离表 09-10 之后没人写, 不能用)、表现档认不出、投流写法认不出
           -- 投流里整格正好是「建议投流」的不算认不出: owner 12-25 定了它不是投过流 (TV D-292)。只是这里不数它, 投流怎么认、发给写作台的卡都没动
      WITH k AS (SELECT DISTINCT n.project_id, j.key FROM truth_vault.notes n,
                        LATERAL jsonb_object_keys(CASE WHEN jsonb_typeof(n.raw_extra->'_undeclared') = 'object' THEN n.raw_extra->'_undeclared' ELSE '{}'::jsonb END) j(key)
                  WHERE n.last_seen_at > now() - interval '3 days')
      SELECT jsonb_build_object('undeclared_cols', (SELECT count(*) FROM k), 'undeclared_projects', (SELECT count(DISTINCT k.project_id) FROM k),
               'tier_unmapped', (SELECT count(*) FROM truth_vault.notes n WHERE n.data_quality_flags ? 'tier_unmapped' AND n.last_seen_at > now() - interval '3 days'),
               'boost_unread', count(*), 'boost_since', min(b.first_seen_cn_day)) INTO v
        FROM truth_vault.v_paid_boost_quarantine b WHERE b.class = 'marker_like_unrecognized' AND b.raw_elem IS DISTINCT FROM '建议投流';
      r := r || jsonb_build_object('intake', v);
    EXCEPTION WHEN OTHERS THEN r := r || jsonb_build_object('intake', jsonb_build_object('err', SQLSTATE)); END;

    BEGIN  -- metrics: 发布 7-28 天的小红书帖, 曝光和阅读都空着的几篇
      SELECT jsonb_build_object('due', count(*), 'empty', count(*) FILTER (WHERE n.impressions IS NULL AND n.reads IS NULL),
               'oldest_empty', min(n.publish_time) FILTER (WHERE n.impressions IS NULL AND n.reads IS NULL)) INTO v
        FROM truth_vault.notes n, (SELECT now() AT TIME ZONE 'UTC' t) u
       WHERE n.platform = 'xiaohongshu' AND n.publish_time BETWEEN u.t - interval '28 days' AND u.t - interval '7 days';
      r := r || jsonb_build_object('metrics', v);
    EXCEPTION WHEN OTHERS THEN r := r || jsonb_build_object('metrics', jsonb_build_object('err', SQLSTATE)); END;

    BEGIN  -- quality: 整批改档、标好的被冲空、整张表没有数据列、首图的题一直没答成、选卡变慢
      WITH a AS (SELECT a.row_id, a.changed_cols c FROM truth_vault.audit_log a
                  WHERE a.table_name = 'notes' AND a.operation = 'UPDATE' AND a.occurred_at > now() - interval '30 hours'),
      sz AS (SELECT n.project_id, count(*) n,
                    count(*) FILTER (WHERE n.ingested_at BETWEEN u.t - interval '30 days' AND u.t - interval '7 days') old_n,
                    count(*) FILTER (WHERE n.ingested_at BETWEEN u.t - interval '30 days' AND u.t - interval '7 days'
                                       AND coalesce(n.impressions, n.reads, n.interactions) IS NOT NULL) old_ok
               FROM truth_vault.notes n, (SELECT now() AT TIME ZONE 'UTC' t) u GROUP BY 1),
      fl AS (SELECT n.project_id, count(*) c FROM a JOIN truth_vault.notes n ON n.note_id = a.row_id WHERE a.c ? 'tier' GROUP BY 1),
      sm AS (SELECT c.select_ms ms, row_number() OVER (ORDER BY c.created_at DESC) rn FROM truth_vault.flywheel_librarian_cache c
              WHERE c.select_ms IS NOT NULL)
      SELECT jsonb_build_object(
               'tier_jump', (SELECT count(*) FROM fl JOIN sz USING (project_id) WHERE fl.c > greatest(15, 0.1 * sz.n)),
               'blanked', (SELECT count(DISTINCT a.row_id) FROM a, LATERAL jsonb_each(a.c) k
                            WHERE k.key IN ('intent', 'content_format', 'emotional_lever', 'product_focus', 'essence_annotated_at')
                              AND jsonb_typeof(k.value) = 'array' AND coalesce(k.value->>0, '') <> '' AND k.value->>1 IS NULL),
               'no_metrics', (SELECT count(*) FROM sz WHERE old_n >= 10 AND old_ok = 0),
               'fi_dead', (SELECT count(*) FROM (SELECT f.question_id FROM truth_vault.note_feature_answers f
                             WHERE f.subject_type = 'note' AND f.bank_version LIKE 'fi-%' AND f.question_id LIKE 'img%'
                               AND f.extracted_at > now() - interval '14 days'
                             GROUP BY 1 HAVING count(*) >= 30 AND count(f.answer) = 0) z),
               'select_ms', (SELECT percentile_disc(0.5) WITHIN GROUP (ORDER BY ms) FROM sm WHERE rn <= 5),
               'select_ms_usual', (SELECT percentile_disc(0.5) WITHIN GROUP (ORDER BY ms) FROM sm WHERE rn BETWEEN 6 AND 65)) INTO v;
      r := r || jsonb_build_object('quality', v);
    EXCEPTION WHEN OTHERS THEN r := r || jsonb_build_object('quality', jsonb_build_object('err', SQLSTATE)); END;

    BEGIN  -- snapshot: 选题页每天那份快照 (service_role 读不到 workbench, 走下面那个小函数)
      r := r || jsonb_build_object('snapshot', autowriter.flow_snapshot());
    EXCEPTION WHEN OTHERS THEN r := r || jsonb_build_object('snapshot', jsonb_build_object('err', SQLSTATE)); END;
  END IF;

  RETURN r;
END;
$$;

REVOKE ALL ON FUNCTION autowriter.flow_signals(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION autowriter.flow_signals(text) FROM anon;
REVOKE ALL ON FUNCTION autowriter.flow_signals(text) FROM authenticated;
GRANT EXECUTE ON FUNCTION autowriter.flow_signals(text) TO service_role;
