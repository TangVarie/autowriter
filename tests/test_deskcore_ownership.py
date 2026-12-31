"""审计 COR-015 · deskcore 的项目归属校验。

修复之前 deskcore 对 ``project_id`` 【没有任何归属校验】: 十一个工具里三个
(``list_projects`` / ``borrow_lessons`` / ``check_drafts``)连"调用者是谁"都不问,
其余八个虽然拿到了 user_id 却只用它读个人层, 从不核对项目归谁。于是任一持有效
key 的调用方传入他人 project_id 就能读他人成稿标题、往他人项目写规则和指纹。

口径已定: **按 ``projects.owner_id`` 隔离**, 与 db.py 里那条 RLS policy
``owner_id = auth.uid()`` 同一判据 —— deskcore 持 service_role 绕过 RLS,
就得自己把同一条谓词执行一遍。

本文件盯三件事, 缺一不可:

  1. **判据本身对**   —— assert_project_access 的五种输入各自的结果;
  2. **每个入口都过了这道闸** —— 用 AST 遍历钉死, 不靠"我记得都加了";
  3. **拒绝不会被吞掉** —— _safe 不许把 PermissionError 变成"看起来成功"。

第 2 条是这里最有价值的一条: 归属校验最典型的失效方式不是判据写错, 而是
**新加了个工具忘了加校验**, 而那不会报错, 只会继续放行。
"""

from __future__ import annotations

import ast
import inspect
import logging
import pathlib

import pytest

from deskcore import core, store, tools
from tests.fakes import FakeClient

ME = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"
MINE = "aaaaaaaa-0000-0000-0000-000000000001"
THEIRS = "bbbbbbbb-0000-0000-0000-000000000002"

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _client(**extra) -> FakeClient:
    rows = {"projects": [
        {"id": MINE, "name": "我的项目", "brand": "A", "owner_id": ME,
         "calibration_notes": "", "tactics": "[]", "custom_roles": []},
        {"id": THEIRS, "name": "别人的项目", "brand": "B", "owner_id": OTHER,
         "calibration_notes": "", "tactics": "[]", "custom_roles": []},
    ]}
    rows.update(extra)
    return FakeClient(rows=rows)


# ══════════════════════════════════════════════════════════════════════
# 1 · 判据本身
# ══════════════════════════════════════════════════════════════════════

def test_owner_passes_and_gets_the_row_back():
    """通过时把项目整行交回去 —— 这不是顺手, 是为了**不多发一次查询**。

    build_writing_brief / draw_angles / my_style / borrow_lessons 本来就要读项目行。
    如果校验只回 True/False, 这四条最热的路径每次都要多一个来回。
    """
    sb = _client()
    row = core.assert_project_access(sb, MINE, user_id=ME)
    assert row["id"] == MINE and row["owner_id"] == ME
    # 只查了一次 projects, 没有额外往返
    assert [c["table"] for c in sb.calls] == ["projects"]


def test_other_owners_project_is_refused():
    with pytest.raises(PermissionError) as exc:
        core.assert_project_access(_client(), THEIRS, user_id=ME)
    assert THEIRS in str(exc.value)


def test_missing_caller_identity_is_refused_not_waved_through():
    """认不出人时【拒绝】, 与 ROB-003 同一口径。

    deskcore 持 service_role 绕过 RLS —— "认不出就放行"意味着一个配置疏忽
    (漏配 DESKCORE_DEFAULT_USER_ID)就等于对所有租户开放。
    """
    sb = _client()
    with pytest.raises(PermissionError):
        core.assert_project_access(sb, MINE, user_id=None)
    # 而且是在**查库之前**就拒了 —— 认不出人时连项目存不存在都不该泄露
    assert sb.calls == []


def test_unknown_project_is_not_found_not_forbidden():
    """"不存在"和"不是你的"必须是两种错。

    混成一种的后果很具体: 调用方分不清该改 id 还是该换项目, 于是拿同一个
    错 id 反复试。ProjectNotFound 是 ValueError 的子类, 老的
    ``except ValueError`` 调用方不会因此漏接。
    """
    with pytest.raises(core.ProjectNotFound):
        core.assert_project_access(_client(), "no-such-project", user_id=ME)
    assert issubclass(core.ProjectNotFound, ValueError)
    assert not issubclass(core.ProjectNotFound, PermissionError)


def test_blank_project_id_is_rejected_before_querying():
    sb = _client()
    for bad in ("", "   ", None):
        with pytest.raises(core.ProjectNotFound):
            core.assert_project_access(sb, bad, user_id=ME)
    assert sb.calls == []


# ══════════════════════════════════════════════════════════════════════
# 2 · 每个入口都过了这道闸
# ══════════════════════════════════════════════════════════════════════

# core 里【背书 MCP 工具】的项目级入口。label_example 不在这里: 它按 item 校验
# 归属(正负例是个人资产, 粒度比项目更细), 那道校验早就在, 见 test 的最后一节。
GATED_ENTRYPOINTS = [
    "build_writing_brief", "draw_angles", "check_drafts", "commit_drafts",
    "export_drafts",
    "record_rule", "record_edit", "save_my_style", "my_style", "borrow_lessons",
    "check_rules", "set_comment_mix", "set_delivery_tags", "fill_drafts_by_id",
]


