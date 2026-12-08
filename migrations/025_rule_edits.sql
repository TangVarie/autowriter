-- ══════════════════════════════════════════════════════════════════════
-- 025 · 规则改动留痕 + 改档位 / 撤销的原子函数(2026-12-08)
--
-- 为什么
-- ──────
-- 负责人 12-08 定: 规定页以后让写手自己停用、恢复、改字、删除这个项目的规则, 最近 20 次能撤销; 每次改动都要
-- 留下谁改的(钥匙备注名)、从页面还是对话、改前改后、什么时候、撤销的是哪一次。今天一样都没有:
-- store.update_memory_fields 就地改 memories, 改完什么都不剩, 撤销无从谈起。
-- 写作台经 PostgREST 一次一个请求, 「改规则 + 记一行」要在一个事务里, 只能写成 SQL 函数。
--
-- 这次做什么
-- ──────────
-- 1. 表 autowriter.rule_edits: 一次改动一行(列的意思写在建表语句里)。action 永远说「这次对规则做了什么」,
--    undoes 说「它撤销的是哪一次」: 撤销一次档位改动记成 action='state' + undoes。
--    前后两张整行快照去掉 embedding(约 10 KB 一张、档位改动从不动它、旧模型的向量恢复回去是错的, 见 008),
--    由 CHECK 钉死; 其余什么都能往 jsonb 里放, 以后加东西不用 ALTER。
-- 2. deskcore_rule_set_state: 锁住那条规则 → 核它属于这个项目(全局规则核身份)→ 可选地核「我看到的是这样」
--    → 改档位 → 记一行, 一个事务。对话能改 status / muted_until / severity / applicability,
--    页面只能改 status / muted_until(负责人批的是停用、恢复; 要开别的, CREATE OR REPLACE 这个函数即可)。
--    frequency 不在里面: 那是 record_rule 的计数, 没有哪个动作改它。
-- 3. deskcore_rule_undo: 只按编号撤一次档位改动, 别的都从留痕里取。这条规则之后又改过、值和留痕对不上
--    (Streamlit 或 record_rule 合并时改过)、已经撤过、规则换了项目或范围, 都拒(PT409)。可以撤「撤销」(重做)。
-- 4. 只追加的触发器(见下)。
-- 项目归谁仍然只由 Python 的 assert_project_access 判(唯一实现); 函数只核「规则属于传进来的项目」和
-- 「全局规则属于传进来的身份」, 挡的是页面表单上伪造的 memory_id。
-- via / by_name / by_key 是写作台自己说的, 数据库验证不了: 代码要按路由写死 via, 从服务端的钥匙记录取
-- 备注名和指纹, 不能取请求里的值。by_key 是钥匙的短指纹, 页面改动必带(每把钥匙每小时 30 次的限额和吊销
-- 钥匙要用); 它得是带服务端密钥的 HMAC-SHA256 截成 16 位十六进制, 不能是钥匙本身的哈希(钥匙短, 能反推)。
-- 备注名为空时传和别处一样的兜底名; 函数把控制字符换成空格、去掉首尾空格、截到 40 字(同 core.py 的 [:40])。
--
-- 不做什么(以后做, 都不用 ALTER 这张表)
-- ──────────────────────────────────────
-- 改字、删除和撤回、项目总要求(target='requirement')、rule_compiles 快照(放进删除那一行的 before 里)、
-- 按钥匙限额的索引(以后 CREATE INDEX)。撤销这几种由后面的迁移 CREATE OR REPLACE deskcore_rule_undo, 签名不变。
-- record_rule 新建 / 合并的留痕不另建函数: 由应用以 service_role 直接 INSERT(action 'create' / 'merge')。
-- 函数也做不成原子的(db.upsert_memory 和后面两次写本来就是几次请求), 行的形状由 CHECK 钉着。约定:
--   · 在 upsert_memory 返回之后、后面的写之前插这一行, 用它返回的那一行做 after(去掉 embedding),
--     project_id 取那一行的, 不取请求里的; 合并拿不到改前的整行, before 填 NULL;
--   · 不写 id 和 created_at(都用默认值);
--   · 插入失败的报错要过现有的脱敏(CHECK 失败的 DETAIL 带整行)。
-- 编号的先后只对两个函数写的行可靠: 它们在规则的行锁下取号, 撤销靠它判「之后又改过」。应用自己插的这一行
-- 是另一个请求、不拿行锁, 中间要是插进一次页面改动, 那次改动的编号反而更小: 列表里合并排在它后面, 合并那行的
-- after 和规则现在的样子对不上, 撤那次改动会被误拒成 changed_again。窗口只有一个请求来回。代码 PR 二选一:
-- 合并的留痕改走一个小函数(锁住规则、拿规则现在的整行做 after, 不用动表), 或者接受并写明这种误拒。
--
-- 只追加怎么做到的
-- ────────────────
-- 照样授 service_role 四个权限(tests/sql_parity_check.py「每张表 service_role 都有增删改查」不开例外),
-- 改、删、清空由触发器挡, 属主(postgres, SQL Editor 和修数脚本的身份)也挡; 表级授权挡不住属主,
-- 而且生产库上靠收回权限做的只追加已经漂过(calibration_note_audit)。
-- 只有一种删法放行: 删项目时 ON DELETE CASCADE 带过来的。认法是两条都成立: 当前身份是这张表的属主(PG 执行
-- 外键的级联动作时把身份切成引用表的属主), 并且项目已经不在了。只看项目在不在不够: service_role 能在一条语句里
-- 先把项目改到别的 id、再删它的留痕(触发器那一刻项目「不在」), 下一条语句再改回来。所以触发器函数是
-- SECURITY INVOKER(DEFINER 下当前身份永远是属主), 属主查 projects 也不受 RLS 影响; 查属主写全 pg_catalog.pg_class
-- (临时表在 search_path 之前, 能冒名)。全局规则的留痕(project_id 为 NULL)永远删不掉。
-- service_role 没有 TRUNCATE 权限(42501), 属主清空报 55000。两个触发器开成 ALWAYS: 设
-- session_replication_role = replica(恢复和修数常用)也关不掉; 只有属主 ALTER TABLE ... DISABLE TRIGGER 关得掉。
-- 挡不住的: 拿着 service_role 的人删掉整个项目(规则、稿子跟着级联没了), 再把项目和留痕按原编号插回去
-- (OVERRIDING SYSTEM VALUE, 编号、时间、谁改的都能造)。这要靠收紧 service_role 本身, 不在这张表上。
--
-- 错误码(给用它的代码 PR)
-- ────────────────────────
--   22023  入参或取值不对(400)              PT404  规则 / 改动不存在, 或不是这个项目的(PostgREST 回 404)
--   42501  身份缺失、全局规则上页面、全局规则不是这个身份、规则不在这个项目(消息不以 permission denied 开头)
--   PT409  之后又改过 / 值对不上 / 已经撤过 / 规则挪过(PostgREST 回 409; 不用 40001, 免得被自动重试)。
--          五种拒法的 HINT 各是一个固定的词, 代码按它挑给写手的话, 不要比对英文消息:
--          stale_read(看到的已经不是现在的样子)/ changed_again(之后又改过)/ outside_log(留痕之外改过)/
--          already_undone(已经撤过)/ moved(规则换了项目或范围)
--   0A000  这种改动还不支持撤销             55000  碰了只追加的表(代码 bug)
--   55P03 / 57014 / 40P01  锁等待超时 / 语句超时 / 死锁, 过一会再试; 40001 只在 REPEATABLE READ 以上出现
--   (PostgREST 用 READ COMMITTED), 也是过一会再试
-- 没有一条消息带 "does not exist" 或 "could not find the function"(store.rpc_missing 会当成迁移没跑):
-- 取值解析失败(时间写错之类)PG 原本会把传进来的值回显在消息里, 这里一律换成固定的一句(22023)。
-- 函数的 search_path 只有 pg_catalog, 用到的表和类型都写全 autowriter.: 有人在 autowriter 里建一个同名的
-- to_jsonb / jsonb_populate_record 重载, 精确类型会压过 pg_catalog 的多态版本, 在 service_role 身份下执行。
--
-- 为什么能在生产库上跑
-- ────────────────────
-- 只建新东西, 不动 memories 和别的表, 不碰一行数据。第一次跑时建到 projects 的外键要短暂拿 projects 的
-- SHARE ROW EXCLUSIVE 锁(挡写 projects 几毫秒), 所以开头 SET LOCAL lock_timeout = '3s': 拿不到就整段回滚、
-- 什么都没变, 过一会再跑, 而不是排在长事务后面把写 projects 的请求都堵住。重跑时不碰 projects,
-- 但会短暂锁 rule_edits(建索引的检查、开 RLS、重建触发器), 同样最多等 3 秒。
-- 两个人同时第一次跑: 后到的那个会报 duplicate key value violates unique constraint "pg_type_typname_nsp_index"
-- (或者锁等待超时), 也是整段回滚、什么都没变, 说明别人已经跑完了; 再跑一遍应当只有 4 条「已存在, 跳过」的 NOTICE。
--
-- 可降级, 先后
-- ────────────
-- 今天没有代码用它, 跑了什么都不变, 写手不用做什么。第一个用它的代码 PR 补 doctor 探测, 并写明没跑时怎样。
--
-- 幂等: 表 / 索引 IF NOT EXISTS, 函数 CREATE OR REPLACE, 触发器 CREATE OR REPLACE TRIGGER, GRANT / REVOKE 重复
-- 执行是 no-op。⚠️ 000_baseline.sql 末尾有逐字节相同的一段(tests/test_baseline_parity.py 守着)。
-- 不依赖 024(生产库没跑 024)。用 postgres 跑(SQL Editor / apply_migration 的默认身份)。
--
-- 跑之前: autowriter.rule_edits 和 deskcore_rule_* 都还不在; pg_stat_activity 里没有 xact_start 超过 30 秒的
-- 写事务(只看 pid / state / backend_type / xact_start, 不看 query); anon / authenticated / service_role /
-- authenticator 对 schema autowriter 都没有 CREATE(has_schema_privilege)。
-- 生产库只跑合进 main 的那一版文件(不跑没合并的分支): 之后函数体再改, 生产库和 main 就悄悄不一样了,
-- doctor 探不到函数体。所以跑之后 025 的函数体要是又改了, 照下面重新核一遍 md5。
-- 跑完核(只读): tests/sql_parity_check.py 里 RULE_EDITS_FINGERPRINT_SQL 那一句在生产库的输出, 与本地 harness
-- 用 main 上的文件跑完后的输出比(列、约束、索引、触发器、属主、授权、三个函数的 md5(prosrc)); 0 个 policy、
-- 0 行; memories 不变(18 列、8 个约束、没有用户触发器); projects 多两个指向 rule_edits 的 RI 触发器;
-- get_advisors(security) 只多一条和别的只授 service_role 的表一样的「开了 RLS、没有 policy」。
-- harness 是 PG16, 先只读看一眼生产库的 SHOW server_version_num。col / rel / policies / ri / fn(含 md5)几行和
-- 大版本无关(rel 的授权按权限名列出, 不含 PG17 才有的 MAINTAIN), 必须逐字相同; con / idx / trg 几行是 PG
-- 反解析出来的, 大版本不同时写法可能有出入, 逐条对着看意思, 不要因为写法不同就回滚。
--
-- 回滚(留痕跟着没了)。DROP TABLE 要拿 projects 的 ACCESS EXCLUSIVE 锁(拆它上面那两个 RI 触发器), 等锁的时候
-- 所有读写 projects 的请求都排在它后面, 所以一样限 3 秒: 超时就整段回滚、什么都没变, 过一会再跑。
--   BEGIN;
--   SET LOCAL lock_timeout = '3s';
--   DROP FUNCTION IF EXISTS autowriter.deskcore_rule_undo(BIGINT, UUID, UUID, TEXT, TEXT, TEXT);
--   DROP FUNCTION IF EXISTS autowriter.deskcore_rule_set_state(UUID, UUID, UUID, JSONB, TEXT, TEXT, JSONB, TEXT);
--   DROP TABLE IF EXISTS autowriter.rule_edits;
--   DROP FUNCTION IF EXISTS autowriter.deskcore_rule_edits_append_only();
--   COMMIT;
-- 真要删掉某几行(比如有人把密钥贴进了规则原文): 只有属主能做, 一个事务里关触发器、删、再开, 并记进台账。
-- 撤销链要整条删(撤销它的、撤销「撤销」的……, 只删一半会被 undoes 的外键挡住, 整段回滚)。再开要开成 ALWAYS
-- (普通的 ENABLE 会改回 ORIGIN, replica 模式就又关得掉了)。删掉的是撤销那一行, 被撤的那次就又能撤;
-- 删掉的是后来的改动, 更早的改动也可能又能撤(值对不上的照样拒):
--   BEGIN;
--   SET LOCAL lock_timeout = '3s';
--   ALTER TABLE autowriter.rule_edits DISABLE TRIGGER rule_edits_append_only;
--   WITH RECURSIVE c AS (SELECT id FROM autowriter.rule_edits WHERE id IN (...)
--                        UNION SELECT e.id FROM autowriter.rule_edits e JOIN c ON e.undoes = c.id)
--   DELETE FROM autowriter.rule_edits WHERE id IN (SELECT id FROM c);
--   ALTER TABLE autowriter.rule_edits ENABLE ALWAYS TRIGGER rule_edits_append_only;
--   COMMIT;
-- ══════════════════════════════════════════════════════════════════════

