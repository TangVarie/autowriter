-- ══════════════════════════════════════════════════════════════════════
-- 033 · 首页工作流图: 五处数法, 不再把好的说成坏的(2026-12-30, TV D-304)
--
-- 为什么
-- ──────
-- 12-30 首页报了 6 个问题, 逐个核下来有几个不是问题, 是 032 的数法把正常情况数成了坏:
--   · embed: 最近 5 篇存稿里有 1 篇没有标题(补录进来的老帖), 标题向量当然没有, 报「有 1 篇的标题没比上」;
--   · links.last_diff: 12-26 新对上的那篇是写手自己改的那版, 按规矩不做改稿对比, 报「改稿对比停了, 比写回晚了 2 天」;
--   · knowledge.last_done: 12-29 那一单花到上限停下, 写成了 20 条草稿, 只因为带着 error_class = budget, 报「一单都没跑成过」;
--   · knowledge.oldest_wait: 还没报过, 但下次一定会: 后台一次做一单, 排队的做法一单要一两个小时(TV D-303), 前一单还在做时
--     后面那单等过 30 分钟, 就要报「没人接」;
--   · intake.boost_unread: 6 格全是「建议投流」, owner 12-25 定了它不算投过流(TV D-292), 却一直数在「投流认不出」里。
--
-- 这次做什么
-- ──────────
-- 只重建 autowriter.flow_signals(text)(CREATE OR REPLACE): 上面五个数换个数法, 键一个没多、一个没少, 别的段一个字没动。
-- 每一处怎么数写在函数里那一段的开头。写作台(GET /ops/flow)和面板都不用改, 不用重新部署。
-- 投流怎么认(truth_vault.tv_classify_paid_element)、发给写作台的卡、借卡那段都没碰(W-62 冻结到 2027-02-08)。
--
-- 权限与先后
-- ──────────
-- · 同 032: SECURITY INVOKER, search_path 是空的, 只授 service_role; 只读, 不建表、不建索引、不锁表、不碰数据。
-- · 要先有 032。用 postgres 整份跑(SQL Editor 或 MCP apply_migration)。没跑之前照旧按 032 数, 只是那几格会误报。
-- · 跑完最多半小时面板上换成新数(写作台那部分 170 秒、TV 那部分 900 秒换一次)。
-- · 幂等: CREATE OR REPLACE + REVOKE / GRANT。
--   ⚠️ 同样一块也进了 000_baseline.sql(逐字节相同, tests/test_baseline_parity.py 守着)。以后再改这个函数, 照这样另开一份。
--
-- 跑完核(只读; 应当一行都没有):
--   select k, v from jsonb_each(autowriter.flow_signals('desk') || autowriter.flow_signals('tv')) e(k, v) where v ? 'err';
--
-- 回滚: 把 032_flow_signals.sql 再整份跑一遍(那五个数退回原来的数法, 别的不受影响)。
-- ══════════════════════════════════════════════════════════════════════

BEGIN;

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

COMMIT;