def test_every_project_scoped_entrypoint_calls_the_gate():
    """AST 遍历: 上面每个函数体里都必须出现一次 ``assert_project_access(...)``。

    ⚠️ 这条断言的形态是有讲究的。它钉的是【被禁止的形态】——"一个项目级入口
    body 里找不到这个调用"—— 而不是"代码现在长这样"。所以:

      · 有人新加工具忘了加校验 → 只要把函数名列进 GATED_ENTRYPOINTS 就会红;
      · 有人重构了参数顺序、改了变量名、把校验挪到别的分支 → 不会误报。

    第三批的教训正相反: 当时写了 ``assert "_paged(" in body``, 钉的是当前形态,
    一次正当重构就假警报。(见 docs/audit-2026-08-23-full.md §0.4 末尾)
    """
    tree = ast.parse((REPO_ROOT / "deskcore" / "core.py").read_text(encoding="utf-8"))
    fns = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}

    missing = []
    for name in GATED_ENTRYPOINTS:
        node = fns.get(name)
        assert node is not None, f"core.py 里没有 {name} —— 改名了就同步改这份清单"
        called = any(
            isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name)
            and sub.func.id == "assert_project_access"
            for sub in ast.walk(node))
        if not called:
            missing.append(name)

    assert not missing, (
        f"这些项目级入口没有过归属校验: {missing} —— "
        "审计 COR-015 的整条修复就是靠「每个入口都以这一行开头」成立的")