BEGIN;
SET LOCAL lock_timeout = '3s';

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

CREATE OR REPLACE FUNCTION autowriter.deskcore_rule_set_state(
    _memory_id  UUID,
    _project_id UUID,
    _user_id    UUID,
    _fields     JSONB,
    _via        TEXT,
    _by_name    TEXT,
    _expect     JSONB DEFAULT NULL,
    _by_key     TEXT DEFAULT NULL
)
RETURNS TABLE(edit_id BIGINT, before JSONB, after JSONB)
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog
AS $$
DECLARE
    -- 对话能改的档位字段; 页面只能停用 / 恢复
    allowed      CONSTANT TEXT[] := ARRAY['status', 'muted_until', 'severity', 'applicability'];
    page_allowed CONSTANT TEXT[] := ARRAY['status', 'muted_until'];
    who     TEXT := btrim(left(btrim(regexp_replace(coalesce(_by_name, ''), '[[:cntrl:]]', ' ', 'g')), 40));
    bad     TEXT;
    pid     UUID;
    cur     autowriter.memories;
    want    autowriter.memories;
    seen    autowriter.memories;
    saved   autowriter.memories;
    new_id  BIGINT;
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
    -- 先核归属再看类型: 别的项目里的条目是什么, 一个字都不回
    IF cur.scope = 'global' THEN
        IF _via = 'page' THEN
            RAISE EXCEPTION 'global rule: not editable on the page' USING ERRCODE = '42501';
        END IF;
        IF cur.user_id IS DISTINCT FROM _user_id THEN
            RAISE EXCEPTION 'global rule of another identity' USING ERRCODE = '42501';
        END IF;
    ELSIF _project_id IS NULL OR cur.project_id IS DISTINCT FROM _project_id THEN
        RAISE EXCEPTION 'rule outside this project' USING ERRCODE = '42501';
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
REVOKE ALL ON FUNCTION autowriter.deskcore_rule_set_state(UUID, UUID, UUID, JSONB, TEXT, TEXT, JSONB, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION autowriter.deskcore_rule_set_state(UUID, UUID, UUID, JSONB, TEXT, TEXT, JSONB, TEXT) FROM anon;
REVOKE ALL ON FUNCTION autowriter.deskcore_rule_set_state(UUID, UUID, UUID, JSONB, TEXT, TEXT, JSONB, TEXT) FROM authenticated;
GRANT EXECUTE ON FUNCTION autowriter.deskcore_rule_set_state(UUID, UUID, UUID, JSONB, TEXT, TEXT, JSONB, TEXT) TO service_role;

CREATE OR REPLACE FUNCTION autowriter.deskcore_rule_undo(
    _edit_id    BIGINT,
    _project_id UUID,
    _user_id    UUID,
    _via        TEXT,
    _by_name    TEXT,
    _by_key     TEXT DEFAULT NULL
)
RETURNS TABLE(edit_id BIGINT, before JSONB, after JSONB)
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog
AS $$
DECLARE
    allowed      CONSTANT TEXT[] := ARRAY['status', 'muted_until', 'severity', 'applicability'];
    page_allowed CONSTANT TEXT[] := ARRAY['status', 'muted_until'];
    who     TEXT := btrim(left(btrim(regexp_replace(coalesce(_by_name, ''), '[[:cntrl:]]', ' ', 'g')), 40));
    ed      autowriter.rule_edits;
    pid     UUID;
    back_to JSONB;
    was     JSONB;
    cur     autowriter.memories;
    seen    autowriter.memories;
    want    autowriter.memories;
    saved   autowriter.memories;
    new_id  BIGINT;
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

    -- 编号是连号的: 不是这个项目的改动(全局的: 不是这个身份的、或从页面来)一律当没有,
    -- 不让人挨个试出别的项目改过什么, 也不去锁别的项目的规则
    SELECT e.* INTO ed FROM autowriter.rule_edits e WHERE e.id = _edit_id;
    IF NOT FOUND
       OR (ed.project_id IS NOT NULL AND ed.project_id IS DISTINCT FROM _project_id)
       OR (ed.project_id IS NULL
           AND (_via = 'page' OR coalesce(ed.after, ed.before) ->> 'user_id' IS DISTINCT FROM _user_id::TEXT)) THEN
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
    -- 规则换过项目或范围: 撤销那一行和被撤的那一行不在同一个项目, 那个项目以后就删不掉了(undoes 的外键)
    IF cur.scope IS DISTINCT FROM ed.after ->> 'scope' OR pid IS DISTINCT FROM ed.project_id THEN
        RAISE EXCEPTION 'rule moved since this edit' USING ERRCODE = 'PT409', HINT = 'moved';
    END IF;
    IF cur.scope = 'global' THEN
        IF _via = 'page' THEN
            RAISE EXCEPTION 'global rule: not editable on the page' USING ERRCODE = '42501';
        END IF;
        IF cur.user_id IS DISTINCT FROM _user_id THEN
            RAISE EXCEPTION 'global rule of another identity' USING ERRCODE = '42501';
        END IF;
    ELSIF _project_id IS NULL OR cur.project_id IS DISTINCT FROM _project_id THEN
        RAISE EXCEPTION 'rule outside this project' USING ERRCODE = '42501';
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
REVOKE ALL ON FUNCTION autowriter.deskcore_rule_undo(BIGINT, UUID, UUID, TEXT, TEXT, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION autowriter.deskcore_rule_undo(BIGINT, UUID, UUID, TEXT, TEXT, TEXT) FROM anon;
REVOKE ALL ON FUNCTION autowriter.deskcore_rule_undo(BIGINT, UUID, UUID, TEXT, TEXT, TEXT) FROM authenticated;
GRANT EXECUTE ON FUNCTION autowriter.deskcore_rule_undo(BIGINT, UUID, UUID, TEXT, TEXT, TEXT) TO service_role;

COMMIT;
