-- ══════════════════════════════════════════════════════════════════════
-- 027 · 多写手团队层 / 个人层隔离(W-76 / D-208, 2026-12-09)
--
-- 为什么
-- ──────
-- 两位写手虽然拿的是不同的钥匙, 过去 DESKCORE_KEYS 里共用同一个 user_id(即 projects.owner_id),
-- 导致所有写手的个人调校笔记、手动精修、正负例、写作规则、排期/归档欠账全混在一起。
-- 引入「团队身份(team_id = projects.owner_id) + 个人身份(user_id) + 团队规则管理员(team_rule_admin)」后:
--   1. autowriter.memories 增加 layer 列('team' | 'personal', DEFAULT 'team'),
--      存量规则自动归入 'team' 层(零重写、PG11+ 常量默认值不扫表);
--      新写入默认落到 'personal' 层(由应用层 record_rule 控制), 写 'team' 层需显式指定且持 team_rule_admin。
--   2. deskcore_save_style_cas(021) 原先硬编码校验 projects.owner_id = _user_id,
--      写手使用独立个人 user_id 后会被拒成 42501。升级为接收可选 _team_id(DEFAULT NULL → 退回 _user_id),
--      按 effective_team 校验项目归属, 而 user_calibration_notes / style_edits 仍严格按 _user_id 隔离。
--   3. deskcore_rule_set_state / deskcore_rule_undo(025) 升级为接收可选 _team_id / _team_rule_admin(DEFAULT NULL):
--      · layer='personal': 只许 cur.user_id = _user_id 改动/撤销(即使 team_rule_admin 也不能碰别人的个人规则);
--      · layer='team': 只许 team_rule_admin 改动/撤销, 且核项目归属 effective_team(全局团队规则核 cur.user_id = effective_team);
--      · 兼容旧调用: 不传 _team_id(或 _team_id = _user_id) 且未传 _team_rule_admin 时, 沿用单人/共号模式口径。
--
-- 幂等、先后与回滚
-- ────────────────
-- · 幂等: ADD COLUMN IF NOT EXISTS + 约束存在性检查 + CREATE INDEX IF NOT EXISTS + DROP 旧签名 + CREATE OR REPLACE + REVOKE/GRANT。
-- · 开头 SET LOCAL lock_timeout = '3s': 拿不到锁整段回滚、什么都不变, 不排长队堵业务。
-- · 先跑 027 再把 DESKCORE_KEYS 切到独立 user_id + team_id; 代码上线前跑 027 零影响(新增参数都有 DEFAULT NULL,
--   memories.layer 默认 'team' 不影响旧查询)。
-- · ⚠️ 000_baseline.sql 里有同口径的列/约束/索引及三个函数逐字节相同的定义(tests/test_baseline_parity.py 守着)。
-- ══════════════════════════════════════════════════════════════════════

BEGIN;
SET LOCAL lock_timeout = '3s';

-- 1. memories.layer: 'team'(团队共享规则, 存量默认) | 'personal'(写手个人规则)
ALTER TABLE autowriter.memories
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

-- 2. deskcore_save_style_cas: 去掉 021 的 5 参旧签名(避免重载), 升级为 6 参(带 _team_id DEFAULT NULL)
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

-- 3. deskcore_rule_set_state / deskcore_rule_undo: 去掉 025 的旧签名, 加入团队层 / 个人层与管理员权限校验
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

COMMIT;