# 收 project_id 却【故意】不过闸的函数, 每条都要有理由。
# 这份名单的方向跟上面那份相反: 上面是"列进来才检查", 这里是"不列进来就必须
# 检查"。前者漏登记 = 静默放行, 后者漏登记 = 当场红。
UNGATED_WITH_REASON = {
    "rule_tidy_block": "只包一层 rule_tidy(它自己过归属闸), 查不到就不带; 被 _brief_lane_edit_digest 和 tools.comments_for 调",
    "flywheel_arm": "纯函数: 对 (project_id, user_id, 北京日期) 取哈希定飞轮臂, 不读写库; 调用方 borrow_lessons / build_writing_brief / commit_drafts 都已过归属闸",
    "_borrow_arm": "借卡时定臂并记进进程内存 (不读写库), 只被 _borrow_for_brief 调, 其调用方 borrow_lessons / build_writing_brief 已过归属闸",
    "batch_arm": "入库时取借卡那次的臂 (进程内存, 不读写库), 只被 commit_drafts 和 _record_snapshots (W-38, check_drafts 过了闸之后; record_edit 那一路不取臂) 调",
    "_reported_arm_check": "W-31 复审: 模型传回的臂对不对得上进程内存里服务端发过的 (不读写库), 只被 batch_arm / _borrow_arm 调",
    "_arm_maybe_issued_before_restart": "W-31 复审: 纯函数, 按 flywheel_arm 的哈希看传回的臂是不是进程起来之前那一段的臂, "
                                        "不读写库; 只被 _reported_arm_check 调",
    "_daily_rotation_seed": "纯函数: 同 flywheel_arm, 对 (用途, project_id, user_id, 北京日期) 取哈希当正例 / 规律轮换的种子, 不读写库",
    "_patterns_usage_for": "纯函数: 用 _daily_rotation_seed 定规律轮换的起点、拼用法说明, 不读写库; 调用方 build_writing_brief / borrow_lessons 已过归属闸",
    "select_positive_examples": "纯函数: 候选是已过归属闸的 build_writing_brief 读好传进来的, project_id 只当轮换种子的输入(10-20)",
    "_pop_judge_ledger_errors": "外部评审 11-04 F04: 只从已经判完的判定块里摘私有键、记日志和埋点, 不读写库; "
                                "project_id 只当日志标签, 只被已过归属闸的 commit_drafts 调",
    "_comment_tool_call": "只被已过归属闸的 comment_repair_plan_for / judge_thread / score_comments 调用；项目和品类由服务端查询",
    "comments_for": "归属闸在 _resolve_post 里(两条路都过 assert_project_access: 按链接反查到的项目、或调用方给的 project_id), "
                    "过闸之前不读规则、不读评论",
    "score_comments": "同 comments_for: 先经 _resolve_post 过归属闸, 之后才发判定",
    "_score_context": "私有辅助函数, 只被 score_comments 调: 第一步就是 _resolve_post(归属闸在那里), 过了闸才读项目的 "
                      "comment_set 和这条帖子下已有的评论(2026-11-10)",
    "_comment_rules": "私有辅助函数, 只被已过闸(_resolve_post)的 comments_for 调用; 只读本项目规则",
    "_note_from_text": "私有辅助函数, 只在 _resolve_post 贴正文那条路 assert_project_access 之后调, 传的是闸回来的项目 id; "
                       "只查 tv_project_map 里这个项目对着的 TV 项目, 回来的行再核一遍项目号(2026-11-02)",
    "_cross_project_shadow": "只被已过闸的 commit_drafts 尾部调用；只读当前调用者名下项目的影子信号",
    "_cross_project_shadow_bounded": "私有超时包装，调用者 commit_drafts 已过归属闸，失败不改写入结果",
    "assert_project_access": "它【就是】那道闸",
    "_ingest_proc_lock": "按 project_id 取一把进程内锁, 不读不写项目数据; 调用它的 ingest_published 已过闸",
    "_acquire_ingest_lock": "轮询库里的补录锁(009), 只碰 ingest_locks 那一行; 调用它的 ingest_published 已过闸",
    "_history_probe":        "私有辅助函数, 由已过闸的调用方传入 project_id",
    "_prepare_replacements": "改稿替换的准备(摘旧指纹), 只被已过闸的 commit_drafts 调用; "
                             "版本归属由 store.items_for_versions 的 inner join 钉死",
    "_project_write_lock":   "项目级写锁(进程内 + 009 的库锁), 只碰 ingest_locks 那一行; "
                             "调用它的 ingest_published / commit_drafts 已过闸",
    "params_write_lock":     "同 _project_write_lock(2026-12-22): 只碰 ingest_locks 那一行; 调用它的 set_comment_mix / "
                             "set_delivery_tags 已过闸, 其余是运维命令和运营面板那一路(DESKCORE_OPS_TOKEN)",
    "_gate":                 "私有辅助函数(check_drafts 的判定主体), 只被已过闸的 "
                             "check_drafts / commit_drafts 调用 —— 抽出来正是为了让"
                             "入库也跑同一套闸(2026-09-17)",
    "_rpc_missing_telemetry": "只打一行遥测, 不读写业务数据",
    "_repeat_items":         "私有辅助函数, 只被已过闸的 draw_angles 调(repeat_of 的校验); 只读本项目台账 "
                             "(store.ledger_repeat_source / ledger_dims_for 按 project_id 过滤), 不写",
    "_draft_layers":         "贴型(2026-11-03): 私有辅助函数, 只被已过闸的 commit_drafts 调; 只读本项目台账 "
                             "(store.ledger_layers 按 project_id 过滤), 不写",
    "_version_layers":       "贴型(2026-11-03): 私有辅助函数, 只被已过闸的 check_rules 调, 传的是 versions_in_project "
                             "核过归属的 version_id; 只读本项目台账 / 指纹行(store.version_layers 按 project_id 过滤), 不写",
    "_version_covers":       "封面文案(2026-12-02): 私有辅助函数, 只被已过闸的 check_rules 调, 读的是 versions_in_project "
                             "核过归属的那几版所在的 batch(本项目才查得出来); project_id 只进日志, 只读不写",
    "_judge_tool_call":      "写手侧判稿(2026-10-09)的私有主体, 只被 judge_draft / repair_plan_for 调用, "
                             "那两个公开函数开头各自直接过 assert_project_access",
    # 入库判定(2026-09-24): 这几个都只在 commit_drafts 的尾巴上被调, 那时它开头的
    # assert_project_access 早已过了; 放在锁外是刻意的(见 commit_drafts 里那段注释)。
    "_judge_project_context": "私有辅助函数, 只被已过闸的 commit_drafts(经 _judge_committed)调用; "
                              "只读 tv_project_map 与 TV 项目品类",
    "_judge_committed":       "私有辅助函数, 只被已过闸的 commit_drafts 调用; 把刚入库的稿子发给 judge",
    "_judge_owned_only":      "私有辅助函数, 只被已过闸的 commit_drafts(经 _judge_committed)调用; "
                              "它本身是一道版本级的归属核对 —— 调用方自带的 version_id 经 "
                              "store.items_for_versions 按本项目查, 查不到的不发",
    "_record_commit_metrics": "私有辅助函数, 只被已过闸的 commit_drafts 调用; 写一行 batch_metrics",
    "_schedule_revision_recheck": "AU-F07(11-04): 只被已过闸的 commit_drafts 在尾巴上调; 只把这次改过重存的版本投进后台池子, "
                                  "不读写库",
    "_revision_rule_recheck": "AU-F07(11-04): 后台线程本体, 只由 _schedule_revision_recheck 起; 调的 check_rules 开头自己过 "
                              "assert_project_access(同一个调用者), 之后只更新这次存档刚插的那一行 batch_metrics 的 meta",
    "_schedule_rule_sweep":   "规则补查(11-11): 只被已过闸的 commit_drafts 在尾巴上调; 只把项目号和调用者投进后台池子, 不读写库",
    "_rule_sweep_job":        "规则补查(11-11): 池子里跑的那一层, 只由 _schedule_rule_sweep 投; 只调 _rule_sweep(它开头自己过 "
                              "assert_project_access), 跑完把项目从进程内的在跑名单里拿掉",
    "_delivery_and_rule_checks": "私有辅助函数, 只被已过闸的 commit_drafts 调用(10-20); 项目行是闸返回的那一行, "
                                 "规则走 shared_memories(本项目 + 调用者自己的 global)",
    "build_distillation_task": "私有辅助函数, 由已过闸的 record_edit / my_style 调用",
    # 运维命令: 跑它们的人手里握着 service_role key(等价于直连库), 加校验挡不住
    # 任何人, 只会挡住"帮同事补一下指纹", 还给人"运维路径也隔离了"的错觉。
    # 这条取舍写在 docs/deskcore.md §2.2.1 的表里。
    "reembed_fingerprints":   "运维命令, 见 docs/deskcore.md §2.2.1",
    "recompute_fingerprints": "运维命令, 见 docs/deskcore.md §2.2.1",
    "backfill_fingerprints":  "运维命令, 见 docs/deskcore.md §2.2.1",
    "backfill_gap":           "运维命令, 见 docs/deskcore.md §2.2.1",
    "delivery_format":        "运维命令(cli delivery-format, 10-20), 见 docs/deskcore.md §2.2.1; 写手那边没有对应的工具",
    "project_archive":        "运维命令(cli project-archive, 10-30), 见 docs/deskcore.md §2.2.1 / §3.13; 写手那边没有对应的工具",
    "_kick_rule_compile":     "后台补编的触发器(10-20, D-121), 只被已过闸的 build_writing_brief / record_rule / check_rules "
                              "调用; 只起一个线程, 不读写项目数据",
    "_rule_compile_worker":   "后台补编的线程本体, 只由 _kick_rule_compile 起; 调 compile_rules 的运维路径(按项目 owner 取池子, "
                              "同 CLI compile-rules), 触发它的三个入口都已过闸",
    "_uncompiled_reason":     "check_rules 过了闸之后才调(10-20 复审), 只读这个项目的 tv_project_map 行数和进程内的补编状态, "
                              "拼一句「为什么还没有编译结果」",
    "archive_pending":        "附加提醒(W-29, 10-23), 只被 tools 层在已过闸的 draw_angles / 带 angle_key 的 check_drafts 成功之后调"
                              "(10-30 复审起不再挂 record_rule); 只读 angle_ledger 里 drawn_by = 调用者这个身份的行(别的身份的牌"
                              "不算; 团队共用一个身份时就是整个团队的), 只回张数和最早的发牌时间; "
                              "W-31 起再带这个身份存档时 key 对不上的那一笔(进程内存, 按 (项目, 调用者) 取)",
    "_angle_key_problems":    "W-31(10-27), 只被已过闸的 commit_drafts 调: 把它这次没销成的那几个 key 拿去本项目台账查状态; "
                              "本项目没有、形状对的再查 drawn_by = 调用者自己在别的项目抽过没有(别人的牌不看)",
    "_note_angle_key_misses": "W-31(10-27), 只被已过闸的 commit_drafts 调: 把 key 对不上的篇数记进进程内存, 不读写库",
    "_recent_angle_key_misses": "W-31(10-27), 只被 archive_pending 调(见上): 读进程内存里调用者自己的那一笔, 不读写库",
    "_record_snapshots":      "W-38(10-29), 只被 check_drafts(过了归属闸之后: 判定算完, 或查重本身抛了、记成 gate_error 再上抛, "
                              "11-26)和 record_edit(过了归属闸之后, 写手手改版记成 writer_edit, 11-26)调: 把稿子记进 "
                              "draft_snapshots(本项目、调用者自己), 失败只记 WARN",
    "early_checks":           "aw-30(12-22), 只被 tools.check_drafts 在 core.check_drafts 过了归属闸、判完之后调: 只读本项目的规则和模板, "
                              "把存档那一步的代码检查提前报出来, 不写库",
    "_checked_angle_keys":    "W-38(10-29), 只被已过闸的 build_writing_brief 和 commit_drafts(存档后的 angle_debt, 10-30 复审)调: "
                              "读调用者自己在本项目查重时带过的 angle_key(draft_snapshots), 不写库",
    "_supersede_snapshots":   "W-38 复审(10-29), 只被已过闸的 commit_drafts 调: 把它刚存成版本的那几篇, 本项目里同样文字的底稿"
                              "记成已转正, 失败只记 WARN",
    "_snapshot_version_id":   "W-38(10-29), 纯函数: (项目, text_fp) → 转正版本的 uuid5, 不读写库",
    "_snapshot_fp_payload":   "W-38(10-29), 纯函数: 拼转正版本的指纹行(只调 embedding), 不读写库",
    "_promote_snapshot_groups": "W-38(10-29), 系统任务, 只被 tv_sync 调: tv_sync 开头 _tv_owner 已对每个映射的写作台项目过了"
                                "归属闸(以项目 owner 的身份, 同补录), 这里只写那几个项目里的底稿转成的版本",
    # 改稿(2026-10-30 发布收尾): check_drafts 认 replaces_version_id、改稿重存时拼回原来那一整批
    "_lookup_replacements":   "核 replaces_version_id(只读), 只被已过闸的 check_drafts 和 _prepare_replacements(commit_drafts)调; "
                              "版本归属由 store.items_for_versions 的 inner join 钉死, 别的项目的版本查不出来",
    "_own_fingerprints":      "只被已过闸的 check_drafts 调: 读 _lookup_replacements 核过、属于本项目的旧 item 的指纹行, 不写库",
    "_without_own_versions":  "私有辅助函数, 只被 _history_probe(由已过闸的 check_drafts 经 _gate 调)用; 只读本项目的指纹",
    "_recheck_in_db":         "私有辅助函数, 只被 _without_own_versions(见上一条)用; 只读本项目的指纹(migrations/031, 12-22)",
    "_pulled_replacements":   "只被 _gate_revisions(由已过闸的 check_drafts 调)用: 核调用方自带的 version_id(_caller_version_problems, "
                              "按本项目钉死归属的只读查询), 不写库 (2026-11-30)",
    "_gate_revisions":        "私有辅助函数, 只被已过闸的 check_drafts 调: 读本项目被替换旧 item 的指纹行、跑 _gate, 只读 (2026-11-30)",
    "_record_revised_parts":  "只被已过闸的 commit_drafts 在锁里调: 把改稿挂上的旧 item(核过属于本项目)所在 batch 的 params 并一份"
                              "话题 / 评论 / 方向, 失败只记 WARN",
    "_whole_batch_delivery":  "只被 _delivery_and_rule_checks(已过闸的 commit_drafts 调)用: 读改稿挂的旧 batch, "
                              "store.batch_drafts 按 project_id 过滤, 别的项目的 batch 查不出来",
    # 排好版的页面(2026-11-12, docs/deskcore.md §3.29)
    "_attach_view":           "只被 _delivery_and_rule_checks(已过闸的 commit_drafts 调)用: 给这次存档建的 / 改稿挂的 batch 签一个"
                              "页面链接挂进回包, 不读写库; project_id 只当日志标签",
    "_view_session_batches":  "只被 _delivery_and_rule_checks(已过闸的 commit_drafts 调)用: 读本项目近 36 小时里写作台自己存的 batch 的"
                              " id 和时间(store.desk_batches_since 按 project_id 过滤, 别的项目的查不出来), 认同一次交付的前几组; 不写库",
    # 「本项目的规定」只读页(2026-12-02, docs/deskcore.md §3.46)
    "rules_page_data":        "GET /v/{令牌} 读库的那一步, 没有调用者身份可核: 调它之前路由已经验过项目级的令牌(HMAC 签名、会过期, "
                              "只认得这一个项目), 那种令牌只由过了归属闸的 my_rules 发(rules_page_link 收的是闸回来的项目行); "
                              "只读这一个项目的项目行和规则台账(本项目的项目规则 + 项目 owner 名下的 global 规则), 不写库",
    # 一批笔记的写法检查(2026-11-10, docs/deskcore.md §3.21)
    "_draft_checks":          "只被 _delivery_and_rule_checks(已过闸的 commit_drafts 调)用: 查这次存进去的几篇, 项目行是闸返回的"
                              "那一行; 只在查出重复说法时经 _rule_texts 读规则原文, 不写",
    "_rule_texts":            "只被 _draft_checks 调: 规则走 shared_memories(本项目 + 调用者自己的 global, 同简报), 只读",
    # 外部审计 11-02(2026-11-02)
    "_caller_version_problems": "F05: 只被已过闸的 commit_drafts 调, 只读; 本身就是一道版本级的归属核对 —— 调用方自带的 "
                                "version_id 经 store.items_for_versions(inner join 钉死项目)核, 别的项目的查不出来、按拒处理",
    "_note_patterns_shown":   "F13: 借卡交出去之后把给了几条规律记进进程内存(不读写库), 只被已过闸的 borrow_lessons / "
                              "build_writing_brief(经 _borrow_for_brief_bounded)调",
    # 存档那一行指标里另外三小块(2026-11-11, docs/deskcore.md §3.8): 都只读写进程内存里的几个数, 不碰库
    "_note_lesson_exposure":  "同 _note_lessons_shown(11-15): 借卡交出去之后把带出去的卡的 id、规律的标识记进进程内存(不读写库), "
                              "只被 _borrow_for_brief_bounded 调, 其调用方 borrow_lessons / build_writing_brief 已过归属闸",
    "lesson_exposure":        "读进程内存里这个 (项目, 身份) 近 12 小时拿到过的卡和规律的 id(不读写库); 只被已过闸的 commit_drafts "
                              "和 _record_snapshots(check_drafts 过了闸之后; record_edit 那一路不取)调",
    "_schedule_shadow_human": "人感题影子判定(11-15): 只被已过闸的 commit_drafts 在尾巴上调; 只把刚存进去的那几版投进后台池子, 不读写库",
    "_shadow_human_job":      "人感题影子判定(11-15): 池子里跑的那一层, 只由 _schedule_shadow_human 投; 只调 _shadow_human(它开头自己过 "
                              "assert_project_access)",
    "_note_lessons_shown":    "同 _note_patterns_shown: 借卡交出去之后把带出去几张卡、什么结局记进进程内存(不读写库), "
                              "只被已过闸的 borrow_lessons / build_writing_brief(经 _borrow_for_brief_bounded)调",
    "_lessons_meta":          "只被 _commit_side_meta(已过闸的 commit_drafts 经 _record_commit_metrics 调)用: 读进程内存里"
                              "这个 (项目, 身份) 的借卡记录, 只回几个数, 不读写库",
    "_note_compile_outcome":  "只被 compile_rules 收场时调(它自己过闸, 或是运维 / 后台路径): 把这次编译的结局、没编出来的条数"
                              "和错误种类记进进程内存, 不读写库, 不留规则原文",
    "_rule_compile_meta":     "只被 _commit_side_meta 调: 读进程内存里这个项目最近一次编译的收场, 只回数和固定的词, 不读写库",
    "_commit_side_meta":      "只被 _record_commit_metrics(已过闸的 commit_drafts 调)用: 把上面两块和 tools 层传进来的 skill "
                              "版本计数拼进这一行指标, 自己不读写库",
    # W-62 的 unmapped 组(D-188 补, 12-01): 这个项目接没接 TV
    "_project_tv_ids":        "只被已过闸的调用方用(_borrow_for_brief_bounded: open_project / borrow_lessons 先过了 "
                              "assert_project_access; check_rules 过了闸才问): 读 tv_project_map 里这个项目对着的 TV 项目号, "
                              "只给服务端定这一次记哪一组, 不进回包",
    "_project_mapped":        "同 _project_tv_ids(它的布尔版), 调用方同上",
    # 项目背景卡(2026-12-01, docs/deskcore.md §3.47)
    "_ctx_state":             "只被已过闸的 build_writing_brief 经 _ctx_brief_block 调: 读这个项目的卡(store.current_context "
                              "按 project_id 过滤), 只读, 记进进程备忘",
    "_ctx_meta":              "只被 _commit_side_meta 调: 读进程内存里这个项目最近那次简报带的卡的 {v, level}, 不读写库",
    "_ctx_mapping_from_memo": "只被 _borrow_for_brief_bounded 调(open_project / borrow_lessons 先过了 assert_project_access): "
                              "读进程内存里 W-62 那份接没接 TV 的备忘, 不读写库, 只定发给馆员的那一行给不给",
    # 标题向量同授权短时缓存(2026-12-14, Card I): 只读写进程内存 + 调 dedup.embed_texts, 不碰数据库
    "_embed_titles_scoped":   "只被已过 assert_project_access 的 check_drafts 和 commit_drafts 调: 不读写库, "
                              "project_id 与 (team_id, user_id, 模型名, 维度) 共同构成进程内短时缓存隔离键; 缺 project_id 或 user_id 时不读写缓存",
    # D-232 W1/W2/W5 新增的内部辅助函数(都只被已经过闸的入口调)
    "_brief_lane_rules_ctx":  "只被 _read_brief_lanes(已过 assert_project_access 的 build_writing_brief 调)用: 同原 build_writing_brief "
                              "串行的第一步(shared_memories + 个人调校笔记 + 背景卡), 只读本项目",
    "_brief_lane_examples":   "只被 _read_brief_lanes(已过闸的 build_writing_brief 调)用: 读本项目的正反例池, 只读",
    "_brief_lane_history":    "只被 _read_brief_lanes(已过闸的 build_writing_brief 调)用: 角度债 / 最近标题 / 最近结构, 只读本项目",
    "_brief_lane_edit_digest": "只被 _read_brief_lanes(已过闸的 build_writing_brief 调)用: 调 edit_digest(它自己按归属读本项目), 只读",
    # 按人学改稿(2026-12-28, docs/deskcore.md §3.68)
    "open_edit_block":        "只在 style_learning 和 edit_digest 之间挑一个调, 两个开头都自己过 assert_project_access; 自己不碰库",
    "_style_meta": "内部函数, 调用方(style_learning / build_distillation_task / save_my_style / 规定页)都先过了归属校验; 只读调用者自己那一行来历",
    "_own_edits_pending":     "只被已过闸的 style_learning / build_distillation_task(经 record_edit / my_style)/ save_my_style 调: 读这个"
                              "项目里这位写手自己名下的改稿差异(store.own_edit_diffs 按 project_id 和 user_id 两样过滤), 只读",
    "_record_edit_task":      "只被 record_edit(开头过了 assert_project_access)调: 存完之后拼回包",
    "_read_brief_lanes":      "只被已过 assert_project_access 的 build_writing_brief 调: 4 路只读查库并行, 项目行是闸返回的那一行",
    "_judge_project_context_read": "只被 _judge_project_context 调(其调用方 _judge_committed / check_rules 都先过了 assert_project_access): "
                              "读 tv_project_map + TV 品类, 只读; 10 分钟进程缓存包在 _judge_project_context",
    "_has_compiled_rules_for": "只被已过 assert_project_access 的 commit_drafts 调: 用 rule_compiles inner join memories 按项目 "
                              "exists 一行, 只读、只回布尔",
    "_refuse_premium_clash": "只被 record_rule 调, 在它的 assert_project_access 之后: 按记规则的人自己的 user_id 读原文一样的那一条, "
                             "只读, 方向撞了就报错",
}


