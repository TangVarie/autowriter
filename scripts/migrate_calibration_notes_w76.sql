-- ══════════════════════════════════════════════════════════════════════
-- W-76 / D-208: 存量 user_calibration_notes 清理并迁入项目共享基线模板
--
-- 背景(2026-12-09 负责人定):
--   旧配置下多位写手共用同一个 team user_id, 所以历史 user_calibration_notes
--   里混着多位写手的调校笔记(且含可能过时或互相冲突的条目)。
--   切换到多写手分层(个人 user_id + 团队 team_id)前:
--     1. 先人工审阅、清理过时或互相冲突的条目;
--     2. 把清理后的通用条目迁入 autowriter.projects.calibration_notes 作为项目共享基线;
--     3. 切完 DESKCORE_KEYS 后, 每位写手换上独立 personal user_id,
--        各自的 user_calibration_notes 和 items.example_label 自动从零独立积累
--        (旧团队 UUID 下的 user_calibration_notes 不需要删, 会自然退作归档、不再被个人读取)。
--
-- ⚠️ 本文件是人工执行的分步模板, **不要整份直接跑**, 也不在 migrations/ 自动链里。
--    请把 <TEAM_UUID> 替换成实际的团队 owner_id 后, 按步骤在 Supabase SQL Editor 中分段执行。
-- ══════════════════════════════════════════════════════════════════════

-- ── 第 1 步(只读): 导出全部项目的旧共享基线 vs 存量团队调校笔记, 人工逐项清理 ──
SELECT
    p.id                                        AS project_id,
    p.name                                      AS project_name,
    COALESCE(p.calibration_notes, '')           AS existing_project_baseline,
    COALESCE(u.notes, '')                       AS legacy_shared_user_notes,
    u.updated_at                                AS legacy_notes_updated_at
FROM autowriter.projects p
JOIN autowriter.user_calibration_notes u
  ON u.project_id = p.id
 AND u.user_id = p.owner_id
WHERE p.owner_id = '<TEAM_UUID>'::uuid
  AND btrim(COALESCE(u.notes, '')) <> ''
ORDER BY p.name, p.id;


-- ── 第 2 步(备份): 迁移前留一份带 RLS 保护的快照表 ────────────────────────────
-- BEGIN;
-- SET LOCAL lock_timeout = '3s';
-- CREATE TABLE IF NOT EXISTS autowriter.user_calibration_notes_backup_w76 AS
-- SELECT project_id, user_id, notes, updated_at, now() AS backed_up_at
--   FROM autowriter.user_calibration_notes
--  WHERE user_id = '<TEAM_UUID>'::uuid;
-- ALTER TABLE autowriter.user_calibration_notes_backup_w76 ENABLE ROW LEVEL SECURITY;
-- REVOKE ALL ON autowriter.user_calibration_notes_backup_w76 FROM PUBLIC, anon, authenticated;
-- GRANT SELECT, INSERT, UPDATE, DELETE ON autowriter.user_calibration_notes_backup_w76 TO service_role;
-- COMMIT;


-- ── 第 3 步(按项目写入清理后的共享基线): 逐个项目填入清理好的文本 ────────────
-- 建议先对第 1 步导出的内容逐项删除过时/冲突条目, 再按项目写入 projects.calibration_notes。
-- BEGIN;
-- SET LOCAL lock_timeout = '3s';
--
-- -- 示例: 更新单个项目的共享基线(同时留一条 calibration_note_audit 记录)
-- WITH prev AS (
--     SELECT id, COALESCE(calibration_notes, '') AS before_text
--       FROM autowriter.projects
--      WHERE id = '<PROJECT_UUID>'::uuid
--        AND owner_id = '<TEAM_UUID>'::uuid
-- ),
-- upd AS (
--     UPDATE autowriter.projects
--        SET calibration_notes = $cleaned$
-- 在这里粘贴清理后的项目共享基线文本
-- $cleaned$
--      WHERE id = '<PROJECT_UUID>'::uuid
--        AND owner_id = '<TEAM_UUID>'::uuid
--     RETURNING id, calibration_notes AS after_text
-- )
-- INSERT INTO autowriter.calibration_note_audit
--        (project_id, source, before_text, append_lines, after_text)
-- SELECT upd.id, 'w76_baseline_migration', prev.before_text, '[]'::jsonb, upd.after_text
--   FROM upd JOIN prev ON prev.id = upd.id;
--
-- COMMIT;


-- ── 第 4 步(只读核验): 确认各项目共享基线已落库 ──────────────────────────────
-- SELECT
--     p.id,
--     p.name,
--     char_length(COALESCE(p.calibration_notes, '')) AS baseline_chars,
--     char_length(COALESCE(u.notes, ''))             AS legacy_chars
-- FROM autowriter.projects p
-- LEFT JOIN autowriter.user_calibration_notes u
--   ON u.project_id = p.id
--  AND u.user_id = p.owner_id
-- WHERE p.owner_id = '<TEAM_UUID>'::uuid
-- ORDER BY p.name, p.id;