def test_no_new_project_scoped_function_slips_past_the_gate():
    """**默认必须过闸**——收 `project_id` 却没调闸的函数, 要么加校验, 要么
    写进 UNGATED_WITH_REASON 并说明理由。

    为什么加这条: 上面那条断言钉的是一份**硬编码名单**, 它的失效方式写在它
    自己的 docstring 里——"有人新加工具忘了加校验 → 只要把函数名列进
    GATED_ENTRYPOINTS 就会红"。也就是说**忘了登记就不会红**, 而"忘了登记"
    恰恰是最可能发生的那件事。

    2026-08-27 加 `create_project` 时撞上了这个缺口: 它是名单建立之后的第一个
    新工具, 全量测试一路绿, 而绿灯并不代表它被检查过——只代表没人把它列进去。
    (它确实不该过这道闸: 它不打开已有项目。但那结论是人肉推出来的, 不是测出
    来的, 这正是问题所在。)

    把默认值反过来之后, 下一个新工具漏了校验会**当场红**, 而不是等到某次审计。
    """
    tree = ast.parse((REPO_ROOT / "deskcore" / "core.py").read_text(encoding="utf-8"))
    offenders = []
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        params = [a.arg for a in node.args.args + node.args.kwonlyargs]
        if "project_id" not in params:
            continue
        if node.name in UNGATED_WITH_REASON:
            continue
        gated = any(
            isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name)
            and sub.func.id == "assert_project_access"
            for sub in ast.walk(node))
        if not gated:
            offenders.append(node.name)

    assert not offenders, (
        f"这些函数收 project_id 却没过归属校验: {offenders}。"
        "要么加 assert_project_access, 要么写进 UNGATED_WITH_REASON 并说明理由 —— "
        "不许默默留着。")


def test_the_exemption_list_has_not_gone_stale():
    """豁免名单里的函数必须还存在, 且确实收 project_id。

    改名/删函数之后名单会悄悄失效: 一个不存在的名字永远匹配不上, 于是它豁免的
    那个位置重新变成裸奔而没人知道。
    """
    tree = ast.parse((REPO_ROOT / "deskcore" / "core.py").read_text(encoding="utf-8"))
    fns = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    stale = []
    for name in UNGATED_WITH_REASON:
        node = fns.get(name)
        if node is None:
            stale.append(f"{name}(函数没了)")
            continue
        params = [a.arg for a in node.args.args + node.args.kwonlyargs]
        if "project_id" not in params:
            stale.append(f"{name}(已经不收 project_id 了)")
    assert not stale, f"豁免名单过期: {stale} —— 清理掉, 别让它挡住真正的检查"


def test_create_project_takes_no_owner_from_the_caller():
    """`create_project` 不过上面那道闸(它不打开已有项目), 它的等价保证是
    **归属不接受参数**。这条断言就是它在归属这一层的全部保护。

    签名里加一个 owner 参数 = 允许往别人名下建项目。同一天刚踩过同类的坑:
    一把标着某人名字的 key 实际指向同事账号。
    """
    import inspect
    from deskcore import tools as _tools
    for fn in (core.create_project, _tools.create_project):
        bad = {p for p in inspect.signature(fn).parameters if "owner" in p.lower()}
        assert not bad, f"{fn.__name__} 的签名里有归属参数: {bad}"


@pytest.mark.parametrize("call", [
    lambda sb, pid: core.build_writing_brief(sb, pid, user_id=ME, brief={}),
    lambda sb, pid: core.draw_angles(sb, pid, 3, user_id=ME),
    lambda sb, pid: core.check_drafts(sb, pid, [], user_id=ME),
    lambda sb, pid: core.commit_drafts(sb, pid, [], user_id=ME),
    lambda sb, pid: core.export_drafts(sb, pid, batch_id="b-1", user_id=ME),
    lambda sb, pid: core.record_rule(sb, pid, "别用数字开头", user_id=ME),
    lambda sb, pid: core.record_edit(sb, pid, user_id=ME, my_title="改过的标题"),
    lambda sb, pid: core.save_my_style(sb, pid, "笔记", user_id=ME),
    lambda sb, pid: core.my_style(sb, pid, user_id=ME),
    lambda sb, pid: core.borrow_lessons(sb, pid, user_id=ME),
    lambda sb, pid: core.check_rules(sb, pid, ["cccccccc-0000-0000-0000-00000000000c"], user_id=ME),
    lambda sb, pid: core.set_comment_mix(sb, pid, user_id=ME, mix={"brand_max": 0.6}, by="示例写手",
                                         at="2026-11-11T00:00:00+00:00"),
    lambda sb, pid: core.set_delivery_tags(sb, pid, user_id=ME, content=9, fixed=[], by="示例写手",
                                           at="2026-11-28T00:00:00+00:00"),
    lambda sb, pid: core.fill_drafts_by_id(sb, pid, [{"draft_id": "cccccccc-0000-0000-0000-00000000000c"}], user_id=ME),
], ids=GATED_ENTRYPOINTS)
def test_entrypoint_refuses_someone_elses_project(call):
    """上一条验"调了校验", 这一条验"调了之后真的拦得住"。

    两条都要: AST 只知道那个函数名出现过, 不知道返回值有没有被无视。
    """
    with pytest.raises(PermissionError):
        call(_client(), THEIRS)


@pytest.mark.parametrize("call", [
    lambda sb, pid: core.draw_angles(sb, pid, 0, user_id=ME),
    lambda sb, pid: core.check_drafts(sb, pid, [], user_id=ME),
    lambda sb, pid: core.commit_drafts(sb, pid, [], user_id=ME),
], ids=["draw_angles(n=0)", "check_drafts([])", "commit_drafts([])"])
def test_gate_runs_before_the_degenerate_early_return(call):
    """空入参的早返回【不能】绕过校验。

    这三个函数都有"没东西可做就直接回"的分支。校验若排在它后面, 拿别人的
    project_id 调一次空 drafts 就能安静地拿到 200 —— 虽然这一次没读到东西,
    但它把"这个 project_id 有效"这件事确认了, 而且下次带上真 drafts 就读到了。
    """
    with pytest.raises(PermissionError):
        call(_client(), THEIRS)


def test_list_projects_only_returns_my_own():
    """清单按 owner 过滤 —— 它原来返回**全库**项目台账。

    危害不只是"看到了别人的项目名": 那份清单里带着 project_id, 而 project_id
    正是喂给其它十个工具的钥匙。
    """
    sb = _client()
    got = core.list_projects(sb, user_id=ME)
    assert [p["project_id"] for p in got] == [MINE]

    # 过滤要发生在**库里**(.eq), 不是拉回来再筛 —— 否则翻页会把别人的项目
    # 算进那 1000 行的配额, 我自己的项目反而被 db-max-rows 挤掉。
    first = sb.calls[0]
    assert ("eq", "owner_id", ME) in first["filters"], first


def test_list_projects_without_identity_is_refused():
    with pytest.raises(PermissionError):
        core.list_projects(_client(), user_id=None)


def test_list_projects_still_costs_a_fixed_number_of_queries():
    """加了 owner 过滤不能把 SUP-004 的成果吃回去。

    第三批把这里从"每项目 2 次"改成了【3 次固定查询】。owner 过滤只是第一次
    查询多一个 .eq, 与项目个数无关 —— 这条断言防的是有人"顺手"改成逐项目校验。
    """
    # ⚠️ 必须把 migrations/004 的 RPC 装上。不装的话 store.fingerprint_counts
    # 返回 None, list_projects 走【设计好的】逐项目 count 退路 —— 那是"迁移没跑"
    # 的正确行为, 不是回归。第一版就漏了这个, 于是断言在测别的东西。
    sb = FakeClient(
        rows={"projects": [
            {"id": f"p{i}", "name": f"n{i}", "brand": "", "owner_id": ME}
            for i in range(25)
        ]},
        rpc_impl={"deskcore_fingerprint_counts":
                  lambda args: [{"project_id": pid, "n": 0}
                                for pid in args["_project_ids"]]},
    )
    core.list_projects(sb, user_id=ME)
    # 翻页会多发一次拿空页的请求(空页收工, 见 store._paged), 所以是"常数"而
    # 不是某个精确值; 关键是它【不随项目数增长】。25 个项目远超任何 per-project
    # 方案的预算。
    assert len(sb.calls) + len(sb.rpc_calls) <= 6, (
        f"{len(sb.calls)} 次 table 查询 + {len(sb.rpc_calls)} 次 RPC —— "
        "看起来退回逐项目查询了")


def test_store_list_all_projects_requires_owner_keyword():
    """``owner_id`` 是**关键字必填**, 少传直接 TypeError。

    这是防"顺手去掉过滤"的机械保险: 想让它回到不过滤的老行为, 得先改签名。
    """
    with pytest.raises(TypeError):
        store.list_all_projects(_client())        # type: ignore[call-arg]


# ══════════════════════════════════════════════════════════════════════
# 3 · 拒绝不会被吞掉
# ══════════════════════════════════════════════════════════════════════

def test_all_tools_now_require_caller_identity():
    """TOOLS 里不该再有 needs_user=False。

    原来的三个 False 不是省事, 是"这三个工具连调用者是谁都不问"的直接写照 ——
    也正是越权读的入口。
    """
    anonymous = [n for n, (_fn, needs) in tools.TOOLS.items() if not needs]
    assert anonymous == [], (
        f"这些工具仍然不要求身份: {anonymous} —— "
        "新工具默认要 True; 要写 False 得先说清它凭什么不需要知道是谁在调")


def test_safe_wrapper_does_not_swallow_permission_errors():
    """``_safe`` 兜的是瞬时故障, 不该把"这个项目不是你的"包成看起来成功的结果。

    包了的后果有两层: 调用方模型看到 error 字段仍会继续拿同一个错 project_id
    去试下一个工具; REST 层的 403 也只对一部分工具成立了。
    """
    def _denied():
        raise PermissionError("nope")

    with pytest.raises(PermissionError):
        tools._safe(_denied)

    # 而普通异常照旧要被兜住(这是 _safe 存在的理由, 别一起改坏了)
    def _boom():
        raise RuntimeError("库抖了一下")

    out = tools._safe(_boom)
    assert isinstance(out, dict) and "error" in out and "hint" in out


# 个人层 / 规则台账这几个工具自己先看有没有调用者身份(不全是项目级, 走不到 assert_project_access)。
IDENTITY_FIRST_TOOLS = [
    ("record_edit", {"project_id": MINE, "ai_title": "原标题", "ai_body": "原正文", "my_title": "改后", "my_body": "改后正文"}),
    ("label_example", {"item_id": "item-mine", "label": "positive"}),
    ("my_style", {"project_id": MINE}),
    ("save_my_style", {"project_id": MINE, "notes": "笔记"}),
    ("my_rules", {"project_id": MINE}),
    ("reembed_my_rules", {}),
    ("set_rule_state", {"memory_id": "m-1", "action": "mute"}),
    ("set_comment_mix", {"project_id": MINE, "mix": {"brand_max": 0.6}}),
    ("set_delivery_tags", {"project_id": MINE, "content": 9, "fixed": []}),
]


@pytest.mark.parametrize("name, kwargs", IDENTITY_FIRST_TOOLS, ids=[n for n, _ in IDENTITY_FIRST_TOOLS])
def test_an_unknown_caller_is_refused_by_raising_like_every_other_tool(name, kwargs, monkeypatch, caplog):
    """认不出调用者: 抛 PermissionError, 和项目归属拒绝同一个口径(REST 403 / MCP 工具错误)。

    2026-10-30 发布收尾: 这几个原来回 ``{"error", "hint"}`` —— 在模型那边像一次成功的调用(my_style / my_rules
    还走 _safe 的降级形状), hint 里那句配置变量名会被原样念给写手。配置怎么补只进日志。"""
    sb = _client()
    monkeypatch.setattr(core, "sb", lambda: sb)
    fn, needs_user = tools.TOOLS[name]
    assert needs_user is True
    with caplog.at_level(logging.WARNING, logger="deskcore.tools"):
        with pytest.raises(PermissionError) as exc:
            fn(**kwargs, _user_id=None)
    msg = str(exc.value)
    assert "无法识别调用者身份" in msg
    assert "DESKCORE" not in msg and "运维" not in msg, f"念给写手的话里有配置项: {msg}"
    assert "DESKCORE_KEYS" in caplog.text, "怎么补进了日志(不是删掉)"
    assert sb.calls == [], "认不出人就在查库之前拒了"


def test_no_tool_answers_an_unknown_caller_with_an_error_dict():
    """形态: tools.py 里不再有「认不出身份 → 回带 error 的 dict」这条路。"""
    src = inspect.getsource(tools)
    assert "无法识别调用者身份" not in "".join(
        line for line in src.splitlines() if '"error"' in line), "认不出调用者要抛 PermissionError, 不回 error 字段"


def test_rest_layer_maps_denial_to_403_not_500():
    """``deskcore/app.py`` 必须把 PermissionError 映射成 403。

    ⚠️ 用 AST 读源码而不是 import —— app.py 需要 fastapi/mcp, 而 CI 跑 pytest
    那一步【只装 requirements.lock】。第三批就在这个边界上栽过一次
    (ModuleNotFoundError: fastapi), 所以这里不 import。

    为什么 500 不行: 500 对调用方的意思是"服务端坏了, 待会儿重试", 于是模型会
    拿同一个错 project_id 一直试; 而且正常的权限拒绝会去污染错误监控。
    """
    tree = ast.parse((REPO_ROOT / "deskcore" / "app.py").read_text(encoding="utf-8"))

    handlers = [h for node in ast.walk(tree) if isinstance(node, ast.Try)
                for h in node.handlers
                if isinstance(h.type, ast.Name) and h.type.id == "PermissionError"]
    assert handlers, "app.py 没有任何 except PermissionError —— 拒绝会掉进 500 兜底"

    codes = {kw.value.value
             for h in handlers for sub in ast.walk(h)
             if isinstance(sub, ast.Call)
             for kw in sub.keywords
             if kw.arg == "status_code" and isinstance(kw.value, ast.Constant)}
    assert 403 in codes, f"PermissionError 分支里没有 403, 只有 {codes or '没有状态码'}"


# ══════════════════════════════════════════════════════════════════════
# 4 · label_example 的粒度不变
# ══════════════════════════════════════════════════════════════════════

def test_label_example_still_checks_the_item_not_the_project():
    """正负例按 **item.user_id** 校验, 比项目粒度更细 —— 这道校验本来就在。

    别在统一归属口径的时候把它降级成项目级: 同一个项目里, A 的正负例是 A 的
    个人风格资产, B 改不得。
    """
    sb = FakeClient(rows={"items": [
        {"id": "item-mine", "user_id": ME},
        {"id": "item-theirs", "user_id": OTHER},
    ]})
    with pytest.raises(PermissionError):
        core.label_example(sb, "item-theirs", "positive", user_id=ME)

    with pytest.raises(ValueError):        # 不存在的 item
        core.label_example(sb, "item-nope", "positive", user_id=ME)
