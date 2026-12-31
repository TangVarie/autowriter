"""deskcore/core.py — 写作台内核的纯逻辑层。

不 import FastAPI / MCP SDK —— cli.py 能直接调、能 selftest, 与 app.py 共用同一
份逻辑(librarian 那边 core/CLI/HTTP 三个 adapter 是同一个形状)。

【复用】本仓已有的东西, 不重写:
    memory.build_layered_system_prompt   五层 + hard/soft 分级
    db.get_service_client / get_project / set_item_example_label / upsert_memory
    dedup.embed_texts / cosine_similarity / embeddings_available
    librarian_client.build_brief / fetch_flywheel_lessons
    judge_client.judge_draft             (入库判定: HTTP 调 judge 拿事实, 与借卡同一种
                                          关系 —— deskcore 自己仍然零 LLM 调用)
    logger_utils.mask_secrets            (判定那块的 detail / error 回给调用方、落库前脱敏)
    db._parse_pgvector                   (R-034: PostgREST 把 pgvector 序列化成
                                          字符串, 不归一的话 cosine 静默返回 0.0)

【新增】的只有四样(其余全是薄封装):
    1. 发牌 draw_angles + 跨批次台账
    2. 查重硬闸 check_drafts + 持久全量指纹库
    3. 正例按【相关性】选取, 取代 recency top-5(断掉趋同回路)
    4. 个人调校笔记分层(项目共享基线 + 个人叠加)。蒸馏本身【交给调用方模型做】,
       服务端只出材料和口径 —— 见 build_distillation_task / save_my_style。
"""

from __future__ import annotations

import base64
import hashlib
import json
import concurrent.futures as cf
import contextlib
import contextvars
import copy
import dataclasses
import logging
import os
import random
import re
import threading
import time
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
from typing import NamedTuple, Optional

import config
import db
import dedup
import judge_client
import librarian_client
import memory
from logger_utils import mask_secrets

from . import calllog, clientmark, commentstyle, covernote, delivery, ownernotice, postgate, poststyle, ruleaudit, rulecheck, rulecompile
from . import drawpolicy as dp
from . import fingerprint as fp
from . import cardprefs, context, identity, knowledge, mywriting, opsgoals, priors, project_now, readernums, sharing, store, structure, styleprefs
from . import tidy, tvlink, viewpage, vocab

logger = logging.getLogger("deskcore.core")

MAX_POSITIVE = 5
MAX_NEGATIVE = 3

# 简报里回显"抽了没写"的回看天数(D-071)。7 天 = 一个工作周,
# 与 TV 夜跑那盏灯 check_angle_ledger_leak.py 的默认窗口同口径。
ANGLE_DEBT_DAYS = 7
# 只数这个时刻之后抽的牌(2026-10-30 发布收尾)。W-38(查重时就记下稿子, tv-sync 拿飞书的帖对它)是 2026-10-29 08:26 UTC
# 上线的; 在那之前只有 score_drafts 会记稿子, 写手没有存档这一步(D-120), 于是那之前抽的牌大多已经写完、发出去了,
# 只是对不回来、销不了账。拿它们当「抽了没写」报, 每场开头都是一串其实写过的坐标。简报的 angle_debt、存档后的
# angle_debt、archive_pending 都按这个下限数; 一周之后它自然落到 7 天窗口外面, 不用再改。
ANGLE_DEBT_SINCE = "2026-10-29T08:26:00+00:00"
# 刚抽的牌不算欠账(2026-10-30 发布收尾复审)。一个团队共用一个身份(同一个 user_id), 分不出牌是谁抽的: 队友几分钟前刚抽、
# 正在写的牌, 原来会出现在另一个写手新开那场的简报里, 模型照「优先按这些坐标写」再写一遍 —— 两个人写同一张牌。抽牌到查重
# 通常只隔几分钟, 查过重的已经按 W-38 的底稿排除了(_checked_angle_keys), 所以只数抽了一小时以上的; 断掉的那场过一小时
# 再开, 它的牌照样在里面。简报的 angle_debt 和存档后的 angle_debt 都按它截; archive_pending 不截(它只挂在这一场发牌、
# 带 angle_key 查重的回包上, 刚抽的那几张正是它要提醒存档的, 见 ARCHIVE_PENDING_DAYS)。
ANGLE_DEBT_MIN_AGE = timedelta(hours=1)


def _angle_debt_until() -> str:
    """简报 / 存档后数欠账的上界: 比它晚抽的(一小时以内)不算, 见 ANGLE_DEBT_MIN_AGE。"""
    return (datetime.now(timezone.utc) - ANGLE_DEBT_MIN_AGE).isoformat()


# 交付前没存档的牌(W-29, 2026-10-23)。10-20~10-22 TUGE五轮 73 张、BJS一轮 24 张牌全没存档: 每一轮 open_project /
# draw_angles / 1~3 次 check_drafts 都回了 200, 然后调用方就不再调写作台了, score_drafts 一次都没到库。和 W-06 同一个
# 形状(交付时模型没调存档), D-071 定过不设硬闸(不拦发牌、不拦交付), 所以把"存了档再给用户看"这句放进离交付最近的几个
# 返回值里: draw_angles / check_drafts / record_rule(见 archive_pending)。简报的 angle_debt 管不到这里: 两轮里
# open_project 和 draw_angles 是一起发出去的(06:32:32 已经发完牌, 06:32:43 简报才查账), 提醒到的时候牌早抽完了。
# 窗口 1 天: 只管还在写的牌; 更早挂着的由简报的 angle_debt(7 天)管。2026-10-30 复审: 团队共用一个身份, 数到的是这一天整个
# 团队在这个项目上没存的牌, 不分是哪一场抽的 —— 所以只挂在这一场确实在用牌的回包上(draw_angles、带 angle_key 的
# check_drafts), 不再挂 record_rule、不带牌的 check_drafts; 协议「5. score_drafts」那段叫模型只管这场自己用的牌。
ARCHIVE_PENDING_DAYS = 1
# 和 protocol.md「5. score_drafts」那段同一个口径: 查重通过 → 交给用户之前、同一轮里存档; 改的是已经存过的那篇 →
# score_drafts 带 replaces_version_id(它先摘掉旧版再查重)。要先过一遍 check_drafts 也行(2026-10-30 发布收尾): 同样
# 带上 replaces_version_id, 它就不拿这篇和它自己存档的旧版比(见 _without_own_versions)。原来 check_drafts 不认这个
# 字段, 改稿一过 check_drafts 就被自己的旧版拦下(「正文开头与历史稿完全一致」), 这里才叫模型跳过它 —— 模型照协议先查一遍
# 的那几次, 写手听到的是「改过的稿子和历史稿重复」。整篇推翻、换角度重写的才当新稿, 走 check_drafts → score_drafts。
# 2026-10-30 复审: 改稿也是先 check_drafts 再 score_drafts(协议第 4 条「新稿、改稿都要过」), 两次带同一个 replaces_version_id ——
# 原来这里说「要先过 check_drafts 的话」, 读起来是可以跳过; 它在离交付最近的回包里, 协议和它说法不同时模型照它做。
# 同一次复审: cards 是整个团队的(共用一个身份), 和协议「5. score_drafts」那段一样说清只管这一场自己用的牌 —— 不然存完自己的
# 还剩几张, 模型会当存档没成(W-31 那种误会)。
# 2026-12-22(§3.64, D-267): 写手现在各有各的钥匙(D-208), 这笔账只数调用者这个身份抽的牌, 不再是整个团队的 —— 话跟着改:
# 数的是这位写手的, 这一场存完还在的是他别的对话里的。几个人还共用一把钥匙的团队, 这句的做法也一样(只管这一场自己用的)。
ARCHIVE_PENDING_NEXT_STEP = (
    "查重通过的稿子, 交给用户之前就在同一轮里调 score_drafts 存档(每篇带 angle_key, 不等用户表态); "
    "按反馈改的是已经存过的那篇, 就让那篇带上 replaces_version_id 先过 check_drafts(不会拿它和自己的旧版比), "
    "再带同一个 replaces_version_id 调 score_drafts(它会先摘掉旧版再存); 整篇推翻、换角度重写的当新稿, 先过 check_drafts "
    "再存; cards 数的是这位写手这一天在这个项目上没存的牌, 只管这一场自己用的那几张, 存完它还在就是"
    "别的对话里的, 不用管; 这一场的都存完再给用户看"
    "(存档是你这边的事, 别跟用户提「存档」、也别让用户做什么: 用户写完贴进飞书就行, 查重时带了 angle_key 的稿子"
    "发出去以后写作台会自己从飞书对回来)。")
# 认不出调用者 / 项目不归这个身份时念给写手的话(2026-10-30 复审, 和 protocol.md「例外：403」那段同一个口径): 找负责人, 不重试,
# 不换 project_id, 不新建项目绕过去。配置项(DESKCORE_KEYS …)只进日志 —— 写手手里没有任何一步能补它。
IDENTITY_REFUSED = "无法识别调用者身份, {what}。这次没做成; 请用户找负责人看一下, 不用重试。"
PROJECT_REFUSED_NEXT = ("这个项目打不开: 请用户找负责人看一下; 不要换别的 project_id 试, 不要问用户要 project_id, "
                        "也不要新建一个项目绕过去。")
# 库里没有这个 project_id(2026-10-30 复审, 和 protocol.md「一、动笔前」第 1 条「找不到项目」同一个口径): 多半是 id 没抄对,
# 下一步是重新 list_projects 抄 id —— 不是等它恢复(那是「别的报错」), 也不是找负责人(那是 403)。
PROJECT_NOT_FOUND_NEXT = ("写作台里没有这个 project_id, 多半是没抄对: 带 include_archived=true 再调一次 list_projects, "
                          "把 project_id 原样抄过来再调一次; 还是找不到, 就告诉用户「写作台里找不到这个项目，请找负责人看一下」, "
                          "不要新建项目, 也不要问用户要 project_id。")


def _supersede_snapshots(client, project_id: str, drafts: list[dict], vids: dict[int, str]) -> None:
    """commit_drafts 存成版本的那几篇, 同样文字的查重底稿记成已转正(W-38 复审)。附带的一步, 失败只记 WARN。
    不看 status(2026-11-26): 查重出错时记的(gate_error)、写手手改版(writer_edit)和存档的文字一样的, 也已经有版本了, 一起记走。"""
    try:
        by_fp = {_draft_text_fp(drafts[i].get("title") or "", drafts[i].get("body") or ""): vid
                 for i, vid in vids.items() if tvlink.strip_hashtags((drafts[i].get("body") or "").strip())}
        if by_fp:
            store.supersede_snapshots(client, project_id, by_fp)
    except Exception:                                   # noqa: BLE001 — 底稿留着也无害(主索引先对)
        logger.warning("commit_drafts: 把存了档的底稿记成已转正失败 (project=%s)", project_id, exc_info=True)


# W-38(2026-10-29): 查重时带过 angle_key 的牌不算「抽了没写」—— 稿子已经写出来、查过重(draft_snapshots), 发出去以后
# tv-sync 从飞书对回来销账。再把它们报成欠账, 模型会按同一张牌再写一篇。简报的 angle_debt 和存档后的 angle_debt 都按这个
# 口径数(两处都是叫模型「优先按这些坐标写」的那份; 存档后那份原来不排除, 是因为那句话叫模型给手上的稿子存档、带上分给它的
# key —— 2026-10-30 复审改成和简报同一句话、不再说存档, 刚查过的牌也就不该再列); archive_pending 不排除 —— 它是在叫模型给
# 手上的稿子存档, 刚查过的牌正该在里面(W-38 复审)。只排除最近一次查重没被打回的(store.snapshotted_angle_keys), 也只排除
# 那次查重之前抽的: 同一张牌之后又抽到的那一次还没写, 照旧算欠着(codex on aw#132)。
def _checked_angle_keys(client, project_id: str, user_id: str | None, days: int) -> dict[str, str]:
    return {k: at for k, at in store.snapshotted_angle_keys(client, project_id, user_id, days).items()
            if fp.looks_like_angle_key(k)}


def _angle_debt_note(days: int, n: int, last_drawn_at, shown: int, more: int) -> str:
    """简报里 angle_debt_note 那句话(2026-10-30 发布收尾)。说给模型听的: 这个项目发牌分到、还没有稿子的坐标, 用户这次
    要写的对得上就优先按它们写。不叫模型把数字转告用户、不问「接着写还是放弃」(那不是写手该拍板的事), 不说「你抽了」
    (一个团队共用一个身份), 也不提存档(写手没有这一步, D-120; 存档的事 draw_angles / check_drafts 的 archive_pending 会说)。
    一小时以内抽的不在里面(ANGLE_DEBT_MIN_AGE): 多半有人正在写。"""
    return (
        f"这个项目近 {days} 天发牌分到的坐标里, 有 {n} 个还没有对应的稿子(最近一次发牌 {last_drawn_at}; "
        "查重时带过 angle_key 的已经写出来了, 一小时以内刚发的多半有人正在写, 都不在这里面)。"
        "用户这次要写的对得上(比如要这个项目的一批稿、没点具体题目), "
        "就优先按这些坐标写, 不够再调 draw_angles 补齐; 用户点了具体题目或角度, 就照用户的写, 这些坐标放着就行。"
        + (f"坐标在 angle_debt.angles 里(列了 {shown} 个" + (f", 还有 {more} 个没列" if more > 0 else "")
           + "), 按哪个写, 查重时就带上它的 angle_key。" if shown else "")
        + "这段是给你挑坐标用的, 不用转告用户, 也不用问用户怎么处理。")

# 存档带的 angle_key 对不上台账(W-31, 2026-10-27)。10-26 SPX 一场 20 张牌, 5 批存了 19 篇, 每篇都带了 key, 可没有
# 一条在台账里(7~8 位带下划线的编号、53 位的长串), 牌一张没销。score_drafts 的回包现在会说清(angle_key_warning), 但之后
# draw_angles / check_drafts 的 archive_pending 只会说「还有 N 张牌没存档」—— 模型明明存过了, 只会当提醒
# 有误。所以存档时对不上的记一笔, archive_pending 一并带上(angle_key_mismatch)。记在进程内存里, 同 _borrowed_arms 的
# 取舍(deskcore 单进程): 重启丢了只少这一段提醒(存档那次回包已经说过), 不为它让 archive_pending 多查一次库。
# 窗口和 archive_pending 一样 1 天, 每篇对不上的各按自己存档的时刻过期(codex review on aw#130: 原来整段跟着最近一笔续命,
# 0、23、46 小时各一篇的, 46 小时时三篇都还在, 旧 key 还占着 keys 的位置); 按 (项目, 身份) 记, 别的身份的不给看
# (团队共用一个身份时, 就是这个团队在这个项目上的)。
ANGLE_KEY_SHOW_CHARS = 24       # 回包里 key 只露前这么多字(模型编的长串可能是一句描述)
ANGLE_KEY_MISS_SHOW = 10        # 提醒里最多列几个对不上的 key
_ANGLE_KEY_MISS_TTL = timedelta(days=ARCHIVE_PENDING_DAYS)
_angle_key_misses: dict[tuple[str, str], list[dict]] = {}   # (项目, 写手) → 每篇一笔 {"at", "problem", "angle_key"}
_angle_key_misses_lock = threading.Lock()
# 这个项目台账里没有的三种(都算进 unknown_angle_keys): 形状不对 = 编的 / 缩写的 / 抄错的; 形状对 = 别的项目的牌, 或者
# 哪个台账都没有(W-31 复审: 10-27 查生产库近 60 天 48 条对不上的, 15 条是 20 位十六进制, 不能一律说「自己编的」)
ANGLE_KEY_ABSENT = (store.ANGLE_KEY_UNKNOWN, store.ANGLE_KEY_OTHER_PROJECT, store.ANGLE_KEY_NOT_IN_LEDGER)

# 判定阈值与 angle_key 住在 fingerprint.py —— 那个模块只用标准库, 让 selftest
# 能在不装 supabase/anthropic 的裸环境里跑(本模块顶层 import db, 拖整条依赖链)。
angle_key = fp.angle_key
verdict = fp.verdict


def sb():
    return store.client()


# ══════════════════════════════════════════════════════════════════════
# 归属校验(审计 COR-015)
# ══════════════════════════════════════════════════════════════════════

class ProjectNotFound(ValueError):
    """project_id 在库里没有这一行。多半是 id 抄错, 不是权限问题。

    与 PermissionError 分开是有意的: 「不存在」和「不是你的」对调用方是两种
    完全不同的下一步(改 id / 换项目), 混成一种会让人反复试同一个错 id。
    """


class ProjectIsolationRejected(ValueError):
    """Actionable cross-project rule rejection; REST maps this to 400."""


class RuleInputError(ValueError):
    """record_rule 的参数不对(原文空 / 档位 / 范围 / 方向档), 一行没写。工具层映成 400(InvalidInput) ——
    500 会让模型拿同一个参数一直重试(外部审计 11-02 F06)。"""


def _effective_team(user_id: str | None, team_id: str | None = None) -> str | None:
    """团队身份 UUID: 显式给了 team_id 用它(多写手团队模式), 否则退回 user_id(兼容单人/旧配置)。"""
    tid = team_id.strip() if isinstance(team_id, str) and team_id.strip() else None
    return tid or user_id


def _is_team_rule_admin(user_id: str | None, team_id: str | None = None,
                        team_rule_admin: bool | None = None) -> bool:
    """能否新增 / 修改团队层规则: 显式传了 bool 就按传的; 没传时多写手模式(team_id != user_id)默认 False,
    兼容单人 / 共号模式(team_id == user_id)默认 True。"""
    if team_rule_admin is not None:
        return bool(team_rule_admin)
    tid = _effective_team(user_id, team_id)
    return bool(user_id) and str(tid or "") == str(user_id)


def assert_project_access(client, project_id: str, *,
                          user_id: str | None, team_id: str | None = None) -> dict:
    """**整套项目归属校验的唯一实现**。通过则返回项目整行。

    审计 COR-015: 在此之前 deskcore 对 project_id 【没有任何归属校验】——
    ``check_drafts`` / ``borrow_lessons`` / ``list_projects`` 连调用者是谁都不问,
    其余工具虽然拿到了 user_id 却只用它读个人层, 从不核对项目归谁。于是任一
    持有效 key 的调用方传入他人 project_id 就能:

      · 读他人项目的全部成稿标题(``check_drafts`` 的 ``collided_with`` 会回显);
      · 往他人项目写指纹、写角度台账、写团队共享的 hard 规则。

    ``deskcore/store.py`` 原来明写着"不按 owner 过滤"是设计选择(项目规则团队
    共享)。本条指出的不是那个选择本身错, 而是它的代价: 整套隔离就只剩 key 这
    一层, 而 key 这一层有 ROB-003(配错就全开)。产品决策已定 —— **按
    ``projects.owner_id`` 隔离**, 读写两侧都校验。
    W-76(2026-12-09): 多写手模式下每人持有独立个人 ``user_id`` 和共享的 ``team_id``
    (= ``projects.owner_id``), 项目归属按 ``team_id``(未传时退回 ``user_id``) 校验,
    同时仍然要求 ``user_id`` 非空(个人层资产严格按 ``user_id`` 隔离)。

    ── 为什么收敛成一个函数 ──────────────────────────────────────────
    归属口径是**产品决策**, 会变(今天按 owner, 明天可能按团队成员表)。散在十
    一个工具里就意味着改口径要改十一处, 而漏掉的那处不会报错, 只会继续放行。
    所以: 判据只写在这里, 将来换模型**只改这个函数体** —— 加一张
    ``project_members`` 表就是把下面那个 ``!=`` 换成一次成员查询, 调用方一行不动。

    ── 为什么 user_id 缺失是拒绝而不是放行 ────────────────────────────
    与 ROB-003 同一口径: 身份识别不出来时, "放行"意味着一个配置疏忽就等于把
    全部租户的项目数据开放出去。匿名 dev 模式(``DESKCORE_ALLOW_ANONYMOUS=1``)
    要能用就得同时配 ``DESKCORE_DEFAULT_USER_ID`` —— 那本来就是它该配的东西
    (identity.py 的 ``resolve`` 就是这么回的), 否则个人层(正负例/调校笔记)一样
    读不出东西。
    """
    if not project_id or not str(project_id).strip():
        raise ProjectNotFound(f"project_id 不能为空。{PROJECT_NOT_FOUND_NEXT}")
    if not user_id:
        # 报错文本是念给写手的(2026-10-30 发布收尾): 配置怎么补只进日志。deskcore 持 service_role 绕过 RLS,
        # 认不出人就等于对所有租户开放, 所以拒。
        logger.warning("认不出调用者身份, 拒绝访问项目数据 (project=%s) —— 服务端要配 DESKCORE_KEYS(推荐)或 "
                       "DESKCORE_API_KEY + DESKCORE_DEFAULT_USER_ID; 本地匿名 dev 模式也要配 DESKCORE_DEFAULT_USER_ID",
                       str(project_id)[:40])
        raise PermissionError(IDENTITY_REFUSED.format(what="打不开项目"))

    project = store.project_row(client, project_id)
    if project is None:
        raise ProjectNotFound(f"project not found: {project_id}。{PROJECT_NOT_FOUND_NEXT}")

    # ↓↓↓ 换归属模型时【只改这三行】↓↓↓
    owner = project.get("owner_id")
    effective_team = _effective_team(user_id, team_id)
    if str(owner or "") != str(effective_team):
        # 按 projects.owner_id 隔离: 项目规则在同一团队(owner_id)的项目之间共享, 跨团队不共享。原来的报错以「project_id 是不是
        # 传错了?」结尾 —— 那是叫模型换个 id 试, 协议禁止这件事(2026-10-30 复审)。
        raise PermissionError(
            f"project {project_id} 不属于当前调用者, 拒绝访问。{PROJECT_REFUSED_NEXT}")
    # ↑↑↑ 换归属模型时【只改这三行】↑↑↑
    return project


# ══════════════════════════════════════════════════════════════════════
# 方向档(产品向 / 流量向)
# ══════════════════════════════════════════════════════════════════════
#
# 同一条技艺在两种方向上经常是【相反】的要求。三路独立质疑在 37 簇里反复
# 撞到同一件事:"结尾截断留白"和"结尾完整收尾"、"去品牌标签"和"正文嵌品牌
# 名"、"编号分点"和"叙事时间线" —— 每一对的项目集几乎互补, 一边全是产品/
# 体验向, 另一边全是流量/叙事向。也就是说它们不是互相矛盾的两条规则, 是
# 同一条规则的两个条件分支。没有这个维度, 技艺库必然自相打架。
#
# ⚠️ 判据【只认这两个词】, 不做泛化猜测。``applicability`` 是自由文本, 库里
# 已经有 "正文" / "改简历部分" 这类**部位**标注在用 —— 那些不是方向, 必须原样
# 放行。把闸门做成"有 applicability 就按它过滤"会把这些老行全部静默挡掉,
# 而调用方看到的一切都正常。这正是本仓库反复出现的那类事故。
DIRECTION_TAGS = ("产品向", "流量向")
# 规则能标的方向档(2026-12-31, 老板定的精品贴单开一条通道): 多一个「精品向」, 只管发牌卡上写着精品贴的稿 —— 不管 hard 还是
# soft, 别的稿(卡上没写是哪种贴的也算)都不守。它不当一场的方向(detect_direction 照旧只认上面两个: 项目名里带「精品」两个字
# 的不少是在说产品), 所以也不参加这场的方向闸。
PREMIUM_TAG = "精品向"
RULE_DIRECTIONS = DIRECTION_TAGS + (PREMIUM_TAG,)


def _premium_only(rule: dict) -> bool:
    """这条规则只管精品贴(标了「精品向」, 没有同时标另外两个方向)。"""
    tag = (rule.get("applicability") or "").strip()
    return PREMIUM_TAG in tag and not any(t in tag for t in DIRECTION_TAGS)


def detect_direction(project_name: str, tactic: str = "") -> str:
    """从项目名 / 战术名判出这次写的是哪个方向。判不出来返回 ``""``。

    判不出来时上层**放行全部规则** —— 保守方向必须是"多注入", 不是"少注入":
    漏注入一条写手明明设过的规则是无声的, 多注入一条他至少看得见。
    """
    text = f"{project_name or ''} {tactic or ''}"
    hit = [t for t in DIRECTION_TAGS if t[:2] in text]   # "产品" / "流量"
    # 两个方向词同时出现(比如"产品直出-流量版")= 判不出来, 放行。
    return hit[0] if len(hit) == 1 else ""


def filter_by_applicability(rules: list[dict], direction: str) -> tuple[list[dict], list[dict]]:
    """按方向档筛 soft 规则。返回 ``(留下的, 挡掉的)``。

    规则的 ``applicability`` 里带方向词的才受这道闸管; 空的、或者写的是别的
    东西(部位标注之类)一律放行。``direction`` 为空时全部放行。只管精品贴的(「精品向」)总是挡掉: 它只管卡上写着
    精品贴的稿, 简报里单独一截给(_other_direction_block)。
    """
    if not direction:
        return [r for r in rules if not _premium_only(r)], [r for r in rules if _premium_only(r)]
    keep, dropped = [], []
    for r in rules:
        if _premium_only(r):
            dropped.append(r)
            continue
        tag = (r.get("applicability") or "").strip()
        tagged = [t for t in DIRECTION_TAGS if t in tag]
        if tagged and direction not in tagged:
            dropped.append(r)
        else:
            keep.append(r)
    return keep, dropped


def rule_applies_to_layer(rule: dict, layer: str | None, direction: str) -> bool:
    """这条规则管不管这一篇(2026-11-03 贴型)。``layer`` 是这一篇卡上标的贴型代号(台账 _draw.ly; 没有就是 None),
    ``direction`` 是这场的方向闸(detect_direction, 项目名 + tactic)。

      · applicability 里不带方向词的(通用 / 空 / 部位标注): 每篇都管, 同原来;
      · 卡标了贴型: 流量向的只管流量贴 / 提问贴, 产品向的只管产品贴, 精品向的只管精品贴 —— hard、soft 一样, 不再看这场的
        方向闸;
      · 卡没标贴型: 原来的口径 —— hard 都管, soft 过方向闸(filter_by_applicability)。精品向的不管(hard 也不管)。"""
    tag = (rule.get("applicability") or "").strip()
    tagged = [t for t in RULE_DIRECTIONS if t in tag]
    if not tagged:
        return True
    want = vocab.LAYER_DIRECTION.get(layer or "")
    if want:
        return want in tagged
    if _premium_only(rule):
        return False
    if (rule.get("severity") or "soft").lower() == "hard":
        return True
    return not direction or direction in tagged


# 简报里带方向的规则那一截之后的说明(只在这一层真有带方向的规则时加): 没标贴型的稿照原来的口径守, 一个字的行为都不变
DIRECTION_RULE_TAIL = ("（标了【只管产品贴的稿】【只管流量贴/提问贴的稿】的规则, 只管发牌卡上写着那种贴的稿; "
                       "卡上没写是哪种贴的稿, 照常守。）")
# 硬约束里有只管精品贴的时, P0 末尾另加这一句(软的不在 P1 那一截里, 单独一截, 见 PREMIUM_BLOCK)
PREMIUM_RULE_TAIL = "（标了【只管精品贴的稿】的规则, 只管发牌卡上写着精品贴的稿, 别的稿都不用守。）"

# 规则里的字数(2026-11-11, owner:「不要为了凑字数凑废话, 可以支持字数不够」): 简报里有规则说到字数时, 那一层末尾补一句
# 字数不是要凑够的数(有硬约束说到字数就接在 P0, 只有软规则说到就接在 P1, 只接一次; 接在 DIRECTION_RULE_TAIL 前面)。上限照守:
# 「标题不超过二十字」这种最常见, 这句不能读成上限也可以松。只改给模型看的这一份; 存档时代码照旧按 check 查, 下限没到的那句
# 也说补具体内容、不加空话(rulecheck.BELOW_MIN_HOW)。
# 复审(11-11): P0 是硬约束、每一条都要守(协议), 硬约束的字数下限 check_rules 照旧报「必须改」; P0 那一句不能说「素材不够就写短
# 一点」, 只说差字数时拿具体内容补、不加空话(LENGTH_RULE_TAIL_HARD)。「可以写短」那一句只接在 P1(只有软规则说到字数时)。
# owner 那句是对评论说的, 笔记要不要也许字数不够, 留给 owner 定(docs §3.22)。
LENGTH_RULE_TAIL = ("（规则里说到的字数, 上限照守; 但字数不是要凑够的数: 不为凑字数加空话、重复的解释或总结句, 素材不够就写短一点, "
                    "交付时跟用户说一句差多少。）")
LENGTH_RULE_TAIL_HARD = "（规则里说到的字数照守; 差字数时只拿具体内容(经过、细节、数字)补, 不加空话、重复的解释或总结句。）"
# 「N 字」: 阿拉伯数字, 或两个字以上的中文数(三百、五十); 「十字路口」「一字不改」「八字」不算。一个中文数字(「十个字」「两个字」)
# 要挨着说长短的词才算(复审 11-11: 「一个字都不能错」「品牌名四个字不拆开」「slogan 八个字原样用」是在说原样用, 不是字数):
# 「不超过八个字」「十字以内」算
_LENGTH_NUM = r"(?:[0-9０-９]+|[一二两三四五六七八九十百千]{2,})"
_LENGTH_CUE_BEFORE = r"(?:不超过|不多于|不少于|最多|最少|至少|控制在|少于|多于|超过)"
_LENGTH_CUE_AFTER = r"(?:以内|以上|以下|之内|左右|上下|内(?!容))"
_LENGTH_RULE = re.compile(rf"{_LENGTH_NUM}\s*(?:[-~～到至]\s*(?:[0-9０-９]+|[一二两三四五六七八九十百千]+)\s*)?个?字"
                          r"(?![母幕体号典迹])"
                          rf"|{_LENGTH_CUE_BEFORE}\s*[一二两三四五六七八九十]个?字"
                          rf"|[一二两三四五六七八九十]个?字{_LENGTH_CUE_AFTER}"
                          r"|字数|篇幅")


def _mentions_length(rules: list[dict]) -> bool:
    """这几条规则里有没有说到字数的: 原文写了「N 字」「字数」「篇幅」, 或者存了字数检查(rule_kind = max_len)。管评论的
    (_is_comment_rule: 「评论区」开头、开头那一句说的是评论、或者存的检查查评论)不算: 这一句是说笔记的。"""
    return any((_LENGTH_RULE.search(r.get("content") or "") or (r.get("rule_kind") or "").strip() == "max_len")
               and not _is_comment_rule(r) for r in rules)

# 这场方向闸挡掉的那些 soft 规则(另一个方向的; 复审 2026-11-03): 卡上标了那一族贴型的稿, score_drafts / check_rules 照它们查
# (rule_applies_to_layer), 简报里就得让模型看得见 —— 不然模型被报「建议改」的是一条它从没见过的规则。单独一截接在 P1 最后,
# 说清没标贴型的稿不用管(同方向闸); P1 原来那一截一个字不变, counts.soft_dropped_by_direction 照旧数它们。
DIRECTION_LAYER_NAMES = {"产品向": "产品贴", "流量向": "流量贴/提问贴"}
OTHER_DIRECTION_BLOCK = ("[只管卡上写着{names}的稿]\n这场按{direction}写, 下面几条是{other}的规则: 发牌卡上写着{names}的那几篇"
                         "照它们写, 卡上没写是哪种贴的稿不用管。\n{bullets}")
PREMIUM_BLOCK = ("[只管卡上写着精品贴的稿]\n发牌卡上写着精品贴的那几篇照下面几条写; 别的稿(卡上没写是哪种贴的也算)不用管。\n"
                 "{bullets}")


def _other_direction_block(rules: list[dict], direction: str) -> str:
    """方向闸挡掉的 soft 规则 → 简报 P1 末尾那一截(OTHER_DIRECTION_BLOCK; 只管精品贴的另起一截 PREMIUM_BLOCK, 哪个方向的场
    都给)。没有就回 ""。除了只管精品贴的, 挡掉的只会是另一个方向的(filter_by_applicability: 带方向词、又不带这场方向的),
    所以前一截只有一个方向。"""
    rules = [r for r in rules if r.get("content")]
    premium = [r for r in rules if _premium_only(r)]
    rest = [r for r in rules if not _premium_only(r)]
    blocks = []
    if rest and direction in DIRECTION_LAYER_NAMES:
        other = next(t for t in DIRECTION_TAGS if t != direction)
        blocks.append(OTHER_DIRECTION_BLOCK.format(names=DIRECTION_LAYER_NAMES[other], direction=direction, other=other,
                                                   bullets="\n".join(f"• {r['content']}" for r in rest)))
    if premium:
        blocks.append(PREMIUM_BLOCK.format(bullets="\n".join(f"• {r['content']}" for r in premium)))
    return "\n\n".join(blocks)


def _direction_rule_tail(noted: list[dict]) -> str:
    """注了【只管…】的那几条后面要接的说明: 产品向 / 流量向的一句, 只管精品贴的一句, 有哪样接哪样。"""
    premium = sum(1 for r in noted if _premium_only(r))
    return "\n".join(t for t, on in ((DIRECTION_RULE_TAIL, len(noted) > premium), (PREMIUM_RULE_TAIL, premium)) if on)


def _annotate_direction_rules(rules: list[dict]) -> tuple[list[dict], list[dict]]:
    """带方向的规则在简报里注一句管哪种贴的稿(vocab.DIRECTION_RULE_NOTE), 回 (新的列表, 注了的那几条)。不改原来那一行
    (复制一份改 content), root 的 memory.build_layered_system_prompt 一个字不动 —— 老的生成链路照旧。两个方向都写了的、
    不带方向的原样。"""
    out, noted = [], []
    for r in rules:
        tag = (r.get("applicability") or "").strip()
        tagged = [t for t in RULE_DIRECTIONS if t in tag]
        if len(tagged) == 1 and r.get("content"):
            out.append({**r, "content": f"{r['content']}{vocab.DIRECTION_RULE_NOTE[tagged[0]]}"})
            noted.append(r)
        else:
            out.append(r)
    return out, noted


# ── 一批带哪几条软规则(简报和「本项目的规定」那一页共用这一处, 2026-12-09) ───────────────────────────────────
# hard 全量保留(合规, 不能因为"跟本次不相关"就丢)。soft 要过一遍 autowriter 生产路径同样的两道(app.py:1096/3150 +
# db.get_confirmed_memories 的 cap_per_scope), 否则 P1 会被历史偏好堆爆:
#   · deskcore 的规则是【团队共享】的 —— 池子比 autowriter 单人视角大得多, 这一层不做, 二十条互相打架的旧偏好会一起进 P1,
#     模型只能写出四不像;
#   · 排序用 db._rank_memories_for_injection: 7 天内的新规则永远不被老的高频规则挤掉("我刚说过 → 立刻生效"), 这是
#     工作台"规则不忘"的一部分。
# 方向档闸(产品向 / 流量向)排在相关性过滤【前面】。相关性靠 embedding, 而库里绝大多数规则还没有向量 ——
# filter_soft_by_relevance 对无向量的一律放行。也就是说今天相关性这一层几乎拦不住东西, 方向闸是真正在起作用的那道。
# ⚠️ 顺序是 方向闸 → 相关性 → 排序封顶, 三者都在 cap 之前。别把相关性挪到 cap 后面: 那样 cap 先按"新 + 高频"挑满,
# 相关性再从里面删, 最后注入的会【少于上限】, 而池子里本来还有相关的排在后面没能补上。
# 规定页(rules_page_data)算「下一批会不会带上」直接调 select_soft_rules: 两处不各写一份, 页面上说的和写稿时真带的不会对不上。
def soft_rule_cap() -> int:
    """软规则每类(通用 / 本项目)最多带几条: config.MAX_INJECTED_MEMORIES_PER_SCOPE(默认 18)。设成 0 视同默认, 不是关掉。"""
    return int(getattr(config, "MAX_INJECTED_MEMORIES_PER_SCOPE", 18) or 18)


def _cap_soft_rules(rules: list[dict], cap: int, own=None) -> list[dict]:
    """分两类(scope 是 global 的一类, 其余一类)各按 db._rank_memories_for_injection 排、各留 ``cap`` 条。
    ``own``: 有自己身份的写手的 user_id, 本项目那一类里他自己的先排 —— 同事一口气分享很多条, 也挤不掉他自己定的。"""
    by_scope: dict[str, list[dict]] = {"global": [], "own": [], "project": []}
    for m in rules:
        by_scope["global" if m.get("scope") == "global" else "own" if own and str(m.get("user_id") or "") == str(own)
                 else "project"].append(m)
    mine = db._rank_memories_for_injection(by_scope["own"], cap)
    return (db._rank_memories_for_injection(by_scope["global"], cap) + mine
            + (db._rank_memories_for_injection(by_scope["project"], cap - len(mine)) if len(mine) < cap else []))


# 只管评论的软规则不进写内容的简报(2026-12-28, §3.69): 它们也占上面那 18 个名额, 写评论的写手记得多的项目里, 管内容的那几条
# 反而挤不进来。写评论时 comments_for 照旧一条不少地给。只挪认得准的(说评论怎么写的; 拿不准的照旧留着), 硬约束不动。
# 交付模板里每篇要带评论的项目不挪(写内容时就要写评论)。规则里说要带评论、模板里没配的, 靠 COMMENT_RULES_APART 那一句提醒。
COMMENT_RULES_APART = ("（这个项目另有 {n} 条只管评论的规则没列在这里。这批稿子要连评论一起交的话, 写评论之前先带着标题、正文和 "
                       "project_id 调 comments_for 拿。）")
_COMMENT_RULE_HEAD_RE = re.compile(r"(?:写|每条|整组|一组|所有|素人|维护)?评论")


def _later_part_for_posts(content) -> bool:
    """第一句之后还有没有说笔记的(「评论不用句号。正文结尾不要升华」): 一条规则里两样都管的, 写内容时照旧整条带着。
    「帖」「开头」「标签」不算: 说评论的规矩里也常带这几个词。"""
    return any(any(w in s for w in _POST_LATER_WORDS) or _ONLY_IN_COMMENTS_RE.search(s)
               for s in re.split("[。；;！!？?\r\n]", content)[1:])


def _comment_rule_apart(rule: dict) -> bool:
    """这条规则说的只是评论怎么写, 写内容用不上: 开头就在说评论(「不写求评论的句子」说的是笔记, 不算), 从头到尾没点到笔记的
    哪一部分, 存着的检查也不查标题正文。"""
    content = rule.get("content")
    if (not _COMMENT_RULE_HEAD_RE.match(_rule_head(content)) or not _comment_only_text(content)
            or _later_part_for_posts(content)):
        return False
    spec = rulecheck.spec_of(rule)
    return spec is None or _check_covers_comments(rule)


def _posts_carry_comments(project: dict) -> bool:
    """这个项目交稿时每篇要不要带评论(交付模板配了 comments)。模板读不出来算要: 那就一条不挪。"""
    try:
        tpl = delivery.template_of(project)
    except Exception:                                   # noqa: BLE001 — 坏模板另有地方报
        return True
    return bool(tpl) and tpl["comments"] is not None


def _own_id(user_id, team):
    """写手有自己的身份时回他的 user_id; 全队共用一个身份时 None(没有「自己的」这回事)。"""
    return user_id if sharing.multi_writer(user_id, team) else None


def set_comment_rules_apart(project: dict, soft: list[dict]) -> tuple[list[dict], list[dict]]:
    """软规则 → ``(写内容时挑的, 只管评论、不进简报的)``。简报和规定页都先过这一步再调 select_soft_rules。"""
    if _posts_carry_comments(project):
        return list(soft), []
    apart = [r for r in soft if _comment_rule_apart(r)]
    gone = {id(r) for r in apart}
    return [r for r in soft if id(r) not in gone], apart


def select_soft_rules(soft: list[dict], *, direction: str, soft_ctx: str = "", cap: int | None = None, own=None,
                      report_sink: dict | None = None) -> tuple[list[dict], list[dict], list[dict]]:
    """一批写稿带哪几条软规则: 方向闸 → 相关性(``soft_ctx`` 空着就不过) → 每类封顶。回 ``(带的, 另一个方向那一截带的,
    方向闸挡掉的全部)``。

    方向闸挡掉的那些(另一个方向的; 贴型, 复审 2026-11-03)卡上标了那一族贴型的稿照查, 简报里另起一截给模型看
    (OTHER_DIRECTION_BLOCK): 它们过同一道相关性、同样封顶, 但和上面那一份分开数 —— 上面那一份带哪几条一条不变。
    只管精品贴的又另数一份(2026-12-31, codex review on aw#249): 和另一个方向的合着封顶, 记了精品向的规则就会挤掉流量贴那边
    该带的, 而 check_rules 照查挤掉的那条。"""
    kept_soft, dropped = filter_by_applicability(soft, direction)
    other = list(dropped)
    if soft_ctx:
        if other:
            # 相关性逐条判(门槛), 合在一起调一次只为少算一次上下文向量; 上面那一份留下哪几条和单独调一模一样
            kept = {id(m) for m in memory.filter_soft_by_relevance(kept_soft + other, soft_ctx, report_sink=report_sink)}
            kept_soft = [m for m in kept_soft if id(m) in kept]
            other = [m for m in other if id(m) in kept]
        else:
            kept_soft = memory.filter_soft_by_relevance(kept_soft, soft_ctx, report_sink=report_sink)
    cap = soft_rule_cap() if cap is None else cap
    premium = [m for m in other if _premium_only(m)]
    rest = [m for m in other if not _premium_only(m)]
    return (_cap_soft_rules(kept_soft, cap, own),
            (_cap_soft_rules(rest, cap, own) if rest else []) + (_cap_soft_rules(premium, cap, own) if premium else []),
            dropped)


# ══════════════════════════════════════════════════════════════════════
# 写作简报
# ══════════════════════════════════════════════════════════════════════

def _brief_text(brief: dict) -> str:
    parts = [brief.get(k) or "" for k in
             ("tactic", "draft_topic", "key_messages", "target_audience",
              "tone", "extra_instructions")]
    return "\n".join(p for p in parts if p).strip()


def _daily_rotation_seed(project_id, user_id, *, purpose: str, now: datetime | None = None) -> int:
    """按天轮换的种子: (用途, 项目, 写手, 北京日期) 的 sha256, 同 flywheel_arm 的取法。用途当前缀(positives /
    patterns), 免得几件事和分臂共用同一个哈希 —— 各轮各的, 不该绑在一起。"""
    day = (now or datetime.now(timezone.utc)).astimezone(_CN_TZ).date().isoformat()
    return int(hashlib.sha256(f"{purpose}|{project_id}|{user_id or ''}|{day}".encode("utf-8")).hexdigest()[:16], 16)


def select_positive_examples(candidates: list[dict], brief: dict,
                             limit: int = MAX_POSITIVE, *, project_id=None, user_id=None,
                             now: datetime | None = None) -> tuple[list[dict], str]:
    """按相关性 + 多样性挑正例, 取代 db.list_example_items 的 created_at DESC 取 5。

    为什么改: recency top-5 构成【趋同回路】—— 模型模仿最近 5 条 → 新稿被标
    positive → 窗口滚动 → 语感越收越窄。而监控这件事的 TV
    check_positive_saturation.py 只统计 external_source='truth_vault' 的行,
    那列生产库里全 NULL, 所以它从上线起永远打印"没有正例" —— 这个回路
    从来没被任何人看见过(TV D-041 / R-034 已修那个盲点)。

    候选先按 (项目, 写手, 北京日期) 定种子洗牌 —— 同一个人同一天开几场看到的是同一批, 换一天换一批。
    排不出相关性时(没有 brief 文本 / embedding 不可用 / 候选一条向量都没有)就按洗好的顺序取, 不退回 recency;
    排得出时有向量的按相关性排在前面, 没向量的照洗好的顺序接在后面 —— 也轮换, 不是"最近那几条"。
    返回 (picked, mode), mode ∈ relevance / rotating / empty。
    """
    if not candidates:
        return [], "empty"

    # ⚠️ 原来这里先算 brief 的向量、再给每条候选打分, 没向量的记 -1.0 —— 而写作台的版本【从来不算向量】
    # (10-20 查生产库: 09-01 以来 1,011 个写作台版本, 0 个有 embedding)。于是每条都是 -1.0, 稳定排序原样
    # 交回最近的 N 条, mode 却报 "relevance"; 每一场拿到的都是同几条最新正例, 正是这个函数要断的趋同回路。
    # 现在一条向量都没有就不去算 brief 的向量(还省一次 embedding 调用), 直接轮换。
    # ⚠️ 洗牌放在打分【之前】(10-20 review): 只有少数几条有向量(网页端那条生成路径会写 versions.embedding,
    # 用户在网页端标过的正例就带着)时, 其余的仍然都是 -1.0; 先洗再稳定排序, 这一截才跟着按天轮换,
    # 不然空位每天都落回最新的那几条。
    ranked = list(candidates)
    random.Random(_daily_rotation_seed(project_id, user_id, purpose="positives", now=now)).shuffle(ranked)
    mode = "rotating"
    text = _brief_text(brief)
    if text and any(c.get("embedding") for c in ranked) and dedup.embeddings_available():
        vecs = dedup.embed_texts([text])
        if vecs:
            bvec = vecs[0]
            scored = []
            for c in ranked:
                emb = c.get("embedding")
                # 没算过向量的排后面但【不丢弃】—— 否则新项目(向量还没回填)
                # 会一条正例都取不到。
                scored.append((dedup.cosine_similarity(bvec, emb) if emb else -1.0, c))
            scored.sort(key=lambda t: t[0], reverse=True)
            ranked, mode = [c for _s, c in scored], "relevance"

    # 多样性限额在 fingerprint.cap_by_shape —— 纯逻辑放无依赖模块, 让 selftest
    # 能在裸环境里验它(这一条是趋同回路的最后一道闸, 值得单独回归)。
    return fp.cap_by_shape(ranked, limit), mode


# ── 简报里的"最近的标题"(2026-10-20): 见 build_writing_brief 末尾那段 ──────────────────────
RECENT_TITLES_PUBLISHED_DAYS = 30
RECENT_TITLES_DRAFTED_DAYS = 14
RECENT_TITLES_MAX = 20
RECENT_TITLES_WORKING = 5          # angle cards v2 §3.5: 发出三天以上、评论 ≥20 或标了爆的, 最多这么多条
# ⚠️ 别写成"标题句式要和它们不一样"(10-20 review): 标题句式是 draw_angles 发的坐标, 只有 8 种, 近 20 条标题
# 几乎总把它们占全, 两句话就没法同时做到。这里只管具体说法 / 人设 / 场景, 并写明谁优先。
# angle cards v2 §3.5: 多一栏 working —— 本项目发出三天以上、评论多的几条, 可以学它的句式和开头的路数(原来整栏都是
# 「只用来避开, 不要模仿」, 起量的标题也一样躲着走)。working 是从近 30 天整个窗口里挑的, 不一定在 published 那栏里
# (活跃项目 published 只装得下最近三四天的), 所以这里不说「published 里的」。
RECENT_TITLES_TASK = (
    "published 是这个项目最近发出去的标题，drafted 是最近在写作台写过的标题；working 是这个项目近一个月发出去三天以上、"
    "评论多的几条。这一批新写的稿子：标题别和这些标题撞主干词、撞具体说法，开头别复述它们；working 里的可以学它的句式、"
    "语气和开头的路数。人设和核心场景尽量和最近的错开，同一批里也别两篇用同一个人设或同一个场景。优先级：p0 / stable、"
    "draw_angles 分到的坐标和切入角度、用户点名要写的题目或要改的稿，都在这一栏之上；这一栏只管新写的稿，改稿不受它约束。"
    "不用念给用户听。")

# 标题字数(2026-11-11, 审计 A2 / A4): 写作台稿标题超过 20 字的, 发出去之前三篇里有两篇标题被改, 改完几乎都落在 20 字以内;
# 20 字以内的只有两成被改。这件事原来只在存档之后才说得出来(存了 max_len 标题检查的项目由 check_rules 报), 写之前没人说。
# 所以这一栏里发出去的标题够 TITLE_LEN_MIN_TITLES 条、其中至少 TITLE_LEN_SHARE_PCT% 不超过 TITLE_LEN_CAP 字时, task 末尾
# 接一句「新写的标题也写在 20 字以内」。固定 20, 不按项目算分位数(分位数会把 21-22 字那一档放过去, 被改得最多的正是那一档)。
#  · 只看这一栏已经拿到的 published(最近发出去的 12-20 条, 模型自己也看得见这几条), 不另查库。
#  · 条数不够、或者这个项目发出去的标题本来就常超过 20 字: 不接, 一个字不多。
#  · 数法和 max_len 标题检查同一个(rulecheck._count: 去掉空白和 #话题 再数), 两边不会一个说超了一个说没超。
#  · 只是写之前的一句参照, 不是检查: 不进 draft_checks / check_rules, 不多一轮改稿重存。规则里对标题另有要求的照规则
#    (和 LENGTH_RULE_TAIL 的「上限照守」同一个方向); 只说标题, 不碰正文篇幅(10-20 撤过「写短一点」的规则)。
TITLE_LEN_CAP = 20
TITLE_LEN_MIN_TITLES = 10
TITLE_LEN_SHARE_PCT = 80
TITLE_LEN_TAIL = (
    f"published 里的标题大多不超过 {TITLE_LEN_CAP} 字（不算空白和话题）：新写的稿子标题也写在 {TITLE_LEN_CAP} 字以内。"
    "这一句只管标题，正文篇幅不受它影响；规则或用户对标题另有要求的，照规则和用户的。")


def _titles_run_short(published: list[str]) -> bool:
    """这几条发出去的标题够不够条数、是不是大多不超过 TITLE_LEN_CAP 字(见上面那段)。"""
    titles = [t for t in published or [] if isinstance(t, str) and t.strip()]
    if len(titles) < TITLE_LEN_MIN_TITLES:
        return False
    short = sum(1 for t in titles if rulecheck._count(t) <= TITLE_LEN_CAP)
    return short * 100 >= len(titles) * TITLE_LEN_SHARE_PCT


# ── 已验证规律怎么用(2026-10-20) ──────────────────────────────────────────────
# 10-20 生产诊断: 85% 的写手日简报里都带着同样 4 条已验证规律, 其中一条是"整篇围绕一个求助问题来组织"。模型把
# 4 条全用在每一篇上 —— 批批同一副骨架。规律是"这样写表现好过", 不是"每篇都要这样写"。清单本身原样转交
# (馆员给的, 写作台不改), 只在旁边说清楚用法, 并按条数给一个具体的轮换法: 光说"轮换"模型会自己解释成"每篇都沾一点"。
#
# 轮换的起点按天换(10-20 review): 固定从第 1 条起的话, 每一批的第 1 篇都用第 1 条, 同一副骨架还是批批出现(只是
# 落在固定的那一篇上); 而 3 篇一批、4 条规律时轮不到"不用", 和"有几篇一条都不用"自相矛盾。所以 k 条规律加一个
# "不用"排成一圈, 起点用 (项目, 写手, 北京日期) 的哈希定 —— open_project 和 borrow_lessons 同一天给的是同一句;
# 再补一条: 两篇以上的批次没轮到"不用"的, 最后一篇不用。
def pattern_rotation(k: int, seed: int = 0) -> list[int | None]:
    """第 1..k+1 篇各用第几条规律(None = 一条都不用), 之后从头再来。"""
    cycle: list[int | None] = [*range(1, k + 1), None]
    start = seed % len(cycle)
    return cycle[start:] + cycle[:start]


def validated_patterns_usage(k: int, seed: int = 0) -> str:
    rota = pattern_rotation(k, seed)
    if k > 1:
        steps = ", ".join(f"第 {i} 篇" + (f"用第 {p} 条" if p else "一条都不用") for i, p in enumerate(rota, 1))
        rule = (f"默认按篇号轮换: {steps}, 然后从头再来; 一批两篇以上、按这个轮法没轮到\"一条都不用\"的, "
                "把最后一篇改成一条都不用")
    else:
        rule = ("默认隔一篇用一次: " + ("单数篇用它, 双数篇不用" if rota[0] else "单数篇不用, 双数篇用它"))
    return ("validated_patterns 是表现好过的写法, 供挑选, 不是模板。每篇最多用其中一条, 这一批里轮换着用, "
            f"也要有几篇一条都不用。{rule}。某条跟那一篇不贴题就换成不用; 和 draw_angles 分到的坐标(内容形式、"
            "标题句式)或 p0 冲突时, 以坐标和 p0 为准。")


def _patterns_usage_for(project_id, user_id, k: int) -> str:
    return validated_patterns_usage(k, _daily_rotation_seed(project_id, user_id, purpose="patterns"))


# ── 项目背景卡(2026-12-01 owner 定, D-193; docs/deskcore.md §3.47; 卡的格式和渲染在 deskcore/context.py) ────────────
# 团队贴的资料由三省六部的 worker 整理成这个项目自己的背景卡, 一版一行存在 project_context(migrations/024)。这里只读:
#   · 简报: stable = 注入防护那句 + 项目原来的 system_prompt(写作台的项目都是空的) + 渲染好的卡。项目自己的规则 ≥ 10 条用
#     精简版(context.level_for); 不到 10 条先放 full, open_project 的回包拼完之后按线上的样子量一次, 放了 full 回包太长就
#     换成精简版(fit_context_card, 见那里)。counts.context = {status, v, level}; 没有任何一版(或表还没建)就不带这个键,
#     简报和以前一个字节都不差。卡不合格(context.validate 报问题; 出处要是那一版资料里的原文)不渲染(fail closed), status
#     记 invalid。校验从不抛: 一张怪卡只会被判不合格, 不会让 open_project 挂掉;
#   · 馆员: 项目原来的 system_prompt 空着、有一版合格的卡、品类不是「其他」时, brief 里空着的 system_prompt 那一格填一行
#     词表里的词(context.librarian_line, 「品类：教育；人群：学生党」), TV 的 _affinity 认得出品类和人群词; 卡上的事实、
#     调性、资料原文一个字都不出去(馆员那一路经海外的中转站)。2027-02-08 之前只给没接 TV 的项目(tv_project_map 里一行都
#     没有): 接了 TV 的项目在 W-62 两组里比, 它们发给馆员的 brief 在窗口里不能变(D-188 补);
#   · 这一行在借卡那一层(_borrow_for_brief_bounded)定一次, 填进发给馆员的那份项目行(_borrow_request 和选卡线程用的是同一份):
#     接没接 TV 用的就是那一层定组的那个答案(_project_mapped, W-62 那份备忘, 读也在那一层的等待里) —— W-62 开关开着时
#     认不出(读挂了 / 到点了)就照单双号定组, 这一行也就不给, 后台那一读后来落进备忘也不改这一次(复审 r2 12-01: 原来这一行
#     另看一次备忘, 到点之后才落进来的答案会让按单双号定了组的项目照样拿到这一行)。W-62 开关关着时不定组: open_project 那一次
#     只在这一行给得出来时才读接没接(同一个限时的读, 算在借卡那一份等待里; 原来是在借卡之前另读, 最多 1 秒、不算在那一份
#     里), borrow_lessons 只看备忘。卡的状态这一层不读: 用 12 小时里最近读到的那份(同一场 open_project 简报那一步读的);
#     borrow_lessons **一次库都不为卡读**(复审 12-01)。所以 open_project 和接着那次 borrow_lessons 发给馆员的 brief 一样
#     (缓存键、并到同一次选卡的键都不变); 进程重启过、或者 W-62 的开关关着又过了 10 分钟, borrow_lessons 那一次就不带这一行;
#   · 存档那一行指标里记这一场简报里的卡是哪一版、哪一档(_commit_side_meta 的 context 块), 只有版本号和档位; 最近那次
#     简报没带卡(退掉了、不合格了、开关关了)就清掉, 不拿旧的充数;
#   · 两个开关: DESKCORE_CONTEXT_CARD(**默认关**, 12-02 定: 影子试跑期间三省六部照样整理、负责人先过目, 卡不进简报;
#     =1 才带, 关着时和这一节之前一字不差; 存资料不受它管), DESKCORE_CONTEXT_LIBRARIAN(**默认关**,
#     =1 才给馆员那一行): 那一行会让同品类的卡多借一些, 前提是成熟度计划 #4(别的客户的卡只给结构, D-191)已经在 TV 上线 ——
#     TV 那边的事写作台看不见, 所以默认关着, 负责人确认 #4 上线了再打开。
#   · 写作台一次模型都不调, 这里也不。读挂了只记异常类型, 简报照给。
CONTEXT_CARD_ENV = "DESKCORE_CONTEXT_CARD"
CONTEXT_LIBRARIAN_ENV = "DESKCORE_CONTEXT_LIBRARIAN"
CONTEXT_MEMO_TTL_SEC = 600.0
CONTEXT_SHOWN_TTL_SEC = 12 * 3600.0
CONTEXT_LINE_TTL_SEC = 12 * 3600.0          # borrow_lessons 那一次用多久以前读到的卡(同一场 open_project 读的那份)
# 这一天(北京日)之前, 给馆员的那一行只给没接 TV 的项目(W-62 的窗口到 2027-02-07, D-188)
CONTEXT_LIBRARIAN_ALL_FROM = "2027-02-08"
_ctx_memo: dict[str, tuple[float, dict | None]] = {}          # 写作台项目 id → (读到的时刻 monotonic, 卡的状态 | None)
_ctx_shown: dict[str, tuple[float, dict]] = {}                # 写作台项目 id → (时刻, {v, level}): 最近那次简报里的卡
_ctx_lock = threading.Lock()
_ctx_missing_warned = {"warned": False}


def _switch_on(name: str, default: str = "1") -> bool:
    return (os.environ.get(name) or default).strip().lower() not in ("0", "false", "off", "no")


def context_card_on() -> bool:
    """卡进简报的开关, **默认关**(12-02): 影子试跑期间卡照样整理、负责人先过目, 设 =1 部署一次才进简报。"""
    return _switch_on(CONTEXT_CARD_ENV, "0")


def context_librarian_on() -> bool:
    """给馆员那一行的开关, **默认关**(见上面那段: 前提是 TV 的成熟度计划 #4(别的客户的卡只给结构, D-191)已经上线)。"""
    return _switch_on(CONTEXT_LIBRARIAN_ENV, "0")


def _ctx_state_of(cur: dict, pid: str) -> dict | None:
    ready, opened, failed = cur.get("ready"), cur.get("open"), cur.get("failed")
    if ready is not None:
        card = ready.get("card")
        # 出处要是这一版资料里的原文(materials 只在这里用, 不进备忘、不进日志)
        problems = context.validate(card, materials=ready.get("materials"))
        status = "invalid" if problems else "ready"
        if problems:
            logger.warning("project context v%s is invalid, not rendered (project=%s): %s", ready.get("version"), pid,
                           ",".join(problems[:8]))
        return {"status": status, "v": ready.get("version"), "card": None if problems else card,
                "ready_at": ready.get("ready_at"), "open": (opened or {}).get("status")}
    if opened is not None:
        return {"status": opened.get("status"), "v": None, "card": None, "open": opened.get("status")}
    if failed is not None:
        return {"status": "failed", "v": None, "card": None}
    return None


def _ctx_read(client, pid: str) -> dict | None:
    """读一次库: 这个项目现在的卡是什么状态。None = 一版都没有(或者表还没建)。读挂了回 ``{"status": "unavailable"}``。
    **不抛**: 读回来的东西怎么都理不清, 就当这一版不合格(invalid), 不让它把简报弄挂。"""
    try:
        cur = store.current_context(client, pid)
    except Exception as exc:                            # noqa: BLE001 — 卡是附加的, 读不到简报照给
        if store.context_table_missing(exc):
            if not _ctx_missing_warned["warned"]:
                _ctx_missing_warned["warned"] = True
                logger.warning("project_context 表还没建(migrations/024_project_context.sql 没跑): 简报不带项目背景卡, "
                               "和以前一样; 跑了之后最多十分钟自动用上")
            return None
        logger.warning("project context read failed (project=%s): %s", pid, type(exc).__name__)
        return {"status": "unavailable"}
    try:
        return _ctx_state_of(cur, pid)
    except Exception as exc:                            # noqa: BLE001 — 见 docstring
        logger.warning("project context row unusable, treated as invalid (project=%s): %s", pid, type(exc).__name__)
        return {"status": "invalid", "v": None, "card": None}


def _ctx_state(client, project_id) -> dict | None:
    """这个项目卡的状态(进程里记 CONTEXT_MEMO_TTL_SEC)。读挂了(unavailable)不记, 下一次再读。"""
    pid = str(project_id or "").strip()
    if not pid:
        return None
    now = time.monotonic()
    with _ctx_lock:
        hit = _ctx_memo.get(pid)
        if hit is not None and now - hit[0] < CONTEXT_MEMO_TTL_SEC:
            return hit[1]
    state = _ctx_read(client, pid)
    if state is None or state.get("status") != "unavailable":
        with _ctx_lock:
            _ctx_memo[pid] = (time.monotonic(), state)
    return state


def _ctx_brief_block(client, project: dict, project_rule_count: int, *, user_id=None) -> tuple[str, dict | None]:
    """简报里那段卡和 counts.context。(渲染好的卡 | "", counts.context | None)。开关关着 / 一版都没有 → ("", None)。
    顺手记下(或清掉)这一场简报带的是哪一版、哪一档, 给存档那一行指标(_ctx_meta)。"""
    pid = str(project.get("id") or "")
    text, counts = "", None
    state = cardprefs.personal(client, pid, user_id, _ctx_state(client, pid)) if context_card_on() else None
    if state:
        level = context.level_for(project_rule_count)
        if state.get("status") == "ready":
            text = cardprefs.render(state, level) or ""
        counts = {"status": state.get("status"), "v": state.get("v"), "level": level if text else None}
    with _ctx_lock:
        if text:
            _ctx_shown[pid] = (time.monotonic(), {"v": state.get("v"), "level": counts["level"]})
        else:
            _ctx_shown.pop(pid, None)                   # 这一场没带卡: 存档指标里不能还挂着上一场的
    return text, counts


# comments_for 带卡上的策略方向和红线(2026-12-11, docs/deskcore.md §3.55): 运营面板传的方向文件整理进卡以后, 评论也照它写。
# 同 DESKCORE_CONTEXT_CARD 一个开关; 算项目的配置, 不是要比的那一臂(§3.47(二) 对简报里那张卡的口径), 哪一天都一样给。
# 只拿 direction 和红线两样, 不改 context.py(三省六部那边有一份按字节钉住的拷贝)。
COMMENT_CARD_NOTE = ("项目背景卡里的策略方向和红线：评论一样要守；和 hard_rules、comment_rules、style、用户这次说的不一样时，"
                     "以它们为准；卡上没写的别编")
COMMENT_CARD_RED_LINES_MAX = context.RED_LINES_MAX


def _one_line(value) -> str:
    return " ".join(str(value or "").split())


def _ctx_comment_block(client, pid, *, user_id=None) -> dict | None:
    """comments_for 回包里的 ``project_card``: 开关开着、这个项目有一版整理好(合格)的卡时, ``{version, direction, red_lines,
    note}``; ``red_lines`` 是「不能说的 → 换成」(没有换成就只写不能说的), 最多 COMMENT_CARD_RED_LINES_MAX 条。方向和红线都
    空、别的状态、开关关着 → None。读卡走 _ctx_state(10 分钟备忘、验过卡、不抛)。**不抛**: 出了意外只记异常类型、回 None,
    不能碰写评论。"""
    if not context_card_on():
        return None
    try:
        state = cardprefs.personal(client, pid, user_id, _ctx_state(client, pid))
        card = (state or {}).get("card")
        if not state or state.get("status") != "ready" or not isinstance(card, dict):
            return None
        reds = []
        for r in card.get("red_lines") or []:
            if not isinstance(r, dict) or not _one_line(r.get("rule")):
                continue
            rule, instead = _one_line(r.get("rule")), _one_line(r.get("instead"))
            reds.append(f"{rule} → {instead}" if instead else rule)
            if len(reds) >= COMMENT_CARD_RED_LINES_MAX:
                break
        direction = _one_line(card.get("direction"))
        if not direction and not reds:
            return None
        return {"version": state.get("v"), "direction": direction, "red_lines": reds, "note": COMMENT_CARD_NOTE}
    except Exception as exc:                            # noqa: BLE001 — 只是少一块参考, 不能碰写评论
        logger.warning("comments_for project card skipped (%s)", type(exc).__name__)
        return None


def _ctx_meta(project_id) -> dict | None:
    """存档那一行指标里的 context 块: 这个项目 12 小时里最近那次简报里带的卡 {v, level}。最近那次没带卡 / 没开过 /
    进程重启过 → None。"""
    with _ctx_lock:
        hit = _ctx_shown.get(str(project_id or ""))
    if hit is None or time.monotonic() - hit[0] > CONTEXT_SHOWN_TTL_SEC:
        return None
    return dict(hit[1])


def _ctx_line_wanted(project: dict) -> bool:
    return (context_card_on() and context_librarian_on()
            and not (project.get("system_prompt") or "").strip() and bool(project.get("id")))


def _ctx_unmapped_only(now: datetime | None = None) -> bool:
    """今天(北京日)是不是还在「只给没接 TV 的项目」那一段(CONTEXT_LIBRARIAN_ALL_FROM 之前)。"""
    return (now or _utcnow()).astimezone(_CN_TZ).date().isoformat() < CONTEXT_LIBRARIAN_ALL_FROM


def _ctx_memo_card(pid: str, max_age: float) -> dict | None:
    """备忘里这个项目卡的状态(不读库); 比 ``max_age`` 秒还旧的不算。"""
    with _ctx_lock:
        hit = _ctx_memo.get(pid)
    if hit is None or time.monotonic() - hit[0] >= max_age:
        return None
    return hit[1]


def _ctx_line_card(project: dict) -> dict | None:
    """馆员那一行给得出来时, 这一行要用的卡的状态(备忘里 CONTEXT_LINE_TTL_SEC 以内读到的、合格的、品类不是「其他」的);
    给不出 → None。不读库。"""
    if not _ctx_line_wanted(project):
        return None
    state = _ctx_memo_card(str(project.get("id")), CONTEXT_LINE_TTL_SEC)
    if not state or state.get("status") != "ready" or context.librarian_line(state.get("card")) is None:
        return None
    return state


def _ctx_line_needs_mapping(project: dict, now: datetime | None = None) -> bool:
    """W-62 开关关着时, open_project 借卡那一层要不要为馆员那一行读一次接没接 TV: 这一行给得出来、还在「只给没接 TV 的」
    那一段。**不抛**(出了意外就是不读, 那一行也就不给)。"""
    try:
        return _ctx_unmapped_only(now) and _ctx_line_card(project) is not None
    except Exception as exc:                            # noqa: BLE001 — 只是少那一行
        logger.debug("context line mapping check skipped (%s)", type(exc).__name__)
        return False


def _ctx_mapping_from_memo(project_id) -> bool | None:
    """W-62 那份备忘(_project_tv_ids_memo)里这个项目接没接 TV: 接了 True、一行都没有 False、没有 / 过期了 None。
    不读库, 也不投后台那一读(borrow_lessons 在 W-62 开关关着时用; 见上面那段)。"""
    pid = str(project_id or "").strip()
    with _project_tv_ids_lock:
        hit = _project_tv_ids_memo.get(pid)
    if hit is None or time.monotonic() - hit[0] >= _PROJECT_TV_IDS_TTL_SEC:
        return None
    return bool(hit[1])


def _ctx_librarian_line(project: dict, *, mapped: bool | None, now: datetime | None = None) -> str | None:
    """发给馆员的那一行(见上面那段)。不碰库: 卡用 CONTEXT_LINE_TTL_SEC 里最近读到的那份。还在「只给没接 TV 的」那一段时
    (``now`` 是借卡那一层定组的那一刻), 只在 ``mapped`` 是 False 时给 —— ``mapped`` 是借卡那一层拿到的答案(W-62 开关开着时
    就是定组用的那一个); 接了 TV(True)、不知道(None)都不给。**不抛**。"""
    try:
        state = _ctx_line_card(project)
        if state is None:
            return None
        if _ctx_unmapped_only(now) and mapped is not False:
            return None                                 # 不知道 / 接了 TV: 不给
        return context.librarian_line(state.get("card"))
    except Exception as exc:                            # noqa: BLE001
        logger.debug("context librarian line skipped (%s)", type(exc).__name__)
        return None


# open_project 回包放不放得下 full 卡(复审 r2 12-01)。卡用哪一档原来只看项目规则有几条(≥ 10 条用精简版), 可规则少的新项目
# 回包并不短: 借到的经验卡一张就上千字, 生产里一个一条规则都没有的项目头一天的 open_project 回包就有 7.5k~8.7k 字(calllog 的
# 紧凑 JSON), 再加一张 full 卡(约 1.2k)就过了 DSH 的 8192 —— 会话快满时 DSH 只留头 4096 + 尾 1024, 中间那一段(p1、正反案例、
# 中间几张经验卡)写手模型整段看不见。所以 open_project 的回包拼完之后(tools 层: edit_digest / skill_update / desk_first 都加上了)
# 按线上的样子量一次: FastMCP 把工具结果写成 indent=2 的 JSON(mcp 的 func_metadata 用 pydantic_core.to_json(..., indent=2)),
# 比 calllog 量的紧凑 JSON 长约 6%。带的是 full 卡、量出来超过 CONTEXT_FULL_REPLY_MAX 就换成精简版(装到 900 字, 必带的
# 是品类人群、前 3 条事实和全部红线)。7800 和 DISTILL_RESULT_BUDGET_CHARS 同一个账: 8192 留 392 字给 FastMCP 的外壳和
# 量法的细差(json.dumps 和 pydantic 的)。精简版不再往下换: 不带卡的回包本来就过了 8192 的, 卡在头 4096 里照样看得见。
CONTEXT_FULL_REPLY_MAX = 7800


def _reply_wire_chars(out) -> int | None:
    """回包按线上的样子(indent=2 的 JSON, 非 ASCII 原样)有多少字。量不出来回 None。"""
    try:
        return len(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    except Exception:                                   # noqa: BLE001
        return None


def fit_context_card(out, *, client=None, user_id=None):
    """open_project 的回包拼完之后调(tools 层, 见 CONTEXT_FULL_REPLY_MAX 那段): 简报里带的是 full 卡、整个回包按线上的样子量
    超过 CONTEXT_FULL_REPLY_MAX, 就把 stable 末尾那段卡换成精简版, counts.context.level 和存档那一行指标(_ctx_shown)跟着改成
    compact。卡从进程里的备忘重新渲染(简报那一步读的那份); 备忘里的已经不是这一版(并发的另一次刚读到新的一版)、渲染出来和
    stable 末尾对不上, 就不换。别的情形(没带卡、带的是精简版、量得下、量不出来)原样回。**不抛**: 出了意外就是不换。"""
    try:
        counts = out.get("counts") if isinstance(out, dict) else None
        ctx = counts.get("context") if isinstance(counts, dict) else None
        if not isinstance(ctx, dict) or ctx.get("status") != "ready" or ctx.get("level") != context.FULL:
            return out
        size = _reply_wire_chars(out)
        if size is None or size <= CONTEXT_FULL_REPLY_MAX:
            return out
        pid = str(out.get("project_id") or "").strip()
        state = _ctx_memo_card(pid, CONTEXT_LINE_TTL_SEC)
        if not state or state.get("status") != "ready" or state.get("v") != ctx.get("v"):
            logger.info("context card kept full: memo moved on (project=%s reply=%d)", pid, size)
            return out
        state = cardprefs.personal(client, pid, user_id, state)
        full = cardprefs.render(state, context.FULL)
        compact = cardprefs.render(state, context.COMPACT)
        stable = out.get("stable")
        if not (full and compact and isinstance(stable, str) and stable.endswith(full)):
            logger.info("context card kept full: stable does not end with it (project=%s reply=%d)", pid, size)
            return out
        out["stable"] = stable[:len(stable) - len(full)] + compact
        ctx["level"] = context.COMPACT
        with _ctx_lock:
            hit = _ctx_shown.get(pid)
            if hit is not None and hit[1].get("v") == ctx.get("v"):
                _ctx_shown[pid] = (hit[0], {**hit[1], "level": context.COMPACT})
        logger.info("context card compacted to fit the reply (project=%s v=%s reply=%d>%d)", pid, ctx.get("v"), size,
                    CONTEXT_FULL_REPLY_MAX)
    except Exception as exc:                            # noqa: BLE001 — 换不了就照 full 给, 不能碰简报
        logger.debug("context card fit skipped (%s)", type(exc).__name__)
    return out


# project_context 工具(§3.47)回给写手模型的几句。资料原文从不进回包和日志。
CONTEXT_STORED_NOTE = "资料收到{n}字，背景卡几分钟后整理好，以后打开这个项目会带上；这一场照你贴的资料写。"
CONTEXT_DUPLICATE_NOTE = "这一段之前已经收到过了（在第{v}版里），不用再贴；这一场照你贴的资料写。"
CONTEXT_NOT_STORED_NOTE = "资料这次没存上（{why}），这一场照你贴的资料写，不影响写稿；{then}"
CONTEXT_READ_NOTES = {
    "none": ("这个项目还没有背景卡。用户手上有这个项目的 brief、产品资料或策略方向的话，原样贴进来交给 project_context"
             "（带 materials）；没有就照常写。"),
    "pending": "资料收到了，背景卡还在排队整理（一般几分钟）；这一场照用户贴的资料写。",
    "building": "资料收到了，背景卡正在整理（一般几分钟）；这一场照用户贴的资料写。",
    "ready": ("这是写作台对这个项目知道的（背景卡第{v}版）。用户问起就把 card 原样给他看；哪里不对请他说清楚：以后都要守的"
              "记成规则（record_rule），资料本身变了就把新资料原样交给 project_context。"),
    "failed": "背景卡这次没整理成（已记下，负责人会看）；照常写，用户手上的资料照样可以贴进来。",
    "invalid": "背景卡这一版没通过检查，简报里不带它（已记下，负责人会看）；照常写。",
    "unavailable": "这次读不到背景卡（已记下）；照常写。",
}
CONTEXT_UPDATING_TAIL = "新的一版正在整理，整理好之后以新的为准。"
# 新开的一版放不下上一版的全部资料, 丢了最早带过来的几段(store.insert_context_part 的 dropped; 复审 12-01: 原来不说)
CONTEXT_DROPPED_TAIL = ("另外：一版最多 4 段、40000 字，上一版资料里最早的 {n} 段这一版没带上，新卡不会再用到它们。"
                        "里面有以后都要守的（比如客户的禁用说法），请用户点出来记成规则（record_rule）；还要用的资料让用户挑出来再贴一次。")
# 只给了策略方向、没有资料(复审 12-01: 原来走成「读卡」, 方向悄悄丢了): 方向本身就是用户给的原文, 当一段资料存, 同时记进 direction
CONTEXT_DIRECTION_ONLY_NOTE = "策略方向收到{n}字，背景卡几分钟后按它重新整理，以后打开这个项目会带上；这一场照用户说的方向写。"
# 同一份资料带着新的策略方向再交一次(复审 r2 12-01: 原来回「不用再贴」, 方向悄悄丢了): 资料不再存, 方向记下(store 回执的
# new_direction)
CONTEXT_DUPLICATE_DIRECTION_NOTE = ("这一段资料之前已经收到过了，不用再贴；这次给的策略方向（{n}字）记下了，背景卡几分钟后按它重新整理，"
                                    "以后打开这个项目会带上；这一场照用户说的方向写。")
# 卡进简报的开关还关着(影子试跑, 12-02): 资料照存, 回给写手的那句话照实说卡要过一阵才带
CONTEXT_TRIAL_TAIL = "（背景卡还在试运行：整理好之后负责人先过目，过一阵才会带进简报。）"


def project_context(client, project_id: str, *, materials: str = "", direction: str = "",
                    user_id: str | None = None, team_id: str | None = None) -> dict:
    """project_context 工具的身体(§3.47)。带 ``materials``: 存一段资料(store.insert_context_part), 回收到几个字、第几段、
    状态和一句给写手的话(为了放下这一段丢了上一版最早的几段时, 多一个 ``dropped_parts`` 并在那句话里说清楚); 只带
    ``direction``: 方向本身当一段资料存、同时记进 direction(不悄悄丢); 资料是重复的、方向是新的: 资料不再存, 方向记下
    (status queued, ``duplicate`` 和 ``direction_chars``; 复审 r2 12-01); 都不带: 读这个项目现在的卡(不走备忘, 现读), 回状态、
    版本、给人看的全文(show ≤ 4000 字)和资料没写的那几样。归属照常校验。资料原文只进库; 回包和日志里只有数。

    异常: ``store.ContextInputError`` 原样上抛(工具层映成 400)。存不上的两种 —— 表还没建、同一个项目几次撞上 —— 回
    ``status: not_stored`` 并说清楚(写手照常写); 别的故障照常抛。"""
    project = assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    pid = project.get("id") or project_id
    text = (materials or "").strip()
    direction_only = not text and bool((direction or "").strip())
    if direction_only:
        text = direction.strip()                        # 只给了方向: 它也是用户的原文, 当一段资料存(见常量那段)
    if text:
        try:
            r = store.insert_context_part(client, pid, text, direction=direction or "", source="tool",
                                          hints=priors.context_category_hint(project))
        except store.ContextBusy:
            return {"status": "not_stored", "received_chars": len(text),
                    "note": CONTEXT_NOT_STORED_NOTE.format(why="同一个项目这会儿有几次在存", then="过一会儿原样再交一次")}
        except store.ContextInputError:
            raise
        except Exception as exc:                        # noqa: BLE001
            if not store.context_table_missing(exc):
                raise
            logger.warning("project_context: 表还没建(migrations/024 没跑), 这段资料没存 (project=%s chars=%d)",
                           pid, len(text))
            return {"status": "not_stored", "received_chars": len(text),
                    "note": CONTEXT_NOT_STORED_NOTE.format(why="写作台这边还没准备好", then="已记下，不用重试")}
        if r.get("duplicate") and not r.get("new_direction"):
            return {"status": "duplicate", "duplicate": True, "received_chars": r["received_chars"],
                    "version": r.get("version"), "note": CONTEXT_DUPLICATE_NOTE.format(v=r.get("version"))}
        if r.get("new_direction"):
            note = CONTEXT_DUPLICATE_DIRECTION_NOTE.format(n=len(direction.strip()))
        else:
            note = (CONTEXT_DIRECTION_ONLY_NOTE if direction_only else CONTEXT_STORED_NOTE).format(n=r["received_chars"])
        out = {"status": "queued", "received_chars": r["received_chars"], "part": r["part"], "version": r.get("version"),
               "note": note}
        if r.get("new_direction"):
            out["duplicate"] = True                     # 资料是重复的(没再存), 存下的是方向
            out["direction_chars"] = len(direction.strip())
        if r.get("dropped"):
            out["dropped_parts"] = r["dropped"]
            out["note"] += CONTEXT_DROPPED_TAIL.format(n=r["dropped"])
        if not context_card_on():
            out["note"] += CONTEXT_TRIAL_TAIL
        return out

    try:
        cur = store.current_context(client, pid)
    except Exception as exc:                            # noqa: BLE001 — 读卡是附加的
        logger.warning("project_context read failed (project=%s): %s", pid, type(exc).__name__)
        return {"status": "unavailable", "version": None, "card": None, "gaps": [],
                "note": CONTEXT_READ_NOTES["unavailable"]}
    ready, opened, failed = cur.get("ready"), cur.get("open"), cur.get("failed")
    out: dict = {"status": "none", "version": None, "card": None, "gaps": []}
    if ready is not None:
        card = ready.get("card")
        out["version"] = ready.get("version")
        # 和简报同一个口径: 出处要是这一版资料里的原文; 校验和渲染都不抛, 怪卡就是 invalid
        shown = context.render(card, context.SHOW, version=ready.get("version"), built_at=ready.get("ready_at"),
                               materials=ready.get("materials"))
        if shown and context_card_on() and user_id:
            state = cardprefs.personal(client, pid, user_id, _ctx_state_of(cur, pid))
            if state.get("personalized"):
                card = state["card"]
                shown = cardprefs.render(state, context.SHOW)
        if shown:
            out["status"] = "ready"
            out["card"] = shown
            out["gaps"] = [g for g in (card.get("gaps") or []) if isinstance(g, str)]
        else:
            out["status"] = "invalid"
    elif opened is not None:
        out["status"] = opened.get("status") or "pending"
    elif failed is not None:
        out["status"] = "failed"
    note = CONTEXT_READ_NOTES.get(out["status"], CONTEXT_READ_NOTES["unavailable"]).format(v=out["version"])
    if ready is not None and opened is not None:
        note += CONTEXT_UPDATING_TAIL
    out["note"] = note
    return out


def _brief_lane_rules_ctx(client, project: dict, project_id: str, user_id, effective_team):
    """路 1(合规必达): shared_memories(失败必抛) + 个人调校笔记 + 背景卡。"""
    hard, soft = store.shared_memories(client, project_id, user_id, team_id=effective_team)
    # 团队硬约束排在个人硬约束前面(不丢不裁, 全部进 P0)
    hard = sorted(hard, key=lambda m: 0 if store.row_layer(m) == "team" else 1)
    # 项目背景卡用哪一档看项目自己的规则有几条(硬的软的都算, 过滤和封顶之前): ≥ 10 条用精简版(context.level_for)
    project_rule_count = sum(1 for m in (hard + soft) if isinstance(m, dict) and m.get("scope") != "global")
    shared_calib = (project.get("calibration_notes") or "").strip()
    # strict=False: 简报里这份笔记只是参考, 读不到就不带它接着出简报(和 021 之前一样), 不让一次读超时挡住开写
    my_calib, _ = (store.get_user_calibration(client, project_id, user_id, strict=False)
                   if user_id else ("", None))
    my_calib = styleprefs.for_notes(my_calib)           # 「评论：」开头的几条只管评论, comments_for 带(§3.68)
    ctx_text, ctx_counts = _ctx_brief_block(client, project, project_rule_count, user_id=user_id)
    # D-232 W3: 近 14 天已真实存稿 >= 2 批仍没有 ready 背景卡 → counts.context 标 nudge_ops(只给后台/规定页看,
    # 不在写手写稿中途打断)。只在卡不是 ready 时多读一次 batches; 读不到 / 出任何错都不影响简报。
    if context_card_on() and (not ctx_counts or ctx_counts.get("status") != "ready"):
        try:
            if store.recent_batch_count(client, project_id, days=14) >= 2:
                ctx_counts = {**(ctx_counts or {"status": "none"}), "nudge_ops": True}
        except Exception:                               # noqa: BLE001 — 附带的提醒, 绝不冒泡
            logger.debug("open_project: 近 14 天存稿批次数没读到(project=%s)", project_id, exc_info=True)
    return hard, soft, my_calib, shared_calib, ctx_text, ctx_counts


def _brief_lane_examples(client, project_id: str, user_id, brief: dict):
    """路 2(案例池): 正例按相关性挑 + 反例。"""
    pool = store.labeled_examples(client, project_id, "positive", user_id)
    positives, pos_mode = select_positive_examples(pool, brief, project_id=project_id, user_id=user_id)
    negatives = store.labeled_examples(client, project_id, "negative", user_id, vectors=False)[:MAX_NEGATIVE]
    return pool, positives, pos_mode, negatives


def _brief_lane_history(client, project: dict, project_id: str, user_id):
    """路 3(历史防撞与角度债): 角度债(含 _checked_angle_keys) + 最近标题 + 最近结构。各段照旧各自 fail-open。"""
    pid_now = project.get("id") or project_id
    try:
        debt = store.angle_debt(client, project_id, user_id, ANGLE_DEBT_DAYS, since=ANGLE_DEBT_SINCE,
                                until=_angle_debt_until(),
                                exclude_keys=_checked_angle_keys(client, project_id, user_id, ANGLE_DEBT_DAYS))
    except Exception:
        logger.exception("angle debt lookup failed (project=%s)", project_id)
        debt = {"unconsumed": 0, "since_days": ANGLE_DEBT_DAYS, "last_drawn_at": None}
    try:
        recent = store.recent_titles(client, project_id, published_days=RECENT_TITLES_PUBLISHED_DAYS,
                                     drafted_days=RECENT_TITLES_DRAFTED_DAYS, limit=RECENT_TITLES_MAX,
                                     working=RECENT_TITLES_WORKING)
    except Exception:
        logger.exception("recent titles lookup failed (project=%s)", project_id)
        recent = None
    try:
        cached = priors.cached_profile(pid_now)
        published_shares = (cached or {}).get("fq_shares") or None
        shape = structure.recent_structure(store.recent_structure_answers(
            client, project_id, questions=structure.ASKED, bank_version=structure.BANK_VERSION,
            limit=structure.MAX_DRAFTS), published_shares)
    except Exception:
        logger.exception("recent structure lookup failed (project=%s)", project_id)
        shape = None
    return debt, recent, shape


def _brief_lane_edit_digest(client, project_id: str, user_id, team_id) -> dict:
    """路 4(发布改稿摘要): 原 tools.open_project 里串行跟在后面的 core.edit_digest, 前移并入并行批次。回要并进回包的那一栏。
    权限错误照旧上抛; 其余失败照旧 fail-open 不带这一栏。写手有自己的身份时换成 style_learning(见 open_edit_block); 没有改稿
    等着学、又到了日子的, 换成 rule_tidy(§3.69) —— 都是交付之后要做的事, 一次只给一件。"""
    mine = _personal_identity(user_id, team_id)
    try:
        block = open_edit_block(client, project_id, user_id=user_id, team_id=team_id)
    except PermissionError:
        raise
    except Exception:                                   # noqa: BLE001
        logger.warning("open_project: 改动摘要查不到, 这次不带", exc_info=True)
        return {}
    if block:
        return {"style_learning" if mine else "edit_digest": block}
    block = rule_tidy_block(client, project_id, user_id=user_id, team_id=team_id) if mine else None
    return {"rule_tidy": block} if block else {}


def _read_brief_lanes(client, project: dict, project_id: str, user_id, effective_team, brief: dict,
                      *, team_id=None, want_edit_digest: bool = False):
    """D-232 W1: 4 路本地只读查库并行; 线程池建不起来就退回原来的串行, 语义不变。路 1 的异常照旧上抛。
    ``want_edit_digest``: 由 MCP 工具 open_project 传入(把原来 tools 层的串行 edit_digest 前移并入并行批次);
    直接调 core.build_writing_brief 的其它路径不带这一路, 保持原返回字段不变。"""
    def _all():
        return (
            _brief_lane_rules_ctx(client, project, project_id, user_id, effective_team),
            _brief_lane_examples(client, project_id, user_id, brief),
            _brief_lane_history(client, project, project_id, user_id),
            _brief_lane_edit_digest(client, project_id, user_id, team_id) if want_edit_digest else None,
        )
    try:
        ex = cf.ThreadPoolExecutor(max_workers=4, thread_name_prefix="brief-read")
    except Exception as exc:                            # noqa: BLE001 — 只是没并行, 退回串行
        logger.warning("open_project: 并行查库线程池起不来(%s), 退回串行", type(exc).__name__)
        return _all()
    try:
        try:
            # 每路各带一份调用方 contextvars 的副本(同 _launch_brief_borrow): calllog 的收数 sink 等在线程里照样拿得到,
            # 和退回串行时一样。一份 Context 不能被两个线程同时进入, 所以每路各 copy 一份, 不共用
            f1 = ex.submit(contextvars.copy_context().run,
                           _brief_lane_rules_ctx, client, project, project_id, user_id, effective_team)
            f2 = ex.submit(contextvars.copy_context().run, _brief_lane_examples, client, project_id, user_id, brief)
            f3 = ex.submit(contextvars.copy_context().run, _brief_lane_history, client, project, project_id, user_id)
            f4 = (ex.submit(contextvars.copy_context().run, _brief_lane_edit_digest, client, project_id, user_id, team_id)
                  if want_edit_digest else None)
        except Exception as exc:                        # noqa: BLE001 — submit 失败也退回串行
            logger.warning("open_project: 并行查库投递失败(%s), 退回串行", type(exc).__name__)
            return _all()
        return f1.result(), f2.result(), f3.result(), (f4.result() if f4 is not None else None)
    finally:
        try:
            ex.shutdown(wait=False, cancel_futures=True)
        except TypeError:                               # 老版本 / 测试替身只认 wait
            try:
                ex.shutdown(wait=False)
            except Exception:                           # noqa: BLE001
                pass
        except Exception:                               # noqa: BLE001
            pass


def _launch_brief_borrow(project: dict, brief: dict, *, user_id, started: float, client, exposure_out: list):
    """D-232 W1: 权限闸一过 T=0 在后台线程里进入 _borrow_for_brief_bounded(选卡任务立刻发出, 不再等本地查库)。
    copy_context 保留 calllog 的收数 sink。返回 (future, executor); 起不来返回 (None, None), 调用方退回同步。"""
    try:
        ctx = contextvars.copy_context()
        fut: cf.Future = cf.Future()
        ex = cf.ThreadPoolExecutor(max_workers=1, thread_name_prefix="open-borrow")

        def _run():
            try:
                # 馆员那一行(§3.47)要读一次背景卡状态(和路 1 的 _ctx_brief_block 共用 _ctx_memo 10 分钟备忘):
                # 需要这一行的项目先把状态读进备忘, 下面 _ctx_librarian_line 才拿得到; 不需要的什么都不多读。
                try:
                    if _ctx_line_wanted(project):
                        _ctx_state(client, str(project.get("id") or ""))
                except Exception as exc:            # noqa: BLE001 — 只是少那一行, 不能碰借卡
                    logger.debug("open_project: 借卡前读背景卡状态失败(%s)", type(exc).__name__)
                res = _borrow_for_brief_bounded(project, brief, user_id=user_id, started=started,
                                                client=client, _exposure_out=exposure_out)
            except BaseException as exc:                # noqa: BLE001 — _borrow_for_brief_bounded 承诺不抛, 兜底也要叫醒等的人
                try:
                    fut.set_exception(exc)
                except Exception:                       # noqa: BLE001
                    pass
            else:
                try:
                    fut.set_result(res)
                except Exception:                       # noqa: BLE001
                    pass
        try:
            ex.submit(ctx.run, _run)
        except Exception:
            ex.shutdown(wait=False)
            return None, None
        return fut, ex
    except Exception as exc:                            # noqa: BLE001 — 起不来就同步, 不能拖垮简报
        logger.warning("open_project: 借卡后台线程起不来(%s), 这次同步借", type(exc).__name__)
        return None, None


_BRIEF_INLINE_EDIT = contextvars.ContextVar("aw_brief_inline_edit", default=False)


def build_writing_brief(client, project_id: str, *, user_id: str | None = None,
                        team_id: str | None = None,
                        brief: dict | None = None) -> dict:
    """一次拿全写作上下文 —— 治「一个项目 5 个提示词要点 5 次」。

    分层【直接复用 memory.build_layered_system_prompt】, 只在调用前把
    calibration_notes 拼成「项目共享基线 + 我的个人叠加」两段 —— 这是 deskcore
    唯一改动的语义(隔离口径: 团队层共享 + 个人层私有)。

    D-232 W1: 过权限闸后 T=0 就在后台起选卡(_launch_brief_borrow, 只等 OPEN_PROJECT_BORROW_SEC=1.5s), 同时本地 4 路
    只读查库并行(_read_brief_lanes); 规则版本算出来后补进曝光记录(_patch_exposure_rules)。串行顺序、返回字段不变。
    """
    brief = brief or {}
    # 整次 open_project 的回包目标从这里算起(OPEN_PROJECT_RESPONSE_BUDGET_SEC): 下面借卡只拿剩下的那段, 见 _brief_borrow_budget
    started = time.monotonic()
    effective_team = _effective_team(user_id, team_id)
    # 归属校验 + 取项目行一次搞定 —— 这里本来就要 db.get_project, 所以 COR-015
    # 的校验在这条路径上【不多发一次查询】。
    project = assert_project_access(client, project_id, user_id=user_id, team_id=team_id)

    # T=0: 借卡抢跑(后台选卡不等本地查库); 曝光记录稍后补这一场的规则版本
    borrow_exposure: list = []
    borrow_fut, borrow_ex = _launch_brief_borrow(project, brief, user_id=user_id, started=started,
                                                 client=client, exposure_out=borrow_exposure)

    inline_edit_digest = bool(_BRIEF_INLINE_EDIT.get())
    try:
        lanes = _read_brief_lanes(client, project, project_id, user_id, effective_team, brief, team_id=team_id,
                                  want_edit_digest=inline_edit_digest)
    except BaseException:
        if borrow_ex is not None:
            try:
                borrow_ex.shutdown(wait=False, cancel_futures=True)
            except Exception:                           # noqa: BLE001
                pass
        raise
    (hard, soft, my_calib, shared_calib, ctx_text, ctx_counts), \
        (pool, positives, pos_mode, negatives), (debt, recent, shape), digest = lanes
    calib_parts = []
    if shared_calib:
        calib_parts.append(f"[项目共享基线]\n{shared_calib}")
    if my_calib:
        multi_writer = bool(effective_team and user_id and str(effective_team) != str(user_id))
        if multi_writer:
            calib_parts.append(
                "[个人调校笔记 —— 仅属于当前写手，从你自己的手动改稿里提炼；与团队项目基线冲突时，合规硬约束以团队为准，个人表达以本节为准]\n"
                + my_calib)
        else:
            # 团队共用一个身份(2026-10-30 复审): 这份调校笔记是这个项目上大家共用的, 不是哪位写手私有的
            calib_parts.append("[调校笔记 —— 从这个项目的手动改稿里提炼, 写这个项目的人共用这一份; 与项目基线冲突时以本节为准]\n"
                               + my_calib)
    calibration = "\n\n".join(calib_parts)

    # 战术后缀: app.py 的队列/快速生成两条路径都调 get_tactic_prompt_suffix 并
    # 把它作为独立一层注入(app.py:1066 / 3131 / 4857)。deskcore 不带的话, 项目
    # 配好的战术专属写作指令会【静默丢失】—— 传了 tactic 名却只影响正例排序。
    # (codex review P1)
    import projects as proj_module   # 纯函数; CI 的 import 图冒烟已覆盖该模块
    tactic_name = (brief.get("tactic") or "").strip()
    tactic_suffix = ""
    if tactic_name:
        tactic_suffix = proj_module.get_tactic_prompt_suffix(project, tactic_name) or ""

    # ⚠️ tactics 必须解码再返回。db.create_project 和战术设置页都是用
    # json.dumps 存的, PostgREST 原样带回一个【JSON 字符串】而不是 list ——
    # 直接透传的话, MCP 调用方拿到的 tactics 是一坨字符串, 想枚举有哪些战术
    # 只能自己猜着 json.loads。用 projects 里那个同款解析器
    # (get_tactic_prompt_suffix 内部就是它), 口径保持一处。(codex review)
    tactics = proj_module._parse_json_field(project.get("tactics"), []) or []

    # ── soft 规则: 方向闸 + 相关性过滤 + 封顶(为什么、什么顺序见 select_soft_rules 上面那段); hard 全量保留 ──
    soft_ctx = " ".join(filter(None, [
        brief.get("tactic", ""), brief.get("draft_topic", ""),
        brief.get("key_messages", ""), brief.get("target_audience", ""),
        brief.get("tone", ""), brief.get("extra_instructions", ""),
    ])).strip()
    soft_report: dict = {}
    soft_all = len(soft)
    soft, for_comments = set_comment_rules_apart(project, soft)
    # 方向闸 → 相关性 → 排序封顶: 写在 select_soft_rules 里, 「本项目的规定」那一页算「下一批会不会带上」用的也是它
    direction = detect_direction(project.get("name") or "",
                                 brief.get("tactic") or "")
    soft_cap = soft_rule_cap()
    soft, other_dir, dropped_by_direction = select_soft_rules(soft, direction=direction, soft_ctx=soft_ctx,
                                                              cap=soft_cap, report_sink=soft_report,
                                                              own=_own_id(user_id, effective_team))

    # 贴型(2026-11-03): 带方向的规则注明只管哪种贴的稿 —— 发牌卡上标了贴型的那几篇按卡走, 没标的照原来的口径守
    # (DIRECTION_RULE_TAIL 接在那一层末尾说清楚)。只改给模型看的这一份, 方向闸、相关性、封顶都在上面照旧
    soft_shown, soft_noted = _annotate_direction_rules(soft)
    hard_shown, hard_noted = _annotate_direction_rules(hard)
    # 项目背景卡(§3.47): 接在项目原来的 system_prompt 后面进 stable(注入防护那句之后)。没有卡就是 "", stable 和以前一字不差
    base_prompt = "\n\n".join(x for x in ((project.get("system_prompt") or "").strip(), ctx_text) if x)
    layers = memory.build_layered_system_prompt(
        base_prompt=base_prompt,
        tactic_suffix=tactic_suffix,
        global_memories=[m for m in soft_shown + hard_shown if m.get("scope") == "global"],
        project_memories=[m for m in soft_shown + hard_shown if m.get("scope") != "global"],
        calibration_notes=calibration,
        positive_examples=positives,
        negative_examples=negatives,
    )
    if _mentions_length(hard_shown) and layers.get("p0"):
        layers["p0"] = layers["p0"] + "\n" + LENGTH_RULE_TAIL_HARD
    elif _mentions_length(soft_shown) and layers.get("p1"):
        layers["p1"] = layers["p1"] + "\n\n" + LENGTH_RULE_TAIL
    if hard_noted and layers.get("p0"):
        layers["p0"] = layers["p0"] + "\n" + _direction_rule_tail(hard_noted)
    if soft_noted and layers.get("p1"):
        layers["p1"] = layers["p1"] + "\n\n" + _direction_rule_tail(soft_noted)
    # 方向闸挡掉的那些(复审): 接在 P1 最后, 放在上面那句说明之后 —— 那句「照常守」说的是上面注了【只管…】的, 这一截自己写清
    # 没标贴型的稿不用管
    other_block = _other_direction_block(other_dir, direction)
    if other_block:
        layers["p1"] = (layers["p1"] + "\n\n" + other_block) if layers.get("p1") else other_block
    if for_comments:
        apart = COMMENT_RULES_APART.format(n=len(for_comments))
        layers["p1"] = (layers["p1"] + "\n\n" + apart) if layers.get("p1") else apart
    # 这一场规则的版本(W-62 ②, D-188): 硬约束 + 上面过完方向闸、相关性、封顶的软规则 + 另一个方向那一截, 加调校笔记。只有哈希
    # 和数, 随借卡记进这一场的曝光(lesson_exposure.rules)。规则照给, 两组一样; 这里只是记下给的是哪一版。算不出来就不带
    try:
        rules_v = _rules_version(hard, soft, other_dir, calibration) or {}
    except Exception as exc:                            # noqa: BLE001 — 附带的记录, 不能碰简报
        logger.debug("rules version skipped (%s)", type(exc).__name__)
        rules_v = {}

    out = {
        "project_id": project_id,
        "project_name": project.get("name") or "",
        "brand": project.get("brand") or "",
        "stable": layers.get("stable", ""),
        "tactic_layer": layers.get("tactic", ""),
        "p0": layers.get("p0", ""),
        "p1": layers.get("p1", ""),
        "tactics": tactics,
        "counts": {
            "hard_rules": len(hard),
            "soft_rules": len(soft),
            # 说清楚"注入了几条 / 池子里共几条", 否则用户定过的偏好没生效时
            # 完全看不出是被滤掉了还是根本没存进去。
            "soft_rules_pool": soft_all,
            "soft_filter_mode": soft_report.get("soft_filter_mode", "off"),
            "soft_rules_cap_per_scope": soft_cap,
            # 方向闸必须可见。被方向挡掉的规则和"根本没存进去"在写手眼里
            # 长得一模一样, 不回显就没法自查 —— 这套东西的全部意义就是让写手
            # 自己看得见、自己能改。
            "direction": direction or "未判定",
            "soft_dropped_by_direction": len(dropped_by_direction),
            **({"soft_rules_for_comments": len(for_comments)} if for_comments else {}),
            # 挡掉的里面, 给卡上标了另一族贴型的稿看的那几条(P1 末尾那一截; 过了相关性、封了顶)。没有就不带这个键
            **({"soft_rules_for_other_layers": len(other_dir)} if other_block else {}),
            "positive_examples": len(positives),
            "positive_pool": len(pool),
            "negative_examples": len(negatives),
            "has_shared_calibration": bool(shared_calib),
            "has_personal_calibration": bool(my_calib),
            "tactic_suffix_applied": bool(tactic_suffix),
        },
        "positive_selection_mode": pos_mode,
    }
    # 归档的项目照开(2026-10-30, 见 project_archived 上面那段): 简报一样不少, 只多一个机器字段和一句给模型的话 ——
    # 用户点名了就照常写, 模型自己挑的才确认。项目行上面已经取了, 不多查。
    if ctx_counts:
        out["counts"]["context"] = ctx_counts           # {status, v, level}; 一版都没有就不带(见 _ctx_brief_block)
    if project_archived(project):
        out["archived"] = True
        out["archived_note"] = ARCHIVED_NOTE.format(name=project.get("name") or project_id)
        logger.info("open_project: 打开了标成暂时不用的项目 %s「%s」 —— 常有人写的话考虑撤销归档",
                    project_id, project.get("name") or "")

    # ── 飞轮经验卡: 随简报一起借, 不再等模型自己想起来 ──────────────────
    # 2026-09-19 查生产库: 9 月 1-16 日写作台 commit 了 71 批稿子, 馆员缓存里
    # 同期只有 3 次借阅 —— 协议里 open_project / draw_angles 是"必做",
    # borrow_lessons 是"想要真实爆款参照时调", 于是通道 2 (TV → 写作台) 在
    # 每一场对话里都取决于模型愿不愿意多调一个可选工具, 而它 95% 的时候不愿意。
    # 馆员本身是通的(那 3 次各借到 4-5 张卡)。修法不是再劝一遍模型, 而是把
    # 借阅并进必做的那一步: 简报本来就是拿项目行 + 本次 delta 拼的, brief 也
    # 是同一份材料, 多一次 fail-open 的 HTTP 调用(≤ LIBRARIAN_TIMEOUT_SEC)。
    #
    # ⚠️ 这一段的失败**不能**影响简报: P0 已经拿到了, 卡借不到只是少点参考。
    # fetch_flywheel_lessons 本身绝不抛, 但 build_brief / 其它意外仍兜一层 ——
    # 兜住之后照样留痕(status.state=error + WARN 日志), 不吞成看似成功。
    if borrow_fut is None:
        # 后台线程没起来: 退回同步借(此刻 rules_v 已算出来, 直接传)
        borrowed = _borrow_for_brief_bounded(project, brief, user_id=user_id, started=started,
                                             client=client, rules=rules_v)
    else:
        try:
            borrowed = borrow_fut.result()
        except Exception as exc:                        # noqa: BLE001 — _borrow_for_brief_bounded 承诺不抛, 再兜一层
            logger.warning("open_project: 借卡后台任务异常(%s: %s)", type(exc).__name__, exc)
            borrowed = {"lessons": [], "count": 0, "status": librarian_client.BORROW_ERROR, "elapsed_ms": 0,
                        "detail": f"借阅后台任务异常: {type(exc).__name__}: {exc}"[:300],
                        "validated_patterns": [], "flywheel_arm": None}
        finally:
            if borrow_ex is not None:
                borrow_ex.shutdown(wait=False)
    if not isinstance(borrowed, dict):
        borrowed = {"lessons": [], "count": 0, "status": librarian_client.BORROW_ERROR, "elapsed_ms": 0,
                    "detail": "借阅返回形状不对", "validated_patterns": [], "flywheel_arm": None}
    # T=0 起跑的那次借卡当时还没算 rules_v: 到这里借卡已经回包、曝光记录已写下, 把这一场的规则版本补进去
    if borrow_exposure:
        _patch_exposure_rules(borrow_exposure[0], rules_v)
    out["lessons"] = borrowed["lessons"]
    if borrowed.get("paid_boost_note"):
        out["lessons_paid_boost_note"] = borrowed["paid_boost_note"]
    if borrowed.get("external_note"):
        out["lessons_external_note"] = borrowed["external_note"]   # 为什么没有外部参考卡(TV D-189), 用户问起才说
    if borrowed.get("cover_note"):
        out["lessons_cover_note"] = borrowed["cover_note"]     # 借到的几篇帖封面的计数 {text, task}; 返回前挪到最后
    if borrowed.get("validated_patterns"):
        out["validated_patterns"] = borrowed["validated_patterns"]
        out["validated_patterns_usage"] = _patterns_usage_for(project.get("id") or project_id, user_id,
                                                              len(borrowed["validated_patterns"]))
    out["flywheel_arm"] = borrowed.get("flywheel_arm")   # 入库时原样传给 commit_drafts (对照组圈人用)
    out["lessons_status"] = {k: borrowed[k] for k in
                             ("status", "count", "elapsed_ms", "detail")}
    out["counts"]["lessons"] = len(borrowed["lessons"])

    # ── 上一场停在哪: 发了牌还没写的角度 ──────────────────────────────────
    # 2026-09-20 查生产库(TV D-071): 7 天发出去 214 个角度, 只有 20 个销了账;
    # 194 个里 138 个所在的会话连一篇稿都没入库 —— 会话停在发牌之后, 而谁都不知道。
    # deskcore 的 /health 早就在报这个比例, 但那是运维视角、没人天天看; 模型每场都看得见
    # 的地方只有简报。所以把这个项目发了牌还没写的坐标摆在每场对话开头, 让模型优先拿它们写。
    # 2026-10-30 发布收尾: 原来那句是叫模型把这个数说给用户、问「接着写完还是放弃」—— 可那时数出来的大多是 W-38 之前
    # 写完发出去、只是对不回来的牌(见 ANGLE_DEBT_SINCE), 写手每场开头都被问一遍自己做不了主的事。现在只数下限之后的,
    # 话也改成说给模型听的: 用户这次要写的对得上就优先按它们写, 不转告、不问用户。一个团队共用一个身份(同一个 user_id),
    # 所以说「这个项目」, 不说「你抽了」; 也因为共用身份, 一小时以内抽的不数(ANGLE_DEBT_MIN_AGE): 那多半是队友正在写的牌。
    # ⚠️ 和借卡同一条纪律: 这一段的失败绝不能影响简报, 兜住但留痕。
    out["counts"]["angle_debt"] = debt["unconsumed"]
    if debt["unconsumed"]:
        out["angle_debt"] = debt
        shown = debt.get("angles") or []
        # 必须把坐标本身给出去: 新开一场对话时, 上一次 draw_angles 的返回早就不在
        # 上下文里了, 只报个数等于让模型"写完你不知道是哪几个的角度" —— 它只能忽略,
        # 或者再抽一批, 恰好是这条提醒要防的事(codex review on #86)。
        more = debt["unconsumed"] - len(shown)
        out["angle_debt_note"] = _angle_debt_note(debt["since_days"], debt["unconsumed"], debt["last_drawn_at"],
                                                  len(shown), more)

    # ── 最近发出去 / 写过的标题: 这一批要避开的东西(2026-10-20) ──────────────────────
    # 10-20 生产诊断: 稿子批批长得像、篇幅短, 飞书里大半被人重写。模型不知道这个项目上周发了什么、前天写了什么,
    # 每一场都从同一份简报出发, 自然写出同一种标题句式、同一个人设。只给标题(每条 ≤40 字、合计 ≤20 条), 不给正文。
    # ⚠️ 和借卡、角度债同一条纪律: 查不到就不带这一栏, 简报照给。
    if recent and (recent.get("published") or recent.get("drafted") or recent.get("working")):
        out["recent_titles"] = {"published": recent.get("published") or [], "drafted": recent.get("drafted") or []}
        if recent.get("working"):
            out["recent_titles"]["working"] = recent["working"]
        out["recent_titles"]["task"] = RECENT_TITLES_TASK
        # 发出去的标题大多不超过 20 字的项目, 多说一句新标题也写在 20 字以内(见 TITLE_LEN_TAIL 上面那段); 不另查库
        if _titles_run_short(out["recent_titles"]["published"]):
            out["recent_titles"]["task"] += TITLE_LEN_TAIL

    # ── 这个项目现在什么情况(angle cards v2 §3.4) ──────────────────────────────────────────────
    # 只读缓存, 一个请求都不发: 发牌的先验(priors)和写作台近两周的计数都在进程缓存里, 缓存是冷的就在下面投递一次
    # 后台预热, 这一次说 warming —— open_project 一秒都不等它(冷构建最坏要读几千行 TV 的表)。项目块里的已发特征题比例
    # 也顺手给下面的 recent_structure 当底(§3.5)。
    # ⚠️ 同一条纪律: 这一段出什么错都不能影响简报, counts 里记 unavailable。
    pid_now = project.get("id") or project_id
    cached = None
    try:
        cached = priors.cached_profile(pid_now)
        block = project_now.build(cached, project_now.cached_desk(pid_now), name=project.get("name") or "",
                                  goal=opsgoals.cached(pid_now))
        if block:
            out["project_now"] = block
            out["counts"]["project_now"] = "ok"
        else:
            out["counts"]["project_now"] = ("unavailable" if priors.cache_state(pid_now) == "unavailable"
                                            else "warming")
    except Exception:                                   # noqa: BLE001 — 增强项, 绝不冒泡
        logger.exception("project_now failed (project=%s)", project_id)
        out["counts"]["project_now"] = "unavailable"

    # ── 最近的稿子在哪几处都一样(2026-10-20, 问哪几题、怎么算见 deskcore/structure.py) ─────────────────
    # recent_titles 管标题撞词, 管不到骨架: 10-20 查生产库, 有个项目近百篇稿子 86% 第一句是具体事件、82% 标题是问句、
    # 95% 写了已经发生的坏结果, 而它已发笔记里这三样分别只占 45% / 43% / 35%。Jev 给每篇打分时答过的特征题就在
    # TV 账本里, 读回来数一数, 扎堆的几处摆给模型, 让这一批有一半换个写法。只是提醒, 不拦任何东西。
    # ⚠️ 同一条纪律: 账本读不到(Exposed schemas 没有 truth_vault / 本地库)、项目没接 judge、篇数不够, 都是不带这一栏。
    # angle cards v2 §3.5: 和本项目已发笔记的比例相比才算扎堆(已发的本来就七成「具体事件」开头, 稿子七成也是常态);
    # 已发的比例来自上面那份缓存里的项目块, 没有就照原来的口径(标题问句那一题不再报 —— 标题句式归发牌的卡管)。
    if shape:
        out["recent_structure"] = shape

    # ── 交付模板要写手带什么(2026-10-20, deskcore/delivery.py) ──────────────────────────────────────
    # 模板在项目行里(上面已经取了), 不多查。不放进简报的话, 写手第一次 score_drafts 才知道要几个话题、几条评论、
    # 要不要方向, 整批带着 problems 回来再存一次(judge 也再跑一遍)。模板坏了不带这一栏, 简报照给。
    try:
        tpl = delivery.template_of(project)
    except Exception as exc:                            # noqa: BLE001 — 增强项, 绝不冒泡
        logger.warning("open_project: 项目 %s 的交付模板用不了, 简报不带 delivery_requirements(%s)", project_id, exc)
        tpl = None
    if tpl is not None:
        out["delivery_requirements"] = delivery.requirements(tpl)

    # ── 规则编译(2026-10-20, D-121): 有没编的规则就在后台补编, 简报一秒都不等它(编一次最坏 6 分钟) ──────────
    # 要不要编由后台线程自己查(按 (规则 id, sha) 比 rule_compiles), 这里不多查一次库; 冷却之内重复打开不起新线程。
    _kick_rule_compile(client, project_id, reason="open_project",
                       user_id=user_id, team_id=effective_team)

    # ── 发牌先验和 project_now 的后台预热(angle cards v2 §4): 只投递不等, 接下来那次 draw_angles 多半直接读到缓存 ──────
    # 放在最后、读完缓存之后: 上面的 project_now 说的是「打开这一刻缓存里有什么」, 预热不改这一次的回包。
    try:
        priors.warm(client, pid_now, project)
        project_now.warm_desk(client, pid_now)
    except Exception:                                   # noqa: BLE001 — warm 本身不抛, 这里再兜一层
        logger.exception("angle priors warm failed (project=%s)", project_id)
    # 发布前被改了什么(原 tools.open_project 的串行调用, D-232 W1 前移进路 4 并行): 有才带
    out.update(digest or {})
    if inline_edit_digest:
        out["_inline_edit_digest_done"] = True          # tools.open_project 认这个私有标记, 摘掉后不再串行查第二次
    # 封面那一栏放在回包的最后(客户端裁大结果时留的是头和尾, 见 covernote.move_last); 没有这一栏时什么都不动
    # 为什么没有外部参考卡那一句也放到尾巴上(倒数第二, 封面那一栏最后): 理由同 covernote.move_last —— DSH 把大的工具结果
    # 裁成头 4096 + 尾 1024 个字符, 放在 lessons 后面就落在最先丢的中间(11-30 复审)
    covernote.move_last(out, "lessons_external_note")
    return covernote.move_last(out, "lessons_cover_note")


# ══════════════════════════════════════════════════════════════════════
# 发牌
# ══════════════════════════════════════════════════════════════════════


# ── 一批之内的散布(2026-10-20) ─────────────────────────────────────────────────
# 原来是洗牌后的笛卡尔积直接取前 n 个没避重的 —— 跨批次不重复有台账管, 同一批之内什么都不管: 一批 5 篇里两篇
# 撞同一种内容形式、同一种标题句式是常事(各 8 个值, 5 篇的内容形式全不撞只有约 1/5, 形式和句式都不撞不到 5%)。
# 10-20 生产诊断: 稿子批批长得像, 而同一批里体裁和标题句式撞车就是"长得像"最直接的一层。
#
# 做法是贪心重排, 不换抽法: 按洗好的顺序往下找, 优先内容形式和标题句式都还没用过的, 其次有一个没用过的, 再次
# 随便; 同档里情绪杠杆没用过的优先。某一维 8 个值都用过一轮就清空重来(第 9、10 篇各开新一轮, 所以 n=10 时
# 同一种形式最多两篇)。仍然随机(先后来自洗牌), 同 seed 结果不变。
#
# ⚠️ RPC 路径上这只是【排序】: 被避重挡掉的那几个由 RPC 跳过, 后面补上的那个是照"前面那个也用了"排的,
# 所以近期用得多的项目偶尔会多撞一个。不为此多读一次台账 —— 选择必须留在 RPC 的事务里(并发发牌不撞车靠它)。
# 重排的长度和每一步往下看的候选数都封顶(codex review on aw#112): draw_angles 的 n 没有上限, 一次要几百上千个时
# 不封顶是 O(n × 候选数) 的纯 Python 扫描, 能把服务卡住。一批实际是 5~20 篇, 前 240 个、每步看 600 个足够错开。
_SPREAD_HEAD_MAX = 240
_SPREAD_SCAN = 600
_SPREAD_DIMS = (("content_format", len(vocab.CONTENT_FORMATS)),
                ("title_structure", len(vocab.TITLE_STRUCTURES)),
                ("emotional_lever", len(vocab.EMOTIONAL_LEVERS)))


def _spread_order(candidates: list[dict], n: int) -> list[dict]:
    """把前 ``3n + 24`` 个按"一批之内尽量不撞"重排, 后面的原序接上。只排前面一段: RPC 只会取到前 n 个加上
    被避重跳过的那几个, 全量贪心是 O(候选²), 白花。"""
    rest = list(candidates)
    head = min(len(rest), 3 * max(n, 0) + 24, _SPREAD_HEAD_MAX)
    used = {dim: set() for dim, _ in _SPREAD_DIMS}
    out: list[dict] = []
    while rest and len(out) < head:
        best_i, best = 0, -1
        for i, c in enumerate(rest[:_SPREAD_SCAN]):
            d = c["dims"]
            score = (2 * (d.get("content_format") not in used["content_format"])
                     + 2 * (d.get("title_structure") not in used["title_structure"])
                     + (d.get("emotional_lever") not in used["emotional_lever"]))
            if score > best:
                best_i, best = i, score
                if score == 5:
                    break
        c = rest.pop(best_i)
        out.append(c)
        for dim, size in _SPREAD_DIMS:
            used[dim].add(c["dims"].get(dim))
            if len(used[dim]) >= size:
                used[dim].clear()
    return out + rest


def _v1_candidates(n: int, rng, *, keep=None) -> list[dict]:
    """v1 的候选表(angle cards v2 之前的发牌; DESK_DRAW_POLICY=v1 和 v2 出错退回时走它): 全组合空间洗牌, 取前
    max(20n, 500) 个, 再按 _spread_order 把前面一段排成一批之内尽量不撞。rng 的消耗次序和抽出来以前完全一样(同 seed 同
    候选表, tests/golden/draw_v1_aceee73.json 钉着)。

    ``keep``: 写手 pin 了维度时只留符合的格子(洗牌之后、截断之前筛, 所以不 pin 时 rng 的消耗一个不差)。"""
    space = [(lev, arc, fmt, st)
             for lev in vocab.EMOTIONAL_LEVERS
             for arc in vocab.HUMAN_TRUTH_ARCHETYPES
             for fmt in vocab.CONTENT_FORMATS
             for st in vocab.TITLE_STRUCTURES]
    rng.shuffle(space)
    if keep is not None:
        space = [c for c in space if keep(c)]

    # 过量供给候选给 RPC —— 它在事务里逐个查避重集、取前 n 个可用的。
    # 20 倍冗余(下限 500)足以覆盖"近期用掉很多"的项目。
    cand_cap = min(len(space), max(n * 20, 500))
    candidates = []
    for lev, arc, fmt, st in space[:cand_cap]:
        dims = {"emotional_lever": lev, "human_truth_archetype": arc,
                "content_format": fmt, "title_structure": st}
        candidates.append({"angle_key": angle_key(dims), "dims": dims})
    # 一批之内错开体裁和标题句式(10-20): RPC 按候选的先后取前 n 个可用的, 所以把洗好的候选重排成"前面几个尽量
    # 互不同形", 选择本身还是 RPC 在事务里做。见 _spread_order。
    return _spread_order(candidates, n)


# ── 发牌 v2(angle cards v2 §2.1 / §2.10): 策略开关、夹子、写手点名 ──────────────────────────────────
# DESK_DRAW_POLICY=v1 是总开关(kill switch): 回到原来的洗牌 + _spread_order(候选次序和 aceee73 一字不差), 只换了卡面。
# 默认 v2: 按项目的配比和效果发(drawpolicy), 去重分层; 策略里出任何异常、或者先验整个拿不到(快照也坏了), 这一批退回 v1
# 的发法, 台账记 src "fb"。RPC(deskcore_reserve_angles)的契约一个字不改: 有序、过量供给的候选表, 原子预留, 避重在 RPC 里。
DRAW_POLICY_ENV = "DESK_DRAW_POLICY"
DRAW_N_MAX = 30
DRAW_AVOID_MIN, DRAW_AVOID_MAX = 14, 90
DRAW_PROFILE_BUDGET_S = 2.5
REPEAT_MAX = dp.MAX_REPEAT
DRAW_CLAMPED_NOTE = "一次最多发 {max} 篇的坐标, 这次按 {max} 篇发; 还要就写完这批再发一次。"
# repeat_of 点的 key 还有一张没用掉的牌(review round 2 on aw#140): 不重发, 叫模型直接用原来那张卡
REPEAT_NOT_USED_YET = ("「{key}」这张卡发出去之后还没用过(还没有稿子带着它存档), 不用重写一次: 直接照原来那张卡写"
                       "(卡上的四个维度在这次返回的 dims 里), 查重和存档时带原来那张卡的 angle_key「{key}」就行。"
                       "这次还要别的角度的话, 把它从 repeat_of 里去掉再发一次。")


def draw_policy() -> str:
    """"v1" | "v2"(默认)。只认 v1 这一个值, 别的(没设、拼错)一律 v2 —— 开关是为了退回去, 不是为了多一种发法。"""
    return "v1" if (os.environ.get(DRAW_POLICY_ENV) or "").strip().lower() == "v1" else "v2"


def _weighted_choice(rng, dist: dict, values) -> str:
    """按 dist 的权重从 values 里抽一个(一次 rng.random()); 权重全是 0 就均匀。"""
    vals = list(values)
    ws = [max(float((dist or {}).get(v) or 0.0), 0.0) for v in vals]
    tot = sum(ws)
    if tot <= 0:
        return rng.choice(vals)
    u = rng.random() * tot
    acc = 0.0
    for v, w in zip(vals, ws):
        acc += w
        if u < acc:
            return v
    return vals[-1]


def _draw_error(kind: str, message: str, n: int, **extra) -> dict:
    """pin / repeat_of 不对: 原样回给模型(可选值、项目现在的形式占比), 什么都没写。"""
    return {"error": kind, "message": message, **extra,
            "angles": [], "requested": n, "delivered": 0, "prompt_block": ""}


def _repeat_items(client, project_id: str, repeat_of, n: int) -> tuple[list, dict | None]:
    """repeat_of 校验(§2.9): 至多 3 个、不多于这次要的篇数 n(调用方传夹过之后的 n), 每个都必须是本项目台账里有的
    angle_key, 而且这个项目里已经没有这个 key 没用掉的牌了(还挂着一张就报错, 叫模型直接用原来那张: 再插一行的话存档
    销的是原来那张、重写的那张一直挂着, review round 2 on aw#140)。回 ([(key, 四个维度)], None) 或 ([], 错误)。
    只读台账, 不写。"""
    if not repeat_of:
        return [], None
    keys = [repeat_of] if isinstance(repeat_of, str) else list(repeat_of)
    keys = list(dict.fromkeys(str(k or "").strip() for k in keys if str(k or "").strip()))
    if len(keys) > REPEAT_MAX:
        return [], _draw_error("repeat_of_invalid", f"repeat_of 一次最多 {REPEAT_MAX} 个角度。", n,
                               max=REPEAT_MAX)
    # 点名重写的每一个都占这一批的一篇: 多于 n 时原来照样全写进台账、回包 delivered 比 requested 多(review on aw#140)
    if len(keys) > n:
        return [], _draw_error(
            "repeat_of_invalid",
            f"这次只要 {n} 篇, repeat_of 却点了 {len(keys)} 个角度; 点名重写的不能多于这次要的篇数 —— "
            f"少点几个, 或者把篇数加到 {len(keys)}。", n, max=n)
    items = []
    for k in keys:
        src = store.ledger_repeat_source(client, project_id, k)
        dims = (src or {}).get("dims")
        if not dims or dp.cell_of(dims) is None or angle_key(dp.cell_dims(dp.cell_of(dims))) != k:
            return [], _draw_error(
                "repeat_of_invalid",
                f"「{k}」不是这个项目发过的坐标, 只能点名这个项目自己的 angle_key(原样抄, 不改)。", n, key=k)
        if src.get("open"):
            # 带上那张卡的四个维度: 卡不在模型手边(新开的对话、超过角度债那一周、别人抽的)也能照着写(复审 on aw#140)
            return [], _draw_error("repeat_of_invalid", REPEAT_NOT_USED_YET.format(key=k), n, key=k,
                                   dims=dict(store.public_dims(dims)))
        items.append((k, dims))
    return items, None


def _rebalance_layers(reserved: list[dict], layer_spec, n_rest: int, rep_layers) -> tuple[list[dict], list[dict]]:
    """预留到的牌的贴型对回写手要的篇数(Codex review on aw#141): RPC 跳过被并发抢走的主牌时, 顶上来的备牌 / 尾巴带的是
    它自己槽位的贴型, 「各几篇」会走样(drawpolicy.rebalance_layers)。只有 {贴型: 篇数} 会走样: 一个贴型、没点名的原样回,
    一步都不走(不碰台账、不碰 rng)。

    回 (新的 reserved, 改了贴型的那几张)。改了的换成新的 dict(dims、_draw 都是新的, 不改 RPC 回来的那一份); 没改的原样。"""
    if not isinstance(layer_spec, dict) or not reserved:
        return reserved, []
    got = [dp.layer_of(r.get("dims")) for r in reserved]
    fixed = dp.rebalance_layers(got, dp.slot_layers(layer_spec, n_rest, rep_layers))
    out: list[dict] = []
    moved: list[dict] = []
    for r, old, new in zip(reserved, got, fixed):
        if new == old:
            out.append(r)
            continue
        dims = dict(r.get("dims") or {})
        d = dict(dims.get("_draw") or {})
        if new:
            d["ly"] = new
        else:
            d.pop("ly", None)
        dims["_draw"] = d
        r2 = {**r, "dims": dims}
        out.append(r2)
        moved.append(r2)
    if moved:
        logger.info("draw_angles: %d 张牌的贴型对回了写手要的篇数(RPC 顶上来的牌带的是别的槽位的贴型)", len(moved))
    return out, moved


def draw_angles(client, project_id: str, n: int, *, avoid_days: int = 30,
                user_id: str | None = None, team_id: str | None = None, seed: int | None = None,
                perpetual_bias: bool = False, pin: dict | None = None,
                repeat_of: list[str] | None = None, layer=None) -> dict:
    """发 n 张互不重复、且避开台账的创作坐标, 写入台账(angle cards v2 §2.1)。

    这是 generator._assign_slot_coordinates 的复活版。当年移除(generator.py 里
    「Removed; the helpers (_assign_slot_coordinates, ...」那段注释)的理由是通用角度池跟项目自己的 role 设定打架 ——
    LLM 会锁定更具体的平台标签、把项目的 role 降级成"风格提示"。修法照注释里
    留的那条路: **切入角度优先用项目自己的 custom_roles**, 没配才用通用池。

    v2 的一次发牌: 归属校验 → 夹 n(1–30)和 avoid_days(14–90)→ 校验写手点名(pin / repeat_of, 不对就报错、什么都
    不写)→ 先验(priors.get_profile, 至多等 2.5 秒, 从不抛)→ 现读台账(store.ledger_window, 读不到就只靠 RPC 挡
    exact key)→ 点名重写的几张走非原子的 record_draw → 槽位计划 → 候选表 → RPC 预留(不变)→ 把预留到的 key 对回
    候选的元数据、补每张卡的附加项(浓度 / 时效 / 词感 / 切入角度 / 判据)→ 去掉 _draw → 渲染。

    贴型(2026-11-03): ``layer`` 是写手说的「写 N 篇 X 贴」—— 一个贴型(每篇都是它)或 {贴型: 篇数}(其余不标), pin 里写的
    「方向」也归进这里(drawpolicy.split_pin_layer)。写错了报 layer_invalid、什么都不写。标了的牌台账 _draw.ly 记代号, 卡上
    多一行说这是哪种贴, 参考帖按贴型先挑一档; 不进 angle_key、不进去重。没点名就一个字不变(rng 的消耗也一样)。

    运营指标(2026-12-31, opsgoals.py): 运营给这个项目定了要几篇精品贴、还没写够、写手又没说写哪种贴时, 自动排几张精品贴(每批
    最多三分之一), 其余不标; batch_note 末尾说还差几篇。写手说了就照写手的({"精品贴": 0} = 这批不要)。没定指标的一个字不变。
    """
    # 归属校验放在 n<=0 的早返回【之前】: 每个项目级入口都以这一行开头, 才能在
    # CI 里用一条断言把"有没有漏掉某个工具"验死。代价是 n=0 时多一次查询,
    # 而 n=0 本来就是退化调用。(审计 COR-015)
    project = assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    if n <= 0:
        return {"angles": [], "requested": 0, "delivered": 0}
    clamped = n > DRAW_N_MAX
    n = min(int(n), DRAW_N_MAX)
    avoid_days = min(max(int(avoid_days or 30), DRAW_AVOID_MIN), DRAW_AVOID_MAX)

    custom = project.get("custom_roles") or []
    if isinstance(custom, str):
        try:
            custom = json.loads(custom)
        except (ValueError, TypeError):
            custom = []
    angles_pool = ([{"id": r.get("id", ""), "name": r.get("name", ""),
                     "brief": (r.get("prompt_suffix") or "").strip()}
                    for r in custom] if custom else vocab.default_angles())
    pool_source = "project.custom_roles" if custom else "generator.CREATIVE_ROLES_POOL"

    rng = random.Random(seed) if seed is not None else random.Random()
    policy = draw_policy()
    pid = project.get("id") or project_id

    # ── 写手点名(§2.9): 全部校验完再动手 —— 有一样不对就报错, 台账一行不写 ──────────────────────────────
    # 贴型先校: pin 里的「方向」归进 layer(不当维度), 两处都写了而说的不一样就报错
    pin, pin_layer = dp.split_pin_layer(pin)
    writer_said = layer not in (None, "", {}) or pin_layer is not None
    refused = dp.refused_layers(layer) | dp.refused_layers(pin_layer)       # 「这批不要 X 贴」
    layer_spec, err = dp.normalize_layer(layer, n)
    if err is None and pin_layer is not None:
        pin_spec, err = dp.normalize_layer(pin_layer, n)
        if err is None and layer_spec is not None and pin_spec != layer_spec:
            err = {"error": "layer_invalid", "value": pin_layer,
                   "message": "layer 和 pin 里的「方向」说的不一样, 只留一处再发一次。",
                   "allowed": [vocab.LAYER_NAME[c] for c in vocab.LAYERS]}
        layer_spec = layer_spec if layer_spec is not None else pin_spec
    if err:
        return _draw_error(err.pop("error"), err.pop("message"), n, **err)
    reps, err = _repeat_items(client, project_id, repeat_of, n)
    if err:
        return err
    pin_n, err = dp.normalize_pin(pin) if pin else (None, None)
    # v2 的先验在这里读(pin 报错时要给项目现在的形式占比); v1 是总开关, 不碰 TV, 只看进程缓存里有没有现成的
    profile = (priors.get_profile(client, project, budget_s=DRAW_PROFILE_BUDGET_S) if policy == "v2"
               else priors.cached_profile(pid))
    if err:
        _p, err = dp.normalize_pin(pin, profile)
        return _draw_error(err.pop("error"), err.pop("message"), n, **err)

    arm = flywheel_arm(pid, user_id)
    fallback = policy == "v2" and (bool((profile or {}).get("error")) or (profile or {}).get("ps") == "uniform")
    if fallback:
        logger.warning("draw_angles: 先验整个拿不到(%s), 这一批按 v1 发(src=fb, project=%s)",
                       (profile or {}).get("error") or "快照也读不到", project_id)
    # 批次号: v2 从 rng 里取; v1 / fb 不能动 rng(候选次序要和原来一字不差), 取 rng 当前状态的哈希 —— 同 seed 同批次号,
    # 生产里 rng 不设 seed, 状态是随机的, 批次号也就是随机的
    batch = (dp.new_batch_id(rng) if policy == "v2" and not fallback
             else hashlib.sha256(repr(rng.getstate()).encode()).hexdigest()[:12])

    # 运营定的精品贴还差几篇(没定的项目是 None, 不读库)。要在下面插点名重写那几行【之前】数: 那几张后面排贴型、写末尾那句时
    # 还要抵一次, 插完再数就抵了两遍(Codex review on aw#250)
    with opsgoals.turn(pid):                             # 数、排、占上连着做; 没有指标的项目不排队
        goal = opsgoals.current(client, pid)

        # ── 点名重写的几张: 原样四个维度再发一行, 故意绕过 L0 / L1(§2.9), 走非原子的 record_draw ──────────────────
        rep_cards = dp.repeat_candidates(reps, batch_id=batch, profile=profile, extra={"fa": arm},
                                         layer=layer_spec if isinstance(layer_spec, str) else None,
                                         refused=refused)
        if policy == "v1":
            for c in rep_cards:
                c["dims"]["_draw"]["pol"] = "v1"
        if rep_cards:
            store.record_draw(client, project_id, rep_cards, user_id)
        n_rest = max(n - len(rep_cards), 0)
        rep_layers = [dp.layer_of(c["dims"]) for c in rep_cards]

        # ── 运营定了要几篇精品贴、还没写够: 写手没说写哪种贴, 就替他排几张(opsgoals.py) ─────────────────────────────
        if goal and not writer_said:
            auto = opsgoals.auto_count(goal, n_rest)
            layer_spec = {opsgoals.LAYER: auto} if auto else None

        # ── 候选表 ────────────────────────────────────────────────────────────────────────────────────
        plan = meta = None
        candidates: list[dict] = []
        if n_rest and policy == "v2" and not fallback:
            try:
                rows = store.ledger_window(client, project_id, max(30, avoid_days))
                if rows is None:
                    logger.warning("draw_angles: 台账读不到, 这一批只靠 RPC 挡 exact key(dd=rpc_only, project=%s)",
                                   project_id)
                state = dp.ledger_state(rows, avoid_days=avoid_days)
                plan = dp.slot_plan(n_rest, profile, rng, pin=pin_n)
                if layer_spec is not None:                  # 贴型按槽位先后标, 不用 rng(没点名时这一步整个不走)
                    for s_, ly in zip(plan["slots"], dp.slot_layers(layer_spec, len(plan["slots"]), rep_layers)):
                        if ly:
                            s_["ly"] = ly
                seed_cells = [dp.cell_of(c["dims"]) for c in rep_cards]
                candidates, meta = dp.build_candidates(profile, state, plan, rng, pin=pin_n, seed_cells=seed_cells,
                                                       batch_id=batch, extra={"fa": arm})
            except Exception:                               # noqa: BLE001 — 策略出错不能拦发牌
                logger.exception("draw_angles: v2 策略出错, 这一批按 v1 发(src=fb, project=%s)", project_id)
                fallback, plan, meta, candidates = True, None, None, []
        v1_path = policy == "v1" or fallback
        if n_rest and v1_path:
            keep = None
            if pin_n:
                want = {dp.DIMS4.index(d): v for d, v in pin_n.items()}
                keep = lambda cell: all(cell[i] == v for i, v in want.items())     # noqa: E731
            candidates = _v1_candidates(n_rest, rng, keep=keep)
            tag = {"v": 2, "pol": policy, "src": "fb" if fallback else "v1", "b": batch, "fa": arm}
            if pin_n:
                tag["pin"] = [d for d in dp.DIMS4 if d in pin_n]
            candidates = [{"angle_key": c["angle_key"], "dims": {**c["dims"], "_draw": dict(tag)}} for c in candidates]
            if layer_spec is not None:
                # 贴型: 前 n_rest 张按槽位先后标(RPC 按先后取), 后面的只在整批同一个贴型时带 —— 不动 rng、不动候选次序
                lys = dp.slot_layers(layer_spec, n_rest, rep_layers)
                tail_ly = dp.common_layer(lys)
                for i, c in enumerate(candidates):
                    ly = lys[i] if i < n_rest else tail_ly
                    if ly:
                        c["dims"]["_draw"]["ly"] = ly

        # ── 预留: RPC 照旧 ─────────────────────────────────────────────────────────────────────────────
        reserved = store.reserve_angles(client, project_id, candidates, n_rest, user_id, avoid_days) if n_rest else []
        atomic = reserved is not None
        if not atomic:
            # RPC 不在(迁移没跑)。降级到旧的"读-挑-插"三步, 并明确告知不是原子的。
            logger.warning("draw_angles: 本次发牌不是原子的(deskcore_reserve_angles RPC 不存在, migrations/001 "
                           "可能没跑, project=%s)", project_id)
            avoid = store.recent_angle_keys(client, project_id, avoid_days)
            fresh = [c for c in candidates if c["angle_key"] not in avoid]
            # v1: 先去掉避重的再重排一次(这条路上知道哪些被挡, 错开得比 RPC 那条路还准); v2 的候选次序本身就是槽位次序
            reserved = (_spread_order(fresh, n_rest) if v1_path else fresh)[:n_rest]
            # 贴型先对回写手要的篇数再插: 插进去的行就是对的(没点名「各几篇」时一步都不走)
            reserved, _moved = _rebalance_layers(reserved, layer_spec, n_rest, rep_layers)
            store.record_draw(client, project_id, reserved, user_id)
        else:
            # RPC 已经插了行: 贴型对过的那几张, 台账上那一行跟着改(改不成只记 warning, 卡面照样用对过的贴型)
            reserved, moved = _rebalance_layers(reserved, layer_spec, n_rest, rep_layers)
            for r in moved:
                store.relabel_draw_layer(client, project_id, r["angle_key"], batch, r["dims"])

    # ── 每张卡的附加项(§2.8: 每种来源同一条规矩) ──────────────────────────────────────────────────────
    # v1 / fb 照原来的随机抽(rng 的消耗次序不变); v2 的浓度、时效按项目自己的配比抽(向全局收缩), 抽到「通用」而没开
    # perpetual_bias 就是「不要求」(空列表, 卡上不写那一行) —— 只有开了 perpetual_bias 才是排他的「通用」。
    v2_extras = (profile or {}).get("extras") if not v1_path else None
    by_key = (meta or {}).get("by_key") or {}
    tilt = rng.choice(vocab.WORD_TILTS)  # 词感是"今天的心情", 全批一致

    # ⚠️ 角度池要洗牌, 不能每次都从 0 号开始取。
    # 原来是 angles_pool[len(picked) % len(angles_pool)] —— 每次发牌都从头数,
    # 于是【每批要的篇数少于角度数时, 后面的角度永远轮不到】: 6 个角度、每次
    # 只发 3 篇, 那就永远只用前 3 个, 另外 3 个一次都不会出现。其他维度都随机
    # 了, 唯独这一维退化成常量, 而这正是"跨批次别老写同样切入"要治的东西。
    # 用本次请求的 rng 洗牌: seed 相同则结果可复现(draw 支持 seed 参数)。
    # 切入角度和来源无关(试新牌和普通牌一样轮): 按预留到的先后轮, 不看是哪种来源。
    # (codex review)
    angle_order = list(angles_pool)
    rng.shuffle(angle_order)

    picked: list[dict] = []
    for r in list(rep_cards) + list(reserved):
        # 回给模型的 dims 只有四个主维度: _draw 记账块(RPC 原样存、原样回)不跟着进 angles[].dims 和 prompt_block ——
        # 见 store.public_dims
        dims = store.public_dims(r["dims"]) or {}
        lev = dims.get("emotional_lever", "")
        angle = angle_order[len(picked) % len(angle_order)]
        if v2_extras is None:
            trends = ([vocab.TREND_EXCLUSIVE] if perpetual_bias
                      else vocab.normalize_trends([rng.choice(vocab.TREND_DEPENDENCIES)]))
            intensity = rng.choice(vocab.EMOTIONAL_INTENSITIES)
        else:
            trend = _weighted_choice(rng, v2_extras.get("trend_dependencies"), vocab.TREND_DEPENDENCIES)
            trends = ([vocab.TREND_EXCLUSIVE] if perpetual_bias
                      else [] if trend == vocab.TREND_EXCLUSIVE else vocab.normalize_trends([trend]))
            intensity = _weighted_choice(rng, v2_extras.get("emotional_intensity"), vocab.EMOTIONAL_INTENSITIES)
        card = {
            "slot": len(picked) + 1,
            "angle_key": r["angle_key"],
            "dims": dims,
            "emotional_valence": vocab.valence_of(lev),
            "emotional_intensity": intensity,
            "trend_dependencies": trends,
            "word_tilt": tilt,
            "angle_name": angle.get("name") or angle.get("id") or "",
            "angle_brief": angle.get("brief") or "",
            "boundary_rule": vocab.boundary_rule_text(lev),
        }
        draw_meta = (r["dims"].get("_draw") if isinstance(r.get("dims"), dict) else None) or {}
        ref = None
        if draw_meta.get("src") == "rep":
            ref = {"kind": "repeat", "of": draw_meta.get("of") or r["angle_key"]}
        elif (by_key.get(r["angle_key"]) or {}).get("reference"):
            ref = dict(by_key[r["angle_key"]]["reference"])
        # 卡面上真有参考行才带(复审): 说不出结构的参考(特征题没读到 / 开头是「其他」、是非题都不是「是」)卡上没有那一行,
        # 带着 reference 的话 batch_note 会说「参照了…的结构」, 写手听到的和卡上的对不上。发牌那边已经不挑这种参考帖
        # (drawpolicy.describable), 这里再挡一道。
        if ref and _reference_line(ref):
            card["reference"] = ref
        ly = dp.layer_of(r.get("dims"))
        if ly:
            card["layer"] = vocab.LAYER_NAME[ly]          # 卡面那一行(render_angles_block); 没点名贴型就没有这个键
        if not v1_path:
            ev = project_now.card_evidence(profile, dims)
            if ev:
                card["evidence"] = ev
        picked.append(card)

    if len(picked) < n:
        logger.warning("angle space exhausted (project=%s): asked %d got %d",
                       project_id, n, len(picked))

    if policy == "v1":
        status = project_now.STATUS_V1
        pol = {"name": "v1", "batch": batch}
    elif fallback:
        status = project_now.STATUS_DEGRADED
        pol = {"name": "v1", "fallback": True, "batch": batch}
    else:
        status = project_now.status_line(profile, plan)
        pol = {"name": "v2", "stage": (profile or {}).get("stage"), "prior": (profile or {}).get("ps"),
               "prior_age_min": (profile or {}).get("prior_age_min"), "batch": batch}
    notes = []
    if clamped:
        notes.append(DRAW_CLAMPED_NOTE.format(max=DRAW_N_MAX))
    if len(picked) < n:
        notes.append(project_now.SHORT_NOTE)
    return {
        "angles": picked,
        "requested": n,
        "delivered": len(picked),
        "prompt_block": render_angles_block(picked, status=status),
        "angle_pool_source": pool_source,
        "atomic_reservation": atomic,
        "combination_space": vocab.combination_space(),
        "note": " ".join(notes),
        # 念给写手的只说后果; RPC / 迁移号在上面 atomic 判定那里记日志
        "warning": ("" if atomic else
                    "这次发牌没能锁住角度: 队友同时发牌时可能抽到同一组。已记下, 不用你做什么。"),
        "project_status": status,
        # 写手说了这批不要精品贴({"精品贴": 0})的, 不再提还差几篇
        "batch_note": project_now.batch_note(picked, pin=pin_n,
                                             goal=None if opsgoals.LAYER in refused else goal),
        "policy": pol,
    }


# ── 卡面(angle cards v2 §3.1 / §3.2) ─────────────────────────────────────────────────────────────
# 一个渲染函数画每一张卡, 它看不到这张卡是哪种来源抽出来的(没有来源参数, angles 里也不带来源): 试新牌和普通牌值一样,
# 画出来就一字不差(盲法, §0)。括号里的依据只看值在本项目近 60 天的占比(project_now.card_evidence, 发牌时算好放进
# angles[].evidence); 参考行只有外部参考 / 起量帖 / 点名重写这三种牌有(angles[].reference)。
# 协议(98–104 行)要的几样一字不改: 头一行、「第i篇 [angle_key=…]」、四个维度名、「↳ 判据」、「写完能说出每篇用的是哪一组」、
# 最后那行 angle_key 原样复制的话。原来那句「以上坐标为硬约束……说不出就是没按坐标写」换成下面的 ANGLES_FOOTER。
ANGLES_HEADER = "【本批次每篇的创作坐标（必须按编号对应，不得互换）】"
ANGLES_FOOTER = ("每篇按分到的这一组写，不互换编号：内容形式和标题句式照卡写；情绪杠杆和人性原型是这一篇的方向，用自己的话"
                 "写出来，卡上的分类名、判据里的说法都不要搬进标题和正文。写完能说出每篇用的是哪一组。")
ANGLES_KEY_LINE = ("每篇方括号里的 angle_key 原样复制进这一篇查重（check_drafts）和存档（score_drafts）时的 angle_key，"
                   "不要自己编号、缩写或改写；它只是给写作台记账用的，不写进标题和正文。")
REPEAT_LINE = "这一篇是写手点名要再写一次的角度：角度照旧，内容要新，查重照常。"


def _glossed(value: str, plain: dict) -> str:
    gloss = plain.get(value)
    return f"{value}——{gloss}" if gloss else str(value)


def _bracket(text: str | None) -> str:
    return f"（{text}）" if text else ""


def _days_ago_text(d) -> str:
    try:
        d = max(int(d), 0)
    except (TypeError, ValueError):
        return ""
    if d < 14:
        return f"{d}天前发"
    if d < 60:
        return f"约{round(d / 7)}周前发"
    return f"约{round(d / 30)}个月前发"


def _per_day_text(v) -> str:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return ""
    return "每天不到1条评论" if v < 1 else f"每天约{int(round(v))}条评论"


_structure_bits = vocab.structure_bits          # 发牌那一道筛(drawpolicy.describable)读同一份


def _reference_line(ref: dict | None) -> str | None:
    """参考行(只有 e / h / 点名重写的牌有)。只说结构, 不给参考帖的标题和正文。说不出任何结构回 None —— 这时
    draw_angles 也不给这张牌带 reference(batch_note 只数卡面上真有参考行的)。

    外部参考的尾巴是「不提那篇帖子里的品牌」, 不是「不提任何品牌」(复审): 外部卡的内容形式照项目配额发, 也会分到
    场景植入这种产品向的形式, 那一篇本来就要点本项目的品牌名(协议「为什么要分方向」那一段: 产品向正文直接点品牌名)。"""
    if not isinstance(ref, dict):
        return None
    kind = ref.get("kind")
    if kind == "repeat":
        return REPEAT_LINE
    if kind == "external":
        when = "，".join(x for x in (_days_ago_text(ref.get("posted_days_ago")),
                                    _per_day_text(ref.get("comments_per_day"))) if x)
        bits = []
        if ref.get("title_structure"):
            bits.append(f"标题是{ref['title_structure']}")
        bits += _structure_bits(ref.get("desc"), external=True)
        if not bits:
            return None
        head = "同品类别家近期起量的一篇" + (f"，{when}" if when else "")
        return f"参考结构（{head}）：{'；'.join(bits)}。只借结构，不抄内容，不提那篇帖子里的品牌。"
    if kind == "hit":
        bits = _structure_bits(ref.get("desc"), external=False)
        if not bits:
            return None
        who = ("本项目近三周评论数排在同类帖前一成的一篇" if ref.get("own")
               else "同品牌上一期评论数排在同类帖前一成的一篇")
        age = ref.get("age_days")
        head = who + (f"，发出{int(age)}天" if isinstance(age, (int, float)) else "")
        return f"参考结构（{head}）：{'；'.join(bits)}。只借结构，不抄说法。"
    return None


def render_angles_block(angles: list[dict], status: str | None = None) -> str:
    """渲染成可直接贴进 prompt 的坐标块(§3.1)。``status`` 是 project_status(块的第二行); 不给就没有那一行。

    每张卡: 「第i篇 [angle_key=…]：」, 然后四个维度各一行(名字照协议, 值后面一句大白话, 括号里是本项目的占比依据),
    易混杠杆的「↳ 判据」(去掉了标志词那一截), 切入角度, 要求时效的才有时效那一行, 有参考的才有参考行。
    没有来源参数: 看不到、也不看这张牌是怎么抽出来的。

    每篇那一行带上完整的 angle_key(2026-10-30 发布收尾): 模型贴进提示词、照着写的是这个块, 原来块里没有 key, 查重 /
    存档时它就自己编一个 —— 10-26 SPX 带上来的 key 长 7 / 8 / 53 位, 一个都销不了账。key 和 angles[].angle_key
    是同一个, 原样印出来, 不截短。

    贴型(2026-11-03): 卡上有 ``layer``(写手点名的「产品贴」等)才在「第i篇」下面加一行 vocab.LAYER_LINE; 没有就一个字不变。
    同样只看卡上的值。
    """
    if not angles:
        return ""
    lines = [ANGLES_HEADER]
    if status:
        lines.append(f"本项目现在：{status}")
    lines.append("")
    for a in angles:
        d = a["dims"]
        ev = a.get("evidence") or {}
        lev = d.get("emotional_lever", "")
        intensity = vocab.INTENSITY_PLAIN.get(a.get("emotional_intensity"), a.get("emotional_intensity") or "")
        ly = vocab.layer_code(a.get("layer"))
        lines.append(f"第{a['slot']}篇 [angle_key={a['angle_key']}]：")
        if ly:
            # 贴型(2026-11-03): 写手点名了才有这一行; 流量贴 / 提问贴的卡上「直给推荐」「场景植入」换一句不叫人硬插产品的话,
            # 精品贴的卡上「直给推荐」换一句不叫人喊推荐的话(2026-12-31)
            lines.append(f"  · {vocab.LAYER_LINE[ly]}")
        plain_f = {**vocab.PLAIN_FORMAT, **{"traffic": vocab.PLAIN_FORMAT_TRAFFIC, "premium": vocab.PLAIN_FORMAT_PREMIUM}
                   .get(vocab.LAYER_FAMILY.get(ly or ""), {})}
        lines.append(f"  · 内容形式：{_glossed(d.get('content_format', ''), plain_f)}"
                     f"{_bracket(ev.get('content_format'))}")
        lines.append(f"  · 标题句式：{_glossed(d.get('title_structure', ''), vocab.PLAIN_TITLE)}"
                     f"{_bracket(ev.get('title_structure'))}")
        lines.append(f"  · 情绪杠杆：{_glossed(lev, vocab.PLAIN_LEVER)}"
                     f"{_bracket(f'浓度：{intensity}' if intensity else '')}")
        if a.get("boundary_rule"):
            lines.append(f"    ↳ 判据：{a['boundary_rule']}")
        lines.append(f"  · 人性原型：{d.get('human_truth_archetype', '')}{_bracket(ev.get('human_truth_archetype'))}")
        name, brief = a.get("angle_name") or "", a.get("angle_brief") or ""
        lines.append(f"  · 切入角度：{name}——{brief}" if brief else f"  · 切入角度：{name}")
        # ⚠️ 时效依赖必须渲进来。它是发牌时抽的(perpetual_bias=True 时强制抽
        # 排他值「通用」), 但这个块才是文档让人贴进 prompt 的东西 —— 不渲染
        # 的话模型根本收不到, perpetual_bias 这个开关等于没接线, 除非调用方
        # 自己去翻原始 angles。(codex review)  v2 抽到「通用」而没开 perpetual_bias 时列表是空的, 这一行就不出现。
        trends = a.get("trend_dependencies") or []
        if trends:
            note = ("（排他值：全篇不得出现任何时事、节日、平台事件、流行词等"
                    "时效元素）" if vocab.TREND_EXCLUSIVE in trends else "")
            shown = [f"{t}（{vocab.PLAIN_TREND[t]}）" if t in vocab.PLAIN_TREND else t for t in trends]
            lines.append(f"    ↳ 时效依赖：{'、'.join(shown)}{note}")
        ref_line = _reference_line(a.get("reference"))
        if ref_line:
            lines.append(f"    ↳ {ref_line}")
    lines.append("")
    lines.append(f"全批词感（可参考）：{angles[0].get('word_tilt', '')}")
    lines.append(ANGLES_FOOTER)
    lines.append(ANGLES_KEY_LINE)
    return "\n".join(lines)


# ══════════════════════════════════════════════════════════════════════
# 查重硬闸
# ══════════════════════════════════════════════════════════════════════


class HistHit(NamedTuple):
    """一篇草稿与历史比对的**逐信号**最佳命中。

    每一路各记各的 —— 各路的最佳命中可能来自不同的历史稿, 混在一起报会让人
    对着一条根本没引发拒绝的稿子去改(codex review 记过这一条)。
    ``*_title`` 为 None 表示这一路没有命中(不是"命中了一条空标题")。
    """
    sim: float
    sim_title: str | None
    jac: float
    j_title: str | None
    open_exact: bool
    open_title: str | None
    contain: float                 # 审计 COR-014
    contain_title: str | None
    contain_sample: int            # 有效样本量, 低于阈值时这一路不发言


def _history_probe(client, project_id: str, o_hashes: list[str],
                   grams: list[set], new_vecs, *, own: dict[int, list[dict]] | None = None,
                   revising: set[int] | None = None):
    """返回 ``(probe, hist_size, hist_with_vec, hist_untitled, hist_truncated)``。

    ``hist_truncated`` 是个数(2026-10-30 复审): 0 = 比全了; 大于 0 = 有比对只拿到了最近的这么多条历史(Python 路径是整批;
    下推路径只会是改稿那几篇排除旧版重比时, 见 _without_own_versions —— 新稿在拉不全时不重比, 不会因为它报)。
    ``probe(i)`` → ``HistHit`` —— 第 i 篇草稿与【历史】比对的四路最佳命中。
    ``hist_untitled`` 是空标题、也没有向量的历史条数: 它们永远算不出标题向量, 不算"缺"
    (见 store.fingerprint_stats 的说明), 由 _gate 从缺向量的数里减掉。

    两条实现共用这一个形状:

      A. 下推路径(审计 SUP-002 / ROB-004 / ROB-011, 需要 migrations/004)
         整个比对在库里做完, 只回每篇一行结果。原来是把 4000 行 × 768 维拉进
         Python 逐对算 —— 百 MB 传输 + 三千万次乘加 + 占满线程池。

      B. Python 路径(migrations/004 没跑时)
         与下推前完全一致, 包括 4000 条的上限和 history_truncated 的警告。

    ⚠️ 只有"RPC 不存在"才降级到 B。查重是 deskcore 唯一不 fail-open 的路径,
    其它异常(权限 / 库故障)一律冒泡。

    ``own``: 每篇不比的行(这一次被替换的旧 item 的指纹, 见 _gate / _gate_revisions)。A 路径这一次查询排除不了, 交给
    _without_own_versions 补; B 路径本来就把历史拉回来了, 直接跳过那几行。``revising`` 见 _gate。
    """
    # ⚠️ ``embed_texts`` 是**逐位对齐**的, 但某一位可能是 None —— 那条稿子没有
    # 可嵌入的标题(空标题)。所以判据必须是"这一位有没有向量", 不能只判
    # "这一批有没有向量、下标越没越界"。
    #
    # 2026-08-26 这里真崩过一次: 判据写成 `new_vecs and i < len(new_vecs)`,
    # 于是空标题那一位的 None 掉进 `for x in None`, 整个 check_drafts 回 500。
    # 起因是同一天把 embed_texts 从"整批全有或全无"改成了逐位可空(那个改动本身
    # 是对的 —— 一条空标题不该拖垮整批), 而**这个调用点没跟上新契约**。
    # 当时的回归夹具是 `lambda ts: [[0.1]] * len(ts)`, 永远不产生 None, 所以
    # 测试套一片绿 —— 假件比真实情况"整齐", 测出来的绿就是假的。
    def _vec_literal(i: int) -> Optional[str]:
        v = new_vecs[i] if new_vecs and i < len(new_vecs) else None
        return f"[{','.join(repr(float(x)) for x in v)}]" if v else None

    payload = [
        {
            "opening_hash": o_hashes[i] or None,
            "ngram_hashes": sorted(grams[i]),
            # 这一条算不出向量时传 null, 库里那一路直接跳过。
            "title_embedding": _vec_literal(i),
            # ⚠️ 必须带上模型名: 库里那一路要用它把**别的模型产的**历史向量
            # 排除掉。跨模型算余弦出来的数是垃圾且【不报错】—— 不带的话
            # migrations/008 之后的函数会退回"比全部非空向量"的老行为, 而
            # 老行为正是 #65 P1 说的那个洞。(codex review · #65 P1)
            #
            # 没有向量的那条不写模型名 —— 写了也没意义, 而且会让"这条比过没有"
            # 从回执里看不出来。
            "embedding_model": (dedup.EMBEDDING_MODEL
                                if _vec_literal(i) else None),
        }
        for i in range(len(o_hashes))
    ]
    # 阈值只在 fingerprint.py 里定义一处 —— SQL 里的 DEFAULT 只是兜底。
    rows = store.check_drafts_sql(client, project_id, payload,   # 故意让异常冒泡
                                  contain_min_sample=fp.CONTAIN_MIN_SAMPLE)
    if rows is not None:
        by_idx = {int(r.get("idx", -1)): r for r in rows}
        # ⚠️ 回执必须每篇一行。少一行就意味着那一篇【根本没比过】, 而下面
        # 取不到时会退化成全 0 信号 → 直接判 pass。查重是硬闸, 这种"静默放行"
        # 正是它最不能有的失败模式, 宁可整个调用报错。
        missing = [i for i in range(len(payload)) if i not in by_idx]
        if missing:
            raise RuntimeError(
                f"deskcore_check_drafts 回执缺 {len(missing)}/{len(payload)} 篇"
                f"(idx={missing[:5]}) —— 拒绝按'没撞车'放行")
        # 口径是"有【本模型】向量的条数" —— 见 store.fingerprint_stats 的说明。
        total, with_vec, untitled = store.fingerprint_stats(client, project_id,
                                                            dedup.EMBEDDING_MODEL)
        # 老版 RPC(只跑过 migrations/004)回不出包含度三列。写手那边只听到「这一路没查成」(见 _gate),
        # 到底是哪个迁移没跑只在这里说一次。
        if rows and any("c_sample" not in r for r in rows):
            logger.warning("deskcore_check_drafts 回执没有包含度三列(project=%s): 库里只跑了 migrations/004、"
                           "没跑 005, 短稿照搬长稿这一路在 check 这一关不发言 —— 跑 migrations/005 修好",
                           project_id)

        def _probe(i: int) -> HistHit:
            r = by_idx.get(i) or {}
            # NUMERIC 在 PostgREST 上可能回数字也可能回字符串, float() 两种都吃。
            # open_exact 不看它自己的布尔值而是看 open_title 有没有 ——
            # 万一布尔被序列化成字符串, `bool("false")` 是 True, 而
            # opening_exact 是**单独就判死**的最强信号, 没有任何东西兜得住
            # 这个误伤。RPC 里那一列本来就是 `open_title IS NOT NULL` 算出来的,
            # 这么取口径完全一致, 只是不依赖布尔的传输形态。
            #
            # ⚠️ best_c / c_title / c_sample 是 migrations/005 加的。老版本 RPC
            # (只跑过 004)回不出这三列 —— 取不到就当**这一路没跑**(sample=0,
            # 于是 deciding_signals 里 contain_ok 为 False, 包含度不发言),
            # 而不是当成"包含度为 0 = 没撞车"。两者的差别在下面的
            # contain_pushdown_missing 里报给调用方。(审计 COR-014)
            return HistHit(
                float(r.get("best_sim") or 0.0),
                r.get("sim_title"),
                float(r.get("best_j") or 0.0),
                r.get("j_title"),
                r.get("open_title") is not None,
                r.get("open_title"),
                float(r.get("best_c") or 0.0),
                r.get("c_title"),
                int(r.get("c_sample") or 0),
            )

        # 下推路径比的是【全量】—— 库里没有 4000 条那个上限, 所以库里那一路永不截断。改稿那几篇排除旧版重比时, 没有
        # migrations/031 的库要把历史拉回 Python(store.fingerprints, 同样 4000 条上限), 那一步截了就照实带出去(2026-10-30 复审: 原来只记日志,
        # history_truncated 恒为 False, 写手听不到「更早的没参与查重」)。
        if own:
            probe, cap = _without_own_versions(client, project_id, _probe, own, o_hashes, grams, new_vecs,
                                               revising=revising)
            return probe, total, with_vec, untitled, cap
        return _probe, total, with_vec, untitled, 0

    logger.warning(
        "deskcore_check_drafts RPC 不存在(migrations/004 没跑) —— 本次退回 "
        "Python 逐对比对: 大项目会慢数十秒并占满线程池, 见审计 SUP-002/ROB-004。")
    _rpc_missing_telemetry("deskcore_check_drafts", project_id)

    history, truncated = store.fingerprints(client, project_id)
    hist_cap = len(history) if truncated else 0
    hist_grams = [set(h.get("ngram_hashes") or []) for h in history]
    hist_open = {h.get("opening_hash"): h for h in history if h.get("opening_hash")}
    # ⚠️ 只把**本模型**产的向量算进比对。跨模型算余弦出来的数是垃圾, 而且
    # 【不报错】—— 混着比的结果是硬闸看起来跑了、结论却是噪声。
    # ``embedding_model`` 为 NULL 的行同样排除: 那是"来路不明", 不是"本模型"。
    # 排除掉的行仍然计入 total, 于是 with_vec < total → semantic_degraded 为
    # true 并把原因报出去。**宁可说自己没比全, 也不能拿垃圾数当比过了。**
    # (codex review · #65 P1; 与库里那一路 migrations/008 的过滤同一口径)
    hist_vecs = [h.get("title_embedding")
                 if h.get("embedding_model") == dedup.EMBEDDING_MODEL else None
                 for h in history]
    with_vec = sum(1 for v in hist_vecs if v)
    # 与 store.fingerprint_stats 同一口径: 空标题且没向量的行不算缺。
    untitled = sum(1 for h in history
                   if not (h.get("title") or "") and not h.get("title_embedding"))

    def _probe_py(i: int) -> HistHit:
        best_sim, sim_hit = 0.0, None
        if new_vecs and i < len(new_vecs):
            for hi, emb in enumerate(hist_vecs):
                if not emb:
                    continue
                s = dedup.cosine_similarity(new_vecs[i], emb)
                if s > best_sim:
                    best_sim, sim_hit = s, history[hi]
        best_j, j_hit = 0.0, None
        best_c, c_hit, c_sample = 0.0, None, 0
        for hi, hg in enumerate(hist_grams):
            # ⚠️ 两边都是 bottom-k **sketch**, 不是完整 gram 集 —— 必须走
            # sketch_overlap, 直接 fp.jaccard 会系统性偏低(审计 COR-014)。
            j, c, s = fp.sketch_overlap(grams[i], hg)
            if j > best_j:
                best_j, j_hit = j, history[hi]
            # 包含度**单独记它自己的最佳命中**: 抄袭源和"用词最像的那篇"经常
            # 不是同一条, 归错了人会对着无关的稿子改。
            #
            # ⚠️ 样本量的判据必须在**取最大之前**。原来是先按 c 取冠军、事后
            # 才看冠军的样本量够不够 —— 一条毫不相关、只跟本稿撞上一个低位
            # hash 的历史稿能拿到 c=1.0 / 样本量=1, 压过真正的抄袭源
            # (c=0.9 / 样本量>=15); 冠军随后因样本量不足被丢掉, 而真命中
            # 根本没进过决赛, 于是照搬长稿的稿子**两道闸都放行**。
            # SQL 侧(migrations/005 的 cbest 与 commit 的 LOOP)同一口径。
            if s >= fp.CONTAIN_MIN_SAMPLE and c > best_c:
                best_c, c_hit, c_sample = c, history[hi], s
        open_hit = hist_open.get(o_hashes[i]) if o_hashes[i] else None
        return HistHit(
            best_sim, (sim_hit or {}).get("title", "") if sim_hit else None,
            best_j, (j_hit or {}).get("title", "") if j_hit else None,
            open_hit is not None,
            (open_hit or {}).get("title", "") if open_hit else None,
            best_c, (c_hit or {}).get("title", "") if c_hit else None,
            c_sample,
        )

    if own:
        # 有改稿的批次: 每篇在历史里去掉 own 给它的那几行再比(按指纹行的 id; 2026-11-30 起整批都有, 见 _gate_revisions)。
        # own 里没有的那一篇(只有 _gate 被单独调时会有)照旧走 _probe_py
        rest = _sketch_rows(history)
        skip = {i: {str(r.get("id")) for r in rows} for i, rows in own.items()}

        def _probe_py_own(i: int) -> HistHit:
            if i not in skip:
                return _probe_py(i)
            return _best_hits([x for x in rest if str(x[0].get("id")) not in skip[i]],
                              o_hashes[i], grams[i], _vec_at(new_vecs, i))
        return _probe_py_own, len(history), with_vec, untitled, hist_cap
    return _probe_py, len(history), with_vec, untitled, hist_cap


def _vec_at(new_vecs, i: int):
    """第 i 篇的标题向量; 这一批没算向量、或者这一位是 None(空标题)都回 None。"""
    return new_vecs[i] if new_vecs and i < len(new_vecs) and new_vecs[i] else None


def _sketch_rows(rows: list[dict]) -> list[tuple[dict, set, list | None]]:
    """历史行 → ``(行, 四字串 sketch 的集合, 本模型的标题向量或 None)``, 给 _best_hits 逐行比。别的模型产的向量、
    来路不明的(embedding_model 为空)一律当没有, 同 _probe_py 的口径。"""
    return [(r, set(r.get("ngram_hashes") or []),
             r.get("title_embedding") if r.get("embedding_model") == dedup.EMBEDDING_MODEL else None)
            for r in rows]


def _best_hits(rows: list[tuple[dict, set, list | None]], o_hash: str, grams_i: set, vec) -> HistHit:
    """一篇草稿和给定的这几行逐路比, 四路各取最佳命中。比法与 _probe_py 一字不差: sketch 走 sketch_overlap, 包含度的样本量
    先过闸再比大小, 开头哈希为空不算撞车。只给改稿排除旧版那条路用(_probe_py 照旧是 Python 路径的主体)。"""
    best_sim, sim_hit = 0.0, None
    best_j, j_hit = 0.0, None
    best_c, c_hit, c_sample = 0.0, None, 0
    open_hit = None
    for r, hg, emb in rows:
        if vec and emb:
            s = dedup.cosine_similarity(vec, emb)
            if s > best_sim:
                best_sim, sim_hit = s, r
        if hg:
            j, c, s = fp.sketch_overlap(grams_i, hg)
            if j > best_j:
                best_j, j_hit = j, r
            if s >= fp.CONTAIN_MIN_SAMPLE and c > best_c:
                best_c, c_hit, c_sample = c, r, s
        if o_hash and open_hit is None and r.get("opening_hash") == o_hash:
            open_hit = r

    def _t(r):
        return (r.get("title") or "") if r is not None else None
    return HistHit(best_sim, _t(sim_hit), best_j, _t(j_hit), open_hit is not None, _t(open_hit),
                   best_c, _t(c_hit), c_sample)


# ── 改稿不和自己的旧版比(2026-10-30 发布收尾) ─────────────────────────────────────
# check_drafts 带 replaces_version_id 的那篇, 旧 item 全部版本的指纹行不算它的对手。2026-11-30 起: 这一次存档真会摘掉的
# 旧版, 对这一批每一篇(新稿也算)都不算对手, 和 score_drafts 一个口径(见 _gate_revisions)。score_drafts 是先把那几行摘下来再查;
# check_drafts 是只读的, 不能摘, 而库里那一路(deskcore_check_drafts)每一路只回最像的那一条的标题、也没法点名排除哪几行
# —— 不加迁移的做法是在 Python 里补:
#   1. 拿旧版那几行和这篇逐路比一次(几行而已)。库里回的最佳命中比得过它们(更像), 或者标题和它们都对不上, 那就是别的
#      稿子, 照用 —— 这时"其余历史里最像的"就是它;
#   2. 比不过的(命中的就是旧版, 或者分不清): 这一路在去掉旧版之后的历史上重比。开头精确撞车按开头哈希点查(取旧版行数 + 1
#      行就够分清有没有别的稿子); 标题语义 / 四字串在库里点名排除那几行再比(migrations/031, 2026-12-22, _recheck_in_db)。
#      031 没跑的库上照旧: 把项目指纹拉回来、去掉旧版那几行在这里比, 只拉要比的列, 一次查重只拉一遍 —— 两边结果一样。
# 拿不准时一律当成"命中的是旧版"去重比: 重比算的就是去掉旧版之后的真值, 多比一次只是慢, 不会错。改稿时标题、正文多半和
# 旧版很像, 所以第 2 步在改稿时几乎总要走。2026-11-30 起有改稿的批次里新稿也可能走
# (它的最佳命中正是被替换的旧版时); 没有改稿的批次一行都不多拉。
SIM_TIE_EPS = 1e-3          # 库里(pgvector)和这里(double)算同一对余弦能差出来的量; 差在这以内的当打平
SKETCH_TIE_EPS = 1e-9       # sketch 的两个比值两边都是整数相除, 只差浮点误差


def _recheck_in_db(client, project_id: str, redo: dict[int, set[str]], own_ids: dict[int, set[str]],
                   grams: list[set], new_vecs) -> dict[int, HistHit] | None:
    """``redo`` 里要重比四字串 / 标题的那几篇, 在库里去掉各自的旧版比一遍(migrations/031)。回 ``{下标: HistHit}``(开头那一路
    不在里面), 031 没跑回 None。比的是全量, 没有条数上限。"""
    todo = [i for i, sig in redo.items() if sig - {"opening"}]
    rows = []
    for i in todo:
        vec = _vec_at(new_vecs, i) if "title" in redo[i] else None
        rows.append({"ngram_hashes": sorted(grams[i]) if redo[i] & {"ngram", "contain"} else [],
                     "title_embedding": f"[{','.join(repr(float(x)) for x in vec)}]" if vec else None,
                     "embedding_model": dedup.EMBEDDING_MODEL if vec else None,
                     "exclude_ids": sorted(own_ids[i])})
    got = store.check_drafts_excluding_sql(client, project_id, rows, fp.CONTAIN_MIN_SAMPLE)
    if got is None:
        return None
    by_idx = {int(r.get("idx", -1)): r for r in got}
    missing = [k for k in range(len(todo)) if k not in by_idx]
    if missing:                 # 同 _history_probe: 少一行 = 那一篇没比过, 不能当成没撞车
        raise RuntimeError(f"deskcore_check_drafts_excluding 回执缺 {len(missing)}/{len(todo)} 篇(idx={missing[:5]}) "
                           "—— 拒绝按'没撞车'放行")
    return {i: HistHit(float(r.get("best_sim") or 0.0), r.get("sim_title"),
                       float(r.get("best_j") or 0.0), r.get("j_title"), False, None,
                       float(r.get("best_c") or 0.0), r.get("c_title"), int(r.get("c_sample") or 0))
            for i, r in ((i, by_idx[k]) for k, i in enumerate(todo))}


def _without_own_versions(client, project_id: str, probe, own: dict[int, list[dict]],
                          o_hashes: list[str], grams: list[set], new_vecs, *, revising: set[int] | None = None):
    """库里那一路的 ``probe`` → 改稿那几篇不算旧版之后的 ``(probe, 截断)``(见上面那段说明)。出错照样上抛: 查重是硬闸。

    截断(2026-10-30 复审): 库里没有 migrations/031 时重比要把历史拉回来(store.fingerprints, 有条数上限), 拉不全时回实际
    比了的条数, 否则 0; _history_probe 原样交给 _gate, 写手那边照 history_truncated 的规矩说一句「更早的没参与查重」。
    有 031 时在库里比, 比的是全量, 恒为 0。

    ``revising``(2026-11-30): 这一批里改稿的那几篇; None = ``own`` 里的每一篇都是。``own`` 现在整批都有(_gate_revisions),
    新稿也会撞上被替换的旧版、要重比。可拉回来的历史有条数上限: 拉不全时新稿**不重比**, 留着库里那一路(全量)的命中 ——
    那条命中可能就是被替换的旧版(宁严: 多一次 warn), 而按拉回来的这一截重比可能漏掉更早的撞车(比存档松, 存档那边是全量);
    截断也只在真有改稿那一篇重比了时才报, 写手听到的「改过的那几篇…」才说得对。"""
    fixed: dict[int, HistHit] = {}
    redo: dict[int, set[str]] = {}
    own_ids: dict[int, set[str]] = {}
    for i, rows in own.items():
        h = fixed[i] = probe(i)
        own_ids[i] = {str(r.get("id")) for r in rows}
        if not rows:
            continue                                    # 旧版一行指纹都没有: 库里回的命中不可能是它
        mine = _best_hits(_sketch_rows(rows), o_hashes[i], grams[i], _vec_at(new_vecs, i))
        names = {r.get("title") or "" for r in rows}
        sig = set()
        if h.open_exact and mine.open_exact:
            sig.add("opening")
        if h.sim_title is not None and h.sim_title in names and h.sim <= mine.sim + SIM_TIE_EPS:
            sig.add("title")
        if h.j_title is not None and h.j_title in names and h.jac <= mine.jac + SKETCH_TIE_EPS:
            sig.add("ngram")
        if h.contain_title is not None and h.contain_title in names and h.contain <= mine.contain + SKETCH_TIE_EPS:
            sig.add("contain")
        # 库里回的值本来就 ≤ 0 的那一路: 去掉旧版之后也只会是 0, 不用重比, 把指着旧版的那个标题摘掉就行(不然通过的稿子
        # 会把它自己的旧版报成「最接近的参照」)
        zero = {"title": h.sim <= 0, "ngram": h.jac <= 0, "contain": h.contain <= 0}
        patch = {**({"sim": 0.0, "sim_title": None} if "title" in sig and zero["title"] else {}),
                 **({"jac": 0.0, "j_title": None} if "ngram" in sig and zero["ngram"] else {}),
                 **({"contain": 0.0, "contain_title": None, "contain_sample": 0}
                    if "contain" in sig and zero["contain"] else {})}
        if patch:
            fixed[i] = fixed[i]._replace(**patch)
        sig = {s for s in sig if not zero.get(s)}
        if sig:
            redo[i] = sig
    for i, sig in redo.items():
        if "opening" in sig:
            hits = store.fingerprints_with_opening(client, project_id, o_hashes[i], limit=len(own_ids[i]) + 1)
            other = next((r for r in hits if str(r.get("id")) not in own_ids[i]), None)
            fixed[i] = fixed[i]._replace(open_exact=other is not None,
                                         open_title=(other.get("title") or "") if other is not None else None)
    heavy = {s for sig in redo.values() for s in sig} - {"opening"}
    cap = 0
    redone = _recheck_in_db(client, project_id, redo, own_ids, grams, new_vecs) if heavy else {}
    where = "库里比"
    if redone is None:                  # 031 没跑: 把历史拉回来在这里比
        redone, where = {}, "拉回来比"
        revising = set(own) if revising is None else set(revising)
        history, truncated = store.fingerprints(client, project_id, vectors="title" in heavy)
        if truncated and any(sig & heavy for i, sig in redo.items() if i in revising):
            cap = len(history)
            logger.warning("check_drafts: 改稿排除旧版时项目 %s 的历史指纹超过 %d 条, 重比只覆盖了最近的这些",
                           project_id, len(history))
        prepped = _sketch_rows(history)
        for i, sig in redo.items():
            if not sig & heavy:
                continue
            if truncated and i not in revising:
                continue                # 新稿: 拉回来的历史不全, 留着库里那一路的全量命中(见上)
            redone[i] = _best_hits([x for x in prepped if str(x[0].get("id")) not in own_ids[i]],
                                   "", grams[i], _vec_at(new_vecs, i) if "title" in sig else None)
    for i, m in redone.items():
        sig, patch = redo[i], {}
        if "title" in sig:
            patch.update(sim=m.sim, sim_title=m.sim_title)
        if "ngram" in sig:
            patch.update(jac=m.jac, j_title=m.j_title)
        if "contain" in sig:
            patch.update(contain=m.contain, contain_title=m.contain_title, contain_sample=m.contain_sample)
        fixed[i] = fixed[i]._replace(**patch)
    if heavy:
        logger.info("check_drafts: %d 篇排除了这一次被替换的旧版重比(project=%s, 信号=%s, %s)",
                    len(redo), project_id, sorted(heavy), where)
    return (lambda i: fixed[i] if i in fixed else probe(i)), cap


def _rpc_missing_telemetry(name: str, project_id: str) -> None:
    """把"迁移没跑"埋一行点。静默降级最怕的就是没人知道它降级了。"""
    try:
        import telemetry
        telemetry.log_event("deskcore_rpc_missing", rpc=name,
                            project_id=project_id[:8],
                            hint="跑 migrations/004_deskcore_check_pushdown.sql")
    except Exception:
        pass


TITLE_EMBED_CACHE_TTL_SEC = 300.0
TITLE_EMBED_CACHE_MAX = 512
_TITLE_EMBED_LOCK = threading.Lock()
_TITLE_EMBED_CACHE: dict[tuple[str, str, str, str, int, str], tuple[float, list[float]]] = {}
_TITLE_EMBED_FN_REF: list[object | None] = [None]


def _reset_title_embedding_cache() -> None:
    """清空进程内标题向量短时缓存(单测与离线冷暖重放用)。"""
    with _TITLE_EMBED_LOCK:
        _TITLE_EMBED_CACHE.clear()
        _TITLE_EMBED_FN_REF[0] = None


def _embed_titles_scoped(
    titles: list[str],
    *,
    project_id: str | None,
    user_id: str | None,
    team_id: str | None = None,
) -> list[list[float] | None] | None:
    """同项目、同团队/写手授权、同规范化标题输入、同模型版本与维度的纯计算标题向量短时复用(Card I)。

    严格红线:
      1. 缺少明确 user_id 或 project_id 时绝不读写缓存, 防止跨授权共享;
      2. 仅复用标题向量的纯计算结果, check_drafts 与 commit_drafts 仍完整执行 _gate 及锁内最终查重,
         绝不用底稿快照跳过最终比较;
      3. 调用失败(返回 None)绝不缓存; 返回前复制列表防止调用方原地修改污染缓存。
    """
    if not titles:
        return []
    if not user_id or not project_id:
        return dedup.embed_texts(titles)

    norms = [(t or "").strip()[:1024] for t in titles]
    if not any(norms):
        return dedup.embed_texts(titles)

    fn_now = dedup.embed_texts
    model_name = str(dedup.EMBEDDING_MODEL)
    model_dim = int(dedup.EMBEDDING_DIM)
    p_scope = str(project_id)
    t_scope = str(team_id or "")
    u_scope = str(user_id)
    now_m = time.monotonic()

    hits: dict[str, list[float]] = {}
    unique_misses: list[str] = []
    seen_miss: set[str] = set()

    with _TITLE_EMBED_LOCK:
        if _TITLE_EMBED_FN_REF[0] is not fn_now:
            _TITLE_EMBED_CACHE.clear()
            _TITLE_EMBED_FN_REF[0] = fn_now
        for norm in norms:
            if not norm or norm in hits or norm in seen_miss:
                continue
            ck = (p_scope, t_scope, u_scope, model_name, model_dim, norm)
            cached = _TITLE_EMBED_CACHE.get(ck)
            if cached is not None:
                exp, vec = cached
                if exp > now_m:
                    _TITLE_EMBED_CACHE.pop(ck, None)
                    _TITLE_EMBED_CACHE[ck] = (exp, vec)
                    hits[norm] = list(vec)
                    continue
                _TITLE_EMBED_CACHE.pop(ck, None)
            seen_miss.add(norm)
            unique_misses.append(norm)

    if unique_misses:
        fetched = dedup.embed_texts(unique_misses)
        if fetched is None or len(fetched) != len(unique_misses):
            return None
        exp_new = time.monotonic() + TITLE_EMBED_CACHE_TTL_SEC
        with _TITLE_EMBED_LOCK:
            if _TITLE_EMBED_FN_REF[0] is fn_now:
                for norm, vec in zip(unique_misses, fetched):
                    if isinstance(vec, list) and vec:
                        ck = (p_scope, t_scope, u_scope, model_name, model_dim, norm)
                        _TITLE_EMBED_CACHE.pop(ck, None)
                        _TITLE_EMBED_CACHE[ck] = (exp_new, list(vec))
                        while len(_TITLE_EMBED_CACHE) > TITLE_EMBED_CACHE_MAX:
                            _TITLE_EMBED_CACHE.pop(next(iter(_TITLE_EMBED_CACHE)), None)
            for norm, vec in zip(unique_misses, fetched):
                if isinstance(vec, list):
                    hits[norm] = list(vec)

    return [list(hits[norm]) if (norm and norm in hits) else None for norm in norms]


def check_drafts(client, project_id: str, drafts: list[dict],
                 *, user_id: str | None = None, team_id: str | None = None,
                 record_snapshot: bool = False) -> dict:
    """比对全量历史 + 本批内互比。

    ⚠️ deskcore 唯一【不 fail-open】的路径。其它读类工具出错返回可用结构不阻塞
    写稿, 但查重挂了必须抛 —— 静默放行就是重演 config.py 那个
    ENABLE_DEDUP_REGEN 默认 "0"、查重跑了但不拦的老问题。

    ⚠️ 这是审计 COR-015 里【读侧最要命的那个】: 返回值的 ``collided_with`` 会回显
    撞车对象的**标题**。没有归属校验时, 拿一篇随便什么稿子去撞别人的项目, 就是
    一个可以反复调用的历史标题读取接口。所以 user_id 现在是必需的。

    ── 2026-10-30: 改稿带 ``replaces_version_id`` ──────────────────────────
    改的是已经存过的那篇: 每篇可以带 ``replaces_version_id``(同 score_drafts 的字段名、同一套核对, _lookup_replacements)。
    核对通过的, 旧 item 全部版本的指纹行不算它的对手(_without_own_versions), 别的稿子照常比; 这一行带回
    ``replaces_version_id``。2026-11-30: 一次改几篇时, 这一次所有要替换的旧 item 对这一批每一篇都不算对手, 和 score_drafts
    摘的范围一样(_own_fingerprints) —— 原来只排除各自的旧版, 新稿会撞上同一次里别的稿子正要换掉的旧版。核对不过的(不是 UUID / 不是本项目的版本 / 和 version_id 同时带 / 同一篇替换两次)判 reject,
    ``gate="replace_lookup"``, 和 score_drafts 那边拒的是同一种。**仍然只读**: 不摘指纹, 摘指纹是 score_drafts 存档时的事。
    """
    # 归属闸和空批次在 try 外面: 没权限 / 项目不存在的那一次一行底稿都不记
    assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    if not drafts:
        return {"results": [], "summary": {"total": 0, "pass": 0, "warn": 0, "reject": 0}}

    try:
        titles = [(d.get("title") or "").strip() for d in drafts]
        bodies = [d.get("body") or "" for d in drafts]
        new_vecs = (_embed_titles_scoped(titles, project_id=project_id, user_id=user_id, team_id=team_id)
                    if dedup.embeddings_available() else None)
        # 没有改稿的批次一次多余的查询都不加(下推路径的 CI 守着"不拉指纹行")
        replace, bad_ref = ({}, {})
        if any(isinstance(d, dict) and d.get("replaces_version_id") for d in drafts):
            replace, bad_ref = _lookup_replacements(client, project_id, drafts, user_id=user_id, team_id=team_id)
        # 没有改稿就是原来那一次 _gate; 有改稿时排除哪些旧版和 score_drafts 一样(_gate_revisions, 里面跑的还是 _gate)
        out = (_gate_revisions(client, project_id, drafts, titles, bodies, new_vecs, replace, user_id=user_id) if replace
               else _gate(client, project_id, titles, bodies, new_vecs, own={}))
        if replace or bad_ref:
            _mark_replacements(out, replace, bad_ref)
    except Exception:
        # 查重本身抛了(2026-11-26): 11-18..11-23 生产库 57014 语句超时 22 次, 那几批稿子以前只在判定算完之后才记底稿,
        # 一抛就一行没留, 发出去以后 TV 认不回写作台(记成 elsewhere, 11-26 起印「写作台没见过的文字」)。现在先把稿子记下(status = gate_error, 没有判定), 再原样上抛 ——
        # 查重照旧不 fail-open(上面 ⚠️), 模型照旧看到报错、重查。记底稿自己再出错也只记 WARN, 绝不顶掉原来那个异常。
        # 只接 Exception: 调用被取消(CancelledError / KeyboardInterrupt)的不记。
        if record_snapshot:
            try:
                _record_snapshots(client, project_id, user_id, drafts, None, status=SNAPSHOT_GATE_ERROR)
            except Exception:                           # noqa: BLE001 — _record_snapshots 自己不抛; 再兜一层
                pass
        raise
    if record_snapshot:
        # 只有写手那边的 AI 走工具查重才记(tools.check_drafts); 运维的 `cli check` 试跑不记 —— 不然试跑的稿子挂在写手名下,
        # 发出去以后会被当成写作台写的转正(W-38 复审)。
        # 改稿那篇照样记一行, 但记不下它替换的是哪一版: draft_snapshots 没有这样的列(version_id 是转正后的那一版), 这次
        # 不加列。存档时(score_drafts 带 replaces_version_id)同样文字的底稿记成转正到新的那一版(_supersede_snapshots);
        # 没存档就发出去的, tv-sync 先拿主索引对旧版, 对不上才轮到这份底稿。
        _record_snapshots(client, project_id, user_id, drafts, out)
    return out


def _mark_replacements(out: dict, replace: dict, bad_ref: dict) -> None:
    """check_drafts 的回执里标出改稿那几篇(2026-10-30)。核对通过的带回 ``replaces_version_id``; 核对不过的改判 reject,
    ``gate="replace_lookup"`` —— 和 score_drafts 那边拒的是同一种, 稿子本身不用重写, 改对 id 再查。summary 的三个数跟着重算。"""
    for r in out.get("results") or []:
        i = r.get("index")
        if i in replace:
            r["replaces_version_id"] = replace[i]["old_version_id"]
        elif i in bad_ref:
            r.pop("collided_note", None)
            r.update(status="reject", collided_with="", collided_scope="", decided_by=[], gate="replace_lookup",
                     reason=(f"{bad_ref[i]}。这篇没按改稿查: 改的是已经存过的那篇, 就把 replaces_version_id 改成 "
                             "score_drafts 返回的 version_ids 里对应的那个再查一次, 稿子不用重写; 不是改稿就去掉这个字段"))
    s = out.get("summary") or {}
    for k in ("pass", "warn", "reject"):
        s[k] = sum(1 for r in out.get("results") or [] if r.get("status") == k)


# ── 查重时记下底稿(W-38, 2026-10-29) ────────────────────────────────────────────
# 写手没有「存档」这一步(D-120): 稿子写完贴进飞书, 写作台自己按内容把飞书的帖对回来。可写作台的稿只在模型调了
# score_drafts 时才进库; 10-28 TUGE那轮 10 张牌, 查重查了、score_drafts 没调, 发出去的帖就只能被补录成副本(牌不销、
# 没有改稿差异)。check_drafts 是每篇必过的硬闸, 在这里把稿子记下来(draft_snapshots, 不进指纹库 —— 不挡后面的稿子),
# tv-sync 对不上写作台版本的帖再拿它对一次(_promote_snapshots)。
# ⚠️ 记底稿绝不能影响查重的判定: 任何错都只记 WARN(018 没跑也是)。
# 2026-11-26 起底稿不只来自查重通过的那一刻(生产库 11-09 以来四个项目 255 篇对不上的帖, 和写作台任何文字的四字串重合
# 都不到 15%: 写手在对话里一轮轮改、仿写、去 AI 味, 最后那一轮从没到过服务端)。status 除了查重的三种判定, 还有两种不是判定的:
#   · gate_error —— 查重本身抛了(57014 超时等), 稿子先记下、异常照旧上抛(check_drafts);
#   · writer_edit —— record_edit 时写手手改后的那一版(标题 = my_title or ai_title, 正文 = my_body or ai_body, 空白当没给), 不带
#     angle_key、不记飞轮臂 / 看到了哪几张卡(是人写的字, 不能记到臂和卡的账上)。tv-sync 只拿它兜底(别的底稿对不上的帖才拿它对)。
# 读底稿的几处都按「有判定的行说了算」: _snapshot_groups、store.snapshotted_angle_keys、drawreport.card_rows。
SNAPSHOT_MAX_AGE_DAYS = 45          # tv-sync 只拿近 45 天的底稿对(发布晚于查重最多 tvlink.WINDOW_AFTER_DAYS 天, 留余量)
SNAPSHOT_ANGLE_KEY_MAX = 64         # 模型带来的 angle_key 原样存, 只截断(销牌时再按台账核)
SNAPSHOT_GATE_ERROR = "gate_error"
SNAPSHOT_WRITER_EDIT = "writer_edit"
SNAPSHOT_VERDICTS = store.SNAPSHOT_VERDICT_STATUSES                          # 查重真下过的判定: pass / warn / reject
SNAPSHOT_NO_VERDICT = frozenset({None, SNAPSHOT_GATE_ERROR, SNAPSHOT_WRITER_EDIT})   # 没判定、但写作台见过这段字
SNAPSHOT_VIA_RECORD_EDIT = "record_edit"   # 只由 writer_edit 底稿转正的 batch: params.via(普通底稿转正是 "snapshot")


def _draft_text_fp(title: str, body: str) -> str:
    """稿子的文字指纹, 和 TV 那边 tv_text_fp 同一把尺子(tvlink.text_fp: 标题 + 剥了话题的正文, 去标点空白)。"""
    return tvlink.text_fp(tvlink.Note(note_id="", title=(title or "").strip(),
                                      body=tvlink.strip_hashtags((body or "").strip()), publish_time=None))


def _record_snapshots(client, project_id: str, user_id: str | None, drafts: list[dict], gate: dict | None, *,
                      status: str | None = None, what: str = "check_drafts", record_arm: bool = True) -> int:
    """这次的每篇(有正文的)记一行底稿, 一次 insert。回记了几行; 失败回 0、只记 WARN, 绝不抛。

    ``gate``: 查重的回执, 每篇的 status 按 index 取它的判定; ``None``(查重抛了 / 不是查重)就没有判定。``status`` 给了就
    一律记它, 盖过回执里的判定(gate_error / writer_edit, 见上)。``what``: 谁记的, 只用在日志里。``record_arm=False``:
    不取飞轮臂、不取这一场看到了哪几张卡(record_edit: 写手手改的字不记到臂和卡的账上), 两列留空。
    新加的两条路(record_edit、查重出错时的 gate_error)出错只记异常的类型, 不带 traceback: PostgREST 的
    "Failing row contains (…)" 会把整篇稿子带进日志; gate_error 那条还在 check_drafts 的 except 里, traceback 会把查重
    原来那个异常一起带出来(复审 11-26)。查重照常返回的那条(下面最后一支)照旧带 exc_info, 没动。"""
    try:
        verdicts = {} if gate is None else {r.get("index"): r.get("status") for r in (gate.get("results") or [])}
        arm, arm_source, exposure = None, None, None
        if record_arm:
            try:
                arm, arm_source, _, _ = batch_arm(project_id, user_id)
            except Exception:                           # noqa: BLE001 — 臂只是附带记一下
                arm, arm_source = None, None
            # 这一场看到了哪几张卡、哪几条规律(2026-11-15, 见 _lesson_exposure 那段)。不知道(None)就不带这一列: 行和原来
            # 一模一样; 022 没跑时 store 那边去掉这一列再写一次(只警告一次)。
            exposure = lesson_exposure(project_id, user_id)
        check_id = str(uuid.uuid4())
        rows = []
        ids: dict[int, str] = {}
        for i, d in enumerate(drafts):
            title = (d.get("title") or "").strip()
            body = _no_view_note(d.get("body") or "").strip()      # 那一行页面链接不进底稿(见 _no_view_note)
            if not tvlink.strip_hashtags(body):
                continue                                # 没正文的对不上任何帖(W-30 / W-36), 不记
            key = d.get("angle_key")
            key = key.strip()[:SNAPSHOT_ANGLE_KEY_MAX] if isinstance(key, str) and key.strip() else None
            ids[i] = str(uuid.uuid4())                  # 行号在这里定(原来由库给): 查重的回包要拿它当 draft_id
            rows.append({"id": ids[i], "project_id": project_id, "user_id": user_id, "check_id": check_id,
                         "title": title, "body": body, "angle_key": key,
                         "text_fp": _draft_text_fp(title, body),
                         "status": status if status is not None else verdicts.get(i),
                         "flywheel_arm": arm, "flywheel_arm_source": arm_source,
                         **({LESSON_EXPOSURE_KEY: exposure} if exposure is not None else {})})
        n = store.insert_draft_snapshots(client, rows)
        if n:
            # 这次查重的调用留痕那一行记下 check_id 的前 8 位(2026-11-17, §3.37): 底稿转正建的 batch 不知道当初是哪个客户端查的重
            # (底稿上没有这一列), 拿 params.check_id 的前 8 位对回这一行的 meta.client_mark。不是工具调用(cli check)时什么都不做。
            # record_edit 记的那一行同样记在 record_edit 那次调用上
            calllog.note(check8=check_id[:8])
            _attach_draft_ids(gate, ids)
        return n
    except Exception as exc:                            # noqa: BLE001 — 判定已经算好了(或原来的错照旧上抛), 记不上只少一份底稿
        if what != "check_drafts":
            logger.warning("%s: 记底稿失败 (project=%s): %s; 照常返回, 这一篇发出去以后可能认不回写作台",
                           what, project_id, type(exc).__name__)
        elif status == SNAPSHOT_GATE_ERROR:
            logger.warning("check_drafts: 查重出错, 记底稿也失败 (project=%s): %s; 查重原来的错照旧上抛", project_id,
                           type(exc).__name__)
        else:
            logger.warning("check_drafts: 记底稿失败 (project=%s), 判定照常返回; 这一批发出去以后认不回写作台, 除非存了档",
                           project_id, exc_info=True)
        return 0


# ── 存档时只给 draft_id, 不用把整篇再传一遍(2026-12-22, aw-16) ───────────────────────────────────────────────
# 12-22 只读量过近 30 天: 一场写作平均查重 5.4 次、存档 3.6 次, 存档那几次又把 14.6 篇、约 4,200 字的标题正文逐字重打一遍;
# 查重回来到开始存档中间隔 28 秒(中位), 大半花在这上面。查重时稿子已经记成底稿了(draft_snapshots), 所以判 pass / warn 的
# 每一行带上底稿的行号 ``draft_id``, score_drafts 的那一篇可以只给它: 服务端按它取回查过的那一版标题和正文。
# 可选: 不给 draft_id 的照旧传全文, 一个字不变。取回来之后走的还是同一条存档路(照样再查一次重)。
class DraftIdError(ValueError):
    """draft_id 用不了(查不到 / 标题对不上 / 是旧的一版)。工具层映成 400, 一篇都没存。"""


def _attach_draft_ids(gate: dict | None, ids: dict[int, str]) -> None:
    """底稿真记上了才调: 判 pass / warn 的那几行带上 ``draft_id``。reject 的存不进去, 不给。"""
    for r in (gate or {}).get("results") or []:
        if r.get("status") in ("pass", "warn") and r.get("index") in ids:
            r["draft_id"] = ids[r["index"]]


def fill_drafts_by_id(client, project_id: str, drafts, *, user_id: str | None, team_id: str | None = None):
    """只给了 ``draft_id``、没给正文的那几篇: 换成查重时记下的标题和正文(没带 angle_key 的顺带补上当时那个)。
    给了正文的以正文为准, draft_id 不看。一篇都没用 draft_id 时原样返回、不查库。

    只认本项目、调用者自己查过的底稿。这三种整次抛 DraftIdError, 一篇都没存(不会半批存进去半批没存):
      · 查不到(抄错了、别人的、别的项目的、判了 reject 的);
      · 另给的标题和查过的不一样 —— 改了就是新的一版, 得再查重;
      · 那一稿之后, 同一个标题或同一个 angle_key 又记过不一样的稿子(后来又改过、又查过): 多半是拿错了旧的 id, 存进去的就是
        写手已经不要的那一版。真要存旧的那一版, 传全文就行。"""
    if not isinstance(drafts, list):
        return drafts
    want = {i: str(d.get("draft_id") or "").strip() for i, d in enumerate(drafts)
            if isinstance(d, dict) and str(d.get("draft_id") or "").strip() and not str(d.get("body") or "").strip()}
    if not want:
        return drafts
    assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    good = sorted({v for v in want.values() if _is_uuid(v)})
    rows = store.draft_snapshots_by_id(client, project_id, user_id, good) if good else {}

    def refuse(bad: list[int], why: str):
        if bad:
            raise DraftIdError(f"drafts 里 index 是 {'、'.join(map(str, bad))} 的 {why}。这一次一篇都没存")

    refuse([i for i, v in want.items() if v not in rows], "draft_id 找不到对应的那一稿: 把这几篇的标题和正文传全, 再调一次")
    refuse([i for i, v in want.items() if str(drafts[i].get("title") or "").strip() not in ("", rows[v].get("title") or "")],
           "标题和 draft_id 那一稿的不一样: 改过的稿子先过 check_drafts, 再用新的 draft_id 或者把标题和正文传全")
    since = min((str(rows[v].get("checked_at") or "") for v in want.values()), default="")
    later = store.draft_snapshots_after(client, project_id, user_id, since) if since else []

    def outdated(row: dict) -> bool:
        # 只凭标题或角度一样认「同一篇」: 两篇本来就不同的也可能中(所以报错不下结论); 两边都没标题的不算一样
        return any(str(r.get("checked_at") or "") > str(row["checked_at"])
                   and ((row.get("title") and r.get("title") == row["title"])
                        or (row.get("angle_key") and r.get("angle_key") == row["angle_key"]))
                   and (r.get("title"), r.get("body")) != (row.get("title"), row.get("body")) for r in later)

    refuse([i for i, v in want.items() if outdated(rows[v])],
           "同一个标题或同一张角度牌后来又查过不一样的一稿, 分不清要存的是哪一稿: 改过的用最近一次 check_drafts 回的 draft_id; "
           "就是要存这一稿的, 把标题和正文传全")
    out = list(drafts)
    for i, v in want.items():
        row, d = rows[v], drafts[i]
        out[i] = {**d, "title": row.get("title") or "", "body": row.get("body") or "",
                  **({} if str(d.get("angle_key") or "").strip() or not row.get("angle_key")
                     else {"angle_key": row["angle_key"]})}
    return out


SAVED_BY_ID_NEXT_STEP = ("saved_text 里的几篇只给了 draft_id, 存的就是查重时那一稿: 交给用户的标题和正文要和它一字不差; 查重之后又动过字的, "
                         "带上它的 version_id 当 replaces_version_id, 先过 check_drafts 再存一次。")


def saved_by_id(out: dict, given, saved) -> dict:
    """只给 draft_id 存进去的那几篇, 回包里带一小段核对用的字(标题、正文开头、字数): 存的是查重那一稿, 之后又顺手改过的话这里看得
    出来 —— 没有交付模板的项目, 回包里别处看不到存进去的是什么。没人用 draft_id、或者一篇都没存进去时, 回包一个字不变。"""
    if not (isinstance(out, dict) and out.get("written") and isinstance(given, list) and isinstance(saved, list)):
        return out
    refused = {r.get("index") for r in out.get("rejected") or [] if isinstance(r, dict)}
    rows = [{"index": i, "title": s.get("title") or "", "opening": str(s.get("body") or "")[:20], "chars": len(str(s.get("body") or ""))}
            for i, (g, s) in enumerate(zip(given, saved)) if s is not g and i not in refused]
    if rows:
        out["saved_text"] = rows
        out["next_step"] = " ".join(x for x in (out.get("next_step"), SAVED_BY_ID_NEXT_STEP) if x)
    return out


# ── 查重时顺带把存档那一步才报的代码检查先报出来(2026-12-22, aw-30) ───────────────────────────────────────────
# 禁词、字数这类带 check 的规则(rulecheck)、同一批里的重复说法和混进正文的标记(_draft_checks)原来只在 score_drafts 里报:
# 稿子已经存了、分也打了, 才知道要改, 又得查重、存档、打分各来一遍。12-22 只读量过: 近 30 天 265 次存档里 30 次报了重复说法、
# 5 次报了禁词 / 字数。这里用同一套检查在查重时先算一遍, 只读、不碰判定(status 一个不改)、不拦; 存档那一步照旧再报。
#
# 有三种这一步拿不准, 不提前报, 留给存档: ① 只管产品向 / 流量向 / 精品向的规则(查重不知道这场的 tactic 和卡上的贴型); ② 要看话题 /
# 评论的「必须带」(那两样多半存档时才传); ③ 规则编出来的代码检查(归 check_rules —— 提前报会让它的「必须改」条数变少, 那是
# 对照实验在看的数)。
# 挡不干净的一小块: 人手设过 check 的规则, 编出来也可能有交给 Jev 的题(12-22 数过 7 条硬规则)。这里先报、写手存之前改掉了, check_rules
# 那道题就不再判不过, 「必须改」会略少一点(近 30 天这类命中 5 次)。两组同一天起、一样地少, 不影响两组相比; 周报看这个数的绝对值时
# 记着部署那一天。
EARLY_CHECKS_ENV = "DESKCORE_CHECK_EARLY_HINTS"     # 默认开; 设成 0 / off 就不提前报(查重行上的 draft_id 照带, 它没有开关)
EARLY_CHECKS_NEXT_STEP = ("index 是 {idx} 的 {n} 篇有代码当场查出来的问题(rule_checks 里标「必须改」的、draft_checks 里的): 现在就改, "
                          "改完这几篇再过一次 check_drafts, 再和其余的一起交给 score_drafts —— 不改的话存完档照样会报。改过一轮"
                          "还查出来的, 照常往下走, 交付时照实说一句。")
EARLY_SOFT_NEXT_STEP = ("rule_checks 里标「建议改」的不用专门为它改一轮, 这会儿也不用跟用户说: 本来就要改的那几篇顺手带上, "
                        "存档时还会列。")


def early_checks_on() -> bool:
    return _switch_on(EARLY_CHECKS_ENV)


def _early_rule(rule: dict) -> bool:
    """这条带 check 的规则查重这一步能不能先查(哪几种不能, 见上面那段)。"""
    spec = rulecheck.spec_of(rule)
    if spec is None or any(t in (rule.get("applicability") or "") for t in RULE_DIRECTIONS):
        return False
    return spec["kind"] != "required_phrase" or set(spec["where"]) <= {"title", "body"}


def early_checks(client, project_id: str, drafts: list[dict], gate: dict, *, user_id: str | None = None,
                 team_id: str | None = None) -> dict:
    """check_drafts 判完之后调(归属闸在那里过过了): 回要挂上去的键 ``rule_checks`` / ``rule_checks_more`` / ``draft_checks``
    (有命中才带, 样子和 score_drafts 的一样)和 ``next_step``(私有, 工具层拼进自己那一句)。没有就回空的。**不抛**: 只是提前
    说一声, 出了错照旧等存档那一步报。只记几个数进调用留痕(calllog.note)。"""
    if not early_checks_on():
        return {}
    t0 = time.monotonic()
    try:
        status = {r.get("index"): r.get("status") for r in gate.get("results") or []}
        idx = [i for i, d in enumerate(drafts) if isinstance(d, dict) and str(d.get("body") or "").strip()]
        if not idx:
            return {}
        project = store.project_row(client, project_id) or {}
        try:
            tpl = delivery.template_of(project)
        except Exception:                               # noqa: BLE001 — 模板坏了照没有模板查, 存档那边会记日志
            tpl = None
        out: dict = {}
        hard, soft = store.shared_memories(client, project_id, user_id, team_id=_effective_team(user_id, team_id),
                                           rule_kinds=rulecheck.CHECK_KINDS)
        rules = [r for r in map(_comment_check_rule, hard + soft) if _early_rule(r)]
        if rules:
            checked, tags = _as_delivered(tpl, [drafts[i] for i in idx])
            hits, _stats = rulecheck.check(rules, checked, indices=idx, tags=tags)
            if hits:
                out["rule_checks"], more = rulecheck.top_hits(hits)
                if more:
                    out["rule_checks_more"] = more
        # 重复说法只在过了的几篇里数: reject 的反正要重写
        keep = [i for i in idx if status.get(i) != "reject"]
        revised = {i for i in keep if drafts[i].get("replaces_version_id")}
        if keep:
            scratch: dict = {"delivery": True} if tpl is not None else {}
            _draft_checks(client, project, project_id, user_id, [drafts[i] for i in keep], keep, scratch, tpl=tpl,
                          revised=revised, team_id=team_id, marks_reported=False)
            # 改稿那几篇的写法问题不在这里叫改: 存档那一步也只照实说一句(改一轮就够, 见 _draft_checks_steps)
            rows = [r for r in scratch.get("draft_checks") or [] if r["index"] not in revised]
            if rows:
                out["draft_checks"] = rows
        must = {h["index"] for h in out.get("rule_checks") or [] if h["severity"] == "hard"}
        todo = sorted(must | {r["index"] for r in out.get("draft_checks") or []})
        steps = ([EARLY_CHECKS_NEXT_STEP.format(idx="、".join(map(str, todo)), n=len(todo))] if todo else [])
        if any(h["severity"] != "hard" for h in out.get("rule_checks") or []):
            steps.append(EARLY_SOFT_NEXT_STEP)
        if steps:
            out["next_step"] = " ".join(steps)
        if out:
            hard_n = sum(1 for h in out.get("rule_checks") or [] if h["severity"] == "hard")
            calllog.note(early={"must": hard_n, "suggest": len(out.get("rule_checks") or []) - hard_n,
                                "style": len(out.get("draft_checks") or []), "ms": _ms_since(t0)})
        return out
    except Exception as exc:                            # noqa: BLE001 — 判定已经算好了, 这里只少几句提前的提醒
        logger.warning("check_drafts: 提前查规则和写法没查成 (project=%s): %s; 判定照常返回, 存档时照旧会查",
                       project_id, type(exc).__name__)
        return {}


def _gate(client, project_id: str, titles: list[str], bodies: list[str],
          new_vecs, *, own: dict[int, list[dict]] | None = None, revising: set[int] | None = None) -> dict:
    """check_drafts 的判定主体: 与历史比对 + 本批内互比 + 逐条 verdict。

    从 check_drafts 里抽出来是为了让 **commit_drafts 也跑同一套**(2026-09-17)。
    在此之前入库只靠 RPC 的两路确定性信号(开头精确 / 四字串), 标题语义
    (TITLE_SIM_HARD)和本批内互比只在 check_drafts 里 —— 于是一个跳过 check
    直接 commit 的模型能把同题重写的稿子整批灌进库: TUGE 09-10 一天里四个标题
    各入库两次, 两两 Jaccard 只有 0.33, RPC 全放行。闸不该依赖模型记得先调它。

    不做归属校验、不算向量: 两个调用方各自做完再进来, 向量按 ``titles`` 逐位
    对齐(某一位可以是 None —— 空标题算不出向量)。

    ``own``(2026-10-30): ``{第几篇: 这些行不算它的对手}``, 只有 check_drafts 有改稿的批次给(见 _gate_revisions: 2026-11-30
    起这一次真会被摘的旧版对整批每一篇都不算, 不只是改稿那一篇自己的); ``revising`` 是这一批里改稿的那几篇(历史拉回来
    不全时只有它们重比, 见 _without_own_versions)。commit_drafts 都不传: 它在进闸之前已经把旧版的指纹摘下来了。
    """
    o_hashes = [fp.opening_hash(b) for b in bodies]
    grams = [set(fp.ngram_hashes(b)) for b in bodies]


    # ── 与历史比对: 优先下推到库里(审计 SUP-002 / ROB-004 / ROB-011)──────
    # ``hist`` 是一个「按 i 取四路最佳命中」的可调用对象, 两条路径共用同一个
    # 形状, 下面拼 verdict 的代码因此完全不用分叉。
    hist, hist_size, hist_with_vec, hist_untitled, hist_truncated = _history_probe(
        client, project_id, o_hashes, grams, new_vecs, own=own, revising=revising)

    # ⚠️ 降级判定不能只看"这批能不能算向量"(codex review P1)。
    # 历史行的 title_embedding 可能是 NULL —— 当初 commit 时 embedding 服务不可用
    # 就会这样, 而且没有回填路径。那种情况下 new_vecs 非空、看起来正常, 但每一条
    # 历史都在下面被跳过, 标题语义这一路【实际没跑】,
    # 却报 semantic_degraded=false 让调用方以为全套硬闸都过了。
    #
    # ⚠️ 但空标题的历史行【不算缺】(2026-10-30)。它们永远算不出标题向量, 也没有补的出口 —— 原来算进缺的那一边,
    # 一个项目只要补录过一条空标题的帖, 之后每一批都报 degraded, 写手每次都听一遍「没跑全」, 而那一路其实对每一条
    # 有标题的历史都比过了。有标题、没向量的照样算缺。(口径见 store.fingerprint_stats)
    # 几个数来自分开的几次 count, 中间有人删行时可能对不齐, 钳到 0, 别报出一个负数。
    hist_missing_vec = max(0, hist_size - hist_with_vec - hist_untitled)
    hist_titled = max(0, hist_size - hist_untitled)
    semantic_ran = bool(new_vecs) and (hist_with_vec > 0 or hist_titled == 0)
    degraded = not semantic_ran or hist_missing_vec > 0

    results = []
    contain_ran = False          # 有没有任何一篇真的跑过包含度这一路
    for i in range(len(titles)):
        h = hist(i)
        best_sim, sim_hit, best_j, j_hit, exact, open_hit = (
            h.sim, h.sim_title, h.jac, h.j_title, h.open_exact, h.open_title)
        best_c, c_hit, c_sample = h.contain, h.contain_title, h.contain_sample

        # ⚠️ 每个信号的最佳命中【各记各的】, 且各自记清楚是本批内还是历史。
        # 原来共用一个 intra 变量, 只要任一信号的最佳命中来自本批内就无条件
        # 认定"撞的是本批内那篇" —— 但真正让 verdict 判死的可能是另一个信号、
        # 而那个信号的命中在历史里。于是报出去的 collided_with 是一条根本没
        # 引发拒绝的稿子, 人对着它改, 改完还是过不了。(codex review)
        # hit = (标题, 归属)  归属 ∈ {"本批内", "历史"}
        sim_best = (sim_hit or "", "历史") if sim_hit is not None else None
        j_best = (j_hit or "", "历史") if j_hit is not None else None
        open_best = (open_hit or "", "历史") if open_hit is not None else None
        c_best = (c_hit or "", "历史") if c_hit is not None else None

        for k in range(i):   # 本批内互比: 同批两篇撞车同样要拦
            # o_hashes[i] 为空 = 这篇没有正文开头。空 == 空【不算撞车】——
            # 否则两篇 title-only 的稿子会被判成开头完全一致(见
            # fp.opening_hash 的说明)。
            if o_hashes[i] and o_hashes[i] == o_hashes[k]:
                exact, open_best = True, (titles[k], "本批内")
                break
            # 同上: 本批内两篇也都是 sketch, 而且同一批里长短稿并存很常见
            # (一篇 300 字的短图文 + 一篇 1500 字的长测评)。(审计 COR-014)
            jj, cc, ss = fp.sketch_overlap(grams[i], grams[k])
            if jj > best_j:
                best_j, j_best = jj, (titles[k], "本批内")
            # 样本量先过闸再比大小 —— 与上面对历史稿那一路同一条理由。
            if ss >= fp.CONTAIN_MIN_SAMPLE and cc > best_c:
                best_c, c_best, c_sample = cc, (titles[k], "本批内"), ss
            if new_vecs:
                s = dedup.cosine_similarity(new_vecs[i], new_vecs[k])
                if s > best_sim:
                    best_sim, sim_best = s, (titles[k], "本批内")

        contain_ran = contain_ran or c_sample >= fp.CONTAIN_MIN_SAMPLE
        status, reason, which = fp.deciding_signals(
            best_sim, exact, best_j, best_c, c_sample)
        by_signal = {"opening": open_best, "title": sim_best,
                     "ngram": j_best, "contain": c_best}
        # 按 verdict 实际依据的信号取命中; 两个弱信号并列时取第一个(它排在
        # reason 的最前面, 与用户读到的解释对得上)。pass 时没有依据信号,
        # 退回"最强的那个"只为让人知道最接近的是什么, 并注明是参考。
        hit = next((by_signal[s] for s in which if by_signal.get(s)), None)
        informational = False
        if hit is None:
            hit = open_best or sim_best or j_best or c_best
            informational = hit is not None
        collided, scope = hit if hit else ("", "")
        row = {
            "index": i, "title": titles[i], "status": status, "reason": reason,
            "collided_with": collided,
            "collided_scope": scope,
            "decided_by": which,
            "signals": {"title_similarity": round(best_sim, 4),
                        "opening_exact_match": exact,
                        "body_ngram_jaccard": round(best_j, 4),
                        # 审计 COR-014。sample 一并报出去 —— 它低于
                        # CONTAIN_MIN_SAMPLE 时 containment 这个数字**没有参考
                        # 价值**, 不报的话看的人会拿一个纯噪声当结论。
                        "body_ngram_containment": round(best_c, 4),
                        "containment_sample": c_sample},
        }
        if informational:
            row["collided_note"] = ("这条判定为通过, collided_with 只是最接近的"
                                    "参照, 不是拦下它的原因。")
        results.append(row)

    summary = {
        "total": len(results),
        "pass": sum(1 for r in results if r["status"] == "pass"),
        "warn": sum(1 for r in results if r["status"] == "warn"),
        "reject": sum(1 for r in results if r["status"] == "reject"),
        "history_size": hist_size,
        "history_with_embedding": hist_with_vec,
        "history_missing_embedding": hist_missing_vec,
        # 空标题、没向量的历史条数: 不算在 history_missing_embedding 里(见上面降级判定那段)
        "history_untitled": hist_untitled,
        "history_truncated": bool(hist_truncated),
        "semantic_degraded": degraded,
        "containment_checked": contain_ran,
    }
    # ── 下面几句是**原样念给写手的**(2026-10-30 发布收尾)────────────────────────
    # 只说发生了什么、交付照不照常; 命令、迁移号、环境变量、表名一律进 logger.warning, 不进返回值 ——
    # 原来这里写着 `python -m deskcore.cli backfill` / migrations/004 之类, 模型照念, 写手每批听一遍看不懂、
    # 也做不了的工程指令。写手手里没有任何一步能补这些, 不能说成是他们要做什么。
    if hist_size and not contain_ran:
        # 审计 COR-014: 包含度这一路一次都没真的发言。静默不发言正是这条 finding 本身的形态(有个信号没跑,
        # 而返回值看起来一切正常), 所以照样说; 老版 RPC 回不出包含度那种情形 _history_probe 已经记了日志。
        summary["containment_skipped_warning"] = (
            "「短稿整段照搬长稿」这一路这次没查成(多半是草稿和历史稿长短差太多, 能比的字数不够), "
            "另外三路照常查了; 整段照搬一篇长稿的重复这次可能漏掉。已记下, 交付照常, 不用你做什么。")
    if hist_truncated and hist_truncated < hist_size:
        # 下推路径(hist_size 是库里的全量条数): 库里那一路比的是全量, 只有改稿那几篇排除旧版重比时把历史拉回来、拉不全
        # (2026-10-30 复审; _without_own_versions 已经记了日志)。只有那几篇少比了更早的。
        summary["history_truncated_warning"] = (
            f"这个项目的历史稿超过 {hist_truncated} 篇, 改过的那几篇这次只和最近的 {hist_truncated} 篇比了, "
            "更早的没参与查重。已记下, 交付照常, 不用你做什么。")
    elif hist_truncated:
        # history_size 报的是【实际比过的条数】, 但项目的历史比这更多。
        # 不说出来的话, "比对全量历史" 就成了一句假话。
        # 只有 migrations/004 没跑、退回 Python 路径时才走到这里(整批都只比了最近的这些)。
        logger.warning("check_drafts: 项目 %s 的历史指纹超过 %d 条, 只比了最近的这些 —— 退回了 Python 路径"
                       "(migrations/004 没跑?), 长期解法是把比对下推到数据库(docs/deskcore.md §7)",
                       project_id, hist_size)
        summary["history_truncated_warning"] = (
            f"这个项目的历史稿超过 {hist_size} 篇, 这次只和最近的 {hist_size} 篇比了, 更早的没参与查重。"
            "已记下, 交付照常, 不用你做什么。")
    # 指纹库是空的但项目其实有历史 = 没回填。硬闸背后什么都没有, 必须说出来,
    # 不能让调用方以为"比对了全量历史然后没撞车"。
    if not hist_size:
        logger.warning("check_drafts: 项目 %s 的指纹库一条历史都没有 —— 不是新项目的话说明还没回填, "
                       "跑 `python -m deskcore.cli backfill --project %s`", project_id, project_id)
        summary["empty_history_warning"] = (
            "查重库里这个项目还没有历史稿, 这次只在本批内部比了(新项目本来就是这样)。"
            "已记下, 交付照常, 不用你做什么。")

    if degraded:
        # 原因只进日志: 写手那边一句话就够, 而且一个字都不该是要他们去做的事。
        why = []
        if not new_vecs:
            why.append("本批标题算不出向量(GOOGLE_API_KEY 未配或 embedding 调用失败)")
        if hist_missing_vec:
            # 补已经在指纹库里的行是 reembed 的活, 不是 backfill(见 reembed_fingerprints 的说明)
            why.append(f"{hist_missing_vec}/{hist_titled} 条有标题的历史没有本模型的 title_embedding"
                       f"(跑 `python -m deskcore.cli reembed --project {project_id}` 可补)")
        logger.warning("semantic dedup degraded (project=%s): new_vecs=%s history_with_vec=%d/%d "
                       "(另有 %d 条空标题, 不算缺): %s",
                       project_id, bool(new_vecs), hist_with_vec, hist_size, hist_untitled,
                       "; ".join(why))
        summary["degraded_note"] = "这次标题语义查重没跑全, 已记下; 交付照常, 不用你做什么。"
    return {"results": results, "summary": summary}


# (这里原来有个 _placeholder_version_id: 没有真实 version_id 时按 angle_key 的
#  sha256 造一个确定性假 UUID, 只为把 angle_ledger.consumed_version_id 置成非
#  NULL。commit_drafts 现在给每条没带 id 的稿子都造真 id 并建出 versions 行,
#  那个分支再也走不到 —— 删掉而不是留着, 留着的是一段永远不执行的代码加一句
#  "没有真实 version_id 时"的注释, 下一个读的人会以为这种情况还存在。)


# deskcore_commit_fingerprints 成功那一支返回的 status。**改这个字面量等于改
# 一份跨语言契约**: SQL 侧写什么、这里数什么, 必须是同一个词。
#
# 之所以要给它一个名字: migrations/005 曾把 SQL 侧从 'inserted' 改成 'written',
# 而这边照旧只数 'inserted' —— 后果不是报错, 是每次成功入库都报 written=0、
# 角度台账一条都不销账(于是同一个坐标可以被无限次抽到)。全程没有任何异常。
# 现在 tests/sql_parity_check.py 拿这个常量去比对 SQL 的真实返回值。
COMMIT_STATUS_INSERTED = "inserted"


# W-76(2026-12-09 15:43 UTC, D-208 Step 4): 生产切换 DESKCORE_KEYS 为独立个人 user_id + 共享 team_id 的时刻。
# 在此之前入库的约 9,000 篇存量老稿记在旧写手编号或团队共享 user_id 下; 只要项目已过团队归属闸且版本确属本项目,
# 同团队任意写手均可替换(replaces_version_id)或单查规则(check_rules)。分界线及之后入库的新稿维持按个人 user_id 严格隔离。
W76_PERSONAL_DRAFT_CUTOFF = datetime(2026, 12, 9, 15, 43, 0, tzinfo=timezone.utc)


def _is_pre_w76_legacy_draft(hit: dict, *, user_id: str | None, team_id: str | None = None) -> bool:
    """已确认属于本项目的一版稿子, 是否为 2026-12-09 W-76 多写手拆分前的团队存量老稿。

    优先按 item 的首创时间判(依次兜底 batch_created_at / version_created_at): 存量老稿即便在 12-09 之后被同队写手
    替换升出 v2/v3, item_created_at / batch_created_at 仍早于分界线, 后台改稿复查(_revision_rule_recheck)与同场二次改稿
    都能顺畅衔接; 多写手模式下 user_id 等于共享 team_id 的共号期记录也视作团队存量稿。无时间戳的假库新稿绝不按老稿放行。
    """
    owner_uid = str(hit.get("user_id") or "").strip()
    effective_team = _effective_team(user_id, team_id)
    if effective_team and user_id and str(effective_team) != str(user_id) and owner_uid == str(effective_team):
        return True
    raw_ts = hit.get("item_created_at") or hit.get("batch_created_at") or hit.get("version_created_at")
    if not raw_ts:
        return False
    dt = store._ts(str(raw_ts)) if not isinstance(raw_ts, datetime) else (
        raw_ts if raw_ts.tzinfo else raw_ts.replace(tzinfo=timezone.utc)
    )
    return dt is not None and dt < W76_PERSONAL_DRAFT_CUTOFF


def _can_access_draft_item(hit: dict, *, user_id: str | None, team_id: str | None = None) -> bool:
    """调用者能否替换(replaces_version_id)或单查规则(check_rules)本项目里的这一版稿子。"""
    if not user_id:
        return True
    item_uid = str(hit.get("user_id") or "").strip()
    if not item_uid or item_uid == str(user_id):
        return True
    return _is_pre_w76_legacy_draft(hit, user_id=user_id, team_id=team_id)


def _prepare_replacements(client, project_id: str, drafts: list[dict], *,
                          user_id: str | None = None,
                          team_id: str | None = None) -> tuple[dict, dict, dict]:
    """改稿替换: 找出带 ``replaces_version_id`` 的稿子, 把旧 item 的指纹摘下来。

    回 ``(replace, rejected, stash)``:
      replace  {index: {"item_id", "old_version_id", "status", "next_version_num"}}
      rejected {index: 原因}  —— 不是 UUID / 同时带了 version_id / 版本不在本项目或不属于当前写手 /
                               同一版被替换两次
      stash    {index: [指纹整行, …]} —— 已经从库里删掉、待会儿可能要放回的

    ⚠️ 调用方必须持有 _project_write_lock: 摘掉指纹到原子写入之间不在一个事务里。
    删之前把**全部**要摘的行先读齐, 删到一半失败就把已删的放回再上抛 —— 否则前面
    几条的指纹就此消失, 而外层 try 还没拿到 stash(codex #84 P1)。
    """
    replace, rejected = _lookup_replacements(client, project_id, drafts, user_id=user_id, team_id=team_id)
    if not replace:
        return replace, rejected, {}
    versions = store.version_ids_of_items(client, [r["item_id"] for r in replace.values()])
    # 先把要摘的全部读齐, 再删 —— 读齐之前一行都不动。
    to_pull: dict[int, tuple[list[str], list[dict]]] = {}
    for i, r in replace.items():
        vs = versions.get(r["item_id"]) or []
        r["next_version_num"] = max([v["version_num"] for v in vs] + [0]) + 1
        ids = [v["id"] for v in vs] or [r["old_version_id"]]
        to_pull[i] = (ids, store.fingerprint_rows_for_versions(client, project_id, ids))
    stash: dict[int, list[dict]] = {}
    for i, (ids, rows) in to_pull.items():
        try:
            store.delete_fingerprints_for_versions(client, project_id, ids)
        except Exception:
            _restore_stash(client, stash, list(stash))
            raise
        stash[i] = rows
    return replace, rejected, stash


def _lookup_replacements(client, project_id: str, drafts: list[dict], *,
                         user_id: str | None = None,
                         team_id: str | None = None) -> tuple[dict, dict]:
    """核 ``replaces_version_id``, 只读。回 ``(replace, rejected)``:
      replace  {index: {"item_id", "old_version_id", "status"}}
      rejected {index: 原因}  —— 不是 UUID / 同时带了 version_id / 版本不在本项目或不属于当前写手 / 同一版被替换两次

    score_drafts(_prepare_replacements, 核完再摘指纹)和 check_drafts(核完只在比对时把旧版排除在外)共用这一处
    (2026-10-30): 同一个 id 两边的判断一个字不差, 不会查重时放过、存档时又拒。
    多写手共享项目(W-76)下: 2026-12-09 15:43 UTC 之后的新稿必须核 ``items.user_id == user_id``(写手 B 不得替换写手 A 的稿子);
    分界线之前的同团队存量老稿允许同团队写手替换。
    """
    want = {i: str(d.get("replaces_version_id")).strip()
            for i, d in enumerate(drafts) if isinstance(d, dict) and d.get("replaces_version_id")}
    if not want:
        return {}, {}
    rejected: dict[int, str] = {}
    lookup: dict[int, str] = {}
    for i, vid in want.items():
        if not _is_uuid(vid):
            # uuid 列的 IN 谓词在解析阶段就会拒掉整条查询, 一个打错的 id 会连累同批
            # 所有好的(codex #84 P2)。
            rejected[i] = f"replaces_version_id={vid!r} 不是合法的 UUID"
        elif drafts[i].get("version_id"):
            # 带 version_id 的稿子是"库里本来就有这一版"(UI 生成), 不会造新 id ——
            # 和替换互斥, 否则新指纹写进去之后才发现没有 id 可挂(codex #84 P2)。
            rejected[i] = "不能同时带 version_id 和 replaces_version_id: 替换稿由入库分配新 id"
        else:
            lookup[i] = vid
    if not lookup:
        return {}, rejected
    known = store.items_for_versions(client, project_id, list(lookup.values()))
    replace: dict[int, dict] = {}
    seen_items: dict[str, int] = {}
    for i, vid in lookup.items():
        hit = known.get(vid)
        if not hit:
            rejected[i] = (f"replaces_version_id={vid} 不是本项目里的版本 —— 只能替换"
                           "本项目 score_drafts 返回过的 version_id")
            continue
        if not _can_access_draft_item(hit, user_id=user_id, team_id=team_id):
            rejected[i] = (f"replaces_version_id={vid} 不属于当前写手 —— 只能替换"
                           "自己在本项目里 score_drafts 返回过的 version_id（或 12-09 分层前的本团队存量老稿）")
            continue
        if hit["item_id"] in seen_items:
            rejected[i] = (f"replaces_version_id={vid} 与第 {seen_items[hit['item_id']]} 条"
                           "替换的是同一篇稿子, 一次只能替换一次")
            continue
        seen_items[hit["item_id"]] = i
        replace[i] = {"item_id": hit["item_id"], "old_version_id": vid,
                      "status": hit.get("status")}
    return replace, rejected


# 稿子上带的「库里本来就有这一版」的 id: version_id(commit 拿它写指纹、销牌, 不再造新的)和它在补录表里的同义列
# _source_autowriter_version_id(tools._LINEAGE_KEYS / ingest.VERSION_ID_HEADER 同一对)。
CALLER_VERSION_KEYS = ("version_id", "_source_autowriter_version_id")


def _caller_version_problems(client, project_id: str, drafts: list[dict], *,
                             user_id: str | None = None) -> dict[int, str]:
    """2026-11-02 外部审计 11-02 F05: 调用方自带的 version_id / _source_autowriter_version_id 入库之前先按**本项目**核一遍,
    回 ``{下标: 原因}`` —— 这几篇进 rejected(gate='version_lookup'): 不写指纹、不销牌、不算进 written。

    commit_drafts 对调用方带来的 version_id 一向照单全收(_judge_owned_only 那段自己写着: 写进指纹、拿去销账, 从没核过),
    只有判定那一步核了归属。库里没有的 / 别的项目的 id 一进来: 指纹挂在一个不存在(或别人)的版本名下、角度销给了它、
    written 照算、identity_warning 也没有 —— 回包看着一切正常(审计复现: 一个编出来的 UUID → written=1, 销了 1 张牌,
    0 行 versions)。draft_fingerprints.version_id 和 angle_ledger.consumed_version_id 都没有外键兜着。协议从不让模型
    给 score_drafts 带 version_id(新稿由存档分配, 改稿用 replaces_version_id), 带了多半是把补录(ingest_published)的
    写法搬过来了 —— 说清楚、让它去掉重存, 比悄悄存进去强。

    走 ``store.items_for_versions``, 和 _judge_owned_only / _lookup_replacements 同一个按项目钉死归属的查询(别的项目的
    id 查不出来)。不是合法 UUID 的不送进查询(同 _is_uuid: 一个坏值会让 PG 拒掉整条 IN 查询)。两个键都带了就两个都核。
    _source_autowriter_version_id 本身不改存档的行为(commit 只认 version_id; 核得上的照旧当新稿存、分配新 id), 核它是
    因为带了查不到的 id 同样说明模型拿错了东西。查库本身失败**上抛**: 这一步在拿锁之前, 什么都还没写, 调用方重试即可 ——
    核不了就不能当作核过。"""
    want: dict[int, list[tuple[str, str]]] = {}
    for i, d in enumerate(drafts):
        if isinstance(d, dict):
            ids = [(k, str(d[k])) for k in CALLER_VERSION_KEYS if d.get(k)]     # 同 commit 判"自带"的口径: 有值就算
            if ids:
                want[i] = ids
    if not want:
        return {}
    fix = "新稿不要带 version_id(存档会分配), 改稿用 replaces_version_id"
    bad: dict[int, str] = {}
    for i, ids in want.items():
        wrong = [(k, v) for k, v in ids if not _is_uuid(v)]
        if wrong:
            bad[i] = f"{wrong[0][0]}={wrong[0][1][:60]!r} 不是合法的 UUID, 不会是本项目的版本 —— {fix}"
    lookup = sorted({str(uuid.UUID(v)) for i, ids in want.items() if i not in bad for _, v in ids})
    known = store.items_for_versions(client, project_id, lookup) if lookup else {}
    for i, ids in want.items():
        if i in bad:
            continue
        missing = [(k, v) for k, v in ids if str(uuid.UUID(v)) not in known]
        if missing:
            bad[i] = f"{missing[0][0]}={missing[0][1]} 不是本项目里的版本(库里没有, 或属于别的项目) —— {fix}"
            continue
        if user_id:
            foreign = [(k, v) for k, v in ids
                       if str((known.get(str(uuid.UUID(v))) or {}).get("user_id") or "") != str(user_id)]
            if foreign:
                bad[i] = f"{foreign[0][0]}={foreign[0][1]} 不属于当前写手 —— {fix}"
    return bad


def _own_fingerprints(client, project_id: str, replace: dict) -> dict[int, list[dict]]:
    """check_drafts 的改稿那几篇: 旧 item **全部版本**在指纹库里的行(和 _prepare_replacements 摘的是同一批: 发出去的帖记在
    那一版下的(W-40)也在里面), 只读。``{index: [行, …]}``, 向量列解析成 list(同 store.fingerprints)。
    这一批里谁不比哪几行由 _gate_revisions 定(2026-11-30)。"""
    if not replace:
        return {}
    versions = store.version_ids_of_items(client, [r["item_id"] for r in replace.values()])
    ids_of = {i: [v["id"] for v in versions.get(r["item_id"]) or []] or [r["old_version_id"]]
              for i, r in replace.items()}
    rows = store.fingerprint_rows_for_versions(client, project_id, [v for ids in ids_of.values() for v in ids])
    by_version: dict[str, list[dict]] = {}
    for row in rows:
        row = {**row, "title_embedding": db._parse_pgvector(row.get("title_embedding"))}
        by_version.setdefault(str(row.get("version_id")), []).append(row)
    return {i: [row for v in ids for row in by_version.get(str(v), [])] for i, ids in ids_of.items()}


def _pulled_replacements(client, project_id: str, drafts: list[dict], replace: dict, *,
                         user_id: str | None = None) -> set[int]:
    """``replace`` 里 score_drafts 存档时**真会摘旧版**的那几篇(2026-11-30): 和 commit_drafts 一样先拿掉页面那一行, 正文还
    不空、自带的 version_id 也核得上(_caller_version_problems)。正文空的、id 核不上的, score_drafts 不摘它的旧版(它自己
    反正要被拒), 那几行照旧是整批的对手 —— check_drafts 也得这么算, 不然同批另一篇照抄旧版, 查重放行、存档拦下。"""
    if not replace:
        return set()
    bad_vid = _caller_version_problems(client, project_id, drafts, user_id=user_id)
    clean = _drafts_without_view_note(drafts)
    return {i for i in replace
            if i not in bad_vid and isinstance(clean[i], dict) and str(clean[i].get("body") or "").strip()}


def _gate_revisions(client, project_id: str, drafts: list[dict], titles: list[str], bodies: list[str],
                    new_vecs, replace: dict, *, user_id: str | None = None) -> dict:
    """check_drafts 的 _gate, 改稿时哪些旧版不算对手和 score_drafts 摘的一样(2026-11-30)。

    score_drafts 是先把这一次要替换的旧 item 的指纹全摘了, 再拿整批(新稿也在内)去查; 判了 reject 的改稿存不进去, 它的
    旧版事后放回去(_restore_stash)。原来 check_drafts 只给每篇排除它自己的旧版, 一次改好几篇交付过的稿时, 就拿每篇去比
    同一次里别的几篇正要换掉的旧版, 比存档那道闸严: 11-30 LUMI那场(DSH)5 次 warn 里 3 次是这么来的, 模型白改了 3 轮标题;
    像到 TITLE_SIM_HARD 就是 reject。现在:

      · 这一次**真会被摘**的旧版(_pulled_replacements), 对这一批每一篇都不算对手 —— 和存档一样;
      · 正文空的、自带 id 核不上的改稿, 存档不摘它的旧版: 那几行只对它自己不算(同以前), 对别的稿子照旧算;
      · 判了 reject 的改稿存不进去、旧版会放回去: 它的旧版对别的稿子照旧算。这一步要先判完才知道, 所以有改稿被判
        reject 就把它的旧版放回对手里再判一遍, 直到没有新的 reject(每一遍只会更严, 最多改稿那么多遍; 平常一遍)。
        这一条比存档严: 存档那边被拒的改稿的旧版是事后才放回去的, 同批照抄它的那篇照样存得进去(两份一样的字都在库里)
        —— 查重不跟着放这个口子;
      · 被替换的那几篇在这一批里有新版, 本批内互比照旧比得到; 这一次没被替换的存档稿照旧是整批的对手。
    没有改稿的批次和以前一模一样(一次多余的查询都不加)。"""
    if not replace:
        return _gate(client, project_id, titles, bodies, new_vecs, own={})
    rows_of = _own_fingerprints(client, project_id, replace)
    pulled = _pulled_replacements(client, project_id, drafts, replace, user_id=user_id)
    restored: set[int] = set()          # 判了 reject 的改稿: 存档时旧版会放回去
    while True:
        shared, seen = [], set()
        for j in sorted(pulled - restored):
            for row in rows_of.get(j) or []:
                if str(row.get("id")) not in seen:
                    seen.add(str(row.get("id")))
                    shared.append(row)
        own = {}
        for i in range(len(drafts)):
            mine = [r for r in (rows_of.get(i) or []) if str(r.get("id")) not in seen] if i in replace else []
            own[i] = shared + mine
        out = _gate(client, project_id, titles, bodies, new_vecs, own=own, revising=set(replace))
        newly = {r.get("index") for r in out.get("results") or []
                 if r.get("index") in pulled - restored and r.get("status") == "reject"}
        if not newly:
            return out
        restored |= newly


def _empty_body_reason(draft: dict) -> str:
    """正文空的那篇怎么说(W-30)。只列字段名, 不带内容。"""
    keys = ", ".join(sorted(str(k) for k in draft)) or "(空)"
    return (f"正文是空的, 没存档、角度没销账。正文要放在这篇 draft 的 body 字段里(这次收到的字段: {keys}), "
            "补上之后原样带着 angle_key / replaces_version_id 再调一次 score_drafts")


def _clip_key(key: str) -> str:
    return key if len(key) <= ANGLE_KEY_SHOW_CHARS else key[:ANGLE_KEY_SHOW_CHARS] + "…"


def _angle_key_problems(client, project_id: str, missed: dict[int, str], *,
                        user_id=None) -> tuple[list[dict], bool]:
    """送去销账却没销成的那几篇里, 哪几篇是 key 本身的问题(W-31)。

    回 ``(问题, 查清了没有)``; 问题是 ``[{"index", "angle_key"(只露前 ANGLE_KEY_SHOW_CHARS 字), "length", "problem"}]``,
    problem 是 ``store.ANGLE_KEY_USED``(已经销给了别的稿子)或这个项目台账里没有的三种(ANGLE_KEY_ABSENT):
      · ``unknown``: 形状就不是发牌发的那种(20 位十六进制) —— 编的、缩写的、抄错的;
      · ``other_project``: 形状对, 是调用者自己在别的项目抽的牌(条目多带 ``project_id``) —— 稿子多半存错了项目;
      · ``not_in_ledger``: 形状对, 哪个台账都没有(或者没查清别的项目) —— 多半是发牌时台账没写进去。
    后两种是 W-31 复审补的: 形状对的 key 说成「自己编的」, 写手会去改一个本来没错的东西。台账里还有没销账的行却没销成的
    (并发 / 出错)不算 key 的问题, 不在里面。**不抛**: 指纹这时已经写进去了, 同 angle_debt 那段的纪律。"""
    if not missed:
        return [], True
    try:
        states = store.angle_key_states(client, project_id, list(missed.values()))
    except Exception:                                   # noqa: BLE001 — 提醒, 绝不拖垮入库
        logger.exception("commit_drafts: 查 angle_key 状态失败(project=%s) —— 只笼统报没销成", project_id)
        states = None
    if states is None:
        return [], False
    # 本项目台账里没有、形状却对的, 再查一次是不是调用者自己在别的项目抽的(只有这种时候才多这一次查询)
    shaped = sorted({k for k in missed.values()
                     if states.get(k) == store.ANGLE_KEY_UNKNOWN and fp.looks_like_angle_key(k)})
    elsewhere: dict[str, str] = {}
    if shaped:
        try:
            elsewhere = store.angle_keys_drawn_elsewhere(client, project_id, user_id, shaped) or {}
        except Exception:                               # noqa: BLE001 — 同上; 查不清就按「台账里没有」说
            logger.exception("commit_drafts: 查 angle_key 是不是别的项目的牌失败(project=%s)", project_id)
    out = []
    for i, key in sorted(missed.items()):
        st = states.get(key)
        if st == store.ANGLE_KEY_UNKNOWN and fp.looks_like_angle_key(key):
            st = store.ANGLE_KEY_OTHER_PROJECT if key in elsewhere else store.ANGLE_KEY_NOT_IN_LEDGER
        if st in ANGLE_KEY_ABSENT or st == store.ANGLE_KEY_USED:
            p = {"index": i, "angle_key": _clip_key(key), "length": len(key), "problem": st}
            if st == store.ANGLE_KEY_OTHER_PROJECT:
                p["project_id"] = elsewhere[key]
            out.append(p)
    if out:
        by = {}
        for p in out:
            by[p["problem"]] = by.get(p["problem"], 0) + 1
        logger.warning("commit_drafts: %d 篇带的 angle_key 对不上台账 (project=%s problems=%s lengths=%s)",
                       len(out), project_id, by, sorted({p["length"] for p in out}))
    return out, True


def _restore_stash(client, stash: dict[int, list[dict]], indices) -> None:
    for i in indices:
        rows = stash.get(i)
        if rows:
            try:
                store.restore_fingerprint_rows(client, rows)
            except Exception:                        # noqa: BLE001
                logger.exception("commit_drafts: 替换失败后放回旧指纹失败(index=%d) —— "
                                 "跑 backfill 可补", i)


# ══════════════════════════════════════════════════════════════════════
# 入库判定(judge) —— commit_drafts 在项目写锁之外调(2026-09-24, docs/deskcore.md §3.8)
# ══════════════════════════════════════════════════════════════════════

# 不拦(JevforCoentent docs/00 #4; docs/28 §7.3: 最低档也只是 revise, TV 不拦发布)。
# 2026-10-19 起(D-120, 盖过 D-119 J-07 的"留在影子期"): 存档后的判定**给写手看** —— 每篇一个参考分 + 最多
# SCORE_MAX_FIXES 条修改建议。仍然**不拦**: 不改 written / rejected, 判不成存档照样成功。答案照旧由 judge 写进
# TV 账本。这句话原样回给调用方模型, 它决定模型拿分数做什么: 说给用户听、按建议改一轮, 不循环、不重试。
# 2026-10-30 发布收尾: 不再叫模型逐篇报分数。10 月存档的 234 篇里 231 篇是 100 分, 「每篇多少分」写手听到的几乎全是
# 一串 100, 真要改的那一两篇反而淹在里面。现在只说要改的那几篇(哪一句、犯了哪条), 其余整批一句「合规检查都过了」;
# score / fixes 照旧都在 judge.results 里(指标、改稿对照要用), 只是不念。具体是哪几篇由 _score_report_step 写进 next_step。
# 2026-10-30 复审: 「合规检查都过了」只在每篇都打成了分、而且都没有 fixes / hard_fails / unjudged 时说。只有 unjudged 的
# (有几道硬约束 Jev 这次没判出来)没有可改的地方, 但也不能说过了 —— 单独一句; 没打成分的(超时 / 跳过)从来不算过。
# 2026-11-04(W-42, 协议升版): 查出合规问题不再等写手说「第 N 篇按这条改」—— 有 fixes / hard_fails 的那几篇模型自己照 fixes
# 改一轮(拿不准的也改, 合规上宁严勿松), 和 check_rules 的「必须改」放在同一轮, 交付改好的那一版、一句话说清改了哪里。
# 改过重存之后还查出来的不再接着改(_score_report_step 按这次带 replaces_version_id 的那几篇分开说), 免得改 → 判 → 改地转。
SCORE_NOTE = ("参考分: 不拦交付, 也不改 written / rejected。score 满分 100, 只看篇级硬约束(平台合规题 + 特征题库里的"
              "合规题), 文笔好坏不在里面。分数不用逐篇报给用户: 这一批每篇都打成了分、而且都没有 fixes、hard_fails、unjudged, "
              "才整批说一句「合规检查都过了」。有 fixes 或 hard_fails 的那几篇是查出了合规问题: 不用等用户说, 自己照 fixes 改一轮"
              "(sure=false 是 Jev 拿不准的, 也改; 没有 fixes 的照 hard_fails 里没过的那一条改), 那几篇带 replaces_version_id 先过 "
              "check_drafts 再调 score_drafts, 交付改好的那一版, 交付时一句话说清改了哪篇的哪里; 改过一轮还查出来的照实说一句, "
              "不再接着改, 不要为了分数反复重写。只有 unjudged 的那几篇是有几道硬约束这次没判出来, 不能说都过了, 跟用户提一句就行"
              "(不影响交付, 不用重试)。judge_status 不是 ok 就说这篇这次没打成分, 不能说过了, 不用重试。")

# score_drafts 的 next_step 开头那句(存档成功才有)。判定在它之后才跑, 跑完由 _with_score_report 在它后面接上
# 「参考分怎么跟用户说」那句 —— 那句要看这一批判出来的结果, 写 next_step 的时候还不知道。
# 2026-10-30 复审: 协议说 next_step 是给模型的指示、不是原话; 开头这句也说清, 免得「这批已存档」被照念给写手(写手没有存档这一步)。
ARCHIVED_STEP_HEAD = "这批已存档(下面是给你的指示, 不是要念给用户的原话; 别跟用户提「存档」)。"


def _score_report_step(judge: dict | None, revised=frozenset()) -> str:
    """存档之后「参考分怎么跟用户说」那一句, 按这一批判出来的结果写(2026-10-30 发布收尾)。

    · 有 fixes 或 hard_fails 的(``more_fixes`` 也算: 修改单截掉了的那几条同样要改): 点出是 judge.results 里哪几个
      index。2026-11-04 起(W-42)不再叫模型告诉用户、等用户说「按这条改」: 模型自己照 fixes 改一轮(拿不准的也改; 没有
      fixes 的照 hard_fails 里没过的那一条改), 和 check_rules 的「必须改」放在同一轮, 交付改好的那一版、一句话说清改了
      哪里。``revised`` 是这次带 replaces_version_id 改过重存的那几篇的下标: 它们还查出来的不再叫模型接着改(改一轮就够),
      只照实说一句。不报分数。
    · 只有 ``unjudged`` 的(有几道硬约束 Jev 这次没判出来, 2026-10-30 复审): 没有一处可改的地方, 但也不能说过了 —— 点出
      是哪几个 index, 单独一句「有几道硬约束这次没判出来, 不能说都过了; 不影响交付, 不用重试」。
    · 判了、什么都没查出来的: 只有在**这一批每篇都是这样**(没有要改的、没有没判出来的、没有没打成分的)时, 才叫模型整批
      说一句「合规检查都过了」; 混着别的情形时只说「(另外 / 这) N 篇没查出要改的地方」, 不用这句话 —— 模型照念的「都过了」
      会把没判全、没打成分的那几篇一起说成过了。不报分数。
    · 没打成分的(judge_status 不是 ok、正文太短、跳过的): 一句带过, 不用重试, 从来不算过。这一句**不看是哪种失败** ——
      没接判定、超时、出境口径挡下, 回包除了 judge 块之外一个字都不变(test_commit_result_is_identical_whatever_the_judge_does)。
    纯函数, 不抛: 判定块是怎么来的(整批失败时只有 error、没有 results)都能写出一句。
    """
    judge = judge if isinstance(judge, dict) else {}
    rows = [r for r in (judge.get("results") or []) if isinstance(r, dict)]
    scored = [r for r in rows if r.get("judge_status") == judge_client.JUDGE_OK and r.get("score") is not None]
    def _to_fix(r: dict) -> bool:
        return bool(r.get("fixes") or r.get("hard_fails") or r.get("more_fixes"))
    flagged = [r for r in scored if _to_fix(r)]
    unjudged = [r for r in scored if not _to_fix(r) and r.get("unjudged")]
    clean = len(scored) - len(flagged) - len(unjudged)
    unscored = len(rows) - len(scored) + len(judge.get("skipped") or [])
    revised = set(revised or ())
    to_fix = [r for r in flagged if r.get("index") not in revised]
    fixed_once = [r for r in flagged if r.get("index") in revised]
    parts: list[str] = []
    if to_fix:
        idx = "、".join(str(r.get("index")) for r in to_fix)
        parts.append(f"参考分(不拦交付): judge.results 里 index 是 {idx} 的 {len(to_fix)} 篇有要改的地方(查出了合规问题) —— "
                     "不用等用户说, 自己照各自的 fixes 改一轮(sure=false 拿不准的也改; 没有 fixes 的照 hard_fails 里没过的那一条改): "
                     "这次要调 check_rules 的先调完, 和它的「必须改」放在同一轮改; 改过的那几篇带 replaces_version_id 先过 "
                     "check_drafts、再调 score_drafts, 交给用户的是改好的那一版, 交付那条回复里一句话说清改了哪篇的哪里。不用报分数。")
    if fixed_once:
        idx = "、".join(str(r.get("index")) for r in fixed_once)
        parts.append((f"另外 index 是 {idx} 的" if to_fix else f"参考分(不拦交付): judge.results 里 index 是 {idx} 的")
                     + f" {len(fixed_once)} 篇是这次改过重存的, 还查出了合规问题: 改一轮就够, 不再接着改 —— 跟用户照实说一句"
                     "还查出了哪一句、犯了哪条(sure=false 的说是拿不准), 不用报分数。")
    if unjudged:
        idx = "、".join(str(r.get("index")) for r in unjudged)
        parts.append((f"另外 index 是 {idx} 的" if flagged else f"judge.results 里 index 是 {idx} 的")
                     + f" {len(unjudged)} 篇有几道硬约束这次没判出来, 不能说都过了; 不影响交付, 不用重试: "
                     "跟用户提一句就行, 不用报分数。")
    if clean:
        if flagged or unjudged or unscored:
            parts.append((f"另外 {clean} 篇" if flagged or unjudged else f"这 {clean} 篇")
                         + "没查出要改的地方, 不用逐篇说, 也不用报分数。")
        else:
            parts.append(f"这 {clean} 篇合规检查都过了: 整批跟用户说一句「合规检查都过了」就行, 不用报分数, 也不用逐篇说。")
    if unscored or not (flagged or unjudged or clean):
        parts.append((f"{unscored} 篇" if unscored else "这批") + "这次没打成参考分(不影响存档和交付): "
                     "跟用户提一句就行, 不用重试。")
    hinted = [r for r in rows if r.get("layer_hint")]
    if hinted:
        # 贴型(2026-11-03, _add_layer_hints): 卡上的贴型和判出来的产品角色对不上 —— 只是参考, 不算要改的地方
        idx = "、".join(str(r.get("index")) for r in hinted)
        parts.append(f"index 是 {idx} 的 {len(hinted)} 篇带了 layer_hint(卡上的贴型和判出来的产品角色对不上): 照那一句跟用户"
                     "提一下, 只是参考, 用户觉得没问题就不用改。")
    return "".join(parts)


def _with_score_report(next_step: str | None, judge: dict | None, revised=frozenset()) -> str | None:
    """把 _score_report_step 那句接在 next_step 开头那句(ARCHIVED_STEP_HEAD)后面。没有 next_step(一篇都没存进去)就不加。
    ``revised``: 这次改过重存的那几篇的下标(见 _score_report_step)。"""
    if not next_step or not next_step.startswith(ARCHIVED_STEP_HEAD):
        return next_step
    try:
        step = _score_report_step(judge, revised=revised) if revised else _score_report_step(judge)
    except Exception:                                   # noqa: BLE001 — 存档已经成功, 这一句写不出来也不能把回包弄坏
        logger.warning("score_drafts: 参考分那句没写出来, next_step 不带它", exc_info=True)
        return next_step
    return ARCHIVED_STEP_HEAD + step + next_step[len(ARCHIVED_STEP_HEAD):]

# 参考分怎么算(写给人看的口径, 协议里同一句): 满分 100; Jev 有把握(p ≥ SCORE_SURE_P)的硬伤每条 -25,
# 拿不准的每条 -8, 有硬约束没判出答案的每条 -10; 正文太短判不了的不给分(score=None)。
# 线上 10-19 实查: 影子期判出的 7 条硬伤 p 全在 0.54~0.69 —— 一条都不算"有把握", 所以拿不准的必须单独一档,
# 不然一个 0.55 的疑似就能把一篇好稿打到 75。
SCORE_SURE_P = 0.7
SCORE_MAX_FIXES = 3
_SCORE_PENALTY_SURE = 25
_SCORE_PENALTY_UNSURE = 8
_SCORE_PENALTY_UNJUDGED = 10

# 数据出境口径里唯一"未发布稿整篇不发"的品类(docs/00 #7)。一个写作台项目对着几个
# TV 项目、品类又不一致时, 只要其中有它就按它报 —— 出境这件事上宁严勿松。
_RX_CATEGORY = "处方药"


def _ms_since(t0: float) -> int:
    return int((time.monotonic() - t0) * 1000)


# commit 段里各步的名字(W-21, 10-30): 按执行顺序, 「other」是 commit 段减去这些之后剩的(拼回包、算提示语、放锁)。
COMMIT_PARTS = ("access", "replace_prep", "embed", "gate", "fingerprints", "restore", "replace_versions", "arm",
                "mint", "consume", "snapshots", "key_check", "angle_debt", "other")


def _lap(parts: dict, key: str, since: float) -> float:
    """把 since 到现在的毫秒数累加进 ``parts[key]``, 回现在, 下一步从这里接着量(W-21)。

    一段接一段地量、中间不留缝, 各步加起来 + other 就是 phase_ms.commit; 哪一步慢一眼看得出, 不用再猜。"""
    now = time.monotonic()
    parts[key] = parts.get(key, 0) + int((now - since) * 1000)
    return now


def _judge_targets(drafts: list[dict], titles: list[str], bodies: list[str],
                   inserted_idx: set[int], replace: dict, replaced_ok: dict,
                   minted_ids: dict, minted_ok) -> tuple[list[dict], list[dict]]:
    """这次入库里**哪几篇要判**、各自的 subject_id。返回 ``(targets, skipped)``。

    subject_id 必须是一条**真实存在**的 ``versions.id``: 账本按它 JOIN 回写作台,
    指到不存在的行就等于白判(而且判的钱照花)。所以:

      · 调用方自带 ``version_id`` 的(UI 生成的稿, 库里本来就有那一版)用它自己的。
        ⚠️ 这些**不在** ``out["version_ids"]`` 里(那里只报这次新建的身份), 照
        version_ids 判会把它们整批漏掉 —— 设计审查 2026-09-23 §5 指出的就是这个。
        但这个 id 是调用方说的, 入库这条路径从没核过它是不是本项目的一版: 这里只标上
        ``caller_supplied``, 发之前由 ``_judge_owned_only`` 按本项目查一遍, 查不到的不发;
      · 新稿只判 ``minted_ok`` 里的: ``identity_error`` 时没建成的那几条只有指纹、
        没有 versions 行, **跳过**;
      · 改稿替换只判真挂上了旧 item 的(``replaced_ok``), 挂失败的同理跳过;
      · 正文为空的跳过: 只有标题判不出东西(fq 全部 text_too_short), 平台题却可能对着
        一个标题给出硬伤(设计审查 §6 · loop.judge_draft 空正文那条)。

    只看入库成功的(``inserted_idx``): 被拒的没有交付, 不该在账本里留答案。
    这里不查库 —— 要查的(归属、项目号、品类)都在 ``_judge_committed`` 的截止之内查。
    """
    minted_ok = set(minted_ok)
    targets: list[dict] = []
    skipped: list[dict] = []
    for i in sorted(inserted_idx):
        d = drafts[i]
        caller_supplied = False
        if i in replace:
            if i not in replaced_ok:
                skipped.append({"index": i, "reason": "replace_failed",
                                "detail": "新指纹入了库但没挂到旧稿上, 这一版没有 versions 行"})
                continue
            vid = minted_ids[i]
        elif d.get("version_id"):
            vid = str(d["version_id"])
            caller_supplied = True
        elif minted_ids.get(i) in minted_ok:
            vid = minted_ids[i]
        else:
            skipped.append({"index": i, "reason": "identity_error",
                            "detail": "指纹入了库, 但 items/versions 没建成 —— 账本的 "
                                      "subject_id 会指向不存在的行"})
            continue
        if not (bodies[i] or "").strip():
            skipped.append({"index": i, "version_id": vid, "reason": "empty_body",
                            "detail": "只有标题, 判不出东西"})
            continue
        targets.append({"index": i, "version_id": vid, "caller_supplied": caller_supplied,
                        "title": titles[i], "body": bodies[i]})
    return targets, skipped


# 调用方自带的 version_id 在本项目里查不到(不存在 / 别的项目的 / 不是 UUID)时 skipped 的 reason。
JUDGE_SKIP_NOT_IN_PROJECT = "version_not_in_project"


def _judge_owned_only(client, project_id: str, targets: list[dict]
                      ) -> tuple[list[dict], list[dict], list[tuple[dict, dict]]]:
    """调用方自带的 version_id, 发之前先按**本项目**核一遍(codex review P1 on #92)。
    返回 ``(send, skipped, failed)``: 要发的 / 不发且记进 skipped 的 / 查库失败没发的
    (``(target, 结局)``)。

    judge 收到 ``write=true`` 就按 subject_id 把答案写进 TV 账本。而 commit_drafts 对调用方
    带来的 version_id 一向照单全收(写进指纹、拿去销账), 从没核过(2026-11-02 外部审计 11-02 F05 之后入库前就核了 ——
    _caller_version_problems, 核不上的按 version_lookup 拒、到不了这里; 这一道留着防万一)。判定这里再照单全收:

      · 过期的 / 抄错的 UUID → 账本里多出一组挂在不存在的 ``aw_version`` 上的答案(孤儿行),
        JOIN 回写作台永远 JOIN 不上, 判的钱白花;
      · **别的项目**的 version_id → 这篇稿子的判定记到了那个项目的那一版名下, 张冠李戴 ——
        那一版自己的答案也跟着被搅乱(账本主键含 subject_id)。

    所以走 ``store.items_for_versions``: ``_prepare_replacements`` 核 ``replaces_version_id``
    用的同一个按项目钉死归属的查询(``items!inner → batches!inner`` 再 ``.eq`` project_id,
    别的项目的 id 根本查不出来)。查不到的记 ``skipped``(``reason = version_not_in_project``),
    不发。本次新建的 id(新稿、替换稿)是这次调用自己在本项目里建的, 不用查。

      · 不是合法 UUID 的不送进查询(同 ``_is_uuid``: 一个坏值会让 PG 在解析阶段拒掉整条
        IN 查询, 连累同批的好 id), 直接记 version_not_in_project;
      · 发出去的是库里的规范写法(小写带连字符): 调用方写成大写或不带连字符 PG 照认,
        账本按文本 JOIN 就对不上了;
      · 归属查询本身失败: 这几篇**不发**(不知道是不是本项目的, 就不能拿它写账本), 记
        ``error``; 本次新建的照发 —— 一次查询故障不该连累它们。
    """
    theirs = [t for t in targets if t.get("caller_supplied")]
    if not theirs:
        return list(targets), [], []
    canon = {t["index"]: str(uuid.UUID(str(t["version_id"])))
             for t in theirs if _is_uuid(t["version_id"])}
    known: dict[str, dict] = {}
    lookup_error = None
    if canon:
        try:
            known = store.items_for_versions(client, project_id, sorted(set(canon.values())))
        except Exception as exc:                        # noqa: BLE001 — 查不了就不发, 不抛
            logger.exception("commit_drafts: 核对自带 version_id 的归属失败(project=%s) "
                             "—— 这几篇不判, 入库不受影响", project_id)
            lookup_error = f"{type(exc).__name__}: {exc}"
    send: list[dict] = []
    skipped: list[dict] = []
    failed: list[tuple[dict, dict]] = []
    for t in targets:
        if not t.get("caller_supplied"):
            send.append(t)
            continue
        vid = canon.get(t["index"])
        if vid is None:
            skipped.append({"index": t["index"], "version_id": t["version_id"],
                            "reason": JUDGE_SKIP_NOT_IN_PROJECT,
                            "detail": "调用方带的 version_id 不是合法的 UUID, 不会是本项目的版本"})
        elif lookup_error:
            failed.append((t, judge_client.result(
                judge_client.JUDGE_ERROR,
                detail=f"核对自带 version_id 是不是本项目的版本时查库失败({lookup_error}), 这篇没发")))
        elif vid in known:
            send.append({**t, "version_id": vid})
        else:
            skipped.append({"index": t["index"], "version_id": t["version_id"],
                            "reason": JUDGE_SKIP_NOT_IN_PROJECT,
                            "detail": ("调用方带的 version_id 不是本项目里的版本(不存在, 或属于别的"
                                       "项目) —— 发出去 judge 会把答案写到不存在或别人的版本名下")})
    return send, skipped, failed


_JUDGE_PROJECT_CTX_TTL_SEC = 600.0     # D-232 W5: 同 _project_tv_ids 的 10 分钟进程内 TTL
_JUDGE_PROJECT_CTX_MEMO: dict[str, tuple[float, dict]] = {}
_JUDGE_PROJECT_CTX_LOCK = threading.Lock()


def _judge_project_context(client, project_id: str) -> dict:
    """D-232 W5: 10 分钟进程内缓存包装(同 _project_tv_ids 的 TTL): score_drafts 与 check_rules 不再每次都跨 schema
    查 tv_project_map / TV 品类。缓存的是一份拷贝, 调用方改了也不串。"""
    pid = str(project_id or "").strip()
    if pid:
        now = time.monotonic()
        with _JUDGE_PROJECT_CTX_LOCK:
            hit = _JUDGE_PROJECT_CTX_MEMO.get(pid)
            if hit is not None and now - hit[0] < _JUDGE_PROJECT_CTX_TTL_SEC:
                return copy.deepcopy(hit[1])
    result = _judge_project_context_read(client, project_id)
    # 只缓存真的查到了项目号 / 品类的(有映射的)结果: 没接 tv_project_map 的 not_configured 不缓存 —— 负责人刚补上
    # tv-map add 之后下一次调用立刻生效, 也不会把「没映射」在进程里记 10 分钟(检查和发题都照旧说没接)。
    if pid and isinstance(result, dict) and result.get("project") is not None:
        with _JUDGE_PROJECT_CTX_LOCK:
            _JUDGE_PROJECT_CTX_MEMO[pid] = (time.monotonic(), copy.deepcopy(result))
    return result


def _judge_project_context_read(client, project_id: str) -> dict:
    """judge 要的项目号与品类: 写作台项目 → ``tv_project_map`` → TV 项目号 →
    ``truth_vault.projects.category``。

    返回 ``{"project", "category", "status", "detail"}``; ``project`` 为 None 时这次
    **不发**, ``status`` / ``detail`` 说明原因。

    为什么不拿写作台的 UUID 凑一个 project: judge 的出境口径(docs/00 #7)按 TV 的项目号
    认项目, UUID 它认不出来 —— 认不出来的项目它只能按「未清关」跑通用层 + 平台层, 而那
    恰好漏掉了「处方药项目的未发布稿不跑」: 一个没接 tv-map 的处方药项目, 稿子会照样发给
    Jev。所以没有映射就不发, 记 ``not_configured``, 补救是 ``tv-map add``(与 tv-sync
    同一张表, 接上它这两件事一起好)。

    多个 TV 项目时取补录目标那一行(``ingest_target``), 没有就按项目号排第一个; 品类
    只要有一个是处方药就报处方药(见 ``_RX_CATEGORY``)。品类读不到就只发项目号。

    ``detail`` 会原样进 score_drafts / judge_draft / check_rules 的返回值, 是念给写手的那一句, 所以只说"这次判不了、
    不影响什么"; 补救命令和异常原文进日志和 ``ops_detail``(只给 CLI 的 compile-rules 打印, 2026-10-30 发布收尾)。

    ⚠️ 这两次查库会卡: 只许在 ``_judge_committed`` 的工作线程里、共同截止之内调。
    """
    try:
        maps = [m for m in store.tv_projects_of(client, project_id) if m.get("tv_project_id")]
    except Exception as exc:                            # noqa: BLE001 — 009 没跑 / 库故障
        ops = f"查 tv_project_map 失败({type(exc).__name__}: {exc})"
        logger.warning("judge: %s (project=%s), 这次一篇都不发", ops, project_id)
        return {"project": None, "category": None, "status": judge_client.JUDGE_ERROR,
                "detail": "这次没查到项目对照, 判不了; 已记下, 不影响存档和交付, 不用重试。",
                "ops_detail": ops}
    if not maps:
        ops = ("这个项目没接 tv_project_map, 判不出 TV 项目号与品类 —— 数据出境口径(docs/00 #7)下不发。"
               f"补救: python -m deskcore.cli tv-map add --tv-project <TV 项目号> --project {project_id}")
        logger.warning("judge: %s", ops)
        return {"project": None, "category": None,
                "status": judge_client.JUDGE_NOT_CONFIGURED,
                "detail": "这个项目还没接上判定服务, 这次判不了; 已记下, 不影响存档和交付, 不用你做什么。",
                "ops_detail": ops}
    maps.sort(key=lambda m: (not m.get("ingest_target"), str(m["tv_project_id"])))
    project = str(maps[0]["tv_project_id"])
    cats = store.tv_project_categories(client, [m["tv_project_id"] for m in maps])
    category = _RX_CATEGORY if _RX_CATEGORY in cats.values() else cats.get(project)
    return {"project": project, "category": category, "status": None, "detail": ""}


_JUDGE_ROW_KEYS = ("judge_status", "passed", "hard_fails", "calls", "written",
                   "policy", "elapsed_ms", "http_status", "detail")

_JUDGE_BLOCK_TEXT_MAX = 300
JUDGE_PRODUCT_ROLE_KEY = "_product_role"
# 判是判出来了、账本没写进去的那一篇(外部评审 11-04 F04): judge_client 带回来的 write_error。私有键, 只给 batch_metrics,
# commit_drafts 拿到判定块就摘下来(_pop_judge_ledger_errors), 不进回包 —— 写手看到的分数不受影响, 少的是账本那几行
JUDGE_LEDGER_ERROR_KEY = "_ledger_error"


def _is_sure(p) -> bool:
    return isinstance(p, (int, float)) and not isinstance(p, bool) and p >= SCORE_SURE_P


def draft_score(res: dict) -> dict:
    """一篇的参考分与修改建议(口径见 SCORE_SURE_P 那段)。只在 judge_status=ok 时有意义; 其余回 {}。

    返回 ``{"score", "fixes", "more_fixes"?, "unjudged"?, "why"?}``。fixes 来自 judge 的修改单(只说哪一句犯了哪条,
    不给改法): 有把握的排前面, 同档按概率从高到低, 最多 SCORE_MAX_FIXES 条; 剩下的只报条数。
    """
    if res.get("judge_status") != judge_client.JUDGE_OK:
        return {}
    if res.get("invalid_reason"):
        return {"score": None, "fixes": [], "why": "正文太短, 判不了"}
    fails = [h for h in (res.get("hard_fails") or []) if isinstance(h, (list, tuple)) and len(h) >= 4]
    sure = sum(1 for h in fails if _is_sure(h[3]))
    unsure = len(fails) - sure
    unjudged = int(res.get("unjudged") or 0)
    score = max(0, 100 - _SCORE_PENALTY_SURE * sure - _SCORE_PENALTY_UNSURE * unsure
                - _SCORE_PENALTY_UNJUDGED * unjudged)
    plan = [e for e in (res.get("plan") or []) if isinstance(e, dict) and e.get("instruction")]
    plan.sort(key=lambda e: (not _is_sure(e.get("p")), -(e.get("p") or 0)))
    fixes = [{"sure": _is_sure(e.get("p")), "instruction": e["instruction"]} for e in plan[:SCORE_MAX_FIXES]]
    out: dict = {"score": score, "fixes": fixes}
    # 没列出的条数按 judge 回的总数算, 不按 judge_client 截过之后留下的(codex review on aw#107)
    total = max(len(plan), int(res.get("plan_size") or 0))
    if total > len(fixes):
        out["more_fixes"] = total - len(fixes)
    if unjudged:
        out["unjudged"] = unjudged
    return out


def _judge_row(target: dict, res: dict) -> dict:
    """一篇一行。空字段不带: 这块东西每次存档都回给调用方模型, 没接 judge 的部署
    一批 20 篇就是 20 行一模一样的空壳 —— 返回值越长, 越容易把协议挤出模型的注意力
    (09-11 那次入库率掉到 22% 就是这个形状, 见 docs/deskcore.md §4.3)。
    参考分(``score`` / ``fixes``)排在最前面: 那是写手要看的; 后面几个键是给指标留的。"""
    row = {"index": target["index"], "version_id": target["version_id"],
           "judge_status": res.get("judge_status")}
    row.update(draft_score(res))
    row.update({k: res[k] for k in _JUDGE_ROW_KEYS
                if k != "judge_status" and res.get(k) not in (None, "", [], {})
                and not (k == "elapsed_ms" and not res.get(k))})   # 0 = 根本没发, 不是"很快"
    if res.get("product_role"):
        # 只给 commit_drafts 对贴型用(_add_layer_hints 一律摘掉, 不进回包和 batch_metrics)
        row[JUDGE_PRODUCT_ROLE_KEY] = res["product_role"]
    if res.get("judge_status") == judge_client.JUDGE_OK and res.get("ledger_ok") is False:
        # 存档的判定发的是 write=true: 回包带 write_error、或 written 不是整数, 答案就没(全)落进 TV 账本(同 check_rules 的
        # _ledger_write_failed)。judge_status 仍是 ok —— 判定本身成功了
        row[JUDGE_LEDGER_ERROR_KEY] = (res.get("write_error") or "回包里没有 written")[:_JUDGE_BLOCK_TEXT_MAX]
    return row


def _pop_judge_ledger_errors(judge: dict | None, project_id: str) -> dict[str, str]:
    """把判定块里每行的 JUDGE_LEDGER_ERROR_KEY 摘下来(不进回包), 回 ``{version_id: 原因}``; 有的话记一条 WARNING 和一条
    ``deskcore_commit_judge_ledger`` 埋点(同 check_rules 的 deskcore_check_rules_ledger)。"""
    out: dict[str, str] = {}
    for row in (judge or {}).get("results") or []:
        if isinstance(row, dict):
            err = row.pop(JUDGE_LEDGER_ERROR_KEY, None)
            if err:
                out[str(row.get("version_id"))] = err
    if out:
        logger.warning("score_drafts: %d 篇判出来了、答案没落进 TV 账本(project=%s): %s", len(out), project_id,
                       "; ".join(f"{vid}: {err}" for vid, err in list(out.items())[:5]))
        try:
            import telemetry
            telemetry.log_event("deskcore_commit_judge_ledger", project_id=project_id,
                                judge_ledger_errors=len(out), version_ids=list(out)[:20])
        except Exception:                               # noqa: BLE001 — 埋点不能拖垮存档
            pass
    return out


# 判定块里只给 batch_metrics 的那一项(2026-10-30 复审): 整批没发出去的工程原因(没配哪个变量、没接哪张表、查库卡在哪)。
# G1 之后 ``detail`` 是念给写手的一句话, 原因原来就这样从 batch_metrics.meta.judge_detail 里丢了。commit_drafts 拿到判定块
# 之后先把它摘下来(不进回包), 交给 _record_commit_metrics。
JUDGE_OPS_DETAIL_KEY = "_ops_detail"


def _judge_block(rows: list[dict], skipped: list[dict], *, project: str | None = None,
                 category: str | None = None, detail: str | None = None,
                 error: str | None = None, ops_detail: str | None = None) -> dict:
    """``detail``: 整批一个都没发出去时的原因(没配 / 没接 tv-map / 查库超时), 只说一次, 是念给写手的那一句。
    ``ops_detail``: 同一件事的工程原因, 放在 ``JUDGE_OPS_DETAIL_KEY`` 下, 只进 batch_metrics(见那个常量上面那段)。

    ``detail`` / ``error`` / ``ops_detail`` 里可能是异常原文, 一路进返回值和 batch_metrics: 先脱敏、再截断
    (反过来的话, 跨在截断点上的 key 只剩半截, 值级脱敏认不出来)。每篇那一行的 detail
    由 ``judge_client.result`` 按同一个顺序处理过了。
    """
    summary: dict[str, int] = {}
    for r in rows:
        summary[r["judge_status"]] = summary.get(r["judge_status"], 0) + 1
    block = {"visible": True, "note": SCORE_NOTE, "project": project,
             "category": category, "summary": summary, "results": rows,
             "skipped": skipped}
    if detail:
        block["detail"] = mask_secrets(detail)[:_JUDGE_BLOCK_TEXT_MAX]
    if error:
        block["error"] = mask_secrets(error)[:_JUDGE_BLOCK_TEXT_MAX]
    if ops_detail:
        block[JUDGE_OPS_DETAIL_KEY] = mask_secrets(ops_detail)[:_JUDGE_BLOCK_TEXT_MAX]
    return block


def _judge_committed(client, project_id: str, targets: list[dict],
                     skipped: list[dict], budget: Optional[float] = None) -> dict:
    """把 targets 并行发给 judge, **整批共用一个截止时间**。逐篇兜底, 不抛。

    共同截止(``JUDGE_TIMEOUT_SEC``, 默认 8 秒)而不是每篇各 8 秒: 串行的话 10 篇就是
    80 秒, 远过 MCP 客户端实测能容忍的 ~22 秒(config.py LIBRARIAN_TIMEOUT_SEC 那段)。
    到点没回的记 ``timeout``; 还在排队没开跑的直接取消, 不会再发出去; 已经在飞的那几个
    不等, 由 requests 自己的超时收尾(连接 ≤ 3 秒 + 读 ≤ 截止), 线程随后自然退出。
    ⚠️ 记成 timeout 的那篇, judge 那边可能照样判完并写了账本 —— timeout 只说明写作台
    这边没等到, 不说明账本里没有。

    ── 截止从发之前的查库就开始算(codex review P2 on #92)────────────────
    发之前要查三样: ``tv_project_map``(TV 项目号)、``truth_vault.projects``(品类, 跨
    schema)、调用方自带 version_id 的归属(``_judge_owned_only``)。原来前两样在截止**之外**、
    在调用线程里同步查 —— 而 PostgREST 客户端的默认超时是 120 秒: 库那边一卡, 一次**已经
    入库成功**的 commit 就挂着远远过了 8 秒, MCP 客户端 ~22 秒放弃, 调用方看到的是失败,
    回头一重试就撞上自己刚写进去的指纹。现在三样都在工作线程里查、算进同一个截止:
    到点没查完 → 整批记 ``timeout``、一篇都不发, commit 照常返回; 查完了 → 判定只拿剩下的
    时间。卡住的那个线程由 PostgREST 自己的超时收尾, 它回来之后也不会再发任何东西 ——
    发请求只在本函数里、截止之内。

    ── ``budget``: 调用方按整次 commit 的回包目标算好的截止(J-08)──────────────
    不给就是 ``JUDGE_TIMEOUT_SEC``。commit_drafts 给的是 min(JUDGE_TIMEOUT_SEC, 回包目标 − 入库
    已用 − 跨项目检查), 入库慢的那批判定就少等; 不到 ``_JUDGE_MIN_BUDGET_SEC`` 一篇不发、一次库
    不查, 整批记 ``timeout``。
    """
    if not targets:
        return _judge_block([], skipped)
    if not judge_client.configured():
        # 没配就一个请求都不发、一次库都不查 —— 没接 judge 的部署与改动前完全一样。
        nc = judge_client.result(judge_client.JUDGE_NOT_CONFIGURED)
        # 没配是部署层面的事(judge_status=not_configured 已经落进 batch_metrics), 写手那边只说没打成分
        return _judge_block([_judge_row(t, nc) for t in targets], skipped,
                            detail="这个写作台还没接判定服务, 这次没打分; 不影响存档和交付, 不用你做什么。",
                            ops_detail="JUDGE_URL / JUDGE_API_KEY 未配置")

    budget = judge_client.timeout_sec() if budget is None else budget
    if budget < _JUDGE_MIN_BUDGET_SEC:
        to = judge_client.result(judge_client.JUDGE_TIMEOUT)
        return _judge_block(
            [_judge_row(t, to) for t in targets], skipped,
            detail=(f"入库本身已经用掉了大部分回包时间(整次 commit 的目标 "
                    f"{config.COMMIT_RESPONSE_BUDGET_SEC:g}s), 留给判定的不到 "
                    f"{_JUDGE_MIN_BUDGET_SEC:g}s, 一篇都没发 —— 入库不受影响"))
    started = time.monotonic()
    deadline = started + budget

    def _left() -> float:
        return max(0.0, deadline - time.monotonic())

    def _prepare():
        ctx = _judge_project_context(client, project_id)
        if ctx["project"] is None:
            return ctx, [], [], []                     # 反正一篇都不发, 归属也不用查了
        return (ctx, *_judge_owned_only(client, project_id, targets))

    ex = cf.ThreadPoolExecutor(
        max_workers=max(1, min(len(targets), int(config.JUDGE_MAX_WORKERS))),
        thread_name_prefix="judge")
    send: list[dict] = []
    futs: list[cf.Future] = []
    done: set = set()
    try:
        try:
            ctx, send, not_ours, failed = ex.submit(_prepare).result(timeout=_left())
        except cf.TimeoutError:
            to = judge_client.result(judge_client.JUDGE_TIMEOUT)
            logger.warning("judge: 发之前的查库(tv_project_map / TV 品类 / 自带 version_id 的归属)在整批判定的"
                           "共同截止 %.1fs 内没查完, 一篇都没发 (project=%s)", budget, project_id)
            return _judge_block(
                [_judge_row(t, to) for t in targets], skipped,
                detail=(f"发判定之前查库超时({budget:g}s), 这次一篇都没发、没打分; 不影响存档和交付, 不用重试。"),
                ops_detail=(f"发之前的查库(tv_project_map / TV 品类 / 自带 version_id 的归属)在整批判定的共同截止 "
                            f"{budget:g}s 内没查完, 一篇都没发"))
        if ctx["project"] is None:
            res = judge_client.result(ctx["status"])
            return _judge_block([_judge_row(t, res) for t in targets], skipped,
                                detail=ctx["detail"], ops_detail=ctx.get("ops_detail"))
        skipped = sorted(skipped + not_ours, key=lambda s: s["index"])
        rows = [_judge_row(t, r) for t, r in failed]
        left = _left()
        if send and left > 0:
            payloads = [judge_client.build_draft_request(
                version_id=t["version_id"], title=t["title"], body=t["body"],
                project=ctx["project"], category=ctx["category"]) for t in send]
            futs = [ex.submit(judge_client.judge_draft, p, timeout=left) for p in payloads]
            done, _pending = cf.wait(futs, timeout=_left())
    finally:
        ex.shutdown(wait=False, cancel_futures=True)

    for k, t in enumerate(send):
        f = futs[k] if k < len(futs) else None
        if f is not None and f in done:
            try:
                res = f.result()
            except Exception as exc:                    # noqa: BLE001 — judge_draft 本不抛, 兜底
                res = judge_client.result(judge_client.JUDGE_ERROR,
                                          detail=f"{type(exc).__name__}: {exc}")
        elif f is None:
            res = judge_client.result(
                judge_client.JUDGE_TIMEOUT,
                detail=f"查库用完了整批判定的共同截止 {budget:g}s, 没来得及发")
        else:
            res = judge_client.result(
                judge_client.JUDGE_TIMEOUT, elapsed_ms=_ms_since(started),
                detail=f"整批判定的共同截止 {budget:g}s 到了还没回来(或排队没轮到)")
        rows.append(_judge_row(t, res))
    rows.sort(key=lambda r: r["index"])
    return _judge_block(rows, skipped, project=ctx["project"], category=ctx["category"])


# ── 写手侧的判稿入口(2026-10-09)──────────────────────────────────────────────
# 以前写手要在自己机器上起 judge 仓的 judge.mcp_server(stdio, 本地 checkout + 一套 JUDGE_* env + 一把发到写手
# 机器的 key); 现在并进 deskcore: 写手只有 deskcore 这一个 HTTP MCP、一把 deskcore key, 判定由 deskcore 用服务端的
# 管理 key 转发给 judge。write / return_rows 钉死 false(judge_client.build_tool_request), 账本行(含暗题)永远不到
# 写手手里; 项目号 / 品类按 tv_project_map 定(与存档时的判定同一条路 _judge_project_context, 数据出境口径
# docs/00 #7 由 judge 执行并回显在 policy)。仍然一次 LLM 调用都没有。
JUDGE_TOOL_NOTE = ("这是写后的深一层参考判定(score_drafts 存档时已经自动打过分), 不拦交付、不落账本。hard_fails / plan 拿去改稿, 改完最多再判一轮; "
                   "改出来要给用户的那一版照常先过 check_drafts 再 score_drafts(改的是存过的那篇就带 replaces_version_id)。"
                   "judge_status 不是 ok 时如实告诉用户判定这次没拿到, 查重和入库照常走。")


def _judge_tool_call(client, project_id: str, title: str, body: str, *, user_id, judge_paras: str,
                     banks, brief, hard_rules, target, validated) -> dict:
    """归属校验在两个公开函数里各自直接调(tests/test_deskcore_ownership 按 AST 认函数体里的那一次调用)。"""
    base = {"project": None, "category": None, "response": None, "http_status": None, "elapsed_ms": 0}
    if judge_paras not in judge_client.JUDGE_PARAS:
        return {**base, "judge_status": judge_client.JUDGE_BAD_REQUEST,
                "detail": f"judge_paras 只能是 {' / '.join(judge_client.JUDGE_PARAS)}"}
    if not (body or "").strip():
        return {**base, "judge_status": judge_client.JUDGE_BAD_REQUEST, "detail": "body 不能为空"}
    if not judge_client.configured():
        return {**base, "judge_status": judge_client.JUDGE_NOT_CONFIGURED,
                "detail": "这个写作台还没接判定服务, 这次判不了; 不用重试, 不用你做什么。"}
    # 项目号 / 品类的两次查库也算进同一个墙钟截止 (codex review on #95, P2): PostgREST 客户端默认 120 秒超时,
    # 库一卡这个同步工具就远超 MCP 客户端 ~22 秒的容忍, 还不会报 timeout。做法同 _judge_committed: 查库在工作线程里、
    # 到点就记 timeout 一个请求都不发; 查完了判定只拿剩下的时间。
    budget = judge_client.tool_timeout_sec()
    started = time.monotonic()
    ex = cf.ThreadPoolExecutor(max_workers=1, thread_name_prefix="judge-tool")
    try:
        try:
            ctx = ex.submit(_judge_project_context, client, project_id).result(timeout=budget)
        except cf.TimeoutError:
            logger.warning("judge_draft: 发之前的查库(tv_project_map / TV 品类)在 %.1fs 内没查完, 没发判定 "
                           "(project=%s)", budget, project_id)
            return {**base, "judge_status": judge_client.JUDGE_TIMEOUT, "elapsed_ms": _ms_since(started),
                    "detail": f"发判定之前查库超时({budget:g}s), 这次没判; 不用重试。"}
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    if ctx["project"] is None:
        return {**base, "judge_status": ctx["status"], "detail": ctx["detail"], "elapsed_ms": _ms_since(started)}
    left = budget - (time.monotonic() - started)
    if left <= 0.5:
        return {**base, "judge_status": judge_client.JUDGE_TIMEOUT, "elapsed_ms": _ms_since(started),
                "detail": f"查库用完了 {budget:g}s 的预算, 没来得及发判定"}
    payload = judge_client.build_tool_request(
        title=title, body=body, project=ctx["project"], category=ctx["category"], judge_paras=judge_paras,
        banks=banks, brief=brief, hard_rules=hard_rules, target=target, validated=validated)
    res = judge_client.judge_draft_full(payload, timeout=left)
    return {**res, "project": ctx["project"], "category": ctx["category"], "elapsed_ms": _ms_since(started)}


def _judge_tool_head(res: dict) -> dict:
    out = {"judge_status": res["judge_status"], "project": res.get("project"), "category": res.get("category"),
           "note": JUDGE_TOOL_NOTE, "elapsed_ms": res.get("elapsed_ms", 0)}
    if res["judge_status"] != judge_client.JUDGE_OK:
        out["detail"] = res.get("detail")
        if res.get("http_status") is not None:
            out["http_status"] = res["http_status"]
    return out


def judge_draft(client, project_id: str, title: str, body: str, *, user_id: str | None = None,
                team_id: str | None = None,
                judge_paras: str = "on_fail", banks: list | None = None, brief: dict | None = None,
                hard_rules: dict | None = None, target: dict | None = None,
                validated: list | None = None) -> dict:
    """判一篇稿子, 回 judge 抹掉暗题的视图(profile / hard_fails / unjudged / plan / recorded / para_stats / policy / banks /
    calls / usage)。judge_status != ok 时只回 judge_status / detail, 不抛。"""
    assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    res = _judge_tool_call(client, project_id, title, body, user_id=user_id, judge_paras=judge_paras, banks=banks,
                           brief=brief, hard_rules=hard_rules, target=target, validated=validated)
    out = _judge_tool_head(res)
    if res["judge_status"] != judge_client.JUDGE_OK:
        return out
    resp = res.get("response")
    if not isinstance(resp, dict):
        out.update(judge_status=judge_client.JUDGE_ERROR, detail="judge 回了 200 但响应体不是对象")
        return out
    resp.pop("ledger_rows", None)
    return {**resp, **out}


def repair_plan_for(client, project_id: str, title: str, body: str, *, user_id: str | None = None,
                    team_id: str | None = None,
                    banks: list | None = None, brief: dict | None = None, hard_rules: dict | None = None,
                    target: dict | None = None, validated: list | None = None) -> dict:
    """同一次 /judge_draft, 只拿修改单: plan / recorded / passed / invalid_reason / policy / calls。"""
    assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    res = _judge_tool_call(client, project_id, title, body, user_id=user_id, judge_paras="on_fail", banks=banks,
                           brief=brief, hard_rules=hard_rules, target=target, validated=validated)
    out = _judge_tool_head(res)
    if res["judge_status"] != judge_client.JUDGE_OK:
        return out
    resp = res.get("response")
    if not isinstance(resp, dict) or "plan" not in resp:
        logger.warning("repair_plan_for: judge 的 /judge_draft 响应里没有 plan(project=%s) —— 服务端版本太旧, "
                       "或 JUDGE_URL 不是 judge 服务?", project_id)
        out.update(judge_status=judge_client.JUDGE_ERROR,
                   detail="判定服务这次没给出改稿方案, 已记下; 不用重试, 不用你做什么。")
        return out
    out.update(plan=resp["plan"], recorded=resp.get("recorded", []), passed=resp.get("passed"),
               invalid_reason=resp.get("invalid_reason"), policy=resp.get("policy"), calls=resp.get("calls"))
    return out


def list_banks() -> dict:
    """judge 上可用的题库清单(名字、版本、层、公开的题目 id; 暗题只报个数)。"""
    res = judge_client.list_banks()
    out = {"judge_status": res["judge_status"], "elapsed_ms": res.get("elapsed_ms", 0)}
    if res["judge_status"] != judge_client.JUDGE_OK:
        out["detail"] = res.get("detail")
        if res.get("http_status") is not None:
            out["http_status"] = res["http_status"]
        return out
    out["banks"] = res.get("response") if isinstance(res.get("response"), list) else []
    return out


_REJECT_SCOPE_CODES = {"本批内": "in_batch", "历史": "history"}
EMPTY_BODY_FIELDS_MAX = 20


def _rejection_meta(drafts: list[dict], rejected: list[dict]) -> dict:
    """被拒的按原因计数, 给 batch_metrics.meta(W-31, 10-27)。10-26 08:09 SPX 一次 20 篇全拒(written 0),
    回包里有 rejected, 可 batch_metrics 只记了个总数, 事后查不出是闸前撞车、本批内互撞还是正文空。

    只留数和字段名, 不留标题、正文、撞上的是哪篇:
      · ``rejected_by``: gate → 篇数(pre_commit / atomic_recheck / replace_lookup / empty_body / version_lookup);
      · ``rejected_signals``: 依据的信号 → 篇数(opening / title / ngram / contain; 一篇可以有几个);
      · ``rejected_scope``: 撞的是本批内(in_batch)还是历史(history);
      · ``empty_body_fields``: 正文空的那几篇带了哪些字段名(W-30: 多半是正文放错了字段)。
    没有被拒的回 {}(meta 不多出这几个键)。"""
    if not rejected:
        return {}
    by: dict[str, int] = {}
    signals: dict[str, int] = {}
    scope: dict[str, int] = {}
    fields: set[str] = set()
    for r in rejected:
        gate = str(r.get("gate") or "unknown")
        by[gate] = by.get(gate, 0) + 1
        decided = r.get("decided_by") or []
        for sig in ([decided] if isinstance(decided, str) else decided):
            signals[str(sig)] = signals.get(str(sig), 0) + 1
        if r.get("collided_scope"):
            code = _REJECT_SCOPE_CODES.get(r["collided_scope"], "other")
            scope[code] = scope.get(code, 0) + 1
        i = r.get("index")
        if gate == "empty_body" and isinstance(i, int) and 0 <= i < len(drafts) and isinstance(drafts[i], dict):
            fields.update(str(k)[:40] for k in drafts[i])
    meta: dict = {"rejected_by": by}
    if signals:
        meta["rejected_signals"] = signals
    if scope:
        meta["rejected_scope"] = scope
    if fields:
        meta["empty_body_fields"] = sorted(fields)[:EMPTY_BODY_FIELDS_MAX]
    return meta


_SKILL_VERSION = re.compile(r"[0-9a-f]{12}")


def _skill_versions_meta(health) -> dict | None:
    """``skillcheck.health`` 的那份计数 → 存档那一行指标里的 ``skill_versions``: 近 24 小时报上来的 skill 版本里最新 / 旧版 /
    没报各几个, 旧版各是哪一版。数的是「身份 × 版本」, 团队共用一个身份时读作有几种版本在用, 不是人数(同 /skill-versions)。
    版本号只留认得出的 12 位十六进制: 认不出的那种是模型乱填的原文前 12 个字, 并进 ``other``, 原文不进指标。"""
    if not isinstance(health, dict):
        return None
    counts = health.get("writers_24h") if isinstance(health.get("writers_24h"), dict) else {}
    old: dict[str, int] = {}
    for version, n in (health.get("outdated_versions") or {}).items():
        key = version if isinstance(version, str) and _SKILL_VERSION.fullmatch(version) else "other"
        old[key] = old.get(key, 0) + int(n or 0)
    current = health.get("current")
    block = {"current": current if isinstance(current, str) and _SKILL_VERSION.fullmatch(current) else None,
             **{k: int(counts.get(k) or 0) for k in ("up_to_date", "outdated", "unknown")}}
    if old:
        block["outdated_versions"] = old
    return block


def _commit_side_meta(project_id, user_id, skill_versions) -> dict:
    """存档那一行指标里另外几小块(2026-11-11, 审计 A3 / A8 / A5; 2026-12-01 加 context), 都只有数和固定的词, 哪一块出错就不带
    哪一块。**不抛**。

      · ``flywheel_lessons``: 这一场借卡实际带出去几张经验卡、什么结局(_lessons_meta);
      · ``skill_versions``: 近 24 小时报上来的 skill 版本构成(tools 层把 skillcheck.health 的结果传进来; 没传就不带);
      · ``rule_compile``: 这个项目最近一次规则编译还有几条没编出来、是哪几种错(_rule_compile_meta; 本进程还没编过就不带);
      · ``context``(2026-12-01, §3.47): 这个项目 12 小时里最近那次简报里带的项目背景卡 {v, level}(_ctx_meta; 没带过就不带)。
        接了 TV 的项目在 W-62 窗口里中途有了卡, 读数时按它分层。
    """
    blocks: dict = {}
    for key, make in (("flywheel_lessons", lambda: _lessons_meta(project_id, user_id)),
                      ("skill_versions", lambda: _skill_versions_meta(skill_versions)),
                      ("rule_compile", lambda: _rule_compile_meta(project_id)),
                      ("context", lambda: _ctx_meta(project_id))):
        try:
            block = make()
        except Exception:                               # noqa: BLE001 — 少一小块, 不能连累这一行
            logger.warning("commit_drafts: 指标里的 %s 没算出来(project=%s)", key, project_id, exc_info=True)
            continue
        if block is not None:
            blocks[key] = block
    return blocks


def _record_commit_metrics(client, project_id: str, user_id, drafts: list[dict],
                           out: dict, *, flywheel: dict | None = None, checks: dict | None = None,
                           commit_parts: dict | None = None, judge_ops: str | None = None,
                           judge_ledger: dict | None = None, skill_versions: dict | None = None) -> tuple[str | None, dict]:
    """耗时与判定结局落一行 ``batch_metrics`` + 一行结构化日志。**不抛**。

    ``skill_versions``: tools 层传进来的 ``skillcheck.health`` 结果(见 _commit_side_meta), 只进 meta, 不进回包。

    回 ``(插进去那一行的 id, meta)``(没插成 id 是 None): 改稿的后台规则复查(AU-F07)把结果并进这份 meta 写回同一行。

    ``judge_ops``: 判定块里摘下来的工程原因(JUDGE_OPS_DETAIL_KEY), 落进 meta.judge_detail —— 回包里的 judge.detail 是念给
    写手的话, 查「为什么这批没判」要的是这一句(2026-10-30 复审)。
    ``judge_ledger``: 判出来了、答案没落进 TV 账本的那几篇(_pop_judge_ledger_errors), 记进 meta.judge[].ledger_error 和
    counters.judge_ledger_errors(外部评审 11-04 F04)。

    为什么要落库而不只打日志: 「commit_drafts 约 1~2 秒」「一批 10 篇并行也是一两秒」
    都没有样本撑着, 8 秒的截止要拿分位数重定(docs/deskcore.md §3.8 有查法)。Railway
    的日志留不久、也查不了分位数。判定的结局同理: 影子期要回答的就是"判了多少、超时多少、
    被出境口径挡了多少", 答案要在库里。
    """
    j = out.get("judge") or {}
    row_id, meta = None, {}
    try:
        counters = {"drafts": len(drafts), "written": int(out.get("written") or 0),
                    "rejected": len(out.get("rejected") or []),
                    "replaced": len(out.get("replaced") or []),
                    "judge_skipped": len(j.get("skipped") or []),
                    # 角度销账(W-31): 没带 key / 带了台账里没有的 key / 带了已经销给别的稿子的 key
                    "unattributed": int(out.get("unattributed") or 0),
                    "unknown_angle_keys": int(out.get("unknown_angle_keys") or 0),
                    "used_angle_keys": int(out.get("used_angle_keys") or 0)}
        for k, v in (j.get("summary") or {}).items():
            counters[f"judge_{k}"] = v
        judge_ledger = judge_ledger or {}
        if judge_ledger:
            counters["judge_ledger_errors"] = len(judge_ledger)
        meta = {
            "mode": "deskcore_commit",
            "batch_id": out.get("batch_id"),
            "judge_project": j.get("project"),
            "judge_category": j.get("category"),
            # 整批没发出去(没配 / 没接 tv-map / 查库超时)或判定这一步整体失败时的原因: 工程原因优先(judge_ops), 没有才用
            # 回包里那句(预算不够这种, detail 本身就是原因)
            "judge_detail": ((judge_ops or j.get("error") or j.get("detail") or "")[:300] or None),
            # 只留判定的结局, 不留题目细节 —— 答案本身在 TV 账本里, 这里要回答的是
            # "发出去了没有、怎么收场的"。
            "judge": [{"version_id": r.get("version_id"), "status": r.get("judge_status"),
                       "passed": r.get("passed"), "score": r.get("score"),
                       "fixes": len(r.get("fixes") or []) + int(r.get("more_fixes") or 0),
                       "hard_fails": [h[1] for h in (r.get("hard_fails") or [])
                                      if isinstance(h, (list, tuple)) and len(h) > 1],
                       "calls": r.get("calls"), "written": r.get("written"),
                       "elapsed_ms": r.get("elapsed_ms"),
                       "detail": (r.get("detail") or "")[:200] or None,
                       **({"ledger_error": judge_ledger[str(r.get("version_id"))][:200]}
                          if str(r.get("version_id")) in judge_ledger else {})}
                      for r in (j.get("results") or [])],
            "judge_skipped": [{"index": s.get("index"), "reason": s.get("reason")}
                              for s in (j.get("skipped") or [])],
            # D-232 W6(Codex P2): 这次带 replaces_version_id 改过重存的版本 id —— 当期首轮质量统计要剔掉它们的评分
            "revised_version_ids": [str(r.get("version_id") or "") for r in (out.get("replaced") or [])
                                    if isinstance(r, dict) and r.get("version_id")],
            "project_isolation": out.get("project_isolation") or {},
            # commit 段按步拆开的毫秒数(W-21, COMMIT_PARTS 的顺序), 加起来 = phase_ms.commit。不放 phase_ms: 那里各段加起来 = total
            "commit_parts_ms": {k: int(commit_parts[k]) for k in COMMIT_PARTS if k in (commit_parts or {})},
            # 飞轮分臂 (docs/28 §7.4): 这次的臂、改稿挂到的旧 item、没能在旧 batch 上标 mixed 的 item ——
            # batch.params 之外的第二份记录, 分析对照组时据此剔除跨臂改过的批次
            **(flywheel or {}),
            # 交付版式与代码查规则(10-20): 拼了没有、几条问题, 查了几条规则、命中几次 —— 只留数, 不留稿子
            **(checks or {}),
            # 被拒的按原因计数(W-31: 10-26 08:09 SPX 20 篇全拒、written 0, 事后查不出为什么)
            **_rejection_meta(drafts, out.get("rejected") or []),
            # 2026-11-11: 借卡带出去几张卡、skill 版本构成、规则还有几条没编出来 —— 只留数(见 _commit_side_meta)
            **_commit_side_meta(project_id, user_id, skill_versions),
            # 2026-11-17: 这次存档是哪个客户端(clientmark, §3.37)。改稿加的版本落在原来那个 batch 里, 那个 batch 的
            # params.client_mark 说的是当初写它的客户端; 改稿是谁改的看这一行
            clientmark.KEY: clientmark.current().as_dict(),
        }
        if out.get("angle_key_mismatch"):
            # 哪几篇的 key 对不上、错在哪、多长 —— 不留 key 本身(模型编的长串可能是一句描述)
            meta["angle_key_mismatch"] = [{"index": p.get("index"), "problem": p.get("problem"),
                                           "length": p.get("length")} for p in out["angle_key_mismatch"]]
        row_id = store.insert_commit_metrics(client, project_id=project_id, user_id=str(user_id),
                                             phase_ms=out.get("phase_ms") or {},
                                             counters=counters, meta=meta)
    except Exception:                                   # noqa: BLE001 — 埋点不能拖垮入库
        logger.exception("commit_drafts: 指标落库失败(project=%s) —— 入库不受影响",
                         project_id)
        row_id = None
    try:
        import telemetry
        telemetry.log_event("deskcore_commit", project_id=project_id,
                            drafts=len(drafts), written=out.get("written"),
                            elapsed_ms=out.get("elapsed_ms"),
                            phase_ms=out.get("phase_ms"),
                            commit_parts_ms=commit_parts or {},
                            judge=j.get("summary"), judge_skipped=len(j.get("skipped") or []),
                            project_isolation_status=(out.get("project_isolation") or {}).get("status"),
                            project_isolation_flags=len((out.get("project_isolation") or {}).get("flags") or []),
                            rule_check_hits=((checks or {}).get("rule_checks") or {}).get("hits"))
    except Exception:                                   # noqa: BLE001
        pass
    return row_id, meta


# ── 改稿的后台规则复查(AU-F07, 2026-11-04) ────────────────────────────────────────────────────────────
# 带 replaces_version_id 改过重存的那几版不进 check_rules_version_ids(改一轮就够, 协议和 check_rules 都这么说), 编译好的
# 语义规则(Jev 规则题 + 编出来的代码检查)就一直没查过它们 —— 改稿照样过查重、Jev 参考分和人手设的代码检查, 只缺这一样
# (审计 11-02 F07, 记过的取舍)。W-42 之后合规问题由 AI 自己改, 改稿会变多, 所以存完档在后台对这几版跑一次 check_rules,
# 摘成只有数和规则 id 的一小块, 并进这次存档那一行 batch_metrics 的 meta.revision_rule_recheck, 只给复盘看:
# 不进回包、不转给写手、不叫模型再改。和 check_rules 同一个函数, 照样写 Jev 的规则题账本(run_tag=shadow-rules)、缺编译
# 结果照样触发后台补编。一个工作线程, 名额 _REVISION_RECHECK_SLOTS 个、从投进去占到跑完: 同时最多 4 次(1 次在跑、3 次排着),
# 第 5 次就不跑(记日志); 进程重启丢掉排着的,
# 这一行就没有这个键 —— 复盘时没有这个键 = 没复查, 不是复查过了。
# 测试里默认关掉(tests/conftest.py 把池子换成 None): 后台线程在用例跑完之后还往同一个假件上发请求, 数请求的断言会时红时绿;
# 要测它的用例自己换成就地跑的池子。
_REVISION_RECHECK_POOL: list = [cf.ThreadPoolExecutor(max_workers=1, thread_name_prefix="revision-recheck")]
_REVISION_RECHECK_SLOTS = threading.BoundedSemaphore(4)
_RECHECK_MAX_RULE_IDS = 12


# 存档那一行指标的 meta 现在有两个后台活往回写(改稿复查、人感题影子判定, 各在各的线程上)。两边拿的是同一个 meta 对象,
# 写的时候握着这把锁、把自己那一块放进去再整份写回: 谁后写都带着先写的那一块, 不会互相盖掉。
_METRICS_META_LOCK = threading.Lock()


def _merge_metrics_block(client, row_id: str, meta: dict, key: str, block: dict) -> None:
    """把 ``block`` 放进 ``meta[key]``(就地改), 整份写回 batch_metrics 那一行。异常原样上抛, 调用方自己吞。"""
    with _METRICS_META_LOCK:
        meta[key] = block
        store.update_commit_metrics_meta(client, row_id, dict(meta))


def _recheck_digest(results: list[dict]) -> dict:
    """几次 check_rules 的回包 → meta 里那一小块。只留状态、条数、每版的计数和没守住的规则 id, 不留稿子、规则原文和
    Jev 指出的句子(同 batch_metrics「只留数, 不留稿子」)。"""
    keys = ("must_fix", "suggest", "unsure", "not_finished", "unjudged", "code_unchecked", "empty_body")
    total = {k: 0 for k in keys}
    statuses: list[str] = []
    versions: list[dict] = []
    uncompiled = 0
    excluded = 0
    for res in results:
        statuses.append(str(res.get("status") or "unknown"))
        uncompiled = max(uncompiled, int(res.get("uncompiled_rules") or 0))
        excluded += len(res.get("excluded") or [])
        for k in keys:
            total[k] += int((res.get("summary") or {}).get(k) or 0)
        for v in res.get("versions") or []:
            counts = v.get("counts") or {}
            row = {"version_id": v.get("version_id"), "judge_status": v.get("judge_status"),
                   "must_fix": int(counts.get("must_fix") or 0), "suggest": int(counts.get("suggest") or 0),
                   "unsure": int(counts.get("unsure") or 0)}
            ids = [str(e.get("rule_id")) for e in v.get("violations") or [] if e.get("rule_id") is not None]
            if ids:
                row["rule_ids"] = ids[:_RECHECK_MAX_RULE_IDS]
            versions.append(row)
    status = ("error" if "error" in statuses else
              "checked" if "checked" in statuses else (statuses[0] if statuses else "unknown"))
    out = {"status": status, **{k: v for k, v in total.items() if v or k in ("must_fix", "suggest", "unsure")},
           "uncompiled_rules": uncompiled, "versions": versions}
    if excluded:
        out["excluded"] = excluded
    return out


# check_rules 读封面文案的那一小份数(2026-12-02, §3.48): 读到几篇 / 没读成。只有后台的改稿复查放一个 dict 进来收(并进它那一行
# batch_metrics); 写手调的那次没人收, 只有日志 —— 回包一个字不变。
_COVER_METRICS: contextvars.ContextVar[dict | None] = contextvars.ContextVar("deskcore_check_rules_cover", default=None)


def _revision_rule_recheck(client, project_id: str, user_id, version_ids: list[str], tactic: str,
                           row_id: str, meta: dict, team_id: str | None = None) -> dict:
    """后台跑: 对改过重存的那几版 check_rules(一次 CHECK_RULES_MAX_VERSIONS 篇, 剩下的接着查), 结果并进 meta 写回那一行。
    **不抛**; 回写进去的那一块(测试用)。"""
    started = time.monotonic()
    results: list[dict] = []
    ids = list(version_ids)
    cover: dict = {}                                    # 封面文案读到几篇 / 没读成(check_rules 填, 有才进这一块)
    token = _COVER_METRICS.set(cover)
    try:
        while ids:
            res = check_rules(client, project_id, ids, user_id=user_id, team_id=team_id, tactic=tactic or "")
            results.append(res)
            rest = res.get("remaining_version_ids") or []
            if len(rest) >= len(ids):                    # 防万一: 剩下的没变少就不再转
                break
            ids = list(rest)
        block = _recheck_digest(results)
        block.update(cover)
    except Exception as exc:                            # noqa: BLE001 — 只给复盘的后台活, 绝不冒泡
        logger.warning("改稿规则复查没跑成(project=%s, versions=%d)", project_id, len(version_ids), exc_info=True)
        block = {"status": "error", "error": mask_secrets(f"{type(exc).__name__}: {exc}")[:_JUDGE_BLOCK_TEXT_MAX]}
    finally:
        _COVER_METRICS.reset(token)
    block.update(revised=len(version_ids), elapsed_ms=_ms_since(started),
                 at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    try:
        _merge_metrics_block(client, row_id, meta if isinstance(meta, dict) else {}, "revision_rule_recheck", block)
    except Exception:                                   # noqa: BLE001
        logger.warning("改稿规则复查的结果没写回 batch_metrics(project=%s, row=%s)", project_id, row_id, exc_info=True)
    else:
        logger.info("改稿规则复查(project=%s): %d 版, status=%s, 必须改 %s 条, 建议改 %s 条", project_id,
                    len(version_ids), block.get("status"), block.get("must_fix", 0), block.get("suggest", 0))
    return block


def _schedule_revision_recheck(client, project_id: str, user_id, out: dict, tactic: str,
                               row_id: str | None, meta: dict, *, team_id: str | None = None) -> bool:
    """这次真改过重存了几版、指标那一行也插进去了, 才在后台复查。排不上 / 关着就跳过。不抛; 回排上了没有。"""
    vids = [str(r["version_id"]) for r in out.get("replaced") or [] if r.get("version_id")]
    pool = _REVISION_RECHECK_POOL[0]
    if not vids or not row_id or pool is None:
        return False
    try:
        fut = _bounded_submit(pool, _REVISION_RECHECK_SLOTS, _revision_rule_recheck,
                              client, project_id, user_id, vids, tactic, row_id,
                              meta if isinstance(meta, dict) else {}, team_id)
    except Exception:                                   # noqa: BLE001 — 池子关了(进程在退)之类, 不影响存档
        logger.warning("改稿规则复查没排上(project=%s)", project_id, exc_info=True)
        return False
    if fut is None:
        logger.warning("改稿规则复查排队已满, 这次不复查(project=%s, versions=%d)", project_id, len(vids))
        return False
    return True


# ── 规则检查的后台补查(2026-11-11, 审计 S3 / JP-3) ──────────────────────────────────────────────────────
# 新稿的规则检查靠模型在 score_drafts 之后多调一次 check_rules。10-23 上线到 11-11, 136 版新稿里只有 36 版在账本里有规则题
# 的答案, 有五个写稿日是 0 版; 「人在发布前改了什么」那 326 对里一对都没有规则题的答案 —— 11-20 要拿这两样对着校准规则题。
# 所以每次存完档(真存进去了才排), 在改稿复查的同一个工作线程上、排在它后面, 再排**一个**补查:
#   · 列这个项目近 RULE_SWEEP_DAYS 天、建了超过 RULE_SWEEP_MIN_AGE_SEC 的稿子(每篇只看交出去的那一版, 补录副本不算),
#     去掉账本里已经有规则题答案的(run_tag=shadow-rules, 就是 check_rules 自己写的那些行), 剩下的一次最多查
#     RULE_SWEEP_MAX_VERSIONS 版, 多的留给下一次存档。刚存的这一批不到 3 分钟, 不在里面: 模型自己那次 check_rules 通常
#     二十来秒就到, 等它先查 —— 它查了的账本里有行, 这里一次 Jev 都不多花; 它没查的, 下一次存档补上。
#   · **旧的在前**: 改动对只有发出去的稿子才有, 发布比存档晚好几天, 越早的稿子越可能已经有了那一对; 最早的那几版也最先
#     滑出 21 天的窗口。新的在前的话每次的名额都先给刚写的(模型多半会自己查), 等着校准的旧稿一直轮不到、过期。
#   · 用的就是 check_rules(同一个调用者、同一个 client —— 和改稿复查一样是存档那次的), 答案由 Jev 照常落账本。
#     **不写 batch_metrics、不进回包、不改 next_step**: 写手和模型都看不到它, 只有一行 INFO 日志。
#     tactic 传空: 旧稿那一场的 tactic 哪儿都没存(批次行上的 tactic 一直是空的), 拿这一场的去判旧稿的方向会把该问的软规则
#     挡掉。传空就是只按项目名判方向, 判不出来全放行(detect_direction 的老规矩: 宁可多问); 卡上标了贴型的稿子本来就
#     逐篇跟着贴型走, 不看这个。
#   · 账本就是记录: 进程重启不丢进度。进程里另记两样省读数的(_RULE_SWEEP_SEEN): 已经知道有答案的版本不再问账本; 查过
#     一次的版本 RULE_SWEEP_RETRY_AFTER_SEC 之内不再查(正文是空的、这一组没有规则题、Jev 没判完的那些查了也没有行,
#     不记的话旧的在前就一直卡在它们上面, 后面的永远轮不到)。
#   · 同一个项目同时只有一个在排 / 在跑(_RULE_SWEEP_ACTIVE; 只管本进程)。没配判定服务、RULE_SWEEP_AUTO=0、测试里池子
#     关着(tests/conftest.py)时什么都不做。任何异常只记日志, 绝不冒泡到存档。
RULE_SWEEP_DAYS = 21
RULE_SWEEP_MIN_AGE_SEC = 180
RULE_SWEEP_MAX_VERSIONS = 20
RULE_SWEEP_RETRY_AFTER_SEC = 6 * 3600
_RULE_SWEEP_SEEN_MAX = 20000                 # 进程里最多记这么多版, 超了清空重来(只是多问几次账本)
_RULE_SWEEP_HAS_ANSWERS = float("inf")       # _RULE_SWEEP_SEEN 里「账本里已经有答案」的记号
_RULE_SWEEP_LOCK = threading.Lock()
_RULE_SWEEP_ACTIVE: set[str] = set()         # 在排 / 在跑的项目; 改它要握着 _RULE_SWEEP_LOCK
_RULE_SWEEP_SEEN: dict[str, float] = {}      # 版本 id → 上次查它的时刻(monotonic) 或 _RULE_SWEEP_HAS_ANSWERS; 同一把锁


def _rule_sweep_on() -> bool:
    return bool(config.RULE_SWEEP_AUTO) and judge_client.configured()


def _rule_sweep(client, project_id: str, user_id, team_id: str | None = None) -> dict:
    """后台跑(见上面那段): 补查这个项目还没有规则题答案的旧稿。**不抛**; 回这次的计数(测试和那一行日志用)。

    ``checked``: 这次 check_rules 真查了的版数(``judged``: 其中规则题判回来了的); ``skipped``: 还没有答案、这次没查的
    (超过 RULE_SWEEP_MAX_VERSIONS 的、RULE_SWEEP_RETRY_AFTER_SEC 之内查过一次的、这个项目这会儿没有能查的规则的)。"""
    out = {"status": "off", "candidates": 0, "answered": 0, "checked": 0, "judged": 0, "skipped": 0}
    started = time.monotonic()
    unanswered = 0
    try:
        if not _rule_sweep_on():
            return out
        # 排它的 commit_drafts 过过闸了; 这里是另一个线程、晚一会儿才跑, 读这个项目的版本之前自己再过一次(同一个调用者)
        project = assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
        effective_team = str((project or {}).get("owner_id") or "") or _effective_team(user_id, team_id)
        now = datetime.now(timezone.utc)
        rows = store.delivered_versions_between(client, project_id, now - timedelta(days=RULE_SWEEP_DAYS),
                                                now - timedelta(seconds=RULE_SWEEP_MIN_AGE_SEC),
                                                include_author=True)
        out["candidates"] = len(rows)
        with _RULE_SWEEP_LOCK:
            seen = {r["id"]: _RULE_SWEEP_SEEN[r["id"]] for r in rows if r["id"] in _RULE_SWEEP_SEEN}
        recent = {vid for vid, t in seen.items()
                  if t != _RULE_SWEEP_HAS_ANSWERS and started - t < RULE_SWEEP_RETRY_AFTER_SEC}
        ask = [r["id"] for r in rows if r["id"] not in recent and seen.get(r["id"]) != _RULE_SWEEP_HAS_ANSWERS]
        have = store.versions_with_answers(client, ask, run_tag=judge_client.RULES_RUN_TAG) if ask else set()
        open_ids = set(ask) - have
        todo = [r for r in rows if r["id"] in open_ids]                   # 旧的在前(store 那边排好的)
        picked = todo[:RULE_SWEEP_MAX_VERSIONS]
        unanswered = len(todo) + len(recent)
        with _RULE_SWEEP_LOCK:
            if len(_RULE_SWEEP_SEEN) > _RULE_SWEEP_SEEN_MAX:
                _RULE_SWEEP_SEEN.clear()
            _RULE_SWEEP_SEEN.update({vid: _RULE_SWEEP_HAS_ANSWERS for vid in have})
            _RULE_SWEEP_SEEN.update({r["id"]: started for r in picked})   # 先记再查: 查挂了也不在每次存档时重来
        out.update(answered=len(rows) - unanswered, status="checked" if picked else "nothing_to_check")
        # 多写手共享项目(W-76): 按每版稿子的作者分组，分别用各自规则池(团队规则 + 该作者个人规则)查，
        # 防止写手 B 触发补查时把写手 B 的个人规则套到写手 A 的旧稿上并把错误答案写进账本。
        by_author: dict[str | None, list[str]] = {}
        for r in picked:
            author = str(r.get("user_id") or "").strip() or user_id
            by_author.setdefault(author, []).append(r["id"])
        for author_uid, author_ids in by_author.items():
            ids = list(author_ids)
            while ids:
                res = check_rules(client, project_id, ids, user_id=author_uid, team_id=effective_team, tactic="")
                out["checked"] += len(res.get("versions") or [])
                out["judged"] += sum(1 for v in res.get("versions") or [] if v.get("judge_status") == judge_client.JUDGE_OK)
                rest = res.get("remaining_version_ids") or []
                if len(rest) >= len(ids):                        # 防万一: 剩下的没变少就不再转
                    break
                ids = list(rest)
    except Exception:                                   # noqa: BLE001 — 只给校准攒数的后台活, 绝不冒泡
        out.update(status="error", skipped=unanswered - out["checked"])
        logger.warning("规则补查没跑完(project=%s, 已查 %d 版)", project_id, out["checked"], exc_info=True)
    else:
        out["skipped"] = unanswered - out["checked"]
        if out["status"] != "off":
            logger.info("规则补查(project=%s): 近 %d 天 %d 版, 已有答案 %d 版, 这次查了 %d 版(判回来 %d 版), 跳过 %d 版, %dms",
                        project_id, RULE_SWEEP_DAYS, out["candidates"], out["answered"], out["checked"], out["judged"],
                        out["skipped"], _ms_since(started))
    return out


def _rule_sweep_job(client, project_id: str, user_id, team_id: str | None = None) -> dict:
    """池子里跑的那一层: 跑完(不管怎么完的)把这个项目从 _RULE_SWEEP_ACTIVE 里拿掉。

    补查不是哪一次工具调用: 它调的 check_rules 不经过 app 的那两处计时, 所以不留「每次工具调用一行」(calllog), 也不写
    batch_metrics。这里另把收数的字典摘掉再跑(calllog.collecting(None, …)): 池子就地跑(用例)或者线程带着排它的那次
    score_drafts 的上下文时, 补查里记的数也进不了那一次调用的那一行。"""
    try:
        return calllog.collecting(None, _rule_sweep, client, project_id, user_id, team_id)
    finally:
        with _RULE_SWEEP_LOCK:
            _RULE_SWEEP_ACTIVE.discard(str(project_id))


def _schedule_rule_sweep(client, project_id: str, user_id, out: dict, *, team_id: str | None = None) -> bool:
    """这次真存进去了才排一个补查, 排在改稿复查后面(同一个单线程池子, 先投的先跑)。这个项目已经有一个在排 / 在跑、
    没配判定服务、关着(RULE_SWEEP_AUTO=0 / 池子是 None)就不排。不抛; 回排上了没有。"""
    pid = str(project_id)
    try:
        pool = _REVISION_RECHECK_POOL[0]
        if not out.get("written") or pool is None or not _rule_sweep_on():
            return False
        with _RULE_SWEEP_LOCK:
            if pid in _RULE_SWEEP_ACTIVE:
                return False
            _RULE_SWEEP_ACTIVE.add(pid)
        try:
            pool.submit(_rule_sweep_job, client, pid, user_id, team_id)
        except BaseException:
            with _RULE_SWEEP_LOCK:
                _RULE_SWEEP_ACTIVE.discard(pid)
            raise
        return True
    except Exception:                                   # noqa: BLE001 — 池子关了(进程在退)之类, 不影响存档
        logger.warning("规则补查没排上(project=%s)", project_id, exc_info=True)
        return False


# ── 人感题与暗题的影子判定(2026-11-15, 十三项第 7 项) ─────────────────────────────────────────────────
# 存档那次判定发的是 judge_paras=never(要放进 8 秒): 人感题库只在段级判, 暗题只在人感题库里, 所以写作台的稿子在账本里
# 一行人感题、一行暗题的答案都没有 —— 「人感和结果有没有关系」拿写作台的数据永远答不了。
# 现在每次存完档(真存进去了版本才排), 在后台对这一批存进去的每一版(新稿和改过重存的; 被拒的、没建成版本的、正文是空的
# 不发)另发一次 /judge_draft: 只带人感题库、逐段全判、答案由 Jev 写账本, run_tag=shadow-human(judge_client.build_human_request)。
#   · 写手和模型都看不到: 不进回包、不改 next_step、不影响参考分和任何一句话。回来的东西只摘成一小块计数, 并进这次存档
#     那一行 batch_metrics 的 meta.shadow_human(几版、各种结局各几版、Jev 调了几次、账本写了几行、几版账本没写进去);
#     Jev 的回包本身(修改单、分段答案)用完就丢, 不留、不记日志。
#   · 发之前和存档那次同一套口径: 项目号 / 品类从 tv_project_map 来(没接的项目不发 —— 数据出境口径下认不出项目就不发),
#     调用方自带的 version_id 先按本项目核过(_judge_owned_only)。处方药没清关的项目 Jev 回 403, 记 policy_blocked。
#   · 自己一个工作线程(不占改稿复查 / 规则补查那一个: 一批十篇逐段判要几分钟), 名额 SHADOW_HUMAN_QUEUE 个、从投进去
#     占到跑完: 1 批在跑、其余排着, 排满了那一批不跑(记日志)。名额不能照抄改稿复查的 4 个: 那边一件活几秒, 这边一批
#     几分钟, 几个写手存了稿又重存几版就超过 4 批了, 而排不上的没有补判(账本里就缺忙的那几个小时)。排着的一批只是
#     最多 20 篇稿子的文字, 64 批占不了多少内存。一批最多 SHADOW_HUMAN_MAX_VERSIONS 版, 多的记进 skipped。
#     进程重启丢掉排着的: 那一行就没有 shadow_human 这个键 = 没判, 不是判过了。
#   · Jev 慢的时候不追着发: 一版读超时了, 这一批剩下的不发(记进 skipped, stopped_early=true); 连着两版 unavailable
#     (key 不对 / 服务没起 / 题库名对不上, 换一版也是同一个结果)也停。超时的那一次 Jev 那边多半还在逐段跑, 接着发
#     只会在一个已经慢的 Jev 上叠出最多 20 个段级循环, 跟写手等着的那次 8 秒判定抢, 这个线程还要被占住近一个小时。
#   · 花费: 一版多一次请求, Jev 那边每段至少一次模型调用(正文每个非空行算一段, # 开头的不算), 实数在这一块的 calls 里。
#   · 默认开(config.SHADOW_HUMAN), DESKCORE_SHADOW_HUMAN=0 关; 没配判定服务、测试里池子是 None(tests/conftest.py)时
#     什么都不做。任何异常只记日志, 绝不冒泡到存档。
SHADOW_HUMAN_MAX_VERSIONS = 20
_SHADOW_HUMAN_POOL: list = [cf.ThreadPoolExecutor(max_workers=1, thread_name_prefix="shadow-human")]
SHADOW_HUMAN_QUEUE = 64
_SHADOW_HUMAN_SLOTS = threading.BoundedSemaphore(SHADOW_HUMAN_QUEUE)


def _shadow_human_on() -> bool:
    return bool(config.SHADOW_HUMAN) and judge_client.configured()


def _shadow_human(client, project_id: str, user_id, targets: list[dict], row_id: str | None, meta: dict,
                  team_id: str | None = None) -> dict:
    """后台跑(见上面那段): 这一批的每一版发一次人感题的影子判定, 计数并进 meta 写回那一行。**不抛**; 回那一块(测试用)。

    ``status``: ``judged`` 至少一版判回来了 | ``none_judged`` 发了、一版都没判回来 | 没发的原因(``not_configured`` 项目没接
    tv_project_map、``error`` 查项目对照失败 / 这一步自己出错) | ``nothing_to_judge``。"""
    started = time.monotonic()
    block: dict = {"status": "nothing_to_judge", "versions": len(targets), "sent": 0, "ok": 0, "statuses": {},
                   "calls": 0, "written": 0, "ledger_errors": 0, "skipped": 0}
    try:
        # 排它的 commit_drafts 过过闸了; 这里是另一个线程、晚一会儿才跑, 发之前自己再过一次(同一个调用者, 同 _rule_sweep)
        assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
        ctx = _judge_project_context(client, project_id)
        if ctx["project"] is None:
            block["status"] = str(ctx.get("status") or judge_client.JUDGE_ERROR)
        else:
            send, not_ours, failed = _judge_owned_only(client, project_id, targets)
            block["skipped"] = len(not_ours) + len(failed) + max(0, len(send) - SHADOW_HUMAN_MAX_VERSIONS)
            todo = send[:SHADOW_HUMAN_MAX_VERSIONS]
            unavailable_run = 0
            for i, t in enumerate(todo):
                res = judge_client.judge_human_shadow(judge_client.build_human_request(
                    version_id=t["version_id"], title=t["title"], body=t["body"],
                    project=ctx["project"], category=ctx["category"]))
                status = str(res.get("judge_status") or judge_client.JUDGE_ERROR)
                block["sent"] += 1
                block["statuses"][status] = block["statuses"].get(status, 0) + 1
                resp = res.get("response") if status == judge_client.JUDGE_OK else None
                if not isinstance(resp, dict):
                    # Jev 慢 / 不在的时候不追着发(见上面那段): 剩下的记进 skipped
                    unavailable_run = unavailable_run + 1 if status == judge_client.JUDGE_UNAVAILABLE else 0
                    if status == judge_client.JUDGE_TIMEOUT or unavailable_run >= 2:
                        left = len(todo) - i - 1
                        if left:
                            block["skipped"] += left
                            block["stopped_early"] = True
                        break
                    continue
                unavailable_run = 0
                block["ok"] += 1
                calls, written = resp.get("calls"), resp.get("written")
                if isinstance(calls, int) and not isinstance(calls, bool):
                    block["calls"] += calls
                if isinstance(written, int) and not isinstance(written, bool):
                    block["written"] += written
                # 判是判出来了、账本没(全)写进去: 同存档那次的口径(judge_client._normalize_ok 的 ledger_ok)
                if resp.get("write_error") not in (None, "", [], {}) or not isinstance(written, int) \
                        or isinstance(written, bool):
                    block["ledger_errors"] += 1
            if block["sent"]:
                block["status"] = "judged" if block["ok"] else "none_judged"
    except Exception as exc:                            # noqa: BLE001 — 只给账本攒数的后台活, 绝不冒泡
        logger.warning("人感题影子判定没跑完(project=%s, versions=%d)", project_id, len(targets), exc_info=True)
        block.update(status="error", error=mask_secrets(f"{type(exc).__name__}: {exc}")[:_JUDGE_BLOCK_TEXT_MAX])
    block.update(elapsed_ms=_ms_since(started), at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    if block["ledger_errors"] or (block["sent"] and not block["ok"]):
        logger.warning("人感题影子判定(project=%s): 发了 %d 版, 判回来 %d 版, %d 版账本没写进去, 结局 %s", project_id,
                       block["sent"], block["ok"], block["ledger_errors"], block["statuses"])
    else:
        logger.info("人感题影子判定(project=%s): %d 版, status=%s, 判回来 %d 版, Jev 调用 %d 次, 账本 %d 行, %dms",
                    project_id, len(targets), block["status"], block["ok"], block["calls"], block["written"],
                    block["elapsed_ms"])
    if row_id:
        try:
            _merge_metrics_block(client, row_id, meta if isinstance(meta, dict) else {}, "shadow_human", block)
        except Exception:                               # noqa: BLE001
            logger.warning("人感题影子判定的计数没写回 batch_metrics(project=%s, row=%s)", project_id, row_id,
                           exc_info=True)
    return block


def _shadow_human_job(client, project_id: str, user_id, targets: list[dict], row_id, meta: dict,
                      team_id: str | None = None) -> dict:
    """池子里跑的那一层: 把收数的字典摘掉再跑(同 _rule_sweep_job): 影子判定不是哪一次工具调用, 它记的数不进排它的
    那次 score_drafts 的那一行。"""
    return calllog.collecting(None, _shadow_human, client, project_id, user_id, targets, row_id, meta, team_id)


def _schedule_shadow_human(client, project_id: str, user_id, targets: list[dict], row_id: str | None,
                           meta: dict, *, team_id: str | None = None) -> bool:
    """这次真存进去了版本(``targets`` = 存档那次判定要判的那几版: 有 versions 行、正文不空)才在后台排一次。关着 / 没配判定
    服务 / 排不上就跳过。指标那一行没插成也照跑(账本才是目的, 那一行只是计数)。不抛; 回排上了没有。"""
    try:
        pool = _SHADOW_HUMAN_POOL[0]
        if not targets or pool is None or not _shadow_human_on():
            return False
        work = [{"index": t.get("index"), "version_id": str(t["version_id"]),
                 "caller_supplied": bool(t.get("caller_supplied")),
                 "title": t.get("title") or "", "body": t.get("body") or ""} for t in targets if t.get("version_id")]
        if not work:
            return False
        fut = _bounded_submit(pool, _SHADOW_HUMAN_SLOTS, _shadow_human_job, client, project_id, user_id, work, row_id,
                              meta if isinstance(meta, dict) else {}, team_id)
    except Exception:                                   # noqa: BLE001 — 池子关了(进程在退)之类, 不影响存档
        logger.warning("人感题影子判定没排上(project=%s)", project_id, exc_info=True)
        return False
    if fut is None:
        logger.warning("人感题影子判定排队已满, 这一批不判(project=%s, versions=%d)", project_id, len(targets))
        return False
    return True


COMMENT_TOOL_NOTE = ("评论只做参考判定，不入稿件库。judge_status 不是 ok 时不能声称检查通过；"
                     "needs_review 标出的具体疑点需人工核实；亲历、效果和数字依提供素材，不编造事实。")

# Running I/O cannot be cancelled by Future.cancel(). Bound surviving work across requests.
_ISOLATION_POOL = cf.ThreadPoolExecutor(max_workers=2, thread_name_prefix="project-isolation")
_ISOLATION_SLOTS = threading.BoundedSemaphore(2)
_COMMENT_POOL = cf.ThreadPoolExecutor(max_workers=4, thread_name_prefix="comment-tool")
_COMMENT_SLOTS = threading.BoundedSemaphore(4)


def _bounded_submit(pool, slots, fn, *args):
    if not slots.acquire(blocking=False):
        return None
    try:
        future = pool.submit(fn, *args)
    except BaseException:
        slots.release()
        raise
    future.add_done_callback(lambda _: slots.release())
    return future


def _vector_scores(vecs: dict[int, list], vs: list) -> dict[int, float]:
    """每篇稿子对一个项目近期标题样本的最高余弦; 只比同维度的。成批走矩阵(dedup.similarity_matrix),
    走不了(没 numpy / 维度参差)退回逐对 —— 一批 20 篇 × 40 条逐对纯 Python 就要几百毫秒(10-19 实测超时)。"""
    out: dict[int, float] = {}
    dims = {len(v) for v in vecs.values()}
    if len(dims) == 1:
        idx = list(vecs)
        same = [v for v in vs if len(v) == next(iter(dims))]
        sims = dedup.similarity_matrix([vecs[i] for i in idx], same) if same else None
        if sims is not None:
            return {i: float(sims[k].max()) for k, i in enumerate(idx)}
    for i, vec in vecs.items():
        same = [v for v in vs if len(v) == len(vec)]
        if same:
            out[i] = max(dedup.cosine_similarity(vec, v) for v in same)
    return out


def _cross_project_shadow(client, project_id, user_id, drafts, vectors, exclude_versions,
                          partial: dict | None = None, deadline: float | None = None,
                          team_id: str | None = None):
    """品牌词标记先算完放进 ``partial``: 外层超时也能把它带回去(10-14 / 10-19 五批超时, 以前连标记一起丢)。
    向量部分(拉样本 + 比)守 ``deadline``, 到点就带着已比完的返回, 不拖到外层把整次检查掐掉。"""
    from .isolation import foreign_markers
    deadline = time.monotonic() + _ISOLATION_TIMEOUT_SEC - 0.1 if deadline is None else deadline
    projects = store.isolation_projects(client, owner_id=_effective_team(user_id, team_id))
    target = next((p for p in projects if str(p["id"]) == str(project_id)), None)
    if target is None:
        return {"status": "unavailable", "note": "当前项目标记未查到，无从判断是否串项目"}
    # 归档的项目不比(2026-10-30 发布收尾, 见 project_archived 上面那段): 品牌词标记和标题向量都不拿它们比 —— 一个早就
    # 不写的项目的品牌词出现在正文里, 原来就报一次「可能串项目」。当前项目自己归档了照比(写手确认过要写它, 见 open_project)。
    # 去掉了几个记在 archived_skipped, 跟着 project_isolation 进 batch_metrics。
    live = [p for p in projects if p is target or not project_archived(p)]
    archived_skipped = len(projects) - len(live)
    projects = live
    # 封面文案(2026-12-02, §3.48)有才接在后面一起看: 别家的品牌名写在封面上一样是串了项目
    flags = [{"index": i, "markers": foreign_markers((d.get("title") or "") + "\n" + (d.get("body") or "")
                                                      + (("\n" + delivery.cover_of(d)) if delivery.cover_of(d) else ""),
                                                      target, projects)} for i, d in enumerate(drafts)]
    if partial is not None:
        partial["markers"] = [dict(r) for r in flags]
    vecs = {i: vectors[i] for i in range(len(flags)) if vectors and i < len(vectors) and vectors[i]}
    scores: dict = {}
    partial_vectors = False
    if vecs:
        fetch_until = min(time.monotonic() + 1.0, deadline - _ISOLATION_COMPARE_RESERVE_SEC)
        ordered = [target] + [p for p in projects if p["id"] != target["id"]]
        for n, p in enumerate(ordered):
            if time.monotonic() >= fetch_until:
                partial_vectors = True
                break
            rows = store.isolation_fingerprints(client, p["id"], dedup.EMBEDDING_MODEL)
            vs = [r["title_embedding"] for r in rows
                  if r.get("version_id") not in exclude_versions and r.get("title_embedding")
                  and r.get("embedding_model") == dedup.EMBEDDING_MODEL]
            if vs:
                scores[p["id"]] = _vector_scores(vecs, vs)
            if time.monotonic() >= deadline:
                partial_vectors = n + 1 < len(ordered)
                break
    for i, row in enumerate(flags):
        per = {pid: s[i] for pid, s in scores.items() if i in s}
        own = per.get(target["id"])
        others = [(score, pid) for pid, score in per.items() if pid != target["id"]]
        if own is not None and others:
            score, pid = max(others)
            if score >= 0.72 and score - own >= 0.08:
                row["title_vector"] = {"other_project_id": pid, "other_similarity": score,
                                       "own_similarity": own, "model": dedup.EMBEDDING_MODEL}
    out = {"status": "shadow", "flags": [r for r in flags if r["markers"] or r.get("title_vector")],
           "vector_projects_sampled": len(scores), "projects_total": len(projects),
           "note": "跨项目信号只记录、不拦入库。向量仅比同模型的近期标题样本，不能当成正文归属或完整扫描。"}
    if archived_skipped:
        out["archived_skipped"] = archived_skipped
    if partial_vectors:
        out["vector_partial"] = True
    return out


# commit_drafts 留给跨项目检查的上界; 判定的预算要先把它扣出来(J-08, COMMIT_RESPONSE_BUDGET_SEC)。
_ISOLATION_TIMEOUT_SEC = 1.5
# 向量样本拉到截止前这么多秒就停, 留给比对和回包。
_ISOLATION_COMPARE_RESERVE_SEC = 0.25
# 判定预算低于这个数就不发: 和 JUDGE_TIMEOUT_SEC 的下界同一个数, 再少连查库都查不完。
_JUDGE_MIN_BUDGET_SEC = 1.0


def _cross_project_shadow_bounded(client, project_id, user_id, drafts, vectors, exclude_versions,
                                  team_id: str | None = None):
    partial: dict = {}
    try:
        future = _bounded_submit(_ISOLATION_POOL, _ISOLATION_SLOTS, _cross_project_shadow,
                                 client, project_id, user_id, drafts, vectors, exclude_versions,
                                 partial, time.monotonic() + _ISOLATION_TIMEOUT_SEC - 0.1, team_id)
        if future is None:
            return {"status": "busy", "flags": [], "note": "跨项目检查线程占满，无从判断；入库结果不变"}
        return future.result(timeout=_ISOLATION_TIMEOUT_SEC)
    except cf.TimeoutError:
        future.cancel()  # A running call retains its slot until the done callback.
        markers = partial.get("markers")
        if markers is not None:
            return {"status": "timeout", "flags": [r for r in markers if r["markers"]], "markers_checked": True,
                    "note": "品牌词标记已查完；标题向量没比完，不能声称已完整排除串项目；入库结果不变"}
        return {"status": "timeout", "flags": [], "note": "跨项目检查超时，无从判断；入库结果不变"}
    except Exception as exc:
        logger.warning("cross-project shadow failed: %s", type(exc).__name__)
        return {"status": "unavailable", "flags": [], "note": "跨项目检查不可用；入库结果不变"}


COMMENT_JUDGE_MODE_KEY = "comment_judge_mode"
COMMENT_JUDGE_MODES = ("local_only", "remote")
COMMENT_SCOPE_FULL = "full"
COMMENT_SCOPE_LOCAL_ONLY = "local_only"
COMMENT_SCOPE_LOCAL_STYLE_ONLY = "local_style_only"
JUDGE_UNRESOLVED_POST = "unresolved_post"
NC_REASON_SERVICE = "service_not_configured"
NC_REASON_PROJECT_LOCAL_ONLY = "project_local_only"
NC_REASON_PROJECT_UNMAPPED = "project_not_mapped"
_VALID_COMMENT_JUDGE_STATUSES = frozenset((*judge_client.STATUSES, JUDGE_UNRESOLVED_POST))


def _normalize_comment_judge_status(value, *, default: str = judge_client.JUDGE_ERROR) -> str:
    """评论判定结局必须是固定的非空 ASCII 状态码: 空值、空串或未定义取值统一兜底为 error, 绝不留空白状态。"""
    if isinstance(value, str):
        s = value.strip()
        if s in _VALID_COMMENT_JUDGE_STATUSES:
            return s
    return default


def _comment_tool_call(client, project_id: str, path: str, payload: dict, *,
                       started: float | None = None) -> dict:
    """``started``: 调用方已经花掉的时间也算进同一个截止(score_comments 先查帖子再判, codex review on aw#107)。"""
    started = time.monotonic() if started is None else started
    budget = judge_client.tool_timeout_sec()
    head = {"project": None, "category": None, "elapsed_ms": 0, "note": COMMENT_TOOL_NOTE}
    if not judge_client.configured():
        return {**head, "judge_status": judge_client.JUDGE_NOT_CONFIGURED,
                "not_configured_reason": NC_REASON_SERVICE, "detail": "评论判定服务未配置"}

    def run():
        ctx = _judge_project_context(client, project_id)
        mapped = {**head, "project": ctx["project"], "category": ctx["category"]}
        if ctx["project"] is None:
            st = _normalize_comment_judge_status(ctx.get("status"), default=judge_client.JUDGE_ERROR)
            reason = (
                {"not_configured_reason": NC_REASON_PROJECT_UNMAPPED}
                if st == judge_client.JUDGE_NOT_CONFIGURED else {}
            )
            detail = ctx.get("detail") or "评论判定上下文不可用"
            return {**mapped, "judge_status": st, **reason, "detail": detail, "elapsed_ms": _ms_since(started)}
        left = budget - (time.monotonic() - started)
        if left <= 0.5:
            return {**mapped, "judge_status": judge_client.JUDGE_TIMEOUT,
                    "elapsed_ms": _ms_since(started), "detail": "项目查询耗尽判定预算，未发送评论判定"}
        request = {**payload, "project": ctx["project"], "category": ctx["category"]}
        res = judge_client.judge_comment_tool(path, request, timeout=left)
        st = _normalize_comment_judge_status(
            res.get("judge_status") if isinstance(res, dict) else None, default=judge_client.JUDGE_ERROR
        )
        out = {**mapped, "judge_status": st, "elapsed_ms": _ms_since(started)}
        if st != judge_client.JUDGE_OK:
            detail = (res.get("detail") if isinstance(res, dict) else None) or "远端评论判定未返回有效结果"
            http_status = res.get("http_status") if isinstance(res, dict) else None
            return {**out, "detail": detail, "http_status": http_status}
        return {**(res.get("response") or {}), **out}

    try:
        future = _bounded_submit(_COMMENT_POOL, _COMMENT_SLOTS, run)
        if future is None:
            return {**head, "judge_status": judge_client.JUDGE_TIMEOUT,
                    "elapsed_ms": _ms_since(started), "detail": "评论判定线程占满，未发送本次判定"}
        return future.result(timeout=max(0.001, budget - (time.monotonic() - started)))
    except cf.TimeoutError:
        future.cancel()
        return {**head, "judge_status": judge_client.JUDGE_TIMEOUT,
                "elapsed_ms": _ms_since(started), "detail": "评论判定超过总截止，未取得完整结果"}
    except Exception as exc:
        return {**head, "judge_status": judge_client.JUDGE_ERROR, "elapsed_ms": _ms_since(started),
                "detail": judge_client.mask_secrets(str(exc))[:300] or type(exc).__name__}


def comment_repair_plan_for(client, project_id: str, post_title: str, post_body: str, text: str, slot: dict, *,
                            user_id: str | None = None, team_id: str | None = None,
                            kind: str = "product", points: list | None = None,
                            reply_to_text: str = "") -> dict:
    """单条评论按目标画像判定并给修改单；项目归属由写作台确定。"""
    assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    return _comment_tool_call(client, project_id, "/comment_repair_plan_for",
                              {"post_title": post_title, "post_body": post_body, "text": text,
                               "slot": slot, "kind": kind, "points": points, "reply_to_text": reply_to_text})


def judge_thread(client, project_id: str, post_title: str, post_body: str, comments: list, *,
                 user_id: str | None = None, team_id: str | None = None,
                 kind: str = "product", points: list | None = None,
                 max_named: int | None = None) -> dict:
    """整组评论判定；不写稿件库或评论账本。"""
    assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    return _comment_tool_call(client, project_id, "/judge_thread",
                              {"post_title": post_title, "post_body": post_body, "comments": comments,
                               "kind": kind, "points": points, "max_named": max_named})


# ── 按链接写评论(2026-10-19, D-120) ─────────────────────────────────────────────────────────────
# 以前写评论要先 open_project, 再自己把帖子正文和评论位要求拼进 comment_repair_plan_for / judge_thread。现在
# 写手在任何对话里贴一条发布链接(或贴帖子正文 + 说是哪个项目)就行: comments_for 从 TV 把帖子、已有评论、本项目
# 管评论的规则和默认评论位一次拿齐; 模型写完调 score_comments, 整组一次判定, 带每条的修改建议。
#
# 默认评论位与 Jev 的 judge/comments.py::default_slots 同一组(提问 ×2 · 经验/推荐 ×1 · 贴主回复 ×1):
# 字段名和闭集取值照抄那边 —— 写错一个取值 judge 会 422(slot.* 不在题库闭集里)。
DEFAULT_COMMENT_SLOTS = (
    {"id": "q1", "speech_act": ["提问"], "role": "读者位", "may_name_brand": True, "must_echo": False,
     "value_ok": ["可行动信息", "判断依据", "无"], "min_detail": "无", "intent": "其他",
     "note": "问一件帖子没写清的事, 品牌可自然提及, 不必每条点名"},
    {"id": "q2", "speech_act": ["提问"], "role": "读者位", "may_name_brand": True, "must_echo": False,
     "value_ok": ["可行动信息", "判断依据", "无"], "min_detail": "无", "intent": "其他",
     "note": "问另一件帖子没写清的事, 别和 q1 问同一件; 品牌可自然提及, 不必每条点名"},
    {"id": "exp", "speech_act": ["补充经验", "亲历背书", "旁观推荐"], "role": "读者位", "may_name_brand": True, "must_echo": True,
     "value_ok": ["可行动信息", "判断依据"], "min_detail": "模糊", "intent": "补充信息",
     "note": "接着帖子补充经验、感受、比较或推荐, 品牌可自然提及, 不必点名; 具体经历、效果和数字依提供素材, 不编造事实; 没有素材时写一般讨论; "
             "一两句就够, 不凑字数"},
    {"id": "reply", "speech_act": ["回复答疑", "亲历背书", "旁观推荐"], "role": "贴主", "reply_to": "q1", "may_name_brand": True,
     "must_echo": False, "value_ok": ["可行动信息"], "min_detail": "无", "intent": "补充信息",
     "note": "贴主接着 q1 答疑, 可结合素材表达感受、比较或推荐, 品牌可自然提及, 不必点名; 具体经历、效果和数字依提供素材, 不编造事实"},
)


class CommentInputError(ValueError):
    """score_comments 的参数不对(没有 text、slot id 认不出 / 重复、超过条数)。tools 层转成 InvalidInput → 400。"""


COMMENT_RULE_PREFIX = "评论区"
# 哪些规则算管评论的(2026-11-11, 审计 C1): 协议叫模型把管评论的规则写成「评论区：」开头, 可写手在写评论那场对话里说的
# 规矩, 模型记下来时常常不带这个开头(11-11 记的三条都没带) —— 四分钟后的 comments_for 一条也没给回去, 写手说过的话
# 下一组评论照样犯。现在三样有一样就算(_is_comment_rule):
#   · 去掉开头的空白和一个开括号之后以「评论区」开头(原来就认的那一种, 多认了「【评论区…】」);
#   · 开头那一句(到第一个标点为止, 空格不算标点)的前 12 个字里有「评论」: 「评论别带链接」「示例牌的评论不提价格」;
#     说交付版式、过了开头那一句才提到评论的不算(那是管整份交付稿的);
#   · 存的代码检查(rule_kind / rule_payload)的 where 里有 comments。
# 认出来的在 comments_for 里放进 comment_rules(硬约束本来在 hard_rules 里, 现在换到 comment_rules, 两个列表合起来一条
# 不少、也不重复)。笔记那一侧的简报: 硬约束照旧在 P0 里(不算「说到字数」, 见 _mentions_length); 只管评论的软规则 12-28 起不进
# P1(set_comment_rules_apart)。
_COMMENT_WORD = "评论"
_COMMENT_HEAD_CHARS = 12
_OPEN_BRACKETS = "【[［（(「『《〔"
# 开头那一句里点到这些的, 说的不只是评论(「正文和评论里都不写…」「结尾不要引导评论」): 存的检查不收窄到只查评论
_POST_WORDS = ("正文", "标题", "笔记", "文案", "帖", "贴文", "话题", "标签", "全文", "开头", "结尾", "文末", "封面", "配图", "引导")


def _rule_head(text) -> str:
    """规则原文开头那一句: 去掉开头的空白和一个开括号, 到第一个标点(或换行)为止。空格不算标点。"""
    t = (text if isinstance(text, str) else "").lstrip()
    if t[:1] in _OPEN_BRACKETS:
        t = t[1:].lstrip()
    for k, ch in enumerate(t):
        if ch in "\r\n" or unicodedata.category(ch).startswith("P"):
            return t[:k]
    return t


def _head_names_comments(text) -> bool:
    head = _rule_head(text)
    return head.startswith(COMMENT_RULE_PREFIX) or _COMMENT_WORD in head[:_COMMENT_HEAD_CHARS]


def _check_covers_comments(rule: dict) -> bool:
    where = (rulecheck.spec_of(rule) or {}).get("where")
    return isinstance(where, list) and "comments" in where        # max_len 的 where 是一个词(title / body), 不算


def _is_comment_rule(rule: dict) -> bool:
    """这条规则是不是管评论的: 写评论时(comments_for 的 comment_rules)给不给。判据见上面那段。"""
    return _head_names_comments(rule.get("content")) or _check_covers_comments(rule)


# 开头那一句只说评论的规则, 存的代码检查只查评论(2026-11-11, 审计 C1): 模型在写评论那场对话里记规则, check 的 where 常常
# 写成 ["body", "comments"] 或者干脆不写(默认标题 + 正文) —— 一条说评论的规矩就这样每次存档都拿去查笔记正文, 写笔记的人
# 收到一条和笔记无关的「建议改」。record_rule 记的时候就存成 ["comments"], 回包里说一句(COMMENT_CHECK_NOTE); 库里已经
# 存着的那一条读的时候按同一个判据算(score_drafts 的 rule_checks、my_rules 的 check 都过 _comment_check_rule), 不改库。
# 开头那一句里也点到正文 / 标题 / 笔记 / 话题、或者说的是笔记里引导评论的(_POST_WORDS)不收窄: 那是两边都管、或者管笔记的
# 规则, 收窄会悄悄少查正文。
# 2026-11-12 复审(C1), 还有两种不收窄 —— 原来「示例牌只在评论区出现，正文和标题不写」这种说笔记的规则, 因为第一个逗号之前
# 那半句说的是评论, where 被改成只查评论: 正文里写了不报, 评论里写了(规则要它在那儿)反而报; 带着 where 再记一次还是被改回去。
#   · 第一句(到句号 / 分号 / 换行为止, 逗号不算完)里点到正文 / 标题 / 笔记的(_POST_TAIL_WORDS; 只认说的只能是笔记的那几个词 —— 拿整张
#     _POST_WORDS 来认的话, 线上那条说评论的规矩第一句的后半带着「话题」这个词, 又不收窄了);
#   · where 里没有 comments 的: 记的时候是调用方明说的(「不写求评论的句子」where = body), 照存; 库里已经存着的是记的时候
#     定下的, 读的时候不再改。没写 where 的(默认标题 + 正文)记的时候照旧收窄, 回包里说一句; 模型带着 where 再记一次就照存。
# max_len 的检查只数标题 / 正文, 查不了评论(2026-11-12 复审 C3): 开头那一句只说评论的规则带着它存下去, 每篇笔记存档都报
# 「正文 N 字, 上限 30」, 评论反而一条不查 —— 这种 check 不存(规则原文照记), 回包里说一句(COMMENT_LEN_CHECK_NOTE)。
COMMENT_CHECK_NOTE = ("这条规则开头说的是评论, 所以它的 check 只查评论(where 存成 [\"comments\"]), 存档时不拿它查标题和正文。"
                      "标题、正文也要这样守的话, 另记一条说正文的规则。")
COMMENT_LEN_CHECK_NOTE = "这条规则开头说的是评论, 字数检查(max_len)只数标题 / 正文, 所以没存 check; 规则原文记下了, 写评论时照给。"
MY_RULES_COMMENT_CHECK_NOTE = "这条规则开头说的是评论, 它的 check 只查评论(where 按 [\"comments\"] 算)"
# 2026-11-12 codex review on aw#153: 「评论不写价格，全文也不写价格」里的「全文」原来不认, 带着 where = 正文 + 评论 记下来,
# 正文那一半被悄悄摘掉。「全文 / 文末 / 文中 / 通篇 / 文案 / 贴文」说的只能是笔记, 一并认。「话题 / 帖 / 开头 / 结尾」不放进来:
# 说评论的规矩里也常带这几个词(「评论不提帖子」「评论开头不要…」), 线上那条的第一句后半就带着「话题」。
_POST_TAIL_WORDS = ("正文", "标题", "笔记", "全文", "文末", "文中", "通篇", "文案", "贴文")
_POST_LATER_WORDS = _POST_TAIL_WORDS + ("稿", "封面", "配图", "话题")          # _later_part_for_posts: 第一句之后才用
# 「示例牌只能出现在评论区」「评论区才能提品牌」说的是这个词该待在哪儿, 不是评论该怎么写(2026-11-12 复审 X-1): 它的检查查的是
# 标题 / 正文。没写 where 的时候照「只说评论」收窄, 就成了正文里写了不报、评论里写了(规则要它在那儿)反而报。这种说法不收窄。
_ONLY_IN_COMMENTS_RE = re.compile(r"(?:只|仅|才)[^，,。；;]{0,8}评论|评论[^，,。；;]{0,8}才")


def _comment_only_text(content) -> bool:
    """这条规则说的只是评论: 开头那一句说的是评论、没点到笔记的哪一部分(_POST_WORDS), 第一句(到句号 / 分号 / 换行)里
    也没点到正文 / 标题 / 笔记, 说的也不是「某样东西只能待在评论区」(_ONLY_IN_COMMENTS_RE)。"""
    if not _head_names_comments(content) or any(w in _rule_head(content) for w in _POST_WORDS):
        return False
    sentence = re.split("[。；;\r\n]", content, maxsplit=1)[0]
    return not any(w in sentence for w in _POST_TAIL_WORDS) and not _ONLY_IN_COMMENTS_RE.search(sentence)


def _comment_only_where(content, kind: str, payload: dict | None, *, where_given: bool = True) -> bool:
    """这份检查该不该收窄到只查评论: 规则说的只是评论(_comment_only_text), 而 where 里除了评论还带着别的部位。where 里
    没有 comments 的不动, 除非是调用方没写 where 得来的默认值(``where_given=False``, 只有 record_rule 传)。"""
    where = (payload or {}).get("where")
    return (kind in ("forbidden_word", "forbidden_regex", "required_phrase") and isinstance(where, list)
            and where != ["comments"] and ("comments" in where or not where_given) and _comment_only_text(content))


def _comment_check_rule(rule: dict) -> dict:
    """库里一条带检查的规则 → 查的时候用的那一行: 该收窄的(_comment_only_where)回一份 where 只有 comments 的拷贝,
    别的原样回。不改传进来的那一行, 也不写库。"""
    spec = rulecheck.spec_of(rule)
    if spec is None or not _comment_only_where(rule.get("content"), spec["kind"], spec):
        return rule
    return {**rule, "rule_payload": {**{k: v for k, v in spec.items() if k != "kind"}, "where": ["comments"]}}


COMMENT_KINDS = ("product", "agency", "shop")      # judge 那边的 Literal, 写错会 422
MAX_SCORED_COMMENTS = 20                            # judge ThreadRequest.comments 的上限
_EXISTING_COMMENT_CHARS = 200
_POST_BODY_CHARS = 6000            # judge 那边只看前 600 字; 给模型看的留长一些, 但别把超长帖整篇灌进对话

COMMENT_SCORE_NOTE = ("评论检查: 只判不写库。passed=true 且 needs_review=false 才算这条过; fix 是必须改的(主要行为、点名品牌、"
                      "接住帖子、细节四项), style_fix 和 thread_fix 第一句(整组代码查)也是必须改的, 直接改, 不用问用户; "
                      "hints 只是参考, 不改不算没过。summary.passed 只数每条, 整组 passed=false 时照 thread_fix 第一句改。"
                      "照 fix、hints 改都不是要加长: 补一件具体的事就够, 不为凑字数加话。"
                      "没过的按这些改一轮再调一次 score_comments, 不要循环。"
                      "needs_review=true 交人工核实, 不能改成伪造的亲历: 那几条在 review_list 里, 跟用户说时逐条照 text 写全文"
                      "(不缩写、不省略、不用「…」代替), 后面跟上 why 里的疑点。judge_status 不是 ok 就说这次没判成, 不能说通过; "
                      "其中 judge_status=not_configured(check_scope=local_only)表示当前仅做纯本地检查, 未跑远端判定, 未配置绝不算通过。")
REVIEW_NEXT_STEP = ("review_list 里的几条要交人工核实: 跟用户说的时候每条照 text 原样写全文(不缩写、不省略、不用「…」或「同上」"
                    "代替), 标上 label, 后面跟上 why 里的疑点(why 是空的就说判定拿不准、要人看一眼); 不要为了消掉疑点反复改写, "
                    "具体经历、效果和数字依提供素材, 不编造。")
_REVIEW_GATE_NAMES = {"speech_act": "主要行为", "names_brand": "点名品牌", "echoes_post": "接住帖子", "detail_level": "细节"}


def _comment_judge_mode(project: dict | None) -> str | None:
    """项目在 default_params 里显式约定的评论判定模式(可选: ``local_only`` 或 ``remote``, 缺省或认不出回 None, 不新增必填项)。"""
    try:
        raw = delivery.parse_params((project or {}).get("default_params")).get(COMMENT_JUDGE_MODE_KEY)
    except Exception:                                   # noqa: BLE001
        return None
    if isinstance(raw, str) and raw.strip() in COMMENT_JUDGE_MODES:
        return raw.strip()
    return None


def _not_configured_comment_detail(reason: str, *, expected_remote: bool = False) -> str:
    """未配置远端评论判定时给写手的人话说明: 明确标示「当前仅做纯本地检查」且未配置不计为通过, 不带任何运维命令或环境变量名。"""
    if reason == NC_REASON_PROJECT_LOCAL_ONLY:
        return ("当前仅做纯本地检查：该项目按预期只跑本地代码写法底线与项目配比检查，未调用远端评论判定服务，"
                "未配置不计为判定通过。")
    if reason == NC_REASON_PROJECT_UNMAPPED:
        if expected_remote:
            return ("当前仅做纯本地检查：该项目预期接入评论判定服务但尚未完成项目关联，本次只跑了本地代码写法底线与项目配比检查，"
                    "未调用远端评论判定，不能算判定通过；请告知负责人核对项目关联。")
        return ("当前仅做纯本地检查：该项目尚未接入评论判定服务，本次只跑了本地代码写法底线与项目配比检查，"
                "未调用远端评论判定，未配置不计为判定通过。")
    if expected_remote:
        return ("当前仅做纯本地检查：该项目预期接入评论判定服务但服务当前未开启，本次只跑了本地代码写法底线与项目配比检查，"
                "未调用远端评论判定，不能算判定通过；请告知负责人核对服务状态。")
    return ("当前仅做纯本地检查：评论判定服务当前未开启，本次只跑了本地代码写法底线与项目配比检查，"
            "未调用远端评论判定，未配置不计为判定通过。")


def _local_check_summary(cands: list[dict], style: list[list[str]], checks: dict | None = None, *,
                         project_mix_checked: bool) -> dict:
    """纯本地检查覆盖摘要: 如实给出已查条数、是否跑了项目配比、是否发现本地问题, ``counts_as_pass`` 恒为 False(防误当成远端通过)。"""
    style_flagged = sum(1 for issues in style if issues)
    short_deficit = int(((checks or {}).get("short") or {}).get("short_by") or 0) if checks else 0
    neutral_checked = bool(((checks or {}).get("neutral") or {}).get("checked")) if checks else False
    return {
        "ran": True,
        "project_mix_checked": bool(project_mix_checked),
        "neutral_checked": neutral_checked,
        "comments": len(cands),
        "style_flagged": style_flagged,
        "short_deficit": short_deficit,
        "has_issues": bool(style_flagged or short_deficit),
        "counts_as_pass": False,
    }


# ── 评论的写法底线, 所有项目都管(2026-11-03, 见 deskcore/commentstyle.py) ──────────────────────────────
# 单独写评论这条路: comments_for 回包带 style, score_comments 判之前先查(style_fix)。跟着笔记交付的评论在 delivery 里查。
# 2026-11-09 加第四句: 一组里以品牌评价收尾的最多四分之一(commentstyle.brand_endings), score_comments 拿到项目之后数
# 2026-11-10: 每条再查「帖子里」和含糊指代(在 LINES 里); 整组再查重复的说法和开头(REPEAT_LINE); 长评论多用短句只提示
# 2026-11-11: 「帖子里」放宽成一提帖子就算(LINES 那一句跟着改); 加两句代码不查的: 不为凑字数加话、常识不写成新发现
COMMENT_STYLE_LINES = commentstyle.LINES + (commentstyle.PAD_LINE, commentstyle.COMMON_LINE,
                                            commentstyle.BRAND_ENDING_LINE, commentstyle.REPEAT_LINE,
                                            commentstyle.SENTENCE_LINE)
comment_style_issues = commentstyle.issues
COMMENT_STYLE_NEXT_STEP = ("style_fix 是代码查出的写法底线(句号、方言语气词、像要联系方式的字、提到帖子、「X那次」「X那栏」这类"
                           "含糊指代; 整组里重复的说法和开头; 一组里以品牌评价收尾的超过四分之一、项目定了提品牌的上限时超出的那几条), "
                           "和 fix 一样算没过: 照着改, 不用问用户。改完再判时整组全部送, 顺序和这次一样"
                           "(上限按整组算, 只送改过的几条就不准); 一批分几次判时, 前面几次判过的放进 earlier_comments, "
                           "后面的就不会和它们重复。")


# ── 项目定的一组评论配比(2026-11-10) ─────────────────────────────────────────────────────────────
# projects.default_params 里的 ``comment_set``(和 delivery / archived 同一个 JSON 字符串, 不加迁移), owner 用 SQL 配;
# 2026-11-11 起四个数(不含 column)写手也能在对话里改(set_comment_mix, 见 MIX_ 那一段):
#   {"brand_max": 0.5, "neutral_min": 0.3, "short_min": 0.2, "short_chars": 15, "column": "<飞书里那一列的列名>"}
# 每一项都可以不配, 不配的那一项不数。份额在 [0, 1], brand_max + neutral_min ≤ 1; short_chars 是 6~40 的整数(配了
# short_min 没配它时按 15); column 是飞书那一列的列名(1~20 字, 不带 | 和换行), 列名只在库里, 代码和测试里不写。
# 配错了不报错: 记日志, 回包里一句「配置不对, 这次按没配处理」, 别的照常。
COMMENT_SET_KEY = "comment_set"
_COMMENT_SET_KEYS = ("brand_max", "neutral_min", "short_min", "short_chars", "column")
_SHORT_CHARS_DEFAULT, _SHORT_CHARS_RANGE = 15, (6, 40)
_COLUMN_MAX = 20
MAX_EARLIER_COMMENTS = 60                           # 同一批前几次判过的, 只拿来查重复, 不送 Jev
_EARLIER_CHARS = 500
CELL_LINES_MAX, CELL_LINE_CHARS = 50, 200           # 帖子那一格里已有的维护评论, 最多读这么多
# 行首的编号(「1.」「2、」「(3)」); 「10:30 那场」「3.5 分」这种后面紧跟数字的不是编号
_CELL_NUMBERING = re.compile(r"^\s*(?:[0-9０-９]{1,3}\s*[.、．:：)）](?![0-9０-９])|[（(][0-9０-９]{1,3}[)）])\s*")
EXISTING_UNREAD_HINT = "这次没读到帖子下已有评论, 只查了组内重复"
MAX_NAMED_SKIPPED_NOTE = ("这个项目配了一组里提品牌的上限(comment_set), 由代码按品牌叫法数、按顺序留前面的; 这次传的 max_named "
                          "没有转给判定服务(那边按模型判的点名数、从前往后删, 两份修改单会打架)。")
DELIVERY_COLUMN_NEXT_STEP = ("delivery_column.text 是这组读者评论按「{column}」那一格的样子拼好的(一行一条, 不编号、不加标签; 和 "
                             "delivery_copy.comments 是同一份, 贴主回复不在里面): 交给用户时照 delivery_copy_next_step 原样整段放进"
                             "第一个代码块, 并说清贴进这条帖子那一行的「{column}」那一格; 那一格里已经有内容的, 接在最后另起一行贴, 不要"
                             "覆盖; 列名不要贴进格子里。贴几行就算发了几条: 只交真要发的那几条, 不加空行、标题或说明行。改过再判时用"
                             "最后一次回的那一份; 一批分几次判的(带 earlier_comments), 每一段用它最后一次判回的 text, 按判的顺序一段"
                             "接一段交(段和段之间也不加空行), 合起来贴进同一格。")
# 评论默认怎么交(2026-12-21, 评论组的需求): 以前没配飞书那一列的项目, score_comments 不给交付的样子, 写手那边的模型按自己的
# 习惯交成带序号的清单(「15. 讲真, …」), 复制进表单得一条条删序号; 写手只好每开一个新对话都补一句「整理成能直接复制到表单里的
# 版本, 帖主回复单独列出来, 不要序号」。现在所有项目都回 delivery_copy: 读者评论(comments)和贴主回复(replies, 评论位 role 是
# 贴主的)各拼成一段, 一行一条、条内换行换成空格、不编号不加标签; delivery_copy_next_step 叫模型各放进一个代码块交。只在回包
# 和工具说明里, 协议没改, 写手不用重导 skill。
COMMENT_OWNER_ROLE = "贴主"
DELIVERY_COPY_NEXT_STEP = ("交给用户时默认这样给(项目的评论规则或用户这次对交付格式另有要求的, 照那个): delivery_copy.comments "
                           "原样整段放进一个代码块(用 ``` 包起来), 一行一条; 有 delivery_copy.replies(贴主回复)的, 原样整段另放"
                           "第二个代码块; 只有贴主回复、没有 comments 的就只给这一个。代码块里只放评论原文: 不编号, 不加「读者：」"
                           "「贴主回复：」这类标签, 不加空行、标题或说明行; 共几条、贴主回复接在哪条评论下面, 写在代码块外面, 一句"
                           "就够。整组就给这一次, 不要再按条编号列一遍。改过再判时用最后一次回的那一份; 一批分几次判的(带 "
                           "earlier_comments), 每一段用它最后一次判回的, 按判的顺序接进同一个代码块(段和段之间不加空行)。"
                           "review_list 里要人核实的几条照旧在代码块外面逐条说疑点。")
COMMENTS_FOR_DELIVERY = ("交给用户时评论放进代码块, 一行一条, 不编号、不加标签; 有贴主回复的另放第二个代码块"
                         "(score_comments 回的 delivery_copy 是拼好的, 照它给)。")
# 整组那一句和它的下一步(2026-11-11): 11-10 晚上一位写手的模型把提品牌的上限读成「代码检查的看法」, 和它记得的一条要每条都带
# 品牌的旧规则(已经不生效)对着放, 按「硬约束优先」留了品牌; 短评一条没加(说会改变整批的口气), 还问用户要不要报给负责人。
# owner: 为什么每次都要回来找她才能改。所以那一句要自己说清: 条数是负责人给这个项目定的, 项目规则(和之前见过的旧规则原文)
# 说法不一样的以它为准, 直接改, 不问用户、不报负责人; 规则过时了写手当场能停掉(RULE_SELF_SERVICE)。
# 复审(11-11): 只压规则原文, 不压用户这次在对话里明说的(协议: 用户另有要求就照用户的; owner 也问「她自己就能在对话中更改吗」)。
# 用户明说要别的配比, 这一组照用户的写、交付时说一句(USER_MIX_NOTE)。
# 11-11 晚 owner: 「配比也开放吧」。配比本身也能在对话里改了(set_comment_mix, 见下面 MIX_ 那一段): 只是这一组想要别的配比 →
# 照用户的写, 不改项目的数; 用户明说这个项目以后都按新的 → 调 set_comment_mix, 不用找负责人。只有用户明说才改, 模型不为了让
# 检查通过自己去改。这几句里原来的「是负责人给这个项目定的」跟着改成「这个项目定的配比」: 数可能是写手照用户说的改过的,
# 再说是负责人定的就不对了; 「项目规则里说法不一样时以这里为准、直接改、不用问用户、不用报给负责人」一个字没动。
# 不写「最新」「比…都新」: 配比没有日期, 比不了谁新。整组那一句里没有配比的数(没配 comment_set, 只有重复、品牌收尾这些
# 所有项目都管的)时不说是负责人给这个项目定的, 也不带 set_next_step(那几条的 style_fix 有 style_next_step)。
# 复审 11-11: 「直接改」带上宾语。前面的名词现在是「配比」, 又有了一个改配比的工具: 光说「直接改, 不用问用户」会被读成
# 可以直接改配比 —— 和「只有用户明说才改」正好相反。这是整组没过时模型看到的那一句, 不能靠另一个字段把它读对。
SET_LINE_HEAD = "整组代码查(条数是这个项目定的配比, 项目规则里说法不一样时以这里为准; 照点名的几条直接改评论, 不用问用户): "
SET_LINE_HEAD_ALL = "整组代码查(所有项目都管; 直接改, 不用问用户): "
RULE_SELF_SERVICE = ("用户说哪条项目规则过时了: 当场用 set_rule_state 停掉(以后都不要用 retire, 先停一阵用 mute; memory_id "
                     "在 my_rules 里), 不用等负责人; 团队的、同事分享的哪条, 只是他自己不想用的, 用 off_for_me 只对他关掉; 要换成新说法用 "
                     "record_rule。")
USER_MIX_NOTE = ("用户这次明说要别的配比(比如每条都带品牌), 这一组就照用户的写, 交付时一句话说明和项目定的配比不一样; "
                 "用户明说这个项目以后都按新的配比, 就调 set_comment_mix 把项目的数改掉, 不用找负责人。"
                 "只有用户明说才改: 不为了让这一组通过自己去改配比。")
SET_NEXT_STEP = ("thread_fix 第一句里提品牌、中性、短评的条数是这个项目定的配比: 照它点名的几条直接改, 改完整组再判一次; "
                 "不用问用户, 也不用报给负责人。")
SET_BRAND_STEP = "项目规则里或之前见过的规则原文说要每条带品牌、要几条夸或背书的, 以这里的条数为准, 不算冲突。"
SET_SHORT_STEP = "短评不够: 把点名的几条压短, 或换成一句话短评(比如「蹲一个」「同问」), 这不算改口气。"
COMMENT_SET_HEAD = ("下面几个数是这个项目定的配比: 项目规则里或之前见过的规则原文要每条带品牌、要几条夸或背书的, "
                    "照这里写, 不算冲突; 品牌怎么称呼(全称、简称)照项目规则; 不用问用户, 也不用报给负责人。" + USER_MIX_NOTE)


class _CommentSetError(ValueError):
    pass


def _share(raw: dict, key: str) -> float | None:
    v = raw.get(key)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1:
        raise _CommentSetError(f"{key} 要是 0 到 1 之间的数, 现在是 {v!r}")
    return float(v)


def _validate_comment_set(raw) -> dict:
    if not isinstance(raw, dict) or not raw:
        raise _CommentSetError("comment_set 要是一个非空的 JSON 对象")
    bad = [k for k in raw if k not in _COMMENT_SET_KEYS]
    if bad:
        raise _CommentSetError(f"不认识的键 {bad}; 只认 {' / '.join(_COMMENT_SET_KEYS)}")
    cfg = {k: _share(raw, k) for k in ("brand_max", "neutral_min", "short_min")}
    if cfg["brand_max"] is not None and cfg["neutral_min"] is not None and \
            commentstyle._pct(cfg["brand_max"]) + commentstyle._pct(cfg["neutral_min"]) > 100:
        raise _CommentSetError("brand_max + neutral_min 不能超过 1")
    chars = raw.get("short_chars", _SHORT_CHARS_DEFAULT)
    lo, hi = _SHORT_CHARS_RANGE
    if isinstance(chars, bool) or not isinstance(chars, int) or not lo <= chars <= hi:
        raise _CommentSetError(f"short_chars 要是 {lo}~{hi} 的整数, 现在是 {chars!r}")
    cfg["short_chars"] = chars
    col = raw.get("column")
    if col is not None:
        if not isinstance(col, str) or not col.strip() or len(col.strip()) > _COLUMN_MAX \
                or any(ch in col for ch in "|\n\r"):
            raise _CommentSetError(f"column 要是 1~{_COLUMN_MAX} 个字的列名, 不带 | 和换行")
        col = col.strip()
    cfg["column"] = col
    return cfg


def _comment_set(project: dict) -> tuple[dict | None, str | None]:
    """项目行 → ``(校验过的 comment_set 或 None, 配错了时给回包的一句或 None)``。不抛。"""
    try:
        raw = delivery.parse_params((project or {}).get("default_params")).get(COMMENT_SET_KEY)
    except Exception:                                   # noqa: BLE001 — default_params 坏了: 别的路径各自记日志
        return None, None
    if raw is None:
        return None, None
    try:
        return _validate_comment_set(raw), None
    except _CommentSetError as exc:
        logger.warning("项目 %s 的 comment_set 配置不对, 按没配处理: %s", (project or {}).get("id"), exc)
        return None, f"这个项目的 comment_set 配置不对({exc}), 这次按没配处理: 一组里提品牌、中性、短评的条数没数, 请负责人改一下。"


def _comment_set_counts(cfg: dict | None) -> bool:
    """这份配比里有没有真在数的: 提品牌的上限不到 100%, 或中性、短评的下限大于 0(都按整数百分比, 和数的时候一样)。"""
    cfg = cfg or {}
    brand = cfg.get("brand_max")
    return (brand is not None and commentstyle._pct(brand) < 100) or any(
        cfg.get(k) is not None and commentstyle._pct(cfg[k]) > 0 for k in ("neutral_min", "short_min"))


def _comment_set_lines(cfg: dict) -> list[str]:
    """comments_for 回包里给模型的几句(按项目配的数, 拿 20 条举例)。第一句说这些数是这个项目定的配比、规则原文说法
    不一样的照这里写、用户这次明说要别的配比就照用户的、明说以后都按新的就调 set_comment_mix(2026-11-11, 见
    ``SET_LINE_HEAD`` 上面那段)。set_comment_mix 改完回的也是这几句。

    复审 11-11: 等于不数的那一项不出句子(提品牌的上限 100%、下限 0% —— 写手现在能把一项调成这样); 一个在数的数都
    没有时不带第一句(它说的是「下面几个数」), 只剩列那一句, 列也没配就是空的。"""
    nums = []
    if cfg.get("brand_max") is not None and commentstyle._pct(cfg["brand_max"]) < 100:
        nums.append(f"一组里提到品牌的最多 {commentstyle._pct(cfg['brand_max'])}%(20 条最多 "
                    f"{commentstyle.share_floor(20, cfg['brand_max'])} 条, 按顺序数), 不提品牌时也不用代称(这家、它家、缩写)")
    if cfg.get("neutral_min") is not None and commentstyle._pct(cfg["neutral_min"]) > 0:
        nums.append(f"至少 {commentstyle._pct(cfg['neutral_min'])}% 是中性评论: 不提品牌、不夸也不劝(提问、观望、自己的经历), "
                    f"20 条至少 {commentstyle.share_ceil(20, cfg['neutral_min'])} 条")
    if cfg.get("short_min") is not None and commentstyle._pct(cfg["short_min"]) > 0:
        nums.append(f"至少 {commentstyle._pct(cfg['short_min'])}% 是 {cfg['short_chars']} 字以内的一句话短评(20 条至少 "
                    f"{commentstyle.share_ceil(20, cfg['short_min'])} 条); 短评放在提问位或不带评论位; "
                    "经验位那条接住帖子说的事, 一两句就够")
    out = [COMMENT_SET_HEAD, *nums] if nums else []
    if cfg.get("column"):
        out.append(f"这组评论是这条帖子「{cfg['column']}」那一格的内容: 一行一条, 不编号、不加标签; "
                   "score_comments 回的 delivery_column.text 原样交")
    return out


# ── 在对话里改项目的配比(2026-11-11, owner: 「配比也开放吧」) ───────────────────────────────────────
# 写手的工具 set_comment_mix 改的是 ``default_params.comment_set`` 里的四个数; 贴进飞书哪一列(column)不在里面: 它和 TV 数
# 「预埋评论」的那一列是同一列, 换了那边就数不到了, 仍由负责人配。
#   · 能存进去的一定是 ``_validate_comment_set`` 认的: 合并完整个过一遍校验, 不过就不写 —— 工具收下的数不会事后被当成
#     「配置不对, 按没配处理」。
#   · ``default_params`` 仍存成 JSON **字符串**, 别的键(delivery / archived / isolation_terms …)原样带回去; 解析不了就不写
#     (同 delivery_format: 拿 {} 去合并会把别的键抹掉)。
#   · 留痕在同一个 JSON 里: ``comment_set_log``, 新的在前, 最多 20 条, 每条 {at(UTC), by(钥匙的备注名, 不是钥匙), before,
#     after}。时间和是谁由工具那一层传进来, 这里不看钟、不认人。
#   · 读、改、写不在一个事务里, 所以这里多做三件事(复审 11-11): ① 排队 —— 改这一列的七处都拿同一把项目锁
#     (``params_write_lock``, 2026-12-22 起跨进程: 那边写清了还有哪几种情况挡不住), ② 排到了再读一次项目行, 在最新的那份上
#     合并(不拿排队之前读的那份), ③ 写完再读一次, 配比或这次的留痕有一样对不上就照实说没改成。
COMMENT_SET_LOG_KEY = "comment_set_log"
COMMENT_SET_LOG_MAX = 20
MIX_KEYS = ("brand_max", "neutral_min", "short_min", "short_chars")
_MIX_SHARE_KEYS = ("brand_max", "neutral_min", "short_min")
_MIX_NAMES = {"brand_max": "提品牌的上限", "neutral_min": "中性评论的下限", "short_min": "一句话短评的下限",
              "short_chars": "一句话短评的字数"}
MIX_KEYS_HELP = ("能改的是 brand_max(提品牌的最多几成)、neutral_min(中性的至少几成)、short_min(一句话短评至少几成)、"
                 "short_chars(多少字以内算短评)。几成写小数或百分数: 七成是 0.7 或 70, 单写 7 是 7%。")
MIX_EMPTY = "mix 里没有要改的: 放要改的那几项, 比如 {\"brand_max\": 0.6}。" + MIX_KEYS_HELP
MIX_COLUMN_REFUSED = ("评论贴进飞书哪一列在这里改不了: 它和发布记录里数评论的那一列是绑着的, 换了那边就数不到了。"
                      "这次什么都没改; 用户要换列, 请用户找负责人。配比的四个数可以改, 去掉 column 再调一次。")
MIX_UNREADABLE = "这个项目的设置现在读不出来, 配比没有改。请用户找负责人看一下, 不用重试。"
MIX_EXISTING_BAD = ("这个项目现有的评论设置里有一项不是这里能改的, 配比没有改。请用户找负责人看一下, 不用重试; "
                    "这一组评论照 comments_for 这次回的写。")
# 复审 11-11: 库里原来就不对的是四个数里的一个(这次没带它)时, 不说「不是这里能改的」—— 它正是这里能改的。点出是哪一个、
# 要什么样的数; 改不改仍由用户定(只有用户明说才改), 所以两条路都给: 一起改掉, 或找负责人。
MIX_EXISTING_NUMBER_BAD = ("这个项目现有的{name}({key})读的时候不认(现在是 {shown}, {want}), 配比没有改。这个数这里能改: "
                           "用户同意的话, 把 {key} 也放进 mix 一起改掉再调一次; 不然请用户找负责人看一下。")
_MIX_WANT_SHARE = "要 0 到 100% 之间的数"
MIX_SUM = ("{brand}加{neutral}超过了 100%, 一组评论没法同时满足(中性评论是不提品牌的): 把其中一个调低, 或把中性的下限"
           "去掉(值写 null), 再调一次。")
MIX_UNCHANGED = "「{name}」的配比和现在的一样, 没有改。"
MIX_SUMMARY = "「{name}」一组评论的配比改了: {changes}。"
MIX_NOT_STORED = "这次没有改成: 存进去的和要改的不一样(可能刚好有人也在改这个项目的设置)。请再调一次。"
MIX_CLEARED_NOTE = ("这个项目现在没有定配比: 一组评论里提品牌、中性、短评的条数不再数, 所有项目都管的写法底线照旧。")
MIX_NEXT_STEP = ("把 summary 原样告诉用户。这个项目以后的评论都按新的配比(comment_set.lines)写; 这一组还没交的也照新的写, "
                 "再判时用的就是新的数。以后也只在用户明说要改这个项目的配比时调这个工具。")
# 改完之后一个在数的数都没有了(都去掉了, 或提品牌的上限 100%、下限 0%): comment_set.lines 里没有配比的句子, 不往那儿指
MIX_CLEARED_NEXT_STEP = ("把 summary 原样告诉用户。这个项目以后的评论不再数提品牌、中性、短评的条数, 别的写法底线照旧; "
                         "这一组还没交的也一样。以后也只在用户明说要改这个项目的配比时调这个工具。")
MIX_UNCHANGED_NEXT_STEP = "跟用户说一句配比和现在的一样、没有改, 评论照现在的配比写。"


class CommentMixError(ValueError):
    """set_comment_mix 的入参不对, 或这个项目的设置现在改不了。消息是念给调用方的一句; 工具层收成 InvalidInput(400)。"""


def _mix_share(key: str, v) -> float:
    """一个几成的数 → 0~1 的小数(整数百分比)。认小数(0.5)、百分数(50)、带百分号的字(「50%」); 1 是 100%。"""
    name, shown, pct = _MIX_NAMES[key], v, False
    if isinstance(v, str):
        t = v.strip().replace("％", "%")
        pct = t.endswith("%")
        try:
            v = float(t[:-1] if pct else t)
        except ValueError:
            v = None
        if pct and v is not None:
            v = v / 100
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")):
        raise CommentMixError(f"{name}({key})要是一个数: 小数(0.5)或百分数(50、\"50%\")都行, 现在是 {shown!r:.40}。")
    if not pct and 1 < v <= 100:
        v = v / 100
    if not 0 <= v <= 1:
        raise CommentMixError(f"{name}({key})要在 0 到 100% 之间: 小数(0.5)或百分数(50、\"50%\")都行, 现在是 {shown!r:.40}。")
    return commentstyle._pct(v) / 100                  # 代码按整数百分比数, 存的就是数的那个值


def _mix_chars(v) -> int:
    """一句话短评的字数 → 整数。认整数、整数样子的小数(15.0)、ASCII 数字写的字(「15」); 别的一律是那一句, 不抛别的错。

    复审 11-11: ``str.isdigit()`` 对「²」「①」也是真, ``int()`` 却不认; ``int(inf)`` / ``int(nan)`` 直接抛 —— 这几种原来漏成
    500(模型读到的是「服务坏了, 重试」, 不是哪个数不对)。11-28(set_delivery_tags 复审时发现): 一长串数字也不拿去 int() ——
    3.11 起超过 4300 位的 int(字符串) 和 repr(整数) 都直接抛 ValueError, 同样漏成 500; 念回去的那个值走 _dtags_repr。"""
    lo, hi = _SHORT_CHARS_RANGE
    shown = v
    if isinstance(v, str):
        t = v.strip()
        if t.isascii() and t.isdigit() and len(t) <= 6:
            v = int(t)
    elif isinstance(v, float) and v == v and abs(v) != float("inf") and v == int(v):   # 先挡 nan / inf, 再 int()
        v = int(v)
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise CommentMixError(f"{_MIX_NAMES['short_chars']}(short_chars)要是 {lo}~{hi} 的整数, 现在是 {_dtags_repr(shown, 40)}。")
    return v


def _mix_stored_ok(key: str, v) -> bool:
    """库里现有的这一个数, 读的时候认不认: 就是拿它单独过一遍读的时候那个校验(几成的 None 是没定, 认)。"""
    try:
        _validate_comment_set({key: v})
    except _CommentSetError:
        return False
    return True


def _mix_numbers(raw) -> dict:
    """库里那份 comment_set → 四个数(没定的是 None)。给回包的 before / after, 原样的值, 不带 column。"""
    raw = raw if isinstance(raw, dict) else {}
    return {k: raw.get(k) for k in MIX_KEYS}


def _mix_effective(raw: dict) -> dict:
    """比「改了没有」用的那一份: 几成那三项写着 null 和没有这一项是一回事(读的时候都当没定)。"""
    return {k: v for k, v in raw.items() if not (k in _MIX_SHARE_KEYS and v is None)}


def _mix_shown(key: str, raw: dict) -> str:
    """一个数说给人听的样子: 「50%」「15 字」「没定」; 提品牌 100%、下限 0% 标一句等于不限 / 不要求。"""
    v = raw.get(key)
    if key == "short_chars":
        if key not in raw:
            return f"{_SHORT_CHARS_DEFAULT} 字(默认)" if raw.get("short_min") is not None else "没定"
        if isinstance(v, bool) or not isinstance(v, int):
            return "读不出来"                           # 库里写的是 null、"12"、15.0: 读的时候不认, 不照着念成「12 字」
        return f"{v} 字"
    if v is None:
        return "没定(不数)"
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1:
        return "读不出来"                               # 库里原来的数不对(读的时候按没配处理): 不硬算一个百分比出来
    pct = commentstyle._pct(v)
    if key == "brand_max" and pct >= 100:
        return "100%(等于不限)"
    if key != "brand_max" and pct <= 0:
        return "0%(等于不要求)"
    return f"{pct}%"


def _mix_comment_set(cfg: dict | None) -> dict | None:
    """回包里的 comment_set: 和 comments_for 回的同一个样子; 没有配比的句子、也没配列时是 None。"""
    lines = _comment_set_lines(cfg) if cfg else []
    return {"lines": lines, "column": cfg.get("column")} if lines else None


def set_comment_mix(client, project_id: str, *, user_id: str | None, mix, by: str, at: str,
                    team_id: str | None = None) -> dict:
    """改一个项目一组评论的配比(``default_params.comment_set`` 里的四个数), 回改之前 → 改之后和新的那几句。

    ``mix``: 只放要改的键; 值是 None 的去掉那一项(不再数)。``by`` / ``at``: 留痕用的是谁、什么时候(UTC ISO), 工具层传进来。
    入参不对、项目的设置读不出来或有这里改不了的毛病 → ``CommentMixError``, 一个字不写。和现在一样 → 不写, ``changed`` false。
    这个项目正在存稿 / 补录、等了 PARAMS_LOCK_WAIT_SEC 还没放 → ``IngestBusy``(稍后再试), 一个字不写。
    """
    project = assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    pid = str(project["id"])
    if not isinstance(mix, dict) or not mix:
        raise CommentMixError(MIX_EMPTY)
    if "column" in mix:
        raise CommentMixError(MIX_COLUMN_REFUSED)
    unknown = [str(k)[:30] for k in mix if k not in MIX_KEYS]
    if unknown:
        raise CommentMixError(f"mix 里不认识 {'、'.join(unknown)}, 什么都没改。{MIX_KEYS_HELP}")
    wanted = {key: None if value is None else _mix_chars(value) if key == "short_chars" else _mix_share(key, value)
              for key, value in mix.items()}
    with params_write_lock(client, pid):                # 同一个项目排队: 排到了再读, 在最新的那份上改(见上面那段)
        project = store.project_row(client, pid) or project
        return _set_comment_mix_locked(client, project, pid, user_id=user_id, wanted=wanted, by=by, at=at)


def _set_comment_mix_locked(client, project: dict, pid: str, *, user_id, wanted: dict, by: str, at: str) -> dict:
    """``set_comment_mix`` 拿到锁之后的那一段: ``project`` 是锁里刚读的项目行, ``wanted`` 是查过的数(None 是去掉)。"""
    name = project.get("name") or ""
    try:
        params = delivery.parse_params(project.get("default_params"))
    except delivery.TemplateError as exc:
        logger.warning("set_comment_mix: 项目 %s 的 default_params 解析不了, 没有写: %s", pid, exc)
        raise CommentMixError(MIX_UNREADABLE) from exc
    old_raw = params.get(COMMENT_SET_KEY)
    if old_raw is not None and not isinstance(old_raw, dict):
        logger.warning("set_comment_mix: 项目 %s 的 comment_set 不是 JSON 对象, 没有写", pid)
        raise CommentMixError(MIX_EXISTING_BAD)
    old_raw = old_raw or {}
    new_raw = dict(old_raw)
    for key, value in wanted.items():
        if value is None:
            new_raw.pop(key, None)
            continue
        # 数没变(0.333 和 33%)就留着库里原来的写法。按**数**比, 不按念出来的样子比(复审 11-11): 库里写的是 "12" 时念出来
        # 也是「12 字」, 但读的时候不认 —— 那就不是「一样」, 这次写进去的是认的那个。
        stored = old_raw.get(key)
        same = stored is not None and _mix_stored_ok(key, stored) and (
            stored == value if key == "short_chars" else commentstyle._pct(stored) == commentstyle._pct(value))
        if not same:
            new_raw[key] = value
    for key in MIX_KEYS:                                # 这次没带的那几个数里, 库里原来就不认的: 点出来(它这里能改)
        if key in wanted or key not in new_raw or _mix_stored_ok(key, new_raw[key]):
            continue
        lo, hi = _SHORT_CHARS_RANGE
        logger.warning("set_comment_mix: 项目 %s 现有的 %s 读的时候不认, 没有写", pid, key)
        raise CommentMixError(MIX_EXISTING_NUMBER_BAD.format(
            name=_MIX_NAMES[key], key=key, shown=f"{new_raw[key]!r:.30}",
            want=f"要 {lo}~{hi} 的整数" if key == "short_chars" else _MIX_WANT_SHARE))
    cfg = None
    if new_raw:
        both = [new_raw.get(k) for k in ("brand_max", "neutral_min")]
        if None not in both and sum(commentstyle._pct(v) for v in both) > 100:
            raise CommentMixError(MIX_SUM.format(
                brand=f"{_MIX_NAMES['brand_max']}({commentstyle._pct(both[0])}%)",
                neutral=f"{_MIX_NAMES['neutral_min']}({commentstyle._pct(both[1])}%)"))
        try:
            cfg = _validate_comment_set(new_raw)       # 和读的时候同一个校验: 存进去的不会事后被当成配置不对
        except _CommentSetError as exc:
            # 四个数上面都查过了(这次给的, 和库里没动的): 走到这里是 column 或别的键不对, 那不是这里能改的
            logger.warning("set_comment_mix: 项目 %s 现有的 comment_set 过不了校验, 没有写: %s", pid, exc)
            raise CommentMixError(MIX_EXISTING_BAD) from exc
    before, after = _mix_numbers(old_raw), _mix_numbers(new_raw)
    out = {"project_id": pid, "project_name": name, "changed": False, "before": before, "after": after}
    # 一样, 或只是少了一个写着 null 的键: 没有改, 不写、不留痕。按写进库的样子比(15 和 15.0 在 Python 里相等, 读的时候不是)
    if _canonical(_mix_effective(new_raw)) == _canonical(_mix_effective(old_raw)):
        out["summary"] = MIX_UNCHANGED.format(name=name)
        out["comment_set"] = _mix_comment_set(cfg)
        out["next_step"] = MIX_UNCHANGED_NEXT_STEP
        return out
    log = params.get(COMMENT_SET_LOG_KEY)
    entry = {"at": at, "by": by or f"user {str(user_id)[:8]}", "before": dict(old_raw) or None,
             "after": dict(new_raw) or None}
    new_params = dict(params)                           # 别的键原样、原来的顺序
    if new_raw:
        new_params[COMMENT_SET_KEY] = new_raw
    else:
        new_params.pop(COMMENT_SET_KEY, None)           # 四个数都去掉、也没配列: 不留一个空壳(空对象过不了校验)
    new_params[COMMENT_SET_LOG_KEY] = [entry, *(log if isinstance(log, list) else [])][:COMMENT_SET_LOG_MAX]
    store.set_project_default_params(client, pid, json.dumps(new_params, ensure_ascii=False))
    # 以库里实际的值回报(同 record_rule / project_archive 的纪律), 不回报入参。配比要对得上, 留痕最前面那条也要是这次的
    # (复审 11-11): 配比碰巧一样、留痕却没了, 是另一个写拿旧的一份盖过来了 —— 照实说没改成, 请再调一次(再调时在最新的
    # 那份上合并)。别的键不比: 这次写完之后别人接着改了别的键, 这次的改动还在, 不该说成没改成。
    stored = store.project_row(client, pid) or {}
    try:
        stored_params = delivery.parse_params(stored.get("default_params"))
    except delivery.TemplateError:
        stored_params = None
    stored_log = (stored_params or {}).get(COMMENT_SET_LOG_KEY)
    landed = (stored_params is not None
              and _canonical(stored_params.get(COMMENT_SET_KEY) or {}) == _canonical(new_raw)
              and isinstance(stored_log, list) and bool(stored_log) and _canonical(stored_log[0]) == _canonical(entry))
    if not landed:
        logger.warning("set_comment_mix: 项目 %s 写完再读, 和要写的不一样 (user=%s)", pid, str(user_id)[:8])
        out.update(after=_mix_numbers((stored_params or {}).get(COMMENT_SET_KEY)), summary=MIX_NOT_STORED,
                   warning=MIX_NOT_STORED)
        return out
    logger.info("set_comment_mix: 项目 %s 的配比改了 (user=%s, 改了 %s)", pid, str(user_id)[:8],
                ",".join(k for k in MIX_KEYS if before[k] != after[k]))
    changes = [f"{_MIX_NAMES[k]} {_mix_shown(k, old_raw)} → {_mix_shown(k, new_raw)}"
               for k in MIX_KEYS if _mix_shown(k, old_raw) != _mix_shown(k, new_raw)]
    out["changed"] = True
    out["summary"] = MIX_SUMMARY.format(name=name, changes="; ".join(changes))
    out["comment_set"] = _mix_comment_set(cfg)
    counted = _comment_set_counts(cfg)
    if not counted:
        out["comment_set_note"] = MIX_CLEARED_NOTE     # 一个在数的数都没有了: 说清这个项目现在不数配比了(配了列的, 列照旧)
    out["next_step"] = MIX_NEXT_STEP if counted else MIX_CLEARED_NEXT_STEP
    return out


def _canonical(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


# ── 写手在对话里改交付稿的话题(2026-11-28, owner: 模板一个项目一份, 话题那一块写手自己改) ──────────────────────────
# 11-27 HATHERINE痘痘贴: 写手停了旧的话题规则, 记了一条「标签前 4 个跟正文、后 5 个跟痘痘, 不要那 5 个品牌标签」, 交付模板
# 却照旧每篇拼那 5 个固定话题 —— 规则库和模板互不相通, 10-20 起模板又只有负责人能改, 模型只能叫写手去找负责人。owner 11-28:
# 模板还是一个项目一份, 话题那一块(每篇写几个 content、固定加哪几个 fixed)写手在对话里改, 同 set_comment_mix 改配比。
#   · 只换 delivery.tags 的 content / fixed; conditional(按条件加的)和 locked(负责人锁住的固定话题)只有负责人用
#     delivery-format 改, 工具没有这两样的参数。default_params 别的键、delivery 别的键原样, 顺序不变。
#   · 锁住的写手去不掉: 新的 fixed 里没写的, 按它们现在在 fixed 里的先后接在后面留着(kept_locked), summary 说清是负责人锁的;
#     写了的(不分大小写)用模板里那个写法 —— 客户点名的话题怎么写不由这里改。最多 10 个只数写手自己的, 锁住的另算: 模型照说明
#     把锁住的也写进完整列表、和没写它们, 要的是同一个结果, 不能一个收一个拒。
#   · 合并完拿整份过 delivery.template_of(读的时候同一道闸), 不过就不写: 收下的设置不会事后被当成「模板坏了」。
#   · 和 set_comment_mix 同一把锁(params_write_lock): 两个都是读、改、写整列 default_params, 各用各的锁的话, 一个照样会拿
#     旧的一份把另一个盖掉。锁里再读一次项目行、写完再读一次核对。
#   · 留痕 delivery_tags_log 在 default_params 顶层(delivery 里的键校验是严的, 多一个不认识的键整个模板就坏了), 新的在前,
#     最多 20 条, 每条 {at, by, before: {content, fixed}, after: {content, fixed}}; at / by 由工具那一层传进来。
DELIVERY_TAGS_LOG_KEY = "delivery_tags_log"
DELIVERY_TAGS_LOG_MAX = 20
DTAGS_FIXED_MAX = 10                                # 写手这里给的固定话题最多几个(锁住的另算, 照留; 写没写进列表都不数)
DTAGS_TAG_CHARS = 20                                # 写手新加的一个话题最多几个字; 模板里已经有的(负责人收下过的)照收
DTAGS_EMPTY = ("content 和 fixed 至少给一个, 什么都没改: content 是每篇写几个话题(0~{hi} 的整数), fixed 是固定话题的完整列表"
               "(不要固定话题写 [])。")
DTAGS_CONTENT_BAD = "每篇写的话题个数(content)要是 0~{hi} 的整数, 现在是 {shown}。什么都没改。"
DTAGS_FIXED_NOT_LIST = "固定话题(fixed)要是一组话题, 比如 [\"示例话题\"], 不要固定话题写 []; 现在是 {shown}。什么都没改。"
DTAGS_FIXED_BAD = "固定话题第 {k} 个({shown})不是一个话题: 要是一个词, 不能是空的, 中间不能有空格或 #。什么都没改。"
DTAGS_FIXED_LONG = "固定话题第 {k} 个「{shown}」太长了: 一个话题最多 {n} 个字。什么都没改。"
DTAGS_FIXED_MANY = "固定话题最多 {n} 个(负责人锁定的另算), 这次去掉重复的还有 {got} 个。什么都没改。"
DTAGS_NO_TEMPLATE = "这个项目没有交付模板, 话题照项目规则写(记规则用 record_rule); 要模板找负责人。"
DTAGS_BROKEN = "这个项目的交付设置现在改不了, 请用户找负责人看一下, 不用重试。"
DTAGS_UNCHANGED = "「{name}」交付稿的话题和现在的一样, 没有改。"
DTAGS_SUMMARY = "「{name}」交付稿的话题改了: {changes}。"
DTAGS_LOCKED_KEPT = "{tags} 是负责人锁定的固定话题, 留着了(这里去不掉, 要去掉请找负责人)。"
DTAGS_CONDITIONAL = "按条件加的话题照旧(负责人定的, 这里改不了): {conds}。"
DTAGS_NOT_STORED = "这次没有改成: 存进去的和要改的不一样(可能刚好有人也在改这个项目的设置)。请再调一次。"
# 之前交付过的那几批没有记当时的话题设置: 页面(view_page_data)和改其中某篇重存时拼的整批(_whole_batch_delivery)都按现在的
# 模板拼, 没改的几篇用的是当时写的话题 —— 既不是当时交付的那一行, 也不是新设置要的个数(也不报)。先照实说, 见 §3.41。
DTAGS_NEXT_STEP = ("把 summary 原样告诉用户。这个项目以后的交付稿都按新的话题设置拼; 这一批还没存档的稿子照新的话题个数写"
                   "(delivery_requirements 是改完之后的要求, 和 open_project 回的同一个样子)。已经交付的不用重存; 不过之前交付过的"
                   "那几批, 打开页面或者以后改其中某篇重存时, 也按新的话题设置拼(没改的那几篇只有当时写的话题), 用户要之前的样子, "
                   "用当时交给他的那一份。以后也只在用户明说要改这个项目的话题个数或固定话题时调这个工具。")
DTAGS_UNCHANGED_NEXT_STEP = "把 summary 原样告诉用户; 这一批照 delivery_requirements 写。"


class DeliveryTagsError(ValueError):
    """set_delivery_tags 的入参不对, 或这个项目的交付设置现在改不了。消息是念给调用方的一句; 工具层收成 InvalidInput(400)。"""


def _dtags_repr(v, n: int) -> str:
    """念回给调用方的那个值, 最多 n 个字符。超过 4300 位的整数 repr() 本身就抛(3.11 起), 不能让报错那一句变成 500。"""
    try:
        return f"{v!r:.{n}}"
    except ValueError:
        return "一个太长的值"


def _dtags_content(v) -> int:
    """每篇写几个话题 → 整数。认整数、整数样子的小数(9.0)、ASCII 数字写的字(「9」); 别的一律是那一句(同 _mix_chars:
    bool 不算数, 先挡 nan / inf 再 int(), 「²」「①」这种 isdigit 是真、int() 不认的也只回那一句, 不漏成 500)。
    一长串数字不拿去 int(): 3.11 起超过 4300 位直接抛 ValueError(那就是 500), 而且怎么都不在范围里。"""
    hi, shown = delivery.MAX_CONTENT_TAGS, v
    if isinstance(v, str):
        t = v.strip()
        if t.isascii() and t.isdigit() and len(t) <= 6:
            v = int(t)
    elif isinstance(v, float) and v == v and abs(v) != float("inf") and v == int(v):
        v = int(v)
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= hi:
        raise DeliveryTagsError(DTAGS_CONTENT_BAD.format(hi=hi, shown=_dtags_repr(shown, 40)))
    return v


def _dtags_fixed(raw) -> list[str]:
    """写手给的固定话题 → 本体的列表。一个一个按模板的认法(delivery.clean_tag: 去 #、去 [话题], 空的、中间有空格或 # 的
    不是话题); 不分大小写去重、留第一个(交付稿的话题行也是这么去重的, 留着第二个只会让 summary 多念一个拼不出来的)。
    个数的上限不在这里查: 锁住的不数, 得拿到模板(锁里)才知道哪几个是锁住的。"""
    if not isinstance(raw, (list, tuple)):
        raise DeliveryTagsError(DTAGS_FIXED_NOT_LIST.format(shown=_dtags_repr(raw, 40)))
    out, seen = [], set()
    for k, item in enumerate(raw, 1):
        t = delivery.clean_tag(item)
        if t is None:
            raise DeliveryTagsError(DTAGS_FIXED_BAD.format(k=k, shown=_dtags_repr(item, 30)))
        if t.casefold() not in seen:
            seen.add(t.casefold())
            out.append(t)
    return out


def _dtags_shown(fixed: list[str]) -> str:
    return "、".join("#" + t for t in fixed) if fixed else "没有"


def _dtags_pair(tags: dict) -> dict:
    """模板(校验过的)的话题设置 → 回包和留痕里的 {content, fixed}。"""
    return {"content": tags.get("content"), "fixed": list(tags.get("fixed") or [])}


def set_delivery_tags(client, project_id: str, *, user_id: str | None, content=None, fixed=None, by: str, at: str,
                      team_id: str | None = None) -> dict:
    """改一个项目交付模板里的话题设置(``delivery.tags`` 的 content / fixed), 回改之前 → 改之后和改完之后的
    ``delivery_requirements``。

    ``content`` / ``fixed`` 是 None 的不动(至少给一个); ``fixed=[]`` 是不要固定话题(锁住的照留)。``by`` / ``at``: 留痕用的
    是谁、什么时候(UTC ISO), 工具层传进来。入参不对、项目没有交付模板、模板或设置读不了 → ``DeliveryTagsError``, 一个字不写。
    和现在一样 → 不写、不留痕, ``changed`` false。锁没等到 → ``IngestBusy``(同 set_comment_mix)。
    """
    project = assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    pid = str(project["id"])
    if content is None and fixed is None:
        raise DeliveryTagsError(DTAGS_EMPTY.format(hi=delivery.MAX_CONTENT_TAGS))
    want_content = None if content is None else _dtags_content(content)
    want_fixed = None if fixed is None else _dtags_fixed(fixed)
    with params_write_lock(client, pid):                # 和 set_comment_mix 同一把: 同一列 default_params(见上面那段)
        project = store.project_row(client, pid) or project
        return _set_delivery_tags_locked(client, project, pid, user_id=user_id, content=want_content, fixed=want_fixed,
                                         by=by, at=at)


def _set_delivery_tags_locked(client, project: dict, pid: str, *, user_id, content: int | None,
                              fixed: list[str] | None, by: str, at: str) -> dict:
    """``set_delivery_tags`` 拿到锁之后的那一段: ``project`` 是锁里刚读的项目行, ``content`` / ``fixed`` 是查过的(None 不动)。"""
    name = project.get("name") or ""
    try:
        params = delivery.parse_params(project.get("default_params"))
        tpl = delivery.template_of({"default_params": params})
    except delivery.TemplateError as exc:
        logger.warning("set_delivery_tags: 项目 %s 的交付模板读不了, 没有写: %s", pid, exc)
        raise DeliveryTagsError(DTAGS_BROKEN) from exc
    if tpl is None:
        raise DeliveryTagsError(DTAGS_NO_TEMPLATE)
    old = tpl["tags"]
    new_fixed, kept = list(old["fixed"]), []
    if fixed is not None:
        known = {delivery.tag_key(t) for t in old["fixed"]} | {delivery.tag_key(c["add"]) for c in old["conditional"]}
        for k, t in enumerate(fixed, 1):
            if len(t) > DTAGS_TAG_CHARS and delivery.tag_key(t) not in known:
                raise DeliveryTagsError(DTAGS_FIXED_LONG.format(k=k, shown=t[:DTAGS_TAG_CHARS] + "…", n=DTAGS_TAG_CHARS))
        locked = {delivery.tag_key(t): t for t in old.get("locked", [])}    # 没配锁时规范形状里没这个键
        own = sum(1 for t in fixed if delivery.tag_key(t) not in locked)
        if own > DTAGS_FIXED_MAX:
            raise DeliveryTagsError(DTAGS_FIXED_MANY.format(n=DTAGS_FIXED_MAX, got=own))
        new_fixed = [locked.get(delivery.tag_key(t), t) for t in fixed]
        have = {delivery.tag_key(t) for t in new_fixed}
        # 没写的锁住的话题按它们现在在 fixed 里的先后接上(不按 locked 写的先后): 写手只是去掉别的话题时, 客户点名的那几个在
        # 交付稿里的先后不变; 锁住的全在、写手又要全去掉的, 结果就是现在那一份, 不写。
        for t in old["fixed"]:
            key = delivery.tag_key(t)
            if key in locked and key not in have:
                have.add(key)
                kept.append(locked[key])
        new_fixed += kept
    before = _dtags_pair(old)
    after = {"content": old["content"] if content is None else content, "fixed": new_fixed}
    out = {"project_id": pid, "project_name": name, "changed": False, "before": before, "after": after}
    if kept:
        out["kept_locked"] = kept
    locked_note = DTAGS_LOCKED_KEPT.format(tags=_dtags_shown(kept)) if kept else ""
    # 按写进库的样子比(本体、顺序、大小写都算): 顺序和写法都会改交付稿里的那一行
    if _canonical(after) == _canonical(before):
        out["summary"] = DTAGS_UNCHANGED.format(name=name) + locked_note
        out["delivery_requirements"] = delivery.requirements(tpl)
        out["next_step"] = DTAGS_UNCHANGED_NEXT_STEP
        return out
    raw_dlv = params["delivery"]                        # template_of 过了: 是个对象
    new_tags = dict(raw_dlv["tags"]) if isinstance(raw_dlv.get("tags"), dict) else {}
    if content is not None:
        new_tags["content"] = content
    if fixed is not None:
        new_tags["fixed"] = new_fixed
    new_params = dict(params)                           # 别的键原样、原来的顺序; delivery 里也是只换 tags 这一项
    new_params["delivery"] = {**raw_dlv, "tags": new_tags}
    try:
        new_tpl = delivery.template_of({"default_params": new_params})   # 和读的时候同一道闸
    except delivery.TemplateError as exc:
        logger.warning("set_delivery_tags: 项目 %s 改完的模板过不了校验, 没有写: %s", pid, exc)
        raise DeliveryTagsError(DTAGS_BROKEN) from exc
    log = params.get(DELIVERY_TAGS_LOG_KEY)
    entry = {"at": at, "by": by or f"user {str(user_id)[:8]}", "before": before, "after": after}
    new_params[DELIVERY_TAGS_LOG_KEY] = [entry, *(log if isinstance(log, list) else [])][:DELIVERY_TAGS_LOG_MAX]
    store.set_project_default_params(client, pid, json.dumps(new_params, ensure_ascii=False))
    # 以库里实际的值回报(同 set_comment_mix): 话题设置要对得上, 留痕最前面那条也要是这次的; 别的键不比
    stored = store.project_row(client, pid) or {}
    try:
        stored_params = delivery.parse_params(stored.get("default_params"))
        stored_tpl = delivery.template_of({"default_params": stored_params})
    except delivery.TemplateError:
        stored_params, stored_tpl = None, None
    stored_log = (stored_params or {}).get(DELIVERY_TAGS_LOG_KEY)
    landed = (stored_tpl is not None and _canonical(_dtags_pair(stored_tpl["tags"])) == _canonical(after)
              and isinstance(stored_log, list) and bool(stored_log) and _canonical(stored_log[0]) == _canonical(entry))
    if not landed:
        logger.warning("set_delivery_tags: 项目 %s 写完再读, 和要写的不一样 (user=%s)", pid, str(user_id)[:8])
        out.pop("kept_locked", None)
        out.update(after=_dtags_pair(stored_tpl["tags"]) if stored_tpl else None, summary=DTAGS_NOT_STORED,
                   warning=DTAGS_NOT_STORED)
        return out
    logger.info("set_delivery_tags: 项目 %s 的话题设置改了 (user=%s, 改了 %s)", pid, str(user_id)[:8],
                ",".join(k for k in ("content", "fixed") if before[k] != after[k]))
    changes = []
    if before["content"] != after["content"]:
        changes.append(f"每篇写的话题 {before['content']} 个 → {after['content']} 个")
    if before["fixed"] != after["fixed"]:
        changes.append(f"固定话题 {_dtags_shown(before['fixed'])} → {_dtags_shown(after['fixed'])}")
    summary = DTAGS_SUMMARY.format(name=name, changes="; ".join(changes)) + locked_note
    conds = new_tpl["tags"]["conditional"]
    if fixed is not None and conds:                     # 用户要的是「不要这些话题」时, 按条件加的那几个还会出现: 先说一句
        summary += DTAGS_CONDITIONAL.format(conds="; ".join(
            "标题或正文提到" + "".join(f"「{w}」" for w in c["when_any"][:5]) + f"时加 #{c['add']}" for c in conds[:5]))
    out.update(changed=True, summary=summary, delivery_requirements=delivery.requirements(new_tpl),
               next_step=DTAGS_NEXT_STEP)
    return out


def _cell_lines(text: str) -> list[str]:
    """飞书那一格 → 一条一条的评论: 按行切, 去掉开头的编号, 空行不要, 最多 CELL_LINES_MAX 行、每行 CELL_LINE_CHARS 字。"""
    out = []
    for line in (text or "").splitlines():
        line = _CELL_NUMBERING.sub("", line).strip()
        if line:
            out.append(line[:CELL_LINE_CHARS])
        if len(out) >= CELL_LINES_MAX:
            break
    return out


def _brand_aliases(project: dict) -> list[str]:
    """项目的品牌叫法(projects.brand + 交付模板评论栏的 must_mention_any; 都没有退回项目名)。模板读不了就不用它, 不报错。"""
    extra: list[str] = []
    try:
        tpl = delivery.template_of(project)
        extra = list(((tpl or {}).get("comments") or {}).get("must_mention_any") or [])
    except Exception:                                   # noqa: BLE001 — 只是多几个叫法
        extra = []
    return commentstyle.brand_aliases(project.get("brand"), project.get("name"), extra)


def _comment_label(c: dict, i: int) -> str:
    sid = (c.get("slot") or {}).get("id")
    return f"位 {sid}" if sid else f"第 {i + 1} 条"


# ── 调用留痕里评论那一块的数(2026-11-11, deskcore/calllog.py, docs/deskcore.md §3.8) ─────────────────────────────
# 回包里只有要改的那几句话, 数不出「哪一样检查打回了几条」「帖子是怎么对上的」。这几个函数把数记给这一次调用的那一行
# (calllog.note): 只有条数、固定的词和 8 位代号, 评论、帖子、规则的字一个都不记; 不改回包。没人在收(CLI、用例直接调 core)
# 时 note 什么都不做。
def _post_source(note: dict | None) -> str:
    """帖子是怎么对上的: ``tv``(按链接)/ ``tv_by_text``(按贴来的正文)/ ``pasted``(没对上 TV 的笔记)。"""
    return "pasted" if note is None else "tv_by_text" if note.get(TV_BY_TEXT_FLAG) else "tv"


def _post8(note: dict | None, body: str) -> str:
    """这篇帖子的 8 位代号, 只给调用留痕按帖子归并用(同一篇帖子的评论判了几次): 对上 TV 笔记的按笔记号算, 没对上的按贴来的
    正文(去掉空白)算。是 sha256 的前 8 位, 还原不出笔记号和正文; 这两样本身都不记。"""
    key = (f"note:{note.get('note_id')}" if note is not None and note.get("note_id")
           else "body:" + "".join((body or "").split()))
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]


def _note_comment_counts(cands: list[dict], earlier: list[str]) -> None:
    """这一组几条、带了几条前面判过的、几条没带评论位、写法底线每样打回几条(只看每条自己的那五样, 不含整组的)。

    W-62 ③(D-188): 另记 ``w62`` —— 这次调用落在哪一组(调用这一刻的 learned_group, 周报再按同一篇帖子前 12 小时里最近那次
    comments_for 归组)和这一组评论的几个数(readernums.counts: 条数、字数的中位和合计、带表情或贴纸的条数、带问号的条数)。
    只有整数和组名; 算不出来就不记这一块。"""
    if not calllog.active():
        return
    kinds: dict[str, int] = {}
    for c in cands:
        for kind in commentstyle.issue_kinds(c["text"]):
            kinds[kind] = kinds.get(kind, 0) + 1
    extra: dict = {}
    try:
        now = _utcnow()
        extra["w62"] = {"g": _learned_group_now(now=now)[0], "v": readernums.SHAPE_REV,
                        **readernums.counts([c["text"] for c in cands])}
        extra["w62_at"] = _w62_at(now)                  # 组定下来的那一刻(见 _w62_at)
    except Exception as exc:                            # noqa: BLE001 — 附带的几个数, 不能碰判评论
        logger.debug("w62 comment counts skipped (%s)", type(exc).__name__)
    calllog.note(n=len(cands), earlier=len(earlier), no_slot=sum(1 for c in cands if not c["slot"]), style=kinds,
                 **extra)


def _note_comment_checks(checks: dict) -> None:
    """整组那几样各打回几条: 提品牌超出、重复的说法或开头、品牌收尾超出(都是条数), 短评、中性还差几条。没数的那一样不记
    (项目没定这一项; 中性要判定结果, 没判成就没数)。"""
    fields = {"repeats": len((checks.get("repeats") or {}).get("flagged") or ()),
              "endings_over": len((checks.get("ends") or {}).get("excess") or ())}
    if checks.get("brand") is not None:
        fields["brand_over"] = len(checks["brand"].get("excess") or ())
    if checks.get("short") is not None:
        fields["short_by"] = int(checks["short"].get("short_by") or 0)
    if (checks.get("neutral") or {}).get("checked"):
        fields["neutral_by"] = int(checks["neutral"].get("short_by") or 0)
    calllog.note(**fields)


def _set_checks(cands: list[dict], style: list[list[str]], project: dict, cfg: dict | None,
                earlier=(), existing=()) -> dict:
    """拿到项目之后、判之前, 代码数整组(2026-11-09 品牌收尾, 2026-11-10 配比和重复)。只读文字, 不调模型。

    按这个顺序, 「太多」的(提品牌超出的、重复的、品牌收尾超出的)按给的顺序留前面的, 后面那几条的改法并进它们的 style_fix
    (就地改 ``style``); 「太少」的(中性、短评)是整组的, 判完再定(``_set_line``)。
      1. 提品牌超出(配了 brand_max): 超出的那几条要去掉品牌;
      2. 重复的说法和开头(所有项目): ``existing``(帖子下已有的)、``earlier``(同一批前几次判过的)只当参照;
      3. 以品牌评价收尾超过四分之一: 第 1 步要去掉品牌的那几条按空的算(条数不变), 免得同一条既叫它删品牌又叫它把品牌往前挪;
      4. 短评条数(配了 short_min)。
    中性条数要 Jev 判的主要行为, 判完由 ``_neutral_check`` 补上。"""
    texts = [c["text"] for c in cands]
    labels = [_comment_label(c, i) for i, c in enumerate(cands)]
    aliases = _brand_aliases(project)
    cfg = cfg or {}
    brand = None
    masked = list(texts)
    if cfg.get("brand_max") is not None:
        brand = commentstyle.brand_share(texts, aliases, labels, brand_max=cfg["brand_max"])
        for i, line in brand["fix"].items():
            style[i] = [*style[i], line]
            masked[i] = ""
    rep = commentstyle.repeated_clauses(texts, aliases, labels, earlier=earlier, existing=existing)
    for i, lines in rep["fix"].items():
        style[i] = [*style[i], *lines]
    ends = commentstyle.brand_endings(masked, aliases, labels)
    for i, line in ends["fix"].items():
        style[i] = [*style[i], line]
    short = None
    if cfg.get("short_min") is not None:
        short = commentstyle.short_share(texts, labels, short_chars=cfg["short_chars"], short_min=cfg["short_min"])
    return {"texts": texts, "labels": labels, "aliases": aliases, "cfg": cfg, "brand": brand, "repeats": rep,
            "ends": ends, "short": short, "neutral": None}


def _neutral_check(checks: dict, per_comment: list | None) -> None:
    """判完补上中性条数(配了 neutral_min): 不提品牌、Jev 判的主要行为不夸不劝。``per_comment`` 是 None(没判成)时记一句没数。"""
    cfg = checks["cfg"]
    if cfg.get("neutral_min") is None:
        return
    acts = None
    if per_comment is not None:
        acts = [((v if isinstance(v, dict) else {}).get("profile") or {}).get("speech_act") for v in per_comment]
    prefer = (checks["brand"] or {}).get("excess") or []
    checks["neutral"] = commentstyle.neutral_share(checks["texts"], checks["aliases"], checks["labels"],
                                                   neutral_min=cfg["neutral_min"], speech_acts=acts, prefer=prefer)


def _set_line(checks: dict) -> tuple[str | None, bool]:
    """代码数出来的整组那一句(放 thread_fix 第一句, 判定服务的几条挤不掉它)和整组过没过: ``(那一句或 None, 整组没过)``。

    「太少」的(中性、短评不够)只能整组改, 算整组没过; 「太多」的已经在那几条的 style_fix 里, 这里只总说一句。"""
    parts, fail = [], False
    for key in ("brand", "neutral", "short", "repeats"):
        res = checks.get(key)
        if res and res.get("segment"):
            parts.append(res["segment"])
            if key in ("neutral", "short") and res.get("short_by"):
                fail = True
    if checks["ends"].get("thread_fix"):
        parts.append(checks["ends"]["thread_fix"])
    head = SET_LINE_HEAD if _set_fired(checks) else SET_LINE_HEAD_ALL
    return ((head + "; ".join(parts)) if parts else None), fail


def _set_fired(checks: dict) -> set[str]:
    """整组那一句里有项目配比的哪几样(提品牌、中性、短评; 只有配了 comment_set 的项目才会有)。"""
    return {k for k in ("brand", "neutral", "short") if (checks.get(k) or {}).get("segment")}


def _set_next_step(checks: dict) -> str | None:
    """整组那一句的下一步(复审 11-11): 只在那一句里有配比的数时给, 按这次真报了的几样拼: 提品牌、中性报了才说规则里要每条带
    品牌的以条数为准, 短评真不够才说怎么补短评。没有配比的数(只有重复、品牌收尾)回 None。"""
    fired = _set_fired(checks)
    if not fired:
        return None
    out = SET_NEXT_STEP
    if fired & {"brand", "neutral"}:
        out += SET_BRAND_STEP
    if (checks.get("short") or {}).get("short_by"):
        out += SET_SHORT_STEP
    return out + USER_MIX_NOTE + RULE_SELF_SERVICE


def _style_block(cands: list[dict], style: list[list[str]], checks: dict | None = None) -> dict:
    """没判成 / 判不全的回包也带上代码查出的写法问题: 那几样不用等判定服务, 照样能改。整组那几样(品牌、重复、收尾、短评)
    要先拿到项目, 查帖子之前就没判成的(线程占满、查帖子超时)没有它们; 中性条数要判定结果, 没判成时那一句说这次没数。"""
    rows = [{"index": i, "slot": (c["slot"] or {}).get("id"), "style_fix": issues}
            for i, (c, issues) in enumerate(zip(cands, style)) if issues]
    out = {"style_issues": rows, "style_next_step": COMMENT_STYLE_NEXT_STEP} if rows else {}
    if checks:
        _neutral_check(checks, None)
        line, _fail = _set_line(checks)
        if line:
            out["thread_fix"] = [line]
        step = _set_next_step(checks)
        if step:
            out["set_next_step"] = step
        if checks["ends"].get("thread_hint"):
            out["thread_hints"] = [checks["ends"]["thread_hint"]]
    return out


def _is_owner_reply(cand: dict) -> bool:
    """贴主回复: 评论位(默认的 reply, 或自定义的)role 是贴主。和送给判定服务的 role 同一个口径(_comment_payload)。"""
    return (cand.get("slot") or {}).get("role") == COMMENT_OWNER_ROLE


def _delivery_lines(cands: list[dict]) -> tuple[list[str], list[str]]:
    """``(读者评论, 贴主回复)``, 各按给的顺序, 一条一行(条内换行换成空格)。"""
    one_line = lambda c: " ".join(c["text"].split())
    return ([one_line(c) for c in cands if not _is_owner_reply(c)],
            [one_line(c) for c in cands if _is_owner_reply(c)])


def _delivery_copy(cands: list[dict]) -> dict:
    """所有项目: 这组评论拼成能直接复制的一两段(2026-12-21): ``comments`` 读者评论、``replies`` 贴主回复, 各一行一条、
    不编号不加标签; 哪一样一条都没有就不带那一样的键。"""
    readers, owners = _delivery_lines(cands)
    copy: dict = {}
    if readers:
        copy.update(comments="\n".join(readers), comments_lines=len(readers))
    if owners:
        copy.update(replies="\n".join(owners), replies_lines=len(owners))
    return {"delivery_copy": copy, "delivery_copy_next_step": DELIVERY_COPY_NEXT_STEP}


def _delivery_column(cfg: dict | None, cands: list[dict]) -> dict:
    """配了 column 的项目: 这组读者评论按飞书那一格的样子拼好(一行一条, 条内换行换成空格, 不编号不加标签; 2026-12-21 起
    贴主回复不拼进来, 在 delivery_copy.replies)。没配、或一条读者评论都没有, 回 {}。"""
    col = (cfg or {}).get("column")
    readers, _owners = _delivery_lines(cands)
    if not col or not readers:
        return {}
    return {"delivery_column": {"column": col, "text": "\n".join(readers), "lines": len(readers)},
            "delivery_column_next_step": DELIVERY_COLUMN_NEXT_STEP.format(column=col)}


def _review_why(v: dict) -> str:
    """Jev 说要人核实的那条, 疑点在哪: 拿不准的门槛题(带现在判成什么)、有题没判出来。Jev 没给就是空的。"""
    advisory = set(v.get("advisory") or [])
    profile = v.get("profile") or {}
    parts = []
    for q in v.get("ambiguous") or []:
        if q in advisory:
            continue
        now = profile.get(q)
        parts.append(f"{_REVIEW_GATE_NAMES.get(q, q)}" + (f"(现在判「{now}」)" if now else ""))
    why = ("判定拿不准: " + "、".join(parts)) if parts else ""
    if "漏答" in (v.get("flags") or []):
        why = (why + "; " if why else "") + "有门槛题判定没答出来"
    return why


def _tv_post_text(note: dict) -> tuple[str, str]:
    title, body = (note.get("title") or "").strip(), (note.get("body") or "").strip()
    if not body:
        t2, body = tvlink.parse_raw(note.get("raw_content"))
        title = title or t2
    return title, body


TV_VANISHED_FLAG = "_vanished"
TV_VANISHED_NOTE = ("TV 里这条链接只剩飞书里已删 / 挪去别的表的旧记录: 项目是按那行旧记录对的, 已有评论停在它消失前。"
                    "帖子要是挪去了别的项目, 带那个项目的 project_id 和帖子正文再调一次。")
_TV_VANISHED_WHY = ("TV 里这条链接只剩飞书里已删 / 挪去别的表的旧记录, 对不到你的项目(帖子可能挪了表、新表还没同步)。"
                    "把帖子的标题和正文贴过来, 并告诉我是哪个项目")


def _note_from_link(client, link: str) -> tuple[dict | None, str | None]:
    """发布链接 → TV 的笔记(多条同链接取最近发布的那条)。回 ``(笔记, 认不出时的原因)``; 查库异常上抛。

    飞书里已删 / 挪走的行(TV 的 v_notes_vanished)让位给活的那行: 运营挪表之后同一条链接在 TV 里有两行, 发布时间
    一样, 排序只剩 note_id, 旧项目的那行会排在前面(BJS_phase1_… < BJS_phase2_…, I-22)。只剩已删的行时照样回它,
    但带上 ``TV_VANISHED_FLAG``, 由调用方说清楚它是旧记录。视图读不到时按原来的办法取, 不因为它拦评论。"""
    key = tvlink.link_key(link)
    if key is None:
        return None, "认不出这条链接(只认小红书 / xhslink / 抖音 / t.cn 的发布链接)"
    rows = store.tv_notes_by_link_token(client, key[1],
                                        accept=lambda r: tvlink.link_key(r.get("publish_url")) == key)
    if not rows:
        return None, ("TV 里还没有这条链接(笔记每天同步一次; 短链和长链也互相认不出)。"
                      "把帖子的标题和正文贴过来, 并告诉我是哪个项目")
    rows.sort(key=lambda r: str(r.get("publish_time") or ""), reverse=True)
    try:
        gone = store.tv_vanished_note_ids(client, [r.get("note_id") for r in rows])
    except Exception:                                   # noqa: BLE001 — 同 016 视图不在时的退路: 照旧取
        logger.exception("comments_for: 查 v_notes_vanished 失败, 按发布时间取最近的那条")
        gone = set()
    live = [r for r in rows if str(r.get("note_id")) not in gone]
    if live:
        return live[0], None
    return {**rows[0], TV_VANISHED_FLAG: True}, None


def _narrow_note_projects(targets: list[dict], mine: list[dict]) -> list[dict]:
    """一条笔记对着调用者好几个写作台项目、夜里又没对上时, 先去掉暂时不用的(project_archived), 再决定问不问(2026-11-03)。

    TUGE的飞书表对着团队 8 个项目, 7 个是早就归档的方向(TUGE D-1…D-7) —— 不去掉的话近 60 天 144 条TUGE链接里 126 条要
    写手在 8 个名字里挑。list_projects 默认也不列它们。
    两条不去的:
      · 这张表自己的补录目标(``ingest_target``)归档了也留着: 它是这张表的本家, 归档的项目照样能写(归档不锁人);
        去掉它可能只剩一个挂在这张表上的别的项目, 不问就定成那个, 规则全是别的品的;
      · 一个在用的都没有就照旧全给, 不替他挑。
    不按「哪张表的本家」替他定(复审 11-03): 成人藻油那张表(BJS_phase2)里 10-07～10-19 的帖是青少年款(D-129 更正:
    指回 BJS-藻油 的 42 篇里 41 篇; 夜里没对上、只靠 ingested 指回的 25 篇里 24 篇), 按「这张表的帖子写的就是这张表的
    品」定成成人项目, 评论就丢了青少年款那几条硬规则。几个都在用就照旧问。
    """
    live = [p for p in mine if not project_archived(p)]
    if not live:
        return mine
    home = {str(t["project_id"]) for t in targets if t.get("ingest_target") and t.get("project_id")}
    return [p for p in mine if not project_archived(p) or str(p["id"]) in home]


def _project_for_note(client, note: dict, project_id: str | None, user_id,
                      *, team_id: str | None = None) -> tuple[dict | None, list[dict]]:
    """笔记所在的 TV 项目 → 调用者能访问的写作台项目: ``(项目, [])``, 或者定不下来时 ``(None, 可选的项目)``。

    一个 TV 项目可以对好几个写作台项目(WTG 15 个方向): 先看这条笔记夜里对上的是哪一个(tv_note_links), 对不上
    又有不止一个归调用者的, 让调用者选, 不替他猜 —— 猜错了评论规则和硬规则都是别的方向的(codex review on aw#107)。
    不归调用者的一律 PermissionError(不回帖子内容, 也不回 TV 项目号 —— 拿着一把 key 挨个试链接, 不该能问出别人的
    项目号)。"""
    tv_pid = str(note.get("project_id") or "")
    targets = store.tv_targets_of(client, tv_pid) if tv_pid else []
    ids = [str(t["project_id"]) for t in sorted(targets, key=lambda t: not t.get("ingest_target"))
           if t.get("project_id")]
    if project_id:
        if str(project_id) not in ids:
            raise PermissionError(
                f"这条链接的笔记不属于你给的项目 {project_id}。"
                "是不是链接贴错了, 或者项目选错了? 帖子不在 TV 里对得上的话, 把正文贴过来、不带链接也行。")
        return assert_project_access(client, project_id, user_id=user_id, team_id=team_id), []
    if len(ids) > 1 and note.get("note_id"):
        try:
            row = store.tv_link(client, str(note["note_id"])) or {}
        except Exception:                               # noqa: BLE001 — 查不到就让用户选, 不替他猜
            logger.exception("comments_for: 查这条笔记的对照失败 (note=%s)", note.get("note_id"))
            row = {}
        linked = str(row.get("project_id") or "") if row.get("match_kind") in _TV_BACKFILL_KINDS else ""
        if linked in ids:
            # 只认真对上的那几档: ingested / unmatched 那一行的 project_id 是这个 TV 项目的补录目标(按项目给的默认),
            # 不是这条笔记写的方向
            try:
                return assert_project_access(client, linked, user_id=user_id, team_id=team_id), []
            except (PermissionError, ProjectNotFound):
                pass
    mine = []
    for pid in ids:
        try:
            mine.append(assert_project_access(client, pid, user_id=user_id, team_id=team_id))
        except (PermissionError, ProjectNotFound):
            continue
    if len(mine) > 1:
        mine = _narrow_note_projects(targets, mine)
    if len(mine) == 1:
        return mine[0], []
    if mine:
        return None, [{"id": p["id"], "name": p.get("name")} for p in mine]
    raise PermissionError(
        "这条链接的笔记没有对到任何归你的写作台项目上(还没接上, 或者那个项目不归你)。"
        "告诉我要写的是哪个项目, 并把帖子正文贴过来。")


# ── 没有链接时按贴来的正文找帖(2026-11-02) ──────────────────────────────────────────────────────────
# 写手常常不给链接, 只贴正文(飞书那一行的正文格整段复制: 带不带标题行、末尾带不带话题都有) + project_id。原来这条路不找
# TV, existing_comments 永远是空的, 模型照样会写出和已有评论重复的问题。现在只在这个写作台项目对着的 TV 项目
# (tv_project_map)里找一次: 挑正文里两段最长的连续文字(store.TV_TEXT_RUN_CHARS, 截 16 字)逐段粗筛, 每段一次查询、一页
# 30 条, 再在 Python 里按全文比 —— 去标点、剥话题之后的四字串, 交集占**较大那一边**的比例 ≥ TEXT_MATCH_SIM(两个方向的
# 包含度都够、长度也差不多)才算同一篇。只比正文对正文(_text_score): 贴来的整格开头就是这条笔记的标题时先剥掉再比。
#
# 阈值 0.90 的依据(11-02 查生产库 truth_vault.notes 全部 19 个项目, 同项目两两比, 正文去标点后不完全相同的 52.8 万对):
#   · 链接不同的两篇里到 0.90 的只有 2 对(0.951 / 0.937), 都是同一段文案隔几天又发了一次; 紧挨着的 7 对在 0.875 ~ 0.897:
#     同标题同开头的另一版、同一个故事写了两三版、一篇整段包含另一篇再加一句 —— 阈值放到 0.85 就会把它们认成同一篇;
#   · 同一条链接的两行(挪表 / 改过的旧行)9 对里 4 对 ≥ 0.90、3 对 0.80 ~ 0.90、2 对不到 0.6 —— 改得多的认不出, 只是退回贴正文;
#   · 共用的品牌话术、一整行话题撞不到这个数: 话题先剥掉, 一句话术三十来字, 占不到一篇两三百字的帖子的一成半。
# 这些数都是正文对正文量的, 所以标题不能进分(复审 on a3d12e6): 原来笔记那边还拿「标题 + 正文」比, 贴来的整格带着标题行时
# 比的就成了标题 + 正文对标题 + 正文, 同标题的另一版多出十来个共同的四字串 —— RIO 的两组同标题不同链接的帖子正文 0.893 /
# 0.897, 带上标题是 0.905 / 0.902, 过了线。现在笔记正文自己不以标题开头、贴来的却以它开头, 那一截就是标题行, 剥掉再比;
# 11-02 再查: 映射的 10 个 TV 项目 3295 篇带标题的里正文以自己标题开头的只有 14 篇(这种不剥, 贴来的照原样比)。
# 宁可认不出(和原来一样照贴来的正文写), 不把别的帖子的评论安到这篇头上。正文完全一样的两行生产库有 261 对: 153 对是同一条
# 链接(挪表留下的旧行等, 活的那行优先), 69 对链接不同(同一段文案发了两次)分不出是哪一篇。几条都过线时先按帖子(发布链接)
# 比谁更像; 活的优先只在同一条链接的几行之间(同 _note_from_link) —— 别的帖子活着不该压过这篇只剩已删那行的原文(复审 on
# a3d12e6); 一样像的再看活不活、再取发布最近的。回包里说清楚是按正文对上的。
# 尽力而为: 查库出错只记日志, 照原来走贴正文那条路, 不抛、不拦写评论。score_comments 11-10 起也走这一步(Codex on aw#149):
# 判的标题正文照旧用贴来的, 对上的笔记只用来取已有评论查重复 —— 不然 comments_for 给写手看过的已有评论, 判的时候
# 一条都不比。多的两次查询(各约 10 ms)算在同一个判定截止里; 对上的笔记评论读不到时当没对上, 不提示。
TV_BY_TEXT_FLAG = "_by_text"
TEXT_MATCH_SIM = 0.90
TEXT_MATCH_MIN_CHARS = 20          # 去标点后不到这么多字不查(同 tvlink.MIN_PREFIX: 太短的到处撞)
TEXT_MATCH_TRIES = 2               # 最多粗筛两段; 没对上就当没找到, 不往下翻
_TEXT_RUN_RE = re.compile(f"[{store.TV_TEXT_RUN_CHARS}]{{{store.TV_TEXT_RUN_MIN},}}")
# 复审(on a3d12e6): 原来说「用户说不是这一篇, 请用户给发布链接再调一次」—— 链接在 TV 里没找到时带链接再调还是走这条路、
# 对上同一篇, 绕圈。现在让模型别用这份评论, 照贴来的正文写
TV_BY_TEXT_NOTE = ("帖子是按贴来的正文在 TV 里对上的(没有链接, 或链接在 TV 里没找到); 同一段正文发过不止一条时取最近发布的那条。"
                   "用户说不是这一篇: 别用 existing_comments / note_id, 照贴来的正文写, 不用再调。")
TV_VANISHED_BY_TEXT_NOTE = "按正文对上的这条在 TV 里只剩飞书里已删 / 挪去别的表的旧记录, 已有评论停在它消失前。"


def _text_form(text: str) -> tuple[str, set[str]]:
    """拿去比的样子: 去标点、剥话题之后的串, 带四字串。"""
    norm = fp.normalize(tvlink.strip_hashtags(text))
    return norm, tvlink.grams(norm)


def _text_sim(a: tuple[str, set[str]], b: tuple[str, set[str]]) -> float:
    """完全一样 1.0; 否则四字串交集 / 较大那一边(两边都要有 FUZZY_MIN_GRAMS 个, 太短的只认完全一样)。"""
    if a[0] == b[0]:
        return 1.0
    if min(len(a[1]), len(b[1])) < tvlink.FUZZY_MIN_GRAMS:
        return 0.0
    return len(a[1] & b[1]) / max(len(a[1]), len(b[1]))


def _text_score(pasted: tuple[str, set[str]], title: str, body: str) -> float:
    """贴来的正文 vs 一条笔记的(标题, 正文): 只比正文对正文, 阈值是按这个量的。

    贴来的开头就是笔记的标题、笔记正文自己又不以标题开头时, 那一截是飞书正文格里的标题行, 剥掉再比; 标题不进分 ——
    同标题的另一版带上标题会多出一截共同的四字串, 把 0.89 推过 0.90。标题对不上的就照原样比(多出来的字只会压低分)。"""
    note = _text_form(body)
    if not note[0]:
        return 0.0
    head = fp.normalize(title)
    if head and pasted[0].startswith(head) and not note[0].startswith(head):
        rest = pasted[0][len(head):]
        pasted = (rest, tvlink.grams(rest))
    return _text_sim(pasted, note)


def _text_probe(text: str) -> tuple[tuple[str, set[str]], list[str]] | None:
    """贴来的正文 → ``(拿去比的正文, 拿去粗筛的几段)``; 太短、或没有一段够长的连续文字时回 None(不查)。

    带「【标题】…【正文】…」标记的按标记拆开、只留正文(同 TV 的 raw_content); 不带的整段当正文, 第一行是标题也没关系 ——
    _text_score 按笔记的标题剥掉。粗筛的段从剥了话题的正文里挑最长的两段(一样长取靠前的), 截前 16 字。"""
    body = tvlink.strip_hashtags(tvlink.parse_raw(text)[1])
    form = _text_form(body)
    runs = list(dict.fromkeys(r[:store.TV_TEXT_RUN_MAX]
                              for r in sorted(_TEXT_RUN_RE.findall(body), key=len, reverse=True)))
    if len(form[0]) < TEXT_MATCH_MIN_CHARS or not runs:
        return None
    return form, runs[:TEXT_MATCH_TRIES]


def _tv_post_key(row: dict) -> str:
    """同一篇帖子的几行(挪表留下的旧行等)认发布链接; 没有链接的各算各的。"""
    key = tvlink.link_key(row.get("publish_url"))
    return key[0] if key else (str(row.get("publish_url") or "").strip() or f"note:{row.get('note_id')}")


def _note_from_text(client, project_id: str, post_body: str) -> dict | None:
    """贴来的正文 → 这个写作台项目对着的 TV 项目里的同一篇笔记(带 ``TV_BY_TEXT_FLAG``), 对不上回 None。

    调用方已经过了归属闸; 这里只查 ``tv_project_map`` 里这个项目对着的 TV 项目, 回来的行再核一遍项目号, 别的项目的
    笔记不回。查库出错只记日志、回 None, 不抛。"""
    try:
        probe = _text_probe(post_body)
        if probe is None:
            return None
        pasted, runs = probe
        tv_ids = sorted({str(r["tv_project_id"]) for r in store.tv_projects_of(client, project_id)
                         if r.get("tv_project_id")})
        if not tv_ids:
            return None
        found: dict[str, tuple[float, dict]] = {}
        for run in runs:
            for row in store.tv_notes_by_text_run(client, run, tv_ids):
                if str(row.get("project_id") or "") not in tv_ids or not row.get("note_id"):
                    continue
                score = _text_score(pasted, *_tv_post_text(row))
                if score >= TEXT_MATCH_SIM:
                    found[str(row["note_id"])] = (score, row)
        # 两段都查完再排, 不提前停(codex review on aw#138, 两轮): ilike 是逐字比的, 某一行在某一段里标点和贴来的不一样就会
        # 漏掉它 —— 第一段只找到改过几个字的另一篇、或只找到同一篇已删的那行时, 原文 / 活的那行要靠第二段。多一次查询
        # (最大的项目约 10 ms), 换来下面的排序看得到全部候选。
        hits = list(found.values())
        if not hits:
            return None
        try:
            gone = store.tv_vanished_note_ids(client, [r["note_id"] for _, r in hits])
        except Exception:                               # noqa: BLE001 — 同 _note_from_link: 视图读不到就照旧取
            logger.exception("comments_for: 按正文找帖时查 v_notes_vanished 失败, 按相似度和发布时间取")
            gone = set()
        # 先按帖子比谁更像(同一段文案改了几个字又发一次时, 贴来的是哪一版就是哪一版; 别的帖子活着也不压过这篇的原文),
        # 同一条链接的几行里活的优先(同 _note_from_link), 再取更像的, 再取发布最近的
        best: dict[str, float] = {}
        for score, row in hits:
            key = _tv_post_key(row)
            best[key] = max(best.get(key, 0.0), score)
        hits.sort(key=lambda h: (best[_tv_post_key(h[1])], str(h[1]["note_id"]) not in gone, h[0],
                                 str(h[1].get("publish_time") or "")), reverse=True)
        row = hits[0][1]
        note = {**row, TV_BY_TEXT_FLAG: True}
        if str(row["note_id"]) in gone:
            note[TV_VANISHED_FLAG] = True
        return note
    except Exception:                                   # noqa: BLE001 — 尽力而为, 不因为它让写评论报错
        logger.exception("comments_for: 按正文在 TV 里找帖失败, 照贴来的正文写 (project=%s)", project_id)
        return None


def _resolve_post(client, *, user_id, link: str, project_id: str, post_title: str,
                  post_body: str, by_text: bool = False,
                  team_id: str | None = None) -> tuple[dict | None, str, str, dict | None, dict | None]:
    """评论要接的那篇帖子 → ``(项目, 标题, 正文, TV 笔记或 None, 缺东西时的回包或 None)``。

    有链接先按链接找 TV(找到了按笔记反查项目、过归属闸); 找不到、或没给链接, 就用贴过来的正文 + project_id
    (同样过闸)。两样都没有时回一份 ``resolved=false`` 的回包, 不报错 —— 那是正常的下一步。
    用户贴了正文时以贴的为准(发布后可能改过), 链接只用来定项目和取已有评论。
    ``by_text``(comments_for 和 score_comments 开): 走贴正文那条路时, 过了闸再按正文在这个项目的 TV 笔记里找一次
    (``_note_from_text``), 找到的笔记只用来取已有评论, 标题正文照旧用贴来的。
    """
    link, project_id = (link or "").strip(), (project_id or "").strip()
    post_title, post_body = (post_title or "").strip(), (post_body or "").strip()
    note, why = (None, None)
    if link:
        note, why = _note_from_link(client, link)
    project = choices = None
    if note is not None:
        try:
            project, choices = _project_for_note(client, note, project_id or None, user_id, team_id=team_id)
        except PermissionError:
            if not note.get(TV_VANISHED_FLAG):
                raise
            # 只剩飞书里已删 / 挪走的旧行: 它的 TV 项目不一定是帖子现在所在的项目(I-22: 成人藻油从 BJS_phase1 挪去新表,
            # 写手给的是成人项目), 不拿它挡人 —— 当作链接没找到, 走贴正文那条路(那条路照样过归属闸, 旧行的内容不回)。
            note, why = None, _TV_VANISHED_WHY
    if note is not None:
        if project is None:
            return None, "", "", None, {
                "resolved": False, "need": ["project_id"], "choices": choices,
                "note": "这条笔记所在的 TV 项目对着你的好几个写作台项目, 夜里也还没对上是哪一个。问用户写的是哪个"
                        "(choices 里选), 再带 project_id 调一次。"}
        title, body = _tv_post_text(note)
        if post_body:
            title, body = post_title or title, post_body
        if not body:
            # TV 里有这条, 但正文是空的(飞书那行只有链接): 光凭标题写评论、判评论都没意义, 让用户贴正文
            # (codex review on aw#107)。项目已经对上了, 回包里带上, 下一次带 project_id 调就行。
            return None, "", "", None, {
                "resolved": False, "need": ["帖子的正文"], "project_id": project["id"],
                "note": f"TV 里有这条笔记, 但没有正文。请用户把帖子正文贴过来, 再带 post_body 和 "
                        f"project_id={project['id']} 调一次。"}
        return project, title, body, note, None
    if post_body and project_id:
        project = assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
        note = _note_from_text(client, str(project["id"]), post_body) if by_text else None
        return project, post_title, post_body, note, None
    need = []
    if not post_body:
        need.append("帖子的标题和正文")
    if not project_id:
        need.append("是哪个项目(list_projects 里的 project_id)")
    return None, "", "", None, {
        "resolved": False, "need": need,
        "note": (why + "。" if why else "") + "请用户补上: " + "、".join(need) + "。补齐后再调一次。"}


# 每次 comments_for 现取规则(2026-11-11): 同一场对话里早先拿到的规则原文(包括已经停掉的)不算数。只说规则原文, 不压用户这次
# 在对话里明说的要求(复审 11-11, 见 SET_LINE_HEAD 上面那段)
COMMENTS_FOR_RULES_NOW = "规则以这次回的为准, 前面对话里见过的规则原文和这次不一样的不算(可能已经停掉了)。"
# 定了配比的项目一组是 20 到 50 条, 评论位只有四个(2026-11-11, 审计 F5 / C7): 原来不管哪个项目都说「按 slots 每位写一条
# …每条评论带 slot 的 id」, 模型给 20 条各挂一个 id → 同一个 id 重复, 整个调用被拒(那一步在读库之前, 日志里看不见);
# 自己编一个 id(q3、q5)也被拒。能用的那条路(多出来的不带 slot)原来只在短评那一句里带了半句。只改给模型看的这几句:
# 四个位是四种评论, 一个 id 最多用一次, 其余的不带 slot, 整组一次交。没定配比的项目那一句一个字不动。
COMMENTS_FOR_SET_SLOTS = ("slots 是四种评论(q1 / q2 提问、exp 经验或推荐、reply 贴主回 q1), 不是只写四条: 一组不止四条时, "
                          "每个 slot 的 id 整组最多用一次, 其余的评论不带 slot; ")
COMMENTS_FOR_SET_SCORE = (f"写完把整组放在一次 score_comments 里交(不按 slot 拆成几次; 一次最多 {MAX_SCORED_COMMENTS} 条, "
                          "超过的按顺序分段判、前面判过的放进 earlier_comments; 帖子参数和这次一样: link, 或 post_title / "
                          "post_body + project_id)。")
COMMENT_SET_NEXT_STEP = ("这个项目定了一组的配比(comment_set.lines), 和 style 一样要守; 项目规则里说法不一样的"
                         "以它为准, 不算冲突, 不用问用户; 用户这次明说要别的配比, 这一组就照用户的写, 交付时一句话说明; "
                         "用户明说这个项目以后都按新的配比, 调 set_comment_mix 改, 不用找负责人。")


def _comment_rules(client, project_id: str, user_id,
                   *, team_id: str | None = None) -> tuple[list[str], list[str]]:
    """``(评论规则, 硬约束)``: 管评论的规则(_is_comment_rule, 任何 severity)+ 其余的 hard。合规硬约束对评论一样管用。
    一条 hard 的评论规则只在第一个列表里: 两个列表合起来, 生效的 hard 和管评论的 soft 一条不少、也不重复。"""
    hard, soft = store.shared_memories(client, project_id, user_id, team_id=_effective_team(user_id, team_id))
    text = lambda m: (m.get("content") or "").strip()
    comment = [text(m) for m in hard + soft if _is_comment_rule(m)]
    hard_only = [text(m) for m in hard if not _is_comment_rule(m)]
    return comment, hard_only


# 写评论也带上写手自己的文风(2026-12-28, docs/deskcore.md §3.68): 以前调校笔记只进写笔记的简报, 评论写出来谁的都一个样。
MY_COMMENT_STYLE_NOTE = ("用词、语气照这几条写, 让评论像用户本人; 和 style、comment_rules、hard_rules、comment_set、用户这次说的"
                         "不一样时, 以它们为准")


def _my_comment_style(client, pid, *, user_id=None) -> dict | None:
    """comments_for 回包里的 ``my_style``: 调校笔记里只管评论的几条在前, 别的跟着。没有笔记、读不到都回 None(不拦写评论)。"""
    if not user_id:
        return None
    notes, _ = store.get_user_calibration(client, pid, user_id, strict=False)
    lines = styleprefs.for_comments(notes)
    return {"lines": lines, "note": MY_COMMENT_STYLE_NOTE} if lines else None


def comments_for(client, *, user_id: str | None, link: str = "", project_id: str = "",
                 post_title: str = "", post_body: str = "",
                 team_id: str | None = None) -> dict:
    """写评论之前一次拿齐: 帖子(按链接从 TV 找, 找不到就用贴过来的正文)、已有评论、本项目管评论的规则、默认评论位。

    只贴了正文 + project_id 时也按正文在这个项目的 TV 笔记里找一次(``_note_from_text``): 对上了 ``source`` 是
    ``tv_by_text``、已有评论照样带回; 对不上或查不成就是 ``pasted``, 和原来一样。
    找不到帖子又没贴正文时**不报错**, 回 ``resolved=false`` + 一句该让用户补什么 —— 那是正常的下一步, 不是故障。
    帖子所在的项目不归调用者时报 PermissionError, 不回帖子内容。归属闸在 ``_resolve_post`` 里, 两条路都过。
    项目配了 ``comment_set``(2026-11-10): 回包多一个 ``comment_set``(按配的数写的几句 + 列名); 配了列名时, 帖子那一格里
    已有的维护评论也放进 ``existing_comments``(``source`` 是列名), 读不到只记日志、回一句。
    W-62 ③(2026-11-30): ``next_step`` 最后可能多一句这个项目读者评论的几个数(``_reader_numbers_step``), 别的键不变。
    """
    project, title, body, note, missing = _resolve_post(
        client, user_id=user_id, link=link, project_id=project_id, post_title=post_title, post_body=post_body,
        by_text=True, team_id=team_id)
    if missing is not None:
        return missing
    comment_rules, hard_rules = _comment_rules(client, project["id"], user_id, team_id=team_id)
    cfg, cfg_note = _comment_set(project)
    existing = []
    rows: list[dict] = []
    if note is not None:
        try:
            rows = store.tv_note_comments(client, str(note["note_id"]))
        except Exception:                               # noqa: BLE001
            if not note.get(TV_BY_TEXT_FLAG):
                raise
            # 按正文对上的是尽力而为: 评论读不到就当没对上, 照贴来的正文写(和原来一样), 不让写评论报错
            logger.exception("comments_for: 按正文对上的笔记读评论失败, 照贴来的正文写 (note=%s)", note.get("note_id"))
            note = None
    source = _post_source(note)
    calllog.note(source=source, post8=_post8(note, body))
    if note is not None:
        rows.sort(key=lambda r: (r.get("comment_order") is None, r.get("comment_order") or 0))
        existing = [{"order": r.get("comment_order"), "role": r.get("comment_role"),
                     "is_reply": bool(r.get("parent_comment_id")),
                     "text": (r.get("content") or "").strip()[:_EXISTING_COMMENT_CHARS]}
                    for r in rows if (r.get("content") or "").strip()]
    tv_existing = len(existing)
    cell_unread = False
    cell_empty = False
    column = (cfg or {}).get("column")
    if note is not None and column:
        try:
            cell = _cell_lines(store.tv_note_extra_text(client, str(note["note_id"]), column))
        except Exception:                               # noqa: BLE001 — 只是少一份参照, 不拦写评论
            logger.exception("comments_for: 读帖子那一格已有的维护评论失败 (note=%s)", note.get("note_id"))
            cell, cell_unread = [], True
        cell_empty = not cell and not cell_unread
        existing += [{"order": None, "role": None, "is_reply": False, "text": line, "source": column} for line in cell]
    counted = _comment_set_counts(cfg)
    next_step = ((COMMENTS_FOR_SET_SLOTS if counted else "按 slots 每位写一条(贴主答疑那条回 q1), ")
                 + "守 hard_rules、comment_rules 和 style(所有项目都管), 别和 existing_comments 里已经有的问题重复; "
                 + (COMMENTS_FOR_SET_SCORE if counted else
                    "写完把整组交给 score_comments(帖子参数和这次一样: link, 或 post_title / post_body + "
                    "project_id; 每条评论带 slot 的 id)。") + COMMENTS_FOR_RULES_NOW)
    out = {"resolved": True, "source": source, "project_id": project["id"],
           "project_name": project.get("name"),
           "post": {"title": title, "body": body[:_POST_BODY_CHARS]},
           "existing_comments": existing,
           "comment_rules": comment_rules, "hard_rules": hard_rules,
           "slots": [dict(s) for s in DEFAULT_COMMENT_SLOTS],
           "style": list(COMMENT_STYLE_LINES),
           "next_step": next_step}
    mine = _my_comment_style(client, project["id"], user_id=user_id)
    if mine:
        out["my_style"] = mine
    cfg_lines = _comment_set_lines(cfg) if cfg else []
    if cfg_lines:                                       # 有在数的数或配了列(复审 11-11: 都没有就不带一个空的 comment_set)
        out["comment_set"] = {"lines": cfg_lines, "column": column}
        if counted:
            out["next_step"] = next_step + COMMENT_SET_NEXT_STEP
        if column and len(existing) > tv_existing:
            out["next_step"] += (f"existing_comments 里 source 是「{column}」的, 是这条帖子那一格里已经有的维护评论: "
                                 "里面用过的说法也别再用; 它们是按以前的规矩写的(提品牌多、短评少), 只拿来避开重复, "
                                 "配比照 comment_set。")
    card_block = _ctx_comment_block(client, project["id"], user_id=user_id)     # §3.55: 卡上的策略方向和红线(开关开着、有整理好的卡才有)
    if card_block:
        out["project_card"] = card_block
    # §3.60 行业知识库(D-238): 开关开着、项目订了包、帖子对得上核过的条目才有; 不抛, 不碰别的键
    know_block = knowledge.comment_block(client, project, f"{title or ''}\n{body or ''}")
    if know_block:
        out["domain_knowledge"] = know_block
    gap = knowledge.gap_notice(client, project, comments=True)  # 12-24: 写评论不用先开项目, 开场那一句在这里也说
    if gap:
        out["knowledge_gap"] = gap
    out["next_step"] += COMMENTS_FOR_DELIVERY           # 默认交付的样子(2026-12-21); 读者数那一句仍在最后
    _reader_numbers_step(client, project, out)          # W-62 ③: next_step 的最后一句(有的话), 别的键一个不碰
    if comment_rules or hard_rules:
        out["rules_note"] = RULE_SELF_SERVICE
    if cfg_note:
        out["comment_set_note"] = cfg_note
    if cell_unread:
        out["existing_comments_unread_note"] = f"这次没读到这条帖子「{column}」那一格里已有的评论, 只能对着上面这些避开重复。"
    if cell_empty:
        # 11-24 写手反馈: 那一格在库里是空的时回包什么都不说, 模型就猜成「写作台没有读这一格的接口」, 叫用户去截图。
        # 其实是库里的飞书数据每天同步一次, 当天才填的还没进来。说清楚, 也说清楚用户手边有就直接贴。
        out["existing_comments_cell_note"] = CELL_EMPTY_NOTE.format(column=column)
    if note is not None:
        out["note_id"] = note.get("note_id")
        out["tier"] = note.get("tier")
        if note.get(TV_BY_TEXT_FLAG):
            out["tv_by_text_note"] = TV_BY_TEXT_NOTE
        if note.get(TV_VANISHED_FLAG):
            out["tv_note_vanished"] = True
            out["tv_note_vanished_note"] = TV_VANISHED_BY_TEXT_NOTE if note.get(TV_BY_TEXT_FLAG) else TV_VANISHED_NOTE
        total = note.get("comments_count")
        if len(rows) >= store.TV_COMMENTS_MAX:
            # 只取了前 TV_COMMENTS_MAX 条(codex review on aw#107): 说出来, 别让模型以为这就是全部
            out["existing_comments_note"] = (
                f"这条帖子有 {total if isinstance(total, int) else '更多'} 条评论, 这里只列了按顺序的前 "
                f"{tv_existing} 条; 避开重复时以这些为准, 后面的没看到。")
        elif isinstance(total, int) and total > tv_existing:
            # 平台上的评论数里有读者评论和回复; 读者评论按规矩不列(W-59)。11-24 写手反馈: 原来那句「只列了按顺序的前
            # 0 条」读着像截断了、或者工具出错, 模型就叫用户把评论贴过来。说成数的是什么、列的是什么。
            out["existing_comments_note"] = (
                f"这条帖子在平台上有 {total} 条评论(读者的评论和回复都算在里面); 读者评论按规矩不列, existing_comments "
                + (f"里只列了库里我们自己铺的 {tv_existing} 条" if tv_existing else "里没有库里我们自己铺的评论")
                + "; 避开重复时以列出来的为准, 不用叫用户去截读者评论。")
    return out


# ── comments_for 末尾那一句读者数(W-62 ③, D-188, deskcore/readernums.py, docs/deskcore.md §3.44) ──────────────────────
# 这个项目帖子下读者自己写的评论一半不超过几个字、几成带表情或贴纸、几成带问号(库里我们铺的够多时也说我们铺的那一半)。
# 只接在 next_step 最后, 不进 style / comment_rules / hard_rules / slots / comment_set / existing_comments; 只是参考。
#   · 组在这次调用这一刻定(learned_group): 单号(give)和开关关着(off)给, 双号(withhold)不给 —— 数照样记进留痕;
#   · 缓存还没建好(cold)、读者评论不到 readernums.MIN_READER_N 条(thin)、读者数开关关着(off): 都没有那一句;
#   · 留痕(calllog 的 w62): g 组名、rs 那一句的结局(given / withheld / cold / thin / off)、v、知道的几个数(r_ 读者、
#     o_ 我们铺的)。只有整数和 ASCII 词; 评论的字不进留痕、不进日志。
def _reader_numbers_step(client, project: dict, out: dict) -> None:
    """comments_for(帖子对上了的那一路)最后一步: 按组和读者数的状态决定 next_step 末尾接不接那一句, 并记一笔留痕。**不抛**。"""
    try:
        now = _utcnow()
        group = _learned_group_now(now=now)[0]
        state, nums = readernums.numbers(client, project)
        rs = state
        if state == "ok":
            if group == "withhold":
                rs = "withheld"
            else:
                out["next_step"] = out["next_step"] + readernums.format_note(nums)
                rs = "given"
        calllog.note(w62={"g": group, "rs": rs, "v": readernums.SHAPE_REV, **readernums.log_fields(nums)},
                     w62_at=_w62_at(now))               # 组是在这里(调用最后一步)定的: 周报按这一刻归天, 不按调用开始那一刻
    except Exception as exc:                            # noqa: BLE001 — 只是少一句参考, 不能碰写评论
        logger.debug("reader numbers step skipped (%s)", type(exc).__name__)


# comments_for: 项目配了维护评论那一列、这条帖子那一格在库里是空的时给模型的一句(2026-11-24)。
CELL_EMPTY_NOTE = ("这条帖子「{column}」那一格在库里是空的。库里的飞书数据每天同步一次, 当天才填进去的要等下一次同步才看得到; "
                   "用户手边有这一格的内容, 可以直接贴进对话, 照着避开重复。不要说成写作台读不了这一格。")


def _slot_of(value, by_id: dict) -> dict | None:
    """slot 写 id(默认评论位) 或整个对象(自定义)。自定义的必须带非空的 id: 下面按 id 接贴主答疑、查重复,
    缺了会 KeyError 成 500(codex review on aw#107)。"""
    if isinstance(value, dict):
        return dict(value) if isinstance(value.get("id"), str) and value["id"].strip() else None
    if isinstance(value, str) and value in by_id:
        return dict(by_id[value])
    return None


# 整组里有评论不带 slot 时(一组不止四条就一定有), Jev 的整组参考是一句固定的话后面跟题目的 id(judge/comment_api.py):
# 「评论区参考题（未验收）不理想：praise_share、has_friction」。id 模型看不懂、也没法照着做(2026-11-11, 审计 C7): 转给写手
# 之前换成一句人话, 开头标明只是参考。四道题都没验收过(Jev 那边只提示、不判不过), 所以只说看到了什么, 不说该怎么改 ——
# 说成改法的话模型会照着重写, 多出几轮。不认识的 id(Jev 以后加了新题)原样留着。
THREAD_HINT_PREFIX = "评论区参考题（未验收）不理想："
THREAD_HINT_NAMES = {"praise_share": "夸品牌的评论占了多数", "same_template": "夸品牌的几条是同一个句式",
                     "has_friction": "没有质疑、追问价格或效果这类审慎的声音", "thread_arranged": "整体读着像安排出来的"}
THREAD_HINT_HEAD = "整组参考(只是参考, 不用为它重写): "


def _plain_thread_hint(why: str) -> str:
    if not why.startswith(THREAD_HINT_PREFIX):
        return why
    ids = [x.strip() for x in why[len(THREAD_HINT_PREFIX):].split("、") if x.strip()]
    # 几样之间用分号连(2026-11-12 复审 C7): has_friction 那一句自己带着顿号, 用顿号连会读成另外几样
    return THREAD_HINT_HEAD + "；".join(THREAD_HINT_NAMES.get(x, x) for x in ids) if ids else why


# 同一个分支里判定服务的整组修改单也是一句固定的话(整组里有不带 slot 的评论、又有整组没过的那一样时)。整组没过的眼下
# 只有一样: 传了 max_named、点名的条数超了。那句话叫模型给每条评论补 slot —— 可一组不止四条时其余的不带 slot 正是这边教的
# (补上又被拒), 超了几条它一个字没说(2026-11-12 复审 C4)。换成一句说数的话, 数和哪几条都在判定服务的回包里。
THREAD_NO_SLOT_PLAN = "请提供每条评论的 slot 目标画像，再定位需要调整的评论位"


def _named_over_line(res: dict, per_comment: list, labels: list[str]) -> str | None:
    """点名条数超了 max_named 时的那一句(判定服务回包的 hard_fails 里有 named_count 才有), 没有回 None。"""
    fail = next((f for f in res.get("hard_fails") or []
                 if isinstance(f, (list, tuple)) and len(f) >= 3 and f[0] == "named_count"), None)
    if fail is None:
        return None
    named = [labels[i] for i, v in enumerate(per_comment)
             if isinstance(v, dict) and isinstance(v.get("profile"), dict) and v["profile"].get("names_brand") == "是"]
    return (f"判定服务判出 {fail[1]} 条点名了品牌" + (f"({'、'.join(named)})" if named else "")
            + f", 这次传的 max_named 是最多 {str(fail[2]).lstrip('≤')} 条: 去掉多出来那几条里的品牌叫法, 整组再判一次"
              "(不用给评论加 slot)")


def _thread_lines(entries) -> list[str]:
    """整组的修改单条目是 ``{"slot", "why"}``(judge/comments.py::thread_repair_plan): 折成「位 q1: …」一句。
    不带 slot 的整组参考里题目的 id 换成人话(``_plain_thread_hint``)。"""
    out = []
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        why = e.get("why") or e.get("instruction")
        if isinstance(why, str) and why.strip():
            why = _no_post_ref(why) if e.get("slot") else _plain_thread_hint(_no_post_ref(why))
            out.append(f"位 {e['slot']}: {why}" if e.get("slot") else why)
    return _note_post_ref(out)


_COMMENT_FIX_CHARS = 400            # judge 的单条修改单带整段题干, 一条能上千字; 一组 4 条 × 3 条修改单会把协议挤出注意力


def _no_post_ref(text: str) -> str:
    """Jev 的题干(冻结的题库原文)里写着「可见帖子里具体说到的事」, 修改单原样引它, 等于叫模型往评论里写「帖子里」
    (2026-11-10 owner: 评论不写帖子里)。转给写手之前换掉这三个字, 意思不变。"""
    return text.replace("帖子里", "帖子")


# 2026-11-11 owner: 评论里一提帖子就不行。Jev 的话是在说评论(「接住帖子说到的事」「不要从帖子借品牌」), 本身可以提帖子, 可模型
# 照着改时容易写成「帖子说的 X」: 这几句里第一句提到帖子的, 后面补一句。细节那道题没过时叫加细节, 模型会把评论越写越长
# (「可以支持字数不够」): 补一句点到就够。都只在转给写手的这一份上加, Jev 的题库不动。
POST_REF_NOTE = "(评论里不提帖子, 直接说那件事)"
DETAIL_NOTE = "(点到一个情境或做法就够, 不为这个加长)"


def _note_post_ref(lines: list[str]) -> list[str]:
    for k, line in enumerate(lines):
        if "帖子" in line:
            return [*lines[:k], line + POST_REF_NOTE, *lines[k + 1:]]
    return lines


def _instructions(entries, limit: int) -> list[str]:
    out = [_no_post_ref(e["instruction"][:_COMMENT_FIX_CHARS]) + (DETAIL_NOTE if e.get("qid") == "detail_level" else "")
           for e in (entries or []) if isinstance(e, dict) and isinstance(e.get("instruction"), str)][:limit]
    return _note_post_ref(out)


def _comment_payload(cands: list[dict]) -> list[dict]:
    """送给 /judge_thread 的 comments: 贴主答疑那条没给 reply_to_text 时, 接上它 reply_to 的那一位的文字。"""
    text_by_slot = {c["slot"]["id"]: c["text"] for c in cands if c["slot"]}
    out = []
    for c in cands:
        slot = c["slot"]
        reply_to_text = c["reply_to_text"] or (text_by_slot.get(slot.get("reply_to"), "") if slot else "")
        item = {"text": c["text"], "role": (slot or {}).get("role", "读者位"), "reply_to_text": reply_to_text}
        if slot:
            item["slot"] = slot
        out.append(item)
    return out


def _earlier_texts(earlier_comments) -> list[str]:
    """``earlier_comments``: 同一批前几次判过的评论(文字, 或带 text 的对象), 只拿来查重复, 不送 Jev。最多 60 条。"""
    if earlier_comments is None:
        return []
    if not isinstance(earlier_comments, list):
        raise CommentInputError("earlier_comments 要是一组评论文字(同一批前几次判过的)")
    if len(earlier_comments) > MAX_EARLIER_COMMENTS:
        raise CommentInputError(f"earlier_comments 最多 {MAX_EARLIER_COMMENTS} 条, 这次给了 {len(earlier_comments)} 条")
    out = []
    for k, e in enumerate(earlier_comments):
        t = e.get("text") if isinstance(e, dict) else e
        if not isinstance(t, str):
            raise CommentInputError(f"earlier_comments 第 {k + 1} 条要是一段文字")
        if t.strip():
            out.append(t.strip()[:_EARLIER_CHARS])
    return out


def _existing_texts(client, note: dict, cfg: dict | None) -> list[str]:
    """帖子下已有的评论(TV 的评论 + 配了列名时那一格里的维护评论), 给重复检查当参照。查库异常上抛。"""
    rows = store.tv_note_comments(client, str(note["note_id"]))
    out = [(r.get("content") or "").strip()[:_EXISTING_COMMENT_CHARS] for r in rows if (r.get("content") or "").strip()]
    column = (cfg or {}).get("column")
    if column:
        out += _cell_lines(store.tv_note_extra_text(client, str(note["note_id"]), column))
    return out


def _score_context(client, *, user_id, link, project_id, post_title, post_body,
                   team_id: str | None = None) -> dict:
    """score_comments 判之前要的: 帖子和项目(``_resolve_post``; 只贴正文时也按正文在 TV 里找一次, 对上的笔记只用来取
    已有评论)、项目的 comment_set、帖子下已有的评论。整个在同一个截止里跑。已有评论读不到不抛: 按链接找到的 ``existing_unread``
    记一笔、只查组内重复; 按正文对上的当没对上。"""
    project, title, body, note, missing = _resolve_post(
        client, user_id=user_id, link=link, project_id=project_id, post_title=post_title, post_body=post_body,
        by_text=True, team_id=team_id)
    ctx = {"project": project, "title": title, "body": body, "note": note, "missing": missing,
           "cfg": None, "cfg_note": None, "existing": [], "existing_unread": False}
    if missing is not None:
        return ctx
    ctx["cfg"], ctx["cfg_note"] = _comment_set(project)
    if note is not None:
        try:
            ctx["existing"] = _existing_texts(client, note, ctx["cfg"])
        except Exception:                               # noqa: BLE001 — 只是少一份参照
            logger.exception("score_comments: 读帖子下已有的评论失败, 只查组内重复 (note=%s)", note.get("note_id"))
            # 按正文对上的是尽力而为(同 comments_for): 读不到就当没对上, 不提示; 按链接找到的才说一句
            ctx["existing_unread"] = not note.get(TV_BY_TEXT_FLAG)
    return ctx


def score_comments(client, *, user_id: str | None, comments: list, link: str = "", project_id: str = "",
                   post_title: str = "", post_body: str = "", kind: str = "product",
                   max_named: int | None = None, earlier_comments: list | None = None,
                   team_id: str | None = None) -> dict:
    """一组候选评论整体判一次(judge /judge_thread), 回每条过没过和修改建议。只判, 不写任何库。

    ``comments`` 每条 ``{"slot": "q1" | {评论位}, "text": "...", "reply_to_text"?}``: slot 写 comments_for 给的 id 就行;
    贴主答疑那条不带 reply_to_text 时, 自动用它 reply_to 的那一位的文字。帖子同 comments_for: 给 link 从 TV 取,
    或给 post_body + project_id。``earlier_comments``: 同一批前几次判过的(一批超过 20 条要分几次判), 只拿来查重复。

    2026-11-10: 判之前代码数整组(``_set_checks``: 项目定的提品牌上限、重复的说法和开头、品牌收尾、短评条数), 判完数中性
    (``_neutral_check``); 「太少」的那几样整组没过。配了列名的项目回 ``delivery_column``(那一格要贴的样子)。
    2026-12-21: 所有项目都回 ``delivery_copy``(读者评论、贴主回复各一段, 一行一条、不编号), 叫模型各放进一个代码块交;
    还没拿到项目就没判成的三种(线程占满、查帖子超时、查库出错)也带, 帖子没对上的那一种不带(要先问用户补帖子)。
    要人核实的那几条带全文和疑点, 并列进 ``review_list``。
    """
    if not isinstance(comments, list) or not comments:
        raise CommentInputError("comments 不能为空: 每条 {slot, text}")
    if kind not in COMMENT_KINDS:
        raise CommentInputError(f"kind 只能是 {' / '.join(COMMENT_KINDS)}")
    if len(comments) > MAX_SCORED_COMMENTS:
        raise CommentInputError(f"一次最多判 {MAX_SCORED_COMMENTS} 条评论, 这次给了 {len(comments)} 条")
    earlier = _earlier_texts(earlier_comments)
    by_id = {s["id"]: s for s in DEFAULT_COMMENT_SLOTS}
    cands = []
    for i, c in enumerate(comments):
        if not isinstance(c, dict) or not isinstance(c.get("text"), str) or not c["text"].strip():
            raise CommentInputError(f"第 {i + 1} 条评论没有 text(要是一段文字)")
        if c.get("reply_to_text") is not None and not isinstance(c["reply_to_text"], str):
            raise CommentInputError(f"第 {i + 1} 条评论的 reply_to_text 要是一段文字")
        slot = _slot_of(c.get("slot"), by_id)
        if c.get("slot") not in (None, "") and slot is None:
            raise CommentInputError(f"第 {i + 1} 条评论的 slot {c.get('slot')!r} 不是 comments_for 给的评论位 id"
                                    f"({' / '.join(by_id)}); 不属于这几种的评论不带 slot 就行: 整组里 slot 不是这几个 id 的"
                                    "都去掉 slot、再送一次(自定义评论位要传整个对象, 而且要带 id)")
        cands.append({"text": c["text"].strip(), "slot": slot, "reply_to_text": (c.get("reply_to_text") or "").strip()})
    ids = [c["slot"]["id"] for c in cands if c["slot"] and c["slot"].get("id")]
    if len(ids) != len(set(ids)):
        # 2026-11-11(审计 F5 / C7): 原来说「分几次判, 或者给它们不同的 id」—— 分几次判整组的条数就数不准, 换一个 id 又被
        # 上面那一道拒掉。能用的只有一条路: 多出来的不带 slot
        dup = sorted({x for x in ids if ids.count(x) > 1}, key=ids.index)
        raise CommentInputError(f"同一个 slot id 一次只能用在一条评论上({' / '.join(dup)} 重复了): 每个 id 留一条, "
                                "其余几条去掉 slot, 整组再送一次(不用分几次判, 也不用另编 id)")
    style = [comment_style_issues(c["text"]) for c in cands]
    _note_comment_counts(cands, earlier)
    # 查帖子(链接 → TV → 项目 → 归属)也算进同一个截止: PostgREST 默认等 120 秒, 库一卡就远超 MCP 客户端 ~22 秒的
    # 容忍(codex review on aw#107; 同 _judge_tool_call / codex #95 的做法)。参数检查在这之前, 不碰库。
    # 2026-11-10: 帖子下已有的评论(TV 的评论 + 项目配的那一格)也在这里一起读, 一样算进截止。
    started, budget = time.monotonic(), judge_client.tool_timeout_sec()
    fut = _bounded_submit(_COMMENT_POOL, _COMMENT_SLOTS, lambda: _score_context(
        client, user_id=user_id, link=link, project_id=project_id, post_title=post_title, post_body=post_body,
        team_id=team_id))
    if fut is None:
        calllog.note(check_scope=COMMENT_SCOPE_LOCAL_STYLE_ONLY)
        return {"judge_status": judge_client.JUDGE_TIMEOUT,
                "check_scope": COMMENT_SCOPE_LOCAL_STYLE_ONLY,
                "remote_judged": False,
                "local_check": _local_check_summary(cands, style, project_mix_checked=False),
                "note": COMMENT_SCORE_NOTE,
                "detail": "评论判定线程占满, 当前仅检查单条评论基础写法底线, 这次没判远端评论, 不能算判定通过。",
                **_style_block(cands, style), **_delivery_copy(cands)}
    try:
        ctx = fut.result(timeout=budget)
    except cf.TimeoutError:
        fut.cancel()
        calllog.note(check_scope=COMMENT_SCOPE_LOCAL_STYLE_ONLY)
        return {"judge_status": judge_client.JUDGE_TIMEOUT,
                "check_scope": COMMENT_SCOPE_LOCAL_STYLE_ONLY,
                "remote_judged": False,
                "local_check": _local_check_summary(cands, style, project_mix_checked=False),
                "note": COMMENT_SCORE_NOTE,
                "detail": f"查帖子(链接 / 项目 / 归属)在 {budget:g}s 内没查完, 这次没判",
                **_style_block(cands, style), **_delivery_copy(cands)}
    except (PermissionError, ProjectNotFound, CommentInputError):
        raise
    except Exception as exc:                            # noqa: BLE001 — 查库故障降级为明确 error 状态 + 本地单条检查
        logger.warning("score_comments: 查帖子或项目上下文出错 (%s)", type(exc).__name__)
        calllog.note(check_scope=COMMENT_SCOPE_LOCAL_STYLE_ONLY)
        return {"judge_status": judge_client.JUDGE_ERROR,
                "check_scope": COMMENT_SCOPE_LOCAL_STYLE_ONLY,
                "remote_judged": False,
                "local_check": _local_check_summary(cands, style, project_mix_checked=False),
                "note": COMMENT_SCORE_NOTE,
                "detail": "查询帖子或项目信息时出错, 当前仅检查单条评论基础写法底线, 这次没判远端评论, 不能算判定通过。",
                **_style_block(cands, style), **_delivery_copy(cands)}
    if ctx["missing"] is not None:
        calllog.note(check_scope=COMMENT_SCOPE_LOCAL_STYLE_ONLY)
        return {**ctx["missing"],
                "judge_status": JUDGE_UNRESOLVED_POST,
                "check_scope": COMMENT_SCOPE_LOCAL_STYLE_ONLY,
                "remote_judged": False,
                "local_check": _local_check_summary(cands, style, project_mix_checked=False),
                "detail": "未定位到目标帖子或项目, 当前仅检查单条评论基础写法底线, 未执行项目配比与远端评论判定, 不能算判定通过。",
                **_style_block(cands, style)}
    project, title, body, _note, cfg = ctx["project"], ctx["title"], ctx["body"], ctx["note"], ctx["cfg"]
    calllog.note(source=_post_source(_note), post8=_post8(_note, body), existing=len(ctx["existing"]))
    # 整组那几样(2026-11-09 品牌收尾, 11-10 配比和重复): 拿到项目才知道品牌叫法和配比。只读文字, 不调模型; 判定服务没判成时照样回
    checks = _set_checks(cands, style, project, cfg, earlier, ctx["existing"])
    _note_comment_checks(checks)
    send_max = max_named
    extra: dict = {}
    if ctx["cfg_note"]:
        extra["comment_set_note"] = ctx["cfg_note"]
    if cfg and cfg.get("brand_max") is not None and max_named is not None:
        # 配了提品牌上限时由代码数: Jev 的 names_brand 是模型判的(雇主、平台名也算), 修改单从前往后删, 和代码按顺序留前面的反着
        send_max = None
        extra["max_named_note"] = MAX_NAMED_SKIPPED_NOTE
    extra.update(_delivery_copy(cands))                # 所有项目: 默认交付的样子(2026-12-21)
    extra.update(_delivery_column(cfg, cands))
    hints_extra = [EXISTING_UNREAD_HINT] if ctx["existing_unread"] else []
    payload_comments = _comment_payload(cands)
    judge_mode = _comment_judge_mode(project)
    expected_remote = judge_mode == "remote"
    if judge_mode == "local_only":
        res = {"judge_status": judge_client.JUDGE_NOT_CONFIGURED,
               "not_configured_reason": NC_REASON_PROJECT_LOCAL_ONLY,
               "detail": _not_configured_comment_detail(NC_REASON_PROJECT_LOCAL_ONLY, expected_remote=False)}
    else:
        res = _comment_tool_call(client, project["id"], "/judge_thread",
                                 {"post_title": title, "post_body": body[:_POST_BODY_CHARS], "comments": payload_comments,
                                  "kind": kind, "points": None, "max_named": send_max}, started=started)
    status = _normalize_comment_judge_status(
        res.get("judge_status") if isinstance(res, dict) else None, default=judge_client.JUDGE_ERROR
    )
    head = {"judge_status": status, "project_id": project["id"],
            "note": COMMENT_SCORE_NOTE}
    if _note is not None and _note.get(TV_VANISHED_FLAG) and not _note.get(TV_BY_TEXT_FLAG):
        # 按正文对上的笔记只拿来查重复, 回包不变(已删那句是说链接的)
        head["tv_note_vanished"] = True
        head["tv_note_vanished_note"] = TV_VANISHED_NOTE
    if status != judge_client.JUDGE_OK:
        style_out = _style_block(cands, style, checks)
        local_summary = _local_check_summary(cands, style, checks, project_mix_checked=True)
        detail = res.get("detail") if isinstance(res, dict) else None
        nc_fields: dict = {}
        if status == judge_client.JUDGE_NOT_CONFIGURED:
            reason = (res.get("not_configured_reason") if isinstance(res, dict) else None) or (
                NC_REASON_SERVICE if not judge_client.configured() else NC_REASON_PROJECT_UNMAPPED
            )
            detail = _not_configured_comment_detail(reason, expected_remote=expected_remote)
            nc_fields["not_configured_reason"] = reason
            if expected_remote:
                nc_fields["expected_remote"] = True
            calllog.note(nc_reason=reason, **({"expected_remote": True} if expected_remote else {}))
        elif not isinstance(detail, str) or not detail.strip():
            detail = "远端评论判定未完成, 当前仅返回本地代码写法与配比检查结果, 不能算判定通过。"
        calllog.note(check_scope=COMMENT_SCOPE_LOCAL_ONLY)
        out = {**head, "check_scope": COMMENT_SCOPE_LOCAL_ONLY, "remote_judged": False,
               **nc_fields, "local_check": local_summary, "detail": detail, **style_out, **extra}
        if hints_extra:
            out["thread_hints"] = (out.get("thread_hints") or []) + hints_extra
        return out
    per_comment = res.get("comments") or []
    if len(per_comment) != len(cands):
        # 少回了几条: zip 会悄悄丢掉没回的那几条, 摘要就成了"这几条评论不存在"(codex review on aw#107)
        style_out = _style_block(cands, style, checks)
        local_summary = _local_check_summary(cands, style, checks, project_mix_checked=True)
        calllog.note(check_scope=COMMENT_SCOPE_LOCAL_ONLY)
        out = {**head, "judge_status": judge_client.JUDGE_ERROR,
               "check_scope": COMMENT_SCOPE_LOCAL_ONLY, "remote_judged": False, "local_check": local_summary,
               "detail": f"判定服务回了 {len(per_comment)} 条单条结果, 送去的是 {len(cands)} 条 —— 版本对不上?"
                         "这次不算判过", **style_out, **extra}
        if hints_extra:
            out["thread_hints"] = (out.get("thread_hints") or []) + hints_extra
        return out
    _neutral_check(checks, per_comment)
    _note_comment_checks(checks)                        # 中性判完才数得出来, 补记一次
    set_line, set_fail = _set_line(checks)
    rows, review = [], []
    for i, (c, v) in enumerate(zip(cands, per_comment)):
        v = v if isinstance(v, dict) else {}
        row = {"index": i, "slot": (c["slot"] or {}).get("id"),
               "passed": bool(v.get("passed")) and not style[i],
               "needs_review": bool(v.get("needs_review"))}
        if row["needs_review"]:
            # 要人核实的那几条带全文(2026-11-10): 只回下标时写手那边的模型会把评论缩写成半句给用户看
            why = _review_why(v)
            row["text"] = c["text"]
            row["review_why"] = why
            review.append({"label": checks["labels"][i], "text": c["text"], "why": why})
        if style[i]:
            row["style_fix"] = style[i]
        fix = _instructions(v.get("plan"), SCORE_MAX_FIXES)
        hints = _instructions(v.get("hints"), 2)
        if fix:
            row["fix"] = fix
        if hints:
            row["hints"] = hints
        rows.append(row)
    passed = sum(1 for r in rows if r["passed"])
    # 代码数出来的整组那一句放最前面: thread_fix 只留 SCORE_MAX_FIXES 条, 判定服务的几条不能把它挤掉
    plan_lines = _thread_lines(res.get("plan"))
    over = _named_over_line(res, per_comment, checks["labels"])
    if over:
        plan_lines = [over if line == THREAD_NO_SLOT_PLAN else line for line in plan_lines]
    thread_fix = ([set_line] if set_line else []) + plan_lines
    ends = checks["ends"]
    thread_hints = ([ends["thread_hint"]] if ends["thread_hint"] else []) + hints_extra
    jev_hints = _thread_lines(res.get("hints"))
    if res.get("thread_judged") is False:
        # 整组那几道参考题这次一道没判成(2026-12-22 起 Jev 单条结果照回、这个字段是 false): 它的 hints 就是说这件事的那一句,
        # 不占两条的名额 —— 被截掉的话, 写手看到的和「整组没问题」一个样。没有这个字段(老的 Jev)当判成了
        thread_hints = thread_hints[:2] + jev_hints
        calllog.note(thread_judged=False)
    else:
        thread_hints = (thread_hints + jev_hints)[:2]
    out = {**head, "check_scope": COMMENT_SCOPE_FULL, "remote_judged": True,
           "passed": bool(res.get("passed")) and not any(style) and not set_fail,
           "needs_review": bool(res.get("needs_review")),
           "summary": {"comments": len(rows), "passed": passed,
                       "needs_review": sum(1 for r in rows if r["needs_review"])},
           "comments": rows, **extra}
    if review:
        out["review_list"] = review
        out["review_next_step"] = REVIEW_NEXT_STEP
    if thread_fix:
        out["thread_fix"] = thread_fix[:SCORE_MAX_FIXES]
    if thread_hints:
        out["thread_hints"] = thread_hints
    if any(style):
        out["style_next_step"] = COMMENT_STYLE_NEXT_STEP
    step = _set_next_step(checks)
    if step:
        out["set_next_step"] = step
    return out


# 交付稿永远整段原样交(2026-10-30 发布收尾)。原来改稿重存时 delivery 只拼改过的那几篇, 这里叫模型「用它们按顺序替换原来
# 那几篇、表头不要再贴一遍」—— 和同一句里的「原样交给用户」打架, 模型自己拼表格时行错位、表头贴两遍, 写手拿到的是两张半截
# 的表。现在改稿重存时服务端把原来那一整批拼回来(_whole_batch_delivery), 只有拼不回来时才只给这次的几篇(scope=this_call,
# 另外补一句 DELIVERY_PARTIAL_NEXT_STEP)。
DELIVERY_NEXT_STEP = ("这个项目有交付模板: delivery.text 是按模板拼好的交付稿; 改过重存的那一次, 它是原来那一整批(没改的几篇照"
                      "它们现在的样子, 改过的换在原位, 顺序不变)。delivery.problems 里有的先改(改过的那几篇带 replaces_version_id "
                      "先过 check_drafts、再调 score_drafts, 新返回的 delivery.text 就是改好之后的整批), 然后把 delivery.text 原样"
                      "整段交给用户: 不要自己拼接、替换其中几行或几段, 不要重排版式, 不要再加标记。")
DELIVERY_PARTIAL_NEXT_STEP = ("这一次 delivery.text 只有这次存进去的几篇(delivery.scope 是 this_call: 原来那一批的其余几篇这次"
                              "没能一起拼出来): 照样原样交给用户, 跟用户说这是改过的那几篇, 其余几篇和上一次交给用户的一样。")
RULE_CHECKS_NEXT_STEP = ("rule_checks 是代码按项目规则逐篇查出来的: 标「必须改」的改完再交(那几篇带 replaces_version_id "
                         "先过 check_drafts、再调 score_drafts), 「建议改」的告诉用户。只是参考, 存档已经成功了。")
RULE_CHECKS_MORE_NEXT_STEP = ("rule_checks 只列了一部分(必须改的全列了, 没列的都是建议改), 还有 rule_checks_more 条没列: "
                              "如实告诉用户还有这么多条没列出来。")
RULE_CHECKS_ERROR_NEXT_STEP = ("rule_checks_status=error: 这次代码查规则没跑成(存档不受影响), 不能跟用户说规则都用代码查过了。")
UNCHECKED_LABEL = {"hard": "硬约束·没查完", "soft": "建议·没查完"}
RULE_CHECKS_UNCHECKED_NEXT_STEP = ("rule_checks_unchecked 里的规则这次代码没查完(正则没在时限内跑完、限时的引擎跑不了它, "
                                   "或者存的 check 用不了; 存档不受影响): 从 from_index 那篇起算没查 —— 不是查出了违规, 也不能跟用户说这几条守住了; "
                                   "它之前查出来、列在 rule_checks 里的命中照常算。severity 是 hard 的(「硬约束·没查完」)照规则原文"
                                   "(rule)把 from_index 起的那几篇自己逐篇核一遍。")
# 一批笔记的写法检查(2026-11-10, deskcore/poststyle.py, docs/deskcore.md §3.21): 同一批里的重复说法、正文里混进来的版式残留
# 进 draft_checks(要改), 开头一样的进 batch_hints(只提示)。和合规检查、参考分分开算, 不拦存档。这次改过重存还查出来的
# (重复说法或版式残留)只照实说一句(改一轮就够, W-42): 不然几篇照同一个新说法改, 下一次又撞上; 本来就要那样写的字面
# \n / <br>(讲代码的笔记)、写手那边每次都转义坏了的换行, 也会一直被叫改, 来回改不完
DRAFT_CHECKS_NEXT_STEP = ("draft_checks 里 index 是 {idx} 的 {n} 篇有代码查出来的写法问题(同一批几篇用了同一个说法, 或者正文里混进了"
                          "评论、标记、字面的 <br> / \\n): 和合规检查、参考分分开算, 不用等用户说, 先改再交 —— 和 delivery.problems、"
                          "「必须改」放在同一轮改, 改过的那几篇带 replaces_version_id 先过 check_drafts、再调 score_drafts, "
                          "交给用户的是改好的那一版。")
DRAFT_CHECKS_ONCE_NEXT_STEP = ("draft_checks 里 index 是 {idx} 的 {n} 篇是这次改过重存的, 还查出了写法问题(和别的篇用了同一个"
                               "说法, 或者正文里混进了评论、标记、字面的 <br> / \\n): 改一轮就够, 这几篇不再接着改, 跟用户照实说一句"
                               "哪篇还有哪一条。")
BATCH_HINTS_NEXT_STEP = ("batch_hints 是这一批整体的写法提示(比如一半以上的篇开头一样): 照那一句跟用户提一下, 只是参考, "
                         "不算要改的地方, 用户觉得没问题就不用改。")


# ── 改稿重存时把原来那一整批拼回来(2026-10-30 发布收尾) ─────────────────────────────────────
# 话题、评论、方向不进 versions(那里只有标题、正文), 原来服务端拼不回上一次的稿子: 改稿重存的那一次只拼改过的几篇, 叫模型
# 自己按顺序替换原来那几行 —— 和同一句里的「原样交给用户」打架。现在 score_drafts 存档时把这三样连同这一批的顺序记进 batch 的
# params(jsonb, 键 DELIVERY_PARTS_KEY, 不加迁移): ``{"order": [每篇第一版的 version_id, 按写手传的顺序], "parts": {version_id:
# {tags / comments / direction 里写手传了的那几样}}}``; 改稿挂上旧 item 时, 新的那一版的三样并进旧 batch 记的那一份。
# 2026-11-12 起**每个项目都记**(原来只在配了交付模板时记): 排好版的页面(viewpage)要靠这一份知道一批里的先后和每篇的评论。
# 没模板的项目回包照旧没有 delivery(拼交付稿那一步只看模板, 不看这一份), 多的只是 batch 的 params 里这一个键。
# 这之前存的 batch、补录的、底稿转正的都没有这一份: 改它们的稿子时照旧只拼改过的几篇, 回包里 delivery.scope = this_call、
# scope_fallback 说为什么; 页面上它们按每篇建的先后排(items.created_at: 一批里的 item 是照写手传的顺序一篇一篇建的)。
DELIVERY_PARTS_KEY = "delivery_parts"
# 封面文案(cover_text, 2026-12-02, docs/deskcore.md §3.48)同这三样: 不进 versions、不发给 judge, 跟着这一份记、拼、导
DELIVERY_FIELDS = ("tags", "comments", "direction", delivery.COVER_FIELD)
DELIVERY_SCOPE_WHOLE = "whole_batch"
DELIVERY_SCOPE_THIS_CALL = "this_call"


def _delivery_fields(d: dict) -> dict:
    """一篇稿子交付时要、又不进 versions 的那几样。写手传了哪样记哪样(传了 ``tags: []`` 和没传拼出来不一样, 见
    delivery.assemble)。过一遍 JSON: 记不下的值按字符串记 —— 宁可那一格拼得不对, 也不能让建 batch 那一次写失败。"""
    picked = {k: d[k] for k in DELIVERY_FIELDS if isinstance(d, dict) and k in d}
    return json.loads(json.dumps(picked, ensure_ascii=False, default=str))


def _record_revised_parts(client, project_id: str, revised: dict[int, str], drafts: list[dict],
                          minted_ids: dict[int, str], *, inherit_from: dict[int, str] | None = None,
                          kept_covers: dict[int, str] | None = None) -> dict[str, str]:
    """改稿挂上旧 item 的那几篇: 新的那一版的话题 / 评论 / 方向并进旧 batch 记的那一份(调用方持项目写锁, 同一 batch 不会
    并发改)。旧 batch 没记过的不补: 没有当初的顺序, 补了也拼不回整批。**不抛**: 记不上只是下次改同一批时退回只拼改过的几篇。

    ``inherit_from``(2026-11-12, 只在项目没有交付模板时给): ``{第几篇: 它替换的旧 version_id}``。没有模板的项目没有
    delivery.problems 提醒模型把三样再传一遍, 改稿常常只传标题正文; 照「传了哪样记哪样」记下来的是一份空的, 页面上这一篇的
    话题、评论、小标签就全没了, 「复制笔记」也少了话题那一行。所以这次没传的那几样沿用被替换的那一版记的; 传了的(包括传
    ``tags: []`` 清空)照这次的。有模板的项目不给: 那边页面要和 delivery.text 一字不差, 少传了由 delivery.problems 报。

    ``kept_covers``(2026-12-02, §3.48): 给了就把这次没传 ``cover_text``、沿用上一版记的封面文案填进去(``{第几篇: 文案}``,
    写进了存档的才填)。存档里有了它, 页面、导出、check_rules 都读得到; 调用方拿它让这次回包里的查规则、next_step、指标也看见。

    回 ``{旧 item: 它所在的 batch}``(查到多少回多少; 这一步本来就要查, 排好版的页面的链接跟着用, 不再多查一次)。"""
    of_item: dict[str, str] = {}
    try:
        of_item = store.batch_ids_of_items(client, sorted(set(revised.values())))
        by_batch: dict[str, list[int]] = {}
        for i, item_id in revised.items():
            if of_item.get(item_id):
                by_batch.setdefault(of_item[item_id], []).append(i)
        params = store.batch_params(client, list(by_batch))
        for bid, idxs in by_batch.items():
            rec = (params.get(bid) or {}).get(DELIVERY_PARTS_KEY)
            if not (isinstance(rec, dict) and isinstance(rec.get("parts"), dict)):
                continue
            parts = {}
            kept = {}
            for i in idxs:
                prev = rec["parts"].get((inherit_from or {}).get(i))
                mine = _delivery_fields(drafts[i])
                parts[minted_ids[i]] = {**(prev if isinstance(prev, dict) else {}), **mine}
                if delivery.COVER_FIELD not in mine and delivery.cover_of(parts[minted_ids[i]]):
                    kept[i] = parts[minted_ids[i]][delivery.COVER_FIELD]
            store.merge_batch_params(client, bid, {DELIVERY_PARTS_KEY: {**rec, "parts": {**rec["parts"], **parts}}})
            if kept_covers is not None:
                kept_covers.update(kept)
    except Exception:                                   # noqa: BLE001 — 增强项, 存档已经成了
        logger.warning("commit_drafts: 改稿的话题 / 评论 / 方向没记进原来那一批(project=%s), 下次改这一批时只拼改过的几篇",
                       project_id, exc_info=True)
    return of_item


def _has_delivery_template(project: dict) -> bool:
    """项目有没有能用的交付模板。坏了的算没有: 排好版的页面那边坏模板也是按没有模板排的(view_page_data)。"""
    try:
        return delivery.template_of(project) is not None
    except Exception:                                   # noqa: BLE001
        return False


def _whole_batch_delivery(client, project_id: str, tpl: dict, drafts: list[dict], indices: list[int],
                          revised: dict[int, str]) -> tuple[dict | None, str | None, dict]:
    """改稿重存时拼原来那一整批。改稿挂的每个旧 batch 一段(按 batch 建的先后; 一个表格模板就是一张表), 段里按当初的顺序:
    没改的几篇用它们现在的那一版(标题正文从 versions 取, 话题 / 评论 / 方向从 batch 记的那一份取), 这次改过的换在原位。
    这次另有新稿的, 拼成最后一段(它们是新的一批)。``problems`` 只报这次传的那几篇(``index`` 是写手这次传的位置): 没改的
    几篇上一次交付时已经报过, 这一次也改不了它们。

    回 ``(delivery, None, meta)``; 拼不回来回 ``(None, 原因, {})``, 原因是机器字段 ``scope_fallback`` 的值:
      · ``batch_unknown``: 旧 item 找不到所在的 batch, 或者那个 batch 不在本项目;
      · ``batch_not_recorded``: 旧 batch 没记交付用的那几样(这之前存的、补录的、底稿转正的), 或者某一篇现在那一版没记上;
      · ``batch_changed``: 旧 batch 里的稿子和记下的顺序对不上。
    查库出错上抛, 调用方退回只拼这次的几篇(``lookup_failed``)。"""
    items = sorted(set(revised.values()))
    of_item = store.batch_ids_of_items(client, items)
    if any(it not in of_item for it in items):
        return None, "batch_unknown", {}
    first_at: dict[str, int] = {}                       # batch → 这次传的稿子里最先挂到它上面的下标(同一时刻建的按它排)
    for i in sorted(revised):
        first_at.setdefault(of_item[revised[i]], i)
    info = store.batch_drafts(client, project_id, list(first_at))
    if set(info) != set(first_at):
        return None, "batch_unknown", {}
    at_item = {item_id: i for i, item_id in revised.items()}
    groups: list[tuple[list[dict], list[int | None]]] = []
    untouched = 0
    for bid in sorted(first_at, key=lambda b: (str(info[b].get("created_at") or ""), first_at[b])):
        rec = info[bid]["params"].get(DELIVERY_PARTS_KEY)
        if not (isinstance(rec, dict) and isinstance(rec.get("order"), list) and isinstance(rec.get("parts"), dict)):
            return None, "batch_not_recorded", {}
        by_version = {v: it for it in info[bid]["items"] for v in it["version_ids"]}
        placed, seen = [], set()
        for vid in rec["order"]:
            it = by_version.get(str(vid))
            if it is not None and it["item_id"] not in seen:     # 当初没建成的跳过
                seen.add(it["item_id"])
                placed.append(it)
        if len(seen) != len(info[bid]["items"]):
            return None, "batch_changed", {}
        g_drafts: list[dict] = []
        g_idx: list[int | None] = []
        for it in placed:
            i = at_item.get(it["item_id"])
            if i is not None:
                g_drafts.append(drafts[i])
                g_idx.append(i)
                continue
            cur = it.get("current")
            part = rec["parts"].get(cur["id"]) if cur else None
            if not isinstance(part, dict):
                return None, "batch_not_recorded", {}
            g_drafts.append({**part, "title": cur["title"], "body": cur["body"]})
            g_idx.append(None)
            untouched += 1
        groups.append((g_drafts, g_idx))
    batches = len(groups)
    fresh = [i for i in indices if i not in revised]
    if fresh:
        groups.append(([drafts[i] for i in fresh], list(fresh)))
    texts: list[str] = []
    problems: list[dict] = []
    fmt, n = tpl.get("layout"), 0
    for g_drafts, g_idx in groups:
        res = delivery.assemble(tpl, g_drafts, indices=g_idx)
        fmt = res["format"]
        texts.append(res["text"])
        n += len(g_drafts)
        problems += [p for p in res["problems"] if p.get("index") is not None]
    problems.sort(key=lambda p: p["index"])             # 稳定排序: 同一篇的几条保持原来的先后
    return ({"format": fmt, "text": "\n\n".join(texts), "problems": problems, "scope": DELIVERY_SCOPE_WHOLE,
             "batches": batches, "untouched": untouched},
            None, {"drafts": n, "batches": batches, "untouched": untouched})


# ── 一批稿子排好版的页面(2026-11-12, deskcore/viewpage.py, docs/deskcore.md §3.29) ─────────────────────────────
# 写手要一张排好版的页面(一篇一行, 左边笔记右边评论, 逐篇可复制)。让写手那边的模型每次写 HTML 太慢, 所以页面由服务端拿已经
# 存下的稿子拼: ``view_link`` 给这几个 batch 发一个带签名、会过期的链接, ``view_page_data`` 是 ``GET /v/{令牌}`` 读库的那一步。
# 页面上的字从库里现读: 改稿重存之后刷新, 看到的就是每篇现在的那一版。
def _no_view_note(text):
    """写手那边传来的标题 / 正文里要是带着那一行页面链接(viewpage.NOTE; 模型把交付稿最后一篇连着那一句一起摘了回来, 或者
    从飞书格子里读回来的), 整行拿掉、去掉末尾的空白再往下走: 链接拿到就能看那一批稿子, 不进 versions、指纹、底稿, 也不会
    被页面当成正文的一段再排出来。认法和 tv-sync 同一个(tvlink.strip_view_note, 线性时间)。没有那一行的原样回(同一个对象)。
    **不抛**: 出错按原样往下走, 日志里只有异常类型, 没有那段字。"""
    if not isinstance(text, str):
        return text
    try:
        out = tvlink.strip_view_note(text)
    except Exception as exc:                            # noqa: BLE001
        logger.warning("页面链接那一行没摘成(%s), 这段字原样往下走", type(exc).__name__)
        return text
    return text if out == text else out.rstrip()


def _drafts_without_view_note(drafts: list[dict]) -> list[dict]:
    """存档前把每篇标题 / 正文里的那一行页面链接拿掉(_no_view_note)。一篇都没带时回的就是传进来的那个列表, 一个字不动。"""
    out, changed = [], False
    for d in drafts:
        if isinstance(d, dict):
            fixed = {k: v for k in ("title", "body") for v in [_no_view_note(d.get(k))] if v is not d.get(k)}
            if fixed:
                d, changed = {**d, **fixed}, True
        out.append(d)
    return out if changed else drafts


class ViewNotFound(LookupError):
    """链接里的 batch 找不到、不在同一个项目里、或者项目没了。对外和「链接不对 / 过期」是同一张出错页, 不分原因。"""


def view_link(batch_ids) -> dict | None:
    """给这几个 batch(1~``viewpage.MAX_BATCHES`` 个)发一个页面链接: ``{"url", "expires", "note"}``。功能关着(总开关、
    没有能用的秘密、对外地址定不下来)、一个 batch 都没有、太多、id 不对都回 None。**不抛**: 发不出链接不许连累存档。

    ⚠️ 回来的 ``url`` / ``note`` 只放进回包: 不记日志、不进 batch_metrics、不进工具调用的留痕 —— 那几处只记「发没发」。"""
    ids = [str(b) for b in (batch_ids or []) if b]
    try:
        return viewpage.mint(ids)
    except Exception as exc:                            # noqa: BLE001 — 增强项, 绝不冒泡; 日志里没有链接
        logger.warning("view_link: 页面链接没发出来(%s, batches=%s)", type(exc).__name__,
                       ",".join(b[:8] for b in ids[:viewpage.MAX_BATCHES]) or "-")
        return None


# 回包里说页面的那几句(2026-11-12)。协议和 skill 一个字没动: 写手那边的模型是从 next_step 里读到这几句的。
#   · 有交付模板的项目: 那一句(view.note)已经接在 delivery.text 的最后一行(空一行之后), 跟着交付稿原样到写手手里, 不靠模型记得。
#   · 没有交付模板的项目: 模型自己排版, 所以叫它把 view.note 原样放在最后一行; 另给一份默认的排法(PLAIN_LAYOUT_NEXT_STEP)。
# 默认排法借的是写手给的那张参考页: 一篇一块, 先一行「第N篇 · 场景」, 再【标题】【正文】, 话题单独一行, 评论排在这篇的最后。
# 只是没有要求时的默认: 项目规则 / 简报里自己写了交付格式的照项目的(2026-11-12 只读核过生产库, 见 docs/deskcore.md §3.29)。
# 那一行小标签在【标题】上面, tv-sync 拆标题正文时不认它(tvlink.parse_raw 只从【标题】起算)。
#   · 话题: 传在 tags 里的和写在正文末尾的都算(工具说明叫模型把话题放进 tags、不塞进正文, 只说「正文末尾带话题的」管不到多数)。
#   · 评论: 近 30 天在用的没模板的项目都有管评论的规则(一个项目的硬规则要求每篇正好一条评论、放在它自己的方括号标签下面),
#     所以排法里给评论留了位置, 标签照项目规则的叫法; 结尾那句只说「标题和正文不加别的标记」, 不挡规则定的评论标签。
#     评论和话题之间空一行: 写手把一篇连评论贴进飞书同一格时, 【正文】后面的字 tv-sync 都算正文(一篇一段的交付模板也是
#     这样), 空一行至少让她一眼看得出哪里是评论。
PLAIN_LAYOUT_NEXT_STEP = ("这个项目没有交付模板。项目规则或简报里对交付格式另有要求的, 照项目的; 没有的话每篇这样排: 第一行"
                          "「第N篇 · 这篇的场景(12 字以内)」, 下一行【标题】接标题, 再下一行【正文】接正文(正文照它自己的分段); "
                          "这篇有话题的(传在 tags 里的和写在正文末尾的都算), 话题接在正文后面单独占一行; 这篇带评论的, 评论排在"
                          "这篇的最后, 和上面空一行, 一条一行, 每条前面的标签照项目规则的叫法(规则没说的用「读者：」「作者回复：」); "
                          "篇与篇之间空一行。不用表格, 标题和正文不加别的标记。")
# 这一批有带封面文案的才接在上面那句后面(2026-12-02): 和有模板的项目一篇一段的排法同一个位置、同一个写法
PLAIN_LAYOUT_COVER_NEXT_STEP = (f"带了 {delivery.COVER_FIELD} 的那几篇(改稿时没传、沿用上一版的也算), "
                                f"在【标题】那一行的上面单独一行写「{delivery.COVER_LABEL}：」接封面文案; 没带的不写这一行。")
# 这一批有带封面文案的才说(2026-12-02, 只这一句): 参考分和 Jev 的规则题只看标题和正文
COVER_NOT_JUDGED_NEXT_STEP = (f"参考分和 Jev 的规则题都看不到{delivery.COVER_LABEL}({delivery.COVER_FIELD}): 它们说到"
                              f"{delivery.COVER_LABEL}的(比如说没有封面字)不算数, 也不要为了这个把{delivery.COVER_LABEL}"
                              "挪进标题或正文。")
PLAIN_LAYOUT_ENV = "DESKCORE_PLAIN_LAYOUT"              # 设成 0 不给那句默认排法(默认给); 和页面的总开关各管各的


def _plain_layout_on() -> bool:
    return (os.environ.get(PLAIN_LAYOUT_ENV) or "1").strip().lower() not in ("0", "false", "off", "no")


VIEW_NOTE_NEXT_STEP = ("view.note 是这批稿子排好版的页面(写作台拿存下的稿子排的, 逐篇可复制, 改稿重存后刷新就是最新的一版): "
                       "把 view.note 那一行原样放在交给用户的内容的最后一行, 链接一个字不改; 不用自己另排一份网页。页面上每篇的"
                       "评论、话题和小标签取自这篇 draft 的 comments / tags / direction, 之后存稿时写了的照样放进这几个字段。")
VIEW_IN_DELIVERY_NEXT_STEP = ("delivery.text 的最后一行是这批稿子排好版的页面的链接(和 view.note 是同一句): 跟着 delivery.text "
                              "原样交, 不用另贴一遍。")


def _view_batches(replaced_ok: dict[int, str], revised_batch_of: dict[str, str], new_batch) -> list[str]:
    """这次回包的页面链接带哪几个 batch: 改稿挂的旧 batch(按写手这次传的先后), 再加这次新建的那一个 —— 改稿之后拿到的
    链接看的还是原来那一批(连同这次的新稿)。旧 item 的 batch 没查到的就不带。"""
    ids = [revised_batch_of[item] for _i, item in sorted(replaced_ok.items()) if item in revised_batch_of]
    if new_batch:
        ids.append(str(new_batch))
    return list(dict.fromkeys(ids))


# 一次交付分几组存(2026-11-12 复审 WF-2): 协议叫模型一次最多存 10 篇、一组一组存, 每组各建一个 batch。链接只带这次的 batch
# 的话, 20 篇的一次交付拿到两个页面, 各自从「第1篇」数起 —— 写手要的那张页面是 20 篇在一页上。所以发链接之前看一眼这个
# 项目里紧挨着的写作台 batch: 和这次的 batch 前后相隔不到 VIEW_SESSION_GAP_MIN 分钟、一个接一个连着的, 算同一次交付, 一起
# 带上(页面本来就跨 batch 连着编号、按建的先后排)。生产上同一次交付的两组之间最长隔过 25 分钟。
#   · 不按「同一次抽的牌」认: 近 10 天分两组存的 5 次里只有 1 次两组是同一次抽的牌, 更早的 batch 连这个标记都没有。
#   · ⚠️ 团队共用一个身份, 认不出是谁存的: 同一个项目里同事在这半小时里存的 batch 也会被带进同一页。窗口所以留得短。
#   · 一个链接最多 viewpage.MAX_BATCHES 个 batch: 这次的 batch 一定带, 剩下的位置给离得最近(最新)的那几个。
#   · 一次很小的读(按项目、只取 id 和时间, 至多 VIEW_SESSION_SCAN 行), 只在发得出链接时做; 读不出来就只带这次的, 记一行
#     日志, 存档不受影响。只看近 VIEW_SESSION_LOOKBACK_HOURS 小时: 改更早的稿子时拿到的链接只带它自己那一批。
#   · 这一次读有墙钟上限(VIEW_SESSION_TIMEOUT_SEC): PostgREST 默认等 120 秒, 库一卡不能让整次存档的回包跟着等。放在自己的
#     小池子里跑(同 _ISOLATION_POOL 的做法: 跑着的 I/O 取消不了, 所以没收场的读最多 2 个, 占满了这次就不读)。
VIEW_SESSION_GAP_MIN = 30
VIEW_SESSION_LOOKBACK_HOURS = 36
VIEW_SESSION_SCAN = 40
VIEW_SESSION_TIMEOUT_SEC = 2.0
_VIEW_SESSION_POOL = cf.ThreadPoolExecutor(max_workers=2, thread_name_prefix="view-session")
_VIEW_SESSION_SLOTS = threading.BoundedSemaphore(2)


def _view_session_batches(client, project_id: str, own: list[str]) -> list[str]:
    """这次的 batch(_view_batches 给的)加上同一次交付里紧挨着的那几个(见上面那段), 至多 ``viewpage.MAX_BATCHES`` 个。
    查到了时间的按建的先后排。这次的已经占满(或超过)一个链接、发不出链接、没有挨着的、查不出来、``VIEW_SESSION_TIMEOUT_SEC``
    秒里没查完: 原样回 ``own``。**不抛**。"""
    own = list(dict.fromkeys(str(b) for b in own if b))
    if not own or len(own) >= viewpage.MAX_BATCHES:
        return own
    try:
        if not viewpage.status().get("enabled"):
            return own
        since = (datetime.now(timezone.utc) - timedelta(hours=VIEW_SESSION_LOOKBACK_HOURS)).isoformat(timespec="seconds")
        fut = _bounded_submit(_VIEW_SESSION_POOL, _VIEW_SESSION_SLOTS,
                              lambda: store.desk_batches_since(client, project_id, since, limit=VIEW_SESSION_SCAN))
        if fut is None:
            raise RuntimeError("busy")
        try:
            rows = fut.result(timeout=VIEW_SESSION_TIMEOUT_SEC)
        except cf.TimeoutError:
            fut.cancel()                                # 已经在跑的取消不了: 它占着的那个位置等它自己收场才放
            raise
        stamped = sorted((t, r["id"]) for r in rows for t in [store._ts(r.get("created_at"))] if t is not None)
        at = {bid: k for k, (_t, bid) in enumerate(stamped)}
        gap = timedelta(minutes=VIEW_SESSION_GAP_MIN)
        near: set[tuple[datetime, str]] = set()
        for b in own:
            if b not in at:
                continue
            lo = hi = at[b]
            while lo > 0 and stamped[lo][0] - stamped[lo - 1][0] <= gap:
                lo -= 1
            while hi + 1 < len(stamped) and stamped[hi + 1][0] - stamped[hi][0] <= gap:
                hi += 1
            near.update(stamped[lo:hi + 1])
        extra = [bid for _t, bid in sorted(near, reverse=True) if bid not in own][:viewpage.MAX_BATCHES - len(own)]
        if not extra:
            return own
        picked = set(own) | set(extra)
        return [b for b in own if b not in at] + [bid for _t, bid in stamped if bid in picked]
    except Exception as exc:                            # noqa: BLE001 — 增强项, 绝不冒泡
        logger.warning("score_drafts: 没查出同一次交付的前几批(%s, project=%s, batches=%s), 页面链接只带这次的",
                       type(exc).__name__, project_id, ",".join(b[:8] for b in own))
        return own


def _attach_view(out: dict, project_id: str, batch_ids: list[str]) -> dict:
    """存完档给这几个 batch 发页面链接: 挂进 ``out["view"]``(url / expires / note); 回包里有交付稿的, 那一句接在
    ``delivery.text`` 的最后一行(空一行之后, 只接一次)。**不抛**: 发不出来就没有 ``view``, 记一行日志, 存档照样成功。

    回给 batch_metrics 的那一小块 —— ⚠️ 只有「发没发」、几个 batch、batch id 的前 8 位, 没发时一个固定的原因名; 链接和令牌
    不进这里, 也不进日志、不进工具调用的留痕(那里只有一个布尔)。"""
    ids8 = [str(b)[:8] for b in batch_ids[:viewpage.MAX_BATCHES]]
    try:
        view, why = None, None
        if len(batch_ids) > viewpage.MAX_BATCHES:
            # 一次改的稿子分属太多批: 一个链接装不下, 只带其中几批的页面会让人以为那就是全部 —— 这次不发
            why = "too_many_batches"
            logger.warning("score_drafts: 这次的稿子分属 %d 个 batch, 多于一个页面链接能带的 %d 个, 不发链接(project=%s)",
                           len(batch_ids), viewpage.MAX_BATCHES, project_id)
        else:
            view = view_link(batch_ids)
            if view is None:
                why = viewpage.status().get("reason") or "not_issued"
                logger.info("score_drafts: 页面链接没发(%s, project=%s, batches=%s)", why, project_id, ",".join(ids8))
        if view:
            out["view"] = view
            d = out.get("delivery")
            if isinstance(d, dict) and isinstance(d.get("text"), str) and d["text"].strip():
                d["text"] = d["text"].rstrip("\n") + "\n\n" + view["note"]
        calllog.note(view=bool(view))
        return {"issued": bool(view), "batches": len(batch_ids), "batch8": ids8, **({"why": why} if why else {})}
    except Exception as exc:                            # noqa: BLE001 — 增强项, 绝不冒泡; 日志里只有异常类型, 没有链接
        out.pop("view", None)
        logger.warning("score_drafts: 页面链接没挂进回包(%s, project=%s, batches=%s)", type(exc).__name__, project_id,
                       ",".join(ids8))
        return {"issued": False, "batches": len(batch_ids), "batch8": ids8, "why": "error"}


def view_page_data(client, batch_ids: list[str], expires_at: int) -> dict:
    """``GET /v/{令牌}`` 读库的那一步: 这几个 batch → ``viewpage.render`` 吃的那份数据。调用方已经验过令牌。

    这几个 batch 要都在、都属于同一个项目, 不然抛 ``ViewNotFound``; 查库出错原样上抛(页面回 503)。一批十几篇时七次读:
    batch 属于哪个项目、项目行, 再加 ``store.batch_drafts`` 的 batches 一次、items / versions 翻页各两次。

    每篇用它现在的那一版(同导出、同改稿重存时拼整批的口径)。顺序: batch 按建的先后; batch 里按存档时记的顺序
    (``DELIVERY_PARTS_KEY`` 的 order), 没记顺序的、记的顺序里没有的排在后面(按每篇建的先后 items.created_at: 一批里的 item
    是照写手传的顺序一篇一篇建的, 生产上和记下的顺序对得上; 时间一样或者没有的再按 item id, 每次打开都一样)。话题 / 评论 /
    方向取现在那一版记的那一份; 现在那一版没记(别的入口改出来的一版)就用这一篇别的版本里版本号最大的那一份
    (``version_ids`` 是按版本号从旧到新排的) —— 页面只是给人看的, 评论旧一点比整块没有强。没有模板的项目按样叠: 现在那一版
    没传的那几样沿用更早的版本记的。项目的交付模板坏了当没有模板排, 不拦。"""
    ids = list(dict.fromkeys(str(b) for b in batch_ids))
    owner = store.batch_projects(client, ids)
    projects = {owner.get(b) for b in ids}
    if None in projects or len(projects) != 1:
        raise ViewNotFound("batch missing or not in one project")
    project_id = projects.pop()
    project = store.project_row(client, project_id)
    if project is None:
        raise ViewNotFound("project missing")
    info = store.batch_drafts(client, project_id, ids)
    if set(info) != set(ids):
        raise ViewNotFound("batch missing")
    try:
        tpl = delivery.template_of(project)
    except Exception:                                   # noqa: BLE001 — 模板坏了页面照样出, 按没有模板排
        logger.warning("view_page_data: 项目 %s 的交付模板用不了, 页面按没有模板排", project_id)
        tpl = None
    batches: list[dict] = []
    for bid in sorted(ids, key=lambda b: (str(info[b].get("created_at") or ""), ids.index(b))):
        rec = info[bid]["params"].get(DELIVERY_PARTS_KEY)
        rec = rec if isinstance(rec, dict) else {}
        order = rec.get("order") if isinstance(rec.get("order"), list) else []
        parts = rec.get("parts") if isinstance(rec.get("parts"), dict) else {}
        by_version = {v: it for it in info[bid]["items"] for v in it["version_ids"]}
        placed, seen = [], set()
        for vid in order:
            it = by_version.get(str(vid))
            if it is not None and it["item_id"] not in seen:
                seen.add(it["item_id"])
                placed.append(it)
        placed += sorted((it for it in info[bid]["items"] if it["item_id"] not in seen),
                         key=lambda it: (str(it.get("created_at") or ""), it["item_id"]))
        drafts = []
        for it in placed:
            cur = it.get("current")
            if not cur:
                continue
            if tpl is None:
                # 没有模板的项目: 现在那一版没传的那几样沿用这一篇更早的版本记的(一版一版叠上来, 到现在那一版为止; 传了
                # ``tags: []`` 这种算传了, 照清空)。只看现在那一版记的那一份不够(codex review on aw#154): 被替换的那一版要是
                # 别的入口改出来的、没记过, 改稿时沿用不到东西, 记下的是一份空的 —— 它又挡住了下面「用别的版本记的」那条
                # 退路, 话题、评论、小标签就从页面上没了。
                part = {}
                for v in it["version_ids"]:
                    if isinstance(parts.get(v), dict):
                        part.update(parts[v])
                    if v == cur["id"]:
                        break
            else:
                part = parts.get(cur["id"])
                if not isinstance(part, dict):
                    part = next((parts[v] for v in reversed(it["version_ids"]) if isinstance(parts.get(v), dict)), {})
            drafts.append({**part, "title": cur["title"], "body": cur["body"]})
        batches.append({"created_at": info[bid].get("created_at"), "drafts": drafts})
    return viewpage.build_page(project.get("name") or "", tpl, batches, expires_at=expires_at)


def _as_delivered(tpl: dict | None, drafts: list[dict]) -> tuple[list[dict], list[list[str]] | None]:
    """查规则看的那几篇 → (稿子, 每篇交付出去的话题; 没有模板时是 None)。score_drafts 的 rule_checks 和
    check_rules(_delivered_text: 代码查的、发给 Jev 的)都只从这里拿, 两边看见的标题、正文一字不差; 话题只在写手没传
    ``tags`` 时一样(check_rules 读的版本行里没存写手传的 tags, 见 _delivered_text)。

    有模板时每篇换成 ``delivery.delivered_draft`` 交付出去的那一份, 和 delivery.text 对得上: 模板管话题的, 正文摘掉末尾话题,
    话题是它拼的那一行(写手的 + 模板的固定 / 条件话题 + 正文中间留下的 #话题); 不管话题的, ``tags`` 字段不算、只认正文里的
    #话题; ``comments`` 是 null 的评论不算(codex review on aw#115)。没有模板原样, 话题由 rulecheck._parts 照 split_tags +
    body_tags 拼。哪个 # 算话题(validator.topic_tag_matches)、哪几条评论算数(delivery.comment_list)也都只在 delivery /
    validator 认一处, 这里不另写。"""
    if tpl is None:
        return list(drafts), None
    views = [delivery.delivered_draft(tpl, d) for d in drafts]
    return [view for view, _tags in views], [tags for _view, tags in views]


def _draft_layers(client, project_id: str, drafts: list[dict], indices: list[int],
                  replaced: dict[int, str] | None = None,
                  consumed: dict[int, str | None] | None = None) -> dict[int, str]:
    """{第几篇: 贴型代号}: 每篇那张卡在本项目台账里标的 _draw.ly。没带 key、卡没标贴型、台账读不到的都不在里面 —— 那几篇照
    原来的口径(方向闸)查规则。不抛。和 check_rules(store.version_layers)认同一张卡:

    · 这次销了牌的新稿(``consumed``: {第几篇: 销的那一行卡上标的贴型代号, 没标是 None}, 销账那一步真改到了行的)就用销的
      那一行(consume_angle 销账时一并回的, 这里不再读台账)。不按 angle_key 找(Codex review on aw#141): 一张没用过的产品贴
      占坑过期, 同一个角度又按流量贴发了一次, 台账里这个 key 就有两行没销的 —— consume_angle 销的是调用者最早那一行(P),
      按 key 找到的是最近抽的那一行(T), 存档查的和 check_rules 查的就成了相反的方向。也不为它们再按版本读一次: 那一次读
      失败(同一批改稿那条线上任何一步读失败, resolve_version_layers 整个回 None)只能退回按 key 找, 又是 T(review on aw#141);
    · 改稿重存的那几篇(``replaced``: {第几篇: 它替换的旧 version_id}, 核过的)按旧版那条线找(旧版销的那张卡, 或者同一篇
      稿子别的版本销的那张, store.resolve_version_layers): 同一个 key 后来被 repeat_of 换了贴型重发过的话, 按 key 找到的是
      最新那张, 改的却是原来那篇。这一条读失败照旧按 angle_key 找(d2ae243)。

    这两条线上找到了卡、卡却没标贴型(贴型上线之前抽的牌都这样)也算找到了: 这一篇不标贴型、照原来的方向闸查, 不按 key 拿
    别的那张的贴型。这两条线上都找不到卡的(没销成牌的新稿、旧版那条线上没有卡的改稿)才按 angle_key 找(store.ledger_layers:
    最近抽的那一行)。"""
    out: dict[int, str] = {}
    wanted = set(indices)
    lineage = {i: str(v) for i, v in (replaced or {}).items() if i in wanted and v}
    settled = {i for i in (consumed or {}) if i in wanted and i not in lineage}
    out.update({i: consumed[i] for i in settled if consumed[i]})
    if lineage:
        try:
            got = store.resolve_version_layers(client, project_id, sorted(set(lineage.values())))
        except Exception:                               # noqa: BLE001 — 读数本不抛, 再兜一层
            logger.warning("score_drafts: 按版本查改稿的贴型失败(project=%s), 这几篇按 angle_key 查", project_id,
                           exc_info=True)
            got = None
        by_vid, final = got if got is not None else ({}, set())
        out.update({i: by_vid[v] for i, v in lineage.items() if v in by_vid})
        settled |= {i for i, v in lineage.items() if v in final}
    keys = {i: str(drafts[i].get("angle_key") or "").strip() for i in indices if i not in out and i not in settled}
    keys = {i: k for i, k in keys.items() if k}
    if not keys:
        return out
    try:
        by_key = store.ledger_layers(client, project_id, sorted(set(keys.values())))
    except Exception:                                   # noqa: BLE001 — 读数本不抛, 再兜一层
        logger.warning("score_drafts: 查稿子的贴型失败(project=%s), 这批照原来的方向闸查规则", project_id, exc_info=True)
        by_key = None
    if not by_key:
        return out
    out.update({i: by_key[k] for i, k in keys.items() if k in by_key})
    return out


# 判定回来的 product_role(Jev 特征题「产品在稿子里是什么角色」)和卡上的贴型对不上时, 给那一篇的一句提示(只是参考, 不扣分、
# 不拦存档)。只用存档时那次判定已经回来的答案, 不为它多调一次 Jev。
LAYER_HINT = {
    "product": "这篇卡上是{name}, 判下来正文里产品没出场(product_role={role}); 看一眼要不要让产品在正文里出场。",
    "traffic": "这篇卡上是{name}, 判下来产品是正文的主角(product_role={role}); 看一眼是不是写成了产品贴。",
    "premium": "这篇卡上是{name}, 判下来产品是正文的主角(product_role={role}); 看一眼去掉产品那句, 帖子还成不成立, 不成立就是写成了产品贴。",
}


def _add_layer_hints(judge: dict | None, layers: dict[int, str] | None) -> int:
    """产品贴 / 精品贴判出 product_role「未出现」, 流量贴 / 提问贴 / 精品贴判出「主角」: 那一篇的判定行加 ``layer_hint``(一句, 只作
    参考)。回加了几条。每一行带回来的 product_role(_judge_row 放的私有键)一律摘掉; 卡没标贴型、判定没回 product_role 的
    不加 —— 回包和原来一样。"""
    if not isinstance(judge, dict):
        return 0
    n = 0
    for row in judge.get("results") or []:
        if not isinstance(row, dict):
            continue
        role = row.pop(JUDGE_PRODUCT_ROLE_KEY, None)
        if not layers or row.get("judge_status") != judge_client.JUDGE_OK:
            continue
        ly = layers.get(row.get("index"))
        fam = vocab.LAYER_FAMILY.get(ly or "")
        hint = ("product" if fam in ("product", "premium") and role == "未出现"
                else fam if fam in ("traffic", "premium") and role == "主角" else None)
        if hint:
            row["layer_hint"] = LAYER_HINT[hint].format(name=vocab.LAYER_NAME[ly], role=role)
            n += 1
    return n


def _rule_texts(client, project_id: str, user_id, *, team_id: str | None = None) -> list[str]:
    """项目规则的原文(hard + soft, 本项目 + 通用, 静音的不算; 不过方向闸): 重复说法那一项拿来豁免规则里要求照原样写的话术。
    存了「必须带的话术」检查(required_phrase)的, 检查里列的每一句也算一份原文 —— 规则原文常常只说「结尾带上售后那一句」,
    话术本身只在检查里; 不算的话这边叫第 3 篇起换个说法, 改完 rule_checks 又报「必须改: 没有那一句」, 两头打架。检查怎么读
    (老形状、坏了跳过)同 rulecheck.spec_of, rule_checks 查的就是这一份。
    只在头一遍查出重复说法时才读(大多数批次一句都不重复, 不为它多查一次库)。读失败上抛, 调用方这一次不报重复说法。"""
    hard, soft = store.shared_memories(client, project_id, user_id, team_id=_effective_team(user_id, team_id), vectors=False)
    out: list[str] = []
    for r in hard + soft:
        if isinstance(r.get("content"), str) and r["content"].strip():
            out.append(r["content"])
        if (r.get("rule_kind") or "").strip() == "required_phrase":
            out += [t for t in (rulecheck.spec_of(r) or {}).get("any") or () if isinstance(t, str) and t.strip()]
    return out


def _draft_checks(client, project: dict, project_id: str, user_id, picked: list[dict], indices: list[int],
                  out: dict, *, tpl: dict | None, revised: set[int], team_id: str | None = None,
                  marks_reported: bool = True) -> dict:
    """一批笔记的写法检查(2026-11-10, deskcore/poststyle.py): 只看存进去了的那几篇(``picked``, 调用方的位置是 ``indices``)。

    · ``out["draft_checks"]``(有才带): 每条 ``{index, kind, what}``。``kind`` 是 ``repeat``(同一批里重复的说法, 第 need 篇起)
      或版式残留(poststyle.DEBRIS_KINDS)。有交付模板、拼成了 delivery 的, 【标题】【正文】不再报(delivery.problems 报过了),
      评论段、【话题】的说法跟着模板拼不拼评论、管不管话题走;
    · ``out["batch_hints"]``(有才带): 一半以上、至少 5 篇开头一样 —— 只提示, 不进 draft_checks。
    ``marks_reported=False``(查重那一步, early_checks): 还没拼 delivery, 没人报过【标题】【正文】, 有模板也照报。
    重复说法: 这次改过重存的那几篇(``revised``)先算进前面不算的那几篇, 要改的落到新稿上。查出来了才读项目规则原文做豁免;
    读失败这一次不报重复说法(把规则要求的话术当重复叫人改, 比漏报一句更糟), 原因进 meta。回给 batch_metrics.meta 的那一块:
    只有数, 没有稿子里的字(format 是每样几篇, once 是改过重存还查出来的几篇)。"""
    t0 = time.monotonic()
    aliases = _brand_aliases(project)
    labels = [str(i) for i in indices]
    has_tpl = "delivery" in out and tpl is not None
    skip = set((tpl or {}).get("markers", {}).values()) if has_tpl and marks_reported else set()
    # 模板拼不拼评论、管不管话题: 不拼评论的不能叫写手把评论挪进 comments(挪过去就从交付稿里没了); 不管话题的, 话题行
    # 本来就照项目规则写在正文里, 【话题】不报
    form = ({"takes_comments": tpl.get("comments") is not None, "takes_tags": delivery.wants_tags(tpl)} if has_tpl else {})
    rows: list[dict] = []
    fmt: dict[str, set[int]] = {}                       # 每样几篇(一篇标题、正文里都有标记是两条, 算一篇)
    for pos, d in enumerate(picked):
        d = d if isinstance(d, dict) else {}
        for r in poststyle.format_debris(str(d.get("title") or ""), str(d.get("body") or ""),
                                         skip_labels=skip, has_template=has_tpl, **form):
            rows.append({"index": indices[pos], "kind": r["kind"], "what": r["what"]})
            fmt.setdefault(r["kind"], set()).add(pos)
    bodies = [str((d if isinstance(d, dict) else {}).get("body") or "") for d in picked]
    # 这次改过重存的那几篇先算进「不算」的那几篇: 要改的落到没改过的新稿上(改一轮就够, 改过的不再叫改)
    prefer = {pos for pos, i in enumerate(indices) if i in revised}
    rep = poststyle.batch_repeats(bodies, aliases, labels, prefer=prefer)
    rep_meta: dict = {"need": rep["need"], "grams": rep["grams"]}
    if rep["grams"]:
        try:
            exempt = _rule_texts(client, project_id, user_id, team_id=team_id)
        except Exception as exc:                        # noqa: BLE001 — 读不到规则原文: 这一次不报重复说法
            logger.warning("score_drafts: 读规则原文失败(project=%s), 这一次不报重复说法", project_id, exc_info=True)
            rep_meta["error"] = f"{type(exc).__name__}: {exc}"[:200]
            rep = None
        else:
            rep = poststyle.batch_repeats(bodies, aliases, labels, exempt=exempt, prefer=prefer)
    if rep is not None:
        for pos in rep["flagged"]:
            rows += [{"index": indices[pos], "kind": "repeat", "what": w} for w in rep["fix"][pos]]
        rep_meta = {"need": rep["need"], "grams": rep["grams"], "exempted": rep["exempted"],
                    "carriers": len(rep["carriers"]), "flagged": len(rep["flagged"]),
                    "once": sum(1 for pos in rep["flagged"] if indices[pos] in revised)}
    rows.sort(key=lambda r: r["index"])                 # 稳定排序: 同一篇的版式残留在前、重复说法在后
    if rows:
        out["draft_checks"] = rows
    op = poststyle.shared_openers(bodies, aliases, labels)
    if op["hint"]:
        out["batch_hints"] = [op["hint"]]
    return {"drafts": len(picked), "repeat": rep_meta, "format": {k: len(v) for k, v in fmt.items()},
            "once": len({r["index"] for r in rows if r["index"] in revised}),
            "opener": {"need": op["need"], "top": op["top"], "hinted": bool(op["hint"])},
            "elapsed_ms": _ms_since(t0)}


def _draft_checks_steps(out: dict, revised: set[int]) -> list[str]:
    """draft_checks 的 next_step。这次改过重存的那几篇还查出来的(哪一条都算), 不再叫改(改一轮就够, 同 _score_report_step 的
    fixed_once), 只照实说一句; 同一篇不会既叫改、又叫别改。"""
    rows = [r for r in out.get("draft_checks") or [] if isinstance(r, dict)]
    once = sorted({r["index"] for r in rows if r["index"] in revised})
    todo = sorted({r["index"] for r in rows if r["index"] not in revised})
    steps = []
    if todo:
        steps.append(DRAFT_CHECKS_NEXT_STEP.format(idx="、".join(map(str, todo)), n=len(todo)))
    if once:
        steps.append(DRAFT_CHECKS_ONCE_NEXT_STEP.format(idx="、".join(map(str, once)), n=len(once)))
    return steps


def _delivery_and_rule_checks(client, project: dict, project_id: str, user_id, drafts: list[dict],
                              indices: list[int], out: dict, *, tactic: str = "",
                              revised: dict[int, str] | None = None,
                              layers: dict[int, str] | None = None,
                              view_batches: list[str] | None = None,
                              team_id: str | None = None) -> dict:
    """存完档之后的几样纯代码活(2026-10-20; 第 3 样 2026-11-10), 结果挂进 ``out``, 返回给 batch_metrics 的那一小块。**不抛**。

    1. 交付版式: 项目配了 ``default_params.delivery`` 就按模板把存进去的那几篇拼好(``out["delivery"]``)。
       模板坏了只记日志、不带这一块 —— 打分照常(运维用 CLI 设模板时已经校验过, 走到这里多半是有人手改了库)。
       ``revised``(2026-10-30): 这次改稿重存、真存进去了的那几篇 ``{第几篇: 旧 item}``。有它就拼原来那一整批
       (_whole_batch_delivery, ``delivery.scope = "whole_batch"``); 拼不回来就照旧只拼这次的几篇, ``scope = "this_call"``,
       ``scope_fallback`` 说为什么。没有改稿的批次回包一个字不变(不带 scope)。
       ``view_batches``(2026-11-12): 这次的稿子在哪几个 batch(_view_batches)。有就发一个排好版的页面的链接
       (``out["view"]``, _attach_view; 同一次交付里前面几组存的 batch 一起带上, _view_session_batches), 有交付稿时那一句接在 ``delivery.text`` 的最后一行 —— 两条拼法(只拼这次的 / 拼回
       整批)都在这之后才接, 所以只接一次。没有模板的项目另给一句默认的排法(PLAIN_LAYOUT_NEXT_STEP)。
    2. 代码查规则: 和简报同一个池子里带 check 的那几条, soft 的过同一道方向闸, 逐篇查(``out["rule_checks"]``,
       有命中才带)。查不成就带 ``rule_checks_status = "error"``: 不带的话和"查过了、没命中"长得一模一样。正则规则限时
       (rulecheck.check), 没在时限内查完的、存的 check 用不了的都列进 ``out["rule_checks_unchecked"]``, 理由同上: 不列就成了
       "守住了"。
       ``layers``(2026-11-03 贴型): {第几篇: 卡上标的贴型代号}(_draft_layers 从台账查的)。有一篇标了, 带方向的规则就逐篇
       跟着贴型走(rule_applies_to_layer: 流量向只管流量贴 / 提问贴, 产品向只管产品贴, 精品向只管精品贴; 没标的那几篇照原来的方向闸),
       这一批哪一篇都不管的规则不查、不报、不数; 一篇都没标就和原来一字不差。
    3. 写法检查(2026-11-10, _draft_checks): 同一批里的重复说法和正文里混进来的版式残留(``out["draft_checks"]``)、开头一样的
       提示(``out["batch_hints"]``), 都是有才带。和合规检查、参考分分开算。
    4. 封面文案(2026-12-02, §3.48): 存进去的几篇里有带 ``cover_text`` 的(没有模板的项目改稿没传、沿用上一版的, commit_drafts
       已经并进 ``drafts`` 的副本, 也算), 指标里记篇数, 代码查规则顺带查它, next_step 末尾多一句
       (COVER_NOT_JUDGED_NEXT_STEP; 没有模板的项目那句默认排法后面另接一句 PLAIN_LAYOUT_COVER_NEXT_STEP)。一篇都没带时一个字不变。

    几样都只是参考: 入库到这里已经成功了, 这一步任何失败都不许把它变成失败(同判定那一段的纪律)。
    """
    meta: dict = {}
    picked = [drafts[i] for i in indices]
    # 封面文案(2026-12-02, §3.48): 这次存进去的几篇里有几篇带。0 篇时回包、next_step、指标都和原来一字不差
    covers = sum(1 for d in picked if delivery.cover_of(d))
    if covers:
        meta[delivery.COVER_FIELD] = covers
    tpl = None
    try:
        tpl = delivery.template_of(project)
    except Exception as exc:                            # noqa: BLE001 — 增强项, 绝不冒泡
        logger.warning("commit_drafts: 项目 %s 的交付模板用不了, 这次不拼(%s)", project_id, exc)
        meta["delivery"] = {"error": str(exc)[:200]}
    if tpl is not None and picked:
        try:
            res, why, extra = None, None, {}
            if revised:
                try:
                    res, why, extra = _whole_batch_delivery(client, project_id, tpl, drafts, indices, revised)
                except Exception:                       # noqa: BLE001 — 拼不回整批就只拼这次的, 存档不受影响
                    logger.warning("commit_drafts: 改稿重存时拼回原来那一批失败(project=%s), 这次只拼存进去的几篇",
                                   project_id, exc_info=True)
                    res, why, extra = None, "lookup_failed", {}
            if res is None:
                res = delivery.assemble(tpl, picked, indices=indices)
                extra = {"drafts": len(picked)}
                if revised:
                    logger.warning("commit_drafts: 改稿重存时没拼回原来那一批(%s, project=%s), 这次只拼存进去的几篇",
                                   why, project_id)
                    res.update(scope=DELIVERY_SCOPE_THIS_CALL, scope_fallback=why)
                    extra["scope_fallback"] = why
            out["delivery"] = res
            meta["delivery"] = {"layout": res["format"], "drafts": extra.pop("drafts"), "problems": len(res["problems"])}
            if revised:
                meta["delivery"].update(scope=res.get("scope"), **extra)
        except Exception as exc:                        # noqa: BLE001
            logger.exception("commit_drafts: 拼交付稿失败(project=%s) —— 存档不受影响", project_id)
            meta["delivery"] = {"error": f"{type(exc).__name__}: {exc}"[:200]}

    # 排好版的页面(2026-11-12)。放在拼交付稿之后: 那一句要接在拼好的 delivery.text 后面。发链接本身是纯计算(一次 HMAC);
    # 之前多一次很小的读, 把同一次交付里前面几组存的 batch 一起带上(_view_session_batches, 读不出来就只带这次的)
    if view_batches:
        meta["view"] = _attach_view(out, project_id, _view_session_batches(client, project_id, list(view_batches)))
    # 没有交付模板(不是模板坏了)的项目: 模型自己排版, 给一份默认的排法
    plain_layout = tpl is None and "delivery" not in meta and bool(picked) and _plain_layout_on()

    if picked:
        t0 = time.monotonic()
        try:
            hard, soft = store.shared_memories(
                client, project_id, user_id, team_id=_effective_team(user_id, team_id),
                rule_kinds=rulecheck.CHECK_KINDS)
            # 开头那一句只说评论的规则, 检查只查评论(2026-11-11, 见 COMMENT_CHECK_NOTE 上面那段): 不拿它查标题和正文
            hard, soft = [_comment_check_rule(r) for r in hard], [_comment_check_rule(r) for r in soft]
            # 方向闸: 同简报(build_writing_brief)和 my_rules 的「方向不符」。标了另一个方向的 soft 规则简报里没有, 这里
            # 再报「建议改」就是在叫模型写它没被要求、甚至相反的东西(产品向的"带上产品名"报到流量向项目上)。
            # hard 不过这道闸, 同简报。判据也同简报: 项目名 + 这场 open_project 传的 tactic(写手原样传回来, codex review
            # on aw#115) —— 只按项目名判的话, 项目名不带方向、靠 tactic 判出方向的那场, 简报挡掉的规则这里又全报一遍。
            # 贴型(2026-11-03): 这一批有卡标了贴型的, 方向闸改成逐篇过(rule_applies_to_layer); 这一批哪一篇都不管的规则
            # (比如整批都是产品贴时流量向的那几条)先拿掉(复审) —— 不然它存的检查用不了时会被报成「整批都没查」, stats 也把它
            # 数进去, 而它本来就不管这一批的任何一篇。管某一篇的另一个方向的 soft 规则, 简报 P1 末尾那一截给模型看过
            # (OTHER_DIRECTION_BLOCK)
            direction = detect_direction(project.get("name") or "", tactic or "")
            pick_layers = [(layers or {}).get(i) for i in indices]
            applies = None
            if any(pick_layers):
                applies = lambda r, pos: rule_applies_to_layer(r, pick_layers[pos], direction)    # noqa: E731
                hard = [r for r in hard if any(rule_applies_to_layer(r, ly, direction) for ly in pick_layers)]
                soft = [r for r in soft if any(rule_applies_to_layer(r, ly, direction) for ly in pick_layers)]
            else:
                hard = [r for r in hard if not _premium_only(r)]        # 只管精品贴的, 这一批没有一篇卡上写着精品贴
                soft, _dropped = filter_by_applicability(soft, direction)
            # 有交付模板时, 查的是交付出去的那一份, 免得和 delivery.text 对不上(delivery.delivered_draft): 模板管话题的, 话题含
            # 固定 / 条件话题、正文是摘掉末尾那行话题之后的; 不管话题的, tags 字段不算、只认正文里的 #话题; comments 是 null 的,
            # 评论不算(codex review on aw#115: 拿原稿查的话, 不交付的话题 / 评论里的词照报违规, 必须带的话术也能靠它们混过去)。
            # check_rules 也走 _as_delivered 这一处, 两边看见的是同一份标题、正文(话题见 _delivered_text)
            checked, final_tags = _as_delivered(tpl, picked)
            # 模板要求每篇都带的部位(评论 min ≥ 1、要话题): 空着的话「必须带的话术」照没带报, 不能靠不交那一块混过去(codex review
            # on aw#115)。没模板、模板不要求的部位, 空着照旧不查(评论常常是后面另走评论那一步写的)
            expects = delivery.expected_parts(tpl) if tpl is not None else ()
            # 没标贴型的批次照原来那样调(不带 applies)
            hits, stats = rulecheck.check(hard + soft, checked, indices=indices, tags=final_tags, expects=expects,
                                          **({"applies": applies} if applies is not None else {}))
            if hits:
                shown, more = rulecheck.top_hits(hits)
                out["rule_checks"] = shown
                if more:
                    out["rule_checks_more"] = more
            if stats.get("timed_out") or stats.get("skipped_ids"):
                rows = {r.get("id"): r for r in hard + soft}
                sev = {rid: ("hard" if (r.get("severity") or "soft").lower() == "hard" else "soft") for rid, r in rows.items()}
                # 开头不用「必须改」/「建议改」(codex review on aw#115): 那两个词在 rule_checks 里是"这篇查出了违规", 写手的模型扫到
                # 「必须改」会跟用户说稿子违规了 —— 这里什么都没查出来, 只是没查完。轻重只放在 severity 里, 开头另起一个说法。
                # 带上规则原文(独立复审 on aw#115 第六轮): 简报里只有原文没有 id, 只给 rule_id 写手对不上是哪一条, 没法照原文核
                # 从哪篇起没查完(独立复审 on aw#115 第六轮): 前面查出来的命中是真的, 不说清楚的话同一条既是「必须改」又是"算没查"
                found = {h["rule_id"] for h in hits}
                start = stats.get("timed_out_from") or {}
                out["rule_checks_unchecked"] = [
                    {"rule_id": rid, "severity": sev.get(rid, "soft"), "rule": (rows.get(rid) or {}).get("content") or "",
                     "from_index": start.get(rid),
                     "what": f"{UNCHECKED_LABEL[sev.get(rid, 'soft')]}: 这条规则的正则从 index={start.get(rid)} 那篇起没查完"
                             "(超时或者限时的引擎跑不了), 那几篇算没查, 不是查出了违规"
                             + ("; 之前查出来、列在 rule_checks 里的照改" if rid in found else "")}
                    for rid in stats.get("timed_out") or ()]
                # 存的 check 用不了的(写坏了, 或者是这里不查的老写法; rulecheck 记日志、跳过): 原来只在 batch_metrics 里记个数,
                # 回包和「查过了、没命中」一模一样, 一条硬规则就这样每批都没查(codex review on aw#115)。整批都没查, 照没查完报
                out["rule_checks_unchecked"] += [
                    {"rule_id": rid, "severity": sev.get(rid, "soft"), "rule": (rows.get(rid) or {}).get("content") or "",
                     "from_index": indices[0],
                     "what": f"{UNCHECKED_LABEL[sev.get(rid, 'soft')]}: 这条规则存的代码检查用不了(写坏了, 或者是这里不查的"
                             "老写法), 这次整批都没查, 不是查出了违规"}
                    for rid in stats.get("skipped_ids") or ()]
            meta["rule_checks"] = {**stats, "hits": len(hits),
                                   "hard": sum(1 for h in hits if h["severity"] == "hard"),
                                   "elapsed_ms": _ms_since(t0)}
            if applies is not None:
                meta["rule_checks"]["layered"] = sum(1 for ly in pick_layers if ly)
        except Exception as exc:                        # noqa: BLE001
            logger.exception("commit_drafts: 代码查规则失败(project=%s) —— 存档不受影响", project_id)
            meta["rule_checks"] = {"error": f"{type(exc).__name__}: {exc}"[:200], "elapsed_ms": _ms_since(t0)}
            out["rule_checks_status"] = "error"

    # 3. 一批笔记的写法检查(2026-11-10, _draft_checks): 同一批里的重复说法、正文里混进来的版式残留、开头一样的提示。
    #    同样不抛: 出了错两个键都不带(写了一半的也摘掉), 原因只进 batch_metrics
    draft_tips: list[str] = []
    if picked:
        t0 = time.monotonic()
        try:
            meta["draft_checks"] = _draft_checks(client, project, project_id, user_id, picked, indices, out,
                                                 tpl=tpl, revised=set(revised or ()), team_id=team_id)
            draft_tips = (_draft_checks_steps(out, set(revised or ()))
                          + ([BATCH_HINTS_NEXT_STEP] if "batch_hints" in out else []))
        except Exception as exc:                        # noqa: BLE001
            logger.exception("commit_drafts: 写法检查失败(project=%s) —— 存档不受影响", project_id)
            out.pop("draft_checks", None)
            out.pop("batch_hints", None)
            draft_tips = []
            meta["draft_checks"] = {"error": f"{type(exc).__name__}: {exc}"[:200], "elapsed_ms": _ms_since(t0)}

    tips = (([DELIVERY_NEXT_STEP] if "delivery" in out else [])
            + ([DELIVERY_PARTIAL_NEXT_STEP] if (out.get("delivery") or {}).get("scope") == DELIVERY_SCOPE_THIS_CALL else [])
            + ([PLAIN_LAYOUT_NEXT_STEP] if plain_layout else [])
            + ([PLAIN_LAYOUT_COVER_NEXT_STEP] if plain_layout and covers else [])
            + ([VIEW_IN_DELIVERY_NEXT_STEP if "delivery" in out else VIEW_NOTE_NEXT_STEP] if "view" in out else [])
            + ([RULE_CHECKS_NEXT_STEP] if "rule_checks" in out else [])
            + ([RULE_CHECKS_MORE_NEXT_STEP] if "rule_checks_more" in out else [])
            + ([RULE_CHECKS_UNCHECKED_NEXT_STEP] if "rule_checks_unchecked" in out else [])
            + ([RULE_CHECKS_ERROR_NEXT_STEP] if out.get("rule_checks_status") == "error" else [])
            + draft_tips
            + ([COVER_NOT_JUDGED_NEXT_STEP] if covers else []))
    if tips and out.get("next_step"):
        out["next_step"] = out["next_step"] + " " + " ".join(tips)
    return meta


# 定稿放进飞书那一句。项目能导出、凭证也就绪时, 换成下面的 FEISHU_EXPORT_NEXT_STEP_HINT(两句一起出现会互相打架)。
PASTE_TO_FEISHU_STEP = "定稿由用户自己贴进飞书, 发出去之后系统按内容自动对回来, 用户不用再做什么。"
# 念给写手的那一句(2026-12-29, §3.70): 上线三周没有人导出过。原来的提示只写在给模型看的 next_step 里, 协议又叫模型「不问」,
# 写手从头到尾没见过它。为什么要导也要说到: 稿件编号对得准, 效果才算得准。
FEISHU_EXPORT_REMINDER = ("定下来的稿子，跟我说一声「导出到飞书」，我就在排期表里建好行，不用自己贴。"
                          "这样每篇都带着稿件编号，发出去以后才知道哪条帖是哪篇稿写的，哪种写法效果好也才算得准。")
FEISHU_EXPORT_NEXT_STEP_HINT = (f"这个项目能直接导出到飞书。这场对话还没提醒过、也没导出过的话, 在交付稿后面照这句提醒用户一次: "
                                f"「{FEISHU_EXPORT_REMINDER}」只是提醒, 不用等他回答。他说要导出或者点了头才调 export_to_feishu; "
                                "他要自己贴也行, 发出去之后系统按内容对回来。")


def _feishu_export_hint(project: dict) -> str:
    """已配飞书导出目标且线上飞书凭证就绪时，叫模型提醒写手一次可以直接导出、为什么要导；未配 / 读不了一律空串(next_step 一个字不变)。"""
    try:
        from . import feishuexport
        if feishuexport.credentials() is None:
            return ""
        return FEISHU_EXPORT_NEXT_STEP_HINT if feishuexport.target_of(project) is not None else ""
    except Exception:                                   # noqa: BLE001 — 只是提示，绝不冒泡
        return ""


# ── D-232 W5: score_drafts 存稿后并发「通用评分 + 轻量规则检查」 ─────────────────────────
INLINE_RULES_SOFT_DEADLINE_SEC = 6.5
INLINE_RULES_MIN_REMAINING_SEC = 4.0
# D-232 W5 修订(ROC1.0 审查): 只在一波能判完(篇数 ≤ CHECK_RULES_WORKERS)时内联。Jev 单篇约 4.5 秒、check_rules 4 路并发,
# 5 篇起至少两波(约 9 秒), 必然越过 6.5 秒软截止; 到点 cancel_futures 只取消排队的, 在途的 Jev 照样判完计费, 内联结果却整份
# 丢弃, 模型随后单独调 check_rules 再整批付一次。超过一波就不起内联, next_step 照旧让模型单独调(资格条件见 commit_drafts)。
INLINE_RULES_DONE_STEP = ("项目规则已随本次存档一并查完(见 rules_check), 无需再单独调用 check_rules; "
                          "规则检查只是建议, 不拦交付。")


def _has_compiled_rules_for(client, project_id: str, user_id, *, team_id=None) -> bool:
    """D-232 W5: 这个项目当前池子里有没有至少一条已编译规则(check_rules 跑得起来)。只读、**不抛**。

    走 rule_compiles 的 embedded inner join 到 memories(只取一行), 不再多读一遍规则池 / 向量。"""
    try:
        rows = (client.table("rule_compiles")
                      .select("memory_id, memories!inner(project_id, scope, user_id, status, memory_type)")
                      .eq("memories.project_id", project_id).limit(1).execute()).data or []
        return bool(isinstance(rows, list) and rows)
    except Exception:                                   # noqa: BLE001 — 读不到就退回原来的「让模型单独调 check_rules」
        return False


def commit_drafts(client, project_id: str, drafts: list[dict],
                  *, user_id: str | None = None, team_id: str | None = None,
                  flywheel_arm: str | None = None, tactic: str = "",
                  skill_versions: dict | None = None) -> dict:
    """定稿入库: 写指纹(同一事务内重查) + 给坐标销账。

    只收真正定稿的 —— 指纹库脏了(把废稿也记进去)会让后续正常选题被误杀。

    ⚠️ 入库【会再查一次重】。check_drafts 和本调用之间可能有别人先 commit 了
    撞车的稿子(两人各自 check 时看到的是同一份旧指纹集), 那条竞态窗口只能在
    写入的同一个事务里关掉。被判撞车的条目【不入库】, 在返回值的 rejected 里
    列出来, 调用方要让用户重写。

    ── 2026-08-25: 入库的稿子现在**有身份** ────────────────────────────
    真的入了库的那几条会同时建出 ``batches`` / ``items`` / ``versions`` 行,
    返回值带 ``batch_id`` 和 ``version_ids``。在此之前写作台的稿子只有指纹、
    没有 version_id, 于是:

      · 回填(走 items × versions)看不到它们, 欠费期间缺的向量补不回来;
      · 导出的 lineage 没有 version_id 可写, 而 Truth Vault 的
        ``v_model_comparison`` 正是 JOIN 在 ``autowriter.versions.id`` 上 ——
        "写作台写的稿子发出去爆没爆"在数据上根本问不出来。

    ⚠️ 建出来的 item 是 ``pending``、**不盖任何决策戳**。理由见
    ``store.DESKCORE_ITEM_STATUS`` —— 标 approved 会让每条定稿变成一条伪造的
    人工评价灌进 TV 的评估模型。

    ── 2026-09-18: 交付即入库 + 改稿替换 ─────────────────────────────
    协议改成"交付的同一轮里入库, 不等用户说定稿"(近一周 214 个角度只有 20 条
    走到这里, 漏的全是那道人工门)。配套的是改稿: 用户让改某一条时, 新稿会撞上
    它自己旧版的指纹。带 ``replaces_version_id`` 的稿子走替换: 先把旧 item 全部
    版本的指纹摘下来(留副本), 新稿走**同一套**闸和原子写入; 入了库就在旧 item 上
    加一版(version_num+1, best_version_id 指过去); 被拒或半途异常就把指纹原样
    放回。不销角度(旧版已经销过)、不计 unattributed。

    ── 2026-09-24: 入库判定(judge) ───────────────────────────────────────
    真的建成了 versions 行的那几篇, 入库完成、**项目写锁放掉之后**逐篇发给 judge
    (``judge_client``), 结局挂在返回值的 ``judge`` 上, 答案由 judge 写进 TV 账本。
    不拦: ``written`` / ``rejected`` / ``version_ids`` 的口径一个字不变,
    判定失败、超时、没配, 入库照样成功。返回值另带 ``elapsed_ms`` / ``phase_ms``,
    同一份数落进 ``batch_metrics``(meta.mode='deskcore_commit')攒样本。
    覆盖面与位置的理由见 docs/deskcore.md §3.8。

    ── 2026-10-19: 存档 + 参考分(D-120) ─────────────────────────────────
    写手不再"调 commit_drafts": 模型写完自动调 ``score_drafts``(本函数的新入口名), 存档与打分一次做完。
    判定结局不再是影子 —— ``judge.results`` 每篇带 ``score`` / ``fixes``(``draft_score``), 给写手看,
    仍然不拦。人审(review_drafts)和导出(export_drafts)两个工具撤了: 定稿由写手贴进飞书, 发布后
    tv-sync 按内容对回来。

    ``tactic``(2026-10-20): 这场 open_project 传的 tactic, 只给代码查规则的方向闸用(同 build_writing_brief 的判据)。

    ── 2026-10-27: 存档时核对 key 和臂(W-31) ─────────────────────────────
    带了 angle_key 却没销成的, 按 key 再查一次台账, 分出「这个项目台账里没有」(``unknown_angle_keys``; 形状不对的、别的
    项目的牌、哪个台账都没有的, 见 _angle_key_problems)和「已经销给了别的稿子」(``used_angle_keys``), 和 ``unattributed``
    分开数, 哪几篇、哪一种在 ``angle_key_mismatch``, 怎么办在 ``angle_key_warning``; 同一笔记进进程内存, 下一次
    archive_pending 也带上。模型传回的 flywheel_arm 对不上服务端发的时以服务端为准(``flywheel_arm_corrected``), 重启过
    核对不了的另标(``flywheel_arm_unverified``), 见 batch_arm。被拒的按原因计数进 batch_metrics.meta(``_rejection_meta``)。
    docs/deskcore.md §3.12。

    ── 2026-11-02: 外部审计 11-02 ──────────────────────────────────────────
    F05: 稿子自带的 version_id / _source_autowriter_version_id 拿锁之前先按本项目核(_caller_version_problems), 库里没有的、
    别的项目的、不是 UUID 的进 rejected(``gate="version_lookup"``): 不写指纹、不销牌、不算 written。F13: 这场借卡实际给出去
    几条规律(batch_arm 第四项)记进 batch.params 和 batch_metrics.meta 的 ``flywheel_patterns_shown``。
    """
    started = time.monotonic()
    rules_step = ""                                    # D-232 W5: 内联 rules_check 挂上时替换其中的单独调用那一句
    rules_call_step = ""                               # 只替换这一句, 保留 unminted / identity_warning 的提醒
    rules_tactic_note = ""
    rules_unminted_note = ""
    # W-21(10-30): commit 段(入库段)按步计时, 落进 batch_metrics.meta.commit_parts_ms, 不进 phase_ms(那里各段加起来等于
    # total, 测试和查法都靠这一条)。从 started 起一段接一段量, 等锁那段不算(单列在 lock_wait)。
    commit_parts: dict[str, int] = {}
    # 审计 COR-015。项目整行留着: 交付模板(default_params.delivery)就在这一行里, 不再多查一次(10-20)
    project = assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    if not drafts:
        return {"written": 0, "consumed_angles": 0, "rejected": []}
    # 2026-11-12: 标题 / 正文里带着那一行页面链接的先整行拿掉(在核 id、判空正文、算指纹之前: 后面每一步看见的都是同一份字;
    # 只有那一行的正文按空正文拒)
    drafts = _drafts_without_view_note(drafts)
    # 外部审计 11-02 F05: 自带的 version_id 先按本项目及当前写手核, 核不上的这几篇进 rejected(gate=version_lookup), 不写指纹、不销牌。
    # 在拿锁之前: 只读; 查库失败就上抛, 这时什么都没写
    bad_vid = _caller_version_problems(client, project_id, drafts, user_id=user_id)
    _lap(commit_parts, "access", started)
    arm_meta: dict = {}      # 这次入库的臂 + 改稿挂到哪些旧 item, 进 batch_metrics.meta (分析对照组的第二份记录)

    # 全程持项目写锁(codex #84 P1): 替换要先摘旧指纹再查重写入, 两步之间别的 commit /
    # 补录不能插进来。没有替换的普通 commit 也拿 —— 它们正是会在那个窗口里把与旧稿
    # 相同的文字塞进来的一方, 只锁一边等于没锁。
    holder = f"commit:{uuid.uuid4().hex[:8]}"
    lock_asked = time.monotonic()
    with _project_write_lock(client, project_id, holder):
        lock_wait_ms = _ms_since(lock_asked)
        lap = time.monotonic()
        # 正文空的替换稿不摘旧指纹(codex review on aw#126): 它反正要被拒(W-30, 见下), 先摘了的话同批里和旧版
        # 重复的另一篇查重时看不见旧版, 照样入库。
        # version_id 核不上的(F05)也不摘、也不算空正文: 一篇只报一个原因, 先报 id 错了(改了 id 再存才看得到别的)
        empty_idx = {i for i, d in enumerate(drafts) if not str(d.get("body") or "").strip()} - set(bad_vid)
        replace, replace_rejected, stash = _prepare_replacements(
            client, project_id, [{**d, "replaces_version_id": None} if i in empty_idx or i in bad_vid else d
                                 for i, d in enumerate(drafts)],
            user_id=user_id, team_id=team_id)
        lap = _lap(commit_parts, "replace_prep", lap)
        # 整段包在 try 里(而不是拆成子函数): ci.yml 用 inspect.getsource 守着"commit 走 _gate"
        # 和"commit 记 embedding_model"这两条, 拆出去它们就看不见了。
        try:
            titles = [(d.get("title") or "").strip() for d in drafts]
            # ⚠️ embeddings_available() 判的是【客户端对象能不能建起来】(有 key + SDK
            # 装了), 不是调用能不能成功, 而且那个 client 是进程级单例、启动时就缓存了。
            # 所以 key 欠费/被封/配额用尽之后它照样返回 True, 真正失败的是下面这次
            # embed_texts —— 它 catch 住异常返回 None。
            # 这两者必须分开记: configured 为真而 vecs 为空 = 【本该有向量却没拿到】,
            # 那是故障不是"没配"。不区分的话, 欠费那几天入库的稿子会安静地只有确定性
            # 指纹, 查重从此对那批内容有个洞, 不报错、也没人知道。
            #
            # (这里原来还写着"而且补不回来 —— backfill 走 items×versions, WorkBuddy
            #  写的稿子根本不在 autowriter.versions 里"。下面建身份那一步之后不再成立:
            #  这些稿子现在有真的 versions 行, backfill 扫得到。)
            embed_configured = dedup.embeddings_available()
            vecs = (_embed_titles_scoped(titles, project_id=project_id, user_id=user_id, team_id=team_id)
                    if embed_configured else None)
            embed_failed = embed_configured and not vecs
            bodies = [d.get("body") or "" for d in drafts]
            lap = _lap(commit_parts, "embed", lap)

            # ── 入库自带闸(2026-09-17)────────────────────────────────────────
            # 先跑一遍和 check_drafts **同一套**判定, 判 reject 的不进 RPC。理由见
            # _gate 的说明: 闸不该依赖模型记得先调 check_drafts。这里多一次历史比对
            # (一次 RPC), 换来的是"跳过 check 直接 commit"这条路从此进不了重复的稿子。
            # 出错照样上抛 —— 和 check_drafts 一样, 查重挂了不能当作通过。
            # 正文空的不存档(W-30, 10-26): 10-21 / 10-22 HATHERINE 两批 15 篇只有标题、body 是空的, 照样写了指纹、
            # 销了角度、建了 versions —— 判定按 empty_body 跳过, 指纹没有开头哈希和四字串, 查重看不见, 发出去也对不回来。
            # 多半是模型把正文放进了别的字段: 拒掉, 说清收到了哪些字段, 让它当场补上重调。替换稿的旧指纹上面就没摘。
            empty_rejected = {i: _empty_body_reason(drafts[i]) for i in sorted(empty_idx)}
            # 空正文那几篇也不进闸(codex review on aw#126): 本批内互比会拿标题向量把后面同标题的完整稿判成撞上它,
            # 结果两篇都没存。闸只跑其余几篇, 结果下标翻回调用方的; 全是空正文时照旧整批跑(结果反正都被拒掉)。
            gate_idx = ([i for i in range(len(drafts)) if i not in empty_rejected and i not in bad_vid]
                        or list(range(len(drafts))))
            gate = _gate(client, project_id, [titles[i] for i in gate_idx], [bodies[i] for i in gate_idx],
                         [vecs[i] if i < len(vecs) else None for i in gate_idx] if vecs else vecs)
            pre_rejected = {}
            for r in gate["results"]:
                i = gate_idx[r["index"]]
                if (r.get("status") == "reject" and i not in replace_rejected and i not in empty_rejected
                        and i not in bad_vid):
                    pre_rejected[i] = {**r, "index": i}
            survivors = [i for i in range(len(drafts))
                         if i not in pre_rejected and i not in replace_rejected and i not in empty_rejected
                         and i not in bad_vid]
            lap = _lap(commit_parts, "gate", lap)

            # ── 先把 version_id 定下来 ──────────────────────────────────────────
            # 顺序是有讲究的: **先造 id 并写进指纹, 事后才建 versions 行**。
            #
            # 反过来(先建 versions 再写指纹)的话, 被查重判撞车的那几条会留下没有指纹的
            # 孤儿 item —— 它们会出现在审核页、进正例池、被回填扫到, 而对应的稿子其实
            # 根本没有交付。
            #
            # 现在这个顺序的失败模式是另一头: 指纹写进去了、身份没建成, 于是指纹的
            # version_id 指向一个不存在的行。那只是**退回到今天的状态**(lineage 断掉),
            # 查重一点不受影响 —— 而且下面会明说。两个方向的坏, 这个可逆。
            #
            # 调用方已经带了 version_id 的(稿子是 UI 生成的, 库里本来就有那一版)照旧用
            # 它自己的, 不重新造、也不会再建一遍身份。
            minted_ids: dict[int, str] = {}
            for i, d in enumerate(drafts):
                if not d.get("version_id"):
                    minted_ids[i] = str(uuid.uuid4())

            rows = []
            for i in survivors:
                d = drafts[i]
                body = bodies[i]
                emb = vecs[i] if vecs and i < len(vecs) else None
                rows.append({
                    "version_id": d.get("version_id") or minted_ids.get(i),
                    "title": titles[i],
                    "opening": fp.opening_of(body),
                    # RPC 侧按 text 转 vector, 这里给 pgvector 的字面量形式
                    "title_embedding": ("[" + ",".join(repr(float(x)) for x in emb) + "]") if emb else None,
                    "embedding_model": dedup.EMBEDDING_MODEL if emb else None,
                    "opening_hash": fp.opening_hash(body),
                    "ngram_hashes": fp.ngram_hashes(body),
                    "angle_key": d.get("angle_key"),
                })

            # 闸前就判死的那几条: 说清是哪一路信号、撞的是本批内还是历史。
            rejected: list[dict] = [
                {"index": i, "title": titles[i],
                 "collided_with": r.get("collided_with") or "",
                 "collided_scope": r.get("collided_scope") or "",
                 "decided_by": r.get("decided_by"),
                 "reason": r.get("reason") or "入库前判定与已有稿件重复",
                 "gate": "pre_commit"}
                for i, r in sorted(pre_rejected.items())]
            rejected += [{"index": i, "title": titles[i], "collided_with": "", "collided_scope": "",
                          "decided_by": None, "reason": why, "gate": "replace_lookup"}
                         for i, why in sorted(replace_rejected.items())]
            rejected += [{"index": i, "title": titles[i], "collided_with": "", "collided_scope": "",
                          "decided_by": None, "reason": why, "gate": "empty_body"}
                         for i, why in sorted(empty_rejected.items())]
            rejected += [{"index": i, "title": titles[i], "collided_with": "", "collided_scope": "",
                          "decided_by": None, "reason": why, "gate": "version_lookup"}
                         for i, why in sorted(bad_vid.items())]
            rejected.sort(key=lambda r: r["index"])
            # ⚠️ RPC 回的 idx 是**幸存者列表里的下标**, 不是调用方列表的。下面凡是把
            #    idx 翻回调用方视角的地方都要过 survivors[...]。
            if survivors:
                outcome = store.commit_fingerprints_atomic(
                    client, project_id, rows, user_id, fp.NGRAM_JACCARD_HARD,
                    # 阈值只在 fingerprint.py 里定义一处 —— SQL 里的 DEFAULT 只是兜底,
                    # 真正生效的是这里传下去的值。两边写死两份就迟早对不上。(审计 COR-014)
                    contain_hard=fp.NGRAM_CONTAIN_HARD,
                    contain_min_sample=fp.CONTAIN_MIN_SAMPLE)
            else:
                outcome = []          # 全被闸前拦下, 没东西可写, 也别去碰 RPC

            atomic = outcome is not None
            rpc_anomalies = 0
            if atomic:
                written = sum(1 for o in outcome
                              if o.get("status") == COMMIT_STATUS_INSERTED)
                # ⚠️ idx 越界的回执**不许抛**: 指纹这时已经写进去了, 抛出去调用方会重试,
                #    重试会撞上自己刚写的指纹 —— 一次故障变成一句"你的稿子重复了"。
                #    记日志、数出来、报给调用方, 但不中断。(code review 2026-09-17)
                valid = []
                for o in outcome:
                    idx = o.get("idx")
                    if isinstance(idx, int) and 0 <= idx < len(survivors):
                        valid.append(o)
                    else:
                        rpc_anomalies += 1
                        logger.error("commit_drafts: RPC 回执 idx=%r 越界(幸存者 %d 条, "
                                     "project=%s) —— 跳过这一行", idx, len(survivors), project_id)
                outcome = valid
                for o in outcome:
                    if o.get("status") == "rejected":
                        orig = survivors[o["idx"]]
                        rejected.append({
                            "index": orig,
                            "title": titles[orig],
                            "collided_with": o.get("collided_with") or "",
                            "collided_scope": "历史",
                            "reason": o.get("detail") or "与库中已有稿件重复",
                            "gate": "atomic_recheck",
                        })
                rejected.sort(key=lambda r: r["index"])
            else:
                # RPC 不在: 降级直插, 并明确标出这次没有关掉竞态窗口。
                payload = []
                for k, r in enumerate(rows):
                    orig = survivors[k]
                    payload.append({
                        "project_id": project_id, "user_id": user_id,
                        "version_id": r["version_id"], "title": r["title"],
                        "opening": r["opening"],
                        "title_embedding": vecs[orig] if vecs and orig < len(vecs) else None,
                        "embedding_model": r["embedding_model"],
                        "opening_hash": r["opening_hash"],
                        "ngram_hashes": r["ngram_hashes"], "angle_key": r["angle_key"],
                    })
                written = store.write_fingerprints(client, payload)
            lap = _lap(commit_parts, "fingerprints", lap)

            # 只给真的入了库的坐标销账 —— 被拒的那条角度还没产出成稿, 不该占坑。
            inserted_idx = ({survivors[o["idx"]] for o in outcome
                             if o.get("status") == COMMIT_STATUS_INSERTED}
                            if atomic else set(survivors))

            # ── 给真的入了库的那几条建身份 ──────────────────────────────────────
            # 只建 inserted 的: 被判撞车的那几条没有交付, 不该在 items 里留一行。
            # mint_draft_identity 不抛: 指纹已经进库了, 这次 commit 的**主要目的**(让这些
            # 稿子参与以后的查重)已经达成。把整个调用报成失败会让调用方去重试, 而重试会被
            # 自己刚写进去的指纹判成撞车 —— 一次故障变成一句"你的稿子重复了", 现场完全对
            # 不上。它半途失败时会把**已经建成的那部分**连同 error 一起回来。
            # 替换的稿子没入库(闸前被拒 / 原子重查撞车): 旧指纹放回去, 旧稿照旧参与查重。
            _restore_stash(client, stash, [i for i in replace if i not in inserted_idx])
            lap = _lap(commit_parts, "restore", lap)

            # 替换成功的: 不建新 item, 在旧 item 上加一版。半途失败与建身份同一口径 ——
            # 指纹已进库, 主要目的达成, 不抛, 说清哪几条没接上。
            replaced_ok: dict[int, str] = {}
            replace_error: str | None = None
            for i in sorted(inserted_idx):
                if i not in replace:
                    continue
                ctx = replace[i]
                try:
                    store.add_version_to_item(
                        client, ctx["item_id"], version_id=minted_ids[i],
                        version_num=ctx["next_version_num"], title=titles[i], body=bodies[i],
                        keywords=drafts[i].get("keywords") or [])
                    store.point_item_at_version(
                        client, ctx["item_id"], minted_ids[i],
                        reset_decision=(ctx.get("status") or "pending") != "pending")
                    replaced_ok[i] = ctx["item_id"]
                except Exception as exc:                    # noqa: BLE001
                    logger.exception("commit_drafts: 替换旧版失败(index=%d, item=%s)", i, ctx["item_id"])
                    # 若版本行没落地，同步时无法从 versions 找到它。只在失败路径
                    # 建立关联，交付文本和原有 best 指针都不改。此处仍持项目写锁。
                    try:
                        item = ctx["item_id"]
                        batch = store.batch_ids_of_items(client, [item])[item]
                        store.merge_batch_params(client, batch, {f"revision_gap:{item}": minted_ids[i]})
                    except Exception:
                        logger.exception("commit_drafts: 改稿指纹关联未保存 (item=%s)", ctx["item_id"])
                    replace_error = replace_error or f"{type(exc).__name__}: {exc}"
            # 改稿重存时要把原来那一整批拼回来(2026-10-30): 新的那一版的话题 / 评论 / 方向并进旧 batch 记的那一份。在锁里做
            # (读-并-写), 不抛
            # 2026-11-12: 每个项目都记(原来只在有交付模板时记), 见 DELIVERY_PARTS_KEY 上面那段。顺手拿回旧 item 各在哪个
            # batch: 排好版的页面的链接要带上它们(_view_batches)
            revised_batch_of: dict[str, str] = {}
            kept_covers: dict[int, str] = {}            # 没有模板的改稿没传、沿用上一版的封面文案(§3.48), 下面回包要看见
            if replaced_ok:
                revised_batch_of = _record_revised_parts(
                    client, project_id, replaced_ok, drafts, minted_ids,
                    inherit_from=(None if _has_delivery_template(project)
                                  else {i: replace[i]["old_version_id"] for i in replaced_ok}),
                    kept_covers=kept_covers)
            lap = _lap(commit_parts, "replace_versions", lap)

            minted = {"batch_id": None, "versions": {}, "error": None}
            to_mint = [
                {"version_id": minted_ids[i], "title": titles[i],
                 "body": drafts[i].get("body") or "",
                 "keywords": drafts[i].get("keywords") or []}
                for i in sorted(inserted_idx) if i in minted_ids and i not in replace
            ]
            # 这批落在哪个飞轮臂 (docs/28 §7.4): 这场写作借卡时定下的那个, 对照组靠它圈出来
            arm, arm_source, arm_check, patterns_shown = batch_arm(project_id, user_id, from_brief=flywheel_arm)
            # 这一场看到了哪几张卡、哪几条规律(2026-11-15, 见 _lesson_exposure 那段): 只进新建的 batch 的 params
            # (null = 不知道; 改稿挂的旧 batch 不动, 那一批记的还是它自己那一场的)。不进 batch_metrics(那里只有数)。
            exposure = lesson_exposure(project_id, user_id)
            # 模型传回的臂认得出、却没被采用 = 服务端没给过这场这个臂 (corrected), 或者重启过核对不了 (unverified):
            # 都记服务端最近一次借卡的臂 (W-31, 见 batch_arm)。传回的那个留一份(batch.params + batch_metrics.meta),
            # 核对不了的另标 flywheel_arm_unverified, 分析对照组时剔掉; 回包里也说一句。改稿挂的旧 batch 同样标上
            # (codex review on aw#130: 旧 batch 正好是记下的那个臂时比不出 mixed, 可改稿可能是在另一个臂下写的)。
            # 没传臂、按入库时重算的 (recomputed) 也是猜的: 新 batch 靠 flywheel_arm_source 剔, 旧 batch 的来源是它
            # 自己的, 一样标 unverified。
            arm_reported = flywheel_arm if arm_check else None
            arm_flags = {**({"flywheel_arm_reported": arm_reported} if arm_reported else {}),
                         **({"flywheel_arm_unverified": True} if arm_check == "unverified" else {})}
            unmarked = _mark_mixed_arm_batches(
                client, list(replaced_ok.values()), arm,
                unverified=arm_check == "unverified" or arm_source == "recomputed") if replaced_ok else []
            # 外部审计 11-02 F13: 分到的臂之外, 记这场借卡实际给出去几条规律(batch_arm 第四项; None = 服务端不知道)。
            # batch.params 和 batch_metrics.meta 各一份, 同 flywheel_arm
            arm_meta = {"flywheel_arm": arm, "flywheel_arm_source": arm_source, **arm_flags,
                        "flywheel_patterns_shown": patterns_shown,
                        "revised_item_ids": sorted(set(replaced_ok.values())),
                        "arm_mixed_unmarked_item_ids": unmarked}
            lap = _lap(commit_parts, "arm", lap)
            if to_mint:
                # 这一批的顺序和每篇的话题 / 评论 / 方向跟着 batch 一起记下(DELIVERY_PARTS_KEY): 以后改其中几篇时服务端能把
                # 整批拼回来, 排好版的页面也照这个顺序排。和建 batch 是同一次写, 不多一次请求。记不下来(_delivery_fields 抛了)
                # 就不带这一份 —— 建 batch 不许因为它失败
                try:
                    parts = {DELIVERY_PARTS_KEY: {"order": [e["version_id"] for e in to_mint],
                                                  "parts": {minted_ids[i]: _delivery_fields(drafts[i])
                                                            for i in sorted(inserted_idx)
                                                            if i in minted_ids and i not in replace}}}
                except Exception:                           # noqa: BLE001
                    logger.warning("commit_drafts: 这一批的顺序 / 话题 / 评论 / 方向没记下来(project=%s), batch 照建",
                                   project_id, exc_info=True)
                    parts = {}
                minted = store.mint_draft_identity(
                    client, project_id, str(user_id), "", to_mint,
                    batch_params={"source": "deskcore", "flywheel_arm": arm, "flywheel_arm_source": arm_source,
                                  "flywheel_patterns_shown": patterns_shown,
                                  LESSON_EXPOSURE_KEY: exposure, **arm_flags, **parts})
            identity_error = minted.get("error")
            lap = _lap(commit_parts, "mint", lap)

            consumed = 0
            attempted = 0
            unminted_angles = 0      # 身份没建成、所以**没销账**的角度(见下面那段)
            missed_keys: dict[int, str] = {}     # 送去销账却没销成的: 下标 → key(W-31, 下面分清是不是 key 本身错了)
            # 销成了的: 下标 → 销的那一行卡上标的贴型(没标是 None)。consume_angles 销账时一并回的, 查规则就用它, 不再按版本读一次
            consumed_layers: dict[int, str | None] = {}
            to_consume: list[dict] = []
            for i, d in enumerate(drafts):
                if i not in inserted_idx or i in replace:   # 替换: 旧版入库时已经销过
                    continue
                key = d.get("angle_key")
                if not key:
                    continue
                # 台账销账用**真的** version_id。以前这里塞的是一个按 angle_key 哈希出来的
                # 假 UUID(见上面删掉的 _placeholder_version_id) —— consumed_version_id 非
                # NULL 就够避重用了, 但那个 id 指不到任何一行, 没法回答"这个角度产出的那篇
                # 后来怎么样了"。
                vid = d.get("version_id") or minted_ids[i]
                # 身份没建成的那几条(mint 半途失败)**不销账**(TV 审计 2026-10-08 B-20)。
                # 销了的话 consumed_version_id 指向一个不存在的 versions 行 —— 和当年的
                # 假 UUID 一模一样: 台账说"这个角度产出了一篇", 而那一篇谁也找不到, 回填 /
                # 导出 / v_model_comparison 全 JOIN 不到。留着不销, 这个坐标下一批还能被
                # 抽到、重写一次 —— 这次的指纹已经入库, 同题重写会被闸挡下来并说清楚, 那是
                # 看得见的; 悬空的 id 是看不见的。调用方自带 version_id 的不受影响。
                if not d.get("version_id") and vid not in (minted.get("versions") or {}):
                    unminted_angles += 1
                    continue
                attempted += 1
                to_consume.append({"idx": i, "angle_key": key, "version_id": vid})
            if to_consume:
                # user_id 传下去: 同一坐标占坑过期后会被重新发牌, 台账里可能有两条
                # 未消耗行, 销账要销自己那一条(codex review on #86)。
                for receipt in store.consume_angles(client, project_id, to_consume, user_id=user_id):
                    i = int(receipt["idx"])
                    if receipt.get("consumed"):
                        consumed += 1
                        consumed_layers[i] = receipt.get("layer")
                    else:
                        missed_keys[i] = str(drafts[i].get("angle_key"))
            lap = _lap(commit_parts, "consume", lap)

            # W-38: 存了档的稿子, 同样文字的查重底稿记成已转正 —— 它有版本了, 发出去以后主索引对得上, 底稿不用再等飞书。
            # 改稿替换真挂上了旧 item 的也算(codex on aw#132): 底稿留着, 这一版之后又被替换掉、主索引对不上它的时候, 会被另转一份
            _supersede_snapshots(client, project_id, drafts,
                                 {i: minted_ids[i] for i in sorted(inserted_idx)
                                  if i in replaced_ok
                                  or (i not in replace and minted_ids.get(i) in (minted.get("versions") or {}))})
            lap = _lap(commit_parts, "snapshots", lap)

            # 带了 key 却没销成的, 分清是不是 key 本身的问题(W-31, 10-26 SPX: 19 篇带的 key 一条都不在台账里,
            # 回包只说「销账少了」, 写手那边的 AI 不知道 key 是错的, 20 张牌一天后回了池子)。只在有没销成的时候多查一次。
            key_problems, keys_classified = _angle_key_problems(client, project_id, missed_keys, user_id=user_id)
            key_problem_n: dict[str, int] = {}
            for kp in key_problems:
                key_problem_n[kp["problem"]] = key_problem_n.get(kp["problem"], 0) + 1
            unknown_keys = sum(key_problem_n.get(c, 0) for c in ANGLE_KEY_ABSENT)
            used_keys = key_problem_n.get(store.ANGLE_KEY_USED, 0)
            _note_angle_key_misses(project_id, user_id, key_problems)    # 下一次 archive_pending 也带上
            lap = _lap(commit_parts, "key_check", lap)

            # 入了库却没带 angle_key 的: 台账没法给它们销账, 同一个故事下一批还可能被
            # 抽到 —— 而那种重复(同题重写)指纹闸抓不到。TUGE 09-10 的 66 条里 49 条是
            # 这么进来的, 当天四个标题各入库两次。RPC 对空 angle_key 一声不吭地照收,
            # 所以只能在这里数出来说给调用方听。
            unattributed = sum(1 for i in inserted_idx
                               if i not in replace and not drafts[i].get("angle_key"))
            minted_ok = [minted_ids[i] for i in sorted(inserted_idx)
                         if i not in replace and minted_ids.get(i) in minted.get("versions", {})]
            out = {"written": written, "consumed_angles": consumed,
                   "unattributed": unattributed,
                   # 带了 angle_key、台账却对不上的(W-31): 这个项目的台账里没有这个 key(编的 / 别的项目的牌 / 台账
                   # 没写进去, 见 _angle_key_problems) / 这个 key 已经销给了别的稿子。和 unattributed(没带 key)分开数,
                   # 哪几篇、哪一种在 angle_key_mismatch 里
                   "unknown_angle_keys": unknown_keys, "used_angle_keys": used_keys,
                   "embedded": bool(vecs), "rejected": rejected,
                   "atomic_recheck": atomic,
                   "gate_summary": gate["summary"],
                   "embedding_model": dedup.EMBEDDING_MODEL if vecs else None,
                   # 这次建出来的身份。导出要用 version_id, 所以直接回给调用方 ——
                   # 不然它得再查一次才知道自己刚提交的稿子叫什么。
                   #
                   # ⚠️ 只报**真的建出了行**的那些(拿 minted["versions"] 过一遍),
                   #    不是"我本来打算用这些 id"。建失败时报出去的 id 会让调用方拿它
                   #    去导出, 而 TV 那边 JOIN 不到任何东西 —— 那比不报更坏。
                   "batch_id": minted.get("batch_id"),
                   # 按调用方的下标顺序: 协议让调用方按位置留下 version_id 以便日后改稿,
                   # 替换稿和新稿混在一批时不能把替换的都排到后面(codex #84 P2)。
                   "version_ids": [minted_ids[i] for i in sorted(inserted_idx)
                                   if (i in replaced_ok) or (minted_ids.get(i) in minted_ok)],
                   # 改稿替换的: 同一个 item 升了一版。version_ids 里也有新 id(导出用)。
                   "replaced": [{"index": i, "item_id": replaced_ok[i],
                                 "old_version_id": replace[i]["old_version_id"],
                                 "version_id": minted_ids[i]} for i in sorted(replaced_ok)]}
            if arm_meta.get("arm_mixed_unmarked_item_ids"):
                # 机器可读: 这几条改稿的旧 batch 没能标上 flywheel_arm_mixed / flywheel_arm_unverified, 分析对照组时要剔掉
                # (同一份也进 batch_metrics)
                out["flywheel_arm_warning"] = {"code": "arm_mixed_unmarked", "arm": arm_meta["flywheel_arm"],
                                               "item_ids": arm_meta["arm_mixed_unmarked_item_ids"]}
            if arm_check == "corrected":
                out["flywheel_arm_corrected"] = {
                    "reported": arm_reported, "recorded": arm,
                    "note": (f"你传回的 flywheel_arm 是 {arm_reported}, 但这场借卡时服务端分的是 {arm}"
                             + ("(没有给已验证规律)" if arm == "explore" else "")
                             + f", 这批按 {arm} 记。以后原样传回 open_project / borrow_lessons 返回里的 flywheel_arm, "
                               "不要自己填。")}
            elif arm_check == "unverified":
                # 重启过: 传回的可能是对的, 不能说「服务端分的是 X」(W-31 复审)。只说明这批怎么记的, 不叫模型改什么
                out["flywheel_arm_unverified"] = {
                    "reported": arm_reported, "recorded": arm,
                    "note": (f"服务端中途重启过, 核对不了这场借卡时分的是不是你传回的 {arm_reported}; 这批先按服务端重启后"
                             f"最近一次借卡的 {arm} 记, 标了 flywheel_arm_unverified, 分析对照组时会剔掉。你这边不用改, "
                             "照旧原样传回 open_project / borrow_lessons 返回里的 flywheel_arm。")}
            if key_problems:
                out["angle_key_mismatch"] = key_problems
            # ── 下面这几句 *_warning 是念给写手的(2026-10-30 发布收尾): 只说发生了什么、要不要重来; 异常原文、表名、
            #    补救命令一律进日志, 写手手里没有任何一步能补这些。
            if replace_error:
                missed = [i for i in sorted(inserted_idx) if i in replace and i not in replaced_ok]
                logger.warning("commit_drafts: %d 条替换稿的新指纹入了库, 但没能挂到旧稿上(%s), 下标 %s; 旧稿的 "
                               "best_version_id 还指着旧版 (project=%s)", len(missed), replace_error, missed, project_id)
                out["replace_warning"] = (
                    f"{len(missed)} 条改稿存进去了、查重照常, 但没能挂到旧稿上(第 {missed} 条)。"
                    "已记下, 不用重存, 不用你做什么。")
            if identity_error:
                # 说清楚**丢的是哪几条**: 查重没事, 断的是"发出去之后能不能归因回来"。
                # ⚠️ 报的是**实际没建成的条数**, 不是 len(to_mint) —— 半途失败时前面几条
                #    是真建成了的, 说"全都没建成"会让人去重做已经做完的事。
                done = len(minted_ok)
                logger.warning("commit_drafts: %d 条指纹都入了库, 只有 %d 条建成了 items/versions (batch=%s, "
                               "project=%s): %s —— 没建成的发出去之后 tv-sync 对不回这一版、只会当新稿补录; "
                               "带角度没销账的 %d 条", len(to_mint), done, out.get("batch_id"), project_id,
                               identity_error, unminted_angles)
                out["identity_warning"] = (
                    f"{len(to_mint)} 条稿子都存进了查重库, 但只有 {done} 条建成了底稿。查重不受影响; "
                    f"没建成的那 {len(to_mint) - done} 条不在 version_ids 里, 发出去以后写作台认不回这一版"
                    "(参考分、改动对照接不上)。"
                    + (f"已建成的那 {done} 条(batch {out['batch_id']})不受影响。" if done else "")
                    + (f"没建成的里 {unminted_angles} 条带着角度, 这几张牌**没销账**, 下一批可能还会抽到。"
                       if unminted_angles else "")
                    + "已记下, 不用重写, 不用你做什么。")
            if embed_failed and written:
                # 配了 embedding 却没拿到向量 = 故障(欠费/配额/网络), 不是"没配"。
                # 必须当场说, 让人决定是先修 key 再 commit, 还是接受这批只有确定性指纹。
                # (2026-08-25 起这几行**补得回来**了 —— 稿子有了 versions 行, backfill
                #  和 reembed 都扫得到。reembed 更直接, 指路只进日志: 那是工程侧的事, 写手做不了。)
                logger.warning("commit_drafts: 配了 embedding 但本次取向量失败, %d 条没有标题向量入库 (project=%s) "
                               "—— 常见原因是 key 欠费/配额用尽/网络不通; 修好之后跑 "
                               "`python -m deskcore.cli reembed --project %s` 补齐", written, project_id, project_id)
                out["embedding_warning"] = (
                    f"这次存档时标题向量没算出来, {written} 条暂时只参与开头和正文重合的查重"
                    "(同角度换说法的标题比不出来)。已记下, 交付照常, 不用你做什么。")
            other_missed = attempted - consumed - len(key_problems)
            if attempted and other_missed > 0:
                # consume_angle 现在会在"台账里根本没这一行"时返回 False(见 store 里的
                # 说明)。差额必须说出来 —— 这些坐标下一批还会被抽到, 悄悄少算等于
                # 避重失效了却没人知道。key 本身对不上的那几篇另报(angle_key_warning, W-31), 这里只剩其余的:
                # 台账里有这一行、这次没销成(查询 / 写台账出错, 或者被并发抢先), 或者没查清是哪一种。
                out["angle_ledger_warning"] = (
                    f"{other_missed}/{attempted} 个坐标没能在台账上销账("
                    + ("台账里有这一行, 是查台账或写台账时出了错、或者被并发抢先" if keys_classified
                       else "没查清是 key 对不上台账、还是写台账时出了错")
                    + ")。这些坐标下一批可能被重复抽到; 已记下, 不用你做什么。")
            if rpc_anomalies:
                out["rpc_anomalies"] = rpc_anomalies
                out["rpc_warning"] = (
                    f"存档回执里有 {rpc_anomalies} 行对不上号, 已跳过并记下: 这几条可能已经存进去了, "
                    "但底稿 / 销账没做。别重试 —— 重试会撞上刚存进去的这几条。")
            if unattributed or key_problems:
                # 只报个数没用 —— 这正是简报那段 angle_debt 踩过的:
                # 新开一场对话时上一次 draw_angles 的返回早就不在上下文里, 只说
                # "你有 N 条没带坐标"等于让模型去补一个它不知道是什么的东西,
                # 它只能忽略、或者再抽一批(codex review on #86)。所以把【这个人
                # 当前还挂着的坐标】一并回去。
                #
                # 2026-09-21 实查生产库: HATHERINE痘痘贴 9-14/9-15 抽了 24 张牌,
                # 9-21 04:01 另一场会话一次 commit 了 7 篇、一个坐标没带 —— 那场
                # 会话当天【一次 draw_angles 都没调】, 手里根本没有坐标可带。简报
                # 里的 angle_debt 那会儿已经上线了, 但"看到这个数该怎么办"写在
                # SKILL.md 里, 得靠客户端重新导入 skill 才生效。这一段【不依赖
                # skill】: 交闸这一刻服务端自己把坐标摆出来。
                #
                # ⚠️ 必须在销账【之后】查 —— 这一批刚销掉的不该再报成欠账。
                # ⚠️ 失败绝不许冒泡。指纹这时已经写进去了, 抛出去调用方会重试,
                #    重试会撞上自己刚写的指纹 —— 一句提醒把一次成功的入库变成
                #    "你的稿子重复了"。同 rpc_anomalies / identity_error 的纪律。
                # W-38 上线之前抽的不算(ANGLE_DEBT_SINCE, 同简报): 那些多半写完发出去了, 叫模型「按它们写」会再写一遍。
                # 2026-10-30 复审: 和简报同一个口径 —— 一小时以内抽的不算(ANGLE_DEBT_MIN_AGE: 一个团队共用一个身份, 那多半是
                # 队友正在写的牌), 查重时带过的不算(_checked_angle_keys: 稿子已经写出来了); 那句话也照简报的写法改了(见下)。
                lap = _lap(commit_parts, "other", lap)       # 拼回包、提示语(纯代码)
                try:
                    debt = store.angle_debt(client, project_id, user_id,
                                            ANGLE_DEBT_DAYS, since=ANGLE_DEBT_SINCE, until=_angle_debt_until(),
                                            exclude_keys=_checked_angle_keys(client, project_id, user_id,
                                                                             ANGLE_DEBT_DAYS))
                except Exception:
                    logger.exception("angle debt lookup after commit failed "
                                     "(project=%s)", project_id)
                    debt = None
                lap = _lap(commit_parts, "angle_debt", lap)
                tail = key_tail = ""
                if debt and debt["unconsumed"]:
                    out["angle_debt"] = debt
                    shown = debt.get("angles") or []
                    more = debt["unconsumed"] - len(shown)
                    listed = (f"(angle_debt.angles 里列了 {len(shown)} 个"
                              + (f", 还有 {more} 个没列" if more > 0 else "")
                              + ")" if shown else "")
                    # 2026-10-30 复审: 照简报那句(_angle_debt_note)的写法 —— 说「这个项目」不说「你」(一个团队共用一个身份),
                    # 不再叫「别再抽一批新的」(用户点了题目就照用户的写), 只说对得上时优先按它们写、查重时带上 key。
                    tail = (
                        f"这个项目近 {debt['since_days']} 天发牌分到的坐标里, 还有 "
                        f"{debt['unconsumed']} 个没有对应的稿子" + listed
                        + "; 一小时以内刚发的多半有人正在写, 不在里面。用户接下来要写的对得上, 就优先按这些坐标写, "
                        "查重时带上它的 angle_key; 用户点了具体题目, 照用户的写。")
                    # key 对不上的那几篇其实写了、存了: 它们的牌还挂在这里面, 叫模型「按它们写」会把同一个角度再写一遍。
                    # 这一场刚抽的牌(一小时以内)不在这里面: 还没存的稿子照 draw_angles 回包里分给它的 key 带。
                    key_tail = (f"这个项目近 {debt['since_days']} 天还挂着 {debt['unconsumed']} 个没销账的坐标"
                                + listed + ": 已经存了的那几篇别按这些坐标再写一遍。")
                if unattributed:
                    # 同一批里还有 key 对不上的: 挂着的牌里有几张其实刚写完存了, 这里再说「下一批按它们写」就和
                    # angle_key_warning 打架、把同一个角度写两遍(W-31 复审)。那种时候挂着的牌只在 angle_key_warning 里说
                    out["unattributed_warning"] = (
                        f"{unattributed}/{written} 条入库的稿子没带 angle_key, 台账无法给它们"
                        "销账 —— 这些角度下一批还会被抽到, 同一个故事会被讲第二遍, 而那种"
                        "重复查重闸抓不到。成批写的稿子每条都要带 draw_angles 分给它的 "
                        "angle_key。" + ("" if key_problems else tail))
                if key_problems:
                    # W-31: 只说「销账少了几个」模型不知道是自己的 key 错了(10-26 SPX 5 批都这样存下去)。
                    # 说清是哪几篇、错在哪、下一篇怎么带; 已经存了的不用重存(没有改 key 的路, 重存只会多一版)。
                    # 「自己编的、缩写的或抄错了」只对形状不对的说: 形状对的不是编的(W-31 复审)
                    n = key_problem_n
                    parts = []
                    if n.get(store.ANGLE_KEY_UNKNOWN):
                        parts.append(f"{n[store.ANGLE_KEY_UNKNOWN]} 篇带的 angle_key 在这个项目的台账里根本没有(draw_angles "
                                     f"发的 key 都是 {fp.ANGLE_KEY_HEX_LEN} 位十六进制串, 这几个是自己编的、缩写的或抄错了)")
                    if n.get(store.ANGLE_KEY_OTHER_PROJECT):
                        parts.append(f"{n[store.ANGLE_KEY_OTHER_PROJECT]} 篇带的 angle_key 是你在别的项目抽的牌(哪个项目见 "
                                     "angle_key_mismatch 里的 project_id): 稿子是不是存错了项目? 跟用户确认 —— 那几张牌在"
                                     "那个项目里还挂着")
                    if n.get(store.ANGLE_KEY_NOT_IN_LEDGER):
                        parts.append(f"{n[store.ANGLE_KEY_NOT_IN_LEDGER]} 篇带的 angle_key 形状是对的({fp.ANGLE_KEY_HEX_LEN} "
                                     "位十六进制), 但台账里没有这一行: 多半是发牌时台账没写进去, 不是你编的或抄错的")
                    if used_keys:
                        parts.append(f"{used_keys} 篇带的 angle_key 已经销给了别的稿子(一个 key 只能给一篇, 同一批里两篇"
                                     "带了同一个 key 也是这样)")
                    out["angle_key_warning"] = (
                        "; ".join(parts) + f"。这 {len(key_problems)} 篇已经存档、查重照常, 但角度没销账(哪几篇见 "
                        "angle_key_mismatch), 同一个角度之后还可能被抽到; 已经存了的这几篇不用重存。"
                        + ("接下来存档时每篇的 angle_key 照 draw_angles 返回里分给它的那个原样复制, 不要自己编号、缩写或改写。"
                           if n.get(store.ANGLE_KEY_UNKNOWN) or used_keys else "")
                        + key_tail)
            if rejected:
                pre = sum(1 for r in rejected if r.get("gate") == "pre_commit")
                race = sum(1 for r in rejected if r.get("gate") == "atomic_recheck")
                bad_ref = sum(1 for r in rejected if r.get("gate") == "replace_lookup")
                bad_own = sum(1 for r in rejected if r.get("gate") == "version_lookup")
                parts = []
                if pre:
                    parts.append(f"{pre} 条在入库前的判定里就被拦下(和 check_drafts 同一套"
                                 "闸 —— 说明这几条没过 check, 或者 check 之后又改回去了)")
                if race:
                    parts.append(f"{race} 条在写入时被拦下(你查重之后、存档之前, 有人"
                                 "先存了撞车的稿子)")
                tail = ""
                if pre or race:
                    # 2026-10-30 发布收尾: 原来这里是「不能当作已交付」—— 可协议允许写手看过撞的是哪一条之后坚持要用, 模型夹在中间
                    # 两头为难, 写手听到的是「不许交」。拒绝本身不变(没存档、没销牌); 写手坚持就原样交, 只说清后果, 一句话。
                    # 2026-10-30 复审: 跟写手只说一句「不会进历史稿」; 牌没销账是台账的事, 写手做不了什么, 只留给模型知道。
                    tail = ("。这几条没有存档, 要重写后重新走 check_drafts; 用户看过撞的是哪一条还是坚持要用, 就原样交给他, "
                            "用一句话告诉他这篇不会存进写作台的历史稿(分给它的牌也没销账 —— 那是你这边的事, 不用跟用户提)")
                if bad_ref:
                    # 这不是撞车, 是 replaces_version_id 给错了: 让人重写只会再错一次
                    # (codex #84 P2)。
                    parts.append(f"{bad_ref} 条的 replaces_version_id 对不上(不是 UUID / 不是本"
                                 "项目的版本 / 和 version_id 同时带了 / 同一篇替换两次) —— 稿子"
                                 "本身没问题, 改对 id 再提交一次, 不用重写")
                if bad_own:
                    # F05: 同 bad_ref, 不是撞车, 是 id 带错了; 没存档、没销牌
                    parts.append(f"{bad_own} 条带的 version_id 不是本项目里的版本(不是 UUID / 库里没有 / 别的项目的) "
                                 "—— 没存档、没销牌。稿子本身没问题: 新稿去掉 version_id, 改稿换成 replaces_version_id, "
                                 "再提交一次, 不用重写")
                out["note"] = "; ".join(parts) + tail + "。"
            if not atomic:
                logger.warning("commit_drafts: 本次入库没有做原子重查(deskcore_commit_fingerprints RPC 不存在, "
                               "migrations/001 可能没跑, project=%s)", project_id)
                out["warning"] = ("这次存档没做并发重查: 队友同时存档时, 可能有撞车的稿子一起存进去。"
                                  "已记下, 不用你做什么。")
            # 存档之后的下一步写进返回值(D-120: 人审和导出两个工具已经撤了, 模型最容易犯的错变成"让用户导出 / 等用户
            # 说定稿")。只在真存进去了时说(codex review on #94, P2 同一个理由): written=0 时没有版本可说。
            if out.get("written"):
                # check_rules(2026-10-20, D-121)是存档之后唯一还要调的一步: 按编译好的规则逐篇查, 只作建议。
                # 只查新稿(2026-10-20 复审): 带 replaces_version_id 改过重存的, 协议 5a 和 check_rules 自己都说「改一轮就够,
                # 不用再调」—— 这里再叫它调一次, 最新的那句话就成了「再查」, 多花一轮 Jev 的钱, 还会改 → 查 → 改地转下去。
                # 改稿那几版由存档之后的后台复查补上(AU-F07, _revision_rule_recheck): 结果只进 batch_metrics, 不叫模型再查再改。
                replaced_new = {r["version_id"] for r in out["replaced"]}
                out["check_rules_version_ids"] = [v for v in out["version_ids"] if v not in replaced_new]
                # 底稿没建成的新稿(identity_warning)没有版本行, check_rules 查不了(独立复审 on aw E: 原来 version_ids 一空就说
                # 「都是改过重存的」, 新稿一篇都没查、写手还被告知不用查)
                unminted = len(to_mint) - len(minted_ok)
                unminted_step = (f"另有 {unminted} 篇新稿底稿没建成(见 identity_warning), check_rules 查不了它们, "
                                 "不能说这几篇守住了规则。" if unminted else "")
                if not out["check_rules_version_ids"] and unminted:
                    rules_step = unminted_step
                elif not out["check_rules_version_ids"]:
                    rules_step = ("这几篇都是改过重存的(带 replaces_version_id), 不用再调 check_rules。")
                elif replaced_new:
                    rules_call_step = ("然后调一次 check_rules, 只传 check_rules_version_ids(这批里的新稿)按项目规则逐篇查, "
                                       "只作建议; 带 replaces_version_id 改过重存的那几篇不用再查。")
                    rules_step = rules_call_step
                else:
                    rules_call_step = ("然后调一次 check_rules(传 check_rules_version_ids, 就是这批的 version_ids)按项目规则"
                                       "逐篇查, 只作建议。")
                    rules_step = rules_call_step
                if out["check_rules_version_ids"] and unminted:
                    rules_unminted_note = unminted_step
                    rules_step += unminted_step                      # 建成了的照查, 没建成的那几篇说清没查
                if out["check_rules_version_ids"] and (tactic or "").strip():
                    # 方向闸同一个判据(项目名 + tactic): 不带的话 check_rules 只按项目名判, 简报挡掉的规则又查一遍
                    rules_tactic_note = "调 check_rules 时 tactic 也照这次传给 score_drafts 的原样带上。"
                    rules_step += rules_tactic_note
                if len(out["check_rules_version_ids"]) > CHECK_RULES_MAX_VERSIONS:
                    # 一批不限篇数, check_rules 一次只查这么多(2026-10-20 第二轮复审: 原来超了整次报错, 写手照协议说没查成)
                    rules_step += (f"这批新稿 {len(out['check_rules_version_ids'])} 篇, check_rules 一次查 "
                                   f"{CHECK_RULES_MAX_VERSIONS} 篇: 照样整串传, 没查到的它放在返回的 remaining_version_ids "
                                   "里, 照它的 next_step 接着调。")
                # 参考分那句(哪几篇要说、其余一句「合规检查都过了」)要看判定结果, 判定在锁外才跑 —— 跑完由 _with_score_report
                # 接在 ARCHIVED_STEP_HEAD 后面(2026-10-30 发布收尾; 原来这里是「把每篇的 score 和 fixes 照实告诉用户」)。
                out["next_step"] = (ARCHIVED_STEP_HEAD
                                    + rules_step +
                                    "用户要改哪篇: 改完那篇带 replaces_version_id 先过 check_drafts, 再调 score_drafts。"
                                    + PASTE_TO_FEISHU_STEP)
            # ⚠️ 这里原来是 `return out`。改成落到 with 块外面去, 是为了让下面的入库判定
            #    【不在】项目写锁里、也【不在】这个 try 里(设计审查 2026-09-23 §5):
            #    · 在 try 里: 判定一抛, 下面的 except 会把已替换稿的旧指纹无条件放回 ——
            #      新旧两版指纹并存, 下一版判自己撞车; 再 raise 出去, 调用方重试又撞上
            #      自己刚写的指纹。一次增强项的故障变成一句"你的稿子重复了"。
            #    · 在锁里: 就算自己包了 try, 多等的 8 秒也全算进同项目其它 commit / 补录
            #      的 90 秒等锁预算。
        except Exception:
            # 指纹已经摘了、稿子却没入库: 放回去, 否则旧稿从此不参与查重(而且没人知道)。
            _restore_stash(client, stash, list(stash))
            raise
    # 各段可加: lock_wait + commit + delivery_rules + judge + project_isolation ≈ total
    commit_ms = _ms_since(started) - lock_wait_ms
    # commit 段剩下的(拼回包、提示语、放锁)记进 other, 各步加起来 = commit(W-21)。毫秒取整各自截断, 差几毫秒算进 other
    commit_parts["other"] = max(0, commit_parts.get("other", 0)
                                + commit_ms - sum(commit_parts.values()))

    # ── 交付版式 + 代码查规则(2026-10-20): 锁外、恢复指纹的 try 外, 同下面的判定 ──────────────────
    # 都是纯代码(模板在项目行里, 规则多一次很小的查询), 放在判定前面: 判定的截止按"已用时间"算, 这一步多花的
    # 几十毫秒从判定里扣, 不会把整次回包推过客户端的容忍。只拼 / 只查存进去了的那几篇, 被闸拒掉的要重写。
    # 单记一段 delivery_rules(codex review on aw#115): 规则那次查询是翻页读的, 库慢的时候不是几十毫秒; 不单记的话
    # 这段时间哪一段都不算, 判定被扣掉的那截预算也查不出是谁花的。
    post_started = time.monotonic()
    # 贴型(2026-11-03): 每篇找台账里那张卡标的贴型, 查规则(带方向的跟着贴型走)和下面判定的提示都用它。查不到 / 没标就是 {}:
    # 和原来一字不差。销账在上面锁里已经做完了: 销成了牌的新稿用销的那一行的贴型(销账时一并拿回来的, 不再读), 改稿重存的
    # 那几篇按它替换的旧版找 —— 和 check_rules 同一张卡(同一个 key 台账里有两行没销的 / 被 repeat_of 换了贴型重发过时, 按
    # key 找到的是最近抽的那张); 两条线上都没有卡的才按 angle_key 找
    draft_layers = _draft_layers(client, project_id, drafts, sorted(inserted_idx),
                                 replaced={i: replace[i]["old_version_id"] for i in sorted(inserted_idx) if i in replace},
                                 consumed=consumed_layers)
    # 改稿重存、真存进去了的那几篇 → 它们挂的旧 item: 有它们就把原来那一整批拼回来(挂旧 item 半途失败的那篇也算, 写手要的是
    # 改过的这一版换在原位)
    # 排好版的页面的链接带哪几个 batch(2026-11-12): 改稿真挂上的旧 batch + 这次真建成了底稿的新 batch
    # 封面文案(2026-12-02, §3.48): 没有模板的项目改稿没传、沿用上一版的那几篇, 存档、页面、导出里都有它; 查规则、next_step、
    # 指标、跨项目检查看的是并上它的一份副本(存档和判定照旧用 drafts)。没有沿用的就是 drafts 本身
    drafts_seen = ([{**d, delivery.COVER_FIELD: kept_covers[i]} if i in kept_covers else d
                    for i, d in enumerate(drafts)] if kept_covers else drafts)
    post_meta = _delivery_and_rule_checks(client, project, project_id, user_id, drafts_seen, sorted(inserted_idx), out,
                                          tactic=tactic,
                                          revised={i: replace[i]["item_id"] for i in sorted(inserted_idx) if i in replace},
                                          layers=draft_layers,
                                          view_batches=_view_batches(replaced_ok, revised_batch_of,
                                                                     out.get("batch_id") if minted_ok else None),
                                          team_id=team_id)
    # ── D-232 W5: 写锁已放; 剩余回包预算充足且有已编译规则时, 与下面的通用评分并行跑一次轻量 check_rules ──────
    # (资格判断也在 delivery_rules 这一段里计时: 各 phase 加起来仍约等于 total)
    inline_rules_fut = inline_rules_ex = inline_rules_deadline = None
    inline_rules_started = None
    inline_rules_wall_started = None
    inline_rules_sink: dict = {}
    rules_ids = list(out.get("check_rules_version_ids") or [])
    remaining_budget = config.COMMIT_RESPONSE_BUDGET_SEC - (time.monotonic() - started)
    if (out.get("written") and rules_ids
            and len(rules_ids) <= min(CHECK_RULES_MAX_VERSIONS, CHECK_RULES_WORKERS)   # 一波判得完才内联(上面 W5 修订)
            and remaining_budget >= INLINE_RULES_MIN_REMAINING_SEC
            and bool(out.get("next_step"))):
        try:
            inline_rules_started = time.monotonic()
            inline_rules_wall_started = time.time()
            # Codex review P1: 整次 deadline 不能超过回包预算扣掉跨项目隔离预留 —— 否则入库已用 16 秒时还能等到 22.5 秒
            budget_deadline = started + float(config.COMMIT_RESPONSE_BUDGET_SEC) - _ISOLATION_TIMEOUT_SEC
            inline_rules_deadline = min(inline_rules_started + INLINE_RULES_SOFT_DEADLINE_SEC, budget_deadline)
            inline_rules_ex = cf.ThreadPoolExecutor(max_workers=1, thread_name_prefix="inline-rules")

            def _run_inline_rules():
                # Codex review P1: 资格查询(rule_compiles 一行)也放进这个受限等待的任务里, 不许在写锁外同步卡住回包;
                # 等不到就当没编好, 回退让模型单独调 check_rules。
                if not _has_compiled_rules_for(client, project_id, user_id, team_id=team_id):
                    return None
                # collecting(): 记下这次内联 check_rules 的 W-62 归组(calllog.note), 成功后与工具留痕一起落库
                return calllog.collecting(inline_rules_sink, check_rules, client, project_id, rules_ids,
                                          user_id=user_id, team_id=team_id, tactic=tactic,
                                          _deadline=inline_rules_deadline)
            inline_rules_fut = inline_rules_ex.submit(_run_inline_rules)
        except Exception as exc:                        # noqa: BLE001 — 内联只是提速; 起不来照原样让模型单独调 check_rules
            logger.warning("commit_drafts: 内联规则检查起不来(%s), 退回单独 check_rules(project=%s)",
                           type(exc).__name__, project_id)
            if inline_rules_ex is not None:
                try:
                    inline_rules_ex.shutdown(wait=False)
                except Exception:                       # noqa: BLE001
                    pass
            inline_rules_fut = inline_rules_ex = None
    delivery_rules_ms = _ms_since(post_started)

    # ── 入库判定(参考分): 锁已经放了, 恢复指纹的那个 try 也出来了 ─────────────
    # 到这里入库已经成功, 下面任何一步都不许把它变成失败: 判定自己不抛
    # (_judge_committed 内部逐篇兜底), 外面再兜一层, 兜到的也只记进 out["judge"]。
    judge_started = time.monotonic()
    # J-08: 判定只拿整次回包目标里剩下的(先扣掉后面跨项目检查的上界)。入库段实测已到 12 秒,
    # 判定再拿满 8 秒就贴着客户端 ~22 秒的容忍 —— 见 config.COMMIT_RESPONSE_BUDGET_SEC。
    judge_budget = min(judge_client.timeout_sec(),
                       config.COMMIT_RESPONSE_BUDGET_SEC - (judge_started - started)
                       - _ISOLATION_TIMEOUT_SEC)
    targets: list[dict] = []
    try:
        targets, skipped = _judge_targets(drafts, titles, bodies, inserted_idx, replace,
                                          replaced_ok, minted_ids, minted_ok)
        out["judge"] = _judge_committed(client, project_id, targets, skipped, budget=judge_budget)
    except Exception as exc:                            # noqa: BLE001 — 增强项, 绝不冒泡
        logger.exception("commit_drafts: 入库判定整体失败(project=%s) —— 入库不受影响",
                         project_id)
        out["judge"] = _judge_block(
            [], [], error=f"判定这一步整体失败({type(exc).__name__}: {exc}), 入库不受影响")
    try:
        # 贴型(2026-11-03): 判定回来的 product_role 和卡上的贴型对不上时那一篇带一句提示; 私有的 product_role 一律摘掉
        _add_layer_hints(out["judge"], draft_layers)
    except Exception:                                   # noqa: BLE001 — 提示是参考, 绝不冒泡
        logger.warning("score_drafts: 贴型提示没加上(project=%s)", project_id, exc_info=True)
    # 工程原因只进 batch_metrics, 不进回包(念给写手的是 judge.detail 那一句)
    judge_ops = out["judge"].pop(JUDGE_OPS_DETAIL_KEY, None)
    judge_ledger = _pop_judge_ledger_errors(out["judge"], project_id)
    if out.get("next_step"):
        out["next_step"] = _with_score_report(out["next_step"], out["judge"],
                                              revised={r["index"] for r in out.get("replaced") or []})
        hint = _feishu_export_hint(project)
        if hint:
            out["next_step"] = out["next_step"].replace(PASTE_TO_FEISHU_STEP, "") + hint
    # D-232 W5: 收集并发的轻量规则检查。只有两者都在 6.5s 软截止内完成、且规则题没超时/没判完, 才挂在回包上;
    # 否则不挂 rules_check、next_step 维持原样, 模型照旧单独调 check_rules 兜底。
    if inline_rules_fut is not None:
        rules_check = None
        try:
            wait_for = max(0.0, inline_rules_deadline - time.monotonic())
            rules_check = inline_rules_fut.result(timeout=wait_for)
        except cf.TimeoutError:
            logger.warning("commit_drafts: 内联规则检查没在 %.1fs 软截止内跑完(project=%s), 回包不挂 rules_check",
                           INLINE_RULES_SOFT_DEADLINE_SEC, project_id)
            rules_check = None
        except Exception as exc:                        # noqa: BLE001 — 内联只是提速, 失败不碰评分
            logger.warning("commit_drafts: 内联规则检查失败(%s, project=%s), 退回单独 check_rules",
                           type(exc).__name__, project_id)
            rules_check = None
        finally:
            try:
                inline_rules_ex.shutdown(wait=False)
            except Exception:                           # noqa: BLE001
                pass
        finished_at = time.monotonic()
        completed = (isinstance(rules_check, dict) and rules_check.get("status") == "checked"
                     and not rules_check.get("remaining_version_ids")
                     and int((rules_check.get("summary") or {}).get("not_finished") or 0) == 0)
        allowed = max(0.0, inline_rules_deadline - inline_rules_started) + 0.25
        if completed and (finished_at - inline_rules_started) <= allowed:
            out["rules_check"] = rules_check
            if out.get("next_step") and rules_call_step:
                # Codex review P2: 只替掉「单独调 check_rules」那一段; 底稿没建成、查不了的提醒原样保留, 成功说法
                # 也只写这次真正查了的 check_rules_version_ids。
                if rules_unminted_note:
                    repl = (f"项目规则已随本次存档一并查完可查的 {len(rules_ids)} 篇(见 rules_check), "
                            "无需再单独调用 check_rules; " + rules_unminted_note +
                            " 规则检查只是建议, 不拦交付。")
                else:
                    repl = INLINE_RULES_DONE_STEP
                step = out["next_step"].replace(rules_call_step, repl)
                if rules_tactic_note:
                    step = step.replace(" " + rules_tactic_note, "").replace(rules_tactic_note, "")
                out["next_step"] = step
            # Codex review P1: 内联成功后模型不会再单独调 check_rules, 这里补一条等价的 check_rules 工具留痕
            # (meta.mode='tool_call', meta.rules 摘要 + 同一场的 W-62 归组), W-62 周报 / flywheel-outcomes 仍看得到。
            if isinstance(user_id, str) and user_id.strip():
                try:
                    row = calllog.build({
                        "tool": "check_rules", "channel": "inline", "user_id": user_id,
                        "args": {"project_id": project_id, "version_ids": rules_ids},
                        "sink": inline_rules_sink, "elapsed_ms": _ms_since(inline_rules_started),
                        "result": rules_check,
                        "outcome": "ok" if rules_check.get("status") != "error" else "error_result",
                        "called_at": int(inline_rules_wall_started) if inline_rules_wall_started else None,
                    })
                    # Codex review P1: 走 calllog 的后台写队列, 不在回包路径上同步等 PostgREST; 队列满/关闭时丢这条留痕
                    if not calllog.submit_row(row):
                        logger.warning("commit_drafts: 内联规则检查留痕没进队列(project=%s)", project_id)
                except Exception as exc:                    # noqa: BLE001 — 留痕失败不碰已成功的存档和规则结果
                    logger.warning("commit_drafts: 内联规则检查留痕失败(%s, project=%s)",
                                   type(exc).__name__, project_id)
        else:
            logger.info("commit_drafts: 内联规则检查这次不挂 rules_check(completed=%s)", bool(completed))
    judge_ms = _ms_since(judge_started)

    # 「commit_drafts 现在约 1~2 秒」在仓库里没有依据(设计审查 §5)—— 先量, 攒样本再定
    # judge 的 8 秒。lock_wait 单列: 补录正在跑时入库要等锁(最长 INGEST_LOCK_WAIT_SEC),
    # 不拆开的话一次等锁就把分位数带歪。
    isolation_started = time.monotonic()
    excluded = {drafts[i].get("version_id") or minted_ids.get(i) for i in inserted_idx}
    out["project_isolation"] = _cross_project_shadow_bounded(
        client, project_id, user_id, drafts_seen, vecs, excluded, team_id=team_id)
    out["elapsed_ms"] = _ms_since(started)
    out["phase_ms"] = {"lock_wait": lock_wait_ms, "commit": commit_ms, "delivery_rules": delivery_rules_ms,
                       "judge": judge_ms, "project_isolation": _ms_since(isolation_started), "total": out["elapsed_ms"]}
    row_id, metrics_meta = _record_commit_metrics(client, project_id, user_id, drafts, out, flywheel=arm_meta,
                                                  checks=post_meta, commit_parts=commit_parts, judge_ops=judge_ops,
                                                  judge_ledger=judge_ledger, skill_versions=skill_versions)
    # 下面两个后台活各往这一行的 meta 里并一小块: 给它们同一个对象(见 _merge_metrics_block)
    metrics_meta = dict(metrics_meta or {})
    # 改过重存的那几版在后台按编译好的规则复查一次, 结果只进这一行指标(AU-F07, 见 _revision_rule_recheck 上面那段)
    _schedule_revision_recheck(client, project_id, user_id, out, tactic, row_id, metrics_meta, team_id=team_id)
    # 这一批存进去的每一版在后台判一次人感题和暗题, 答案只落账本(见 _shadow_human 上面那段)。不进回包
    _schedule_shadow_human(client, project_id, user_id, targets, row_id, metrics_meta, team_id=team_id)
    # 排在它后面: 这个项目还没有规则题答案的旧稿补查一轮(见 _rule_sweep 上面那段)。不进回包, 不写这一行指标
    _schedule_rule_sweep(client, project_id, user_id, out, team_id=team_id)
    return out


# 人审只认这两个结论。**刻意不含 pending** —— 迭代后重置回待审是
# `DecisionSource.SYSTEM`(见 app.py 那处注释), 既不是审稿也不是检测, 让它从
# 人审入口进来就等于伪造一条人工决策。
HUMAN_DECISIONS = ("approved", "needs_revision")

MAX_REVIEW_DRAFTS = 200

# review_drafts 的 user_words: 用户给结论时的原话, strip 后 1 ~ 200 字(上限与
# migrations/012 的 CHECK 同一个数, 在 db.DECISION_NOTE_MAX_CHARS)。
USER_WORDS_MAX_CHARS = db.DECISION_NOTE_MAX_CHARS


def _clean_user_words(user_words) -> tuple[str | None, str | None]:
    """``(原话, 错误)``: 只有一个非 None。空 / 不是字符串 / 超长都是错。"""
    if not isinstance(user_words, str) or not user_words.strip():
        return None, ("user_words 必填, 且必须是用户自己给出结论时的原话"
                      "(比如「这批可以发」「第 3 条重写」)。用户没表态就不要调这个工具, "
                      "也不要替他编一句。")
    words = user_words.strip()
    if len(words) > USER_WORDS_MAX_CHARS:
        return None, (f"user_words 超过 {USER_WORDS_MAX_CHARS} 字({len(words)}) —— "
                      "只放用户给结论的那一两句原话, 不要把整段对话塞进来。")
    return words, None


def _seconds_since(version_created_at) -> int | None:
    """决策时刻距【被审那一版】建出来的秒数; 时间缺失或解析不了就 None, 不硬算。
    不按批次算 (codex review on #94, P2): 替换稿是往原 item 上加新版本, batch_id 不变, 按批次算会把
    "入库 10 秒就自审"量成几天, 信号就没了。versions.created_at 每个新版本都有。"""
    created = db.parse_ts(version_created_at)
    if created is None:
        return None
    return max(0, int((datetime.now(timezone.utc) - created).total_seconds()))


def _is_uuid(value: str) -> bool:
    """格式合法的 UUID 才敢送进 ``.in_()``。

    ``versions.id`` 是 uuid 列。PostgreSQL 在**解析**阶段就会拒掉整条查询
    (`invalid input syntax for type uuid`), 不是跳过那一个值 —— 所以一个打错的
    id 会连累同一批里所有好的。
    """
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def review_drafts(client, project_id: str, decisions: list[dict],
                  user_words: str | None = None,
                  user_id: str | None = None,
                  team_id: str | None = None) -> dict:
    """给已定稿的稿子盖一枚**经代理转述的**人工审核决策。

    ── 2026-10-09 审计 A-01: 来源改记 ``human_via_agent``, 并留下原话 ─────
    生产库里 ``decision_source='human'`` 的 32 行全部是这个函数写的, 而且全落在
    模型自己的工具链里(commit 后 10~27 秒就"审完"), 库里分不出「模型自己点了」和
    「用户说了全过、模型照实记」。所以从此:

      · 这里**只写** ``db.DecisionSource.HUMAN_VIA_AGENT``, 永远不写 ``human`` ——
        那个值原来留给老界面里真的点了按钮的路(2026-12 删了, 现在没有代码写它);
      · ``user_words`` **必填**: 用户给结论时的原话, strip 后 1 ~ 200 字, 落到
        ``items.decision_note``。缺了 / 空的 / 超长 → 整批不写, 回 ``error``;
      · ``decided_within_s`` 服务端算(距这批稿子 ``batches.created_at`` 的秒数),
        几秒内审完一批就是模型替用户点的信号。batch 时间缺失存 NULL, 不失败。

    这不是服务端能判「用户真的说过」的闸 —— 它判不了。它做的是把证据留下来,
    让人和下游**能分开看**。

    ── 为什么非有不可(2026-09-16 评测 AW-01)─────────────────────────────

    ── 为什么非有不可(2026-09-16 评测 AW-01)─────────────────────────────
    ``commit_drafts`` 建的 item 是 ``pending`` 且不盖任何决策戳 —— 那是对的,
    理由见 ``store.DESKCORE_ITEM_STATUS`` 上面那整段: 定稿不等于审核, 把每次
    commit 写成 approved 会让「机器判定被当人工反馈」这个已经修过一次的 bug
    从新入口重犯一次, 而且灌进去的是**清一色正例**。

    但在此之前, 写作台这条路**根本没有**下一步: 只用它写稿、定稿、导出的团队
    永远产不出一条人工审核决定, 于是 TV 那边按
    ``status in ('approved','needs_revision')`` 捞行时一条也捞不到。缺的不是
    「把 pending 改成 approved」, 是**一个真的有人点过的动作**。

    这个函数就是那个动作, 三条纪律:

      1. **reviewer 恒为调用者**, 签名里没有 reviewer 参数。审计 COR-004 治的
         正是"把 owner 当 reviewer", 留个口子等于把它请回来。
      2. **只认 approved / needs_revision**, 见 ``HUMAN_DECISIONS``。
      3. **打回和通过同等公民**。一个只能点通过的审核入口产出的仍然是清一色
         正例, 与不做无异。

    ⚠️ 不设 ``best_version_id``。「选为最佳」在 UI 里是**独立于审稿**的动作
    (app.py 那处注释: 走 update_item_status 会给它盖上一枚人工决策戳, 把出处
    数据自己污染掉)。写作台的 item 每条只有一个版本, 代表版本自然落在它身上。

    返回 ``{"reviewed", "results"}``; 每条 result 带 ``outcome``:
      · ``recorded``   —— 决策已落库。附 ``previous_status`` 与
                          ``previously_decided_by`` —— 后者是**上一个决定的来源**
                          (``db.DecisionSource`` 的五个值), 只有 ``human`` /
                          ``human_via_agent`` 才代表之前真有人审过; 机器打回的
                          (``auto_hard_rule`` / ``auto_dedup``)和系统置位
                          (``system``)都不是
      · ``not_found``  —— 这个 version_id 不在本项目里(或根本不存在)
      · ``invalid``    —— 入参不合法: decision 不是那两个值之一, 或 version_id
                          不是合法 UUID(``detail`` 里说是哪一种)
      · ``duplicate``  —— 同一条稿子在本批里已经被决定过, **这条没生效**
      · ``failed``     —— 写库失败, ``detail`` 里是原因

    **部分失败照样回报已经成功的那几条**, 理由同 ``store.mint_draft_identity``:
    行已经改了而调用方以为没改, 比报一条失败更难查。
    """
    # user_words 先于一切校验: 不合法就一行都不碰, 也不去查库。
    words, words_error = _clean_user_words(user_words)
    if words_error:
        return {"reviewed": 0, "results": [], "error": words_error,
                "hint": "等用户读完稿子、亲口给出结论, 再把他的原话放进 user_words 调一次。"}
    assert_project_access(client, project_id, user_id=user_id, team_id=team_id)   # 审计 COR-015
    if not decisions:
        return {"reviewed": 0, "results": []}
    if len(decisions) > MAX_REVIEW_DRAFTS:
        raise ValueError(
            f"一次最多审 {MAX_REVIEW_DRAFTS} 条, 收到 {len(decisions)} 条。"
            "分批调用 —— 单次太大时部分失败的定位成本会陡增。")

    wanted = [str(d.get("version_id") or "") for d in decisions]
    # ⚠️ 只把**格式合法**的 id 送进 .in_()。``versions.id`` 是 uuid 列, 混进一个
    # 手抖打错的值, PostgreSQL 会用
    # `invalid input syntax for type uuid` 拒掉**整条查询** —— 于是同一批里
    # 二十条好的也一起挂, 而这个函数的契约明写着部分失败要逐条报。
    # (codex review P2; 在真 PG 16.13 上复现过)
    known = store.items_for_versions(
        client, project_id, [v for v in wanted if _is_uuid(v)])

    results: list[dict] = []
    reviewed = 0
    # item_id → 本批里**先**决定它的那个 version_id。同一条稿子被点两次时,
    # 静默让最后一次生效是最糟的选择: 两条都报 recorded, 而第二条的
    # previous_status 取自更新前的快照、已经是错的, 把覆盖藏了起来。
    decided_items: dict[str, str] = {}
    for d in decisions:
        vid = str(d.get("version_id") or "")
        decision = str(d.get("decision") or "")
        row = {"version_id": vid, "decision": decision}

        if decision not in HUMAN_DECISIONS:
            results.append({**row, "outcome": "invalid",
                            "detail": f"decision 只能是 {' / '.join(HUMAN_DECISIONS)}"})
            continue
        if not _is_uuid(vid):
            results.append({**row, "outcome": "invalid",
                            "detail": "version_id 不是合法 UUID"})
            continue
        hit = known.get(vid)
        if hit is None:
            results.append({**row, "outcome": "not_found",
                            "detail": "这个 version_id 不在本项目里"})
            continue
        prior = decided_items.get(hit["item_id"])
        if prior is not None:
            # 拒绝而不是"最后一条生效": 同一条稿子在一批里被点两次是调用方的
            # 错, 悄悄取最后一条会让它永远发现不了。
            results.append({**row, "outcome": "duplicate",
                            "item_id": hit["item_id"],
                            "detail": f"同一条稿子本批里已经被 {prior} 决定过了, "
                                      f"这条没生效 —— 想改判就单独再调一次"})
            continue

        try:
            # ⚠️ 永远是 HUMAN_VIA_AGENT, 不是 HUMAN —— 这条路上没有人点过按钮,
            #    只有模型转述。tests/test_review_provenance.py 用 AST 守着 deskcore/
            #    里不再出现写 'human' 的代码。
            db.update_item_status(client, hit["item_id"], decision,
                                  source=db.DecisionSource.HUMAN_VIA_AGENT,
                                  reviewer_id=user_id,
                                  decision_note=words,
                                  decided_within_s=_seconds_since(
                                      hit.get("version_created_at")))
        except Exception as exc:                 # noqa: BLE001
            logger.exception("review_drafts 写库失败 (version=%s)", vid)
            results.append({**row, "outcome": "failed",
                            "item_id": hit["item_id"],
                            "detail": f"{type(exc).__name__}: {exc}"[:300]})
            continue

        reviewed += 1
        decided_items[hit["item_id"]] = vid
        results.append({**row, "outcome": "recorded",
                        "item_id": hit["item_id"],
                        "previous_status": hit.get("status"),
                        "previously_decided_by": hit.get("decision_source")})

    return {"reviewed": reviewed, "results": results}


MAX_EXPORT_DRAFTS = 200


def export_drafts(client, project_id: str, *, batch_id: str | None = None,
                  version_ids: list[str] | None = None,
                  user_id: str | None = None,
                  team_id: str | None = None) -> dict:
    """把定稿导成一个可以粘进飞书表的 Excel。

    ── 这一步在闭环里的位置 ────────────────────────────────────────────
    写作台 → 飞书表 → Truth Vault → (指标回流) → 写作台。第一段一直是**手工**
    的: 运营把稿子粘进飞书表。粘的时候如果不带 lineage, TV 就只知道"有这么一条
    笔记", 不知道它是谁写的哪一版 —— ``v_model_comparison`` 那个 view 就是这么
    长期查出空集的。

    所以这里导出的表, 除了内容列还带 ``exporter.LINEAGE_COLUMNS`` 那六个**命名
    可见列**(列名由 TV 定)。运营整片选中粘贴, lineage 就跟着过去了。

    ⚠️ 飞书表那边要**先建好这六列**, 否则粘过去是六列无处安放的数据。列名和
       字段类型见 truth-vault 的 ``docs/11-feishu-table-setup.md``。

    ── 为什么返回 base64 而不是文件路径 ────────────────────────────────
    deskcore 是个远端服务, 调用方读不到它的文件系统。给一个下载 URL 就得配一套
    单独的签名/鉴权 —— 而本仓的审计史上一半的坑都是"半套鉴权"。base64 让调用方
    自己落盘, 不新增任何鉴权面。

    正文全文本来就在调用方手里(稿子是它写的), 所以真正的额外开销只有 xlsx 的
    封装。``preview`` 只回标题和 id, 够核对导的是不是那一批, 不重复正文。
    """
    assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    if not batch_id and not version_ids:
        raise ValueError(
            "要导哪些稿子? 给 batch_id(commit_drafts 的返回值里有)或者 version_ids。"
            "不给的话只能靠猜, 而猜错了导出的是别的批次 —— 那会把错的 lineage "
            "粘进飞书表, 比导不出来更难查。")

    items = store.drafts_for_export(
        client, project_id, batch_id=batch_id, version_ids=version_ids,
        limit=MAX_EXPORT_DRAFTS)
    if not items:
        # 键的形状和成功那一支保持一致 —— 调用方不该为了空结果写第二套解析。
        return {"count": 0, "columns": [], "filename": None, "xlsx_base64": None,
                "preview": [], "missing_version_ids": sorted(version_ids or []),
                "truncated": False, "exported_at": None,
                "note": ("没找到可导的稿子。要么 batch_id / version_ids 不属于这个"
                         "项目, 要么那一批还没 commit_drafts —— 只有入了库的稿子"
                         "才有身份可导。")}

    # ── 少导了就必须说 ──────────────────────────────────────────────────
    # 本仓的审计里"静默截断"是反复出现的一类(COR-006 / ROB-011 都是它), 而导出
    # 这条路上它尤其阴: 少导几条 = 那几篇稿子发出去之后归因不回来, 而返回值看起来
    # 完全正常, 没有任何人会发现。所以两种少法都点名:
    #
    #   · 点名要了某些 version 却没找到 —— id 打错、不属于这个项目、或者还没 commit;
    #   · 命中数顶到上限 —— 后面可能还有, 这一次没导全。
    missing = sorted(set(version_ids or []) - {r["version_id"] for r in items})
    truncated = len(items) >= MAX_EXPORT_DRAFTS

    # 用到时再 import(ROC1.0 审查): exporter 顶层 import 了 docx / openpyxl, 只有这里用它, core 不再顶层依赖它。
    # ⚠️ feishuexport 仍在顶层 import exporter, 服务启动照样要装这两个(requirements.lock 里有)。
    import exporter

    exported_at = datetime.now().isoformat(timespec="seconds")
    blob = exporter.build_combined_excel(items, exported_at=exported_at)
    stamp = exported_at.replace("-", "").replace(":", "").replace("T", "_")[:13]

    notes = ["把 xlsx_base64 解码写成 filename 那个文件, 打开、整片选中、粘进飞书表。"
             "⚠️ 飞书表要先有 columns 里的那几列, 列名逐字相同 —— 对不上的列会让 "
             "Truth Vault 把整行 quarantine。"]
    if missing:
        notes.append(
            f"⚠️ 点名的 {len(missing)} 个 version_id 没找到, **不在这个表里**: "
            f"{missing[:10]}{' …' if len(missing) > 10 else ''}。"
            "多半是 id 打错、不属于这个项目、或者那几条还没 commit_drafts。")
    if truncated:
        notes.append(
            f"⚠️ 命中数顶到上限 {MAX_EXPORT_DRAFTS} 条, 后面可能还有没导出来的。"
            "分批用 version_ids 点名导, 别把这一次当全量。")

    return {
        "count": len(items),
        "missing_version_ids": missing,
        "truncated": truncated,
        # 明着回一份列名: 运营要照着它在飞书表里建列, 而且对不上会整行被
        # quarantine(TV 的 D-021)。让它出现在返回值里, 不必去翻文档。
        "columns": [exporter.CONTENT_HEADER, *exporter.LINEAGE_HEADERS],
        "filename": f"deskcore_{stamp}.xlsx",
        "xlsx_base64": base64.b64encode(blob).decode("ascii"),
        "preview": [{"title": r["title"], "version_id": r["version_id"]}
                    for r in items],
        "exported_at": exported_at,
        "note": " ".join(notes),
    }


def reembed_fingerprints(client, project_id: str | None, *, chunk: int = 50,
                         progress=None, limit: int = 2000, deadline: float | None = None) -> dict:
    """给指纹库里缺标题向量的行补上向量。

    ``project_id`` 为 None、``limit``(2026-10-30 复审): 不分项目、最多补这么多行 —— 给 tv-sync 每晚顺手补用
    (reembed_after_sync)。这时多回 ``projects``(涉及几个项目)。``embed_failed`` 是其中整块 embedding 调用失败的行数
    (欠费 / 配额 / 网络; 其余没补上的是空标题算不出、或者 CAS 时行已被别人改过), 有才带。``deadline``(time.monotonic()
    的时刻): 到点就在块与块之间停下, 剩下的不算失败, 回 ``stopped_early: true`` —— tv-sync 那一步不能拖住 cron。

    ⚠️ 【故意没有归属校验】(审计 COR-015)。它和 backfill 一样不是 MCP 工具 ——
    只有 CLI 能调, 而跑 CLI 的人手里握着 service_role key(等价于直连库)。在这儿
    加一道 owner 校验挡不住任何人, 只会挡住"帮同事补一下向量"这类正当运维,
    还会给人一种"运维路径也隔离了"的错觉。隔离边界在 MCP/REST 那一面。

    **和 backfill 是两件事, 别混。** backfill 把 autowriter.versions 里的历史
    成稿【搬进】指纹库; reembed 修的是【已经在指纹库里、但当时没取到向量】的行。
    后者 backfill 够不着 —— 它扫的是 items × versions, 而 WorkBuddy 写的稿子
    version_id 为空、不在那张表里。

    典型触发场景两个:

      · embedding 的 key 欠费/配额用尽那几天照常 commit 了稿子, 它们只有确定性
        指纹。补上 key 之后跑这个。
      · **换了 embedding 模型**(2026-08-26 就换过一次)。老模型产的向量不能跟新
        向量比 —— 跨模型算余弦出来的数是垃圾且不报错 —— 所以它们被比对排除,
        必须用新模型重算才能重新参与。这一路是 codex review · #65 P1 补的:
        原来只扫 ``title_embedding IS NULL``, 于是换模型之后老行既进不了比对、
        又永远不会被重算, 卡在一个**没有出口**的状态里。
    """
    if not dedup.embeddings_available():
        return {"error": "embedding 不可用(GOOGLE_API_KEY 未配或 SDK 缺失), 无法补向量",
                "fixed": 0, "pending": None}

    rows = store.fingerprints_needing_vectors(client, project_id,
                                              dedup.EMBEDDING_MODEL, limit=limit)
    if not rows:
        return {"pending": 0, "fixed": 0, "failed": 0,
                "note": "没有需要重算向量的行, 不用补。"}

    # 分别报出来, 因为它们意味着不同的事: 缺向量是"当时没算成", 换模型是"算过
    # 但那一批已经作废"。混成一个数字, 看的人没法判断这次该不该意外。
    absent = sum(1 for r in rows if r.get("_expect") is store.VECTOR_ABSENT)
    stale = len(rows) - absent

    fixed = failed = embed_failed = 0
    stopped_early = False
    for start in range(0, len(rows), chunk):
        if deadline is not None and start and time.monotonic() >= deadline:
            stopped_early = True                        # 剩下的没碰过, 不算失败; 明晚接着补
            break
        part = rows[start:start + chunk]
        vecs = dedup.embed_texts([r.get("title") or "" for r in part])
        if vecs is None:
            failed += len(part)
            embed_failed += len(part)
            logger.warning("reembed: embed_texts failed for chunk at %d", start)
            continue
        for r, v in zip(part, vecs):
            # expect 是读到这行时它的状态 —— set_fingerprint_vector 拿它做 CAS,
            # 免得用更旧的批次盖掉别的进程刚刷好的结果。
            if v and store.set_fingerprint_vector(
                    client, r["id"], v, dedup.EMBEDDING_MODEL,
                    expect=r.get("_expect", store.VECTOR_ABSENT)):
                fixed += 1
            else:
                failed += 1
        if progress:
            progress(min(start + chunk, len(rows)), len(rows))

    out = {"pending": len(rows), "fixed": fixed, "failed": failed,
           "missing_vector": absent, "stale_model": stale,
           "embedding_model": dedup.EMBEDDING_MODEL}
    if embed_failed:
        out["embed_failed"] = embed_failed
    if stopped_early:
        out["stopped_early"] = True
    if project_id is None:
        out["projects"] = len({str(r.get("project_id")) for r in rows if r.get("project_id")})
    if stale:
        out["stale_model_note"] = (
            f"{stale} 条是【换模型作废】的旧向量(不是缺向量) —— 它们在重算完成"
            f"之前不参与标题语义比对。当前模型: {dedup.EMBEDDING_MODEL}")
    if failed:
        out["note"] = (f"{failed} 条没补上(embedding 调用失败或行已被改动)。"
                       "可以再跑一次, 已补好的不会重复处理。")
    return out


# tv-sync 每晚顺手补标题向量(2026-10-30 发布收尾复审)。SPX 有一条有标题、没向量的指纹, 之后每一批 check_drafts /
# score_drafts 都报 semantic_degraded(标题语义没比全); 补它的 reembed 是运维命令, 没有任何东西排着跑。tv-sync 的 cron 本来
# 就带着 embedding 的 key(tv-sync cron 服务的变量), 同步完顺手补: 有标题、没有当前模型向量的行(三种, 见
# store.fingerprints_needing_vectors), 每晚最多这么多行(跨所有项目, 不只是 tv_project_map 里的), 缺向量的排在换模型作废的
# 前面。尽力而为: 补不成照其它步骤的警告报、退出码 1, 这晚写进去的对照一行不动; 没补完的明晚接着补。
TV_SYNC_REEMBED_MAX = 200
# 这一步的墙钟上限(秒): embedding 客户端没设请求超时, 一次卡住的调用会拖住 14:00 那趟 cron(Railway 在上一趟没跑完时跳过
# 下一趟)。只能在块与块之间停 —— 一块最多 50 行、四块封顶, 平时几秒就完; 超了就停, 没补的明晚接着补。
TV_SYNC_REEMBED_BUDGET_SEC = 90


def reembed_after_sync(client, *, limit: int = TV_SYNC_REEMBED_MAX) -> dict:
    """tv-sync --all 同步完调一次(见 TV_SYNC_REEMBED_MAX 上面那段)。只给有标题的行补(空标题算不出向量, 也不算缺)。

    回 ``{"pending", "fixed", "failed", "missing_vector", "stale_model", "projects", "capped", "embedding_model"}``,
    ``error`` 有值 = 这一步出了故障(embedding 调用失败), CLI 记退出码 1。没配 embedding 不算故障(同 commit_drafts:
    "没配"是部署层面的选择): 回 ``{"skipped": "not_configured"}``, 一次库都不查。读指纹库出错原样上抛, CLI 兜住。

    ⚠️ 不收 project_id、不过归属闸: 同 reembed_fingerprints, 是运维路径(跑 tv-sync 的人握着 service_role key), 而且只写
    向量这两列, 不读写任何稿子内容。"""
    if not dedup.embeddings_available():
        return {"skipped": "not_configured"}
    limit = max(1, int(limit))
    got = reembed_fingerprints(client, None, limit=limit,
                               deadline=time.monotonic() + TV_SYNC_REEMBED_BUDGET_SEC)
    out = {"pending": int(got.get("pending") or 0), "fixed": int(got.get("fixed") or 0),
           "failed": int(got.get("failed") or 0), "missing_vector": int(got.get("missing_vector") or 0),
           "stale_model": int(got.get("stale_model") or 0), "projects": int(got.get("projects") or 0),
           "embedding_model": dedup.EMBEDDING_MODEL}
    # capped: 这晚可能没补完(取满了上限, 或者到点停了) —— 取满上限时不一定还有剩, 所以 CLI 说「可能还有」
    out["capped"] = out["pending"] >= limit or bool(got.get("stopped_early"))
    if got.get("stopped_early"):
        out["stopped_early"] = True
    if got.get("embed_failed"):
        out["error"] = f"{got['embed_failed']} 行的 embedding 调用失败"
    elif got.get("error"):                              # embedding 在两次判断之间变得不可用(进程级单例, 几乎不会)
        out["error"] = str(got["error"])
    return out


def recompute_fingerprints(client, project_id: str, *, progress=None) -> dict:
    """按**当前的** ``normalize`` 口径重算确定性指纹。审计 COR-014 的后续。

    ⚠️ 什么时候需要跑: 只在 ``fingerprint.normalize`` 的口径变了之后。存量指纹的
    ``opening_hash`` / ``ngram_hashes`` 是用**当时**的口径算的 —— 口径一变, 新稿
    算出来的四字串就和历史对不上, 查重在过渡期反而更弱, 而且**不报错**。
    ``backfill`` 补不了这个: 它按 ``version_id`` 幂等跳过, 只管"没有的行", 不重算
    已有的行。

    ── 能重算到什么程度 ──────────────────────────────────────────────────
    指纹表**不存正文**(只有 ``title`` 和 ``opening`` 前 25 字), 所以:

      · ``opening_hash`` —— **每一行都能重算**。它本来就是
        ``sha16(normalize(opening))``, 而 ``opening`` 原样存着。这一路是
        "单独就判死"的最强信号, 能全修回来是关键。
      · ``ngram_hashes`` —— 只有 ``version_id`` 非空的行能重算(正文在
        ``autowriter.versions`` 里)。WorkBuddy 经 ``commit_drafts`` 写进来的行
        ``version_id`` 是空的, **正文已经不存在了**, 这一路修不回来。

    返回值里的 ``ngram_unrecoverable`` 就是修不回来的行数。**它不为 0 就要告诉
    用户**: 那些行的四字串仍然是旧口径, 与新稿比对会偏低。想彻底修只能把那些
    稿子重新 commit 一遍。

    幂等: 重复跑是同一个结果(纯函数重算), 只是白写一遍。

    ⚠️ W-38(2026-10-29): 查重底稿转正的版本, 发出去的帖和底稿不一样时有两行指纹(底稿一行、帖的文字一行, 同一个
    ``version_id``)。这里按版本正文(底稿)重算, 帖那一行的四字串会变成底稿的 —— 重算之后那几篇改过的帖, 新稿照着发出去的
    文字写时查重会弱一点(开头那一路不受影响)。
    """
    total = recomputed = unrecoverable = 0
    for page in store.fingerprint_pages(client, project_id):
        need_body = [r for r in page if r.get("version_id")]
        bodies = (store.version_bodies(client, [r["version_id"] for r in need_body])
                  if need_body else {})
        for row in page:
            total += 1
            new_open = fp.sha16(fp.normalize(row.get("opening") or "")) \
                if (row.get("opening") or "").strip() else ""
            vid = row.get("version_id")
            body = bodies.get(str(vid)) if vid else None
            if body:
                new_grams = fp.ngram_hashes(body)
            else:
                new_grams = None
                unrecoverable += 1
            store.update_fingerprint_hashes(
                client, row["id"], opening_hash=new_open, ngram_hashes=new_grams)
            recomputed += 1
        if progress:
            progress(recomputed, total)

    out = {"scanned": total, "rewritten": recomputed,
           "ngram_unrecoverable": unrecoverable}
    if unrecoverable:
        out["warning"] = (
            f"{unrecoverable}/{total} 行的正文已经不在库里(version_id 为空, "
            "多半是 WorkBuddy 经 commit_drafts 写进来的), 四字串那一路**没能重算** "
            "—— 它们仍是旧的规范化口径, 与新稿比对会偏低。开头指纹已全部修好。"
            "要彻底修只能把那些稿子重新 commit 一遍。")
    return out


def backfill_fingerprints(client, project_id: str, *, with_embeddings: bool = True,
                          chunk: int = 50, progress=None, only_version_ids: set[str] | None = None) -> dict:
    """把项目的历史成稿补进指纹库。**部署后每个项目必跑一次。**

    ⚠️ 【故意没有归属校验】—— 理由同 reembed_fingerprints, 见那边。

    为什么必须有: migrations/001 建的是【空表】, 而 check_drafts 只读这张表、
    只有 commit_drafts 会往里写。不回填的话, 上线第一天号称"比对全量历史"的
    硬闸手里一条历史都没有 —— 几年的老稿子对它全是新的, 重复原样放行。
    (codex review: 这条先被指出过一次, 我加了 CLI 子命令和文档却【没写这个
    函数】, 于是 `deskcore.cli backfill` 每次都 AttributeError —— 等于回填这件
    事从头到尾没存在过, 而文档和 PR 都写着它已经有了。)

    幂等: 已经有指纹的 version_id 跳过, 重跑安全。

    embedding 的取法有讲究: `versions.embedding` 存的就是**标题**向量
    (app.py:520 只对 title 取向量), 与 draft_fingerprints.title_embedding 同义,
    所以历史行有向量就【直接复用】, 不重新调 API —— 几千条重算既慢又费钱。
    只有缺向量的才补算, 且 embedding 不可用时照常写入(向量留空), 确定性信号
    不受影响。

    ``only_version_ids``: 只补这几版(tv-sync 的指纹自愈, 外部评审 11-04 F05, 见 _heal_fingerprint_gaps); 不给就是整个项目。
    点名的按 id 直接取(store.legacy_version_rows_for), 不走整个项目的翻页 —— 那条带 5000 上限, 更老的那版会一直补不上
    (codex review on #146)。现在已经不是自己 item 定稿版本的那几版不补, 列在 ``not_final`` 里。
    """
    # 审计 ROB-011: 逐页消费, 不再把整个项目的历史成稿(全文 + 每条 768 个
    # Python float)同时留在内存。5000 条那一档原来是三四百 MB 峰值 —— 容器
    # OOM 重启, 而这是"部署后每个项目必跑一次"的动作。
    #
    # done_ids 仍然一次取全: 它只是一串 UUID(几 MB 顶天), 而它是【幂等性本身
    # 所依赖的那个集合】—— 分页判重会让跨页的重复漏过去(审计 COR-005 修的
    # 就是它被静默截断的那一版)。
    # 点名补的只看那几版(review on #146): 整项目翻一遍只为判这几个 id, 在 tv-sync 自愈拿着的项目写锁里太重
    done_ids = (store.fingerprinted_version_ids(client, project_id, only_version_ids) if only_version_ids is not None
                else store.existing_fingerprint_version_ids(client, project_id))
    can_embed = with_embeddings and dedup.embeddings_available()
    total = already = written = reused = computed = missing = 0
    todo_seen = processed = 0
    pending: list[dict] = []

    def _flush() -> None:
        nonlocal pending, written, reused, computed, missing, processed
        if not pending:
            return
        part, pending = pending, []
        processed += len(part)
        # ⚠️ **能算就全部重算, 不复用 versions.embedding。**(codex review · #65 P1)
        #
        # 原来是"历史行有向量就直接复用, 只给缺的补算", 理由是省钱省时间。那个
        # 理由建立在一个**再也不成立**的假设上: `versions.embedding` 与当前模型
        # 同源。那张表【没有模型标记】, 所以它的来路永远无法证明 —— 2026-08-26
        # 换掉 text-embedding-004 之后, 复用就等于把老模型的向量贴上新模型的标签
        # 写进指纹库, 而跨模型算余弦出来的数是垃圾且【不报错】。
        #
        # 现在的口径: 能调 embedding 就一律用**当前模型**现算(几千条一批, 成本
        # 可以忽略); 调不动才退回复用历史向量, 且那时 embedding_model 记 NULL ——
        # 来路不明就如实说不知道, 于是比对时被排除、reembed 能找到它重算。
        # **宁可少比, 不能拿垃圾数当比过了。**
        need = (list(range(len(part))) if can_embed
                else [i for i, r in enumerate(part) if not r.get("embedding")])
        fresh: list[list[float]] | None = None
        if can_embed and need:
            fresh = dedup.embed_texts([part[i]["title"] for i in need])
            if fresh is None:
                logger.warning("backfill: embed_texts failed for a chunk of %d; "
                               "falling back to legacy vectors (model unknown)",
                               len(need))

        payload = []
        for i, r in enumerate(part):
            # attested = 这个向量确实是【当前模型】产的。只有现算的才算数。
            vec, attested = None, False
            if fresh is not None and i in need:
                pos = need.index(i)
                vec = fresh[pos] if pos < len(fresh) else None
                if vec:
                    computed += 1
                    attested = True
            if not vec and r.get("embedding"):
                # 退路: 现算不成(或整批 embedding 不可用)才复用历史向量。
                vec, attested = r["embedding"], False
                reused += 1
            if not vec:
                missing += 1
            body = r.get("body") or ""
            payload.append({
                "project_id": project_id,
                "user_id": r.get("user_id"),
                "version_id": r.get("version_id"),
                "title": r.get("title") or "",
                "opening": fp.opening_of(body),
                "title_embedding": vec or None,
                # ⚠️ 只有【现算】的才敢写模型名。复用 versions.embedding 时记
                # NULL —— 那张表没有模型标记, 来路无法证明, 而贴一个错标签的
                # 后果是查重安静地拿垃圾数当结论。NULL 的行会被比对排除, 并且
                # 能被 reembed 找到重算, 是个有出口的状态。(codex review · #65 P1)
                "embedding_model": dedup.EMBEDDING_MODEL if attested else None,
                "opening_hash": fp.opening_hash(body),
                "ngram_hashes": fp.ngram_hashes(body),
                "angle_key": None,   # 历史稿不是发牌产出的, 没有坐标
            })
        written += store.write_fingerprints(client, payload)

    if only_version_ids is not None:
        pages = [store.legacy_version_rows_for(client, project_id, only_version_ids)]
        found = {str(r.get("version_id")) for r in pages[0]}
        not_final = sorted(str(v) for v in only_version_ids if str(v) not in found)
    else:
        pages, not_final = store.legacy_version_pages(client, project_id), []
    for page in pages:
        total += len(page)
        for r in page:
            if r.get("version_id") in done_ids:
                already += 1
                continue
            pending.append(r)
            todo_seen += 1
            if len(pending) >= chunk:
                _flush()
                if progress:
                    # 流式下没有事先算好的分母 —— 报的是【已处理 / 已发现待回填】,
                    # 分母会随着翻页往上走。CLI 那边的文案已经跟着改了。
                    progress(processed, todo_seen)
    _flush()
    if progress and todo_seen:
        progress(processed, todo_seen)

    extra = {"not_final": not_final} if only_version_ids is not None else {}
    if not total:
        return {"total": 0, "already": 0, "written": 0, "embedded": 0,
                "reused_embeddings": 0, "missing_embeddings": 0, **extra}
    if not todo_seen:
        return {"total": total, "already": already, "written": 0, "embedded": 0,
                "reused_embeddings": 0, "missing_embeddings": 0, **extra}

    out = {**extra, 
        "total": total, "already": already, "written": written,
        "embedded": reused + computed,
        "reused_embeddings": reused, "computed_embeddings": computed,
        "missing_embeddings": missing,
    }
    if missing:
        out["note"] = (
            f"{missing}/{written} 条没有标题向量"
            + ("(GOOGLE_API_KEY 未配或 embedding 调用失败)。" if not can_embed or computed == 0
               else "。")
            + "这些历史稿只参与确定性查重(开头精确 + 四字串重合), "
              "同角度换说法的标题比不出来。配好 embedding 后跑 "
              "`deskcore.cli reembed --project <id>` 给它们补上 —— 重跑 backfill "
              "不会重复写入, 但补向量是 reembed 的活。")
    if reused:
        # 复用的那些没有模型标记, 所以**不参与**标题语义比对。不说出来的话
        # "embedded: N" 看着像全都能比, 而实际能比的只有 computed 那部分 ——
        # 又一次"写着已经有了, 实际没有"。(codex review · #65 P1)
        out["unattested_embeddings"] = reused
        out["unattested_note"] = (
            f"{reused} 条复用了 versions.embedding 的历史向量。那张表【没有模型"
            f"标记】, 来路无法证明, 所以按 embedding_model=NULL 写入 —— 它们"
            f"**不参与**标题语义比对。跑 `deskcore.cli reembed --project <id>` "
            f"用当前模型({dedup.EMBEDDING_MODEL})重算之后才会生效。")
    return out


# ══════════════════════════════════════════════════════════════════════
# 部署自检 —— 这个库到底跑到第几个迁移了
# ══════════════════════════════════════════════════════════════════════
#
# ── 为什么非有这一段不可 ──────────────────────────────────────────────
#
# `migrations/README.md` 写着「五个迁移都设计成不跑也不会坏」。那句话是真的,
# 代价却是**没跑这件事在运行期完全看不见**: 004/005 缺席只埋一行 telemetry 就
# 退回慢路径, 短稿照搬长稿从此抓不到; 006 缺席则是另一种 —— 现有工作台每一次
# 「通过 / 打回」都会撞上 PostgREST 的 `column ... does not exist`。
#
# 这正是本仓反复栽的那个形状(runbook §5「文档与实际不一致」整节都是它):
# 文字写着已经有了, 实际没有, 而且不报错。2026-08-26 实测生产库
# (kduysqedr) 的结果是 **只跑了 001** —— 而 runbook §0 当时写的是
# 「schema 也上了生产」。查一次库就知道, 但在这之前没有任何一条命令能查。
#
# ── 三条实现纪律 ──────────────────────────────────────────────────────
#
# 1. **判据必须与真正消费它的代码同源。** 这里一律走 `store.rpc_missing`,
#    不另写一套字符串匹配。deskcore.md §4.2 记过反例: /health 自己读一遍 env,
#    于是回显着一个从未被调用过的模型名, 配错依然当场看不见。
#
# 2. **探测一律只读。** 写类 RPC 用「空 `_rows`」调 —— 那时函数体的 FOR 循环
#    一次都不进(见 migrations/005 的函数体), 只取一次事务级 advisory lock,
#    不写任何行。CAS 那个用 nil UUID + 不可能匹配的 witness, UPDATE 命中 0 行。
#
# 3. **探不到的要说"探不到", 不许猜。** 003 建的是唯一索引, PostgREST 看不见
#    索引 —— 所以它报 `unprobeable` 并把该跑的 SQL 一起交出来, 而不是按
#    "别的都在, 它八成也在" 蒙一个 applied。蒙对了没人受益, 蒙错了正好复现
#    这一整段想根治的那个失败形态。

# 匹配不到任何真实行的 UUID。探测只读的前提之一 —— 用它当 project_id/user_id,
# 就算某个探测函数真的会写, 它也没有行可写。
_PROBE_NIL_UUID = "00000000-0000-0000-0000-000000000000"

# 一定不等于任何一份 calibration_notes 的 md5(md5('') 是 d41d8c...)。
_PROBE_IMPOSSIBLE_MD5 = "0" * 32

# 001 建的四张表, 以及探它们用的那一列。四张表都有 ``project_id``(它们全都
# 挂在项目下), 这不是巧合而是设计 —— 但**别把它当理所当然**: 见下面探测处的
# 注释, 用 ``id`` 探的第一版在 user_calibration_notes 上就是错的。
_MIGRATION_001_TABLES = ("angle_ledger", "draft_fingerprints",
                         "user_calibration_notes", "style_edits")
_MIGRATION_001_PROBE_COLUMN = "project_id"

# backfill 自己那条路的上限(``store.legacy_version_pages`` 的默认 limit)。
# backfill_gap 刻意**不**用它扫描, 只用它判"这个项目大到 backfill 追不平了"。
_BACKFILL_DEFAULT_CAP = 5000

# 唯一一个"不跑就当场坏"的迁移 —— 其余几个缺席都是降级 + 留痕。所以它在补救
# 清单里必须排最前面, 与 runbook 的 `006 → 002 → 003 → 004 → 005` 一致。
MIGRATION_RUN_FIRST = "006_item_decision_provenance.sql"

# 缺 GRANT 的唯一补救出口。denied 状态**一律**指向这里, 不管报 denied 的那条
# 探测挂在哪个迁移名下 —— 见 migration_state 末尾对这条口径的完整说明。
MIGRATION_GRANTS = "007_deskcore_table_grants.sql"

MIGRATION_UNPROBEABLE_SQL = (
    "select indexname from pg_indexes where schemaname='autowriter' "
    "and indexname='versions_item_version_uniq';"
)

# 008 换的是**函数体**, 签名和返回列一个字没动 —— 从 PostgREST 这一面看,
# 跑没跑过完全一样。所以只能交出这句 SQL, 不许蒙。
MIGRATION_EMBEDDING_ISOLATION = "008_embedding_model_isolation.sql"

# 009 建两张表 + 两个跨 schema 的 RPC。表探列名取 tv_project_id(两张都有)。
MIGRATION_TV_LINKS = "009_tv_links.sql"
_MIGRATION_009_TABLES = ("tv_project_map", "tv_note_links")   # ingest_locks 单独探(列名不同)
_MIGRATION_009_PROBE_COLUMN = "tv_project_id"
# 010 开的是 RLS, PostgREST 探不到(service_role 绕 RLS, 开没开读起来一样)。
MIGRATION_TV_LINKS_RLS = "010_tv_links_rls.sql"
MIGRATION_010_PROBE_SQL = (
    "select relname, relrowsecurity from pg_class c join pg_namespace n on n.oid=c.relnamespace "
    "where n.nspname='autowriter' and relname in ('tv_project_map','tv_note_links','ingest_locks');"
)
# 011 建一个视图(发牌台账 → 版本 → TV 笔记 → tier)。PostgREST 能直接读视图, 探得到。
MIGRATION_ANGLE_OUTCOMES = "011_angle_outcomes_view.sql"
_MIGRATION_011_VIEW = "v_angle_outcomes"
# 012 给 items 加 decision_note / decided_within_s 两列, 并让 decision_source 的 CHECK
# 多认 human_via_agent(审计 A-01)。列探得到; CHECK 从 PostgREST 探不到(要写才知道),
# 用列当代理 —— 两者在同一个事务里, 不存在只跑了一半的中间态。
MIGRATION_REVIEW_PROVENANCE = "012_review_via_agent_provenance.sql"
# 013 建 tv_edit_diffs / tv_edit_digest_acks 两张表, 并让 tv_note_links 的 match_kind 多认 'edited'(D-120)。
# 表探得到; CHECK 同 012 用表当代理(同一个事务)。
MIGRATION_TV_EDITS = "013_tv_edits.sql"
# 014 给 tv_edit_diffs 加 diff_rev(差异的口径版本, 话题标签不算正文之后旧行要重算)。
MIGRATION_TV_EDIT_REV = "014_tv_edit_diff_rev.sql"
# 015 建 rule_compiles(规则编译结果的缓存, D-121)。表探得到。
MIGRATION_RULE_COMPILES = "015_rule_compiles.sql"
# 016 换 deskcore_tv_notes 的函数体(不返回 TV v_notes_vanished 里的篇), 签名和返回列没动 —— 同 008, 探不到。
# 第二列是那张视图在不在: 视图不在时 016 照旧全给, 函数体对了也不起作用。
MIGRATION_TV_NOTES_VANISHED = "016_tv_notes_skip_vanished.sql"
# 017 给 tv_note_links 加 tv_text_fp(W-34: TV 正文的指纹), 建 deskcore_tv_clear_lineage(撤回写作台自己写进 TV 的血缘)。
# 列和 RPC 都探得到(RPC 用空 _links, 一行不碰)。
MIGRATION_TV_TEXT_FP = "017_tv_link_text_fp.sql"
# 018 建 draft_snapshots(W-38: 查重时记下的底稿, tv-sync 拿飞书的帖来对)。表探得到。
MIGRATION_DRAFT_SNAPSHOTS = "018_draft_snapshots.sql"
# 019 换 deskcore_check_drafts / deskcore_commit_fingerprints 取候选的那一步(先走四字串的 GIN 索引、再筛项目, W-21),
# 签名和返回列没动 —— 同 008 / 016, 探不到。两个记号缺一个就退回慢路(MATERIALIZED 挡项目条件下推, (SELECT ng) 对计划器
# 藏起数组的值), 所以两列都查; 先剥注释(注释里也写着这两个词)。
MIGRATION_DEDUP_GIN_FIRST = "019_dedup_gin_first.sql"
MIGRATION_019_PROBE_SQL = (
    "select p.proname, "
    r"regexp_replace(p.prosrc, '--[^\n]*', '', 'g') like '%cand AS MATERIALIZED (%' as gin_first, "
    r"regexp_replace(p.prosrc, '--[^\n]*', '', 'g') like '%f.ngram_hashes && (SELECT ng)%' as array_hidden "
    "from pg_proc p join pg_namespace n on n.oid=p.pronamespace "
    "where n.nspname='autowriter' and p.proname in ('deskcore_check_drafts','deskcore_commit_fingerprints');"
)
# 023 给 deskcore_check_drafts / deskcore_commit_fingerprints 加计划器开关 enable_seqscan = off(指纹表大了以后计划器
# 绕开 GIN、走全表顺序扫描, 一批 5 篇超过 PostgREST 的 8 秒上限)。函数体、签名都没动, PostgREST 读不到 proconfig —— 探不到。
MIGRATION_DEDUP_NO_SEQSCAN = "023_dedup_no_seqscan.sql"
MIGRATION_023_PROBE_SQL = (
    "select p.proname, coalesce(p.proconfig && array['enable_seqscan=off','enable_seqscan=false'], false) as no_seqscan "
    "from pg_proc p join pg_namespace n on n.oid=p.pronamespace "
    "where n.nspname='autowriter' and p.proname in ('deskcore_check_drafts','deskcore_commit_fingerprints');"
)
# 025 建 rule_edits(规则改动留痕, 只追加)+ 改档位 / 撤销两个函数(只授 service_role)。表和函数探得到;
# 挡改、删、清空的两个触发器 PostgREST 看不见 —— 同 021 的触发器, 报 unprobeable 并交出 SQL(两行、都是 A)。
MIGRATION_RULE_EDITS = "025_rule_edits.sql"
_MIGRATION_025_TABLE = "rule_edits"
_MIGRATION_025_PROBE_COLUMN = "id"       # 只取编号: before / after 里是规则原文, doctor 不读
# 两个函数的探测参数: 没有默认值的那几个, 全是 NULL(为什么写不了东西见 migration_state 里 025 那段)
_MIGRATION_025_RPC_ARGS = {
    "deskcore_rule_set_state": {"_memory_id": None, "_project_id": None, "_user_id": None,
                                "_fields": None, "_via": None, "_by_name": None},
    "deskcore_rule_undo": {"_edit_id": None, "_project_id": None, "_user_id": None,
                           "_via": None, "_by_name": None},
}
_MIGRATION_025_GUARD = "via must be page or chat"
# 025 / 027 规则改动那几行 doctor 的「缺了会怎样」(2026-12-10 起规定页的停用 / 恢复用它们, 12-11 起「最近改过的」和撤销也用,
# 12-11 起对话里的 set_rule_state 也用 deskcore_rule_set_state 留痕(via='chat'); 缺了对话那一路退回直写, 照样改得了、不留痕)
RULE_EDITS_IMPACT = ("规定页的停用 / 恢复和「最近改过的」撤销用它, 对话里改档位也靠它留痕; 缺了页面上的按钮点了会说"
                     "『这个链接现在不能改规则』, 「最近改过的」那一块写「这次没读到」, 对话里照样改得了, 只是不留痕")
MIGRATION_025_PROBE_SQL = (
    "select tgname, tgenabled, tgfoid = to_regproc('autowriter.deskcore_rule_edits_append_only') as fn_ok "
    "from pg_trigger where tgrelid = to_regclass('autowriter.rule_edits') "
    "and tgname in ('rule_edits_append_only','rule_edits_no_truncate');"
)
# 026 建 deskcore_strategy_current(写作台读 TV 的 strategy.v_current, 只回摘要)。RPC 探得到: 全零的 UUID 对不上
# 任何项目, 回空, 不写东西。TV 那份没跑时它也回空 —— 那要看 TV 那边, 这条只说 026 跑没跑。
MIGRATION_STRATEGY_CURRENT = "026_strategy_current.sql"
# 027 给 memories 加 layer 列(team / personal, W-76 / D-208)并在同一事务里升级 deskcore_save_style_cas(6 参)、
# deskcore_rule_set_state(10 参)、deskcore_rule_undo(8 参)。列和 6 参 RPC 都探得到(全在同一事务里)。
MIGRATION_WRITER_LAYERS = "027_writer_layers.sql"
# 2026-12-10 规定页上停用 / 恢复调的是 10 参的 deskcore_rule_set_state: 另探一次带上 027 才有的几个参数名, 全是 NULL ——
# 只跑过 025 的库上 PostgREST 找不到这个签名(PGRST202, 报 missing), 跑过 027 的撞上第一句 `_via` 为空(22023), 写不了东西。
_MIGRATION_027_RULE_SET_STATE_ARGS = {
    "_memory_id": None, "_project_id": None, "_user_id": None, "_fields": None, "_via": None, "_by_name": None,
    "_expect": None, "_by_key": None, "_team_id": None, "_team_rule_admin": None,
}
# 2026-12-11 「最近改过的」里的撤销调的是 8 参的 deskcore_rule_undo: 同上, 8 个参数名全带上、全是 NULL(027 函数体第一句同样是
# `_via` 为空就报 22023, 在读、锁、写之前)
_MIGRATION_027_RULE_UNDO_ARGS = {
    "_edit_id": None, "_project_id": None, "_user_id": None, "_via": None, "_by_name": None,
    "_by_key": None, "_team_id": None, "_team_rule_admin": None,
}
# 028 建存稿批量辅助 RPC(deskcore_consume_angles / deskcore_supersede_snapshots, Card I)。空数组入参在触表前即返回 0 行。
MIGRATION_BATCH_COMMIT_HELPERS = "028_batch_commit_helpers.sql"
# 020 给 tv_note_links 加回流闸的四列(origin / gate / gate_reasons / gate_at)。列探得到。
MIGRATION_TV_LINK_GATE = "020_tv_link_gate.sql"
MIGRATION_STYLE_CAS = "021_style_distillation_cas.sql"
# 022 给 draft_snapshots 加 lesson_exposure(这次查重的那一场看到了哪几张经验卡、哪几条规律)。列探得到。
MIGRATION_LESSON_EXPOSURE = "022_lesson_exposure.sql"
# 024 建 project_context(项目背景卡: 团队贴的资料一版一行, 三省六部整理成卡)。表探得到。
MIGRATION_PROJECT_CONTEXT = "024_project_context.sql"
# 029 建行业知识库的三张表(knowledge_packs / knowledge_entries / knowledge_revisions, §3.60, D-238)。表探得到。
MIGRATION_KNOWLEDGE = "029_knowledge.sql"
# 030 建自动起草知识包的单子(knowledge_draft_jobs, §3.61, D-238 续)。表探得到。
MIGRATION_KNOWLEDGE_DRAFTS = "030_knowledge_drafts.sql"
# 031 建 deskcore_check_drafts_excluding(改稿查重时排除旧版, 在库里比)。RPC 探得到: 空数组一篇都不比, 回空。
MIGRATION_DEDUP_EXCLUDE = "031_dedup_exclude_versions.sql"
# 032 建 flow_signals / flow_snapshot(首页工作流图要的数, GET /ops/flow 用)。前一个探得到: 不认得的词直接回 {}, 一张表都不读;
# 后一个和它在同一个文件、同一个事务里建, 不另探。
MIGRATION_FLOW_SIGNALS = "032_flow_signals.sql"
# 033 只换 flow_signals 里五个数的数法, 签名和键没动, 从调用侧看不出跑没跑过(同 016 / 019)。认它新加的那个条件。
MIGRATION_FLOW_COUNTING = "033_flow_signals_counting.sql"
MIGRATION_033_PROBE_SQL = (
    "select p.prosrc like '%b.raw_elem IS DISTINCT FROM%' as counts_by_033 "
    "from pg_proc p join pg_namespace n on n.oid=p.pronamespace "
    "where n.nspname='autowriter' and p.proname='flow_signals';"
)
MIGRATION_016_PROBE_SQL = (
    "select p.prosrc like '%v_notes_vanished%' as skips_vanished, "
    "to_regclass('truth_vault.v_notes_vanished') is not null as view_present "
    "from pg_proc p join pg_namespace n on n.oid=p.pronamespace "
    "where n.nspname='autowriter' and p.proname='deskcore_tv_notes';"
)
MIGRATION_008_PROBE_SQL = (
    "select prosrc like '%f.embedding_model = _model%' as has_model_filter "
    "from pg_proc p join pg_namespace n on n.oid=p.pronamespace "
    "where n.nspname='autowriter' and p.proname='deskcore_check_drafts';"
)


def _probe_ok(fn, *, predicate=None) -> tuple[str, str]:
    """跑一个只读探测。返回 (state, note)。

    判据说"这个对象不存在"→ ``missing``; 其余异常 → ``error``(**不是**
    missing) —— 权限、参数、库故障被当成"迁移没跑"正是 store.py 里那一大段
    注释在防的事。

    ⚠️ **两种判据, 按探的是什么分**(codex review · #63, 实测确认):

      · **RPC** 探测用 ``store.rpc_missing``(默认) —— 与运行期降级用的**同一个**
        函数。同源是这里的重点: 自检说"RPC 在", 运行期就不该判它不在。
      · **表 / 列** 探测用 ``store.schema_object_missing`` —— 因为
        ``rpc_missing`` 对缺表返 False: PostgREST 回的是 ``PGRST205
        Could not find the table ... in the schema cache``, 三个条件一个都不沾。
        照旧用它的话, 一个**真的没跑 001** 的库会被报成 ``error`` 并写着
        "不是「没跑迁移」" —— 正好说反, 而这个命令存在的全部意义就是别说反。
        表/列这一路没有运行期对应物(运行期不该因为缺表就降级), 所以宽一档不
        破坏同源那条纪律。

    ⚠️ **"没授权"在两种判据之前先被拎出来, 报成 ``denied``。**
    ``42501 permission denied for table`` 说的是"表建出来了, 但 GRANT 没发",
    它既不是 missing(对象在)也不该混进 error(它有确定的补救 SQL: 007)。
    不单独分一档的话, 一个**只缺 GRANT** 的库会让 001 那几条表探测全报
    ``error`` 并写着"不是「没跑迁移」", 而同一份输出里 007 报 missing ——
    自检工具给出互相矛盾的结论, 比它不存在更坏(与 codex #63 那条同一个道理)。
    """
    check = predicate or store.rpc_missing
    try:
        fn()
    except Exception as exc:                       # noqa: BLE001 — 探测就是要看异常
        if store.table_permission_denied(exc):
            return "denied", f"{type(exc).__name__}: {exc}"[:200]
        if check(exc):
            return "missing", f"{type(exc).__name__}: {exc}"[:200]
        return "error", (f"探测本身失败(不是「没跑迁移」): "
                         f"{type(exc).__name__}: {exc}"[:200])
    return "applied", "ok"


def _probe_signature(client, name: str, wide: dict, narrow: dict,
                     wide_tag: str, narrow_tag: str) -> tuple[str, str]:
    """先按新签名调, 报"找不到"再按旧签名调 —— 与 store.py 的两处同一套路。

    区分"函数完全不存在"和"函数在、但还是旧签名"是这里的全部意义:
    PostgREST 对**参数对不上**的报错文本里也带 ``does not exist``, 只看一次
    调用会把"库停在 004"误报成"001 都没跑"(审计 COR-014 记过这个坑)。
    """
    state, note = _probe_ok(lambda: client.rpc(name, wide).execute())
    if state != "missing":
        return (wide_tag if state == "applied" else state), note
    state, note = _probe_ok(lambda: client.rpc(name, narrow).execute())
    if state == "applied":
        return narrow_tag, "函数在, 但还是旧签名"
    return state, note


def migration_state(client) -> dict:
    """逐个探测: 这个库跑到第几个迁移了, 缺的那些各自会怎样。

    只读。返回 ``{"ok": bool, "checks": [...], "missing": [...],
    "unprobeable": [...]}``; ``checks`` 每项带 ``migration`` / ``state`` /
    ``impact``, 让人不必翻文档就知道缺了要紧不要紧。

    ``ok`` 的口径是**没有一项 missing 或 error**。``unprobeable`` 不算不 ok
    —— 探不到不等于没跑, 把它算进去会让这条命令永远报红, 而永远报红的检查
    等于没有检查。
    """
    checks: list[dict] = []

    def _add(migration: str, what: str, state: str, note: str, impact: str) -> None:
        checks.append({"migration": migration, "probe": what,
                       "state": state, "note": note, "impact": impact})

    # ── 001: 四张表 + items.updated_at ──
    #
    # ⚠️ 取的列是 ``project_id`` 而不是 ``id``。``user_calibration_notes`` 的
    # 主键是 ``(project_id, user_id)`` —— **它没有 id 列**。探一个不存在的列,
    # PostgREST 报的是 `column "id" does not exist`, 而那句话正好被
    # ``rpc_missing`` 认成"迁移没跑" —— 于是在一个 001 明明跑过的库上报 missing,
    # 把人打发去重跑一遍迁移。这个探测器存在的全部意义就是不出这种错。
    #
    # 第一版就是 ``.select("id")``, 而假件不校验列名, 所以测试给了个假的绿 ——
    # 与审计 §0.5 那条"录音机记得不够细, 得到的绿是假的"同一件事。现在
    # ``tests/test_migration_doctor.py`` 会去 001 的 SQL 里核对这个列真的存在。
    for table in _MIGRATION_001_TABLES:
        state, note = _probe_ok(
            lambda t=table: client.table(t)
            .select(_MIGRATION_001_PROBE_COLUMN).limit(1).execute(),
            predicate=store.schema_object_missing)
        _add("001_deskcore.sql", f"表 {table}", state, note,
             "deskcore 整个不可用")
    state, note = _probe_ok(
        lambda: client.table("items").select("id,updated_at").limit(1).execute(),
        predicate=store.schema_object_missing)
    _add("001_deskcore.sql", "items.updated_at", state, note,
         "TV 的 sync_autowriter_decisions_to_prepublish 会降级回只按 created_at, "
         "迟到的人工决策重新开始漏收")

    # 001 建的还有这个 RPC —— 漏探它的代价是**静默的**: 表都在, doctor 报
    # "001 到位", 而 store.reserve_angles 每次都判 RPC 不存在、降级成非原子发牌,
    # 于是两个人同时发牌能拿到同一组角度坐标, 两边都报成功。部分/手工部署或
    # schema 漂移下这是会发生的。(codex review · #63)
    #
    # ``_want: 0`` 是可证明的 no-op: 函数体第一句就是 `IF _want <= 0 THEN
    # RETURN; END IF;`, 连 advisory lock 都还没取。
    state, note = _probe_ok(lambda: client.rpc("deskcore_reserve_angles", {
        "_project_id": _PROBE_NIL_UUID,
        "_candidates": [],
        "_drawn_by": _PROBE_NIL_UUID,
        "_want": 0,
        "_avoid_days": 30,
    }).execute())
    _add("001_deskcore.sql", "deskcore_reserve_angles", state, note,
         "发牌退回非原子路径 —— 两人同时发牌可能拿到同一组角度坐标, "
         "而两边都报成功(台账事后也看不出来)")

    # ── 002: CAS RPC。nil 项目 + 不可能匹配的 witness → UPDATE 命中 0 行 ──
    state, note = _probe_ok(lambda: client.rpc("update_calibration_notes_cas", {
        "_project_id": _PROBE_NIL_UUID,
        "_expected_md5": _PROBE_IMPOSSIBLE_MD5,
        "_notes": "",
    }).execute())
    _add("002_calibration_cas.sql", "update_calibration_notes_cas", state, note,
         "长笔记(>4000 字级)的自动学习静默停摆 —— 四条学习路径全部不再写回, "
         "而且不报错")

    # ── 003: 唯一索引。PostgREST 看不见索引, 只能交出 SQL ──
    _add("003_versions_unique_num.sql", "versions_item_version_uniq (唯一索引)",
         "unprobeable",
         "PostgREST 读不到 pg_indexes; 用 SQL Editor 跑: " + MIGRATION_UNPROBEABLE_SQL,
         "少了数据库层对重复 version_num 的保护(应用层重试本身不依赖它)")

    # ── 004: 指纹计数 RPC ──
    state, note = _probe_ok(lambda: client.rpc(
        "deskcore_fingerprint_counts",
        {"_project_ids": [_PROBE_NIL_UUID]}).execute())
    _add("004_deskcore_check_pushdown.sql", "deskcore_fingerprint_counts",
         state, note, "list_projects 退回逐项目 count(2N+1 次查询)")

    # ── 004/005: check 的两版签名 ──
    state, note = _probe_signature(
        client, "deskcore_check_drafts",
        wide={"_project_id": _PROBE_NIL_UUID, "_rows": [],
              "_contain_min_sample": fp.CONTAIN_MIN_SAMPLE},
        narrow={"_project_id": _PROBE_NIL_UUID, "_rows": []},
        wide_tag="applied", narrow_tag="old_signature")
    _add("005_deskcore_containment.sql", "deskcore_check_drafts(3 参)",
         state, note,
         "缺席→查重退回 Python 逐对比对(慢, 回到 4000 条上限); "
         "旧签名→包含度那一路不发言, **短稿整段照搬长稿在 check 这一关拦不住**")

    # ── 001/005: commit 的两版签名。空 _rows 时函数体的 FOR 一次都不进 ──
    state, note = _probe_signature(
        client, "deskcore_commit_fingerprints",
        wide={"_project_id": _PROBE_NIL_UUID, "_rows": [],
              "_user_id": _PROBE_NIL_UUID,
              "_ngram_hard": fp.NGRAM_JACCARD_HARD,
              "_contain_hard": fp.NGRAM_CONTAIN_HARD,
              "_contain_min_sample": fp.CONTAIN_MIN_SAMPLE},
        narrow={"_project_id": _PROBE_NIL_UUID, "_rows": [],
                "_user_id": _PROBE_NIL_UUID,
                "_ngram_hard": fp.NGRAM_JACCARD_HARD},
        wide_tag="applied", narrow_tag="old_signature")
    _add("005_deskcore_containment.sql", "deskcore_commit_fingerprints(6 参)",
         state, note,
         "缺席→定稿退回直插, check/commit 之间的竞态窗口重新打开; "
         "旧签名→竞态仍关着, 但写入侧不做包含度重查")

    # ── 006: 决策出处三列。⚠️ 这一条不跑是**硬失败**, 不是降级 ──
    state, note = _probe_ok(lambda: client.table("items")
                            .select("id,decision_source,reviewer_id,decided_at")
                            .limit(1).execute(),
                            predicate=store.schema_object_missing)
    _add("006_item_decision_provenance.sql", "items 的决策出处三列", state, note,
         "⚠️ 硬失败: db.update_item_status 无条件写这三列, 缺列会让现有工作台的"
         "「通过 / 打回」、硬规则自动标记、查重自动标记**全部报错**。"
         "这个迁移与其它几个不同, **不是可选的**")

    # ── 007: 四张表的表级 GRANT。⚠️ 也是**硬失败** ──
    #
    # 探的是"读得到吗", 不是"表在吗" —— 上面 001 那几条已经回答了后者, 而
    # 2026-08-26 首次真部署证明这两件事**不是一回事**: 表全在, doctor 全绿,
    # /health 全绿, 而 deskcore 除 list_projects 外每个工具都挂在
    # `42501 permission denied for table draft_fingerprints`。
    #
    # 为什么 001 那几条探测挡不住这个: 它们跑在同一个 service_role 上、报的是
    # 同一个 42501 —— 现在由 _probe_ok 统一识别成 denied, 所以两边给的是同一个
    # 结论, 补救指向同一个文件。这里再单列一条, 是为了让"缺 GRANT"在
    # missing 清单里有个**编号**可跑, 而不是只留一句 note 让人自己想办法。
    #
    # 用 draft_fingerprints 当代表: 四张表在 001 / 007 里是同一条 GRANT 语句
    # 发的, 不存在只授权了其中一张的中间态。
    #
    # ⚠️ **四个权限都要探, 不能只探 SELECT。**(codex review · #65)
    # 只探读的话, 一个"读得到但写不进"的库(手工补授权补漏了 / 后来被人收回过)
    # 会报全绿, 而定稿入库、发牌、存个人笔记照旧在 42501 上挂 —— 正好是这条
    # 检查存在的理由的反面。007 承诺四个权限, 就得验四个。
    #
    # 怎么在【不写一行】的前提下探写权限(与本节第 2 条纪律一致)。
    #
    # ⚠️ 关键在于三个探测都必须是**逻辑上不可能生效**的, 而不是"大概不会命中"。
    # 这是对着生产库跑的命令, "nil UUID 应该没有对应行"这种概率论不够格 ——
    # 真有那么一行的话, UPDATE 会清空它的标题、DELETE 会把它删掉。
    #
    #   · INSERT —— payload 是 ``{"project_id": None}``, 而这一列是 NOT NULL。
    #                权限检查在约束检查【之前】, 所以没权限报 42501, 有权限报
    #                23502(非空约束)。**无论库里有什么数据, 它都插不进去。**
    #   · UPDATE / DELETE —— 过滤是 ``id = X AND id <> X``, 对任何一行都是假。
    #                有权限就是成功的空操作, 没权限才报 42501。
    #
    # tests 里有两条断言守着: 一条钉住这三个形态(哪天谁把矛盾条件改成普通
    # 过滤, 这个自检命令就成了删库命令); 一条让假件真的模拟 NOT NULL ——
    # 探测的安全性靠的是那条约束, 假件不模拟它, 测试给的绿就是假的。
    _grant_probes = (
        ("SELECT", lambda t: t.select(_MIGRATION_001_PROBE_COLUMN).limit(1)),
        ("INSERT", lambda t: t.insert({"project_id": None})),
        ("UPDATE", lambda t: t.update({"title": ""})
                              .eq("id", _PROBE_NIL_UUID)
                              .neq("id", _PROBE_NIL_UUID)),
        ("DELETE", lambda t: t.delete()
                              .eq("id", _PROBE_NIL_UUID)
                              .neq("id", _PROBE_NIL_UUID)),
    )
    for priv, build in _grant_probes:
        state, note = _probe_ok(
            lambda b=build: b(client.table("draft_fingerprints")).execute(),
            predicate=store.schema_object_missing)
        if priv == "INSERT" and state in ("error", "missing"):
            # 有权限时 INSERT 必然挂在非空约束上 —— 那**正是通过**, 不是故障。
            # (也认 23503: 万一哪天这一列不再是 NOT NULL, 外键仍然会拦下。)
            if any(k in note.lower() for k in
                   ("23502", "23503", "not-null", "not null", "foreign key")):
                state, note = "applied", "ok(约束拦下, 说明 INSERT 权限是有的)"
        if state == "missing":
            # 表本身还不在 = 001 都没跑, 上面那几条已经在喊了。这里再喊一遍
            # "007 也缺"只会让人以为要跑两个 —— 而 001 里已经含着同一条 GRANT。
            state, note = "unprobeable", ("001 的四张表还不在, 先跑 001 "
                                          "(它里面已经含着这条 GRANT)")
        _add(MIGRATION_GRANTS,
             f"draft_fingerprints 的 {priv} 权限", state, note,
             "⚠️ 硬失败: service_role 绕过 RLS 但**不绕过表级 GRANT**。缺了它, "
             "deskcore 除 list_projects 外每个工具都在 42501 permission denied 上挂, "
             "而 /health 仍然全绿(它探的是连得上, 不是访问得了)")

    # ── 008: 标题语义比对按 embedding 模型隔离 ──
    #
    # PostgREST 看不见函数体, 所以"这一版有没有那句过滤"从这一面探不到 ——
    # 与 003 的唯一索引同类, 如实报 unprobeable 并把该跑的 SQL 交出来。
    #
    # ⚠️ **别用"函数在不在"冒充这条。** 008 是 CREATE OR REPLACE, 签名和返回列
    # 一个字都没动 —— 跑没跑过, 从调用侧看**完全一样**, 直到某天有人换了模型
    # 才发现比对一直是混着算的。蒙一个 applied 正好复现这套东西要根治的形态。
    _add(MIGRATION_EMBEDDING_ISOLATION,
         "deskcore_check_drafts 按模型过滤(函数体)",
         "unprobeable",
         "PostgREST 读不到函数体; 用 SQL Editor 跑: " + MIGRATION_008_PROBE_SQL,
         "缺席→标题语义那一路把【别的模型产的】历史向量也算进来。跨模型的余弦"
         "是噪声: 既会放过真重复, 也会误杀无关稿, 而 semantic_degraded 照报 "
         "false —— 失灵的同时还说自己跑过了")

    # ── 009: TV 对照的两张表 + 读 TV 的 RPC。只读探测: 表 select 1 行, RPC 用一个
    #    不存在的 TV 项目名(返回空集; 库里没有 truth_vault 时函数自己返回空)。
    for table in _MIGRATION_009_TABLES:
        state, note = _probe_ok(
            lambda t=table: client.table(t)
            .select(_MIGRATION_009_PROBE_COLUMN).limit(1).execute(),
            predicate=store.schema_object_missing)
        _add(MIGRATION_TV_LINKS, f"表 {table}", state, note,
             "tv-sync 整个不可用: TV 的笔记认不回写作台的版本, 已发未入库的稿子"
             "补不进指纹库, 「爆没爆」回不到写作台")
    state, note = _probe_ok(lambda: client.rpc("deskcore_tv_notes", {
        "_tv_project_id": "__doctor_probe__", "_since": None,
        "_after": None, "_limit": 1}).execute())
    _add(MIGRATION_TV_LINKS, "deskcore_tv_notes", state, note,
         "读不到 TV 的笔记 —— tv-sync 一条都对不了")
    # ── 016: 同一个 RPC 换了函数体(飞书里已删的篇不返回)。调用侧看跑没跑过完全一样 —— 与 008 同类, 如实报
    #    unprobeable 并交出 SQL。上面那条 applied 只说明 009 的签名在, 不说明 016 跑过。
    _add(MIGRATION_TV_NOTES_VANISHED,
         "deskcore_tv_notes 跳过飞书里已删的篇(函数体)",
         "unprobeable",
         "PostgREST 读不到函数体; 用 SQL Editor 跑(两列都该是 true): " + MIGRATION_016_PROBE_SQL,
         "缺席→飞书里已删的篇(TV 的 v_notes_vanished)tv-sync 每晚照样读回来重对: 项目有补录目标时, 其中对不上"
         "的会被当成新稿补录成副本、进那个项目的指纹库; 没有补录目标时每晚重写一遍 unmatched。不报错 —— "
         "所以在它跑过之前, 别把有已删篇的 TV 项目的补录目标打开(10-26: BJS_phase1)")
    # 回填 RPC: 空 _links → UPDATE 一行都不碰(codex #81: 只探读的那一半, 部署了一半
    # 的库会被报成 applied, 而 --write-tv 到运行时才炸)。
    state, note = _probe_ok(lambda: client.rpc("deskcore_tv_backfill_lineage",
                                               {"_links": []}).execute())
    _add(MIGRATION_TV_LINKS, "deskcore_tv_backfill_lineage", state, note,
         "tv-sync --write-tv 到运行时才失败: 对照写不回 TV 的 source_autowriter_*")
    # 补录锁: 表 + 放锁 RPC(nil 项目 + 探针专用 holder: 那一行逻辑上不可能存在,
    # DELETE 命中 0 行)。拿锁 RPC 不探 —— 探一次就真的会写一行。
    state, note = _probe_ok(
        lambda: client.table("ingest_locks").select("project_id").limit(1).execute(),
        predicate=store.schema_object_missing)
    _add(MIGRATION_TV_LINKS, "表 ingest_locks", state, note,
         "补录退回进程内锁: 服务进程与 tv-sync 进程重叠时同一批稿子会建两份身份")
    state, note = _probe_ok(lambda: client.rpc("deskcore_ingest_unlock", {
        "_project_id": _PROBE_NIL_UUID, "_holder": "__doctor_probe__"}).execute())
    _add(MIGRATION_TV_LINKS, "deskcore_ingest_unlock", state, note,
         "同上: 跨进程互斥失效(deskcore_ingest_lock 与它同一个迁移, 不单独探)")

    # ── 010: 009 那三张表开 RLS。PostgREST 这一面探不到 relrowsecurity(service_role
    #    绕 RLS, 开没开读起来一样), 与 003 / 008 同类: 如实报 unprobeable 并交出
    #    该跑的 SQL。漏跑不影响任何功能, 只是 Supabase advisor 会一直报。
    _add(MIGRATION_TV_LINKS_RLS,
         "tv_project_map / tv_note_links / ingest_locks 的 RLS",
         "unprobeable",
         "PostgREST 读不到 pg_class.relrowsecurity; 用 SQL Editor 跑: " + MIGRATION_010_PROBE_SQL,
         "功能不坏(anon 对这三张表没有表级 GRANT, service_role 绕 RLS); 差的是 "
         "Supabase advisor 一直报 rls_disabled, 以及以后谁给 anon 发了 GRANT 会一下子"
         "把整张表露出去")

    # ── 011: 发牌台账接上结果的视图。只读: select 1 行。
    #
    # ⚠️ 没授权要报 missing 并指向 011, **不走** denied → 007 那条聚合: 视图的 GRANT
    # 在 011 自己里面, 007 一行视图权限都不管, 指去跑 007 修不好它。PG 对视图报的是
    # "permission denied for view", table_permission_denied 不认它 —— 所以这里自己认。
    def _view_absent_or_ungranted(exc: Exception) -> bool:
        return (store.schema_object_missing(exc)
                or "permission denied for view" in str(exc).lower())
    state, note = _probe_ok(
        lambda: client.table(_MIGRATION_011_VIEW).select("ledger_id").limit(1).execute(),
        predicate=_view_absent_or_ungranted)
    if state == "denied" or (state == "missing" and "permission denied" in note.lower()):
        state, note = "missing", ("视图在, 但 service_role 没有 SELECT —— 重跑 011"
                                  "(它自己带 GRANT, 不是 007)。" + note)
    _add(MIGRATION_ANGLE_OUTCOMES, f"视图 {_MIGRATION_011_VIEW}", state, note,
         "发牌加权看不到结果(哪些坐标出了爆文); 不影响任何现有功能。⚠️ 视图不在也可能"
         "是跑 011 时库里还没有 truth_vault.notes —— 那时它只打一行 NOTICE 跳过, TV 落库"
         "之后重跑 011 即可")

    # ── 012: 人审出处补两列 + CHECK 多认 human_via_agent(审计 A-01) ──
    state, note = _probe_ok(lambda: client.table("items")
                            .select("id,decision_note,decided_within_s")
                            .limit(1).execute(),
                            predicate=store.schema_object_missing)
    _add(MIGRATION_REVIEW_PROVENANCE, "items 的 decision_note / decided_within_s 两列",
         state, note,
         "⚠️ 硬失败, 但只打 review_drafts: 它无条件写 human_via_agent + 这两列, 缺了"
         "每条都报 failed(db.update_item_status 会翻译成人话)")

    # ── 013: 人在发布前改了什么 + 'edited' 一档(D-120 / W-23) ──
    state, note = _probe_ok(lambda: (client.table("tv_edit_diffs").select("note_id, edited_sentences").limit(1).execute(),
                                     client.table("tv_edit_digest_acks").select("project_id").limit(1).execute()),
                            predicate=store.schema_object_missing)
    _add(MIGRATION_TV_EDITS, "表 tv_edit_diffs(含 edited_sentences 列) / tv_edit_digest_acks", state, note,
         "⚠️ 硬失败, 但只打两处: tv-sync 写 match_kind='edited' 的对照会被旧 CHECK 拒(整块 upsert 失败, "
         "那一块的对照当晚写不进去); 改动差异和每周摘要没有(tv-sync 对照照写、退出码 1; open_project 不带摘要)")

    # ── 014: 改动差异的口径版本 ──
    state, note = _probe_ok(lambda: client.table("tv_edit_diffs").select("note_id, diff_rev").limit(1).execute(),
                            predicate=store.schema_object_missing)
    _add(MIGRATION_TV_EDIT_REV, "tv_edit_diffs 的 diff_rev 列", state, note,
         "改动差异写不进去、每周摘要读不出来(tv-sync 对照照写、退出码 1; open_project 不带摘要)")

    # ── 017: 对照记 TV 正文的指纹 + 撤回自己写进 TV 的旧血缘(W-34) ──
    state, note = _probe_ok(lambda: client.table("tv_note_links").select("note_id, tv_text_fp").limit(1).execute(),
                            predicate=store.schema_object_missing)
    _add(MIGRATION_TV_TEXT_FP, "tv_note_links 的 tv_text_fp 列", state, note,
         "⚠️ 硬失败: tv-sync 读对照选不到这一列, 每个 TV 项目都失败、退出码 1、一行不写(不写错数据)。先跑 017 再部署代码")
    state, note = _probe_ok(lambda: client.rpc("deskcore_tv_clear_lineage", {"_links": []}).execute())
    _add(MIGRATION_TV_TEXT_FP, "deskcore_tv_clear_lineage", state, note,
         "tv-sync --write-tv 撤回不了 TV 里的旧血缘: TV 正文整篇换了的对照每晚报错、不挪(退出码 1), 差异先隔离")

    # ── 015: 规则编译结果的缓存(D-121) ──
    state, note = _probe_ok(lambda: client.table("rule_compiles").select("memory_id, sha, result").limit(1).execute(),
                            predicate=store.schema_object_missing)
    if state == "denied":
        state, note = "missing", "表在, 但 service_role 缺权限 —— 重跑 015(它自己带 GRANT, 不是 007)。" + note
    _add(MIGRATION_RULE_COMPILES, "表 rule_compiles", state, note,
         "可降级: compile-rules 和后台补编读不了缓存就报 error、一条都不发(不花编译的钱); check_rules 读不到编译结果"
         "就回 status=error、记日志(写手那边是这次规则没查成, 不是 500), 简报和存档不受影响")

    # ── 018: 查重时记下的底稿(W-38) ──
    state, note = _probe_ok(lambda: client.table("draft_snapshots")
                            .select("id, project_id, text_fp, promoted_at").limit(1).execute(),
                            predicate=store.schema_object_missing)
    if state == "denied":
        state, note = "missing", "表在, 但 service_role 缺权限 —— 重跑 018(它自己带 GRANT, 不是 007)。" + note
    _add(MIGRATION_DRAFT_SNAPSHOTS, "表 draft_snapshots", state, note,
         "可降级(但该先跑 018 再部署): check_drafts 照常判, 只是不记底稿(记 WARN); tv-sync 跳过底稿那一遍、照旧补录 —— "
         "模型没调 score_drafts 的稿子发出去以后认不回写作台(当外面写的补录成副本, 牌不销、没有改稿差异)")

    # ── 019: 查重取候选先走 GIN(W-21)。只换了两条函数的函数体, 调用侧看跑没跑过完全一样 —— 与 008 / 016 同类,
    #    如实报 unprobeable 并交出 SQL。缺席不影响结论, 只是慢, 所以不让报告变红。
    _add(MIGRATION_DEDUP_GIN_FIRST,
         "deskcore_check_drafts / deskcore_commit_fingerprints 取候选先走 GIN(函数体)",
         "unprobeable",
         "PostgREST 读不到函数体; 用 SQL Editor 跑(两行、四个 true): " + MIGRATION_019_PROBE_SQL,
         "缺席→查重的结论不变, 只是慢: 取候选按项目把历史指纹逐行比一遍, 耗时跟项目的历史条数涨(千行的项目每篇约 0.4 秒, "
         "10 篇一组在查重、入库前重查、入库写指纹三处各等 3~5 秒)")

    # ── 020: 回流闸 v1 的四列(每篇已发帖的来源和「能不能拿来学」的结论) ──
    state, note = _probe_ok(lambda: client.table("tv_note_links")
                            .select("note_id, origin, gate, gate_reasons, gate_at").limit(1).execute(),
                            predicate=store.schema_object_missing)
    _add(MIGRATION_TV_LINK_GATE, "tv_note_links 的回流闸四列(origin / gate / gate_reasons / gate_at)", state, note,
         "可降级: tv-sync 的最后一步读不到这四列就整步跳过(对照、补录照常, 退出码不变), 每篇已发的帖没有结论; 读结论的"
         "各处当作「没判过」, 行为和没有闸时一样。跑了之后当晚的 tv-sync 起开始记, 不用别的操作")

    # 021's empty-note guard runs before any lock or write. Only its exact validation error is success.
    def _style_cas():
        try:
            client.rpc("deskcore_save_style_cas", {
                "_project_id": None, "_user_id": None, "_notes": "",
                "_expected_updated_at": None, "_edit_ids": [],
            }).execute()
        except Exception as exc:
            if getattr(exc, "code", None) == "22023" and "notes must not be empty" in str(exc):
                return
            raise
    state, note = _probe_ok(_style_cas)
    _add(MIGRATION_STYLE_CAS, "deskcore_save_style_cas(空笔记探测, 不写行)", state, note,
         "可降级: 函数不在时 save_my_style 退回 021 之前的写法(整份覆盖、不比较版本, 两份任务前后脚写回时后写的盖掉先写的), "
         "服务日志里响一次警告; 跑过 021 之后自动改用比较版本的写法, 不用重新部署, 写手不用做什么")
    _add(MIGRATION_STYLE_CAS, "调校笔记的单调版本触发器", "unprobeable",
         "PostgREST 读不到触发器; SQL Editor 核验: SELECT pg_get_triggerdef(oid) "
         "FROM pg_trigger WHERE tgrelid='autowriter.user_calibration_notes'::regclass "
         "AND tgname='deskcore_user_calib_updated_at'; 应调用 deskcore_style_revision()",
         "触发器必须来自 021, 每次更新都前进; 缺席会使同事务内的旧版本仍可能被接受")

    # ── 022: 查重底稿上的曝光记录(这一场看到了哪几张经验卡、哪几条规律) ──
    state, note = _probe_ok(lambda: client.table("draft_snapshots")
                            .select("id, lesson_exposure").limit(1).execute(),
                            predicate=store.schema_object_missing)
    _add(MIGRATION_LESSON_EXPOSURE, "draft_snapshots 的 lesson_exposure 列", state, note,
         "可降级: check_drafts 记底稿时发现没有这一列就去掉它再写一次(服务日志里警告一次), 底稿和 022 之前一模一样; "
         "tv-sync 读底稿退回原来那几列。存档的批次照样在 batches.params 里记, 只有「只查了重、没存档就发出去」的稿子"
         "转正时带不上这一场看到了哪几张卡。跑了之后最多十分钟自动用上, 不用重新部署")

    # ── 024: 项目背景卡(团队贴的资料 + 整理好的卡, 一版一行)。只读一行的几列, 不碰资料原文那一列 ──
    state, note = _probe_ok(lambda: client.table("project_context")
                            .select("id, project_id, version, status, card").limit(1).execute(),
                            predicate=store.schema_object_missing)
    if state == "denied":
        state, note = "missing", "表在, 但 service_role 缺权限 —— 重跑 024(它自己带 GRANT, 不是 007)。" + note
    _add(MIGRATION_PROJECT_CONTEXT, "表 project_context", state, note,
         "可降级: 没有项目背景卡, 简报照旧(读不到这张表就当没有卡, 日志里警告一次); 资料存不进来, CLI 的 context-* "
         "命令说表还没建、退出码 1。跑了之后不用重新部署")

    # ── 023: 查重的两个函数不许走全表顺序扫描。只加了函数的计划器开关, 调用侧看跑没跑过完全一样 —— 与 019 同类,
    #    如实报 unprobeable 并交出 SQL。缺席时结论不变, 但大一点的批会超时、查重报错(写手那边照协议停下)。
    _add(MIGRATION_DEDUP_NO_SEQSCAN,
         "deskcore_check_drafts / deskcore_commit_fingerprints 不走全表顺序扫描(函数的计划器开关)",
         "unprobeable",
         "PostgREST 读不到函数配置; 用 SQL Editor 跑(两行、两个 true): " + MIGRATION_023_PROBE_SQL,
         "缺席→查重的结论不变, 但指纹表大了以后计划器会绕开 GIN 索引、逐行比全表(一篇约 3.5 秒), "
         "一批几篇就超过 PostgREST 的 8 秒上限: check_drafts / score_drafts 报 APIError code=57014, 写手交付不了")

    # ── 025: 规则改动留痕(只追加的表)+ 改档位 / 撤销两个函数。2026-12-10 起规定页的停用 / 恢复用它(调的是 027 升级后的
    #    10 参 deskcore_rule_set_state), 12-11 起「最近改过的」读这张表、撤销调 027 升级后的 8 参 deskcore_rule_undo
    #    (027 那段各另探一次)。
    #    表: 只取 id 一行, 同 015 / 018 —— 没授权报 missing 并指回 025(它自己带 GRANT, 不是 007)。
    #    函数: 同 009 / 017 / 021, 有写不了东西的调法就要探(只探表的话, 函数被删了、换了签名, doctor 照样报到位,
    #    规定页到运行时才炸)。参数全是 NULL: 两个函数体的第一句都是 `_via` 为空就报 22023「via must be page or chat」,
    #    在读、锁、写任何东西之前; 只认这一句报错算在。就算以后这一句挪了位置, 后面 NULL 的身份(42501)、NULL 的规则 /
    #    改动编号(一行都对不上)也写不了东西。tests 去 025 的 SQL 里核参数名和第一句。
    #    两个触发器 PostgREST 看不见, 同 021 报 unprobeable 并交出 SQL。
    rule_edits_impact = RULE_EDITS_IMPACT
    state, note = _probe_ok(lambda: client.table(_MIGRATION_025_TABLE)
                            .select(_MIGRATION_025_PROBE_COLUMN).limit(1).execute(),
                            predicate=store.schema_object_missing)
    if state == "denied":
        state, note = "missing", "表在, 但 service_role 缺权限 —— 重跑 025(它自己带 GRANT, 不是 007)。" + note
    _add(MIGRATION_RULE_EDITS, f"表 {_MIGRATION_025_TABLE}", state, note, rule_edits_impact)
    for fn_name, fn_args in _MIGRATION_025_RPC_ARGS.items():
        def _rule_fn(fn_name=fn_name, fn_args=fn_args):
            try:
                client.rpc(fn_name, dict(fn_args)).execute()
            except Exception as exc:
                if getattr(exc, "code", None) == "22023" and _MIGRATION_025_GUARD in str(exc):
                    return
                raise
        state, note = _probe_ok(_rule_fn)
        _add(MIGRATION_RULE_EDITS, f"{fn_name}(via 为空的探测, 不写行)", state, note, rule_edits_impact)
    _add(MIGRATION_RULE_EDITS, "rule_edits 只追加的两个触发器(ALWAYS)", "unprobeable",
         "PostgREST 读不到触发器; 用 SQL Editor 跑(两行、tgenabled 都是 A、fn_ok 都是 true): " + MIGRATION_025_PROBE_SQL,
         "触发器不在或没开成 ALWAYS: 留痕能被改、被删, 谁改的就不可信了。规定页的停用 / 恢复照样能用, 写手看不出差别")

    # ── 026: 写作台读 TV 的策略当前版(只回摘要) ──
    state, note = _probe_ok(lambda: client.rpc("deskcore_strategy_current", {"_project_id": _PROBE_NIL_UUID}).execute())
    _add(MIGRATION_STRATEGY_CURRENT, "deskcore_strategy_current", state, note,
         "可降级: 今天没有调用方(规定页和简报读它是后面的 PR); 缺了只是写作台读不到策略版本")

    # ── 027: 多写手分层(memories.layer + 6 参 deskcore_save_style_cas + 10/8 参规则函数, W-76 / D-208) ──
    # 全部在同一事务里; 用 memories.layer 列和 6 参空笔记探测验证(不写行)。两个规则函数规定页调的是 027 的签名, 下面各
    # 另探一次(025 那两行探的是不带 _team_id 的调法)。
    state, note = _probe_ok(lambda: client.table("memories").select("id,layer").limit(1).execute(),
                            predicate=store.schema_object_missing)
    _add(MIGRATION_WRITER_LAYERS, "memories 的 layer 列", state, note,
         "单写手模式可降级(老规则按 team 读); 切换多写手独立身份之前必须先跑 027, 否则写手个人层规则无法保存(拒绝混进团队层)")

    def _style_cas_027():
        try:
            client.rpc("deskcore_save_style_cas", {
                "_project_id": None, "_user_id": None, "_notes": "",
                "_expected_updated_at": None, "_edit_ids": [], "_team_id": None,
            }).execute()
        except Exception as exc:
            if getattr(exc, "code", None) == "22023" and "notes must not be empty" in str(exc):
                return
            raise
    state, note = _probe_ok(_style_cas_027)
    _add(MIGRATION_WRITER_LAYERS, "deskcore_save_style_cas(6 参, 含 _team_id)", state, note,
         "单写手模式可降级; 多写手独立身份保存个人调校笔记前必须先跑 027, 否则 021 旧版会按 projects.owner_id 拒绝写入")

    # 规定页的停用 / 恢复(2026-12-10)调的 10 参版、「最近改过的」里的撤销(12-11)调的 8 参版: 同 025 那两行, 全是 NULL、
    # 只认第一句 `_via` 为空那一个报错算在
    for fn_name, fn_args, label in (
            ("deskcore_rule_set_state", _MIGRATION_027_RULE_SET_STATE_ARGS,
             "deskcore_rule_set_state(10 参, 含 _team_id / _team_rule_admin; via 为空的探测, 不写行)"),
            ("deskcore_rule_undo", _MIGRATION_027_RULE_UNDO_ARGS,
             "deskcore_rule_undo(8 参, 含 _team_id / _team_rule_admin; via 为空的探测, 不写行)")):
        def _rule_fn_027(fn_name=fn_name, fn_args=fn_args):
            try:
                client.rpc(fn_name, dict(fn_args)).execute()
            except Exception as exc:
                if getattr(exc, "code", None) == "22023" and _MIGRATION_025_GUARD in str(exc):
                    return
                raise
        state, note = _probe_ok(_rule_fn_027)
        _add(MIGRATION_WRITER_LAYERS, label, state, note, RULE_EDITS_IMPACT)

    # ── 028: 存稿小批写入辅助 RPC(Card I: 角度批量销账 + 查重底稿批量转正标记)。空数组入参在触表前即返回空集, 一行不写 ──
    batch_commit_impact = (
        "可降级(先后都行): 函数不在时角度销账与底稿转正自动回退纯 PostgREST / 逐篇路径(结论与台账状态完全一致, "
        "只是 10 篇批量存稿多几次数据库往返); 生产库执行前需负责人单独确认"
    )
    state, note = _probe_ok(lambda: client.rpc("deskcore_consume_angles", {
        "_project_id": _PROBE_NIL_UUID,
        "_user_id": _PROBE_NIL_UUID,
        "_items": [],
    }).execute())
    _add(MIGRATION_BATCH_COMMIT_HELPERS, "deskcore_consume_angles", state, note, batch_commit_impact)
    state, note = _probe_ok(lambda: client.rpc("deskcore_supersede_snapshots", {
        "_project_id": _PROBE_NIL_UUID,
        "_pairs": [],
    }).execute())
    _add(MIGRATION_BATCH_COMMIT_HELPERS, "deskcore_supersede_snapshots", state, note, batch_commit_impact)

    # ── 029: 行业知识库(§3.60)。只读一行的几列(不碰条目内容那一列 body) ──
    knowledge_impact = (
        "可降级(先后都行): 表不在时开关 DESKCORE_KNOWLEDGE 开着也只是 comments_for / open_project 不带知识、"
        "domain_knowledge 工具回 status=unavailable, 评论和简报照常; 运营面板的「行业知识」页说表还没建(503); "
        "CLI 的 knowledge-* 命令说先跑 029、退出码 1。"
        "跑了之后不用重新部署; 生产库执行前需负责人单独确认")
    for table, cols in (("knowledge_packs", "pack, title, updated_by"),
                        ("knowledge_entries", "id, pack, entry_key, status, revision, updated_by"),
                        ("knowledge_revisions", "id, pack, entry_key, revision, by_name")):
        state, note = _probe_ok(lambda t=table, c=cols: client.table(t).select(c).limit(1).execute(),
                                predicate=store.schema_object_missing)
        if state == "denied":
            state, note = "missing", "表在, 但 service_role 缺权限 —— 重跑 029(它自己带 GRANT, 不是 007)。" + note
        _add(MIGRATION_KNOWLEDGE, f"表 {table}", state, note, knowledge_impact)

    # ── 030: 自动起草知识包的单子(§3.61)。只读一行的几列(不碰摘要那一列 material) ──
    drafts_impact = (
        "可降级(先后都行): 表不在时运营面板「行业知识」页的「自动起草」说表还没建(503), 看条目、手动改条目照常; "
        "三省六部的起草线程读不到表就空转。跑了之后不用重新部署; 生产库执行前需负责人单独确认")
    state, note = _probe_ok(lambda: client.table("knowledge_draft_jobs").select("id, pack, status, requested_by")
                            .limit(1).execute(), predicate=store.schema_object_missing)
    if state == "denied":
        state, note = "missing", "表在, 但 service_role 缺权限 —— 重跑 030(它自己带 GRANT, 不是 007)。" + note
    _add(MIGRATION_KNOWLEDGE_DRAFTS, "表 knowledge_draft_jobs", state, note, drafts_impact)

    # ── 031: 改稿查重时排除旧版, 在库里比。只读函数, 空数组一篇都不比 ──
    state, note = _probe_ok(lambda: client.rpc("deskcore_check_drafts_excluding", {
        "_project_id": _PROBE_NIL_UUID, "_rows": [], "_contain_min_sample": fp.CONTAIN_MIN_SAMPLE,
    }).execute())
    _add(MIGRATION_DEDUP_EXCLUDE, "deskcore_check_drafts_excluding", state, note,
         "可降级(先后都行): 函数不在时改稿查重把整个项目的历史指纹拉回来比(结果一样, 历史多的项目慢几秒, 超过 4000 条"
         "只比最近的); 新稿查重和存档不受影响。跑了之后不用重新部署; 生产库执行前需负责人单独确认")

    # ── 032: 首页工作流图要的数(§3.65)。不认得的 _part 直接回空, 一张表都不读 ──
    state, note = _probe_ok(lambda: client.rpc("flow_signals", {"_part": ""}).execute())
    _add(MIGRATION_FLOW_SIGNALS, "flow_signals", state, note,
         "可降级(先后都行): 函数不在时 GET /ops/flow 回 503 not_ready, 面板首页的工作流图写「看不到」; 写手用的功能一样不少。"
         "跑了之后不用重新部署; 生产库执行前需负责人单独确认")
    # ── 033: 同一个函数换了五个数的数法。同 016 / 019, 报 unprobeable 并交出 SQL ──
    _add(MIGRATION_FLOW_COUNTING, "flow_signals 五个数的数法(函数体)", "unprobeable",
         "PostgREST 读不到函数体; 用 SQL Editor 跑(该是 true): " + MIGRATION_033_PROBE_SQL,
         "缺席→首页工作流图有几格会误报(查重、帖子对回原稿、知识自动起草、读不懂的格子), 写手用的功能一样不少")

    # ⚠️ ``error`` 不进 ``missing``(codex review · #63)。原来它进 —— 于是一次
    # 权限/连通性故障会让 doctor 打印"还缺这些迁移, 按编号顺序跑", 把人指去跑
    # 一遍根本不缺的 SQL, 而同一份输出里那条 note 明明写着"不是「没跑迁移」"。
    # 一个自检工具给出**互相矛盾的**结论, 比它不存在更坏。
    #
    # 两者都判红(见 ok), 但补救方式完全不同, 所以必须分开报。
    #
    # ``denied`` 同理再分一档: 它既不是"没跑迁移"(对象在), 也不是"探测本身坏了"
    # (它有确定的补救 SQL)。但它**进 missing** —— 因为对跑这条命令的人来说,
    # 该做的事就是去跑 migrations/007, 与其它缺席迁移的动作完全一样。
    #
    # ⚠️ **denied 一律记到 007 名下, 不管这条探测挂在哪个迁移上。**(codex #65)
    # 缺 GRANT 时 001 那四条表探测也会报 denied —— 按"探测挂在哪个迁移就算哪个"
    # 聚合的话, missing 里会同时出现 001 和 007, 而 doctor 紧接着打印"还缺这些
    # 迁移, 按这个顺序跑"。于是人对着一个**表和函数都好好在那儿**的库重跑一遍
    # 建表 SQL(幂等, 什么都不会变), 然后继续 42501。
    #
    # 那些 denied 的探测行**照常显示**(state 就是 denied, 一眼看出是哪几张表),
    # 只是不进【该跑什么】那份清单 —— 清单要回答的是动作, 不是现象。
    # 这跟上面 error 不进 missing 是同一条纪律: 一个自检工具给出互相矛盾的
    # 结论, 比它不存在更坏。
    denied = sorted({c["migration"] for c in checks if c["state"] == "denied"})
    missing = sorted(
        {c["migration"] for c in checks
         if c["state"] in ("missing", "old_signature")}
        | ({MIGRATION_GRANTS} if denied else set()))
    errors = sorted({c["migration"] for c in checks if c["state"] == "error"})
    return {
        "ok": not missing and not errors,
        "checks": checks,
        "missing": missing,
        "denied": denied,
        "errors": errors,
        "unprobeable": sorted({c["migration"] for c in checks
                               if c["state"] == "unprobeable"}),
    }


# ── 补录的互斥(codex review #81 P1) ─────────────────────────────────────
# ingest_published 的幂等靠"先读库里有没有指纹、再写"; 两个调用重叠时都过完那
# 一读再各写一份。调用方有两种进程: 服务进程(WorkBuddy 工具)和 CLI/cron
# (tv-sync), 进程内的锁管不到对方, 所以主锁是库里的一行(migrations/009 的
# ingest_locks, 带 TTL, 持有方崩了也能被接管); 进程内锁只是省得同进程的并发
# 请求都去轮询库。锁 RPC 没部署(doctor 会报)时退回进程内锁并记 warning ——
# 那是降级, 不是"拿到了"。
INGEST_LOCK_TTL_SEC = 600          # 一批 ≤ 50 条远用不了; tv-sync 一个项目几百条也够
INGEST_LOCK_WAIT_SEC = 90          # 等不到就报 IngestBusy, 让调用方稍后再来
INGEST_LOCK_POLL_SEC = 2.0
INGEST_EMBED_CHUNK = 100           # embed_content 单次上限; 也限住指纹请求体
_ingest_proc_locks: dict[str, threading.Lock] = {}
_ingest_proc_guard = threading.Lock()


class IngestBusy(RuntimeError):
    """另一个补录正在这个项目上跑(锁被别的进程持有, 等了 INGEST_LOCK_WAIT_SEC 还没放)。
    REST 层映成 409: 不是坏了, 稍后重来即可。"""


def _ingest_proc_lock(project_id: str) -> threading.Lock:
    with _ingest_proc_guard:
        return _ingest_proc_locks.setdefault(str(project_id), threading.Lock())


def _acquire_ingest_lock(client, project_id: str, holder: str, wait_sec: float, *,
                         deadline: float | None = None) -> bool | None:
    """轮询拿库锁, 最多等 wait_sec 秒(给了 ``deadline`` 就等到那一刻, wait_sec 只用在报错里)。至少试一次。
    True 拿到; None 锁 RPC 没部署(降级); 等超时抛 IngestBusy。"""
    capped = deadline is not None
    deadline = deadline if capped else time.monotonic() + wait_sec
    while True:
        got = store.try_ingest_lock(client, project_id, holder, INGEST_LOCK_TTL_SEC)
        if got is None:
            logger.warning("ingest lock RPC 没部署(migrations/009), 本次只用进程内锁 "
                           "(project=%s)", project_id)
            return None
        if got:
            return True
        if time.monotonic() >= deadline:
            raise IngestBusy(f"项目 {project_id} 上另一个写操作(补录或入库)正在跑(锁被别的"
                             f"进程持有), 等了 {wait_sec:.0f}s 没放 —— 稍后再试")
        # 有总时限的(改设置那几处): 最后一觉只睡到点, 不多睡; 存稿 / 补录那条路的节奏不变
        time.sleep(min(INGEST_LOCK_POLL_SEC, max(0.0, deadline - time.monotonic())) if capped else INGEST_LOCK_POLL_SEC)


@contextlib.contextmanager
def _project_write_lock(client, project_id: str, holder: str, *, wait_sec: float | None = None):
    """项目级写锁: 进程内锁 + 009 的库锁(RPC 没部署就只有进程内那把)。``wait_sec`` 不给就等 INGEST_LOCK_WAIT_SEC。

    2026-09-18 起 commit_drafts 也拿它(codex #84 P1): 改稿替换要"先摘旧指纹、再查重
    写入", 这两步不在一个事务里 —— 中间那一瞬别的 commit 能把与旧稿相同的文字塞进来。
    补录和入库都过这把锁, 那个窗口就关上了。代价是每次 commit 多两次 RPC, 且补录
    正在跑时入库要等(最多 INGEST_LOCK_WAIT_SEC, 之后 IngestBusy → 409, 重试即可)。

    进程内那把也限时(ROC1.0 审查): 原来是 ``with`` 阻塞拿、不设超时 —— 同进程里持锁的那次卡住(比如锁内的向量调用),
    这个项目之后的写操作全部无限期挂起、每次重试多占一个线程, 不是上面说的等满 INGEST_LOCK_WAIT_SEC 报 409。

    给了 ``wait_sec`` 的(改设置那几处), 两把锁**一共**等这么久: 进程内那把等掉多少, 库锁就少等多少(2026-12-22 复审:
    原来各等一遍, 面板说好的 6 秒能等到 11 秒多, 那头早就报超时了)。不给的照旧各等 INGEST_LOCK_WAIT_SEC。
    """
    deadline = None if wait_sec is None else time.monotonic() + max(0.0, wait_sec)
    wait_sec = INGEST_LOCK_WAIT_SEC if wait_sec is None else max(0.0, wait_sec)
    proc_lock = _ingest_proc_lock(project_id)
    if not proc_lock.acquire(timeout=wait_sec):
        raise IngestBusy(f"项目 {project_id} 上另一个写操作(补录或入库)正在跑(本进程持有), "
                         f"等了 {wait_sec:.0f}s 没放 —— 稍后再试")
    try:
        got = _acquire_ingest_lock(client, project_id, holder, wait_sec, deadline=deadline)
        try:
            yield got
        finally:
            if got:
                try:
                    store.ingest_unlock(client, project_id, holder)
                except Exception:                    # noqa: BLE001
                    logger.exception("project write lock release failed (project=%s, "
                                     "holder=%s); 锁会在 TTL 后自动过期", project_id, holder)
    finally:
        proc_lock.release()


# ── 改 projects.default_params 的排队(2026-12-22) ─────────────────────────────────────────────
# 这一列是一整个 JSON: 归档标记、交付模板、导出目标、配比、订的知识包、两份留痕都在里面, 谁改都是「读出来、换掉自己那个键、
# 整列写回去」。七处会写(set_comment_mix / set_delivery_tags / delivery_format / project_archive / feishuexport.export_target /
# cli knowledge-subscribe / knowledge_ops.subscribe), 原来只有前两处在进程里排队: 面板上订包和写手改话题撞在一起, 或者负责人在
# 自己机器上跑命令的那一刻写手正好改配比, 后写的拿旧的一份盖回去, 先写的那一处就没了, 两边都报改成了。现在七处都拿这一把,
# 拿到之后**重新读一次项目行**再合并、写回(tests/test_params_write_lock.py 逐处钉着, 新加的写入方不拿锁会红)。
#
# 为什么用 009 那把锁, 不做「写回前核对旧值再重试」: 核对要么把整列旧值放进更新的条件里(PostgREST 的条件在网址上, 带 20 条
# 留痕的中文一转义就是几 KB 到十几 KB, 随时顶到网关上限), 要么再加一个库函数(要跑迁移)。009 生产库 2026-09 就跑了, 跨进程。
# 和存稿、补录同一把: 它们都很快放(补录大项目除外), 单开一把要再加一张表。
#
# 还挡不住的(都是绕开这把锁的):
#   · 不走这里的写: 在 Supabase 后台手改这一列、手敲 SQL;
#   · 还没更新的旧版本进程: 发版那一两分钟新旧两个写作台并存, 或者谁的机器上还是老代码跑命令;
#   · 库里没有 009 的 RPC(doctor 会报): 只剩进程内那把, 日志有一行 warning;
#   · 拿着锁读完、写之前卡住超过 INGEST_LOCK_TTL_SEC(10 分钟): 锁会被别人接管, 它醒过来照样写。
# 这个项目正在补录 / 存稿、等满了还没放: 这次不写, 抛 IngestBusy(「稍后再试」)—— 是没改成, 不是悄悄丢。
PARAMS_LOCK_WAIT_SEC = 20          # 比补录那边短: 改设置的是对话里的写手、面板上的人, 等不到就照实说, 过一会儿再来


def params_write_lock(client, project_id: str, *, wait_sec: float | None = None):
    """改 ``projects.default_params`` 要拿的锁(``with`` 用): 就是 _project_write_lock 那一把。**先确认项目真的在再拿**(锁表
    的外键指着 projects; 传错的 id 也不该占一把锁), 拿到之后**重新读一次项目行**再合并。等不到抛 IngestBusy, 什么都没写。"""
    return _project_write_lock(client, project_id, f"params:{uuid.uuid4().hex[:8]}",
                               wait_sec=PARAMS_LOCK_WAIT_SEC if wait_sec is None else wait_sec)


def ingest_published(client, project_id: str, entries: list[dict], *,
                     user_id: str, source: str, dry_run: bool = False,
                     team_id: str | None = None) -> dict:
    """``_ingest_published_unlocked`` 的加锁形态 —— 调用方一律走这个。

    dry_run 不写库, 不拿锁(拿了只会让真在跑的补录多等)。
    """
    # 先过归属闸再去拿锁: 拿不到锁要等 90s, 等完再告诉人"不是你的项目"没有道理。
    assert_project_access(client, project_id, user_id=user_id, team_id=team_id)   # 审计 COR-015
    if dry_run:
        return _ingest_published_unlocked(client, project_id, entries, user_id=user_id,
                                          source=source, dry_run=True, team_id=team_id)
    holder = f"{source}:{uuid.uuid4().hex[:8]}"
    with _project_write_lock(client, project_id, holder):
        return _ingest_published_unlocked(client, project_id, entries, user_id=user_id,
                                          source=source, dry_run=False, team_id=team_id)


def _ingest_published_unlocked(client, project_id: str, entries: list[dict], *,
                               user_id: str, source: str, dry_run: bool = False,
                               team_id: str | None = None) -> dict:
    """把【已经发出去、但没走 commit_drafts】的稿子补进库: 身份 + 指纹, **不过闸**。

    ── 为什么不过闸 ────────────────────────────────────────────────────
    这些稿子已经发在小红书上了。它跟库里谁重复都改变不了这个事实, 拦它没有
    任何意义 —— 拦了, 下一批照样撞上它。回填的逻辑(backfill_fingerprints)是
    一样的: 已发生的历史原样入库。

    ── 为什么要建身份 ──────────────────────────────────────────────────
    只写指纹也能挡重复, 但 items/versions 行是导出 lineage 和 TV 归因的凭据;
    这些稿子既然发出去了, 之后指标回流时 TV 会按 version_id 找它们。
    出处记在 ``batches.params``({"source": "ingest", "file": 表名}), 让人以后
    分得清这批是补进来的, 不是写作台当场写的。**不碰 items.external_source**:
    那列是 TV 同步的标记('truth_vault'), TV 按它认自己的行, 借用会搅乱对接。

    ── 幂等(code review 2026-09-17)────────────────────────────────────
    重跑必须安全: 运营看到一条警告就会再跑一遍。所以入库前先按正文开头哈希
    (``opening_hash``)查一遍指纹库, **已经有指纹的行跳过**; 同一张表里正文相同
    的行也只收第一条。两种跳过都数出来报。

    但"身份建了、指纹没写"那种半途失败**不是靠重跑修**: 重跑看不到它的指纹,
    会再建一份身份。修法是 ``backfill --project`` —— 它按 version_id 幂等, 会把
    有身份没指纹的行补上。返回里 ``fingerprinted < minted`` 时就该走那条路。

    ── 为什么这里【不】调入库判定(judge, 2026-09-24 定的覆盖面)──────────
    commit_drafts 入库后会把稿子发给 judge(docs/deskcore.md §3.8), 这条补录路径刻意
    不发。D-071 的实查是写手没散场、只是稿子在外面写, 发布后由 tv-sync 倒灌回来 ——
    走到这里的**全是已经发布的笔记**: 它们在 TV 的 ``truth_vault.notes`` 里, 由 TV 的
    事后特征抽取(docs/31 位置 ①, 同一把 fq 尺子, ``subject_type='note'``)覆盖。再以
    ``aw_version`` 判一遍是同一篇文字在账本里记两份、两种主体, 而"写前拦一下"对已发布的
    稿子又没有意义。所以入库判定的覆盖面是「走写作台交付的稿」, 在外面写的那部分交给 TV。
    ⚠️ 前提是那条笔记**在 TV 里**: 从飞书表 ``ingest --xlsx`` 补进来、而那张表没接 TV 同步
    的(HATHERINE 就是), 两边都判不到 —— 补救是把表接进 TV, 不是在这里补一刀判定。

    ``dry_run`` 只数不写(但会查已有指纹, 所以 dry-run 的数字就是真跑会写的数)。
    """
    assert_project_access(client, project_id, user_id=user_id, team_id=team_id)   # 审计 COR-015
    # 那一行页面链接不算稿子(2026-11-12, _no_view_note): 写手把交付稿整段贴进飞书时它可能跟着最后一篇进了同一格
    cleaned = [{"title": _no_view_note(e.get("title") or "").strip(),
                "body": _no_view_note(e.get("body") or "").strip(), "index": i}
               for i, e in enumerate(entries)]
    cleaned = [e for e in cleaned if e["title"] or e["body"]]
    # 表内去重 + 库内去重, 都按【开头哈希 + 整篇四字串 sketch】—— 只按开头会把
    # 同一个模板开头的不同稿子全判成重复(codex review; 见 store 里那段说明)。
    # 没有正文(title-only)的行算不出任何一样, 只能照收 —— 它们本来也拦不住谁。
    dup_in_sheet = already = 0
    seen: set[tuple] = set()
    keys = [(fp.opening_hash(e["body"]), tuple(sorted(fp.ngram_hashes(e["body"]))))
            for e in cleaned]
    known = store.existing_fingerprint_sketches(
        client, project_id, [oh for oh, _ in keys if oh])
    keep: list[dict] = []
    for e, (oh, sk) in zip(cleaned, keys):
        if oh and (oh, sk) in seen:
            dup_in_sheet += 1
            continue
        if oh and sk in known.get(oh, ()):
            already += 1
            continue
        if oh:
            seen.add((oh, sk))
        keep.append(e)
    cleaned = keep
    out = {"received": len(entries), "to_write": len(cleaned),
           "skipped_already_fingerprinted": already,
           "skipped_duplicate_in_sheet": dup_in_sheet,
           "minted": 0, "fingerprinted": 0, "batch_id": None,
           "identity_error": None, "fingerprint_error": None,
           "embedded": False, "dry_run": dry_run, "written": []}
    if dry_run or not cleaned:
        return out
    to_mint = [{"version_id": str(uuid.uuid4()), "title": e["title"],
                "body": e["body"], "keywords": [], "index": e["index"]} for e in cleaned]
    minted = store.mint_draft_identity(client, project_id, str(user_id), "",
                                       to_mint,
                                       batch_params={"source": "ingest",
                                                     "file": source})
    done = [m for m in to_mint if m["version_id"] in minted.get("versions", {})]
    out.update(minted=len(done), batch_id=minted.get("batch_id"),
               identity_error=minted.get("error"),
               # 调用方传进来的第几条 → 建成的 version_id(tv_sync 记对照要用)
               written=[{"index": m["index"], "version_id": m["version_id"]} for m in done])
    if not done:
        return out
    # 按 INGEST_EMBED_CHUNK 条一批: embed_content 单次最多 100 条, 指纹行带 400 个
    # 四字串 hash + 768 维向量, 几百行一个请求体会顶到网关上限。tv-sync 一次
    # 补几百条是常态(2026-09-17 dry-run: SPX 461 / LNKT 357 / XIWU 301)。
    embedded_any = False
    can_embed = dedup.embeddings_available()
    for start in range(0, len(done), INGEST_EMBED_CHUNK):
        chunk = done[start:start + INGEST_EMBED_CHUNK]
        vecs = dedup.embed_texts([m["title"] for m in chunk]) if can_embed else None
        payload = []
        for i, m in enumerate(chunk):
            vec = vecs[i] if vecs and i < len(vecs) and vecs[i] else None
            payload.append({
                "project_id": project_id, "user_id": user_id,
                "version_id": m["version_id"], "title": m["title"],
                "opening": fp.opening_of(m["body"]),
                "title_embedding": vec,
                "embedding_model": dedup.EMBEDDING_MODEL if vec else None,
                "opening_hash": fp.opening_hash(m["body"]),
                "ngram_hashes": fp.ngram_hashes(m["body"]),
                "angle_key": None,       # 补进来的稿子不是发牌产出的, 没有坐标
            })
        # ⚠️ 身份已经建好了。这一步再抛出去, 调用方(CLI)就到不了"跑 backfill"那句,
        #    而一次自然的重跑看不到这几条的指纹, 会再建一份身份(codex review)。
        #    所以吞掉、写进返回值, 让 CLI 把正确的补救路径说出来。
        try:
            out["fingerprinted"] += store.write_fingerprints(client, payload)
        except Exception as exc:  # noqa: BLE001
            # 日志和回包都只带类型 + 错误码(X1a, 见 store.exc_label): 指纹行带标题和开头, 报错原文可能是整行;
            # fingerprint_error 照旧非空(协议只看它有没有值, 处置看 note), 堆栈只记帧
            label = store.exc_label(exc)
            logger.warning("ingest: 身份建成 %d 条后写指纹失败: %s (project=%s, 已写 %d); 堆栈(不含异常消息):\n%s",
                           len(done), label, project_id, out["fingerprinted"], store.exc_frames(exc))
            out["fingerprint_error"] = label
            break
        embedded_any = embedded_any or bool(vecs)
    out["embedded"] = embedded_any
    return out


# ── 「发了角度没入库」: 流程漏斗的泄漏 ──────────────────────────────────
# 09-11 起 78% 的角度发出去了、稿子没入库, 这个数字在库里躺了一周没人看 ——
# 服务本身一直是 ok 的, 而它是使用层的故障。所以 doctor 和 /health 都报它。
LEAK_WINDOW_DAYS = 7
LEAK_MIN_DRAWN = 20        # 样本太小不报警: 一个人试写 5 条没入库不是事故
LEAK_ALERT_PCT = 50


def pipeline_leak(client, days: int = LEAK_WINDOW_DAYS) -> dict:
    """近 ``days`` 天: 发了多少角度、多少条真的入库销了账, 按项目分。

    ``ok`` 为 False 的判据: 发了至少 LEAK_MIN_DRAWN 个角度, 且超过 LEAK_ALERT_PCT
    没入库。健康的日子(09-10)是 18%; 塌了的日子(09-14/15)是 100% / 88%。
    这不是服务健康 —— /health 的顶层 ok 不看它; 它说的是"流程在漏"。
    """
    per = store.angle_leak(client, days)
    # W-22: 同一窗口里从飞书同步回来的补录副本数。只作【原因标签】, 不算交付、不改 ok ——
    # 副本没有 angle_key, 对不上任何一张牌; 算交付会让灯在它要抓的失败上变绿(没销账的
    # 坐标会被重抽, 指纹查重抓不到同一个故事换个角度; codex review on TV #189)。
    try:
        copies = store.ingest_copy_counts(client, [p["project_id"] for p in per],
                                          since=store.iso_ago(days), strict=True)
    except Exception:  # noqa: BLE001 —— 标签拿不到不影响灯本身
        logger.exception("pipeline_leak: ingest copy counts failed")
        copies = None
    drawn = sum(p["drawn"] for p in per)
    consumed = sum(p["consumed"] for p in per)

    def _breach(d: int, c: int) -> bool:
        return d >= LEAK_MIN_DRAWN and round(100 * (d - c) / d) > LEAK_ALERT_PCT

    for p in per:
        p["leak_pct"] = (round(100 * (p["drawn"] - p["consumed"]) / p["drawn"])
                         if p["drawn"] else 0)
        p["ok"] = not _breach(p["drawn"], p["consumed"])
        p["synced_back"] = None if copies is None else copies.get(str(p["project_id"]), 0)
        if p["ok"]:
            p["likely_cause"] = None
        elif copies is None:
            p["likely_cause"] = "unknown"
        elif p["synced_back"]:
            p["likely_cause"] = "delivered_without_commit"   # 稿子进了飞书、没走 commit: 坐标没销账, 可能被重抽
        else:
            p["likely_cause"] = "not_delivered"              # 既没入库, 飞书里也没同步回来
    pct = round(100 * (drawn - consumed) / drawn) if drawn else 0
    # ⚠️ 逐项目也判, 不只看总量: 一个 30/30 全漏的项目会被另一个 100/100 全入库
    #    的大项目摊成 23%、判成健康 —— 而那个小项目的指纹一条都没进(codex review)。
    over = [p for p in per if not p["ok"]]
    ok = not _breach(drawn, consumed) and not over
    return {
        "window_days": days, "drawn": drawn, "consumed": consumed,
        "leak_pct": pct, "ok": ok,
        "projects_over_threshold": len(over),
        # 副本数读失败时给 None 而不是 0: /health 只露这个总数, 0 会把"查不到"说成"一个都没有"(codex review on #103)
        "projects_delivered_without_commit": (None if copies is None else
                                              sum(1 for p in over if p.get("likely_cause") == "delivered_without_commit")),
        "projects": per,
        "note": ("发出去的角度里还没销账的比例(销账 = 模型调了 score_drafts, 或者 W-38 起: 查重时记下的底稿发出去以后被"
                 "tv-sync 从飞书对回来)。只作参考: 没写出来、写了没发的牌本来就不销, 这个数高不等于漏了稿, 更不是写手的事 ——"
                 "写手没有存档这一步。要看发出去的帖对没对回写作台, 看 TV 夜跑的角度台账灯(判据 C)。超过 "
                 f"{LEAK_ALERT_PCT}% 时 likely_cause="
                 "delivered_without_commit 是同期有补录副本(发出去的帖没对回写作台)"
                 + ("" if ok else
                    f" —— 现在就超了({len(over)} 个项目单独超线)" if over
                    else " —— 现在就超了")),
    }


def backfill_gap(client, project_id: str) -> dict:
    """这个项目的指纹回填还差多少 —— 用**与 backfill 完全同一套口径**算。

    ⚠️ 故意不做归属校验, 理由同 backfill_fingerprints / reembed_fingerprints:
    这是运维命令, 跑它的人手里握着 service_role key。

    ── 为什么不是一句 SQL ──────────────────────────────────────────────
    runbook 里原本给的是一段手写 SQL(``items × batches × versions`` 三表 join)。
    那是把回填的口径**抄了第二份**: backfill 只取 items × versions 里"有版本的
    item", 而抄出来的那份一旦和 `store.legacy_version_pages` 漂开, 验收标准
    就会在"主力项目还差几百条"的时候报绿 —— 而验收标准报绿正是本仓最怕的那
    一类失败。这里直接调回填自己用的那两个函数, 两者不可能漂。

    ⚠️ **扫全量, 不带上限**(``limit=None``)。``legacy_version_pages`` 默认
    ``limit=5000`` —— 沿用它的话, 一个 5000 条以上的项目在最新那 5000 条补齐之后
    就会被报成"还差 0 / done"，而更老的历史稿从来没进过查重基线。**一个只看了
    前 5000 条的验收标准报出来的绿是假的**, 而验收标准报假绿正是本仓最怕的那类
    失败(runbook §5 整节)。(codex review · #63)

    回填本身**仍然**带 5000 上限, 那是它的已知边界 —— 所以 ``eligible`` 超过
    上限时这里会带一条 ``backfill_capped_warning``: 那种项目靠 backfill 追不平,
    需要先把 cap 调高。诚实地说出来, 好过让两个数永远对不上而没人知道为什么。

    只读: 只数数, 不写指纹。
    """
    done = store.existing_fingerprint_version_ids(client, project_id)
    eligible: set[str] = set()
    ingest_copies = 0
    for page in store.legacy_version_pages(client, project_id, limit=None):
        for row in page:
            vid = row.get("version_id")
            if vid:
                eligible.add(str(vid))
                if row.get("ingest"):
                    ingest_copies += 1

    todo = eligible - done
    out = {
        "project_id": project_id,
        "eligible": len(eligible),         # backfill 口径下"应有"的条数(含补录副本: 它们也要指纹)
        # 其中从 TV 补录进来的副本(TV 审计 B-19)。eligible 里它们占大头时, "这个项目有 N 条待回填"
        # 读起来像写作台写了 N 篇 —— 不是。backfill 自己的 5000 上限也会被副本先吃掉。
        "ingest_copies": ingest_copies,
        "backfilled": len(eligible & done),
        "todo": len(todo),
        # ⚠️ 真的去数一次行数。这里原来写的是 len(done) —— 而 done 来自
        # existing_fingerprint_version_ids, 它过滤掉了 version_id 为空的行、
        # 还去了重。也就是说它**恰恰数不到**写作台经 commit_drafts 写进来的
        # 那批(那批的 version_id 就是空的), 而 CLI 的说明文字还专门写着
        # "含 commit_drafts 写进来的" —— 正好说反。(codex review · #63)
        "fingerprints_total": store.fingerprint_row_count(client, project_id),
    }
    out["done"] = not todo
    if todo:
        out["next"] = (f"python -m deskcore.cli backfill --project {project_id}")
    if len(eligible) > _BACKFILL_DEFAULT_CAP:
        out["backfill_capped_warning"] = (
            f"这个项目有 {len(eligible)} 条待回填, 超过 backfill 自己的上限 "
            f"{_BACKFILL_DEFAULT_CAP} —— 跑一次追不平, 得先把 "
            f"store.legacy_version_pages 的 limit 调高")
    return out


# delivery_format 的「只看, 不写」: 不能拿 None 当这个记号 —— --set 的文件里写的是 JSON null 时 template 也是 None, 会被当成
# --show, 一个字不写还退出码 0(codex review on aw#115)。null 要走校验、报「delivery 应该是 JSON 对象」; 删模板用 clear。
SHOW_ONLY = object()


def delivery_format(client, project_id: str, *, template=SHOW_ONLY, clear: bool = False) -> dict:
    """运维命令 ``cli delivery-format``: 看 / 设 / 清一个项目的交付模板(``default_params.delivery``, 2026-10-20)。

    不收 user: 同 backfill, 跑它的人握着 service_role key(docs/deskcore.md §2.2.1)。写手那边没有这个工具 ——
    版式是项目定的, 不该由写手的模型在对话里改; 只有话题那一块的 content / fixed 2026-11-28 起写手能在对话里改
    (set_delivery_tags), conditional 和锁住的固定话题(tags.locked)仍只在这里设。``--show`` 带最近 5 条写手改话题的留痕。
    写之前先校验(delivery.validate), 存规范形状; 写回时保留 default_params 里别的键(isolation_terms 等), 仍存成
    JSON 字符串(生产库 80 行都是这个形状)。default_params 本身解析不了就拒绝写: 拿 {} 去合并会把别的键一起抹掉。
    ``template`` 不传(SHOW_ONLY)是只看; 传了什么都要过校验, 传 None 也一样(抛 TemplateError, 不写)。
    """
    project = store.project_row(client, project_id)
    if project is None:
        raise ProjectNotFound(f"project not found: {project_id}")
    delivery.parse_params(project.get("default_params"))        # 解析不了: 只看也照实报, 不去等锁
    out = {"project_id": project_id, "project_name": project.get("name") or ""}
    if template is not SHOW_ONLY or clear:
        new = None if clear else delivery.validate(template)
        with params_write_lock(client, project_id):     # 拿到了再读一次, 在最新的那份上换自己这个键
            params = delivery.parse_params((store.project_row(client, project_id) or project).get("default_params"))
            params = {k: v for k, v in params.items() if k != "delivery"} if clear else {**params, "delivery": new}
            store.set_project_default_params(client, project_id, json.dumps(params, ensure_ascii=False))
        out["written"] = True
        project = store.project_row(client, project_id) or {}
    try:
        tpl = delivery.template_of(project)
    except delivery.TemplateError as exc:
        out.update(delivery=None, error=str(exc))
        return out
    out["delivery"] = tpl
    if tpl is not None:
        out["preview"] = delivery.preview(tpl)["text"]
    # 写手在对话里改过话题的话(set_delivery_tags), 负责人看模板时一并看到最近几次是谁、从什么改成了什么
    log = delivery.parse_params(project.get("default_params")).get(DELIVERY_TAGS_LOG_KEY)
    if isinstance(log, list) and log:
        out["delivery_tags_log"] = log[:5]
    return out


# ══════════════════════════════════════════════════════════════════════
# 反馈学习
# ══════════════════════════════════════════════════════════════════════

# ⚠️ 这里【故意没有】resolve_model / 任何 LLM 调用。
#
# deskcore 曾经自己拿 Anthropic 客户端做调校笔记蒸馏, 那违反了本方案自己的
# 原则 ——「推理归 WorkBuddy, MCP 只做轻量数据操作」。蒸馏现在由调用方模型做
# (见 build_distillation_task / save_my_style), 服务端只出材料和口径。
#
# 收益不只是"少一个依赖": deskcore 不再需要 ANTHROPIC_API_KEY / DESKCORE_MODEL,
# 少一个中转站故障点, 也不再有"回显的模型和实际调用的模型不同源"这类问题 ——
# 那个坑上一轮刚踩过(/health 读 env, core 读一个 config 里根本不存在的属性,
# 于是回显着一个从未被调用过的模型名)。没有模型可配, 就没有配错的余地。
#
# ⚠️ 加新功能时别顺手把 LLM 调用加回来。要模型干活就把材料和指令交出去,
# 让调用方的模型做 —— 它本来就跑在一个有模型的环境里。



# ── 人在发布前改了什么 → 每周一份摘要(2026-10-19, D-120 / W-23) ────────────────────────────────
# tv-sync 每晚给对上的稿子算改动差异(tv_edit_diffs)。open_project 带摘要(ack 之后一周内不再带, 没 ack 就每次打开都带), 由写手的模型归纳成规则建议、
# 问过用户再 record_rule —— 和 record_edit 的蒸馏同一个分工: 提炼是文本活, 交给本来就在跑的模型, deskcore 不调 LLM。
EDIT_DIGEST_EVERY_DAYS = 7
EDIT_DIGEST_MIN_CHANGED = 3       # 改过的少于这几篇不出摘要: 一两篇看不出规律, 只会诱导模型硬编
EDIT_DIGEST_EXAMPLES = 6
# 2026-10-30 复审(和 protocol.md 第 1 条同一个时机): 摘要**不挡写稿** —— message 放进开场(项目名之后), 照常写完这一批、
# 交付, 归纳出的改法放在交付那条回复的末尾; 发出那条回复之前 ack(rules_recorded=0)。原来这里写「放在最前面 …… 然后才开始写稿」,
# 写手要先回答一轮问题才拿得到稿子; 写手多半拿了稿子就走、不回话, 于是一直不 ack, 每场开头都再来一遍(10-21～10-26 给了
# 8 次只 ack 过 1 次)。message 也不再说「开写之前 …… 我先看看」: 说完紧接着交的是稿子, 那句话当场就不算数了。
EDIT_DIGEST_TASK = (
    "这是本项目最近发出去的稿子在发布前被人改过的地方(写作台那版 → 发出去那版)。它不挡写稿: message 原样放进开场"
    "(复述项目名之后), 然后照常做用户要的事。"
    "看有没有反复出现、像是有意为之的改法"
    "(比如总删掉某类句子、总把某种说法换成另一种、总把标题改短、总少提或多提品牌), 归纳成最多 3 条能写成规则的话; "
    "只出现一两次的、说不清为什么改的, 不要硬编成规则, 一条都看不出来就说没看出规律。"
    "这一批稿子交付完, 在同一条回复的末尾把归纳出的改法列给用户, 问要不要记成以后的规则(这场不写稿, 就在办完用户这次的事之后说)。"
    "发出这条回复之前调 ack_edit_digest, through 原样传回, rules_recorded 传 0; 之后一周内不会再出现。"
    "用户之后说要哪几条, 用 record_rule 记(soft, scope=project), 再调一次 ack_edit_digest(through 不变, rules_recorded "
    "填一共记了几条)。")


EDIT_DIGEST_MESSAGE = ("这个项目最近发出去的稿子里有 {changed} 篇在发布前被人改过。这批稿子交完, 我把反复出现的改法"
                       "(有的话)列给你, 你看哪几条要记成以后都照着写的规则(都不要也行)。")
# ack 传来的 through 不是摘要给出去的那个(猜的、自己拼的)时的 400。说给模型听: 去哪儿拿回原来那个, 不要猜。
ACK_THROUGH_UNKNOWN = ("through 不是这个项目的 edit_digest 给出去的那个时间, 这次没记下。原样传 edit_digest.through"
                       "(或者上次 ack_edit_digest 返回的 through); 都不在眼前了, 就用开场那次一样的参数再调一次 open_project "
                       "拿回 edit_digest(没 ack 之前每次打开都带; 返回里没有它就是已经有人记下了, 不用再调)。不要自己猜一个时间。")


def _avg(xs) -> int | None:
    xs = [x for x in xs if isinstance(x, (int, float))]
    return round(sum(xs) / len(xs)) if xs else None


def archive_pending(client, project_id: str, *, user_id: str | None) -> dict | None:
    """这个身份在这个项目近 ARCHIVE_PENDING_DAYS 天抽了、还没存档销账的牌(W-29)。有就回
    ``{"cards": 张数, "oldest_drawn_at": 最早那张的发牌时间, "next_step": ARCHIVE_PENDING_NEXT_STEP}``, 没有回 None。

    张数含这一次刚发的牌: 挂在 draw_angles 返回上时, 它就是在说"这一批写完要存档"; 比这一批更早的还挂着,
    oldest_drawn_at 就早于这次发牌。同一次发牌的牌 drawn_at 都一样。

    复用简报 angle_debt 那一条查询(store.angle_debt, 只取最早的一行 + 精确计数): 每次调用只多一次查询, 走
    (project_id, drawn_at) 那个索引。只数 drawn_by = 调用者这个身份的行, 别的身份、别的项目的牌都不算 —— 但同一位
    写手这一天可能开了几场, 数到的不只是这一场抽的(几个人共用一把钥匙时更是)。因此只挂在这一场确实在用牌的
    回包上: 不过归属闸, 只被已过闸的 draw_angles、带 angle_key 的 check_drafts 在它们成功之后调(tools._archive_pending)。
    查询失败时 store.angle_debt 自己留痕、回 0, 这里就回 None; 工具层再兜一层, 怎么都不会把工具结果弄坏。

    W-31(10-27): 这个身份这一天里存档时带的 angle_key 对不上台账(没有这个 key / 已经销给别的稿子)的, 多带一个
    ``angle_key_mismatch``: ``{"drafts", "unknown", "used", "by_problem", "keys"(最多 ANGLE_KEY_MISS_SHOW 个, 截断),
    "last_at", "note"}``。``unknown`` 同回包的 unknown_angle_keys(这个项目台账里没有的三种), ``by_problem`` 分开数,
    ``note`` 按出现的那几种拼(_angle_key_mismatch_note)。从进程内存读(commit_drafts 记的), 不多查库; 没有就不带。
    """
    if not user_id:
        return None
    # W-38: 这里【不】排除查重时带过的牌 —— 它挂在 check_drafts 的回包上, 刚查过的那几张正是该存档的(存档才有参考分、
    # 规则检查和交付模板); 没存上也不丢(发出去以后 tv-sync 从底稿对回来), 所以 next_step 只叫模型存, 不叫它跟用户说。
    # W-38 上线之前抽的不算(ANGLE_DEBT_SINCE, 同简报): 那些多半写完发出去了, 只是当时查重没记稿子、对不回来。
    debt = store.angle_debt(client, project_id, user_id, ARCHIVE_PENDING_DAYS, sample=1, oldest_first=True,
                            since=ANGLE_DEBT_SINCE)
    cards = int(debt.get("unconsumed") or 0)
    if cards <= 0:
        return None
    block = {"cards": cards, "oldest_drawn_at": debt.get("oldest_drawn_at"),
             "next_step": ARCHIVE_PENDING_NEXT_STEP}
    # W-31: 这一天里存档带的 key 对不上台账的, 一并说(进程内存, 不多查库)。只在还挂着牌时带 —— 那些牌就是没销掉的
    miss = _recent_angle_key_misses(project_id, user_id)
    if miss:
        block["angle_key_mismatch"] = miss
    return block


def _note_angle_key_misses(project_id, user_id, problems: list[dict]) -> None:
    """存档时 key 对不上台账的那几篇记一笔(W-31), 给之后的 archive_pending 用。每篇带自己的时刻, 记之前先剪掉过了
    窗口的(_unexpired_angle_key_misses), 不是最近一笔还在就整段留着。不抛。"""
    if not problems or not user_id:
        return
    try:
        now = _utcnow()
        k = (str(project_id), str(user_id))
        with _angle_key_misses_lock:
            _angle_key_misses[k] = _unexpired_angle_key_misses(k, now) + [
                {"at": now, "problem": p["problem"], "angle_key": p["angle_key"]} for p in problems]
    except Exception:                                   # noqa: BLE001 — 提醒, 绝不拖垮入库
        logger.warning("commit_drafts: 记 angle_key 对不上的那一笔失败 (project=%s)", project_id, exc_info=True)


def _unexpired_angle_key_misses(k: tuple[str, str], now: datetime) -> list[dict]:
    """(项目, 写手) 记下的对不上的那几篇里, 还在 _ANGLE_KEY_MISS_TTL 窗口里的(每篇按自己的时刻算)。调用方持锁。"""
    return [m for m in _angle_key_misses.get(k) or [] if now - m["at"] <= _ANGLE_KEY_MISS_TTL]


def _recent_angle_key_misses(project_id, user_id) -> dict | None:
    """调用者在这个项目近 ARCHIVE_PENDING_DAYS 天存档时 key 对不上台账的篇数和其中几个 key(W-31); 没有回 None。
    只数还在窗口里的那几篇, keys 也只从它们里挑; 全过期了就把这一笔清掉。"""
    now = _utcnow()
    k = (str(project_id), str(user_id))
    with _angle_key_misses_lock:
        kept = _unexpired_angle_key_misses(k, now)
        if kept:
            _angle_key_misses[k] = kept
        else:
            _angle_key_misses.pop(k, None)              # 过期的顺手清掉, 进程里不越攒越多
    if not kept:
        return None
    n: dict[str, int] = {}
    keys: list[str] = []
    for m in kept:
        n[m["problem"]] = n.get(m["problem"], 0) + 1
        if m["angle_key"] not in keys and len(keys) < ANGLE_KEY_MISS_SHOW:
            keys.append(m["angle_key"])
    unknown = sum(n.get(c, 0) for c in ANGLE_KEY_ABSENT)
    used = n.get(store.ANGLE_KEY_USED, 0)
    return {"drafts": unknown + used, "unknown": unknown, "used": used, "by_problem": n,
            "keys": keys, "last_at": max(m["at"] for m in kept).isoformat(),
            "note": _angle_key_mismatch_note(n)}


def _angle_key_mismatch_note(n: dict[str, int]) -> str:
    """archive_pending 里 angle_key_mismatch 那句话, 按出现的问题拼(W-31 复审)。

    「牌其实写完存了、不用为它们再写」只对 unknown / used 说: 那两种是这个项目的牌写了却带错了 key。别的项目的牌、
    台账里没有这一行的, 这个项目挂着的牌跟那几篇无关。「不要自己编号、缩写或改写」只对形状不对的(unknown)说。
    记的是 (项目, 身份), 不分是哪一场, 所以那几篇可能是这位写手别的对话存的: 只给模型看, 不叫它问用户
    —— 这一场存的那几篇, score_drafts 当时的 angle_key_warning 已经说过。"""
    unknown, used = n.get(store.ANGLE_KEY_UNKNOWN, 0), n.get(store.ANGLE_KEY_USED, 0)
    other, missing = n.get(store.ANGLE_KEY_OTHER_PROJECT, 0), n.get(store.ANGLE_KEY_NOT_IN_LEDGER, 0)
    parts = []
    if unknown or used:
        parts.append(
            f"cards 里有的牌其实已经写完存档了: 这个项目有 {unknown + used} 篇存档时带的 angle_key 在台账里对不上"
            "(keys 里是它们带的 key), 所以那几张没销账。已经存了的不用重存, 也不用为那几张牌再写一遍"
            + (f"; 之后每篇存档时的 angle_key 照 draw_angles 返回里分给它的那个原样复制({fp.ANGLE_KEY_HEX_LEN} 位十六进制), "
               "不要自己编号、缩写或改写" if unknown else "") + "。")
    if other:
        parts.append(f"有 {other} 篇存进这个项目时带的是别的项目抽的牌, 那几张销不到这个项目的账上, 跟这里挂着的牌无关。")
    if missing:
        parts.append(f"有 {missing} 篇带的 angle_key 形状是对的({fp.ANGLE_KEY_HEX_LEN} 位十六进制), 但台账里没有这一行: "
                     "多半是发牌时台账没写进去, 不是编的或抄错的。")
    parts.append("这几篇可能是这一场存的, 也可能是这位写手别的对话存的; 这一场存的, score_drafts 当时已经说过。"
                 "不用回头处理, 也不跟用户提。")
    return "".join(parts)


def edit_digest(client, project_id: str, *, user_id: str | None = None,
                team_id: str | None = None,
                now: datetime | None = None) -> dict | None:
    """这个项目该不该给一份"人改了什么"的摘要: 上次看过不到一周、或者新改过的不到 3 篇 → None。"""
    assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    now = now or _utcnow()
    ack = store.tv_edit_digest_ack(client, project_id)
    if ack:
        acked_at = tvlink._as_dt(ack.get("acked_at"))
        if acked_at and now - acked_at < timedelta(days=EDIT_DIGEST_EVERY_DAYS):
            return None
    got = store.tv_edit_diffs_since(client, project_id, (ack or {}).get("acked_through"), min_rev=tvlink.DIFF_REV)
    changed = [r for r in got["rows"] if r.get("changed")]
    if len(changed) < EDIT_DIGEST_MIN_CHANGED:
        return None
    # through = 这次真看到的最后一行(库里按时间从旧往新排好的); 后面还有的(more)下次接着看, 不会被跨过去
    through = str(changed[-1].get("computed_at") or "")
    examples = []
    for r in reversed(changed[-EDIT_DIGEST_EXAMPLES:]):         # 例子给最近的几篇
        ex: dict = {"title": r.get("published_title") or r.get("draft_title")}
        if r.get("title_changed"):
            ex["title_before"] = r.get("draft_title")
        if r.get("removed_sentences"):
            ex["removed"] = list(r["removed_sentences"])[:3]
        if r.get("added_sentences"):
            ex["added"] = list(r["added_sentences"])[:3]
        if r.get("edited_sentences"):
            ex["rewritten"] = [{"before": a, "after": b} for a, b in list(r["edited_sentences"])[:3]]
        examples.append(ex)
    out = {"through": through, "since": (ack or {}).get("acked_through"),
           "pairs": got["pairs"], "changed": len(changed),
           "title_changed": sum(1 for r in changed if r.get("title_changed")),
           "rewritten_sentences": sum(int(r.get("edited_count") or 0) for r in changed),
           "chars": {"draft_avg": _avg(r.get("draft_chars") for r in changed),
                     "published_avg": _avg(r.get("published_chars") for r in changed)},
           "examples": examples, "task": EDIT_DIGEST_TASK,
           # W-33(10-30): 10-21～10-26 摘要给了 8 次只 ack 过 1 次, 模型拿到就直接去发牌了 —— 加一句原样转给用户的话
           # (同 desk_gap / skill_update), 至少让写手看得见。何时 ack 见 EDIT_DIGEST_TASK: 改法列在交付那条回复的末尾,
           # 发出那条回复之前就 ack(rules_recorded=0), 不等写手回话; 改法没进这一轮的回复就不 ack(不然那批差异再也进不了摘要)
           "message": EDIT_DIGEST_MESSAGE.format(changed=len(changed))}
    if got["more"]:
        out["more_after_through"] = True        # 一次没看完: 看完这份、ack 之后, 下一份从 through 接着往后
    bd, bp = _avg(r.get("brand_draft") for r in changed), _avg(r.get("brand_published") for r in changed)
    if bd is not None or bp is not None:
        out["brand_mentions"] = {"draft_avg": bd, "published_avg": bp}
    return out


def open_edit_block(client, project_id: str, *, user_id: str | None = None, team_id: str | None = None) -> dict | None:
    """open_project 带的改稿那一块。写手有自己的身份: 只说自己的改稿有没有等着学的(style_learning), 不给全项目混在一起的摘要
    —— 2026-12-17 有三条写手的规则就是从别人改的稿里归纳出来的。全队共用一个身份: 照旧是 edit_digest。"""
    if _personal_identity(user_id, team_id):
        return style_learning(client, project_id, user_id=user_id, team_id=team_id)
    return edit_digest(client, project_id, user_id=user_id, team_id=team_id)


def ack_edit_digest(client, project_id: str, through: str, *, user_id: str | None = None,
                    team_id: str | None = None,
                    rules_recorded: int = 0) -> dict:
    """记下这份摘要看过了(through 之前的差异不再进摘要), 一周内不再给。"""
    assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    t = tvlink._as_dt(through)
    if t is None:
        raise ValueError(ACK_THROUGH_UNKNOWN)
    if t > _utcnow() + timedelta(hours=1):
        # 水位只往前走, 传错一个将来的时间就永远收不到摘要了 —— 摘要给的 through 不会比现在晚
        raise ValueError("through 比现在还晚, 不是 edit_digest 给的那个时间; 原样传回")
    if not isinstance(rules_recorded, int) or isinstance(rules_recorded, bool) or not 0 <= rules_recorded <= 20:
        raise ValueError("rules_recorded 是这次记了几条规则(0~20 的整数)")
    if not store.tv_edit_diff_at(client, project_id, t):
        # 2026-10-30 复审: 只认摘要真给出去的那个 through(某一行差异的 computed_at)。ack 挪到交付那条回复之前以后, 摘要多半
        # 已经离得很远; 原来任何像日期的都收, 模型猜一个「2026-10-30」就被收下, 水位只往前走, 用户没看过的差异(含
        # more_after_through 那一截)再也进不了摘要。之后 tv-sync 又加了新差异不要紧: 给出去的那一行还在(store.tv_edit_diff_at)。
        raise ValueError(ACK_THROUGH_UNKNOWN)
    kept = store.tv_edit_digest_ack_upsert(client, project_id, acked_through=t.isoformat(),
                                           acked_by=str(user_id) if user_id else None, rules_recorded=rules_recorded)
    return {"acked": True, "through": kept, "rules_recorded": rules_recorded,
            "next_after_days": EDIT_DIGEST_EVERY_DAYS}


# 从 2026-12-02 起记原话: 写手问「这条是什么时候、通过什么内容录进去的」, 原来答不出 —— source_feedback 写死成 "deskcore"。
# 现在 record_rule 多一个可选的 user_said(用户当时说的那句话), 存进同一列(基线里就有, 不用迁移), 前面垫一个固定的开头:
# 这一列里老的值五花八门(老写作台的反馈原文、「手动添加」「导入」、种子批次的名字), 只有带这个开头的才当原话念出来。
#   · 限长 RULE_SAID_MAX 个字, 先打码再截(同 judge 那块的 detail)。
#   · 跨项目隔离同规则原文一个判据(isolation.foreign_markers): 原话里带了别的项目的专属词(global 规则: 任何项目的专属词),
#     **只是不存这句原话**, 规则照记, 回包带一句 —— 用户随口提了一句别的项目, 不该让一条干净的规则记不上。
#   · 只在这条规则第一次记下的时候存。原文一样再记一次命中的是同一行(db.upsert_memory 不动这一列): 留着的是录入时的那一句,
#     以前没记过原话的老规则也不补 —— 页面上的「录入时的原话」和录入日期是同一天的事。
#   · 原话里的页面链接(``…/v/令牌``, 稿子页或规定页的)存之前换成 RULE_SAID_LINK(2026-12-02 复审): 拿到链接就能在有效期内
#     打开那一页, viewpage 的口径是令牌和整条链接不进任何一张表; 不换的话它会跟着原话进 memories、my_rules 的回包和规定页。
#     没写 http 的(「desk.example.com/v/…」)也认, 认的是 /v/ 后面那段令牌。每一段都封了顶, 线性时间(同 tvlink._VIEW_NOTE_RE)。
RULE_SAID_PREFIX = "deskcore 原话: "
RULE_SAID_MAX = 300
RULE_SAID_LINK = "(页面链接)"
_RULE_SAID_LINK_RE = re.compile(r"(?:https?://[^\s/]{1,260}(?:/[A-Za-z0-9._~-]{1,60}){0,6})?/v/[A-Za-z0-9_-]{16,400}")
RULE_SAID_ISOLATION_NOTE = "用户的原话里带了项目专属词(可能串项目), 这句原话没有存; 规则本身照记了, 不用重试。"
RULE_SAID_EXISTING_NOTE = "这条规则之前就记过: 原话只在第一次记的时候存, 这次这一句没有存; 规则本身照记了。"


def _rule_said(row) -> str | None:
    """一条规则录入时用户说的那句话(record_rule 的 user_said 存下的); 当时没有记是 None。"""
    stored = (row or {}).get("source_feedback")
    if isinstance(stored, str) and stored.startswith(RULE_SAID_PREFIX):
        return stored[len(RULE_SAID_PREFIX):].strip() or None
    return None


PERSONAL_COMMENT_RULE_NOTE = ("注意：这条评论规则记在了你的个人层，其他写评论的同事看不到；用户要同项目的同事也用，"
                              "调 set_rule_state 的 share 分享给他们（只作建议）。")
RECORD_TEAM_REFUSED = ("这条没记: 直接记进团队层(layer='team')要团队规则管理员。用户想让同项目的同事也用, 先按默认的个人层记下, "
                       "再用 set_rule_state 的 share 分享给他们: 马上生效, 只作建议, 不用找负责人。")
RECORD_SHARED_HARD = ("这条没改: 用户已经把它分享给同事了, 分享的只作建议, 不能必须守。用户要它必须守, 先用 set_rule_state 的 "
                      "unshare 收回来(memory_id={mid}), 再记一次。")
# 2026-12-31(codex review on aw#249): 原文一样的规则再记一次命中的是同一行, 方向会被改掉。照着产品贴的规则再给精品贴记一条,
# 原来那条就不管产品贴了, 回包还说记成了 —— 有一头是精品向时先不写, 说清两条路
RECORD_PREMIUM_CLASH = ("这条没记: 原文一样的规则已经有一条(memory_id={mid}), 现在标的方向是「{old}」。照这样记只会动那一条, 不会多出"
                        "一条。两种贴都要守, 就在开头写上是哪种贴再记, 比如「精品贴：……」; 只是要改它管哪种贴, 用 set_rule_state 的 "
                        "set_direction。")


def _refuse_premium_clash(client, *, owner, scope: str, project_id, layer: str, content: str, applicability: str) -> None:
    """原文一样的规则已经在库里、这次说的方向和它不一样、而且有一头是精品向: 报 RuleInputError。找法同 db.upsert_memory 认
    同一条的那几样。这次没说方向的不拦: 那样记不改方向(升成硬约束、换一份 check 都是这么记的)。"""
    if not applicability:
        return
    q = client.table("memories").select("*").eq("user_id", owner).eq("scope", scope).eq("content", content)
    q = q.eq("project_id", project_id) if scope == "project" else q.is_("project_id", "null")
    row = next((r for r in (q.execute().data or []) if store.row_layer(r) == layer), None)
    if row is None:
        return
    old = (row.get("applicability") or "").strip()
    if old != applicability and (_premium_only(row) or applicability == PREMIUM_TAG):
        raise RuleInputError(RECORD_PREMIUM_CLASH.format(mid=row.get("id"), old=old or "通用"))


def record_rule(client, project_id: str, content: str, *, severity: str = "soft",
                scope: str = "project", layer: str = "personal",
                user_id: str | None = None,
                team_id: str | None = None,
                team_rule_admin: bool | None = None,
                applicability: str = "", check: dict | None = None, user_said: str = "",
                by_name: str | None = None, by_key: str | None = None) -> dict:
    """沉淀一条规则(默认个人层 ``layer='personal'``, 只管自己; 显式 ``layer='team'`` 需团队规则管理权限, 全队共享)。severity='hard' 的下次进 P0。

    复用 db.upsert_memory —— 它带并发安全(keyed lock + CAS 重试)和
    rule_kind/rule_payload 的向后兼容 strip, 别绕过它自己 insert。
    force_confirmed=True: 这条路径是用户明确说「以后都这样」才走的, 不需要
    频次阈值(那是给自动抽取的候选留人工复核用的)。

    ``check``(2026-10-20): 词表 / 某个词能不能出现在哪 / 字数范围这类规则, 再带一份代码能执行的形状, 存进
    ``rule_kind`` / ``rule_payload``, score_drafts 存档时逐篇查(deskcore/rulecheck.py)。**先校验再写**: check 写错
    整条不落库、报 CheckError(工具层映成 400), 免得规则记上了而检查是坏的、谁也不知道。

    2026-11-11: 回包带 ``given_when_writing_comments``(这条规则写评论时给不给, 判据同 comments_for 的 ``_is_comment_rule``;
    停用着的不给, 另带 ``muted_note``); 开头那一句只说评论的规则, check 的 where 存成只查评论, max_len 的不存
    (回包带 ``check_where_note``)。明说了 where、里面没有 comments 的照存(2026-11-12)。

    ``user_said``(2026-12-02): 用户当时说的那句话, 存进 ``source_feedback``(见 ``RULE_SAID_PREFIX`` 上面那段); 回包的
    ``user_said`` 是库里这条规则留着的那一句, 这次没存上的带一句 ``user_said_note``。

    2026-12-11(docs/deskcore.md §3.53): upsert_memory 一回来、后面两次写之前, 往 ``rule_edits`` 记一行新记 / 合并
    (``_record_rule_log``; ``by_name`` / ``by_key`` 是 app 注入的调用者备注名和钥匙指纹)。记不上只记一行警告, 不影响回包。
    """
    # 审计 COR-015。scope='global' 时 project_id 其实不参与写入, 但照样校验 ——
    # 规则是"每个项目级入口都以这一行开头", 留例外就等于留一个以后会被忘掉的
    # 缺口, 而这里的代价只是一次主键查询。
    assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    effective_team = _effective_team(user_id, team_id)
    # 2026-11-02 外部审计 11-02 F06: 参数校验(原文 / 档位 / 范围 / 层级 / check / 方向)全部在写库之前做完, 错了一行不写、报
    # RuleInputError(工具层映成 400)。方向档原来是写完规则之后才查的: applicability="产品向为主" 报了错(还是 500), 可规则
    # 已经以「已确认、无方向」落了库 —— 每个方向的项目都注入它, 调用方收到的却是一次失败。
    content = (content or "").strip()
    if not content:
        raise RuleInputError("规则原文是空的")
    severity = (severity or "soft").lower()
    if severity not in ("hard", "soft"):
        raise RuleInputError("severity 只能是 'hard' 或 'soft'")
    if scope not in ("project", "global"):
        raise RuleInputError("scope 只能是 'project' 或 'global'")
    layer = (layer or "personal").strip().lower()
    if layer not in store.RULE_LAYERS:
        raise RuleInputError("layer 只能是 'personal'（只管自己）或 'team'（全队共享）")
    if layer == "team" and not _is_team_rule_admin(user_id, effective_team, team_rule_admin):
        raise PermissionError(RECORD_TEAM_REFUSED)
    rule_check = rulecheck.normalize_check(check) if check is not None else None
    # 开头那一句只说评论的规则, check 只查评论(2026-11-11, 见 COMMENT_CHECK_NOTE 上面那段): 存下去的就是收窄之后的那一份
    # (没写 where 的也收窄; 明说了 where、里面没有 comments 的照存, 2026-11-12 复审 C1)
    narrowed = rule_check is not None and _comment_only_where(
        content, rule_check[0], rule_check[1], where_given=isinstance(check, dict) and check.get("where") is not None)
    if narrowed:
        rule_check = (rule_check[0], {**rule_check[1], "where": ["comments"]})
    # 只说评论的规则带 max_len: 字数检查查不了评论, 存下去只会拿去数笔记正文 —— 不存(2026-11-12 复审 C3)
    len_dropped = rule_check is not None and rule_check[0] == "max_len" and _comment_only_text(content)
    if len_dropped:
        rule_check = None
    applicability = (applicability or "").strip()
    if applicability not in RULE_DIRECTIONS and [t for t in RULE_DIRECTIONS if t in applicability]:
        raise RuleInputError(
            f"applicability={applicability!r} 里带了方向词但不等于 "
            f"{list(RULE_DIRECTIONS)} 之一。方向档是精确匹配的, "
            "半个词会让这条规则在两个方向上都被挡掉。")

    from .isolation import foreign_markers
    projects = store.isolation_projects(client, owner_id=effective_team)
    target = next((p for p in projects if str(p["id"]) == str(project_id)), None)
    if target is None:
        raise RuntimeError("项目标记未查到，未写规则")
    # 必须带的话术也过同一道(10-20): 它会变成"必须改: 正文里没有「X」"回给写手, X 是别的项目的品牌名时等于叫模型往这个
    # 项目里写别家的名字。禁用词 / 正则不过: 它们只会让稿子少写什么, 禁掉别家的名字恰恰是常见用法。
    guarded = content
    if rule_check is not None and rule_check[0] == "required_phrase":
        guarded = content + "\n" + "\n".join(rule_check[1]["any"])
    conflicts = foreign_markers(guarded, target, projects, global_scope=scope == "global")
    if conflicts:
        terms = sorted({t for c in conflicts for t in c["terms"]})
        raise ProjectIsolationRejected("规则含项目专属词「" + "、".join(terms) + "」，可能串项目，未写入。请核对项目；项目专属规则不要记为全局规则。")
    # 原话(2026-12-02): 页面链接先换掉, 先打码再截; 过和原文同一道隔离, 过不了的只是不存这一句(见 RULE_SAID_PREFIX 上面那段)
    said = user_said.replace("\x00", "").strip() if isinstance(user_said, str) else ""
    said = _RULE_SAID_LINK_RE.sub(RULE_SAID_LINK, said) if "/v/" in said else said
    said = str(mask_secrets(said))[:RULE_SAID_MAX].strip() if said else ""
    said_refused = bool(said) and bool(foreign_markers(said, target, projects, global_scope=scope == "global"))
    if said_refused:
        said = ""

    rule_owner = effective_team if layer == "team" else user_id
    # 多写手模式下记个人规则时若库还没加 layer 列必须拒绝落库(不能静默混进团队层)
    strict_layer = (layer == "personal" and bool(effective_team) and str(effective_team) != str(user_id))
    if strict_layer and scope == "project":
        # 这句他已经分享给同事了(§3.69): 再记一次记到那一条上, 不另记一条一样的个人规则
        try:
            shared = mywriting.shared_copy(client, str(user_id), str(project_id), content)
        except Exception as exc:                        # noqa: BLE001 — 库还没有 layer 列: 没有分享这回事, 下面那一写自己会拒
            if not store._memory_layer_column_missing(exc):
                raise
            shared = None
        if shared and severity == "hard":
            raise RuleInputError(RECORD_SHARED_HARD.format(mid=shared))
        if shared:
            layer, strict_layer = "team", False
    _refuse_premium_clash(client, owner=rule_owner, scope=scope, project_id=project_id, layer=layer, content=content,
                          applicability=applicability)
    row = db.upsert_memory(
        client, user_id=rule_owner, scope=scope, content=content,
        source_feedback=RULE_SAID_PREFIX + said if said else "deskcore",
        project_id=project_id if scope == "project" else None,
        force_confirmed=True, severity=severity,
        # 用户是【明确指定】了 hard/soft 才走到这里的, 所以命中已存在的规则时
        # 要把 severity 也写回去。db.upsert_memory 默认不写(自动抽取传的
        # severity 是猜的, 会把手设的 hard 降回 soft), 这条路径必须显式打开 ——
        # 否则"把这条改成硬约束"会返回成功但库里还是 soft, 继续待在 P1。
        # (codex review round-5 P1)
        update_severity=True,
        # F06: 新建的规则一次 insert 就带着方向和 check 落库(upsert_memory 只在新建时写这三列), 下面单独写的那两次
        # 半途失败也不会留下一条「已确认、无方向 / 没有检查」的规则。命中已有规则时它不写这三列, 照旧靠下面那两次
        applicability=applicability or None,
        rule_kind=rule_check[0] if rule_check is not None else None,
        rule_payload=rule_check[1] if rule_check is not None else None,
        layer=layer,
        strict_layer=strict_layer,
    )
    # 新记 / 合并留痕(§3.53): 在后面两次写(方向、check)之前记, 用 upsert_memory 回的那一行。记不上不影响下面任何一步
    if isinstance(row, dict) and row.get("id"):
        _record_rule_log(client, row, user_id=user_id, by_name=by_name, by_key=by_key)
    # 以【库里实际的值】为准回报, 别回报入参 —— 回报入参正是上面那个 bug 之所以
    # 看不见的原因: 库里没改, 返回值却说改了。
    stored = (row or {}).get("severity") or severity
    stored_layer = (row or {}).get("layer") or layer
    out = {"memory_id": (row or {}).get("id"), "severity": stored,
           "scope": scope, "layer": stored_layer, "content": content}
    if stored != severity:
        out["warning"] = (f"请求 severity={severity}, 但库里这条现在是 {stored} —— "
                          "以库里的为准, 请把这个差异告诉用户")
    # 原话照库里留着的那一句回报(同 severity: 不回报入参)。这次给了却没存上的说清为什么
    kept_said = _rule_said(row)
    if kept_said:
        out["user_said"] = kept_said
    if said_refused:
        out["user_said_note"] = RULE_SAID_ISOLATION_NOTE
    elif said and kept_said != said:
        out["user_said_note"] = RULE_SAID_EXISTING_NOTE

    # applicability 得单独写一次: db.upsert_memory 不认这个字段(它是 autowriter
    # 那边的老签名), 而它正是方向档的载体。
    # ⚠️ 写失败必须**上抛**, 不能吞。吞掉的话这条规则会以"无方向"落库 → 之后
    # 每一个方向的项目都注入它, 而调用方收到的是一个成功返回。
    # 方向的校验在最上面(F06), 这里只写。
    if applicability and out["memory_id"]:
        saved = store.update_memory_fields(
            client, out["memory_id"], {"applicability": applicability})
        out["applicability"] = (saved or {}).get("applicability")

    # check 同理单独写(db.upsert_memory 只在新建时写这两列), 写失败同样上抛 —— 吞掉的话用户以为这条会被代码查,
    # 其实没有。回报库里的值, 不回报入参(同 severity 那条的教训)。
    if rule_check is not None and out["memory_id"]:
        kind, payload = rule_check
        saved = store.set_memory_check(client, out["memory_id"], kind, payload)
        stored_kind = (saved or {}).get("rule_kind")
        out["check"] = ({"kind": stored_kind, **((saved or {}).get("rule_payload") or {})}
                        if stored_kind in rulecheck.CHECK_KINDS else None)
        if stored_kind != kind:
            out["check_warning"] = (f"请求 check.kind={kind}, 但库里这条现在是 {stored_kind!r} —— "
                                    "以库里的为准, 请把这个差异告诉用户")
        elif narrowed:
            out["check_where_note"] = COMMENT_CHECK_NOTE

    # 这条规则写评论时给不给(2026-11-11, 审计 C1): 模型在写评论那场对话里记的规矩, 当场就知道下一组评论拿不拿得到它。
    # 按库里实际的那一行算(原文 + 存下的 check), 和 comments_for 取规则是同一个判据(_is_comment_rule)
    stored_row = {**(row or {}), "content": content}
    if rule_check is not None and out["memory_id"]:
        stored_row.update(rule_kind=(saved or {}).get("rule_kind"), rule_payload=(saved or {}).get("rule_payload"))
    if len_dropped:
        out["check_where_note"] = COMMENT_LEN_CHECK_NOTE
        # 这条规则库里已经带着 max_len 的(这次改动之前记下的): 光不存新的不够, 旧的那份还在拿去数笔记正文 —— 清掉
        # (codex review on aw#153: 回包说没存 check, 库里的上限还在, 40 字的正文照报「必须改」)。别的种类的 check 不动。
        # 写失败上抛, 同上面写 check 的那一次: 吞掉的话回包说没有 check, 其实还在查
        if out["memory_id"] and (row or {}).get("rule_kind") == "max_len":
            store.set_memory_check(client, out["memory_id"], None, None)
            stored_row.update(rule_kind=None, rule_payload=None)
    # 停用着的规则 comments_for 不给(store.shared_memories 先筛掉): 原文一样再记一次命中的是同一行, 停用不会被清掉
    # (2026-11-12 复审 C6: 原来照说写评论时会给)
    muted = db.is_memory_muted_now((row or {}).get("muted_until"))
    out["given_when_writing_comments"] = _is_comment_rule(stored_row) and not muted
    if muted:
        out["muted_note"] = RULE_MUTED_NOTE
    if stored_layer == "personal" and (
            _is_comment_rule(stored_row) or _comment_only_text(content)
            or content.lstrip().startswith("评论区")):
        out["warning"] = ((str(out.get("warning") or "") + " " + PERSONAL_COMMENT_RULE_NOTE).strip())

    # 新记的(或改了原文 / 方向的)规则在后台编译(D-121), 不等冷却; 这个调用不等它。
    _kick_rule_compile(client, project_id, reason="record_rule", bypass_cooldown=True,
                       user_id=user_id, team_id=effective_team)
    return out


def _record_rule_log(client, row: dict, *, user_id, by_name, by_key) -> None:
    """record_rule 新记 / 合并往 ``rule_edits`` 记的那一行(2026-12-11, W-73 / W-76 PR 2 第四步, docs/deskcore.md §3.53)。

    按 025 开头的约定: 不另建函数, 应用直接插(``store.rule_edits_append``); ``after`` 是 upsert_memory 回的那一行去掉
    ``embedding``, ``project_id`` 取那一行的(不取请求里的), 合并拿不到改前的整行, ``before`` 是 NULL; 不带 id / created_at。
    新记还是合并看 ``frequency``: db._upsert_memory_locked 新建那一路写的是 1, 命中已有的那一路(CAS 和 3 次都冲突之后的
    强写)写的都是旧值 + 1(≥ 2); 没有、不是整数的算合并(合并同样允许 before 为 NULL)。唯一认错的一种: 3 次 CAS 都冲突、
    强写又没回行时它回的是读到的旧行, 那时旧值是 1 就会记成新记 —— 极少, 形状照样合 025, 不为它多读一次。
    via 写死 'chat'(record_rule 只有对话一条路), 名字和钥匙指纹同 set_rule_state(``_chat_by_name`` / ``_chat_by_key``)。

    **记不上不让 record_rule 失败**: 规则已经存下了, 这时报错就是 F06 那种「调用方收到失败、库里却有」。所以吞掉所有异常
    (表不在、CHECK 不过、网络、形状不对的 ValueError), 只记一行警告: 错误类型和码、memory_id 前 8 位。没有报错原文(025 的
    CHECK 失败时报错里带整行, 也就是规则原文)、完整 id、名字、钥匙指纹。不重试。

    接受的竞态(025 开头写的二选一, 选了不建函数): 这一行是另一个请求、不拿规则的行锁, upsert 和它之间要是插进一次页面上的
    改动, 那次改动的编号反而更小, 列表里合并排在它后面, 撤那次改动会被误拒成 changed_again。窗口只有一个请求来回。"""
    mid = str(row["id"])
    freq = row.get("frequency")
    pid = row.get("project_id")
    try:
        store.rule_edits_append(client, {
            "project_id": str(pid) if pid else None,
            "memory_id": mid,
            "target": "rule",
            "action": "create" if isinstance(freq, int) and not isinstance(freq, bool) and freq == 1 else "merge",
            "before": None,
            "after": {k: v for k, v in row.items() if k != "embedding"},
            "via": "chat",
            "by_name": _chat_by_name(by_name, user_id),
            "by_key": _chat_by_key(by_key),
        })
    except Exception as exc:  # noqa: BLE001 — 规则已经存下了, 留痕记不上不能让这次调用失败; 报错原文不进日志
        logger.warning("record_rule: 这次新记 / 合并没留痕(memory=%s) %s", mid[:8], _edit_exc_label(exc))


# ══════════════════════════════════════════════════════════════════════
# 规则台账: 让写手自己看见、自己升降、自己停用
# ══════════════════════════════════════════════════════════════════════
#
# 这三个操作以前只有直连数据库才能做, 也就是只有运维能做。那意味着技艺库
# 的进化速度被"写手找运维"这个环节卡死, 而真正知道一条规则好不好用的只有
# 天天写的那个人。把控制权交到工具层, 这套东西才谈得上自己长。

_RULE_ACTIONS = ("mute", "unmute", "retire", "promote", "set_direction")
_RULE_SHARE_ACTIONS = ("share", "unshare", "off_for_me", "on_for_me", "keep")     # §3.69: 只有写手各有自己身份时才有
RULE_OFF_FOR_ME = "我关掉了"                     # 台账的一种状态: 团队的软规则, 这位写手在这个项目上只对自己关掉
# 台账里试用档的规则原文照列(写手要看得见库里有什么), 可它们不进简报、也不给写评论 —— 11-10 一位写手的模型把一条试用档的旧评论
# 规则当成了项目要求, 和负责人新定的配比对着放(2026-11-11)。回包里说清: 不生效的不用守, 和别的说法不一样不算冲突
RULE_MUTED_NOTE = "这条规则现在是「已停用」状态, 写稿、写评论都不会给; 要它重新生效, 调 set_rule_state 的 unmute。"
MY_RULES_STATE_NOTE = ("state 是「试用」「已停用」的现在不生效: 写稿、写评论都不用守, 和生效中的规则或 comment_set 说法不一样"
                       "也不算冲突。用户说哪条过时了, 当场用 set_rule_state 停掉, 不用等负责人。")
MY_RULES_SHARE_NOTE = ("带 shared_by 的是同事分享的, 只作建议: 用户不想用, 用 set_rule_state 的 off_for_me 只对他自己关掉。"
                       "state 是「我关掉了」的就是这样关掉的, 同事照常用。")


def _rule_used_for(row: dict, project: dict) -> str:
    """这条规则写什么的时候会带: 硬约束两边都带; 软的按 set_comment_rules_apart 和 _is_comment_rule 那两道分。"""
    if (row.get("severity") or "soft").lower() == "hard":
        return "写内容和写评论"
    if not _is_comment_rule(row):
        return "写内容"
    return "写评论" if set_comment_rules_apart(project, [row])[1] else "写内容和写评论"


def _turned_off(client, pid: str, uid, team, rows: list[dict]) -> set[str]:
    """这位写手在这个项目上只对自己关掉的那几条的编号。读不到当没有: 台账和页面照出。"""
    if not sharing.multi_writer(uid, team) or not any(sharing.others_advice(r, uid) for r in rows):
        return set()
    try:
        return set(styleprefs.load(client, pid, uid)[0]["off"])
    except Exception as exc:                            # noqa: BLE001 — 报错原文不进日志
        logger.warning("rules ledger: turned-off rules unreadable (%s, project=%s)", type(exc).__name__, str(pid)[:8])
        return set()


def _ledger_entries(project: dict, rows: list[dict], *, uid=None, team=None, off=()) -> list[dict]:
    """台账里的那几行(``store.rules_ledger`` 读回来的)→ my_rules 回的 ``rules``, 排好了序。「本项目的规定」那一页
    (rules_page_data)用的也是这一份: 每条现在是什么状态只在这里判一处。

    ``uid`` / ``team``: 写手有自己的身份时给(§3.69), 多出谁分享的、管写什么; ``off``: 他只对自己关掉的那几条的编号。"""
    direction = detect_direction(project.get("name") or "")
    writers = sharing.multi_writer(uid, team)
    out = []
    for r in rows:
        muted = db.is_memory_muted_now(r.get("muted_until"))
        status = (r.get("status") or "candidate").lower()
        tag = (r.get("applicability") or "").strip()
        blocked = bool(direction) and bool([t for t in DIRECTION_TAGS if t in tag]) \
            and direction not in tag
        if status != "confirmed":
            state = "试用"          # 不进简报, 等升档
        elif muted:
            state = "已停用"
        elif str(r.get("id")) in off and sharing.others_advice(r, uid):
            state = RULE_OFF_FOR_ME
        elif blocked:
            state = "方向不符"      # 在别的方向上生效, 这个项目上不注入
        else:
            state = "生效中"
        out.append({
            "memory_id": r.get("id"),
            "content": r.get("content") or "",
            "state": state,
            "severity": (r.get("severity") or "soft").lower(),
            "scope": r.get("scope"),
            "layer": store.row_layer(r),
            "direction": tag or "通用",
            "votes": r.get("frequency") or 1,
            "muted_until": r.get("muted_until"),
            "created_at": r.get("created_at"),
        })
        if writers:
            out[-1]["used_for"] = _rule_used_for(r, project)
            by = sharing.sharer(r, team)
            if by:
                out[-1]["shared_by"] = "我" if by == str(uid) else sharing.sharer_name(by)
        # 录入时用户说的那句话(2026-12-02 起 record_rule 记的; 之前的规则当时没有记, 没有这一项)
        # 同事分享的不带: 那句话是他跟写作台说的(§3.69), 只有他自己看得到
        said = _rule_said(r)
        if sharing.someone_elses(r, uid, team):         # 更早的身份名下的老规则也走这里: 本来就没记过的不说成不给看
            if said or sharing.sharer(r, team):
                out[-1]["user_said_private"] = True
        elif said:
            out[-1]["user_said"] = said
        # 存档时会被代码逐篇查的那几条带上它的 check(10-20): 写手问"这条怎么没拦住"时看得见查的是什么。
        # 给的是查的时候真用的那一份(2026-11-11): 开头那一句只说评论的规则, where 按只查评论算(_comment_check_rule),
        # 和库里存的不一样时带一句 check_note
        effective = _comment_check_rule(r)
        spec = rulecheck.spec_of(effective)
        if spec is not None:
            out[-1]["check"] = spec
            if effective is not r:
                out[-1]["check_note"] = MY_RULES_COMMENT_CHECK_NOTE
    order = {"生效中": 0, "方向不符": 1, "试用": 2, RULE_OFF_FOR_ME: 3, "已停用": 4}
    out.sort(key=lambda x: (order.get(x["state"], 9), -int(x["votes"] or 1)))
    return out


def my_rules(client, project_id: str, *, user_id: str,
             team_id: str | None = None, team_rule_admin: bool | None = None,
             key_fp: str | None = None) -> dict:
    """我这个项目上**全部**规则的台账 —— 含试用档和被我关掉的。

    与简报的口径差别是故意的: 简报只给"现在生效的", 台账要给"库里有的",
    否则写手看不见自己还有什么待裁决、什么被自己静音了。

    2026-12-02: 回包带 ``page``(「本项目的规定」那一页的链接, 见 rules_page_link)和 ``page_next_step``; 发不出链接时
    两样都没有, 别的照旧。2026-12-10: 带了 ``key_fp``(调用这一次的钥匙指纹, 服务端注入)时链接是能在页面上停用 / 恢复的
    那一种(v4, 见 rules_page_link)。
    """
    project = assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    effective_team = _effective_team(user_id, team_id)
    is_admin = _is_team_rule_admin(user_id, effective_team, team_rule_admin)
    rows = store.rules_ledger(client, user_id=user_id, project_id=project_id, team_id=effective_team)
    direction = detect_direction(project.get("name") or "")
    out = _ledger_entries(project, rows, uid=user_id, team=effective_team,
                          off=_turned_off(client, project_id, user_id, effective_team, rows))
    counts: dict = {}
    raw = {str(r.get("id")): r for r in rows}
    for r in out:
        r["editable"] = sharing.can_manage(raw.get(str(r["memory_id"])), user_id, effective_team, is_admin)
        counts[r["state"]] = counts.get(r["state"], 0) + 1

    # 缺向量的条数要露出来。没向量的规则不会报错、照样注入, 只是**不参与
    # 相关性筛选** —— 于是"这个项目跟这条规则根本不相干, 它却还是进了简报"
    # 这件事从外面完全看不出来。这是这套东西唯一一个还需要跑一次运维命令
    # (cli reembed-rules)才能补上的洞, 不显示出来就没人会想起去跑。
    # None = 查不出来(不是 0)。查不出来就什么都不显示, 别把"不知道"渲染成
    # 一个看起来正常的数字。
    #
    # 多写手的普通写手(ROC1.0 审查): reembed_my_rules 只补他自己名下的行(个人层), 补不了团队层 —— 原来合在一起报、
    # 再叫他"调 reembed_my_rules 就能补", 补完回包说已补齐、下次台账还是那个数。分两层数(子查询同原来那四条), 合计照旧进 counts。
    own_missing = team_missing = None
    if str(effective_team or "") != str(user_id or "") and not is_admin:
        own_missing = store.count_rules_missing_embedding(
            client, user_id=user_id, project_id=project_id, team_id=effective_team, layer="personal")
        team_missing = store.count_rules_missing_embedding(
            client, user_id=user_id, project_id=project_id, team_id=effective_team, layer="team")
        missing = (None if own_missing is None and team_missing is None
                   else (own_missing or 0) + (team_missing or 0))
    else:
        missing = store.count_rules_missing_embedding(
            client, user_id=user_id, project_id=project_id, team_id=effective_team)
    if missing:
        counts["缺向量"] = missing

    res = {
        "project_id": project_id,
        "project_name": project.get("name") or "",
        "project_direction": direction or "未判定",
        "rules": out,
        "counts": counts,
        "actions": ("改这些用 set_rule_state: mute(停用一段时间) / unmute(恢复) / "
                    "retire(降回试用档, 不再进简报、写评论也不再给) / promote(试用→生效) / "
                    "set_direction(设成 产品向 / 流量向 / 精品向 / 通用)"),
        "state_note": MY_RULES_STATE_NOTE,
    }
    if sharing.multi_writer(user_id, effective_team):
        res["actions"] += (" / share(把自己的一条分享给写这个项目的同事, 只作建议) / unshare(收回来自己用) / "
                           "off_for_me(团队的一条软规则只对用户自己关掉) / on_for_me(再打开)")
        if any(r.get("shared_by") not in (None, "我") or r["state"] == RULE_OFF_FOR_ME for r in out):
            res["state_note"] += MY_RULES_SHARE_NOTE
    if missing and (own_missing is not None or team_missing is not None):
        # 多写手的普通写手: 个人层叫他自己补, 团队层说清只有团队规则管理员补得了, 别让模型反复调。
        parts = []
        if own_missing:
            parts.append(f"你自己的规则有 {own_missing} 条没有向量。它们照常注入, 但**不参与相关性筛选** —— "
                         "也就是跟本次要写的东西不相干时也会进简报。**调 reembed_my_rules 就能补**(一次 50 条, "
                         "按返回的 remaining 重复调直到归零), 不用找别人。走 record_rule 新记的规则会在写入时自动算"
                         "(db.upsert_memory), 所以这个数只会往下走, 不会自己涨。")
        if team_missing:
            parts.append(f"{'另有' if own_missing else '有'} {team_missing} 条团队层规则没有向量(照常注入, 但不参与相关性筛选)。"
                         "reembed_my_rules 只补你自己的规则, 补不了团队层 —— 需要团队规则管理员调一次 reembed_my_rules, "
                         "你这边不用反复调。")
        res["note_missing_embedding"] = " ".join(parts)
    elif missing:
        res["note_missing_embedding"] = (
            f"有 {missing} 条规则没有向量。它们照常注入, 但**不参与相关性筛选** —— "
            "也就是跟本次要写的东西不相干时也会进简报。"
            # ⚠️ 这句话是直接送到模型眼前的, 它会盖过 SKILL.md 里的指引。
            # 原来写的是"运维跑一次 cli reembed-rules" —— 那正好把用户推回
            # 运维环节, 而这一轮做 reembed_my_rules 就是为了消灭那个环节。
            # (codex review · PR #74)
            "**调 reembed_my_rules 就能补**(一次 50 条, 按返回的 remaining 重复调"
            "直到归零), 不用找别人。"
            "走 record_rule 新记的规则会在写入时自动算(db.upsert_memory), "
            "所以这个数只会往下走, 不会自己涨。")
    page = rules_page_link(project, user_id=user_id, team_rule_admin=is_admin, key_fp=key_fp)
    if page:
        res["page"] = page
        res["page_next_step"] = RULES_PAGE_NEXT_STEP
    return res


# ── 「本项目的规定」那一页(2026-12-02, deskcore/viewpage.py 的 render_rules, docs/deskcore.md §3.46) ─────────────
# 写手 12-02 要的: 问一句话, 给一个网页, 看得到这个项目的硬性规定是哪些、什么时候、通过什么内容录进去的。链接跟着 my_rules
# 的回包发(``rules_page_link``), ``rules_page_data`` 是 ``GET /v/{令牌}`` 读库的那一步。开项目的简报一个字不动。
#   · 一页上列四处: 规则台账(和 my_rules 同一份, 同一个状态判法)、交付模板的话题(连最近的改动留痕)、评论的条数和配比、
#     项目总要求(负责人建项目时写的整体要求, system_prompt; 只说有没有、多少字、开头一小段; 12-09 前页面上叫「项目基线」)。
#   · 只读这一个项目: 项目行、这个项目的项目规则、项目 owner 名下的 global 规则(它们在这个项目上也生效, 页面上标着
#     「所有项目通用」)。别的项目的规则、话题、配比一个字不读。
#   · 页面本身不写库。每条规则点开有一句给写手复制回对话里的话(``_rule_copy_line``), 由写手那边的模型用 set_rule_state 照做;
#     那一句里的编号是 memory_id 的前 8 位。
#   · 2026-12-10(docs/deskcore.md §3.50): my_rules 拿得到调用者的钥匙指纹时发 v4 链接, 那一页上写手能改的本项目规则右边直接有
#     停用 / 恢复的开关(rules_page_edit, 只走 027 的 deskcore_rule_set_state), 那几条不再带复制回对话的那一句。
#     读页面(GET)照旧不写库。
RULES_PAGE_NEXT_STEP = ("page.note 是这个项目现在全部规定排好版的页面(规则、交付稿的话题、评论的配比、项目总要求都在上面, "
                        "每条规则带录入日期和录入时用户的原话): 用户问这个项目有哪些规定、哪一条是什么时候怎么录进去的, 把 "
                        "page.note 那一行原样给用户, 链接一个字不改, 不用自己另排一份网页。page.note 里说能在页面上停用、恢复的, "
                        "用户自己能改的本项目规则点一下右边的开关就改好了(关掉是停用 90 天), 不用再在对话里改一遍。"
                        "没有开关、用户又改得了的本项目规则(比如试用的), 点开有一句给用户"
                        "复制回来的话(比如「让这条规则生效(编号 xxxxxxxx): …」): 用户贴回来时, 编号是 memory_id 的前 8 位, "
                        "在 rules 里找到那一条, 用 set_rule_state 照做。用户改不了的团队规则、所有项目通用的规则页面上没有这一句, "
                        "点开写着该找谁、在哪改。")
RULES_PAGE_LOG_MAX = 10                             # 页面上列最近几次话题改动(留痕最多存 DELIVERY_TAGS_LOG_MAX 次)
RULES_PAGE_BASELINE_CHARS = 120                     # 项目总要求只露开头这么多字
RULES_PAGE_COPY_HEAD_CHARS = 30                     # 复制回对话的那一句里带规则开头这么多字
_RULE_COPY_VERBS = {"生效中": "停用这条规则", "方向不符": "停用这条规则", "已停用": "恢复这条规则", "试用": "让这条规则生效",
                    RULE_OFF_FOR_ME: "把我关掉的这条规则重新打开"}


def rules_page_link(project: dict, *, user_id: str | None = None,
                    team_rule_admin: bool | None = None, key_fp: str | None = None) -> dict | None:
    """给这个项目发「本项目的规定」那一页的链接: ``{"url", "expires", "note"}``。功能关着、对外地址定不下来、id 不是
    UUID 都回 None。**不抛**: 发不出链接不许连累 my_rules。

    收的是**项目行**, 不是一个 id: 项目行只有过了归属闸(assert_project_access)才拿得到 —— 拿到链接就能看这个项目的
    全部规定, 不给没过闸的 id 签。⚠️ 回来的 ``url`` / ``note`` 只放进回包: 不记日志、不落库(同 view_link)。

    2026-12-10: 有 ``user_id`` 和 ``key_fp``、改规则的开关开着(``rules_page_edit_live``)时发 v4(页面上能停用 / 恢复);
    差一样照旧发 v3。v4 的链接拿到就能改这把钥匙能改的规则, 和钥匙一样别转给别人(页面上也这么写)。"""
    pid = (project or {}).get("id") if isinstance(project, dict) else None
    try:
        if not pid:
            return None
        if user_id:
            fp_ok = key_fp if (key_fp and rules_page_edit_live()) else None
            return viewpage.mint_rules(pid, viewer_user_id=user_id,
                                       team_rule_admin=bool(team_rule_admin), key_fp=fp_ok)
        return viewpage.mint_rules(pid)
    except Exception as exc:                            # noqa: BLE001 — 增强项, 绝不冒泡; 日志里没有链接
        logger.warning("rules_page_link: 页面链接没发出来(%s, project=%s)", type(exc).__name__, str(pid)[:8])
        return None


def _rule_copy_line(entry: dict) -> str:
    """页面上点开一条规则看到的那一句(写手复制回对话里, 模型照做): 动作 + memory_id 的前 8 位 + 规则开头的几个字。"""
    first = next((ln.strip() for ln in str(entry.get("content") or "").splitlines() if ln.strip()), "")
    head = first[:RULES_PAGE_COPY_HEAD_CHARS] + ("…" if len(first) > RULES_PAGE_COPY_HEAD_CHARS else "")
    verb = _RULE_COPY_VERBS.get(entry.get("state"), "停用这条规则")
    return f"{verb}(编号 {str(entry.get('memory_id') or '')[:8]}): 「{head}」"


def _rules_page_tags(params: dict, tpl: dict | None) -> dict | None:
    """页面上「交付稿的话题」那一块: 没有模板是 None, 模板不管话题是 ``{"unmanaged": True}``, 不然是现在的设置加最近
    ``RULES_PAGE_LOG_MAX`` 次改动(set_delivery_tags 留的痕, 新的在前)。"""
    if tpl is None:
        return None
    if not delivery.wants_tags(tpl):
        return {"unmanaged": True}

    def _tags(v) -> list[str]:
        return [t for t in v if isinstance(t, str)] if isinstance(v, list) else []

    log = []
    raw = params.get(DELIVERY_TAGS_LOG_KEY)
    for e in (raw if isinstance(raw, list) else [])[:RULES_PAGE_LOG_MAX]:
        if not isinstance(e, dict):
            continue
        before, after, changes = e.get("before"), e.get("after"), []
        if isinstance(before, dict) and isinstance(after, dict):
            if before.get("content") != after.get("content"):
                changes.append(f"每篇写的话题 {before.get('content')} 个 → {after.get('content')} 个")
            if before.get("fixed") != after.get("fixed"):
                changes.append(f"固定话题 {_dtags_shown(_tags(before.get('fixed')))} → {_dtags_shown(_tags(after.get('fixed')))}")
        log.append({"at": e.get("at"), "by": str(e.get("by") or "")[:40], "changes": [c[:300] for c in changes]})
    t = tpl["tags"]
    return {"content": t["content"], "fixed": list(t["fixed"]), "locked": list(t.get("locked", [])),
            "conditional": [{"when_any": list(c["when_any"]), "add": c["add"]} for c in t["conditional"]], "log": log}


def _rules_page_comments(project: dict, tpl: dict | None) -> list[str]:
    """页面上「评论」那一块的几句: 一组评论的配比(comment_set 里在数的那几项)和交付模板要的每篇评论条数。"""
    lines = []
    cfg, bad = _comment_set(project)
    if bad:
        lines.append("一组评论的配比现在读不出来, 请截图发 owner。")
    elif cfg:
        if cfg.get("brand_max") is not None and commentstyle._pct(cfg["brand_max"]) < 100:
            lines.append(f"一组评论里提到品牌的最多 {commentstyle._pct(cfg['brand_max'])}%")
        if cfg.get("neutral_min") is not None and commentstyle._pct(cfg["neutral_min"]) > 0:
            lines.append(f"一组评论里至少 {commentstyle._pct(cfg['neutral_min'])}% 是中性评论(不提品牌、不夸也不劝)")
        if cfg.get("short_min") is not None and commentstyle._pct(cfg["short_min"]) > 0:
            lines.append(f"一组评论里至少 {commentstyle._pct(cfg['short_min'])}% 是 {cfg['short_chars']} 字以内的一句话短评")
    c = (tpl or {}).get("comments")
    if c:
        want = f"{c['min']}" if c["min"] == c["max"] else f"{c['min']}~{c['max']}"
        lines.append(f"每篇笔记配 {want} 条评论" + (f", 每条都要提到「{'」「'.join(c['must_mention_any'])}」里的一个"
                                                   if c["must_mention_any"] else ""))
    return lines


# ── 每条规则下面那一行「用没用上」(2026-12-09, owner 批的规则自己看自己改那份计划的第一步; viewpage._use_bits 排版) ─────────
#   · 下一批会不会带上: 照写作台挑规则的同一处算(select_soft_rules, 简报 build_writing_brief 调的就是它; 池子也是同一个
#     store.shared_memories)。硬约束每批都带; 软规则过方向闸(按项目名判, 同 my_rules 的「方向不符」)、每类封顶, 排不进的
#     是「现在挤不进去」; 另一个方向的(简报 P1 末尾那一截, 只管卡上标了那种贴的稿)单独标「只管另一种贴」, 不算没用。
#     按这批写什么还会再筛一道(这批的 tactic 定的方向、按要写的内容挑的相关性), 页面上不算, 页面顶上那句说清;
#   · 近 30 天(北京日)查了几篇、守住几篇: 只有 check_rules 问 Jev 的规则题在 TV 账本里有逐条的答案(store.rule_answers_for_versions
#     上面那段)。只数这个项目的稿子: 先读这个项目的版本(近 30 天的起点再往前 RULE_SWEEP_DAYS 天以来建的), 再按版本读账本
#     (不按题号读: global 规则的题号在 owner 别的项目上也有答案, 那样读的次数和行数跟着别的项目涨)。往前多看 RULE_SWEEP_DAYS
#     天是因为后台补查(_rule_sweep)只查建了不到这么多天的稿子, 写手存档后自己查的是刚存的那几篇: 近 30 天查过的稿子都在里面
#     (写手特意拿更早的稿子来查的那几次不算, 照实记在 docs)。
#     题号是这条规则现在这版原文编出来的(rulecompile.sent_questions, 同 check_rules 的筛法), 改过字的从改完那次算起; 一篇
#     (item)改过几版的按判出了结果的最新一版算(那一次的题一道都没判出来的那一版不算, 同 check_rules 的「没判完」; 那一版判完了、
#     只是这条的题没判出来的算查了, 同 check_rules: 那一篇查完了, 这条不说守住); 守住 = 那一版
#     这条规则的每道题都判成守住(rulecompile.answer_verdict, 同 check_rules 的判法: 拿不准、没判出来都不算守住)。题只是这条的
#     一部分的(另有代码查的、编译时没全装进题、有只问评论的题)数照出, 带一句只算了哪部分(_rule_check_plan 的 partial):
#     check_rules 那边也不说它整条守住了。一道题都不发的写「这条查不到」并说是哪种(_rule_check_plan), 不写 0; 项目没接查稿时
#     编译那一步就不发, 这种项目自己的规则没有编译结果, 一样写「没接查稿」(另有代码那部分照查的, 说代码那部分照查、别的部分
#     没接查稿); 生效时编了题、现在不生效的, 这个月查过的照数, 一篇都没有写「现在不生效」。check_rules 到点没等到回包(或回包
#     丢了)、Jev 后来照样判完落了账本的那一篇, 页面照账本数(判出来了算查了, 全守住算守住): 那一篇确实判完了, 后台补查也当它
#     查过了、不会再查(store.versions_with_answers); check_rules 那一次说「没判完」只是那一次没等到(12-09 自查疑点 2, 定成照账本数);
#   · 一共被记过几次: memories.frequency(同一句话再记一次 +1, db.upsert_memory), 台账里本来就读了;
#   · 读的次数和规则条数、别的项目都无关, 跟着这个项目自己的稿子量走: 池子两路、编译结果、tv_project_map 各一次, 版本翻页,
#     账本按 100 版一块翻页; 版本、账本行数各有上限(过了当没读到, 不拿截了一半的数充数)。这几次读在一个工作线程里跑, 最多等到
#     截止(rules_page_data 开始拼这一页后 RULES_PAGE_USE_BUDGET_SEC 秒; 路由给了整页的截止, 从请求开始算的, 就取早的那个): 到点没读完的那几项写「这次没读到」,
#     页面照出; 线程被放下(不占页面的名额 app._ViewSlot), 手上那一次读回来之后不再发下一次(编译结果、版本、账本那几个读每次
#     请求前问 ``stop``)。读挂了也一样; 页面只读。
RULES_PAGE_USE_DAYS = 30
RULES_PAGE_USE_BUDGET_SEC = 4.0                     # 整页的墙钟上限是 8 秒(app._VIEW_TIMEOUT), 「用没用上」那几次读最多等到这
RULES_PAGE_USE_MAX_ROWS = 20000                     # 账本行数过了这个就当没读到
RULES_PAGE_USE_MAX_VERSIONS = 5000                  # 这个项目那段时间建的版本(见上)过了这个也当没读到


def _rules_page_next(client, project: dict, owner: str, *, viewer_user_id: str | None = None,
                     stop=None) -> dict[str, str]:
    """下一批带不带: ``{memory_id: carried | squeezed | other | other_squeezed | comments}``。池子里没有的(试用、停用着的)不在
    里面, _rules_page_use 另记 off / muted。
    池子和挑法都同简报: store.shared_memories(团队规则 + 当前查看者的个人规则) → select_soft_rules(不带 tactic、不带要写的内容,
    方向按项目名判)。读挂了上抛; ``stop`` 传给池子的每一次翻页(到点了不再发下一页, 抛 TimeoutError)。"""
    if viewer_user_id:
        hard, soft = store.shared_memories(
            client, str(project["id"]), str(viewer_user_id), team_id=str(owner), vectors=False, stop=stop)
    else:
        hard, soft = store.shared_memories(client, str(project["id"]), str(owner), vectors=False, stop=stop)
        hard = [r for r in hard if store.row_layer(r) == "team"]
        soft = [r for r in soft if store.row_layer(r) == "team"]
    soft, apart = set_comment_rules_apart(project, soft)
    picked, other, dropped = select_soft_rules(soft, direction=detect_direction(project.get("name") or ""),
                                               own=_own_id(viewer_user_id, owner))
    out: dict[str, str] = {}
    # 后面的盖前面的: 池子里的软规则先都算挤不进去, 再按挑出来的改。硬约束每批都带(标了另一个方向的也带, 简报 P0 里注明只管
    # 哪种贴的稿, 卡上没标贴型的照常守 —— 所以不标「只管另一种贴」; 只管精品贴的硬约束也带着, 小标签「只管精品向」写明了)
    for rows, code in ((soft, "squeezed"), (dropped, "other_squeezed"), (other, "other"), (picked, "carried"),
                       (hard, "carried"), (apart, "comments")):
        for r in rows:
            out[str(r.get("id"))] = code
    return out


def _rule_active(row: dict) -> bool:
    """这条现在在不在写作台的池子里(同 store.shared_memories: confirmed、没在停着)。试用的、停着的 check_rules 不问。"""
    return (str(row.get("status") or "candidate").lower() == "confirmed"
            and not db.is_memory_muted_now(row.get("muted_until")))


def _rule_check_plan(row: dict, res) -> dict:
    """check_rules 会怎么查这一条(同它那几道筛), 页面能数出什么: ``{"qids": {题号: pass_if}, "partial": None | "code" |
    "unchecked" | "both"}``(有规则题发给 Jev), 或者 ``{"none": 原因}``(一道题都不发, 页面写「这条查不到」)。

    ``partial``: 规则题只是这条的一部分, 守住几篇只算题那部分 —— check_rules 那边题全守住也不说整条守住了(rules.partial),
    页面也不能说。``code``: 另一部分是代码查的(人手设的 check 由 score_drafts 查, 编出来的 code 由 check_rules 跑), 代码查的
    结果不逐条留; ``unchecked``: 另一部分没查(Jev 编译时标了 coverage=partial、有几道只问评论 / 话题的题不发、有几道题形状不对
    或题号重复、编出来的 code 拿掉了话题 / 评论那一处、编出来的 code 只看话题 / 评论整段没跑(check_rules 数进 code_unavailable)、
    编出来的 code 不安全或形状不对没跑(check_rules 数进 code_refused)、写手撤了代码检查、编出来的 code 不跑(check_rules 数进
    rules.partial)); 两样都有是 ``both``。有题的那条现在不生效(停着、退回试用)时多一个 ``"inactive": True``。"""
    usable = rulecompile.usable(res)
    qids = rulecompile.sent_questions(res)
    code, unavailable = rulecompile.code_rules([(row, res)]) if usable else ([], [])
    runnable = [c for c in code if rulecheck.spec_of(c) is not None]      # 同 check_rules: spec_of 不收的不跑
    by_code = rulecompile.hand_set(row) or bool(runnable)
    if qids:
        raw = res.get("questions") if isinstance(res.get("questions"), list) else []
        unseen = rulecompile.unseen_questions(res)
        unchecked = (res.get("coverage") == "partial" or bool(unseen) or len(qids) < len(raw) - len(unseen)
                     or any(c.get("stripped") for c in runnable) or bool(unavailable) or len(runnable) < len(code)
                     or (isinstance(res.get("code"), dict) and rulecompile.withdrawn(row)))
        partial = ("both" if by_code and unchecked else "code" if by_code else "unchecked" if unchecked else None)
        plan = {"qids": qids, "partial": partial}
        if not _rule_active(row):
            # 生效时编的、现在停着 / 退回试用的(12-09 自查疑点 3): check_rules 不问它。这个月生效那几天查过的照数(那是 check_rules
            # 当时数的); 一篇都没有的写「现在不生效」, 不写 0
            plan["inactive"] = True
        return plan
    if not _rule_active(row):
        return {"none": "inactive"}                     # 试用的、停着的: check_rules 不问, 编译也要等它生效
    if by_code:
        return {"none": "code"}                         # 代码查的: 只在 batch_metrics 里留条数, 没有逐条的结果
    if not usable:
        item, _sha = rulecompile.compile_input(row)
        return {"none": "uncompiled" if item is not None else "not_compilable"}
    if res.get("verdict") == "not_checkable":
        return {"none": "not_checkable"}
    if isinstance(res.get("code"), dict) and rulecompile.withdrawn(row):
        return {"none": "withdrawn"}                    # 写手撤了代码检查, 又没有规则题(check_rules: rules.code_withdrawn)
    unseen = rulecompile.unseen_questions(res)
    raw = res.get("questions") if res.get("verdict") == "questions" and isinstance(res.get("questions"), list) else []
    # 标题 / 正文那部分有、只是坏了的不算只看评论(12-09 自查疑点 5): 不是只问评论的题一道都没发(形状不对, check_rules 数进
    # questions_unchecked), 或者 code 不是只看评论、又没跑(spec_of 不收, 数进 code_refused; kind 不认识)
    broken_part = len(raw) > len(unseen) or (isinstance(res.get("code"), dict) and not unavailable)
    if (unavailable or unseen) and not broken_part:
        return {"none": "comments"}                     # 只看评论 / 话题(版本行里没存这两样, 题不发、code 不跑)
    return {"none": "broken"}                           # 编出来的检查跑不了(spec_of 不收、题形状不对)


def _rules_page_checks(client, project: dict, rows: list[dict], *, since: datetime, stop,
                       publish=None) -> dict[str, dict]:
    """近 30 天查了几篇、守住几篇: ``{memory_id: {"checked", "held", "partial"?} | {"none": 原因} | {"unread": True}}``。不抛。

    ``publish``: 读到编译结果、知道哪几条「这条查不到」之后先交一份(新的 dict)出去 —— 后面的读到点没回来时, 页面上这几条照样
    说得出是哪种, 只有要等账本的那几条写「这次没读到」。"""
    ids = [str(r.get("id")) for r in rows if r.get("id")]
    unread = {rid: {"unread": True} for rid in ids}
    shas = {}
    for r in rows:
        item, sha = rulecompile.compile_input(r)
        shas[str(r.get("id"))] = sha if item is not None else None
    if not ids or stop():
        return unread
    pid = str(project["id"])
    try:
        compiled = store.rule_compiles_for(client, [rid for rid, sha in shas.items() if sha], stop=stop)
    except Exception as exc:                            # noqa: BLE001 — 页面照出, 这几项写「这次没读到」
        logger.warning("rules_page_data: 读 rule_compiles 失败(%s, project=%s)", type(exc).__name__, pid[:8])
        return unread
    out: dict[str, dict] = {}
    plans: dict[str, dict] = {}                         # memory_id → 有题发给 Jev 的那几条的 _rule_check_plan
    pending: list[str] = []                             # 还没编出题的(项目没接查稿时编译那一步就不发, 见下面)
    for r in rows:
        rid = str(r.get("id"))
        res = (compiled.get((rid, shas[rid])) or {}).get("result") if shas.get(rid) else None
        if isinstance(res, str):
            try:
                res = json.loads(res)
            except ValueError:
                res = None
        plan = _rule_check_plan(r, res)
        if "qids" in plan:
            plans[rid] = plan
        elif plan["none"] == "uncompiled":
            pending.append(rid)                         # 还没编 / 没接查稿, 下面问过 tv_project_map 才知道是哪种
        else:
            out[rid] = {"none": plan["none"]}
    if not plans and not pending:
        return out
    if publish is not None:
        publish(dict(out))
    # 没接查稿(check_rules 发题之前那一步: 没配判定服务、项目没在 tv_project_map 里对上 TV 代号)的, 规则题一道都不发;
    # compile_rules 也在同一处停下(_judge_project_context), 所以这种项目自己的规则本来就编不出题 —— 写「没接查稿」, 不写「还没编」
    try:
        connected = judge_client.configured()
        if connected:
            store._halt(stop)
            connected = any(m.get("tv_project_id") for m in store.tv_projects_of(client, pid))
    except Exception as exc:                            # noqa: BLE001 — 同上
        logger.warning("rules_page_data: tv_project_map 没读到(%s, project=%s)", type(exc).__name__, pid[:8])
        return {**out, **{rid: {"unread": True} for rid in [*plans, *pending]}}
    if not connected:
        # 规则题一道都不发; 代码那部分照查的(编出来的 code check_rules 不等 Jev 照跑, 人手设的 check 存档时 score_drafts 查)
        # 写「代码查的那部分照查, 别的部分没接查稿」(12-09 自查疑点 4: 不说成整条没查, 也不说成整条代码查的 —— 题那部分
        # 没人查), 现在不生效的同没编过的那条写「现在不生效」
        return {**out, **{rid: {"none": "inactive" if plan.get("inactive") else
                                "code_part" if plan["partial"] in ("code", "both") else "not_connected"}
                          for rid, plan in plans.items()},
                **{rid: {"none": "not_connected"} for rid in pending}}
    out.update({rid: {"none": "uncompiled"} for rid in pending})
    if not plans:
        return out
    if publish is not None:
        publish(dict(out))
    try:
        # 起点都是北京零点换成 UTC(created_at、extracted_at 存的都是 UTC)
        drafts_since = (since - timedelta(days=RULE_SWEEP_DAYS)).astimezone(timezone.utc).isoformat()
        mine = store.project_versions_since(client, pid, drafts_since, max_rows=RULES_PAGE_USE_MAX_VERSIONS, stop=stop)
        if mine is None:
            raise OverflowError(f"more than {RULES_PAGE_USE_MAX_VERSIONS} versions")
        mine = {str(uuid.UUID(v)): meta for v, meta in mine.items() if _is_uuid(v)}
        answers = store.rule_answers_for_versions(
            client, sorted(mine), since.astimezone(timezone.utc).isoformat(), run_tag=judge_client.RULES_RUN_TAG,
            subject_type=judge_client.SUBJECT_TYPE, max_rows=RULES_PAGE_USE_MAX_ROWS, stop=stop) if mine else []
        if answers is None:
            raise OverflowError(f"more than {RULES_PAGE_USE_MAX_ROWS} answer rows")
    except Exception as exc:                            # noqa: BLE001 — 同上
        logger.warning("rules_page_data: 规则题的答案没读到(%s, project=%s)", type(exc).__name__, pid[:8])
        return {**out, **{rid: {"unread": True} for rid in plans}}
    canon = {str(a.get("subject_id")): str(uuid.UUID(str(a.get("subject_id"))))
             for a in answers if _is_uuid(str(a.get("subject_id")))}
    for rid, got in _rules_page_tally(plans, answers, canon, mine).items():
        # 现在不生效、这个月也一篇没查过的: 「这条查不到(现在不生效)」, 不写 0(见 _rule_check_plan 的 inactive)
        out[rid] = {"none": "inactive"} if plans[rid].get("inactive") and not got["checked"] else got
    return out


def _rules_page_tally(plans: dict[str, dict], answers: list[dict], canon: dict[str, str],
                      mine: dict[str, dict]) -> dict[str, dict]:
    """账本里的答案行 → 每条规则查了几篇、守住几篇。``canon``: 账本里的 subject_id → 规范写法的版本 id; ``mine``: 这个项目的
    版本 → {"item_id", "created_at"}(不在里面的是别的项目的稿子, 不数)。

    · 同一版同一题有几行(Jev 换过模型重判、题目升过版本)时取最后判的那一行(按 extracted_at, 同 store._latest_answer;
      不按抽取器的名字排);
    · 一篇(item)改过几版的按判出了结果的最新一版算(版本 created_at 最新的那一版; 落这条答案的那一次发过的题(哪条规则的都算;
      一次落的行 extracted_at 一样, 后来重写的题跟着改成后来那一次的, 所以那一次或更晚判出来的都算)一道都没判出来 ——
      Jev 标了 missing 之类、账本里只有空答案 —— 的那一版不算, 同 check_rules 的「没判完」, 往前找; 同一版更早那几次
      判出来的不算);
      一版都没判出来的那篇不算查过。那一版判完了、只是这条的题没判出来的(线上多是 evidence_not_found)算查了、不算守住:
      check_rules 那一篇也算查完了, 这条记「没判出来」(12-09 自查疑点 1; 原来按这条自己的题判, 整篇跳过, 查了几篇少数);
    · 守住 = 那一版这条规则每道题都判成守住(rulecompile.answer_verdict, 同 check_rules: 拿不准、没判出来都不算守住; 账本里
      缺了哪道题的答案也不算)。
    · check_rules 到点没等到回包(或回包丢了)、Jev 后来照样判完落了账本的那一版, 这里照账本数(判出来了就算查了, 全守住就算
      守住): 那一版确实判完了, 后台补查也当它查过了、不会再查; check_rules 那一次说「没判完」只是那一次没等到(12-09 自查
      疑点 2)。不照账本数的话这一版不算(一篇只有这一版的就哪儿都不算)。反过来 Jev 判完了、账本没写进去的那一版, 页面看不到,
      退回这一篇更早判完了的那一版(没有就不算)。"""
    qid_rule = {qid: rid for rid, plan in plans.items() for qid in plan["qids"]}
    latest: dict[tuple[str, str], tuple] = {}
    last_judged: dict[str, datetime] = {}               # 版本 → 最后一次判出了题的 extracted_at
    for a in answers:
        vid, qid = canon.get(str(a.get("subject_id"))), str(a.get("question_id") or "")
        if vid not in mine:
            continue                                    # 不是这个项目的稿子
        cur = latest.get((vid, qid))
        at = store._ts(a.get("extracted_at")) or datetime.min.replace(tzinfo=timezone.utc)
        if cur is None or at >= cur[0]:
            latest[(vid, qid)] = (at, a)
        # 没判出来跟 pass_if 无关
        if (rulecompile.answer_verdict(a.get("answer"), a.get("prob"), a.get("invalid_reason"), "否") != "unjudged"
                and (vid not in last_judged or at > last_judged[vid])):
            last_judged[vid] = at
    verdicts: dict[str, dict[str, dict[str, str]]] = {}     # memory_id → {版本: {题号: 判法}}
    for (vid, qid), (_at, a) in latest.items():
        rid = qid_rule.get(qid)
        if rid is None:
            continue                                    # 不是这几道题(改字之前的、别的规则的)
        verdicts.setdefault(rid, {}).setdefault(vid, {})[qid] = rulecompile.answer_verdict(
            a.get("answer"), a.get("prob"), a.get("invalid_reason"), plans[rid]["qids"][qid])
    out: dict[str, dict] = {}
    for rid, plan in plans.items():
        last: dict[str, tuple] = {}                     # 一篇(item) → 判出了结果的最新一版 (版本时间, 版本 id)
        for vid, got in verdicts.get(rid, {}).items():
            # check_rules 那一次判完了没有: Jev 一次写账本的行 extracted_at 都一样(Jev 的 postgrest_upsert), 同一题后来再写
            # 一次会把它改成那一次的(upsert 同一主键)。所以落这条答案的那一次或更晚, 这一版有一道题(哪条规则的都算, 页面上
            # 不列的也算)判出来了就算判完了: 更早那几次(改字之前的题)判出来的不算; 更晚的可能是把那一次判出来的题重写了一遍
            # (这条停着时重查过这一版)。反过来那一次全没判出来、后来别的题又判出来了的也算判完了 —— 这条那一版算查了、不算
            # 守住, 只会少说守住, 不会多说
            if vid not in last_judged or last_judged[vid] < min(latest[(vid, qid)][0] for qid in got):
                continue
            key = (store._ts(mine[vid].get("created_at")) or datetime.min.replace(tzinfo=timezone.utc), vid)
            item = mine[vid]["item_id"]
            if item not in last or key > last[item]:
                last[item] = key
        held = sum(1 for _t, vid in last.values()
                   if all(verdicts[rid][vid].get(qid) == "held" for qid in plan["qids"]))
        out[rid] = {"checked": len(last), "held": held}
        if plan["partial"]:
            out[rid]["partial"] = plan["partial"]
    return out


def _rules_page_use_since(now: datetime | None = None) -> datetime:
    """近 RULES_PAGE_USE_DAYS 天(北京日, 含今天)从哪一刻算起: 往前第 29 天的北京零点。"""
    day = (now or _utcnow()).astimezone(_CN_TZ).date() - timedelta(days=RULES_PAGE_USE_DAYS - 1)
    return datetime(day.year, day.month, day.day, tzinfo=_CN_TZ)


def _rules_page_use(client, project: dict, owner: str, rows: list[dict], deadline: float,
                    *, viewer_user_id: str | None = None) -> dict[str, dict]:
    """每条规则的「用没用上」: ``{memory_id: {"next", "check", "times"}}``。不抛, 不等过 ``deadline``(time.monotonic 的时刻):
    读挂了的、到点还没读完的那一项是 unread。

    读在一个工作线程里跑(同 check_rules 等 Jev 的那一处): 一次慢读(视图那个客户端一次请求最多等 6 秒)不会把整页拖过
    8 秒的墙钟、变成「这会儿忙」那一页。到点没回来的放下不等; 它手上那一次读回来之后, store 的读每次发请求前问 ``stop``,
    不会再发下一次。"""
    pid8 = str(project["id"])[:8]

    def stop() -> bool:
        return time.monotonic() >= deadline

    box: dict = {}

    def work() -> None:
        if stop():
            return
        try:
            box["next"] = _rules_page_next(client, project, owner, viewer_user_id=viewer_user_id, stop=stop)
        except Exception as exc:                        # noqa: BLE001 — 页面照出, 这一项写「这次没读到」
            logger.warning("rules_page_data: 读规则池失败(%s, project=%s)", type(exc).__name__, pid8)
        box["checks"] = _rules_page_checks(client, project, rows, since=_rules_page_use_since(), stop=stop,
                                           publish=lambda part: box.update(checks=part))

    if not stop():
        ex = cf.ThreadPoolExecutor(max_workers=1, thread_name_prefix="rules-page-use")
        try:
            fut = ex.submit(contextvars.copy_context().run, work)
            done, _pending = cf.wait([fut], timeout=max(0.0, deadline - time.monotonic()))
            if fut not in done:
                logger.warning("rules_page_data: 「用没用上」到点没读完, 没读完的写「这次没读到」(project=%s)", pid8)
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
    nxt, checks = box.get("next"), box.get("checks") or {}
    out = {}
    for r in rows:
        rid = str(r.get("id"))
        if nxt is None:
            code = "unread"
        elif rid in nxt:
            code = nxt[rid]
        else:                                           # 不在池子里: 试用的(off), 或者停着的(muted, 到期之后的批次照带)
            muted = (str(r.get("status") or "").lower() == "confirmed" and db.is_memory_muted_now(r.get("muted_until")))
            code = "muted" if muted else "off"
        out[rid] = {"next": code, "check": checks.get(rid) or {"unread": True}, "times": int(r.get("frequency") or 1)}
    return out


def _editor_fits(editor, viewer_user_id, owner) -> bool:
    """v4 链接: 现在的钥匙记录(``identity.caller_for_key_fp`` 查到的)还是发链接时那个人、还在这个项目的团队里。"""
    return (editor is not None and bool(editor.user_id)
            and str(editor.user_id) == str(viewer_user_id or "")
            and str(_effective_team(editor.user_id, editor.team_id) or "") == str(owner or ""))


def _page_may_edit(entry: dict, row: dict | None, pid: str, editor) -> bool:
    """现在的钥匙记录在页面上能不能动这条规则(不看状态): 只有本项目的规则, 谁能动见 ``sharing.can_manage``
    (点的时候还会再核一遍); 所有项目通用的一律不能。停用 / 恢复的按钮(``_page_switch``)和「最近改过的」里的撤销按钮都按
    这一处判。"""
    if not isinstance(row, dict) or entry.get("scope") != "project" or str(row.get("project_id") or "") != str(pid):
        return False
    return sharing.can_manage(row, editor.user_id, _effective_team(editor.user_id, editor.team_id), bool(editor.team_rule_admin))


def _page_switch(entry: dict, row: dict | None, pid: str, editor) -> dict | None:
    """这条规则在 v4 页面上给哪个开关, 没有是 None: ``op`` 是点了会怎样。
      · 团队的软规则(别人分享的、原来的团队规则、所有项目通用的): 只对自己关掉 / 恢复(``off_me`` / ``on_me``, §3.69);
        ``all``: 这位写手还能对大家停用它, 那个按钮在点开之后。
      · 自己的规则、管理员眼里的硬约束: ``mute`` / ``unmute``, 停用是对所有用它的人。
    试用的没有(让它生效照旧在对话里)。"""
    if not isinstance(row, dict):
        return None
    state, may = entry.get("state"), _page_may_edit(entry, row, pid, editor)
    live = state in ("生效中", "方向不符", RULE_OFF_FOR_ME)
    if live and _personal_identity(editor.user_id, editor.team_id) and sharing.others_advice(row, editor.user_id):
        return {"op": "on_me" if state == RULE_OFF_FOR_ME else "off_me", "all": may}
    if may and (live or state == "已停用"):
        return {"op": "mute" if live else "unmute"}
    return None


# 「最近改过的」(2026-12-11, docs/deskcore.md §3.51): 读这个项目最近 60 次, 筛出这一页上的规则的, 列最多 20 次
RULES_PAGE_RECENT_READ = store.RULE_EDITS_RECENT_LIMIT
RULES_PAGE_RECENT_SHOWN = 20
RULES_PAGE_RECENT_HEAD = 30                     # 规则开头列几个字(空白并成一个空格之后)
RULES_PAGE_RECENT_BUDGET_SEC = 2.0              # 整页墙钟 8 秒,「用没用上」等到 RULES_PAGE_USE_BUDGET_SEC; 这一读最多占 2 秒, 给它们留时间
# 不是档位改动的那几种(新记、合并 12-11 起由 record_rule 记, §3.53; 以后改字、删除之类也会记进来): action → 代号(viewpage.RECENT_WHAT 的键)
_RECENT_ACTION_CODES = {"create": "create", "merge": "merge", "text": "text", "delete": "delete", "restore": "restore"}


def _muted_at(muted_until, at: datetime) -> bool:
    """``muted_until`` 在 ``at`` 那一刻是不是还停着。没有、解析不了算没停(同 db.is_memory_muted_now)。"""
    mu = db.parse_ts(muted_until)
    return mu is not None and mu > at


def _recent_what(r: dict) -> list[str]:
    """一次改动改了什么 → 代号(viewpage 照代号出字)。档位改动按 before / after 比; 停没停着按这一次自己的 ``created_at``
    那一刻算(不按现在: 一年前停到上个月的, 那一次照样是「停用」)。"""
    action = r.get("action")
    if action == "text" and (r.get("b_layer") or "team") != (r.get("a_layer") or "team"):
        return ["share" if r.get("a_layer") == "team" else "unshare"]
    if action != "state":
        return [_RECENT_ACTION_CODES.get(str(action or ""), "other")]
    at = db.parse_ts(r.get("created_at")) or datetime.now(timezone.utc)
    b_on, a_on = _muted_at(r.get("b_muted"), at), _muted_at(r.get("a_muted"), at)
    codes = []
    if a_on and not b_on:
        codes.append("mute")
    elif b_on and not a_on:
        codes.append("unmute")
    elif b_on and a_on and db.parse_ts(r.get("b_muted")) != db.parse_ts(r.get("a_muted")):
        codes.append("remute")
    b_status, a_status = str(r.get("b_status") or "").lower(), str(r.get("a_status") or "").lower()
    if (b_status, a_status) == ("candidate", "confirmed"):
        codes.append("promote")
    elif (b_status, a_status) == ("confirmed", "candidate"):
        codes.append("demote")
    if r.get("b_sev") != r.get("a_sev"):
        codes.append("severity")
    if r.get("b_app") != r.get("a_app"):
        codes.append("direction")
    return codes or ["other"]


def _rules_page_recent(client, pid: str, rows: list[dict], entries: list[dict], editor, *, deadline: float) -> dict:
    """「最近改过的」那一块的数据: ``{"unread": bool, "rows": [...]}``。只在 v4、改规则的开关开着时调。不抛: 读挂了
    (表不在、超时、别的)是 unread, 日志一行(错误类型和码, 没有报错原文)。

    不等过 ``deadline``(time.monotonic 的时刻; rules_page_data 给的是最多 RULES_PAGE_RECENT_BUDGET_SEC 秒、不过页面
    「用没用上」那个截止): 那一次读在一个工作线程里跑(同 _rules_page_use), 到点没回来的放下不等, 这一块写「这次没读到」;
    截止已经过了就不发。不然视图那个客户端一次请求最多等 6 秒, 前面读项目、台账已经花了几秒时, 这一读慢了会把整页拖过
    8 秒的墙钟、变成「这会儿忙」那一页(Codex 在 autowriter#207 上指出的)。

    只列这一页上的规则(``rows``: 团队规则 + 这个人自己的个人规则)的改动: 别的写手的个人规则的改动一条不给看(D-208)。
    撤销按钮(``can_undo``)只是省得点了被拒, 库里每次还会再核: 档位改动、不是撤销那一行、窗口里没有撤销它的、是这条规则
    在窗口里最新的一次、只改了 status / muted_until(027 不许页面撤别的)、现在的钥匙能动这条(``_page_may_edit``, 不看状态)。"""
    fut = None
    if time.monotonic() < deadline:
        ex = cf.ThreadPoolExecutor(max_workers=1, thread_name_prefix="rules-page-recent")
        try:
            fut = ex.submit(contextvars.copy_context().run, store.rule_edits_recent, client, pid, RULES_PAGE_RECENT_READ)
            cf.wait([fut], timeout=max(0.0, deadline - time.monotonic()))
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
    if fut is None or not fut.done() or fut.cancelled():   # 没发、没回来、还在排队就被放下了
        logger.warning("rules_page_data: 最近改过的到点没读完, 这一块写「这次没读到」(project=%s)", pid[:8])
        return {"unread": True, "rows": []}
    try:
        window = fut.result()
    except Exception as exc:  # noqa: BLE001 — 页面照出, 这一块写「这次没读到」
        logger.warning("rules_page_data: 读最近改过的失败(%s, project=%s)", _edit_exc_label(exc), pid[:8])
        return {"unread": True, "rows": []}
    raw = {str(r.get("id")): r for r in rows}
    shown = {str(e["memory_id"]): e for e in entries}
    undone = {r["undoes"] for r in window if r.get("undoes") is not None}
    newest: dict[str, int] = {}
    for r in window:
        mid = str(r.get("memory_id"))
        newest[mid] = max(newest.get(mid, r["id"]), r["id"])
    def private(r: dict) -> bool:                       # 同事分享之前自己改的那几次不给看
        return (str(raw[str(r["memory_id"])].get("user_id") or "") != str(editor.user_id)
                and "personal" in (r.get("a_layer"), r.get("b_layer")) and "team" not in (r.get("a_layer"), r.get("b_layer")))
    mine = sorted((r for r in window if str(r.get("memory_id")) in raw and str(r.get("memory_id")) in shown and not private(r)),
                  key=lambda r: r["id"], reverse=True)[:RULES_PAGE_RECENT_SHOWN]
    out = []
    for r in mine:
        mid = str(r["memory_id"])
        text = " ".join(str(shown[mid].get("content") or "").split())
        what = _recent_what(r)
        can_undo = (r.get("target") == "rule" and r.get("action") == "state" and r.get("undoes") is None
                    and r["id"] not in undone and newest.get(mid) == r["id"]
                    and r.get("b_sev") == r.get("a_sev") and r.get("b_app") == r.get("a_app")
                    and _page_may_edit(shown[mid], raw[mid], pid, editor))
        out.append({
            "edit_id": r["id"], "when": r.get("created_at"), "by": r.get("by_name"), "via": r.get("via"),
            "head": text[:RULES_PAGE_RECENT_HEAD], "more": len(text) > RULES_PAGE_RECENT_HEAD, "mid8": mid[:8],
            "undo_row": r.get("undoes") is not None, "what": what,
            "mute_to": r.get("a_muted") if {"mute", "remute"} & set(what) else None,
            "can_undo": bool(can_undo),
        })
    return {"unread": False, "rows": out}


# 「多久没更新」(2026-12-11; docs/deskcore.md §3.54): 规定页顶上一行, 让写手一眼看到这个项目的知识最后一次更新大约是哪天。
# 整页多一项 ``freshness``, v2 / v3 / v4 都有。**只读**: 只有 select, 不写库; 日志只有错误类型和码、项目 id 前 8 位。
#   · ``team_rule_last_added``: 本项目的团队规则里现在在用的(生效中 / 方向不符; 试用的、停着的、个人规则、所有项目通用的
#     不算)最晚的 created_at, 按北京日期(YYYY-MM-DD); 一条都没有是 None。同一句再记一次是合并, 不改 created_at, 所以页面
#     写「约」。用的是页面本来就读到的那份台账, 不另读。``days_since``: 那天到今天(北京日)隔几天。
#   · ``has_shared_baseline``: 项目行上的 calibration_notes(简报里的「项目共享基线」)有没有字。项目行本来就读了, 不另读;
#     项目行上没有这一列就不给这一项(页面也不写)。
#   · ``has_background_card``: project_context 里有没有一版整理好的卡(ready, 退掉的不算)。另读一次, 只取 id、最多一行, 在
#     工作线程里跑、最多等 RULES_PAGE_FRESH_BUDGET_SEC 秒、不过「用没用上」那个截止(同 _rules_page_recent)。读挂了、表没建、
#     到点没回来都是 None, 页面写「这次没读到」。
#   · ``card_in_brief``(2026-12-13, WD-4): 背景卡进不进简报的开关(context_card_on())。关着时写手写稿时看不到卡, 页面
#     那一段写「还没给写手打开」, 不写「有」; 卡照样读(上面那一项不变)。
#   · ``weekly_direction``: 本周方向还没接进写作台。原来写死「还没接上」, 写手看了以为坏了(2026-12-13, WD-4): 现在只在
#     这一页的团队规则里有一条现在在用的(生效中 / 方向不符)、以「评论区：本周方向」开头的规则时给 RULES_PAGE_WEEKLY_DIRECTION
#     (「见团队规则」), 没有就不给这一项(页面不出这一段)。用的是页面本来就读到的那份台账, 不另读。
#   · 别的出错(本不该有): 整项是 ``{"error": True}``, 页面那一行写「这次没读到」, 别的照出。
RULES_PAGE_FRESH_BUDGET_SEC = 1.0
RULES_PAGE_WEEKLY_DIRECTION = "见团队规则里「评论区：本周方向」那条"
RULES_PAGE_WEEKLY_CARD_DIRECTION = "已随项目背景卡同步（见本页「我的背景卡」）"
RULES_PAGE_WEEKLY_RULE_HEADS = ("评论区：本周方向", "评论区:本周方向")
_RULES_PAGE_FRESH_STATES = ("生效中", "方向不符")


def _rules_page_weekly_rule(entries: list[dict]) -> bool:
    """这一页的团队规则里有没有一条现在在用的、以「评论区：本周方向」开头的(开头的空白不算; 个人规则、试用的、停着的不算)。"""
    return any((e.get("layer") or "team") == "team" and e.get("state") in _RULES_PAGE_FRESH_STATES
               and str(e.get("content") or "").lstrip().startswith(RULES_PAGE_WEEKLY_RULE_HEADS)
               for e in entries)


def _rules_page_last_added(entries: list[dict]):
    """本项目的团队规则里现在在用的那几条, 最晚的录入日(北京日, ``date``); 没有是 None。created_at 解析不了的那条不算。"""
    days = []
    for e in entries:
        if (e.get("layer") or "team") != "team" or e.get("scope") != "project" \
                or e.get("state") not in (*_RULES_PAGE_FRESH_STATES, RULE_OFF_FOR_ME):
            continue
        at = db.parse_ts(e.get("created_at"))
        if at is not None:
            days.append(at.astimezone(_CN_TZ).date())
    return max(days) if days else None


def _rules_page_card(client, pid: str, *, deadline: float) -> dict | None:
    """这个项目有没有一版整理好的背景卡、卡内 direction 是否非空（``{"ready": bool, "direction": bool}``）。
    一次只读取最新 ready 行（``store.context_row``：含 card / direction，不碰材料原文），不抛、不等过
    ``deadline``（time.monotonic 的时刻）：读在一个工作线程里跑（同 _rules_page_recent），到点没回来的放下不等；
    截止已经过了就不发。读挂了、表没建、没回来都是 None。"""
    fut = None
    if time.monotonic() < deadline:
        ex = cf.ThreadPoolExecutor(max_workers=1, thread_name_prefix="rules-page-card")
        try:
            fut = ex.submit(contextvars.copy_context().run, store.context_row, client, pid)
            cf.wait([fut], timeout=max(0.0, deadline - time.monotonic()))
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
    if fut is None or not fut.done() or fut.cancelled():
        logger.warning("rules_page_data: 背景卡那一读到点没读完, 写「这次没读到」(project=%s)", pid[:8])
        return None
    try:
        row = fut.result()
    except Exception as exc:  # noqa: BLE001 — 页面照出, 这一样写「这次没读到」
        why = "表还没建" if store.context_table_missing(exc) else "读失败"
        logger.warning("rules_page_data: 背景卡%s(%s, project=%s)", why, _edit_exc_label(exc), pid[:8])
        return None
    if not isinstance(row, dict):
        return {"ready": False, "direction": False}
    card = row.get("card")
    if isinstance(card, str):
        try:
            card = json.loads(card)
        except (TypeError, ValueError):
            card = None
    direction = str(card.get("direction") or "").strip() if isinstance(card, dict) else ""
    if not direction:
        direction = str(row.get("direction") or "").strip()
    return {"ready": True, "direction": bool(direction)}


def _rules_page_freshness(client, project: dict, entries: list[dict], *, deadline: float) -> dict:
    """规定页顶上「多久没更新」那一行的数据(见上面那段)。不抛: 出错是 ``{"error": True}``。"""
    pid = str(project.get("id") or "")
    try:
        last = _rules_page_last_added(entries)
        today = _utcnow().astimezone(_CN_TZ).date()
        out = {"team_rule_last_added": last.isoformat() if last else None,
               "days_since": max(0, (today - last).days) if last else None}
        if "calibration_notes" in project:
            out["has_shared_baseline"] = bool(str(project.get("calibration_notes") or "").strip())
        card = _rules_page_card(client, pid, deadline=deadline)
        out["has_background_card"] = card["ready"] if card is not None else None
        out["card_in_brief"] = context_card_on()
        if _rules_page_weekly_rule(entries):
            out["weekly_direction"] = RULES_PAGE_WEEKLY_DIRECTION
        elif context_card_on() and card is not None and card.get("ready") and card.get("direction"):
            out["weekly_direction"] = RULES_PAGE_WEEKLY_CARD_DIRECTION
        return out
    except Exception as exc:  # noqa: BLE001 — 页面照出, 那一行写「这次没读到」
        logger.warning("rules_page_data: 「多久没更新」那一行没读到(%s, project=%s)", _edit_exc_label(exc), pid[:8])
        return {"error": True}


def _rules_page_writer_card(client, pid: str, uid: str, *, deadline: float) -> dict | None:
    """运营卡与个人改动共用规定页的剩余时间。没读完也照常显示规则。"""
    unavailable = {"unavailable": True}

    def read():
        if time.monotonic() >= deadline:
            return unavailable
        state = _ctx_read(client, pid)
        if time.monotonic() >= deadline or (state and state.get("status") == "unavailable"):
            return unavailable
        if state and state.get("status") == "ready":
            return cardprefs.page(client, pid, uid, state)
        return None

    if time.monotonic() >= deadline:
        return unavailable
    ex = cf.ThreadPoolExecutor(max_workers=1, thread_name_prefix="rules-writer-card")
    try:
        fut = ex.submit(contextvars.copy_context().run, read)
        return fut.result(timeout=max(0.0, deadline - time.monotonic()))
    except Exception as exc:
        logger.warning("writer card unavailable (%s)", type(exc).__name__)
        return unavailable
    finally:
        ex.shutdown(wait=False, cancel_futures=True)


def _my_writing_start(client, project: dict, editor, *, deadline: float):
    """「我的写法」(§3.68)的几次读, 各在自己的线程里, 和页面别的几次读同时走: (那一块的数据, 「最近改过的」里自己的那几次,
    只对自己关掉的那几条的编号)。全队共用一个身份的回 None: 那里没有「我的」。截止已经过了的不发, 都当没读到。"""
    uid, pid = str(editor.user_id), str(project["id"])
    if not _personal_identity(uid, editor.team_id):
        return None
    if time.monotonic() >= deadline:
        late = cf.Future()
        late.set_exception(TimeoutError())
        return late, late, late

    def red_lines() -> list[str]:
        state = _ctx_state(client, pid) if context_card_on() else None
        card = (state or {}).get("card") if (state or {}).get("status") == "ready" else None
        return [str(r.get("rule") or "") for r in (card or {}).get("red_lines") or [] if isinstance(r, dict)]
    ex = cf.ThreadPoolExecutor(max_workers=3, thread_name_prefix="rules-page-mine")
    try:
        return (ex.submit(contextvars.copy_context().run, lambda: mywriting.load(
                    client, pid, uid, str(_effective_team(uid, editor.team_id)), now=_utcnow(), archived=project_archived,
                    red_lines=red_lines, waiting=lambda: _style_waiting(client, pid, uid))),
                ex.submit(contextvars.copy_context().run, mywriting.recent, client, str(editor.key_fp or ""), pid),
                ex.submit(contextvars.copy_context().run, lambda: set(styleprefs.load(client, pid, uid)[0]["off"])))
    finally:
        ex.shutdown(wait=False)


def _turned_off_start(client, pid: str, uid: str, *, deadline: float):
    """只读的页面(v3, 或者改规则的开关关着)只读这一样: 写手只对自己关掉的那几条的编号。开关还是照样管着他的简报, 页面不能说成生效中。"""
    if time.monotonic() >= deadline:
        late = cf.Future()
        late.set_exception(TimeoutError())
        return late
    ex = cf.ThreadPoolExecutor(max_workers=1, thread_name_prefix="rules-page-off")
    try:
        return ex.submit(contextvars.copy_context().run, lambda: set(styleprefs.load(client, pid, uid)[0]["off"]))
    finally:
        ex.shutdown(wait=False)


def _my_writing_done(fut, *, deadline: float, pid: str, what: str):
    """等一次读完; 到点没回来、读挂了回 None: 页面照旧样子出, 那一块写「这次没读到」。"""
    try:
        return fut.result(timeout=max(0.0, deadline - time.monotonic()))
    except Exception as exc:                            # noqa: BLE001 — 报错原文不进日志
        fut.cancel()
        logger.warning("rules_page_data: %s没读到(%s, project=%s)", what, _edit_exc_label(exc), pid[:8])
        return None


def rules_page_data(client, project_id: str, expires_at: int, *, deadline: float | None = None,
                    viewer_user_id: str | None = None, team_rule_admin: bool | None = None,
                    editor: "identity.Caller | None" = None, result: str | None = None) -> dict:
    """``GET /v/{令牌}`` 读库的那一步(项目级的令牌): 这个项目 → ``viewpage.render_rules`` 吃的那份数据。调用方已经验过令牌。

    项目不在了(或者没有 owner: 那样的项目哪个工具也打不开, 发不出过链接)抛 ``ViewNotFound``; 查库出错原样上抛(页面回 503)。
    规则那一块和 my_rules 是同一份台账(``_ledger_entries``): 团队共享规则 + 当前查看者的个人规则(v2 旧令牌无查看者,
    只显示团队规则, 绝不泄露任何写手或项目 owner 的个人规则)。交付模板
    或 default_params 坏了页面照样出, 话题那一块照实说读不出来。项目总要求(``system_prompt``)先打码再截(同别处: 反过来的话
    跨在截断点上的钥匙只剩半截, 认不出来)。

    2026-12-09 每条规则多一项 ``use``(「用没用上」, 见 _rules_page_use 上面那段): 那几次读挂了不上抛, 只有受影响的那几项
    写「这次没读到」; 最多等到这一步开始后 RULES_PAGE_USE_BUDGET_SEC 秒, 路由给了 ``deadline``(time.monotonic 的时刻, 从请求
    开始算, 等线程额度的时间也在里面)时取早的那个。团队 global 规则和无管理权限的团队项目规则不带复制回对话的那一句(``copy`` 空着)。

    2026-12-10 v4 链接(docs/deskcore.md §3.50): 路由按令牌里的钥匙指纹查到**现在的**钥匙记录, 作 ``editor`` 传进来。它得还是
    令牌里那个人、还在这个项目的团队里(读完项目行就核, 不对就 ``ViewNotFound``, 规则一条不读); 是不是团队规则管理员看它,
    不看令牌。改规则的开关开着时(``rules_page_edit_live``), 能改的那几条多一项 ``edit``(按钮要的 memory_id、op, 和页面上
    看到的库里原样的 status / muted_until, 点的时候拿去比对), 整页多一项 ``edit``(``result`` 是认识的结果代号才留, 停用
    到哪天)。

    2026-12-11 同样只在改规则的开关开着的 v4 页面(docs/deskcore.md §3.51): 读完规则之后读一次 rule_edits(同一个 client,
    只取 JSON 路径上的几个状态字段, 不取 before / after 整列), 整页多一项 ``recent``(「最近改过的」, 见 _rules_page_recent;
    读挂了是 unread, 页面照出)。v2 / v3 和开关关着的 v4 一次都不读 rule_edits。**还是只读**: 只有 select, 不写库。"""
    use_deadline = time.monotonic() + RULES_PAGE_USE_BUDGET_SEC
    if deadline is not None:
        use_deadline = min(use_deadline, deadline)
    project = store.project_row(client, str(project_id))
    owner = (project or {}).get("owner_id")
    if project is None or not owner:
        raise ViewNotFound("project missing")
    if editor is not None and not _editor_fits(editor, viewer_user_id, owner):
        raise ViewNotFound("editor no longer fits")
    editing = editor is not None and rules_page_edit_live()
    mine_read = _my_writing_start(client, project, editor, deadline=use_deadline) if editing else None
    viewer = str(editor.user_id) if editor is not None else str(viewer_user_id) if viewer_user_id else None
    off_read = (mine_read[2] if mine_read is not None else
                _turned_off_start(client, str(project["id"]), viewer, deadline=use_deadline)
                if sharing.multi_writer(viewer, owner) else None)
    if editor is not None:
        rows = store.rules_ledger(client, user_id=str(editor.user_id), project_id=str(project["id"]), team_id=str(owner))
        can_edit_team = bool(editor.team_rule_admin)
    elif viewer_user_id:
        rows = store.rules_ledger(client, user_id=str(viewer_user_id), project_id=str(project["id"]), team_id=str(owner))
        can_edit_team = _is_team_rule_admin(viewer_user_id, str(owner), team_rule_admin)
    else:
        raw_rows = store.rules_ledger(client, user_id=str(owner), project_id=str(project["id"]))
        rows = [r for r in raw_rows if store.row_layer(r) == "team"]
        can_edit_team = True if team_rule_admin is None else bool(team_rule_admin)
    off = (_my_writing_done(off_read, deadline=min(use_deadline, time.monotonic() + RULES_PAGE_FRESH_BUDGET_SEC),
                            pid=str(project["id"]), what="只对自己关掉的规则") if off_read is not None else None) or set()
    entries = _ledger_entries(project, rows, uid=viewer, team=str(owner), off=off)
    # 「最近改过的」在「用没用上」之前读, 这一读也掐着钟: 在工作线程里跑, 最多等 RULES_PAGE_RECENT_BUDGET_SEC 秒、不过
    # use_deadline, 到点没回来这一块写「这次没读到」(Codex 在 autowriter#207 上指出: 前面读项目、台账已经花了几秒时, 不掐
    # 的话这一读慢了会把整页拖过 8 秒的墙钟、变成「这会儿忙」); 「用没用上」那几次读自己掐着 use_deadline, 留给它们的时间还在
    recent_deadline = min(use_deadline, time.monotonic() + RULES_PAGE_RECENT_BUDGET_SEC)
    recent = (_rules_page_recent(client, str(project["id"]), rows, entries, editor, deadline=recent_deadline)
              if editing else None)
    if mine_read is not None and not recent["unread"]:
        # 自己在「我的写法」里改的几次(一组几行算一次, 删掉的规则也在里面)并进来, 那几行原来的样子不再各列一遍; 没读到就整块
        # 写「这次没读到」: 少了几次的一份, 会被当成没改成
        own = _my_writing_done(mine_read[1], deadline=recent_deadline, pid=str(project["id"]), what="自己改过的几次")
        if own is None:
            recent = {"unread": True, "rows": []}
        else:
            listed = {i for g in own for i in g["ids"]}
            recent["rows"] = sorted([r for r in recent["rows"] if r["edit_id"] not in listed] + own,
                                    key=lambda r: r["edit_id"], reverse=True)[:RULES_PAGE_RECENT_SHOWN]
    # 「多久没更新」那一行(§3.54): 只多读一次背景卡, 同样掐着钟(最多 RULES_PAGE_FRESH_BUDGET_SEC 秒、不过 use_deadline)
    freshness = _rules_page_freshness(client, project, entries,
                                      deadline=min(use_deadline, time.monotonic() + RULES_PAGE_FRESH_BUDGET_SEC))
    use = _rules_page_use(client, project, str(owner), rows, use_deadline, viewer_user_id=viewer_user_id)
    raw_rows = {str(r.get("id")): r for r in rows}
    rules = []
    for e in entries:
        layer = e.get("layer") or "team"
        team_global = (e["scope"] == "global" and layer == "team")
        raw = raw_rows.get(str(e["memory_id"]))
        readonly = (layer == "team" and e["scope"] != "global" and not can_edit_team
                    and not sharing.can_manage(raw, viewer, str(owner), False))
        item = {
            "content": e["content"], "state": e["state"], "severity": e["severity"], "scope": e["scope"],
            "layer": layer,
            "direction": e["direction"], "created_at": e["created_at"], "muted_until": e["muted_until"],
            "said": e.get("user_said"), "said_private": bool(e.get("user_said_private")),
            "copy": "" if (team_global or readonly) else _rule_copy_line(e),
            "use": use.get(str(e["memory_id"])), "shared_by": e.get("shared_by"), "used_for": e.get("used_for"),
        }
        if readonly:
            item["readonly"] = True
        if editing:
            switch = _page_switch(e, raw, str(project["id"]), editor)
            if switch:
                # 库里原样的两个状态字段(点的时候原样交回来, deskcore_rule_set_state 拿它比对「我看到的是这样」)
                item["edit"] = {**switch, "memory_id": str(e["memory_id"]),
                                "status": raw.get("status") or "", "muted_until": raw.get("muted_until") or ""}
        rules.append(item)
    try:
        params = delivery.parse_params(project.get("default_params"))
        tpl = delivery.template_of({"default_params": params})
        tags = _rules_page_tags(params, tpl)
    except delivery.TemplateError:
        logger.warning("rules_page_data: 项目 %s 的交付模板用不了, 页面上话题那一块照实说读不出来", str(project.get("id"))[:8])
        tpl, tags = None, {"broken": True}
    text = str(project.get("system_prompt") or "").strip()
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    head = str(mask_secrets(first))[:RULES_PAGE_BASELINE_CHARS]
    page = {"project": project.get("name") or "", "expires_at": int(expires_at), "rules": rules, "tags": tags,
            "comments": _rules_page_comments(project, tpl),
            "baseline": {"chars": len("".join(text.split())), "head": head, "more": bool(text) and head != text},
            "use": {"cap": soft_rule_cap(), "days": RULES_PAGE_USE_DAYS}, "freshness": freshness}
    # D-232 W2: 规则池 >= 30 条时, 规定页顶部多一块折叠式治理建议(只读, 纯结构化分析, 0 模型费用; 没到阈值不带这个键,
    # 页面与之前一字不差)。行里没有 embedding, 相似度自动退回字符 3-gram Jaccard; 编译题冲突留到 CLI rule-audit 里做。
    active_rows = [raw for raw in rows if ruleaudit.is_active_rule(raw)]
    if len(active_rows) >= ruleaudit.SLIM_THRESHOLD:
        try:
            page["governance"] = ruleaudit.audit_rules(active_rows)
        except Exception:                               # noqa: BLE001 — 治理建议只是附加, 绝不碰规定页
            logger.warning("rules_page_data: 规则池治理建议算不出来(project=%s)", str(project.get("id"))[:8], exc_info=True)
            # 已达门槛却没核验成: 带一个核验失败的形状, 页面写「暂无法核验」(viewpage._gov_verified 判它不成立),
            # 不能一个字不出 —— 那和「规则池健康、不用治理」看起来一样
            page["governance"] = {"status": "unavailable"}
    if editing:
        page["edit"] = {"result": result if result in viewpage.EDIT_RESULTS else None,
                        "mute_until": (datetime.now(timezone.utc)
                                       + timedelta(days=RULE_MUTE_DEFAULT_DAYS)).isoformat(timespec="seconds")}
        page["recent"] = recent
        if mine_read is not None:
            page["mine"] = mine = _my_writing_done(mine_read[0], deadline=use_deadline, pid=str(project["id"]),
                                                   what="「我的写法」") or {"unread": True}
            for item, e in zip(rules, entries):
                if (mine.get("rules") or {}).get(str(e["memory_id"])):
                    item["own"] = mine["rules"][str(e["memory_id"])]
        if context_card_on():
            card = _rules_page_writer_card(client, str(project["id"]), editor.user_id, deadline=use_deadline)
            if card is not None:
                page["card"] = card
    return page


# ══════════════════════════════════════════════════════════════════════
# 规定页上停用 / 恢复(2026-12-10, W-73 / W-76 PR 2 第一步; docs/deskcore.md §3.50)
# 和「最近改过的」里的撤销(2026-12-11, PR 2 第二步; §3.51)
# ══════════════════════════════════════════════════════════════════════
# D-205 #2: 写手自己停用 / 恢复规则, 对话和规定页同一口径。谁能动哪一条见 sharing.can_manage(D-208 #2 原来是团队层只有团队规则
# 管理员能改, 12-28 D-299 改了: 分享的由分享的人改, 原来那些软的谁写谁能改, 硬约束和通用的还是管理员); 库里的函数只认
# 「是不是管理员」, 所以这里先核、核过了替他带上那一位。
# 025 的文件头定了页面只改 status / muted_until(负责人批的是停用、恢复), 每次改动都留痕。
#   · 只走 027 的 deskcore_rule_set_state(store.rule_set_state): 锁行、核归属和分层权限、比对页面上看到的、改、记一行
#     rule_edits, 都在库里一个事务里。这里不 UPDATE memories、不往 rule_edits 插行。对话里的 set_rule_state 12-11 起也走这个
#     函数(via='chat', 见 set_rule_state 和 §3.52), 只有它在函数不在时退回不留痕的直写; 页面这一路没有退路。
#   · via 写死 'page'; 名字、by_key、user、团队、是不是管理员都从**现在的**钥匙记录(identity.caller_for_key_fp)拿, 不从请求、
#     也不从令牌拿。by_key 是 identity.key_fingerprint(带服务端秘密的 HMAC, 16 位十六进制), 同 _caller_key_fp。
#   · 每把钥匙每小时最多 RULES_PAGE_EDIT_RATE 次: 改之前数 rule_edits 里这把钥匙近一小时在页面上(via='page')记了几行(先数后
#     改, 几个人同时点会多出去几次, 最多是页面的线程额度那么多)。没改成的(本来就是这样、被拒了)不记行, 不算数; 对话里改的
#     (via='chat', 12-11 起也带 by_key)不算进页面的限额。
#   · 结果是一个代号(viewpage.EDIT_RESULTS 的键): 按错误码和 HINT 分, 从不看库里的报错原文; 页面和日志都不带报错原文。
#   · 恢复之后这条是生效的: 同对话里 set_rule_state 恢复之后那样, 在后台补编这个项目的规则(_kick_rule_compile, 用 sb(),
#     不用页面那个带超时的 client; 不等它, 出错也不影响结果)。
#   · 撤销(op=undo)只走 027 的 deskcore_rule_undo(store.rule_undo), 按编号撤一次档位改动; 闸、名字、限额同上(撤销也记一行,
#     也算进那 30 次)。撤完这条变成生效的(之前不是)才补编, 同恢复。
RULES_PAGE_EDIT_ENV = viewpage.EDIT_SWITCH_ENV
RULE_MUTE_DEFAULT_DAYS = 90                         # 同对话里 set_rule_state 的默认天数
RULES_PAGE_EDIT_RATE = 30                           # 每把钥匙每小时最多改几次(025 文件头)
RULES_PAGE_EDIT_WINDOW_SEC = 3600
RULES_PAGE_MY_OPS = ("off_me", "on_me")             # 团队的软规则只对自己关掉 / 恢复(§3.69)
RULES_PAGE_EDIT_OPS = ("mute", "unmute", "undo", *RULES_PAGE_MY_OPS, *cardprefs.OPS, *mywriting.OPS)
_EDIT_ID_MAX = 9223372036854775807                  # rule_edits.id 是 BIGINT
# 撤销被拒(PT409)时 HINT 是一个固定的词(025 文件头), 照它挑给写手的话; 别的 HINT 当没确认(busy)
_RULE_EDIT_409_HINTS = frozenset({"stale_read", "changed_again", "outside_log", "already_undone", "moved"})
# 函数 / 表不在(没跑 025 / 027): PostgREST 找不到函数、PG 说函数或表不存在 → 页面上说这个链接现在不能改
_RULE_EDIT_MISSING_CODES = frozenset({"PGRST202", "PGRST205", "42883", "42P01"})
_RULE_EDIT_BUSY_CODES = frozenset({"55P03", "57014", "40P01"})


def rules_page_edit_enabled() -> bool:
    """规定页上改规则的开关(``DESKCORE_RULES_PAGE_EDIT``, 可选, 默认开; 0 / false / no / off 关)。"""
    return not viewpage.edit_switched_off()


def rules_page_edit_live() -> bool:
    """规定页上现在能不能改规则: 开关开着, 而且钥匙指纹有服务端秘密(identity.key_fp_keyed; 没有时指纹谁都算得出来)。"""
    return rules_page_edit_enabled() and identity.key_fp_keyed()


def _edit_exc_code(exc: BaseException) -> str:
    """库里的报错的错误码(postgrest 的 APIError 带 ``code``), 去空白、大写; 没有是空串。不看报错原文。
    规定页(_rule_edit_result)和对话里的 set_rule_state 共用这一处。"""
    return str(getattr(exc, "code", "") or "").strip().upper()


def _rule_edit_result(exc: BaseException, op: str = "mute") -> str:
    """deskcore_rule_set_state / deskcore_rule_undo(连同改之前数次数那一读)抛的错 → 结果代号。只看错误码和 HINT,
    不看报错原文。PT409 按 HINT 分(不认识的 HINT 是 busy); 0A000(这种改动还不支持撤销)只有撤销时是 unsupported。"""
    code = _edit_exc_code(exc)
    hint = getattr(exc, "hint", None)
    if code in _RULE_EDIT_MISSING_CODES:
        return "off"
    if code == "PT404":
        return "not_found"
    if code == "PT409":
        return hint if isinstance(hint, str) and hint in _RULE_EDIT_409_HINTS else "busy"
    if code == "42501":
        return "forbidden"
    if code == "0A000":
        return "unsupported" if op == "undo" else "bad"
    if code == "22023":
        return "bad"
    if code in _RULE_EDIT_BUSY_CODES:
        return "busy"
    # 没带码的(驱动层的报错文本里才有 PGRST202 / does not exist): 同 doctor 判「对象在不在」那一个判据。这里不是悄悄降级 ——
    # 页面照实说改不了, 日志记下错误类型和码
    if store.schema_object_missing(exc):
        return "off"
    return "busy"


def _edit_exc_label(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    code = str(code)[:16] if isinstance(code, (str, int)) and not isinstance(code, bool) and str(code).strip() else ""
    return type(exc).__name__ + (f" code={code}" if code else "")


def rules_page_edit(client, project_id: str, *, viewer_user_id: str, editor, op: str,
                    memory_id: str | None = None, seen: dict | None = None, edit_id: int | None = None) -> str:
    """规定页上点了「停用 90 天」/「恢复」/「最近改过的」里的「撤销」: 改一条规则, 回一个结果代号(``viewpage.EDIT_RESULTS``
    的键)。

    ``client`` 是页面那个带超时的 client(读项目行、数次数、调函数都用它); ``editor`` 是路由按令牌里的指纹查到的**现在的**钥匙
    记录; ``seen`` 是页面上看到的库里原样的 ``status`` / ``muted_until``(表单原样交回来, 空串当 NULL)。撤销(``op="undo"``)
    只看 ``edit_id``(要撤的那一次的编号), ``memory_id`` / ``seen`` 不看。
    顺序: 开关关着 / 指纹没有服务端秘密 → off(库不碰); 钥匙记录已经不是令牌里那个人 → ``ViewNotFound``(库不碰); 过归属闸
    (``assert_project_access``, 按现在的钥匙记录的 user / 团队; 项目不在了、不归这个团队 → ``ViewNotFound``, 路由回出错页;
    读项目行出错原样上抛, 路由回 busy); 然后 ``_rules_page_edit``。
    日志一行: 项目 id 前 8 位、op、结果代号(出错时加错误类型和码); 没有令牌、完整 id、名字、报错原文。"""
    pid8 = str(project_id)[:8]
    shown_op = op if op in RULES_PAGE_EDIT_OPS else "?"          # 日志里只有认识的 op
    key_fp = getattr(editor, "key_fp", None)
    if not rules_page_edit_live() or not isinstance(key_fp, str) or not re.fullmatch(r"[0-9a-f]{16}", key_fp):
        logger.info("rules page edit: project=%s op=%s result=off", pid8, shown_op)
        return "off"
    if not getattr(editor, "user_id", None) or str(editor.user_id) != str(viewer_user_id or ""):
        raise ViewNotFound("editor no longer fits")
    try:
        project = assert_project_access(client, str(project_id), user_id=str(editor.user_id), team_id=editor.team_id)
    except (ProjectNotFound, PermissionError):
        raise ViewNotFound("project missing or outside the editor's team") from None
    try:
        code = _rules_page_edit(client, project, editor=editor, op=op, memory_id=memory_id, seen=seen, edit_id=edit_id)
    except _RuleEditFailed as failed:
        logger.warning("rules page edit: project=%s op=%s result=%s (%s)", pid8, shown_op, failed.code, failed.label)
        return failed.code
    logger.info("rules page edit: project=%s op=%s result=%s", pid8, shown_op, code)
    return code


class _RuleEditFailed(Exception):
    def __init__(self, code: str, label: str):
        super().__init__(code)
        self.code, self.label = code, label


def _editor_by_name(editor) -> str:
    """留痕里记的名字: 现在的钥匙记录的备注名(去空白、最多 40 字), 没有就是 user + user_id 前 8 位(库里还会去控制字符、截 40)。"""
    return str(editor.name or "").strip()[:40] or f"user {str(editor.user_id)[:8]}"


def _live_now(state: dict | None) -> bool:
    """一条规则(只看 ``status`` / ``muted_until``)现在是不是生效的: 生效档、没停着。"""
    state = state if isinstance(state, dict) else {}
    return str(state.get("status") or "").lower() == "confirmed" and not db.is_memory_muted_now(state.get("muted_until"))


def _kick_after_page_edit(pid: str, editor, team: str) -> None:
    """同对话里 set_rule_state 恢复之后: 这条又生效了, 后台补编这个项目的规则。用 sb()(不用页面那个带超时的 client),
    不等它; _kick_rule_compile 自己不抛, 这里再兜一层。"""
    try:
        _kick_rule_compile(sb(), pid, reason="rules_page", bypass_cooldown=True,
                           user_id=str(editor.user_id), team_id=team)
    except Exception as exc:  # noqa: BLE001
        logger.warning("rules page edit: compile kick failed: %s (project=%s)", type(exc).__name__, pid[:8])


def _rules_page_edit(client, project: dict, *, editor, op: str, memory_id: str | None, seen: dict | None,
                     edit_id: int | None = None) -> str:
    """``rules_page_edit`` 过了闸之后的那一段(``project`` 是闸回来的项目行): 核 op / id → 数次数 → 调函数 → 生效了就补编。"""
    if op not in RULES_PAGE_EDIT_OPS:
        return "bad"
    mid = None
    if op in cardprefs.OPS:
        if not context_card_on():
            return "off"
    elif op in mywriting.OPS:
        pass                                    # 改哪一条、哪几个项目在表单里, mywriting.edit 自己核
    elif op == "undo":
        if not isinstance(edit_id, int) or isinstance(edit_id, bool) or not 1 <= edit_id <= _EDIT_ID_MAX:
            return "bad"
    else:
        try:
            mid = str(uuid.UUID(str(memory_id)))
        except (ValueError, TypeError, AttributeError):
            return "bad"
    pid = str(project["id"])
    team = str(_effective_team(editor.user_id, editor.team_id))
    seen = seen if isinstance(seen, dict) else {}
    try:
        if op in RULES_PAGE_MY_OPS:             # 不动规则, 不进留痕, 也不占那 30 次
            if not _personal_identity(editor.user_id, editor.team_id):
                return "off"
            try:
                changed = _switch_for_me(client, pid, team, str(editor.user_id), store.memory_row(client, mid), off=op == "off_me")
            except ProjectNotFound:
                return "not_found"
            except ValueError:
                return "forbidden"
            return op if changed else "noop"
        since = (datetime.now(timezone.utc) - timedelta(seconds=RULES_PAGE_EDIT_WINDOW_SEC)).isoformat()
        if op in mywriting.OPS:                 # 「我的写法」(§3.68): 一次提交可能记好几行, 自己一个限额
            if store.rule_edits_count_by_key(client, editor.key_fp, since, mywriting.RATE) >= mywriting.RATE:
                return "own_rate"
            return _my_writing_edit(client, project, editor=editor, team=team, op=op, form=seen)
        if store.rule_edits_count_by_key(client, editor.key_fp, since, RULES_PAGE_EDIT_RATE,
                                         skip_own=True) >= RULES_PAGE_EDIT_RATE:
            return "rate"
        if op in cardprefs.OPS:
            result = cardprefs.edit(client, pid, editor, _editor_by_name(editor), _ctx_read(client, pid), op, seen)
            if result in ("card_saved", "card_audit"):
                with _ctx_lock:
                    _ctx_memo.pop(pid, None)
            return result
        if op == "undo":
            mid = None if editor.team_rule_admin else store.rule_edit_memory_id(client, edit_id, pid)
            row = store.memory_row(client, mid) if mid else None
            got = store.rule_undo(client, {
                "_edit_id": edit_id,
                "_project_id": pid,
                "_user_id": str(editor.user_id),
                "_via": "page",
                "_by_name": _editor_by_name(editor),
                "_by_key": editor.key_fp,
                "_team_id": team,
                "_team_rule_admin": _team_edit_allowed(row, editor, team),
            })
        else:
            if op == "mute":
                fields = {"muted_until": (datetime.now(timezone.utc)
                                          + timedelta(days=RULE_MUTE_DEFAULT_DAYS)).isoformat()}
            else:
                fields = {"muted_until": None}
            row = None if editor.team_rule_admin else store.memory_row(client, mid)
            expect = {"status": seen.get("status") or None, "muted_until": seen.get("muted_until") or None}
            if row is not None and store.row_layer(row) == "team":     # 核过之后到改之间被设成硬约束的, 库里比对得出来
                expect["severity"] = row.get("severity")
            got = store.rule_set_state(client, {
                "_memory_id": mid,
                "_project_id": pid,
                "_user_id": str(editor.user_id),
                "_fields": fields,
                "_via": "page",
                "_by_name": _editor_by_name(editor),
                "_expect": expect,
                "_by_key": editor.key_fp,
                "_team_id": team,
                "_team_rule_admin": _team_edit_allowed(row, editor, team),
            })
    except Exception as exc:  # noqa: BLE001 — 按错误码分, 报错原文不进页面也不进日志
        raise _RuleEditFailed(_rule_edit_result(exc, op), _edit_exc_label(exc)) from None
    if op == "undo":
        if got["edit_id"] is None:
            return "busy"                       # 撤销真撤了才回(撤不了的都抛); 万一没有编号, 照实说没确认
        # 撤完这条变成生效的(撤的是一次停用、或者一次降回试用): 同恢复, 补编。撤完又停上了的不补
        if _live_now(got.get("after")) and not _live_now(got.get("before")):
            _kick_after_page_edit(pid, editor, team)
        return "undone"
    if got["edit_id"] is None:
        return "noop"
    if op == "mute":
        return "muted"
    after = got.get("after") or {}
    if str(after.get("status") or "").lower() == "confirmed":
        _kick_after_page_edit(pid, editor, team)
    return "unmuted"


def _team_edit_allowed(row: dict | None, editor, team: str) -> bool:
    """027 的函数按这一位放行团队层: 管理员, 或者这条是这位写手能管的(``sharing.can_manage``)。个人层它自己核, 不看这一位。"""
    return bool(editor.team_rule_admin) or (row is not None and store.row_layer(row) == "team"
                                            and sharing.can_manage(row, editor.user_id, team, False))


def _rule_on_project(row: dict | None, pid: str, team: str, uid: str) -> None:
    """这条规则这位写手在这个项目上看不看得见, 看不见抛 ProjectNotFound(别人的个人规则: 有没有都不说)。"""
    if row is not None and db._is_rule_memory(row):
        owner = str(row.get("user_id") or "")
        here = owner in (team, uid) if row.get("scope") == "global" else str(row.get("project_id") or "") == pid
        if here and (store.row_layer(row) == "team" or owner == uid):
            return
    raise ProjectNotFound("rule not in this project")


def _switch_for_me(client, pid: str, team: str, uid: str, row: dict | None, *, off: bool) -> bool:
    """团队的一条软规则在这个项目上只对这位写手关掉 / 恢复, 回改没改。不是这个项目(或这个团队通用)的抛 ProjectNotFound;
    硬约束、自己名下的(那是整条停用的事)抛 ValueError。"""
    _rule_on_project(row, pid, team, uid)
    if not sharing.others_advice(row, uid):
        raise ValueError("not a shared soft rule")
    return styleprefs.set_off(client, pid, uid, row["id"], off, _utcnow())


def _my_writing_edit(client, project: dict, *, editor, team: str, op: str, form: dict) -> str:
    """「我的写法」里改一次(mywriting.edit), 规则变了的几个项目在后台补编、补算向量。"""
    if not _personal_identity(editor.user_id, editor.team_id):
        return "off"
    try:
        got = mywriting.edit(client, project, uid=str(editor.user_id), team=team, name=_editor_by_name(editor),
                             key_fp=editor.key_fp, op=op, form=form, now=_utcnow())
    except mywriting.Refused as refused:
        return refused.code
    for pid in got["projects"]:
        _kick_after_page_edit(pid, editor, team)
    if got["projects"]:
        threading.Thread(target=_embed_own_rules, args=(str(editor.user_id),), daemon=True, name="own-rule-embed").start()
    return got["code"]


def _embed_own_rules(uid: str) -> None:
    """改过字、新记的个人规则补上向量。没补成不碍事: 没有向量的规则照样带, 只是不参加「和这批相不相干」那一道筛。"""
    try:
        db.backfill_memory_embeddings(sb(), uid, max_rows=20)
    except Exception as exc:                            # noqa: BLE001
        logger.warning("own rules: embedding refill failed (%s)", type(exc).__name__)


def reembed_my_rules(client, *, user_id: str, batch: int = 50,
                     team_id: str | None = None, team_rule_admin: bool | None = None) -> dict:
    """给**我自己**缺向量的规则补算(团队规则管理员也会顺带补算团队层), 一次一批。

    为什么做成工具而不是只留 CLI: 补向量需要 Supabase 的 service_role key 和
    GOOGLE_API_KEY, 两样都只在服务端有 —— 做成 CLI 就意味着每次都要有人进
    Railway 的 shell, 也就是"又得找运维"。这条路径只碰调用者自己名下的行
    (``db.backfill_memory_embeddings`` 里那句 ``.eq("user_id", user_id)``),
    所以它跟其它工具是同一套归属口径, 不是新开的管理面。

    **一次只补一批**: 补算要逐条调 embedding API, 一次几百条会把工具调用拖到
    超时。返回 ``remaining`` 让调用方自己决定要不要再来一次。
    """
    if not user_id:
        raise PermissionError("无法识别调用者身份, 拒绝补算")
    batch = max(1, min(int(batch or 50), 50))
    effective_team = _effective_team(user_id, team_id)
    include_team = (bool(effective_team) and str(effective_team) != str(user_id)
                    and _is_team_rule_admin(user_id, effective_team, team_rule_admin))

    out = db.backfill_memory_embeddings(client, user_id, max_rows=batch)
    status = (out or {}).get("status")
    updated = int((out or {}).get("updated") or 0)
    if include_team and status in ("ok", "noop") and updated < batch:
        team_out = db.backfill_memory_embeddings(client, effective_team, max_rows=batch - updated)
        team_status = (team_out or {}).get("status")
        team_updated = int((team_out or {}).get("updated") or 0)
        updated += team_updated
        if team_status in ("no_embedding_sdk", "schema_missing", "query_failed"):
            out, status = team_out, team_status
        elif updated > 0:
            status = "ok"
        elif status == "noop" and team_status:
            status = team_status

    # ⚠️ 失败状态必须**抛**, 不能返回一个带 error 字段的字典。
    # MCP 会把"返回了字典"当成调用成功, 于是调用方模型看到的是一次成功调用 +
    # 一个 remaining 数字, 完全可能当作"补完了"往下走。SKILL.md 里也写着这个
    # 工具"出错一律直接报错" —— 返回字典会让代码和文档对不上。
    # (codex review · PR #74 · P1)
    # 报错文本是念给写手的(2026-10-30 发布收尾): 环境变量、列名、迁移只进日志, 写手那边只说"这次补不了、不是没东西补"。
    if status == "no_embedding_sdk":
        logger.warning("reembed_my_rules: 服务端没配 GOOGLE_API_KEY(或 embedding SDK 缺失), 补算功能不可用 (user=%s)",
                       user_id)
        raise RuntimeError(
            "这次补不了: 服务端暂时算不了向量(不是「没有需要补的」)。已记下, 规则照常生效, "
            "不用重试, 不用你做什么。")
    if status == "schema_missing":
        logger.warning("reembed_my_rules: memories.embedding 列不存在, 需要先跑 pgvector 迁移: %s",
                       (out or {}).get("hint") or "")
        raise RuntimeError(
            "这次补不了: 服务端还不支持规则向量(不是「没有需要补的」)。已记下, 规则照常生效, "
            "不用重试, 不用你做什么。")
    if status == "query_failed":
        raise RuntimeError(f"补算查询失败: {(out or {}).get('error')}")

    # ⚠️ 剩余条数**必须重新查库**, 不能拿"上次查到多少减去补了多少"去算 ——
    # backfill 对算不出向量的行是跳过的, 那种行会永远留在待补集合里。用减法
    # 会得出一个一直在降、最后归零的假数字, 而库里其实一条没少。
    #
    # ⚠️ 而且必须用**补算口径**(这个人名下所有 scope), 不是台账口径
    # (global + 单个项目)。backfill 只按 user_id 过滤, 台账口径会漏掉他在别的
    # 项目里的项目规则 → 第一批之后就报 remaining: 0 让人收工。
    # (codex review · PR #74 · P1)
    remaining = store.count_own_rules_missing_embedding(client, user_id=user_id)
    if include_team:
        remaining += store.count_own_rules_missing_embedding(client, user_id=effective_team)

    res = {"updated": updated, "remaining": remaining, "status": status}
    if status == "noop":
        res["note"] = "没有缺向量的规则了 —— 已经补齐。"
    elif updated == 0 and remaining:
        # 查到了却一条没补上 = 再调一次还是同一批, 明说别空转。
        # 每行失败的原因在日志里(telemetry: backfill_memory_row_failed), 不念给写手
        logger.warning("reembed_my_rules: 查到了缺向量的行却一条都没补上(还剩 %d 条, user=%s) —— 每行原因见 "
                       "telemetry backfill_memory_row_failed", remaining, user_id)
        res["warning"] = (f"这一批查到了缺向量的规则却一条都没补上(还剩 {remaining} 条)。"
                          "**不要接着调** —— 再调还是同一批。已记下, 规则照常生效, 不用你做什么。")
    elif remaining:
        res["next"] = f"还剩 {remaining} 条, 再调一次这个工具接着补。"
    return res


# 对话里的 set_rule_state 走 027 的 deskcore_rule_set_state 留痕(2026-12-11, W-73 / W-76 PR 2 第三步, docs/deskcore.md §3.52)
RULE_STATE_CHAT_KEEP = ("status", "muted_until", "applicability")      # 对话那一路要 after 里的这三样(回报 now、判补编)
_RULE_BY_KEY_RE = re.compile(r"[0-9a-f]{8,16}")                          # 同 027: by_key 只认 8~16 位小写十六进制
RULE_CHAT_NOT_FOUND = "规则不存在: {memory_id}"
RULE_CHAT_FORBIDDEN = "这条规则当前身份不能修改(可能刚换了归属或权限); 请用户找负责人看一下。"
RULE_CHAT_BAD_VALUE = "这个值不能用在这条规则上, 没改。"
RULE_CHAT_CHANGED = "这条刚被别人改过, 没改。调一次 my_rules 看看它现在的样子, 再问用户。"


def _chat_by_name(by_name, user_id) -> str:
    """对话里改档位时留痕里记的名字: 调用这一次的钥匙的备注名(app 注入的 ``_caller_name``), 控制字符当空格、去空白、最多 40 字;
    没有就是 user + user_id 前 8 位(同 ``_editor_by_name``)。从不是空的(027 对空名字报 22023)。"""
    name = "".join(" " if unicodedata.category(ch) == "Cc" else ch for ch in str(by_name or ""))
    return name.strip()[:40].strip() or f"user {str(user_id)[:8]}"


def _chat_by_key(by_key) -> str | None:
    """对话里改档位时留痕里记的钥匙指纹(app 注入的 ``_caller_key_fp``): 只有 8~16 位小写十六进制的才传, 别的形状一律 None
    (027 对别的形状报 22023; 对话那一路 by_key 可以是 NULL)。"""
    return by_key if isinstance(by_key, str) and _RULE_BY_KEY_RE.fullmatch(by_key) else None


RULE_NOT_YOURS = "这条是{who}分享的, 只有分享的人能改。"
RULE_HARD_TEAM = "这条是团队的硬约束, 只有团队规则管理员能改; 请用户找负责人看一下。"
RULE_GLOBAL_TEAM = "这条是全团队所有项目通用的规则, 只有团队规则管理员能改。"
RULE_OFF_HINT = "用户不想用它, 可以只对他自己关掉: 用 off_for_me 再调一次{pid}, 同事照常用。"
_SHARE_REFUSED = {
    "own_stale": "这条不是用户自己的规则, 分享不了、也收不回来。",
    "own_wide": "所有项目通用的规则不能分享。用户想让某个项目的同事也用, 先在那个项目里把它记成一条项目规则, 再分享。",
    "own_trial": "这条还在试用, 不能分享。用户要用它, 先 promote 让它生效, 再 share。",
    "own_shared": "没分享: 这几个项目里已经有一条一样的团队规则了。",
}


def _rule_refusal(row: dict, user_id, team) -> str:
    """团队层的这条规则为什么这位写手改不了, 和他能做什么。"""
    if (row.get("severity") or "soft").lower() == "hard":
        return RULE_HARD_TEAM
    by = sharing.sharer(row, team)
    why = RULE_NOT_YOURS.format(who=sharing.sharer_name(by)) if by else RULE_GLOBAL_TEAM
    return why + (RULE_OFF_HINT.format(pid="、带上 project_id" if row.get("scope") == "global" else "")
                  if sharing.multi_writer(user_id, team) else "")


def _share_rule(client, row: dict, action: str, *, user_id: str, team: str, by_name, by_key) -> dict:
    """自己的一条规则分享给同事 / 收回来(§3.69)。同一句用在几个项目的一起, 同规定页。"""
    try:
        got = mywriting.share(client, uid=str(user_id), team=str(team), name=_chat_by_name(by_name, user_id),
                              key_fp=_chat_by_key(by_key), memory_id=str(row["id"]), on=action == "share", now=_utcnow())
    except mywriting.Refused as refused:
        raise ValueError(_SHARE_REFUSED.get(refused.code, RULE_CHAT_BAD_VALUE)) from None
    out = {"memory_id": str(row["id"]), "content": (row.get("content") or "")[:120], "action": action, "changed": got["changed"],
           "layer": "team" if action == "share" else "personal", "projects": got["projects"]}
    if action == "share" and got["changed"]:
        out["note"] = ("告诉用户: 写 projects 里这几个项目的同事下一批起就会带上这条, 随时能收回来(unshare)。"
                       + ("原来是必须守, 分享出去只作建议, 对用户自己也是。" if got["was_hard"] else ""))
    return out


def _switch_for_me_in_chat(client, row: dict, action: str, *, user_id: str, team: str, team_id, project_id: str) -> dict:
    pid = str(project_id or row.get("project_id") or "")
    if not pid:
        raise ValueError("这条所有项目通用, 要说清是哪个项目: 带上 project_id 再调一次。")
    assert_project_access(client, pid, user_id=user_id, team_id=team_id)
    try:
        if action == "keep":
            _rule_on_project(row, pid, str(team), str(user_id))
            styleprefs.set_kept(client, pid, user_id, tidy.mark(row), _utcnow())
            return {"memory_id": str(row["id"]), "action": action, "project_id": pid}
        changed = _switch_for_me(client, pid, str(team), str(user_id), row, off=action == "off_for_me")
    except ProjectNotFound:
        raise ValueError("这条规则不在这个项目里, 没改。") from None
    except ValueError:
        raise ValueError("只有团队的软规则能只对自己关掉。用户自己的规则用 mute 停用或 retire; 团队的硬约束每个人都要守。") from None
    return {"memory_id": str(row["id"]), "content": (row.get("content") or "")[:120], "action": action, "changed": changed,
            "layer": "team", "project_id": pid}


def rule_tidy(client, project_id: str, *, user_id, team_id=None, comments: bool = False) -> dict | None:
    """open_project / comments_for 带的「整理规则」那一块(§3.69): 每位写手、每个项目每 ``tidy.EVERY_DAYS`` 天挑一次, 没有要收拾的、
    还没到日子的、全队共用一个身份的回 None。挑过就记下日子(没挑出来的也记, 免得每次开项目都重算一遍)。"""
    team = _effective_team(user_id, team_id)
    if not sharing.multi_writer(user_id, team):
        return None
    project = assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    now, which = _utcnow(), "comments" if comments else "post"
    meta = styleprefs.load(client, project_id, user_id)[0]
    last = db.parse_ts(meta["asked"].get(which))
    if last is not None and now - last < timedelta(days=tidy.EVERY_DAYS):
        return None
    hard, soft = store.shared_memories(client, str(project_id), user_id, team_id=team)
    if comments:
        rows, left_out = [r for r in hard + soft if _is_comment_rule(r)], []
    else:
        soft = set_comment_rules_apart(project, soft)[0]
        picked, _other, dropped = select_soft_rules(soft, direction=detect_direction(project.get("name") or ""), own=user_id)
        used = {str(r.get("id")) for r in picked + dropped}
        rows, left_out = hard + soft, [r for r in soft if str(r.get("id")) not in used]
    items = tidy.find(rows, left_out, can=lambda r: sharing.can_manage(r, user_id, team, False), kept=meta["kept"], now=now)
    styleprefs.update(client, project_id, user_id, lambda m: m["asked"].update({which: now.isoformat(timespec="seconds")}))
    return {"items": items, "task": tidy.TASK} if items else None


def rule_tidy_block(client, project_id: str, *, user_id, team_id=None, comments: bool = False) -> dict | None:
    """同 ``rule_tidy``, 查不到就不带, 不影响写稿、写评论。"""
    try:
        return rule_tidy(client, project_id, user_id=user_id, team_id=team_id, comments=comments)
    except Exception as exc:                            # noqa: BLE001 — 报错原文可能带规则, 只记类型
        logger.warning("rule tidy skipped (%s, project=%s)", type(exc).__name__, str(project_id)[:8])
        return None


def set_rule_state(client, memory_id: str, action: str, *,
                   user_id: str, team_id: str | None = None,
                   team_rule_admin: bool | None = None,
                   days: int = 90, direction: str = "", project_id: str = "",
                   by_name: str | None = None, by_key: str | None = None) -> dict:
    """写手自己改一条规则的档位。**不改内容** —— 改内容是 record_rule 的事。

    归属与层级校验(W-76 / D-208):
      · layer='personal' —— 严格要求 ``row.user_id == user_id``(project 规则同时核 assert_project_access),
                            即使 ``team_rule_admin=true`` 也不能改他人个人规则;
      · layer='team'     —— ``sharing.can_manage``(§3.69: 分享的由分享的人改, 原来那些软的谁写谁能改, 硬约束和通用的要
                            ``team_rule_admin``; 单人模式默认真), 且 global 判 ``row.user_id == effective_team``、project 判
                            ``assert_project_access``。
      · share / unshare / off_for_me / on_for_me(§3.69) —— 只有写手各有自己身份时才有, 见 ``_share_rule``、``_switch_for_me``。

    2026-12-11(§3.52): 这些检查过了之后, 改动只走 027 的 ``deskcore_rule_set_state``(``store.rule_set_state``, 10 个具名参数,
    ``_via='chat'``、``_expect`` NULL): 库里锁行、再核一遍归属和分层权限、改、记一行 ``rule_edits``, 一个事务。``by_name`` /
    ``by_key`` 是 app 注入的调用者备注名和钥匙指纹(``_caller_name`` / ``_caller_key_fp``)。库里拒了按错误码换成同上面检查
    一样的异常(PT404 → ProjectNotFound、42501 → PermissionError、22023 → ValueError), 报错原文不进异常也不进日志; 别的错原样
    上抛。只有函数不在(没跑 027)时退回原来的 ``store.update_memory_fields`` 直写, 记一行警告(这次改动没留痕)。
    """
    action = (action or "").strip().lower()
    if action not in _RULE_ACTIONS + _RULE_SHARE_ACTIONS:
        raise ValueError(f"action 必须是 {list(_RULE_ACTIONS + _RULE_SHARE_ACTIONS)} 之一, 收到 {action!r}")

    row = store.memory_row(client, memory_id)
    if row is None:
        raise ProjectNotFound(f"规则不存在: {memory_id}")
    if not db._is_rule_memory(row):
        raise ValueError(f"{memory_id} 不是一条写作规则(memory_type="
                         f"{row.get('memory_type')!r}), 拒绝改动")

    effective_team = _effective_team(user_id, team_id)
    is_admin = _is_team_rule_admin(user_id, effective_team, team_rule_admin)
    layer = store.row_layer(row)
    scope = (row.get("scope") or "")
    expect = None

    if action in _RULE_SHARE_ACTIONS and not sharing.multi_writer(user_id, effective_team):
        raise ValueError("这把钥匙是全队共用的, 没有「自己的」规则: 停用用 mute, 恢复用 unmute。")
    if action in ("off_for_me", "on_for_me", "keep"):
        return _switch_for_me_in_chat(client, row, action, user_id=user_id, team=effective_team, team_id=team_id, project_id=project_id)

    if layer == "personal":
        if str(row.get("user_id") or "") != str(user_id):
            raise PermissionError("这条个人规则不属于当前身份，不能修改。")
        if scope != "global":
            assert_project_access(client, row.get("project_id"), user_id=user_id, team_id=team_id)
    else:
        if not sharing.can_manage(row, user_id, effective_team, is_admin):
            raise PermissionError(_rule_refusal(row, user_id, effective_team))
        if not is_admin:                        # 核过了: 库里的函数只认「是不是管理员」这一位, 软硬让它再比对一次
            is_admin, expect = True, {"severity": row.get("severity")}
        if scope == "global":
            if str(row.get("user_id") or "") != str(effective_team):
                raise PermissionError(
                    "这条 global 规则不在这个身份名下, 不能改; 请用户找负责人看一下。")
        else:
            assert_project_access(client, row.get("project_id"), user_id=user_id, team_id=team_id)

    if action in ("share", "unshare"):
        return _share_rule(client, row, action, user_id=user_id, team=effective_team, by_name=by_name, by_key=by_key)
    if action == "mute":
        days = int(days or 90)
        if days < 1:
            raise ValueError("mute 的天数至少是 1")
        until = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
        fields = {"muted_until": until}
    elif action == "unmute":
        fields = {"muted_until": None}
    elif action == "retire":
        # 降回试用档 = 不再进简报, 但**不删**。删了就没法回头看"这条当初为什么
        # 被记下来", 而技艺库的价值恰恰在那段演化史里。
        fields = {"status": "candidate"}
    elif action == "promote":
        fields = {"status": "confirmed"}
    else:                                   # set_direction
        direction = (direction or "").strip()
        if direction in ("", "通用"):
            fields = {"applicability": None}
        elif direction in RULE_DIRECTIONS:
            fields = {"applicability": direction}
        else:
            raise ValueError(f"direction 只能是 {list(RULE_DIRECTIONS)} 或 '通用', "
                             f"收到 {direction!r}")

    saved = _chat_rule_set_state(client, memory_id, row, fields, user_id=user_id, effective_team=effective_team,
                                 is_admin=is_admin, by_name=by_name, by_key=by_key, expect=expect)
    if (saved
            and (saved.get("status") or "").lower() == "confirmed"
            and (action in ("promote", "unmute") or (action == "set_direction"
                 and (saved.get("applicability") or "").strip() != (row.get("applicability") or "").strip()))):
        compile_project = row.get("project_id")
        if scope == "global":
            # 全局缓存跨项目共用; 选择当前团队已接 TV 的项目, 避免第一批先漏查。对照表一次读全(D-235: 原来逐个项目
            # 查 tv_projects_of, 休眠项目排在前面时这一步在同步路径上串行查几十次), 按项目列表原来的顺序取第一个接了的
            compile_project = None
            try:
                mapped = {str(m.get("project_id")) for m in store.tv_project_map(client)
                          if m.get("tv_project_id") and m.get("project_id")}
                for project in store.list_all_projects(client, owner_id=effective_team):
                    if str(project["id"]) in mapped:
                        compile_project = project["id"]
                        break
            except Exception:                      # 后台增强失败不能把已保存的修改报成失败
                logger.warning("global 规则激活后查编译项目失败(memory=%s)", memory_id, exc_info=True)
        if compile_project:
            _kick_rule_compile(client, compile_project, reason="set_rule_state", bypass_cooldown=True,
                               user_id=user_id, team_id=effective_team)
    return {
        "memory_id": memory_id,
        "content": (row.get("content") or "")[:120],
        "action": action,
        "layer": layer,
        # 一律以库里的值回报。回报入参 = record_rule 那条 severity bug 的复刻。
        "now": {
            "status": (saved or {}).get("status"),
            "muted_until": (saved or {}).get("muted_until"),
            "applicability": (saved or {}).get("applicability") or "通用",
        },
    }


def _chat_rule_set_state(client, memory_id: str, row: dict, fields: dict, *, user_id: str, effective_team,
                         is_admin: bool, by_name, by_key, expect: dict | None = None) -> dict | None:
    """``set_rule_state`` 过了 app 这边的检查之后那一写: 调 027 的 ``deskcore_rule_set_state``(via='chat'), 回改完之后库里的
    ``status`` / ``muted_until`` / ``applicability``(函数回的 ``after``; 本来就是这样时 ``edit_id`` 为 NULL、after 就是现在的样子)。
    规则原文从不从函数的返回里拿。报错只按错误码分, 日志一行只有错误类型和码、memory_id 前 8 位。"""
    mid8 = str(memory_id)[:8]
    project_id = row.get("project_id")
    try:
        got = store.rule_set_state(client, {
            "_memory_id": memory_id,
            "_project_id": str(project_id) if project_id else None,
            "_user_id": str(user_id),
            "_fields": fields,
            "_via": "chat",
            "_by_name": _chat_by_name(by_name, user_id),
            "_expect": expect,
            "_by_key": _chat_by_key(by_key),
            "_team_id": str(effective_team),
            "_team_rule_admin": bool(is_admin),
        }, keep=RULE_STATE_CHAT_KEEP)
    except Exception as exc:  # noqa: BLE001 — 按错误码分; 报错原文不进异常、不进日志
        code = _edit_exc_code(exc)
        if code == "PT404":
            refused: Exception | None = ProjectNotFound(RULE_CHAT_NOT_FOUND.format(memory_id=memory_id))
        elif code == "42501":
            refused = PermissionError(RULE_CHAT_FORBIDDEN)
        elif code == "22023":
            refused = ValueError(RULE_CHAT_BAD_VALUE)
        elif code == "PT409" and expect:
            refused = ValueError(RULE_CHAT_CHANGED)
        else:
            refused = None
        if refused is not None:
            logger.warning("set_rule_state: 库里没让改(%s, memory=%s)", _edit_exc_label(exc), mid8)
            raise refused from None
        if store.rule_set_state_missing(exc):           # 只认「027 的函数不在」; 缺表 / 缺列等别的错原样上抛(D-235)
            logger.warning("set_rule_state: 027 的 deskcore_rule_set_state 不在, 对话里这次改动没留痕(memory=%s)", mid8)
            return store.update_memory_fields(client, memory_id, fields)
        logger.warning("set_rule_state: 留痕的改动没成(%s, memory=%s)", _edit_exc_label(exc), mid8)
        raise
    return got.get("after")


# ══════════════════════════════════════════════════════════════════════
# 规则编译 + 写后查规则(2026-10-20, D-121)
# ══════════════════════════════════════════════════════════════════════
#
# 10-20 生产诊断: 规则全部写成文字塞进简报, 守不守全凭模型注意力。改成「写完再查」: 规则由 Jev 编译一次(POST
# /compile_rules, 模型调用在 Jev 那边, 这里仍然零 LLM), 结果按 (规则 id, sha) 缓存进 rule_compiles(migrations/015);
# 写手写完调 check_rules, 用缓存逐篇查, 只作建议: hard → 必须改, soft → 建议改, 不拦存档(owner 10-20 拍板, D-121)。
# 简报不动 —— 软规则移出简报要等校准之后。哪些是纯函数见 deskcore/rulecompile.py。
#
# 编译最坏要 6 分钟(Jev README「规则编译」), 所以**写手的请求永远不等它**: open_project / record_rule / check_rules
# 发现可能有没编的规则, 就在后台起一个线程去编(每个项目同时最多一个、有冷却), CLI 的 compile-rules 是运维入口。

RULE_COMPILE_COOLDOWN_SEC = 300          # 同一个项目两次后台编译至少隔这么久(record_rule 不受它限: 刚记的规则要尽快编)
RULE_COMPILE_HOLD_SEC = 3600             # 整批被挡下(出境口径 / 没接 tv-map / judge 不可用)之后, 后台这么久不再试
RULE_COMPILE_TIMEOUT_HOLD_SEC = 1800     # 一批读超时之后, 后台这么久不再试(Jev 慢成这样多半还在编、还在计费, 见 compile_rules)
RULE_COMPILE_RETRY_AFTER_SEC = 6 * 3600  # 同一条规则的同一个版本编失败之后, 后台这么久之内不再编(每编一次都花钱)
# Jev 生成端的 HTTP 429 / 5xx(Jev 自己重试过一次还是这样, 回「生成端调用失败：GeneratorHTTPError: HTTP 529 …」): 上游没出
# 输出、没计费, 多半是部署后一阵过载。原来和花了钱的失败一样扣 6 小时, 一次几秒的过载让整个池子半天没检查(独立复审 on aw E)。
# 这种只扣这么久。504 / 524 是网关超时, 上游可能已经生成、计费了, 照旧 6 小时; 拒答、截断、输出不合格、读超时同样照旧。
RULE_COMPILE_TRANSIENT_RETRY_SEC = 1800
_FREE_GENERATOR_FAILURE = re.compile(r"生成端调用失败：GeneratorHTTPError: HTTP (?:429|5(?!04|24)\d\d)\b")
RULE_COMPILE_MAX_ROUNDS = 3              # 后台线程一次最多连编几轮(编的时候又记了规则, 会再来一轮)
# Jev 回了 200, 但 model 是 mock(JUDGE_MOCK=1 的测试 / 本地起的 Jev, 按关键词给假结果): 这批一条不存(2026-10-20 第三轮
# 复审)。缓存键是 (规则 id, sha), 不带 model —— 存进去的话, 以后 JUDGE_URL 指回真的 Jev, 这些假题、假代码照样一直命中缓存,
# 只有 --force 换得掉。Jev 自己的账本也拒 mock 的答案(write=true 在 mock 下 422), 这边对编译结果同一个口径。
RULE_COMPILE_MOCK = "jev_mock"
_RULE_COMPILE_HOLD_STATUSES = frozenset({
    judge_client.JUDGE_POLICY_BLOCKED, judge_client.JUDGE_NOT_CONFIGURED,
    judge_client.JUDGE_UNAVAILABLE, judge_client.JUDGE_BAD_REQUEST, RULE_COMPILE_MOCK,
})
# 遇到就不再发后面几批的: 整批被挡的那几种(后面一样会被挡) + 读超时(2026-10-20 复审: Jev 的 /compile_rules 没有整体
# 截止, 调用方断开之后照样编完、照样计费; 读超时过了 Jev 最坏的 ~361 秒说明它慢下来了, 再发只是多付几批没人收的钱)
_RULE_COMPILE_STOP_STATUSES = _RULE_COMPILE_HOLD_STATUSES | {judge_client.JUDGE_TIMEOUT}
_RULE_COMPILE_LOCK = threading.Lock()
# 整个进程同时只编一个项目: 部署后第一轮各项目的 open_project 会同时触发, 一起压到 Jev 上; 而且同一个 owner 的 global
# 规则在他每个项目的池子里 —— 排着队编, 后一个项目读缓存时前一个已经存下了, **这个进程里**不会把同一条 global 规则编两遍。
# ⚠️ 只管本进程: CLI 的 compile-rules 是另一个进程, 和服务进程的后台补编不共用这把锁(runbook §1.11: 上线补编时先关
# RULE_COMPILE_AUTO)。CLI 的 --all 自己带 seen 去重(见 compile_rules)。
# 线程在这里排队(后台, 没人等它), 不占写手的请求。
_RULE_COMPILE_SLOTS = threading.BoundedSemaphore(1)
_RULE_COMPILE_STATE: dict[str, dict] = {}                    # project_id → {running, again, last, hold_until, last_status, hold_status}
_RULE_COMPILE_FAILED: dict[tuple[str, str], float] = {}      # (memory_id, sha) → 上次编失败的时刻(monotonic)
# 进程级的「Jev 慢下来了」(2026-10-20 第二轮复审): 任何一次编译读超时, RULE_COMPILE_TIMEOUT_HOLD_SEC 之内后台不给**任何**项目
# 发(record_rule 也不例外)。只记在超时的那个项目上的话, 排着队等槽位的别的项目一拿到槽位就发, 一个接一个读超时 —— 每一批都在
# Jev 那边编完、计费, 结果没人收。Jev 慢不是哪个项目、哪条规则的事。
_RULE_COMPILE_JEV: dict[str, float] = {"slow_until": 0.0}    # monotonic; 改它要握着 _RULE_COMPILE_LOCK
# 发出去还没回来的那一批: project_id → {"rules", "since"(monotonic)}; 改它要握着 _RULE_COMPILE_LOCK。进程退出时拿它报哪几批
# 被打断了(log_rule_compiles_cut_off; 2026-10-20 第三轮复审)
_RULE_COMPILE_INFLIGHT: dict[str, dict] = {}
RULE_COMPILE_JEV_SLOW = "jev_slow"                            # 停发期里 _kick_rule_compile 的返回 / 后台线程这一轮的结局
_RULE_COMPILE_ERROR_MAX = 200
# 没编出来的规则拆小重发(2026-11-11, 审计 A5 / JP-5): Jev 把一次请求按 10 条一批交给模型, 一批里有一条让模型拒答 / 输出
# 不合格 / 那一次调用没通, 这 10 条就一起带 error 回来。原来整批记失败, 6 小时后(还得有人开这个项目)原样 10 条再发一次,
# 再一起失败 —— 11-11 一个项目最早的 10 条硬规则就这样一条都没编出来。现在这一批回来之后马上把没编出来的拆成每次最多
# RULE_COMPILE_RESEND_CHUNK 条重发一次: 是某一条的事, 别的几条这次就编出来了; 是那一下没通, 重发多半也过了。只有重发还
# 失败的才记进 _RULE_COMPILE_FAILED。整批被挡 / 读超时不重发(那几种本来就停整次运行)。重发在同一次 compile_rules 里,
# 后台路径照旧握着 _RULE_COMPILE_SLOTS; 一批 10 条最多多发 4 次请求。
RULE_COMPILE_RESEND_CHUNK = 3
# 一次 compile_rules 里重发最多花这么久, 到点剩下的照第一次的失败记(下次再来): Jev 的生成端慢的时候每个小请求都要等到它
# 自己超时, 60 条全失败就是 20 个请求, 后台别的项目一直排在这一个后面
RULE_COMPILE_RESEND_BUDGET_SEC = 600.0
_RULE_COMPILE_LOG_IDS = 20                                    # 那行 WARNING 最多列几条规则


# 2026-11-11(审计 A5): 每个项目最近一次编译的收场, 只留数和固定的错误种类, 给存档那一行指标(batch_metrics.meta.rule_compile)。
# 原来「这个项目还有几条规则没编出来、是拒答还是超时」只在 Railway 日志里。project_id → {at(monotonic), status, uncompiled,
# not_compilable, error_kinds, kinds_at}; 改它要握着 _RULE_COMPILE_LOCK。进程内存, 重启就没(那时指标里没有这一块)。
_RULE_COMPILE_LAST: dict[str, dict] = {}
# Jev 回的每条规则的 error(judge/rules.py 的 compile_batch)和这边自己记的几句 → 固定的种类。按顺序认, 先认到的算。
# 拆小重发之后那一行 WARNING 和存档指标里的 error_kinds 用的是同一套词(_compile_error_kind)
_COMPILE_ERROR_KINDS = (
    (re.compile(r"stop_reason=refusal"), "refusal"),
    (re.compile(r"stop_reason=max_tokens"), "truncated"),
    (re.compile(r"生成端调用失败.*?HTTP (\d{3})"), "generator_http"),
    (re.compile(r"生成端调用失败.*?(?:[Tt]imed? ?out|超时)"), "generator_timeout"),
    (re.compile(r"生成端调用失败"), "generator_failed"),
    (re.compile(r"模型输出不合格"), "bad_output"),
    (re.compile(r"对不上"), "sha_mismatch"),
    (re.compile(r"回包里没有这条"), "missing_in_response"),
    (re.compile(r"编译期间被删"), "rule_deleted"),
    (re.compile(r"没有?编出结果"), "no_result"),
)


def _compile_error_kind(error, status: str | None = None) -> str:
    """一条规则没编出来的原因 → 固定的种类(``refusal`` / ``truncated`` / ``generator_http_529`` / ``generator_timeout`` /
    ``bad_output`` …), 给日志和指标用。**只回种类, 不带 Jev 的原文**: 「模型输出不合格」后面跟着的是模型那段输出的毛病,
    里面可能有规则的字。认不出来的回 ``status``(调用方给的这一批的结局: jev_failed / error …), 再没有就是 ``other``。"""
    text = str(error or "")
    for rx, kind in _COMPILE_ERROR_KINDS:
        m = rx.search(text)
        if m:
            return f"{kind}_{m.group(1)}" if m.groups() else kind
    return str(status or "other")


def _note_compile_outcome(project_id: str, out: dict, kinds: dict[str, int], *, counted: bool) -> None:
    """compile_rules 收场时记一笔(见 _RULE_COMPILE_LAST)。``kinds`` 是这一轮没编出来的按种类各几条, compile_rules 自己数的:
    **拆小重发之后**还没编出来的才算(重发编出来的不算, 第一次整批没成而重发了的按重发的结局算, 不按第一次那一批再数一遍);
    整批被挡 / 读超时没重发的那一批按 ``batch_<结局>`` 记条数。``counted`` = 规则池和缓存都读出来了, 「还有几条没编出来」
    数得出; 读不出来的那两种收场只记结局。这一轮没发(都在「编失败 6 小时内不重编」里)而上一轮记过错误种类的, 种类沿用
    上一轮的(``kinds_at`` 是它们记下的时刻)。**不抛**。"""
    try:
        kinds = dict(kinds or {})
        uncompiled = None
        if counted:
            uncompiled = max(0, int(out.get("held_after_failure") or 0) + int(out.get("to_compile") or 0)
                             - int(out.get("compiled") or 0))
        now = time.monotonic()
        with _RULE_COMPILE_LOCK:
            prev = _RULE_COMPILE_LAST.get(str(project_id)) or {}
            kinds_at = now
            if not kinds and uncompiled and prev.get("error_kinds"):
                kinds, kinds_at = prev["error_kinds"], prev.get("kinds_at", now)
            _RULE_COMPILE_LAST[str(project_id)] = {
                "at": now, "status": str(out.get("status") or ""), "uncompiled": uncompiled,
                "not_compilable": len(out.get("not_compilable") or []), "error_kinds": kinds, "kinds_at": kinds_at}
    except Exception:                                        # noqa: BLE001 — 只是给指标攒数, 不能碰编译
        logger.debug("没记下这次编译的收场(project=%s)", project_id, exc_info=True)


def _rule_compile_meta(project_id) -> dict | None:
    """存档那一行指标里的 ``rule_compile``: 这个项目最近一次编译(后台补编 / CLI)的结局、还有几条规则没编出来
    (``uncompiled``; 读不出规则池时没有这个键)、编不了的几条(``not_compilable``: 原文超过 Jev 的上限之类)、没编出来的按
    错误种类各几条(``error_kinds``)、这是多久之前的数(``age_s``)。本进程还没编过这个项目(刚重启)回 None, 不带这一块。"""
    now = time.monotonic()
    with _RULE_COMPILE_LOCK:
        last = dict(_RULE_COMPILE_LAST.get(str(project_id)) or {})
    if not last:
        return None
    block = {"status": last["status"], "not_compilable": last["not_compilable"], "age_s": int(now - last["at"])}
    if last["uncompiled"] is not None:
        block["uncompiled"] = last["uncompiled"]
    if last["error_kinds"]:
        block["error_kinds"] = dict(last["error_kinds"])
        if last["kinds_at"] != last["at"]:
            block["error_kinds_age_s"] = int(now - last["kinds_at"])
    return block


def _jev_slow_now() -> bool:
    """这会儿是不是还在「Jev 慢下来了」的停发期里。调用方不能握着 _RULE_COMPILE_LOCK(它不可重入)。"""
    with _RULE_COMPILE_LOCK:
        return time.monotonic() < _RULE_COMPILE_JEV["slow_until"]


def _compile_error(text) -> str:
    return mask_secrets(str(text or ""))[:_RULE_COMPILE_ERROR_MAX]


def _mock_model(model) -> bool:
    """/compile_rules 回包的 model 是不是 mock(见 RULE_COMPILE_MOCK)。"""
    return isinstance(model, str) and model.strip().lower().startswith("mock")


def log_rule_compiles_cut_off() -> list[str]:
    """进程要退了(app 的 lifespan 收尾时调): 还有一批编译在路上的项目记 WARNING, 返回这些项目号。**不抛**。

    后台补编是 daemon 线程, 进程一退(Railway 重新部署 —— 改一个变量就重新部署)就被杀在半路: Jev 那批照样编完、照样计费,
    结果没存, 进程内的「编失败 6 小时不重编」也跟着清零, 新进程的 open_project / record_rule 会把同一批再发一遍(2026-10-20
    第三轮复审: 原来一行日志都没有)。排着队还没发出去的只记 INFO —— 没花钱, 新进程会照常补编。"""
    try:
        now = time.monotonic()
        with _RULE_COMPILE_LOCK:
            inflight = {pid: dict(v) for pid, v in _RULE_COMPILE_INFLIGHT.items()}
            queued = sorted(pid for pid, st in _RULE_COMPILE_STATE.items()
                            if st.get("running") and pid not in inflight)
        for pid, v in sorted(inflight.items()):
            logger.warning("后台补编被进程退出打断(project=%s): 一批 %s 条已经发给 Jev %.0f 秒, Jev 那批照样计费, 结果没存; "
                           "新进程里这个项目下一次 open_project / record_rule 会重编(再付一次)",
                           pid, v.get("rules"), now - float(v.get("since") or now))
        if queued:
            logger.info("进程退出时还有 %d 个项目的后台补编在排队、没发(没花钱, 新进程会照常补编): %s",
                        len(queued), ", ".join(queued))
        return sorted(inflight)
    except Exception:                                        # noqa: BLE001 — 退出路径上, 绝不冒泡
        logger.warning("进程退出时没查成后台补编的状态", exc_info=True)
        return []


def _failed_at(error) -> float:
    """记进 _RULE_COMPILE_FAILED 的时刻。Jev 生成端没计费的 429 / 5xx(见 _FREE_GENERATOR_FAILURE)往前记, 让它
    RULE_COMPILE_TRANSIENT_RETRY_SEC 之后就过期; 别的照实记(6 小时)。读的地方(skip_recent_failures、_uncompiled_reason)
    都按「现在 - 这个时刻 < RULE_COMPILE_RETRY_AFTER_SEC」算, 不用另改(独立复审 on aw E)。"""
    now = time.monotonic()
    if _FREE_GENERATOR_FAILURE.search(str(error or "")):
        return now - (RULE_COMPILE_RETRY_AFTER_SEC - RULE_COMPILE_TRANSIENT_RETRY_SEC)
    return now


def compile_rules(client, project_id: str, *, user_id: str | None = None, team_id: str | None = None,
                  force: bool = False,
                  dry_run: bool = False, skip_recent_failures: bool = False,
                  seen: set[tuple[str, str]] | None = None) -> dict:
    """把这个项目规则池里还没编过的规则发给 Jev 编译, 结果写进 rule_compiles。**Jev 那边怎么失败都不抛**, 回一份报告。

    池子和简报 / 代码查规则同一个: ``store.shared_memories``(confirmed、没静音、本项目 + owner 自己的 global), hard 和
    soft 都编, 方向闸不在这里过(global 规则跨项目共用, 方向是查的时候按项目定的)。每条按 rulecompile.rule_sha 算 sha,
    (规则 id, sha) 已经有一行的跳过(``force`` 时全部重编、覆盖)。超过 Jev 字段上限的不发, 记在 ``not_compilable``。

    ``user_id`` 给了就过归属闸(同其它入口), 并连带编译该写手的个人规则; 不给是运维 / 后台路径(CLI compile-rules),
    按项目 owner 取团队池子。``skip_recent_failures``: 后台用, 近 6 小时编失败过的同一版本这次不编(Jev 生成端
    没计费的 429 / 5xx 只 30 分钟, 见 _failed_at)。
    ``dry_run``: 只数要编几条, 不发; 没配 JUDGE_* / 没接 tv-map 的照样报出来(和真编同一个结局, 2026-10-20 复审)。
    ``seen``(CLI ``--all`` 用, 2026-10-20 复审): 这次运行里已经编进库(dry-run 时: 已经数过)的 (规则 id, sha), 在里面的
    当缓存命中, ``force`` 也不重发 —— owner 的 global 规则在他每个项目的池子里, 不带它 ``--all --force`` 会按项目数重编、
    重付钱, ``--all --dry-run`` 也会按项目数重复计数。这次写进库的 / dry-run 数到的会加进去; 读超时的那一批也加(Jev 多半
    还在编、照样计费, 同一次运行里不再发)。

    没编出来的(带 error 的、回包里漏掉的、Jev 一条都没编出来 / 回包不成形的那一整批)马上拆成每次最多
    RULE_COMPILE_RESEND_CHUNK 条各重发一次(2026-11-11, 见那个常量上面那段), 重发还失败的才进 ``errors``、才记失败;
    整批被挡 / 读超时不重发。``resent`` 是重发了几条, ``recovered`` 是其中又编出几条。

    报告 ``status``: up_to_date(没有要编的)/ dry_run / ok / partial(一部分没编出来)/ error(一条都没写进去)/
    not_configured / policy_blocked / timeout / unavailable / jev_failed / bad_request(judge_client 的结局, 整批没成)/
    jev_mock(Jev 回的 model 是 mock: 假结果, 一条不存, 不按规则记失败, 见 RULE_COMPILE_MOCK)。连接超时(请求没发出去)是
    unavailable, 不是 timeout: 没花钱, 不停整个进程的后台补编(judge_client.compile_rules)。
    被挡下或读超时之后后面几批不发(``not_sent`` 条, ``stopped_by`` 是哪个结局)。读超时还会让本进程的后台补编对所有项目
    停 RULE_COMPILE_TIMEOUT_HOLD_SEC(``_RULE_COMPILE_JEV``); 本函数自己不看这个停发期 —— 运维的 CLI 要能在 Jev 恢复之后直接重跑。
    """
    t0 = time.monotonic()
    out: dict = {"project_id": project_id, "status": None, "pool": 0, "cached": 0, "to_compile": 0, "compiled": 0,
                 "verdicts": {}, "errors": [], "not_compilable": [], "batches": 0, "calls": 0, "elapsed_ms": 0}
    # 这一轮没编出来的按种类各几条, 给存档指标(_note_compile_outcome): 拆小重发之后的结局。不进报告
    kinds: dict[str, int] = {}

    def _kind(kind: str, n: int = 1) -> None:
        kinds[kind] = kinds.get(kind, 0) + n

    def _done(status: str, detail: str | None = None, *, counted: bool = True) -> dict:
        out["status"] = status
        if detail:
            out["detail"] = _compile_error(detail)
        out["elapsed_ms"] = _ms_since(t0)
        if status != "dry_run":                              # 只数不发的那一趟不算一次编译的收场
            _note_compile_outcome(project_id, out, kinds, counted=counted)
        return out

    if user_id:
        project = assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    else:
        project = store.project_row(client, project_id)
        if project is None:
            raise ProjectNotFound(f"project not found: {project_id}")
    out["project_name"] = project.get("name") or ""
    owner = str(project.get("owner_id") or "") or None
    pool_user = user_id or owner
    pool_team = _effective_team(user_id, team_id) or owner if user_id else owner
    try:
        hard, soft = store.shared_memories(client, project_id, pool_user, team_id=pool_team, vectors=False)
    except Exception as exc:                                 # noqa: BLE001 — 报告里说清, 不抛
        logger.exception("compile_rules: 读规则池失败(project=%s)", project_id)
        return _done("error", f"读规则池失败: {type(exc).__name__}: {exc}", counted=False)
    items: dict[str, tuple[dict, str]] = {}
    for r in hard + soft:
        item, sha = rulecompile.compile_input(r)
        if item is None:
            out["not_compilable"].append({"memory_id": r.get("id"), "reason": sha})
        else:
            items.setdefault(item["id"], (item, sha))
    out["pool"] = len(hard) + len(soft)
    try:
        cached = store.rule_compiles_for(client, list(items))
    except Exception as exc:                                 # noqa: BLE001
        logger.exception("compile_rules: 读 rule_compiles 失败(project=%s)", project_id)
        return _done("error", f"读 rule_compiles 失败(migrations/015 跑了吗?): {type(exc).__name__}: {exc}",
                     counted=False)
    todo = [(it, sha) for mid, (it, sha) in items.items() if force or (mid, sha) not in cached]
    if seen:
        same_run = sum(1 for it, sha in todo if (it["id"], sha) in seen)
        if same_run:
            out["same_run"] = same_run                       # 这次运行里别的项目已经编过(owner 的 global 规则)
            todo = [(it, sha) for it, sha in todo if (it["id"], sha) not in seen]
    out["cached"] = len(items) - len(todo)
    if skip_recent_failures and not force:
        now = time.monotonic()
        with _RULE_COMPILE_LOCK:
            fresh = {k for k, t in _RULE_COMPILE_FAILED.items() if now - t < RULE_COMPILE_RETRY_AFTER_SEC}
        held = [(it, sha) for it, sha in todo if (it["id"], sha) in fresh]
        if held:
            out["held_after_failure"] = len(held)
            todo = [(it, sha) for it, sha in todo if (it["id"], sha) not in fresh]
    out["to_compile"] = len(todo)
    if not todo:
        return _done("up_to_date")
    if not judge_client.configured():
        return _done(judge_client.JUDGE_NOT_CONFIGURED, "JUDGE_URL / JUDGE_API_KEY 未配置, 规则编不了")
    ctx = _judge_project_context(client, project_id)
    if ctx["project"] is None:
        # 同存档判定的数据出境口径(docs/00 #7): 认不出 TV 项目号就不发规则原文。这里是 CLI / 后台, 报带补救命令的那句
        return _done(ctx["status"], ctx.get("ops_detail") or ctx["detail"])
    out["tv_project"], out["category"] = ctx["project"], ctx["category"]
    if dry_run:
        # 放在上面两道之后: dry-run 是真编之前看数的那一步, 真编会被挡的项目在这里就要报出来(2026-10-20 复审)
        if seen is not None:
            seen.update((it["id"], sha) for it, sha in todo)
        return _done("dry_run")

    def _why(error, status: str | None = None) -> str:
        """这条规则没编出来的种类。``status`` 是它所在的那次请求整批没成的结局(有的话): 原因认不出来就记 batch_<结局>。"""
        return _compile_error_kind(error, f"batch_{status}" if status else None)

    def _failed(mid: str, sha: str, error: str, status: str | None = None) -> None:
        out["errors"].append({"memory_id": mid, "error": _compile_error(error)})
        _kind(_why(error, status))
        with _RULE_COMPILE_LOCK:
            _RULE_COMPILE_FAILED[(mid, sha)] = _failed_at(error)

    def _send(part: list, resend: bool = False) -> dict:
        payload: dict = {"project": ctx["project"], "rules": [it for it, _ in part]}
        if ctx["category"]:
            payload["category"] = ctx["category"]
        # 发之前记一行: 进程在这一批回来之前退出(重新部署)的话, 日志里看得出丢了哪一批(Jev 那边照样编完、计费)
        if resend:
            logger.info("compile_rules: 拆小重发 %d 条(project=%s)", len(part), project_id)
        else:
            logger.info("compile_rules: 发一批 %d 条去 Jev 编译(project=%s, 第 %d 批, 共 %d 条要编)",
                        len(part), project_id, out["batches"] + 1, len(todo))
        with _RULE_COMPILE_LOCK:
            _RULE_COMPILE_INFLIGHT[str(project_id)] = {"rules": len(part), "since": time.monotonic()}
        try:
            res = judge_client.compile_rules(payload)
        finally:
            with _RULE_COMPILE_LOCK:
                _RULE_COMPILE_INFLIGHT.pop(str(project_id), None)
        out["batches"] += 1
        if res["judge_status"] == judge_client.JUDGE_OK and _mock_model(res["response"].get("model")):
            res = {"judge_status": RULE_COMPILE_MOCK,
                   "detail": f"Jev 回的 model 是 {res['response'].get('model')}(JUDGE_MOCK 的假结果), 一条不存; "
                             "JUDGE_URL 指的多半是测试 / 本地的 Jev"}
        return res

    def _read(part: list, resp: dict) -> tuple[list[dict], list[tuple[dict, str, str]]]:
        """一次 200 的回包 → (能存的行, 没编出来、可以再发一次的 [(规则, sha, error)])。sha 对不上的当场记失败: 是两边算法
        漂了, 再发也一样。"""
        model = resp.get("model") if isinstance(resp.get("model"), str) else None
        if isinstance(resp.get("calls"), int):
            out["calls"] += resp["calls"]
        expected = {it["id"]: (it, sha) for it, sha in part}
        got: set[str] = set()
        rows: list[dict] = []
        bad: list[tuple[dict, str, str]] = []
        for r in resp["rules"]:
            mid = r.get("id")
            if mid not in expected or mid in got:
                continue
            got.add(mid)
            it, sha = expected[mid]
            if r.get("sha") != sha:
                # 两边算法漂了: 存下去也永远按这边的 sha 命中不了, 每次都会重编 —— 不存, 报出来
                _failed(mid, sha, f"Jev 回的 sha {r.get('sha')} 和这边算的 {sha} 对不上")
            elif not rulecompile.usable(r):
                bad.append((it, sha, r.get("error") or "没编出结果"))
            else:
                rows.append({"memory_id": mid, "sha": sha, "result": r, "model": model, "compiled_at": store.iso_now()})
        bad += [(it, sha, "Jev 的回包里没有这条") for mid, (it, sha) in expected.items() if mid not in got]
        return rows, bad

    def _store(rows: list[dict]) -> bool:
        """写进 rule_compiles。写不进去回 False(记在 out["write_error"]), 调用方就停: 再编下一批也是白花钱。"""
        try:
            try:
                store.rule_compiles_upsert(client, rows)
            except Exception as exc:                         # noqa: BLE001
                # 一批最多 60 行是一条 INSERT … ON CONFLICT: 编的那几分钟里有一条规则被删了(AW 页上硬删), 外键让整条
                # 语句失败, 另外几十条已经付过钱的结果一起丢、下次还要再付一遍。先看哪几条还在, 只写还在的(2026-10-20 复审)
                alive = store.existing_memory_ids(client, [r["memory_id"] for r in rows])
                gone = [r for r in rows if r["memory_id"] not in alive]
                if not gone:
                    raise
                logger.warning("compile_rules: %d 条规则在编译期间被删, 其余 %d 条照存(project=%s): %s",
                               len(gone), len(rows) - len(gone), project_id, exc)
                for r in gone:                               # 规则没了, 不记 _RULE_COMPILE_FAILED
                    out["errors"].append({"memory_id": r["memory_id"], "error": "规则编译期间被删, 结果没存"})
                    _kind("rule_deleted")
                rows = [r for r in rows if r["memory_id"] in alive]
                store.rule_compiles_upsert(client, rows)
        except Exception as exc:                             # noqa: BLE001
            logger.exception("compile_rules: 写 rule_compiles 失败(project=%s)", project_id)
            out["write_error"] = _compile_error(f"{type(exc).__name__}: {exc}")
            now = time.monotonic()
            with _RULE_COMPILE_LOCK:                         # 后台路径不要马上又付一遍钱去编这几条
                for r in rows:
                    _RULE_COMPILE_FAILED[(r["memory_id"], r["sha"])] = now
            return False
        out["compiled"] += len(rows)
        for r in rows:
            out["verdicts"][r["result"]["verdict"]] = out["verdicts"].get(r["result"]["verdict"], 0) + 1
        if seen is not None:
            seen.update((r["memory_id"], r["sha"]) for r in rows)
        return True

    def _stop(status: str, part: list, unsent: int) -> None:
        """整批被挡 / 读超时: 后面几批一样会被挡 / 一样慢, 不发。"""
        out["not_sent"] = unsent
        out["stopped_by"] = status
        if status == judge_client.JUDGE_TIMEOUT:
            logger.warning("compile_rules: 一批 %d 条读超时(project=%s), 后面 %d 条不发; 超时的那批 Jev 多半"
                           "还在编、照样计费, 结果没人收。Jev 恢复之后再跑一次 compile-rules",
                           len(part), project_id, unsent)
            # 整个进程的后台补编一起停(见 _RULE_COMPILE_JEV); 同一次运行(CLI --all 的 seen)里这一批不再发
            with _RULE_COMPILE_LOCK:
                _RULE_COMPILE_JEV["slow_until"] = max(_RULE_COMPILE_JEV["slow_until"],
                                                      time.monotonic() + RULE_COMPILE_TIMEOUT_HOLD_SEC)
            if seen is not None:
                seen.update((it["id"], sha) for it, sha in part)

    def _batch_failed(status: str, rules: int, detail) -> None:
        out.setdefault("batch_errors", []).append({"status": status, "rules": rules, "detail": _compile_error(detail)})

    resend_started: list[float] = []

    def _resend(bad: list[tuple[dict, str, str]], unsent: int, first: str | None = None) -> bool:
        """没编出来的这几条拆成每次最多 RULE_COMPILE_RESEND_CHUNK 条, 马上各重发一次(见 RULE_COMPILE_RESEND_CHUNK 上面那段)。
        重发还失败的才记失败。``first`` = 第一次是整批没成的话那一批的结局(没轮到重发的几条按它归类)。
        回 False = 整次运行该停了(重发时整批被挡 / 读超时, 或者写不进库)。"""
        nonlocal batch_status
        if not resend_started:
            resend_started.append(time.monotonic())
        out["resent"] = out.get("resent", 0) + len(bad)
        compiled_before = out["compiled"]
        step = max(1, int(RULE_COMPILE_RESEND_CHUNK))
        still: list[tuple[str, str, str | None]] = []        # (规则 id, 归类, 这一小批的结局): 给那一行 WARNING
        carry_on = True
        for j in range(0, len(bad), step):
            chunk = bad[j:j + step]
            rest = bad[j:]
            if time.monotonic() - resend_started[0] > RULE_COMPILE_RESEND_BUDGET_SEC:
                for it, sha, err in rest:                     # 到点了: 剩下的照第一次的失败记, 下次再来
                    _failed(it["id"], sha, err, first)
                    still.append((it["id"], _why(err, first), "not_resent"))
                break
            res = _send([(it, sha) for it, sha, _ in chunk], resend=True)
            status = res["judge_status"]
            if status in _RULE_COMPILE_STOP_STATUSES:
                # 重发时撞上整批被挡 / 读超时: 同主循环, 整次运行停; 这一小批和后面没重发的照第一次的失败记
                batch_status = status
                _batch_failed(status, len(chunk), res.get("detail"))
                for it, sha, err in rest:
                    _failed(it["id"], sha, err, first)
                    still.append((it["id"], _why(err, first), status))
                _stop(status, [(it, sha) for it, sha, _ in chunk], unsent)
                carry_on = False
                break
            if status != judge_client.JUDGE_OK:              # 这一小批又整批没成(Jev 一条都没编出来回 502 之类)
                again = [(it, sha, res.get("detail")) for it, sha, _ in chunk]
                rows: list[dict] = []
            else:
                rows, again = _read([(it, sha) for it, sha, _ in chunk], res["response"])
                status = None
            for it, sha, err in again:
                _failed(it["id"], sha, err, status)
                still.append((it["id"], _why(err, status), None))
            if not _store(rows):
                for it, sha, err in bad[j + step:]:           # 库写不进去: 后面的不再发(再编也是白花钱), 照第一次的失败记
                    _failed(it["id"], sha, err, first)
                    still.append((it["id"], _why(err, first), "not_resent"))
                carry_on = False
                break
        recovered = out["compiled"] - compiled_before
        out["recovered"] = out.get("recovered", 0) + recovered
        if still:
            # 一行: 规则 id 前 8 位 + 失败的归类。不带规则原文, 也不带 Jev 的错误原文(见 _compile_error_kind)
            by_kind: dict[str, list[str]] = {}
            for mid, kind, why in still[:_RULE_COMPILE_LOG_IDS]:
                by_kind.setdefault(kind if not why else f"{kind}({why})", []).append(str(mid)[:8])
            logger.warning("compile_rules: 拆小重发 %d 条, 编出 %d 条, 还有 %d 条没编出来(project=%s): %s%s",
                           len(bad), recovered, len(still), project_id,
                           "; ".join(f"{k}: {', '.join(v)}" for k, v in by_kind.items()),
                           f" …等 {len(still)} 条" if len(still) > _RULE_COMPILE_LOG_IDS else "")
        elif carry_on:
            logger.info("compile_rules: 拆小重发 %d 条, 都编出来了(project=%s)", len(bad), project_id)
        return carry_on

    batch_status = None
    size = max(1, int(config.RULE_COMPILE_BATCH))
    for i in range(0, len(todo), size):
        part = todo[i:i + size]
        unsent = len(todo) - i - len(part)
        res = _send(part)
        if res["judge_status"] != judge_client.JUDGE_OK:
            batch_status = res["judge_status"]
            _batch_failed(batch_status, len(part), res.get("detail"))
            if batch_status in _RULE_COMPILE_STOP_STATUSES:
                if batch_status not in _RULE_COMPILE_HOLD_STATUSES:
                    # 读超时按规则记失败(Jev 多半还在编、照样计费)。整批被挡(出境口径 / 没接 tv-map / judge 不可用 /
                    # 请求形状)是项目的事, 后台的项目级 hold 已经管了; 按规则记的话, owner 的 global 规则在别的项目
                    # (比如他不是处方药的项目)里也会被扣 6 小时不编(2026-10-20 复审)
                    now = _failed_at(res.get("detail"))
                    with _RULE_COMPILE_LOCK:
                        for it, sha in part:
                            _RULE_COMPILE_FAILED[(it["id"], sha)] = now
                _kind(f"batch_{batch_status}", len(part))     # 这一批不重发: 按整批的结局记条数
                _stop(batch_status, part, unsent)
                break
            # Jev 失败 / 出错(答了、一条都没编出来): 可能是这批里某一条的事, 拆小重发一次, 重发还失败的才按规则记失败。
            # 502 是 Jev 生成端过载(没计费)的只扣 RULE_COMPILE_TRANSIENT_RETRY_SEC(见 _failed_at; 独立复审 on aw E)
            bad, first = [(it, sha, res.get("detail")) for it, sha in part], batch_status
        else:
            rows, bad = _read(part, res["response"])
            first = None
            if not _store(rows):
                for it, sha, err in bad:                     # 库写不进去就停, 这几条不重发, 照这一次的失败记
                    _failed(it["id"], sha, err)
                break
        if bad and not _resend(bad, unsent, first):
            break
    if out.get("write_error"):
        return _done("error", "编出来了但写不进 rule_compiles(migrations/015 跑了吗?): " + out["write_error"])
    if out["compiled"] == 0 and batch_status:
        return _done(batch_status, out["batch_errors"][-1]["detail"])
    # 整批没成之后拆小重发的: 重发还没编出来的每条都在 errors 里, 都编出来了就是 ok(batch_errors 留着, 记的是第一次)
    if out["errors"] or out.get("stopped_by"):
        return _done("partial" if out["compiled"] else "error")
    return _done("ok")


RULE_COMPILE_MAX_TOTAL_ROUNDS = 20          # 多写手并发入队时单次后台线程的总轮次硬上限


def _kick_rule_compile(client, project_id: str, *, reason: str, bypass_cooldown: bool = False,
                       user_id: str | None = None, team_id: str | None = None) -> str:
    """有没编的规则就在后台补编, **调用方不等**。返回这次做了什么(给日志、测试和 check_rules 的措辞看): started /
    queued / running / cooldown / held / jev_slow / off / error。绝不抛 —— 它挂在 open_project / record_rule / check_rules
    的尾巴上, 是增强项。

    每个项目同时最多一个线程(进程内锁); 线程跑完之后 RULE_COMPILE_COOLDOWN_SEC 之内同一调用者再触发不起新线程, 免得每次
    open_project 都去查一遍(按调用者记冷却, 避免写手 A 刚跑完把写手 B 的首次补编挡住)。``bypass_cooldown``(record_rule 用):
    刚记下的规则要尽快编, 不等冷却; 正在编的话把该调用者排进 ``pending_callers`` 去重队列, 线程跑完当前轮后依次处理每位
    排队写手的规则池(避免多写手同时记个人规则时后一位覆盖前一位)。不管从哪儿触发, 编的都是该池子里还没编的, 已经编过的不花钱。
    本进程里任何一次编译读超时之后的停发期里(``_RULE_COMPILE_JEV``)一律不起, 回 jev_slow —— ``bypass_cooldown`` 也一样。
    """
    try:
        if not (config.RULE_COMPILE_AUTO and judge_client.configured()):
            return "off"
        pid = str(project_id)
        caller_key = (user_id, team_id)
        now = time.monotonic()
        with _RULE_COMPILE_LOCK:
            if now < _RULE_COMPILE_JEV["slow_until"]:
                return RULE_COMPILE_JEV_SLOW
            st = _RULE_COMPILE_STATE.setdefault(pid, {"running": False, "again": False, "last": None,
                                                     "last_by_caller": {}, "pending_callers": [],
                                                     "hold_until": 0.0, "last_status": None})
            last_by_caller = st.setdefault("last_by_caller", {})
            pending = st.setdefault("pending_callers", [])
            if st["running"]:
                if bypass_cooldown:
                    st["again"] = True
                    if caller_key not in pending:
                        pending.append(caller_key)
                    return "queued"
                return "running"
            if not bypass_cooldown:
                if now < st["hold_until"]:
                    return "held"
                caller_last = st["last"] if user_id is None else last_by_caller.get(caller_key)
                if caller_last is not None and st["last"] is not None:
                    caller_last = min(caller_last, st["last"])
                if caller_last is not None and now - caller_last < RULE_COMPILE_COOLDOWN_SEC:
                    return "cooldown"
            st.update(running=True, again=False, last=now)
            pending.clear()
        try:
            threading.Thread(target=_rule_compile_worker, args=(client, pid, reason, user_id, team_id),
                             name=f"rule-compile-{pid[:8]}", daemon=True).start()
        except Exception:
            with _RULE_COMPILE_LOCK:
                st["running"] = False
            raise
        return "started"
    except Exception:                                        # noqa: BLE001 — 增强项, 绝不冒泡
        logger.warning("后台补编没起来(project=%s, reason=%s)", project_id, reason, exc_info=True)
        return "error"


def _rule_compile_worker(client, project_id: str, reason: str,
                         user_id: str | None = None, team_id: str | None = None) -> None:
    """后台线程本体: 编到没有新触发为止(单调用者最多 RULE_COMPILE_MAX_ROUNDS 轮, 多写手并发排队总计最多
    RULE_COMPILE_MAX_TOTAL_ROUNDS 轮), 每轮先排 _RULE_COMPILE_SLOTS 的队。任何异常只记日志。

    整批被挡下(或停在某种 hold 结局上)停 RULE_COMPILE_HOLD_SEC, 读超时停 RULE_COMPILE_TIMEOUT_HOLD_SEC; 这一轮的结局记进
    ``last_status``, check_rules 拿它说清「为什么还没有编译结果」。拿到槽位之后先看进程级的停发期(``_RULE_COMPILE_JEV``):
    排在前面的项目刚读超时的话这一轮不发, 记 jev_slow(2026-10-20 第二轮复审: 原来 hold 只记在超时的那个项目上, 排着队的
    项目拿到槽位就发, 一个接一个读超时)。"""
    rounds = 0
    rounds_by_caller: dict[tuple[str | None, str | None], int] = {}
    cur_user, cur_team = user_id, team_id
    try:
        while True:
            rounds += 1
            cur_key = (cur_user, cur_team)
            rounds_by_caller[cur_key] = rounds_by_caller.get(cur_key, 0) + 1
            hold = 0.0
            status = None
            try:
                compile_kw: dict = {"skip_recent_failures": True}
                if cur_user:
                    compile_kw["user_id"] = cur_user
                    if cur_team:
                        compile_kw["team_id"] = cur_team
                with _RULE_COMPILE_SLOTS:
                    rep = None if _jev_slow_now() else compile_rules(client, project_id, **compile_kw)
                if rep is None:
                    status = RULE_COMPILE_JEV_SLOW
                    logger.info("rule compile (project=%s, reason=%s, round=%d): 本进程刚有一批编译读超时, 停发期内"
                                "这一轮不发", project_id, reason, rounds)
                else:
                    status = rep.get("status")
                    stop = rep.get("stopped_by")
                    if status in _RULE_COMPILE_HOLD_STATUSES or stop in _RULE_COMPILE_HOLD_STATUSES:
                        hold = RULE_COMPILE_HOLD_SEC
                        status = status if status in _RULE_COMPILE_HOLD_STATUSES else stop
                    elif judge_client.JUDGE_TIMEOUT in (status, stop):
                        hold = RULE_COMPILE_TIMEOUT_HOLD_SEC
                        status = judge_client.JUDGE_TIMEOUT
                    logger.info("rule compile (project=%s, reason=%s, round=%d): status=%s pool=%s cached=%s "
                                "compiled=%s errors=%s elapsed_ms=%s", project_id, reason, rounds, rep.get("status"),
                                rep.get("pool"), rep.get("cached"), rep.get("compiled"), len(rep.get("errors") or []),
                                rep.get("elapsed_ms"))
            except Exception:                                # noqa: BLE001
                status = "error"
                logger.exception("后台补编失败(project=%s, reason=%s)", project_id, reason)
            with _RULE_COMPILE_LOCK:
                st = _RULE_COMPILE_STATE.setdefault(project_id, {"running": True, "again": False, "last": None,
                                                                 "last_by_caller": {}, "pending_callers": [],
                                                                 "hold_until": 0.0, "last_status": None})
                now = time.monotonic()
                st["last_status"] = status
                st.setdefault("last_by_caller", {})[cur_key] = now
                if hold:
                    st["hold_until"] = now + hold
                    st["hold_status"] = status
                elif status in ("ok", "partial"):
                    # 这一轮真编成了(record_rule 不等 hold): Jev 好了, 项目的 hold 清掉(独立复审 on aw E: 原来只在 hold 时设、
                    # 从不清, Jev 恢复后改过的规则照样被扣到 hold 到期, check_rules 还说「上次整批没编成(ok)」)。
                    # up_to_date / error 不算: 没发、或者是库的事, 说明不了被挡的那件事好了
                    st["hold_until"] = 0.0
                pending = st.setdefault("pending_callers", [])
                nxt = None
                if status != RULE_COMPILE_JEV_SLOW and rounds < RULE_COMPILE_MAX_TOTAL_ROUNDS:
                    while pending:
                        cand = pending.pop(0)
                        if rounds_by_caller.get(cand, 0) < RULE_COMPILE_MAX_ROUNDS:
                            nxt = cand
                            break
                    if nxt is None and st.get("again") and rounds_by_caller.get(cur_key, 0) < RULE_COMPILE_MAX_ROUNDS:
                        nxt = cur_key
                if nxt is not None:
                    st["again"] = bool(pending)
                    cur_user, cur_team = nxt
                    continue
                pending.clear()
                st.update(running=False, again=False, last=now)
                return
    finally:
        with _RULE_COMPILE_LOCK:
            st = _RULE_COMPILE_STATE.get(project_id)
            if st is not None and st.get("running"):
                st.setdefault("pending_callers", []).clear()
                st.update(running=False, again=False, last=time.monotonic())


CHECK_RULES_MAX_VERSIONS = 20
CHECK_RULES_WORKERS = 4
# 每篇列几条(D-232 W2 降噪): 必须改全列零截断; 建议改按重要度排 Top CHECK_RULES_SOFT_CAP_PER_DRAFT 条(只收代码确定性
# 命中或 Jev 把握 p >= 0.82 的高把握项), 低置信(0.70 <= p < 0.82)与超出 Top 3 的次要软建议不再逐篇刷屏, 只进后台统计
# summary.folded_low_priority。
CHECK_RULES_SOFT_CAP_PER_DRAFT = 3
# 高把握线只在 rulecompile 定一处(同一条软规则挑代表也用它), 调阈值时两边不会悄悄分叉(D-235)
CHECK_RULES_SOFT_SURE_P = rulecompile.SUGGEST_SURE_P
CHECK_RULES_BATCH_FOCUS_MAX = 5
CHECK_RULES_MAX_UNSURE = 5                  # rules.partial_rules 最多列几条
# 拿不准 / 没判出来的不再逐篇列(2026-11-11, 审计 F1 / JP-6): 11-11 线上一篇平均 5.0 条拿不准(四分之三偏向守住)、2.9 道
# 没判出来, 都是不用改的, 10 篇的回包一万两三千字里大半是它们。每篇只留条数(counts), 整次在最外层的 unsure_rules 里列
# 偏向没守住的那几条规则, 最多这么多条。代价: 回包里看不出是哪一篇拿不准。
CHECK_RULES_MAX_UNSURE_RULES = 3
_CHECK_RULES_TITLE_CHARS = 40
_CHECK_RULES_UNCOVERED_CHARS = 80
CHECK_RULES_NOTE = ("规则检查只是建议, 不拦交付, 存档已经成功了。必须改 = 硬约束没守住(照着改, 改完那几篇带 "
                    "replaces_version_id 先过 check_drafts、再用 score_drafts 存一次); 建议改 = 软规则, 告诉用户, 改不改"
                    "由用户定; 拿不准 = Jev 判不准, 每篇只报条数(counts.unsure), 偏向没守住的那几条规则列在最外层的 unsure_rules "
                    "(最多 3 条, 硬约束的全列), 不用改, 也不用跟用户报数(其中硬约束偏向没守住的才提一句), 只是不能说规则全守住。judge_status 不是 ok 的那几篇是没判完, 不能说它们"
                    "守住了规则; judge_status 是 ok 的篇里, counts.unjudged 数到的那几道规则题也没判出来, 同样不能说守住了。")


# 规则编译结果读不出来(多半是 migrations/015 没跑)时的 next_step。不拦交付、不让重试: 同一个库再调一次还是读不出来
CHECK_RULES_UNREADABLE_STEP = ("这次规则检查没查成, 已记下; 不能说规则守住了, 但存档已经成功, 交付照常, "
                               "不用重试, 不用你做什么。")


class RuleCheckInputError(ValueError):
    """check_rules 的参数不对(不是列表 / 空的 / 有空值)。工具层映成 400。"""


def _check_rules_ids(version_ids) -> tuple[list[str], list[str]]:
    """(这次查的, 留到下一次的)。去重之后前 CHECK_RULES_MAX_VERSIONS 个这次查, 其余原样还回去(``remaining_version_ids``)。

    2026-10-20 第二轮复审: 原来超过上限直接报错。score_drafts 一批不限篇数(22 篇的批次出现过), 协议 5a 让写手把
    check_rules_version_ids 原样传、报错就说「这次规则没查成」—— 超过 20 篇的批次整批都没查。上限还在(一次的篇数都挤在
    同一个 JUDGE_DRAFT_TOOL_TIMEOUT_SEC 的截止里), 只是不再拒, 改成分次。"""
    if not isinstance(version_ids, list) or not version_ids:
        raise RuleCheckInputError("version_ids 要是非空列表: score_drafts 返回的 check_rules_version_ids 原样传")
    if any(not isinstance(v, str) or not v.strip() for v in version_ids):
        raise RuleCheckInputError("version_ids 里每一项都要是非空字符串")
    ids = list(dict.fromkeys(v.strip() for v in version_ids))
    return ids[:CHECK_RULES_MAX_VERSIONS], ids[CHECK_RULES_MAX_VERSIONS:]


def _check_rules_remaining_step(rest: list[str]) -> str:
    return (f" 还有 {len(rest)} 篇这次没查(一次最多查 {CHECK_RULES_MAX_VERSIONS} 篇): 接着再调一次 check_rules, version_ids "
            "传这次返回的 remaining_version_ids(tactic 照这次带), 几次的结果合起来告诉用户。")


_KICK_COMPILING = frozenset({"started", "queued", "running"})


def _ledger_write_failed(resp: dict) -> bool:
    """check_rules 发的是 write=true: 回包的 ``written`` 不是整数、或者带着 ``write_error``, 就是答案没(全)落进 TV 账本
    (Jev ``_write_or_report``: 账本写失败照样回 200, 判出来的答案照样给)。写手这边的结论不受影响, 少的是以后拿来校准
    的那几行 —— 原来一个字都不看, 影子期要攒的数据次次丢了也没人知道(2026-10-20 第三轮复审)。"""
    written = resp.get("written")
    return bool(resp.get("write_error")) or not isinstance(written, int) or isinstance(written, bool)


def _uncompiled_reason(client, project_id: str, missing: list[tuple[str, str]], kick: str) -> tuple[str, str, int]:
    """没有编译结果的那几条规则, 为什么没有: (原因码, 给写手的一句, 其中上次编失败的条数)。

    10-20 复审: 原来一律说「还在后台编译」, 可没接 tv-map / 没配 Jev / 后台补编关着 / 一编就失败的规则**永远**编不出来,
    写手每批都照着说一遍「在编」。所以先认得出来的说清楚, 只有真的起了线程 / 正在编的才说「后台在编」。
    tv-map 多查一次库(只在有没编的规则时), 不靠后台线程的上一轮结局: 部署后第一次调就要说对。"""
    now = time.monotonic()
    with _RULE_COMPILE_LOCK:
        failed = sum(1 for k in missing
                     if k in _RULE_COMPILE_FAILED and now - _RULE_COMPILE_FAILED[k] < RULE_COMPILE_RETRY_AFTER_SEC)
        st = _RULE_COMPILE_STATE.get(str(project_id)) or {}
        # held 时说的是**起 hold 的那一轮**的结局: 之后又有一轮(record_rule 不等 hold)把 last_status 盖成别的, 照它说就成了
        # 「上次整批没编成(ok)」(独立复审 on aw E)
        last = (st.get("hold_status") or st.get("last_status")) if kick == "held" else st.get("last_status")
        slow = now < _RULE_COMPILE_JEV["slow_until"]
    # 第二个值原样进 check_rules 的 next_step(念给写手的, 2026-10-30 发布收尾): 只说"为什么这次查不了、不用做什么",
    # 要配什么、跑什么命令只进日志 —— 原来写着「要运维配 JUDGE_URL」「要运维 tv-map add」, 写手每批都听一遍。
    if not judge_client.configured():
        logger.warning("check_rules: 规则没有编译结果、也编不了 —— Jev 没配置, 要配 JUDGE_URL / JUDGE_API_KEY "
                       "(project=%s)", project_id)
        return "judge_not_configured", "Jev 没配置, 规则编不了, 这次查不了, 已记下", failed
    try:
        mapped = any(m.get("tv_project_id") for m in store.tv_projects_of(client, project_id))
    except Exception:                                        # noqa: BLE001 — 查不了就不下这个结论
        logger.warning("check_rules: 查 tv_project_map 失败(project=%s)", project_id, exc_info=True)
        mapped = True
    if not mapped:
        logger.warning("check_rules: 项目 %s 没接 tv_project_map, 规则编不了 —— 补救: python -m deskcore.cli tv-map add "
                       "--tv-project <TV 项目号> --project %s", project_id, project_id)
        return "no_tv_map", "这个项目还没接上规则编译, 这次查不了, 已记下", failed
    if kick == "off":
        logger.warning("check_rules: 项目 %s 有没编的规则, 但后台补编关着(RULE_COMPILE_AUTO) —— 跑 "
                       "python -m deskcore.cli compile-rules --project %s", project_id, project_id)
        return "auto_off", "后台补编关着, 规则还没编好, 这次查不了, 已记下", failed
    if kick == "held" and last == judge_client.JUDGE_POLICY_BLOCKED:
        return "policy_blocked", "规则发去编译时被出境口径挡下, 编不了", failed
    if kick == "held" and last == RULE_COMPILE_MOCK:
        logger.warning("check_rules: 规则编译接到的是测试用的 Jev(model 是 mock, 结果没存) —— 查 JUDGE_URL "
                       "(project=%s)", project_id)
        return RULE_COMPILE_MOCK, "规则编译这次没接到正式的编译服务, 编出来的没存, 已记下", failed
    # 本进程里任何一个项目的编译读超时之后, 停发期内哪个项目都不发(_RULE_COMPILE_JEV), 不只是超时的那个
    if kick == RULE_COMPILE_JEV_SLOW or slow or (kick == "held" and last == judge_client.JUDGE_TIMEOUT):
        return RULE_COMPILE_JEV_SLOW, "最近一次编译 Jev 超时, 过一阵后台再试", failed
    if kick == "held":
        if not last:
            logger.warning("check_rules: 项目 %s 上次整批没编成, 结局没记下来(见编译线程的日志)", project_id)
        return "held", f"上次整批没编成({last or '原因已记下'}), 过一阵后台再试", failed
    if missing and failed == len(missing):
        return "compile_failed", "上次编失败了, 稍后后台自动重试", failed
    tail = f"; 其中 {failed} 条上次编失败了, 稍后自动重试" if failed else ""
    if kick in _KICK_COMPILING:
        return "compiling", "后台在编" + tail, failed
    return "pending", "稍后后台会再编" + tail, failed


def _never_checked_tip(not_compilable: int, code_refused: int) -> str:
    """编不了(原文超过 Jev 的字段上限之类, 永远不发)/ 编出来的代码检查不安全或形状不对(永远不跑)的规则: 一句话。"""
    n = not_compilable + code_refused
    if not n:
        return ""
    why = "; ".join(([f"{not_compilable} 条编不了: 原文超过 Jev 的上限之类"] if not_compilable else [])
                    + ([f"{code_refused} 条编出来的检查不安全或形状不对, 没跑"] if code_refused else []))
    return f"有 {n} 条规则这次查不了({why}), 不能说它们守住了。"


def _withdrawn_tip(n: int) -> str:
    """写手撤掉了代码检查、Jev 又只编成了代码检查(没有规则题)的规则: 这次什么都没查它(独立复审 on aw E)。"""
    return f"有 {n} 条规则撤掉了代码检查, Jev 又只编成了代码检查(没有规则题), 这次没查, 不能说它们守住了。"


def _questions_unchecked_tip(n: int) -> str:
    return (f"有 {n} 条规则的缓存题目形状不对或题号重复, 部分题目没查(见 rules.questions_unchecked_rules), "
            "不能说整条规则守住了; 已记下, 不用你做什么。")


def _check_rules_next_step(summary: dict, uncompiled: int, uncompiled_why: str = "",
                           code_unavailable: int = 0, not_compilable: int = 0, code_refused: int = 0,
                           partial: int = 0, code_withdrawn: int = 0, questions_unchecked: int = 0,
                           unsure_rules: int = 0, unsure_hard: int = 0) -> str:
    tips = []
    if summary.get("must_fix"):
        tips.append("「必须改」的照 what / evidence 改完(参考分查出合规问题的那几篇也在这一轮一起改), 那几篇带 replaces_version_id "
                    "先过 check_drafts、再用 score_drafts 存一次(会重新打分), 交付时一句话说清改了哪里; 改一轮就够, 不用再调 check_rules。")
    # 只看列出来的建议改(summary.listed_suggest, 有折叠才带; 没带就是全列了): 全被折叠(都是低把握)时一条都没列,
    # 叫模型「告诉用户」它拿不出是哪一条; 但折叠的也不能说成守住了(D-235)
    listed_suggest = summary.get("listed_suggest", summary.get("suggest"))
    if listed_suggest:
        tips.append("「建议改」的告诉用户, 改不改由用户定。")
    elif summary.get("folded_low_priority"):
        tips.append(f"另有 {summary['folded_low_priority']} 条把握不高的建议改没逐篇列出来: 不用改, 也不用跟用户报这个数, "
                    "只是不能说规则全守住。")
    if summary.get("unsure"):
        # 一句话带上数(2026-11-11): 拿不准的不逐篇列了, 模型只要知道有多少处。
        # 2026-11-13(owner): 线上模型照「提一句」把「18 处拿不准、20 道没判出来」原样念给写手, 写手拿这个数什么也做不了。
        # 改成不用报数; 只有硬约束偏向没守住的(unsure_hard, 列在 unsure_rules 里)才跟用户提一句。照旧不许说成守住了。
        across = f"(涉及 {unsure_rules} 条规则)" if unsure_rules else ""
        if unsure_hard:
            tips.append(f"有 {summary['unsure']} 处「拿不准」{across}, 其中 {unsure_hard} 条硬约束偏向没守住(见 unsure_rules): "
                        "这几条跟用户提一句, 其余的不用报数, 都不用改。")
        else:
            tips.append(f"有 {summary['unsure']} 处「拿不准」{across}: 不用改, 也不用跟用户报这个数, 用户问起再说; "
                        "只是不能说规则全守住。")
    if summary.get("not_finished"):
        tips.append(f"有 {summary['not_finished']} 篇的规则题这次没判完, 不能说它们守住了规则; 不用重试。")
    if summary.get("empty_body"):
        # 空正文那篇不发 Jev, 标题上的题、「正文要带…」的题都没判: 不算没判完, 但也不能算守住了(独立复审 on aw E)
        tips.append(f"有 {summary['empty_body']} 篇正文是空的, 规则题没判, 不能说它们守住了规则。")
    # 没判出来的分两种说(2026-11-11, 审计 S5 / JP-4): evidence_not_found 是 Jev 答了「有问题」却指不出是哪一句(线上
    # 没判出来的全是这一种), 没有一句可改, 也不是回包缺了什么; 原来和缺题混成一句「没判出来…不用重试」。数还是都在
    # summary.unjudged / counts.unjudged 里(协议 5a 认的是它), 两种都不说成守住了。
    unlocated = int(summary.get("evidence_not_found") or 0)
    if unlocated:
        tips.append(f"另有 {unlocated} 道规则题 Jev 怀疑有问题、但指不出是哪一句: 不算没守住(也不说成守住了), 不用改, 也不用跟用户说。")
    if int(summary.get("unjudged") or 0) - unlocated > 0:
        tips.append(f"另有 {summary['unjudged'] - unlocated} 道规则题这次没判出来(Jev 回包缺题或判不了), 那几条不能说守住了; 不用重试。")
    if uncompiled:
        tips.append(f"还有 {uncompiled} 条规则还没有编译结果({uncompiled_why}), 这次没查; 不用等, 下一批再说。")
    if code_unavailable:
        tips.append(f"有 {code_unavailable} 条规则要看话题 / 评论, 这两样不随稿子存, check_rules 查不了, 不能说它们守住了。")
    if not_compilable or code_refused:
        tips.append(_never_checked_tip(not_compilable, code_refused))
    if partial:
        tips.append(f"有 {partial} 条规则只查了一部分(Jev 编译时没全装进去, 或者有一部分要看话题 / 评论; 没查的那部分写在 "
                    "rules.partial_rules 的 uncovered 里), 不能说它们整条守住了。")
    if code_withdrawn:
        tips.append(_withdrawn_tip(code_withdrawn))
    if questions_unchecked:
        tips.append(_questions_unchecked_tip(questions_unchecked))
    if summary.get("code_unchecked"):
        # 「同一篇里已经列在 violations 的照改」: 正则先在标题上命中、再在正文上超时时, 同一条同一篇既是「必须改」又在
        # code_unchecked 里, 只说「不是违规」写手会当成连那条命中一起撤了(同 score_drafts 的 rule_checks_unchecked; 独立复审 on aw E)
        tips.append(f"有 {summary['code_unchecked']} 处(篇 × 条)代码检查这次没查完(正则没在时限内跑完, 或者限时的引擎跑不了它; "
                    "见每篇的 code_unchecked): 没查完的那部分不是违规, 也不能说那几条守住了; 同一篇里已经列在 violations 的照改; "
                    "severity 是 hard 的照规则原文(rule)自己核; 不用重试。")
    if not tips:
        # 只有上面每一项都是 0 才说这句(2026-10-20 复审: 没判出来的题、没编的规则、查不了的话题规则都不算守住;
        # 第二轮: 编不了的、编出来的检查不安全没跑的也不算; 第三轮: 只查了一部分的(coverage=partial)也不算;
        # 独立复审 on aw E: 撤掉代码检查又没有题的、空正文没判题的、where 里话题 / 评论那半没查的也不算)
        tips.append("这次查的规则都守住了。")
    return " ".join(tips) + " 都只是建议, 不拦交付。"


def _delivered_text(template: dict | None, version: dict) -> dict:
    """库里的一版 → ``{"title", "body", "tags"}``。``title`` / ``body`` 是 delivery.assemble 拼进 delivery.text 的那一份
    (表格的单元格转义除外), 一字不差; ``tags`` **只是下限**, 见下。

    版本行存的是写手传的原稿(带着末尾那行 #话题 的也原样存)。标题正文先照 assemble 去首尾空白、换行统一成 \\n, 再过
    ``_as_delivered``(score_drafts 的 rule_checks 同一处): 模板管话题时正文摘掉末尾话题(``delivery.delivered_post``);
    拿原稿去判, 只在话题行里的词会被判成「正文里有」, 必须带的话术也能靠被摘走的那行混过去。
    没有模板时正文就是原稿, ``tags`` 是 None(rulecheck._parts 照正文里的 #话题 拼, 同 score_drafts); 模板不管话题时正文也是
    原稿, ``tags`` 是正文里的 #话题(delivery.delivered_draft)。
    ``tags``(模板管话题时)是拿版本行能拼出来的那一行: 末尾被摘走的话题 + 模板的固定 / 条件话题。写手单独传的 ``tags``
    没存(2026-10-20 第三轮复审): 写手传了 tags 的那篇, 交付稿的话题行按写手传的拼, 和这里**对不上**; 只有写手没传 tags 时
    才和 delivery.text 的话题行一样。评论版本行里没有, rulecheck._parts 走 delivery.comment_list 拿到的永远是空的。所以编出来的
    code 里只看话题 / 评论的照旧不跑(rulecompile.UNSTORED_PARTS), 这里的 ``tags`` 实际上没有检查会读。"""
    title = str(version.get("title") or "").strip()
    body = str(version.get("body") or "").replace("\r\n", "\n").strip()
    (post,), tags = _as_delivered(template, [{"title": title, "body": body}])
    return {"title": title, "body": post["body"], "tags": tags[0] if tags is not None else None}


# 贴型分组(2026-11-03): 带方向的规则只认「产品向 / 流量向 / 精品向那一族」, 同一族的贴型(流量贴 / 提问贴)问的是同一组规则
_GROUP_LAYER = {"产品向": "P", "流量向": "T", "精品向": "J"}


def _layer_group(layer: str | None) -> str | None:
    """贴型代号 → 它那一组(产品向 / 流量向 / 精品向); 没标回 None(按这场的方向闸, 同原来)。"""
    return vocab.LAYER_DIRECTION.get(layer or "")


def _version_layers(client, project_id: str, version_ids: list[str]) -> dict[str, str]:
    """{version_id: 贴型代号}(store.version_layers: 台账里销给它的那张卡, 或者同一篇稿子别的版本销的那张; 都没有才按指纹行
    记的 angle_key 找那张卡)。读不到当都没标。"""
    try:
        got = store.version_layers(client, project_id, version_ids)
    except Exception:                                   # noqa: BLE001 — 读数本不抛, 再兜一层
        logger.warning("check_rules: 查稿子的贴型失败(project=%s), 照原来的方向闸查", project_id, exc_info=True)
        got = None
    return got or {}


CHECK_RULES_BATCH_FOCUS_NOTE = (
    "多篇都犯了的建议在 batch_focus_suggestions 里(按命中篇数排): 同一组共犯建议合并向写手汇报一次(最多提最关键的 3～5 条), "
    "禁止把同一条软建议逐篇重复念 10 遍。")


def _soft_violation_rank(entry: dict, rule_rows: dict, now: datetime) -> tuple[tuple, bool]:
    """D-232 W2: 一条软违规的重要度 ``(is_code_hit, layer == team, confidence_p, recent_30d_weight, frequency)``,
    以及它算不算高把握可列出的(代码确定性命中, 或 Jev 判定把握 p >= CHECK_RULES_SOFT_SURE_P)。

    规则行来自 store.shared_memories, 那边只选了 created_at / frequency(没有 updated_at / use_count, 也不为排序加列):
    「近 30 天」实际按建规则的时间算, 次数按 frequency; 下面先读 updated_at / use_count 只是那两列哪天带上了才用得到。"""
    rid = str(entry.get("rule_id"))
    rule = rule_rows.get(rid) or {}
    is_code = 1 if entry.get("source") == "code" else 0
    team = 1 if store.row_layer(rule) == "team" else 0
    p = entry.get("p")
    if is_code:
        conf = 1.0
    elif isinstance(p, (int, float)) and not isinstance(p, bool):
        conf = float(p)
    else:
        conf = 0.0
    recent = 0
    raw_ts = rule.get("updated_at") or rule.get("created_at")
    try:
        ts = db.parse_ts(raw_ts) if isinstance(raw_ts, str) and raw_ts.strip() else None
        if ts is not None:
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            recent = 1 if (now - ts).total_seconds() <= 30 * 86400 else 0
    except Exception:                                   # noqa: BLE001 — 只是排序权重
        recent = 0
    raw_use = rule.get("use_count", rule.get("frequency", 0))
    use_count = int(raw_use) if isinstance(raw_use, (int, float)) and not isinstance(raw_use, bool) else 0
    eligible = bool(is_code) or conf >= CHECK_RULES_SOFT_SURE_P
    return (is_code, team, conf, recent, use_count), eligible


def check_rules(client, project_id: str, version_ids: list[str], *, user_id: str | None = None,
                team_id: str | None = None,
                tactic: str = "", _deadline: float | None = None) -> dict:
    """写完存过档之后, 按编译好的规则逐篇查(D-121)。只作建议, 不拦任何东西, 不改库里的稿子。

    1. 归属: 项目过 assert_project_access; version_ids 只认本项目的(store.versions_in_project, 同存档判定核自带
       version_id 的那条 inner join), 别的项目的 / 不存在的 / 不是 UUID 的记进 ``excluded``, 不查、不发;
       查的是交付出去的那一份(``_delivered_text``: 模板管话题时正文摘掉末尾那行话题), Jev 判的和代码查的都是它;
    2. 池子: 同简报 —— shared_memories(本项目 + 调用者自己的 global), soft 过方向闸(filter_by_applicability, 按项目名
       + 写手原样传回来的 ``tactic`` 判, 同简报和 score_drafts 的代码查规则); 每条按 sha 找 rule_compiles 里的编译结果,
       找不到的数进 ``uncompiled_rules`` 并说清为什么没有(_uncompiled_reason), 触发后台补编;
    3. 规则题: 编出来的 questions 拼成内联项目题库, 每篇单独发一次 /judge_draft(banks=[]、不判段、write=true、
       run_tag=shadow-rules), 最多 4 路并行, 整次共用 JUDGE_DRAFT_TOOL_TIMEOUT_SEC(默认 18 秒)的截止 —— 到点没回来的
       记「没判完」, 绝不算守住; 回来了但一道题都没判出来的(回包没有 desk_rules / 每题都带 invalid_reason)同样记没判完,
       判出了一部分的, 没判出来的题数进 ``counts.unjudged`` / ``summary.unjudged``(2026-10-20 复审)。只问评论 / 话题的题
       不发(rulecompile.unseen_questions; 版本行里没存这两样): 题全是这种的规则数进 ``rules.code_unavailable``, 有一部分是的
       数进 ``rules.partial``(2026-11-11);
    4. 代码查: 编出来的 code 交给 rulecheck, 只跑没有人手设过 check 的规则(人设的 score_drafts 已经查过); 只看话题 /
       评论的不跑(版本行里没存这两样), 数进 ``rules.code_unavailable``; 不安全 / 形状不对没跑的数进 ``rules.code_refused``,
       不算进 ``rules.by_code``。编不了的(原文超过 Jev 的字段上限之类)数进 ``rules.not_compilable``。这三种和没编译结果的
       一样, next_step 不会说它们守住了(2026-10-20 第二轮复审)。人设过 check 的数进 ``rules.by_score_drafts``; 写手撤掉了
       代码检查、又没有规则题的数进 ``rules.code_withdrawn``(这次没查, 不说守住了); where 里混着话题 / 评论、只跑了标题 /
       正文那一半的数进 ``rules.partial``(独立复审 on aw E)。

    ``version_ids`` 一次查前 CHECK_RULES_MAX_VERSIONS 个(去重之后), 多出来的原样放进 ``remaining_version_ids``、next_step
    让再调一次(2026-10-20 第二轮复审: score_drafts 一批不限篇数, 原来超过上限整次报错, 写手照协议说规则没查成)。

    回包只逐条列要动手的(2026-11-11): 每篇 ``violations``(Jev 判的同一条规则一篇只留一条、硬约束只并指着同一句依据的,
    rulecompile.one_per_rule; 代码查的另列)和 ``counts``;
    拿不准 / 没判出来的每篇只有条数, 偏向没守住的拿不准按规则汇成最外层的 ``unsure_rules``(最多
    CHECK_RULES_MAX_UNSURE_RULES 条)。_recheck_digest 读的 ``counts`` / ``summary`` / ``violations[].rule_id`` 都还在。

    5. 封面文案(2026-12-02, §3.48): 走到真查的那一步时, 从每版所在 batch 记的那一份里读 ``cover_text``(_version_covers):
       读到了, 代码检查顺带查它(同 score_drafts 的 rule_checks), next_step 末尾多一句 COVER_NOT_JUDGED_NEXT_STEP; Jev 的规则题
       照旧只发标题和正文。读不了只记日志, 回包一个字不变。后台的改稿复查(_revision_rule_recheck)另收一份数: 读到几篇
       (``cover_text``)或没读成(``cover_text_read_failed``), 跟着进那一行 batch_metrics(_COVER_METRICS)。
    """
    started = time.monotonic()
    # W-62(D-188; Codex on aw#187): 这一次调用落在哪一组, 调用这一刻定一次(同 comments_for / score_comments, 同一个
    # _learned_group_now), 记进这一次的调用留痕。周报拿它当「这一天是哪一组」的凭据: 原来 check_rules 不记组, 一个项目
    # 那天只查了规则(没借卡、没写评论)时认不出组, 必须改的条数全算到「没有记录」那一栏。没接 TV 的项目过了归属闸改记
    # unmapped(下面)
    w62_now = _utcnow()
    calllog.note(w62={"g": _learned_group_now(now=w62_now)[0]}, w62_at=_w62_at(w62_now))
    project = assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    effective_team = _effective_team(user_id, team_id)
    # 没接 TV 的项目(D-188 补, 见 W62_UNMAPPED 那段): 过了归属闸再问一句接没接(同借卡那一处, 进程里记 10 分钟), 没接就把这一次
    # 改记 unmapped —— 周报把它的必须改单列, 不归到那天的组。开关关着不问(照记 off); 不知道(读挂了)照单双号
    if learned_holdout_on() and _project_mapped(client, project_id) is False:
        calllog.note(w62={"g": W62_UNMAPPED})
    ids, rest = _check_rules_ids(version_ids)
    canon = {raw: str(uuid.UUID(raw)) for raw in ids if _is_uuid(raw)}
    found = store.versions_in_project(client, project_id, sorted(set(canon.values()))) if canon else {}
    excluded, targets, seen = [], [], set()
    for raw in ids:
        vid = canon.get(raw)
        if vid is None or vid not in found:
            excluded.append({"version_id": raw, "reason": JUDGE_SKIP_NOT_IN_PROJECT})
        elif not _can_access_draft_item(found[vid], user_id=user_id, team_id=effective_team):
            excluded.append({"version_id": raw, "reason": JUDGE_SKIP_NOT_IN_PROJECT})
        elif vid not in seen:
            seen.add(vid)
            targets.append((vid, found[vid]))
    # Jev 判的、代码查的都是交付出去的那一份(同 score_drafts 的 rule_checks, delivery.delivered_post)。模板坏了(有人手改了库)
    # 同 score_drafts: 记日志, 照原稿查, 不拦
    template = None
    if targets:
        try:
            template = delivery.template_of(project)
        except Exception as exc:                             # noqa: BLE001 — 增强项, 绝不冒泡
            logger.warning("check_rules: 项目 %s 的交付模板用不了, 照原稿查(%s)", project_id, exc)
    targets = [(vid, _delivered_text(template, v)) for vid, v in targets]

    hard, soft = store.shared_memories(client, project_id, user_id, team_id=effective_team, vectors=False)
    # 方向闸的判据同简报和 score_drafts: 项目名 + 这场 open_project 传的 tactic(写手原样传回来)。只按项目名判的话,
    # 项目名不带方向、靠 tactic 判出方向的那场, 简报挡掉的规则这里又当成题发给 Jev
    # 贴型(2026-11-03): 有稿子的卡标了贴型时, 带方向的规则逐篇跟着贴型走(rule_applies_to_layer) —— 池子里留着管得着这次
    # 某一篇的规则(另一个方向的 soft 也算, 简报 P1 末尾那一截给模型看过), 每篇只问 / 只查它那一组的(_layer_group);
    # 一篇都没标就和原来一字不差
    direction = detect_direction(project.get("name") or "", tactic or "")
    vlayers = _version_layers(client, project_id, [vid for vid, _ in targets]) if targets else {}
    t_groups = [_layer_group(vlayers.get(vid)) for vid, _ in targets]
    if not any(t_groups):
        soft, _dropped = filter_by_applicability(soft, direction)
        pool = [r for r in hard if not _premium_only(r)] + soft
    else:
        # 这次哪一篇都不管的规则(比如几篇全是产品贴时流量向的那几条)不进池子(复审): 不然 pool / partial / uncompiled(连带
        # 补编)/ code_unavailable 都把它数进去, next_step 还会说它「没查」, 而它本来就不管这次的任何一篇
        pool = [r for r in hard + soft
                if any(rule_applies_to_layer(r, _GROUP_LAYER.get(g), direction) for g in dict.fromkeys(t_groups))]
    shas: dict[str, tuple[dict, str]] = {}
    not_compilable = 0
    for r in pool:
        item, sha = rulecompile.compile_input(r)
        if item is None:
            not_compilable += 1
        else:
            shas.setdefault(item["id"], (r, sha))
    try:
        compiled = store.rule_compiles_for(client, list(shas)) if shas else {}
    except Exception:                                        # noqa: BLE001 — 见 CHECK_RULES_UNREADABLE_STEP
        # migrations/015 没跑(或库从 015 之前的基线恢复)时 PostgREST 回 PGRST205。原来直接抛: REST 是 500(模型读成「待会儿
        # 重试」), MCP 是一个工具错误, 服务端 deskcore 一行日志都没有 —— 每次存档的 next_step 都让写手来调, 次次这样
        # (2026-10-20 第三轮复审)。改成回一份 status=error 的结果: 写手照样知道规则没查、不能说守住了, 服务端有日志。
        logger.exception("check_rules: 读 rule_compiles 失败(project=%s), 这次规则没查 —— migrations/015 跑了吗?", project_id)
        out = {"project_id": project_id, "status": "error", "note": CHECK_RULES_NOTE, "versions": [],
               "rules": {"pool": len(pool)}, "reason": "rule_compiles_unreadable",
               "next_step": CHECK_RULES_UNREADABLE_STEP}
        if excluded:
            out["excluded"] = excluded
        return out
    pairs, missing = [], []
    for mid, (r, sha) in shas.items():
        res = (compiled.get((mid, sha)) or {}).get("result")
        if isinstance(res, str):
            try:
                res = json.loads(res)
            except ValueError:
                res = None
        if rulecompile.usable(res):
            pairs.append((r, res))
        else:
            missing.append((mid, sha))
    uncompiled = len(missing)

    # 只问评论 / 话题的规则题不发(2026-11-11, 审计 S2 / JP-1; rulecompile.unseen_questions): 发给 Jev 的只有标题和正文,
    # 这种题是对着一篇没有评论的稿子答的 —— 11-11 一个项目的一道题让 15 篇里 15 篇报了「必须改」, 改过重存的 5 篇照报。
    # 在拼题库之前拿掉(project_bank 是 Jev 那边的移植, 不能在里面筛)。题全被拿掉的那条和「编出来的 code 只看话题 / 评论」
    # 一样算查不了(rules.code_unavailable), 拿掉一部分的算只查了一部分(rules.partial), 都不说它(整条)守住了。
    q_pairs: list[tuple[dict, dict]] = []
    lost_all: set[str] = set()
    lost_some: set[str] = set()
    unseen_qids: list[str] = []
    for r, res in pairs:
        unseen = rulecompile.unseen_questions(res)
        if not unseen:
            q_pairs.append((r, res))
            continue
        unseen_qids += [str(q.get("qid")) for q in unseen]
        kept = [q for q in res["questions"] if not any(q is u for u in unseen)]
        if kept:
            lost_some.add(str(r.get("id")))
            q_pairs.append((r, {**res, "questions": kept}))
        else:
            lost_all.add(str(r.get("id")))
    if unseen_qids:
        logger.info("check_rules: 项目 %s 有 %d 道规则题只问评论 / 话题(不随稿子存), 这次不发: %s",
                    project_id, len(unseen_qids), unseen_qids)

    skipped_questions: set[str] = set()
    # 每组(没标贴型 / 产品向 / 流量向 / 精品向那一族)一份题库: 这一组的稿子只问管它的规则。没标贴型时只有一组, 就是原来那一份
    banks: dict = {}
    q_by_group: dict = {}
    for g in (dict.fromkeys(t_groups) if targets else (None,)):
        pairs_g = [(r, res) for r, res in q_pairs if rule_applies_to_layer(r, _GROUP_LAYER.get(g), direction)]
        banks[g] = rulecompile.project_bank([res for _, res in pairs_g], skipped=skipped_questions)
        q_by_group[g] = rulecompile.question_index(pairs_g, banks[g])
    questions = {qid: q for qs in q_by_group.values() for qid, q in qs.items()}
    code, code_unavailable = rulecompile.code_rules(pairs)
    # payload 在这里按人设 check 的同一套规矩校一遍(rulecheck.spec_of: 正则过 validator.assert_regex_is_safe + 量词形状那道),
    # 不合格的记日志、不跑, 数进 rules.code_refused; 先挑出来是为了知道**哪几条**真跑了(下面 partial 只数真查了的)
    runnable = [r for r in code if rulecheck.spec_of(r) is not None]
    judged = {q["rule_id"] for q in questions.values()}
    # code_rules 跳过的两种(独立复审 on aw E: 原来哪个桶都不进, rules 里池子 1 条、各项全是 0; nothing_to_check 时还把它们
    # 说成「流程、交付、写作方向」那种查不了): 人设了能跑的 check 的(score_drafts 存档时已经按人设的查过)、写手撤掉了
    # 代码检查的(Jev 只编成了 code、没有规则题时这次什么都没查它, 不能说它守住了)。
    skipped_code = [(r, res) for r, res in pairs if str(r.get("id")) not in judged and isinstance(res.get("code"), dict)]
    by_score_drafts = sum(1 for r in pool if rulecompile.hand_set(r))
    code_withdrawn = sum(1 for r, _ in skipped_code if rulecompile.withdrawn(r))
    rules_info = {"pool": len(pool),
                  "by_jev": len(judged),
                  "by_code": len(code),
                  "not_checkable": sum(1 for _, res in pairs if res.get("verdict") == "not_checkable"),
                  "uncompiled": uncompiled}
    if not_compilable:
        rules_info["not_compilable"] = not_compilable
    if by_score_drafts:
        rules_info["by_score_drafts"] = by_score_drafts
    if code_withdrawn:
        rules_info["code_withdrawn"] = code_withdrawn
    if skipped_questions:
        rules_info["questions_unchecked"] = len(skipped_questions)
        rules_info["questions_unchecked_rules"] = sorted(skipped_questions)
        # 写手那边只说「部分题目没查、已记下」(_questions_unchecked_tip), 要修的是编译结果, 记在这里
        logger.warning("check_rules: 项目 %s 有 %d 条规则的缓存题目形状不对或题号重复, 部分题目没查 —— 要修编译结果"
                       "(compile-rules --force): %s", project_id, len(skipped_questions), sorted(skipped_questions)[:10])
    # Jev 编译时标了 coverage=partial 的(一条规则的要求没全装进题 / 代码, 没装进去的写在 uncovered): 这次查了的也只是
    # 一部分, 题全守住 / 代码没命中也不能说整条守住了(2026-10-20 第三轮复审: 原来 coverage / uncovered 这边一处都不读,
    # 「标题不超过 20 字, 正文要带某句话术」只编出了标题那一半, 标题短就报「这次查的规则都守住了」)。只数这次真查了的。
    # 编出来的 where 里混着话题 / 评论、只跑了标题 / 正文那一半的(code_rules 的 stripped)也算(独立复审 on aw E)
    used = judged | {str(r.get("id")) for r in runnable}
    stripped = {str(r.get("id")): r["stripped"] for r in runnable if r.get("stripped")}
    # 拿掉了只问评论 / 话题的题、这次还是查了一部分的(剩下的题发了, 或者题全拿掉了但编出来的 code 照跑了标题 / 正文): 只查了
    # 一部分。题全拿掉、别的也没查它的: 查不了, 和 code 只看话题 / 评论的并成一个集合(两边都沾的那条只数一次)
    q_dropped = (lost_some | lost_all) & used
    # 有规则题、Jev 还编出了 code、写手又撤了代码检查的: 题照判, code 不跑(code_rules 跳过), 编进 code 的那部分这次没查 ——
    # 题全守住也不说整条守住了(codex review on aw#201; 只有 code 没有题的那条在上面数进 code_withdrawn)
    code_off = {str(r.get("id")) for r, res in pairs if isinstance(res.get("code"), dict) and rulecompile.withdrawn(r)} & used
    code_unavailable = set(code_unavailable) | (lost_all - used)
    partial = [(str(r.get("id")), res) for r, res in pairs
               if str(r.get("id")) in used and (res.get("coverage") == "partial" or str(r.get("id")) in stripped
                                                or str(r.get("id")) in q_dropped or str(r.get("id")) in code_off)]
    if partial:
        def _uncovered(rid: str, res: dict) -> str:
            # 没问的题放最前: uncovered 是 Jev 写的一段话, 长了会把后面的挤出 _CHECK_RULES_UNCOVERED_CHARS
            bits = ["只问评论 / 话题的规则题没问(不随稿子存)"] if rid in q_dropped else []
            if rid in code_off:
                bits.append("写手撤了代码检查, 编成代码查的那部分没查")
            if res.get("coverage") == "partial":
                bits.append(str(res.get("uncovered") or "").strip())
            if rid in stripped:
                bits.append("、".join(rulecheck.PART_CN.get(w, w) for w in stripped[rid]) + "那部分没查(不随稿子存)")
            return "; ".join(b for b in bits if b)[:_CHECK_RULES_UNCOVERED_CHARS]
        rules_info["partial"] = len(partial)
        rules_info["partial_rules"] = [{"rule_id": rid, "uncovered": _uncovered(rid, res)}
                                       for rid, res in partial[:CHECK_RULES_MAX_UNSURE]]
    if code_unavailable:
        rules_info["code_unavailable"] = len(code_unavailable)      # 只看话题 / 评论, 版本行里没有, 没跑
    uncompiled_why = ""
    if uncompiled:
        kick = _kick_rule_compile(client, project_id, reason="check_rules",
                                  user_id=user_id, team_id=effective_team)
        reason, uncompiled_why, failed = _uncompiled_reason(client, project_id, missing, kick)
        rules_info["uncompiled_reason"] = reason
        if failed:
            rules_info["compile_failed"] = failed
    out: dict = {"project_id": project_id, "note": CHECK_RULES_NOTE, "rules": rules_info,
                 "uncompiled_rules": uncompiled}
    if excluded:
        out["excluded"] = excluded

    if not questions and not code:
        out["status"] = "nothing_to_check"
        out["versions"] = []
        parts = []
        if uncompiled:
            parts.append(f"这个项目的规则还没有编译结果({uncompiled} 条, {uncompiled_why}), 这次一条都查不了。")
        if code_unavailable:
            parts.append(f"有 {len(code_unavailable)} 条规则要看话题 / 评论, 这两样不随稿子存, check_rules 查不了, "
                         "不能说它们守住了。")
        if not_compilable:
            parts.append(_never_checked_tip(not_compilable, 0))
        if code_withdrawn:
            parts.append(_withdrawn_tip(code_withdrawn))
        if skipped_questions:
            parts.append(_questions_unchecked_tip(len(skipped_questions)))
        if by_score_drafts:
            # 人设了 check 的: 不是查不了, 是 score_drafts 存档时已经查过; 那边报的「必须改」照改, 不能说「不用做什么」
            # (独立复审 on aw E)
            parts.append(f"有 {by_score_drafts} 条规则人手设过代码检查, score_drafts 存档时已经按它查过(那次 rule_checks 里的"
                         "「必须改」照改), 这里不重复查。")
        if parts:
            out["next_step"] = " ".join(parts) + (" 不用等, 照常交付, 下一批写完再调 check_rules。" if uncompiled
                                                  else " 照常交付。")
        elif not pool:
            out["next_step"] = "这个项目没有可查的规则, 不用做什么, 照常交付。"
        elif rules_info["not_checkable"] == len(pairs):
            # 只在每条编译结果都是 not_checkable 时这么说(独立复审 on aw E: 原来池子不空就这么说, 人设了 check 的、撤掉了
            # 代码检查的也被说成流程规则)
            out["next_step"] = "这个项目的规则都是查不了的那种(流程、交付、写作方向), 不用做什么, 照常交付。"
        else:
            # 剩下的是编译结果用不上的(题的形状全不对、code 的 kind 不认识): 没查, 不能说守住了
            logger.warning("check_rules: 项目 %s 的编译结果都用不上(题的形状全不对 / code 的 kind 不认识), 一条都没查",
                           project_id)
            out["next_step"] = "这次规则检查没查全(编译结果用不上), 已记下; 不能说它们守住了。交付照常, 不用你做什么。"
        return out
    if rest:
        out["remaining_version_ids"] = rest
    if not targets:
        out["status"] = "no_versions"
        out["versions"] = []
        out["next_step"] = ("version_ids 里没有这个项目的稿子(excluded 里写着原因): 传 score_drafts 这次返回的 "
                            "check_rules_version_ids。查不了不影响交付。")
        if rest:
            out["next_step"] += _check_rules_remaining_step(rest)
        return out

    # ── 封面文案(2026-12-02, §3.48): 版本行里没有, 从每版所在 batch 记的那一份里读(parts[version_id].cover_text)。读不到当
    #    没有: 只记日志(和 metrics), 回包、next_step 一个字不变; 读到了才让代码检查顺带查它、next_step 多一句 ──
    covers = _version_covers(client, project_id, {vid: (found.get(vid) or {}).get("batch_id") for vid, _ in targets})
    sink = _COVER_METRICS.get()
    if covers is None:
        covers = {}
        if sink is not None:
            sink["cover_text_read_failed"] = True
    elif covers and sink is not None:
        sink[delivery.COVER_FIELD] = sink.get(delivery.COVER_FIELD, 0) + len(covers)

    # ── 代码查: 编出来的 code, 只给没人手设过 check 的规则 ──
    by_index: dict[int, list[dict]] = {}
    code_stats = {"rules": 0, "skipped": 0}
    if runnable:
        # 话题同 score_drafts 的 rule_checks: 模板管话题时传交付出去的那一行, 不然 None(rulecheck 照正文拼)
        # 贴型: 带方向的规则只查它管的那几篇(同上面的题库分组)
        by_id = {str(r.get("id")): r for r in pool}
        applies = ((lambda row, pos: rule_applies_to_layer(by_id.get(str(row.get("id"))) or row,
                                                           _GROUP_LAYER.get(t_groups[pos]), direction))
                   if any(t_groups) else None)
        hits, code_stats = rulecheck.check(runnable, [{"title": v["title"], "body": v["body"],
                                                       **({delivery.COVER_FIELD: covers[vid]} if vid in covers else {})}
                                                      for vid, v in targets],
                                           tags=[v["tags"] for _, v in targets],
                                           **({"applies": applies} if applies is not None else {}))
        for h in hits:
            by_index.setdefault(h["index"], []).append(h)
    # 正则没在时限内查完的(rulecheck.check 的 timed_out_from: 从第几篇起): 那几篇这条算没查, 不能算进「守住了」
    # (validator.search_user_regex 限时之后才有这一种; 同 score_drafts 的 rule_checks_unchecked)
    code_timed = code_stats.get("timed_out_from") or {}
    if code_timed:
        rules_info["code_timed_out"] = len(code_timed)
    rule_rows = {str(r.get("id")): r for r in pool}
    if len(code) - len(runnable):
        rules_info["code_refused"] = len(code) - len(runnable)  # 正则不安全 / 形状不对, 没跑
    # 交给代码查的条数: 不安全 / 形状不对没跑的不算; 正则没在时限内查完的算在里面(同 score_drafts meta 的 rule_checks.rules),
    # 另数在 code_timed_out(独立复审 on aw E: 文档原来说成「真跑了的」, 限时引擎一篇都没搜成的那条也在里面)
    rules_info["by_code"] = code_stats.get("rules", 0)

    # ── 规则题: 每篇单独发一次 /judge_draft, 整次共用一个截止 ──
    jev: dict[str, dict] = {}
    jev_detail = None
    if questions:
        budget = judge_client.tool_timeout_sec()
        if _deadline is not None:
            # D-232 W5: score_drafts 内联规则检查的软截止(整次从 check_rules 开始算的预算, 不能超过 absolute deadline)
            try:
                budget = max(0.0, min(float(budget), float(_deadline) - started))
            except (TypeError, ValueError):
                pass

        def _left() -> float:
            return max(0.0, budget - (time.monotonic() - started))

        if not judge_client.configured():
            jev_detail = "这个写作台还没接判定服务, 规则题这次判不了。"
            jev = {vid: {"judge_status": judge_client.JUDGE_NOT_CONFIGURED} for vid, _ in targets}
        else:
            ex = cf.ThreadPoolExecutor(max_workers=CHECK_RULES_WORKERS, thread_name_prefix="check-rules")
            futs: dict = {}
            done: set = set()
            try:
                try:
                    ctx = ex.submit(_judge_project_context, client, project_id).result(timeout=_left())
                except cf.TimeoutError:
                    logger.warning("check_rules: 发规则题之前的查库(tv_project_map / TV 品类)在 %.1fs 内没查完, "
                                   "没发 (project=%s)", budget, project_id)
                    ctx = {"project": None, "category": None, "status": judge_client.JUDGE_TIMEOUT,
                           "detail": f"发规则题之前查库超时({budget:g}s), 这次没发。"}
                if ctx["project"] is None:
                    jev_detail = ctx["detail"]
                    jev = {vid: {"judge_status": ctx["status"]} for vid, _ in targets}
                    if ctx.get("status") == judge_client.JUDGE_NOT_CONFIGURED and learned_holdout_on():
                        # 发题之前这一读说没接 TV(_judge_project_context 只有没映射那一路回 not_configured; 10 分钟里刚撤掉
                        # 映射的也在这里认出来): 同上, 这一次记 unmapped
                        calllog.note(w62={"g": W62_UNMAPPED})
                elif _left() <= 0.5:
                    jev_detail = f"查库用完了 {budget:g}s 的预算, 规则题没来得及发"
                    jev = {vid: {"judge_status": judge_client.JUDGE_TIMEOUT} for vid, _ in targets}
                else:
                    def _judge_before_deadline(payload):
                        left = _left()
                        if left <= 0:
                            return {"judge_status": judge_client.JUDGE_TIMEOUT}
                        return judge_client.judge_draft_full(payload, timeout=left)

                    for (vid, v), g in zip(targets, t_groups):
                        if not q_by_group.get(g):
                            continue                 # 这一组(贴型)没有规则题: 这一篇不发
                        if not (v["body"] or "").strip():
                            jev[vid] = {"judge_status": "empty_body"}
                            continue
                        payload = judge_client.build_rules_request(
                            version_id=vid, title=v["title"], body=v["body"], project=ctx["project"],
                            category=ctx["category"], project_bank=banks[g])
                        futs[ex.submit(_judge_before_deadline, payload)] = vid
                    done, _pending = cf.wait(list(futs), timeout=_left())
            finally:
                ex.shutdown(wait=False, cancel_futures=True)
            for f, vid in futs.items():
                if f not in done:
                    jev[vid] = {"judge_status": judge_client.JUDGE_TIMEOUT}
                    continue
                try:
                    res = f.result()
                except Exception as exc:                     # noqa: BLE001 — judge_draft_full 本不抛, 兜底
                    res = {"judge_status": judge_client.JUDGE_ERROR, "detail": f"{type(exc).__name__}: {exc}"}
                jev[vid] = res

    versions = []
    ledger_errors: list[str] = []
    summary = {"versions": len(targets), "must_fix": 0, "suggest": 0, "unsure": 0, "not_finished": 0,
               "unjudged": 0}
    unsure_seen: set[str] = set()           # 有拿不准答案的规则(不管偏向哪边): next_step 那句「涉及 M 条规则」
    unsure_lean: dict[str, dict] = {}       # 其中偏向没守住的: 规则 id → 列进 unsure_rules 的那一条
    soft_rule_drafts: dict[str, list[int]] = {}   # 软规则 id → 命中的篇号(1-based), batch_focus_suggestions 用
    soft_rule_what: dict[str, str] = {}
    folded_total = 0
    for i, (vid, v) in enumerate(targets):
        row: dict = {"version_id": vid, "title": (v["title"] or "")[:_CHECK_RULES_TITLE_CHARS]}
        if vlayers.get(vid) and any(t_groups):
            row["layer"] = vocab.LAYER_NAME[vlayers[vid]]   # 带方向的规则按这个贴型查的
        found_v = rulecompile.code_violations(by_index.get(i, []))
        unsure: list[dict] = []
        unjudged: list[dict] = []
        q_row = q_by_group.get(t_groups[i]) or {}
        if q_row:
            res = jev.get(vid) or {"judge_status": judge_client.JUDGE_TIMEOUT}
            status = res.get("judge_status")
            row["judge_status"] = status
            resp = res.get("response") if status == judge_client.JUDGE_OK else None
            if isinstance(resp, dict) and _ledger_write_failed(resp):
                ledger_errors.append(vid)
                logger.warning("check_rules: 规则题的答案没落进 TV 账本(project=%s, version=%s, written=%r): %s",
                               project_id, vid, resp.get("written"),
                               mask_secrets(str(resp.get("write_error") or "回包里没有 written"))[:_JUDGE_BLOCK_TEXT_MAX])
            if isinstance(resp, dict) and resp.get("invalid_reason"):
                row["judge_status"] = "not_judged"
                row["judge_note"] = f"规则题没判: {resp['invalid_reason']}(多半是正文太短)"
                summary["not_finished"] += 1
            elif isinstance(resp, dict):
                raw = resp.get("detail")
                detail = raw.get(judge_client.RULES_BANK_NAME) if isinstance(raw, dict) else None
                got = rulecompile.read_answers(q_row, detail)
                found_v += got["violations"]
                unsure = got["unsure"]
                unjudged = got["unjudged"]
                summary["unjudged"] += len(unjudged)
                unlocated = sum(1 for u in unjudged if u["reason"] == "evidence_not_found")
                if unlocated:
                    # Jev 答了「有问题」却指不出是哪一句的: 仍在 unjudged 里, 另记一个数, next_step 分开说(见那边)
                    summary["evidence_not_found"] = summary.get("evidence_not_found", 0) + unlocated
                if unjudged and len(unjudged) == len(q_row):
                    # 回来了, 却一道题都没判出来(回包里没有 desk_rules / 每题都带 invalid_reason): 和没判完一样, 不能当
                    # 守住了(2026-10-20 复审: 原来这里只记个数, summary 不看它, next_step 照说「都守住了」)
                    row["judge_status"] = "not_judged"
                    row["judge_note"] = ("规则题一道都没判出来(" + (
                        "回包里没有规则题的答案" if not isinstance(detail, dict) else
                        "Jev 标了判不了: " + "、".join(sorted({u["reason"] for u in unjudged}))
                    ) + "), 不能当作守住了规则")
                    summary["not_finished"] += 1
            else:
                row["judge_note"] = ("没判完: 这一篇的规则题这次没在时限内判完, 不能当作守住了规则"
                                     if status == judge_client.JUDGE_TIMEOUT else
                                     "这一篇正文是空的, 规则题没判" if status == "empty_body" else
                                     f"规则题这次没判成({status}), 不能当作守住了规则")
                if status != "empty_body":
                    summary["not_finished"] += 1
                else:
                    # 空正文不算没判完(本来就没东西可判), 可标题上的题、「正文要带…」的题都没问, 也不能算守住了: 单独计数,
                    # next_step 不再说「都守住了」(独立复审 on aw E)
                    summary["empty_body"] = summary.get("empty_body", 0) + 1
                if res.get("detail"):
                    row["judge_detail"] = mask_secrets(str(res["detail"]))[:_JUDGE_BLOCK_TEXT_MAX]
        code_unchecked = [{"rule_id": rid, "severity": "hard" if str((rule_rows.get(str(rid)) or {}).get("severity") or "")
                           .lower() == "hard" else "soft", "rule": (rule_rows.get(str(rid)) or {}).get("content") or ""}
                          for rid, at in code_timed.items() if i >= at]
        if code_unchecked:
            row["code_unchecked"] = code_unchecked
            summary["code_unchecked"] = summary.get("code_unchecked", 0) + len(code_unchecked)
        found_v.sort(key=lambda e: e["severity"] != "hard")
        hard_v = [e for e in found_v if e["severity"] == "hard"]         # 一级: 必须改全列、置顶、零截断
        soft_v = [e for e in found_v if e["severity"] != "hard"]
        must = len(hard_v)
        # 二级/三级(D-232 W2): 高把握软建议按重要度排 Top 3 逐篇列出; 低置信(0.70<=p<0.82)与其余软建议折叠进
        # summary.folded_low_priority, 只在后台统计里, 不在回包逐篇刷屏。
        eligible: list[tuple[tuple, dict]] = []
        now_rank = _utcnow()
        for e in soft_v:
            rank, ok = _soft_violation_rank(e, rule_rows, now_rank)
            if ok:
                eligible.append((rank, e))
        eligible.sort(key=lambda t: t[0], reverse=True)
        shown_soft = [e for _, e in eligible[:CHECK_RULES_SOFT_CAP_PER_DRAFT]]
        row["violations"] = hard_v + shown_soft
        folded = len(soft_v) - len(shown_soft)
        # 拿不准 / 没判出来的每篇只留条数(counts), 不逐条列(见 CHECK_RULES_MAX_UNSURE_RULES 上面那段); more 只数没列出来的
        # 建议改。偏向没守住的拿不准按规则汇到最外层的 unsure_rules: 一条规则一行, drafts 是这次有几篇在它上面拿不准、偏向没守住
        unsure_seen.update(e["rule_id"] for e in unsure)
        for rid in dict.fromkeys(e["rule_id"] for e in unsure if e["violated"]):
            first = next(e for e in unsure if e["violated"] and e["rule_id"] == rid)
            agg = unsure_lean.setdefault(rid, {"rule_id": rid, "severity": first["severity"],
                                               "what": f"{rulecompile.UNSURE_LABEL}: {first['point']}", "drafts": 0})
            agg["drafts"] += 1
        for _, e in eligible:
            rid = str(e.get("rule_id"))
            drafts_hit = soft_rule_drafts.setdefault(rid, [])
            if (i + 1) not in drafts_hit:
                drafts_hit.append(i + 1)
            soft_rule_what.setdefault(rid, str(e.get("what") or ""))
        if folded:
            row["more"] = folded
            folded_total += folded
        row["counts"] = {"must_fix": must, "suggest": len(soft_v), "unsure": len(unsure),
                         "unjudged": len(unjudged), **({"folded_low_priority": folded} if folded else {})}
        summary["must_fix"] += must
        summary["suggest"] += len(soft_v)
        summary["unsure"] += len(unsure)
        versions.append(row)
    if folded_total:
        summary["folded_low_priority"] = folded_total
        summary["more"] = folded_total
        summary["listed_suggest"] = summary["suggest"] - folded_total     # 各篇逐条列出来的建议改(next_step 看它)
    # 跨篇聚簇(D-232 W2): 同一批 >=2 篇同时触犯同一条高把握软规则 → 合并成 batch_focus_suggestions(最多 5 条)
    focus = [{"rule_id": rid, "what": soft_rule_what.get(rid, ""), "hit_drafts": sorted(ds), "count": len(ds)}
             for rid, ds in soft_rule_drafts.items() if len(ds) >= 2]
    focus.sort(key=lambda e: (-e["count"], str(e["rule_id"])))
    if focus:
        out["batch_focus_suggestions"] = focus[:CHECK_RULES_BATCH_FOCUS_MAX]
    if ledger_errors:
        # 只给运维看(写手的 next_step 不提): 判是判出来了, 少的是以后校准用的那几行账本
        rules_info["ledger_write_errors"] = len(ledger_errors)
        try:
            import telemetry
            telemetry.log_event("deskcore_check_rules_ledger", project_id=project_id, versions=len(targets),
                                ledger_write_errors=len(ledger_errors), version_ids=ledger_errors[:CHECK_RULES_MAX_VERSIONS])
        except Exception:                                    # noqa: BLE001 — 埋点不能拖垮查规则
            pass
    out["status"] = "checked"
    out["versions"] = versions
    out["summary"] = summary
    if unsure_lean:
        # 硬约束的排前面, 再按篇数多的; 只列这几条, 其余的拿不准只在 counts / summary 里有数
        # 2026-11-13(Codex on aw#158): 硬约束的全列, 不受这个上限管 —— next_step 叫模型「这几条跟用户提一句(见 unsure_rules)」,
        # 列不全就没法照做; 软规则只补到上限为止
        ranked = sorted(unsure_lean.values(), key=lambda e: (e["severity"] != "hard", -e["drafts"]))
        n_hard = sum(1 for e in ranked if e["severity"] == "hard")
        out["unsure_rules"] = ranked[:max(CHECK_RULES_MAX_UNSURE_RULES, n_hard)]
    if jev_detail:
        out["judge_detail"] = mask_secrets(str(jev_detail))[:_JUDGE_BLOCK_TEXT_MAX]
    out["next_step"] = _check_rules_next_step(summary, uncompiled, uncompiled_why, len(code_unavailable),
                                              not_compilable, rules_info.get("code_refused", 0), len(partial),
                                              code_withdrawn, len(skipped_questions), len(unsure_seen),
                                              sum(1 for e in unsure_lean.values() if e["severity"] == "hard"))
    if out.get("batch_focus_suggestions"):
        out["next_step"] += " " + CHECK_RULES_BATCH_FOCUS_NOTE
    if covers:
        out["next_step"] += " " + COVER_NOT_JUDGED_NEXT_STEP
    if rest:
        out["next_step"] += _check_rules_remaining_step(rest)
    out["elapsed_ms"] = _ms_since(started)
    return out


def _version_covers(client, project_id: str, batch_of: dict[str, str | None]) -> dict[str, str] | None:
    """check_rules 用: ``{version_id: 封面文案}``, 只回有的。每版从它所在 batch 记的那一份(``DELIVERY_PARTS_KEY`` 的
    ``parts[version_id]``)里读; 没有模板的项目改稿时没传的那几样本来就沿用上一版记的(_record_revised_parts), 读到的就是
    交出去的那一份。一个 batch 都不知道时不查库、回 {}; 读不了回 None(调用方只记日志)。**不抛**。"""
    try:
        bids = sorted({str(b) for b in batch_of.values() if b})
        if not bids:
            return {}
        params = store.batch_params(client, bids)
        out: dict[str, str] = {}
        for vid, bid in batch_of.items():
            rec = (params.get(str(bid)) or {}).get(DELIVERY_PARTS_KEY) if bid else None
            parts = rec.get("parts") if isinstance(rec, dict) else None
            cover = delivery.cover_of(parts.get(vid)) if isinstance(parts, dict) else ""
            if cover:
                out[vid] = cover
        return out
    except Exception as exc:                            # noqa: BLE001 — 增强项, 读不到就照原来那样查
        logger.warning("check_rules: 封面文案没读成(project=%s, %s), 这次不查封面文案", project_id, type(exc).__name__)
        return None


# 团队共用一个身份(2026-10-30 复审): 精修来自写这个项目的几个人, 笔记是这个项目大家共用的一份 —— 不再说「个人写作调校笔记」
# 「同一个人」「这个人的语感偏好」, 模型照那个口径会写出「这位写手偏好…」, 再跟写手说「记住了你的个人偏好」。
_CALIB_SYSTEM = """\
你在维护这个项目的「写作调校笔记」，写这个项目的人共用这一份。输入是他们对 AI 初稿做的手动精修 —— \
左边是 AI 写的，右边是人改成的样子；改稿的可能不止一个人。

你的任务：从这些改动里提炼出【这个项目的改稿里看得出的语感偏好】，写成可执行的短句。

铁律：
1. 只写从改动里【看得出来】的偏好。看不出来就不写，宁可少写。
2. 不要复述具体内容（"把郁可唯改成了别的明星"没有价值）；要写模式\
（"倾向去掉明星名，用泛指的场景代替"）。
3. 每条一行，以动词开头，可以直接当写作指令用。
4. 合并同类项。新观察和已有笔记说的是一件事，就改写已有那条让它更准，\
不要并列两条。
5. 与已有笔记冲突时以新观察为准（越新的改稿越代表这个项目现在要怎么写）。
6. 总长度控制在 20 行以内。超了就合并最弱的几条。

只输出笔记正文，不要解释，不要 markdown 标题。
写回 save_my_style 时，除 notes、edit_ids 外，必须把本任务的 expected_revision 原样传回；\
若保存提示快照已变，调 my_style 重取材料，基于新的 existing_notes 重新合并后再存，不要覆盖别人的更新。"""

# 多写手(effective_team != user_id; D-208 承诺恢复, ROC1.0 审查): 调校笔记按 user_id 读写(save_my_style / store.get_user_calibration),
# 输入只有这位写手本人的精修 —— 再说「写这个项目的人共用这一份」「改稿的可能不止一个人」, 模型会把一个人的偏好写成项目口径,
# 或刻意淡化个人风格。同 build_writing_brief 的 multi_writer 分支; 单写手 / 共用一个身份时仍用上面那份, 一字不变。
_CALIB_SYSTEM_PERSONAL = """\
你在维护当前这位写手在这个项目上的「写作调校笔记」，只属于他本人，别的写手各有各的一份。输入是他本人的改稿，一对一对编了号：\
有的是他贴回来的手动精修（AI 原版和手改版），有的是系统比对出来的发布前改动（只列改过的句子）。

你的任务：从这些改动里提炼出【这位写手的改稿里看得出的语感偏好】，写成可执行的短句。

铁律：
1. 只写从改动里【看得出来】的偏好。看不出来就不写，宁可少写。只在一对里出现、说不清为什么改的，不写。
2. 不要复述具体内容（"把郁可唯改成了别的明星"没有价值）；要写模式\
（"倾向去掉明星名，用泛指的场景代替"）。补产品名、换合规说法、改错别字多半是客户审稿要改的，不是偏好，不写。
3. 每条一行，以动词开头，可以直接当写作指令用。
4. 合并同类项。新观察和已有笔记说的是一件事，就改写已有那条让它更准，\
不要并列两条。
5. 与已有笔记冲突时以新观察为准（越新的改稿越代表他现在要怎么写）。
6. 总长度控制在 20 行以内。超了就合并最弱的几条。
7. keep_lines 是写手自己写的或改过的，一个字不改地留着，第 4、5、6 条都不许动它；\
removed_lines 是写手撤掉的，不要写回来，换个说法也不行。
8. 新写的和改写过的几条，在行尾用〔〕标出是从第几对看出来的，比如〔1、3〕；没动过的旧条目不标。
9. 从评论的改动里看出来的，那一条以「评论：」开头；别的不要这样开头。

只输出笔记正文，不要解释，不要 markdown 标题。这一批看不出新的偏好，就把 existing_notes 原样写回（本来是空的就传空字符串），\
edit_ids 照带：不写回，下次给你的还是这一批。
写回 save_my_style 时，除 notes、edit_ids 外，必须把本任务的 expected_revision 原样传回；\
若保存提示快照已变，调 my_style 重取材料，基于新的 existing_notes 重新合并后再存，不要覆盖其间别的对话存进去的更新。"""

# 按人学(2026-12-28, docs/deskcore.md §3.68)。写手各有各的身份时, 除了贴回来的精修, 自己名下的稿子发布前改过什么(tv-sync 每晚算好的
# tv_edit_diffs)也直接当材料: 不用写手做任何事, 也不再把全项目几个人的改动混在一份摘要里(edit_digest 只留给共用一个身份的团队)。
OWN_EDIT_MIN = EDIT_DIGEST_MIN_CHANGED      # 攒够几篇才学: 一两篇看不出规律
_OWN_EDIT_PER_KIND = 4                      # 每篇删 / 加 / 改各给几句
_OWN_EDIT_SENTENCE = 140                    # 每句最多多少字
COMMENT_EDIT_TITLE = "〔评论〕"               # style_edits 里这一对改的是评论(标题两列放它, 正文两列放评论, 一行一条)
STYLE_LEARNING_TASK = (
    "这位写手最近的改稿里有还没学进个人文风的。它不挡写稿: 照常做用户要的事; 发出交付那条回复之前调一次 my_style, 照 "
    "pending_distillation_task 提炼完, 调 save_my_style 写回(只做这一批, 剩下的下次再学), 它回了 message 就原样放在那条回复的"
    "末尾, 没回就不提。这场不写稿, 就在办完用户这次的事之后做。")


def _personal_identity(user_id, team_id) -> bool:
    """这位写手有自己的身份(不是全队共用一个)。只有这样, 一篇稿子才算得到一个人头上。"""
    team = _effective_team(user_id, team_id)
    return bool(team and user_id and str(team) != str(user_id))


def _own_edit_id(row: dict) -> str:
    """一篇「发布前改过的稿子」在 edit_ids 里用的编号(和 style_edits 的 id 混在一份列表里, 形状一样)。"""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"deskcore:own-edit:{row.get('version_id') or row.get('note_id')}"))


def _style_meta(client, project_id: str, user_id: str) -> dict:
    """每一条风格的来历。读不到抛 CalibrationReadError, 不当成没记过: 那样写手自己的几条没人护着, 学过的稿也会再给一遍。"""
    try:
        return styleprefs.load(client, project_id, user_id)[0]
    except Exception as exc:                            # noqa: BLE001 — 报错原文不进日志
        logger.warning("style meta unreadable (%s, project=%s)", type(exc).__name__, str(project_id)[:8])
        raise store.CalibrationReadError("这次没读到每条风格是谁写的, 所以没有生成蒸馏任务; 稍后再调 my_style") from exc


def _own_edits_pending(client, project_id: str, user_id: str, meta: dict) -> list[dict]:
    """还没学过的那些(旧的在前; 同一版稿子两行都在, 水位要跨过去)。读库出错抛 StyleEditsReadError。"""
    return store.own_edit_diffs(client, project_id, user_id, meta.get("learned_through"), min_rev=tvlink.DIFF_REV)


def _own_edits_once(rows: list[dict]) -> list[dict]:
    """同一版稿子只留一行。"""
    seen: dict[str, dict] = {}
    for r in rows:
        seen.setdefault(_own_edit_id(r), r)
    return list(seen.values())


def _own_edit_block(r: dict) -> str:
    def cut(x) -> str:
        t = _one_line(x)
        return t if len(t) <= _OWN_EDIT_SENTENCE else t[:_OWN_EDIT_SENTENCE] + "…"
    out = [f"发布前改动：《{_one_line(r.get('published_title') or r.get('draft_title'))}》"]
    if r.get("title_changed"):
        out.append(f"  标题：{_one_line(r.get('draft_title'))} → {_one_line(r.get('published_title'))}")
    out += [f"  删掉：{cut(x)}" for x in (r.get("removed_sentences") or [])[:_OWN_EDIT_PER_KIND]]
    out += [f"  加上：{cut(x)}" for x in (r.get("added_sentences") or [])[:_OWN_EDIT_PER_KIND]]
    out += [f"  改写：{cut(x[0])} → {cut(x[1])}" for x in (r.get("edited_sentences") or [])[:_OWN_EDIT_PER_KIND]
            if isinstance(x, (list, tuple)) and len(x) == 2]
    return "\n".join(out)


def style_learning(client, project_id: str, *, user_id: str | None = None, team_id: str | None = None) -> dict | None:
    """open_project 带的那一小块: 这位写手有改稿等着学时 ``{"waiting", "task"}``, 没有、或者全队共用一个身份时 None。"""
    assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    if not _personal_identity(user_id, team_id):
        return None
    waiting = _style_waiting(client, project_id, user_id)
    return {"waiting": waiting, "task": STYLE_LEARNING_TASK} if waiting else None


def _style_waiting(client, pid: str, uid: str) -> int:
    """这位写手在这个项目有几份改稿等着学(贴回来的都算; 发布前改过的攒够 OWN_EDIT_MIN 篇才算)。"""
    fed = store.count_pending_distillation(client, pid, uid)
    own = len(_own_edits_once(_own_edits_pending(client, pid, uid, _style_meta(client, pid, uid))))
    return fed + (own if own >= OWN_EDIT_MIN else 0)


def _comment_texts(value) -> list[str]:
    """评论 → 一条一行。收一段文字(按行分)或一列。"""
    items = value.splitlines() if isinstance(value, str) else value if isinstance(value, (list, tuple)) else []
    return [t for t in (_one_line(x) for x in items) if t]


def record_edit(client, project_id: str, *, user_id: str,
                team_id: str | None = None,
                ai_title: str = "", ai_body: str = "",
                my_title: str = "", my_body: str = "",
                note: str | None = None, distill: bool = True,
                ai_comments=None, my_comments=None) -> dict:
    """喂一条手动精修 diff —— 【信号 A, 最高权重】, "裂变"的入口。

    口径照 memory.generate_calibration_notes: 只收人真的动手改了的
    对子。没改就通过的稿子【不算教学材料】—— 那个函数里的注释明确拒绝从
    那里学, 理由是模型会从偶然选择里编造风格规则。

    ``ai_comments`` / ``my_comments``(2026-12-28): 改的是评论时传这两样, 稿子那四样可以不传。存成另外一对(标题是
    COMMENT_EDIT_TITLE), 不记底稿: 评论不是一篇帖, 发出去以后不靠它对稿。
    """
    assert_project_access(client, project_id, user_id=user_id, team_id=team_id)   # 审计 COR-015
    said, wrote = _comment_texts(my_comments), _comment_texts(ai_comments)
    if said and not wrote:
        raise ValueError("改的是评论时, ai_comments 也要传(AI 原来写的那几条), 不然看不出改了什么")
    if not (my_title or my_body or said):
        raise ValueError("my_title/my_body must not both be empty")
    if said:
        kept = set(said) & set(wrote)
        said, wrote = [x for x in said if x not in kept], [x for x in wrote if x not in kept]
        if said or wrote:
            store.add_style_edit(client, project_id, user_id, ai_title=COMMENT_EDIT_TITLE, ai_body="\n".join(wrote),
                                 my_title=COMMENT_EDIT_TITLE, my_body="\n".join(said), note=note)
        if not (my_title or my_body):
            if not (said or wrote):
                return {"stored": False, "reason": "AI 写的评论和改后的完全一致, 不是有效信号, 未入库"}
            return _record_edit_task(client, project_id, user_id=user_id, team_id=team_id, distill=distill)
    if ((ai_title or "").strip() == (my_title or "").strip()
            and (ai_body or "").strip() == (my_body or "").strip()):
        return {"stored": False,
                "reason": "AI 版与手改版完全一致, 不是有效信号, 未入库"}

    # 写手手改后的那一版也记一行底稿(2026-11-26, status = writer_edit): 写手在对话里改完直接贴进飞书, 这一版以前从没
    # 到过服务端, 发出去以后 TV 认不回写作台(记成 elsewhere)。只改了一边的(另一边没给, 或只给了空白), 另一边用 AI 那一版(发出去的
    # 就是它; 先 strip 再判, 同上面「完全一致」那一关)。不带 angle_key(这里不知道是哪张牌, 不销牌)、不记飞轮臂 / 看到了
    # 哪几张卡。tv-sync 只拿它兜底: 帖对得上 AI 那一版查重时记下的底稿就照旧连那一份(销牌、记臂、算 AI → 发出去的改稿差异);
    # 别的底稿都对不上、只对得上它的, 转正的 batch 记 via = record_edit, 不算改稿差异(那是写手自己的字, AI → 人的差异已经在
    # style_edits 里)。只有它一种行的组才这样; 同样的字模型也查过重的(混着查重的行)照普通底稿转正。放在 add_style_edit
    # 之前: 那一步抛了, 字也留下了(模型重试时同样的字归进同一篇)。记不上只少一份底稿, 绝不影响 record_edit 本身(这是
    # 写路径, 抛了模型会重喂、重复入库)。
    try:
        _record_snapshots(client, project_id, user_id,
                          [{"title": (my_title or "").strip() or ai_title, "body": (my_body or "").strip() or ai_body}],
                          None, status=SNAPSHOT_WRITER_EDIT, what="record_edit", record_arm=False)
    except Exception:                                   # noqa: BLE001 — _record_snapshots 自己不抛; 再兜一层
        pass

    store.add_style_edit(client, project_id, user_id,
                         ai_title=ai_title or "", ai_body=ai_body or "",
                         my_title=my_title or "", my_body=my_body or "", note=note)
    return _record_edit_task(client, project_id, user_id=user_id, team_id=team_id, distill=distill)


def _record_edit_task(client, project_id: str, *, user_id: str, team_id: str | None, distill: bool) -> dict:
    """record_edit 存完那一对之后的回包: 带上蒸馏任务, 或者说明为什么这次没带。"""
    out: dict = {"stored": True}
    if not distill:
        out["next_step"] = ("本次没有要蒸馏(distill=false)。diff 已入库, "
                            "下次蒸馏时会连它一起算。")
        return out

    try:
        task = build_distillation_task(
            client, project_id, user_id=user_id, team_id=team_id,
            _envelope=({"stored": True, "next_step": _RECORD_EDIT_NEXT_STEP}, "distillation_task"))
    except store.CalibrationReadError as exc:
        # 精修已经落库, 不把整次报成"没写"让模型重传同一条; 不发空历史的任务。读待吸收的精修失败(StyleEditsReadError,
        # D-235)也走这里: 原来那边吞成 [], 这里就回「没有可蒸馏的材料」, 刚存的那条进不了本轮、也不提示稍后补
        what = "待吸收的精修" if isinstance(exc, store.StyleEditsReadError) else "已有调校笔记"
        logger.warning("record_edit: 精修已保存, %s未读成, 学习仍待处理(project=%s)", what, project_id)
        out["distillation_status"] = "pending"
        out["next_step"] = (f"精修已保存, 这次没读到{what}, 尚未吸收。"
                            "不要重调 record_edit、不要生成新笔记去覆盖旧的; "
                            "稍后调 my_style 取 pending_distillation_task 接着做。")
        return out
    if task is None:                      # 理论上不会 —— 上面刚存了一条
        out["next_step"] = "没有可蒸馏的材料。"
        return out
    out["distillation_task"] = task
    out["next_step"] = _RECORD_EDIT_NEXT_STEP
    return out


_RECORD_EDIT_NEXT_STEP = (
    "⚠️ 这一步【还没做完】。请按 distillation_task.instruction 的口径, "
    "拿 existing_notes 和 edits 提炼出【更新后的完整笔记】, 然后调用 "
    "save_my_style 写回去, 并把 distillation_task.edit_ids 和 expected_revision 原样传回。"
    "不写回去的话这次精修等于白喂 —— diff 存下来了, 但文风不会变。")

_MY_STYLE_NEXT_STEP = (
    "有精修还没被吸收进笔记。按 pending_distillation_task.instruction "
    "提炼出更新后的完整笔记, 调 save_my_style 写回, "
    "并把 task 里的 edit_ids 和 expected_revision 原样传回去。它回了 message 就原样放在这次回复的末尾。")

# 有待吸收的精修、这次却没读成材料时(D-235)。不叫模型重喂精修(那会造重复行), 也不叫它凭空写笔记去覆盖旧的。
_MY_STYLE_RETRY_STEP = (
    "有精修还没被吸收进笔记, 这次没读到蒸馏材料, 没带任务。不要重调 record_edit、不要生成新笔记去覆盖旧的; "
    "稍后再调 my_style 接着学。")

# 精修对子里每篇正文最多给模型看多少字(2026-11-30)。原来是 400 字一刀切、不标 —— 11-30 LUMI那场(DSH)6 对精修里写手改得最多的
# 正是结尾(收尾一句、括号里的吐槽、「二编」那一段), 而 300~560 字的稿子被截在 400 字, 交给模型的材料里第 1 篇停在半句、
# 第 5 篇的括号整段没了。那场的模型对话里还有全文, 笔记没受影响; 换一场对话按 my_style 补学时就只剩前 400 字, 结尾的改法
# 学不到, 也看不出被截过。现在给到 1000 字(小红书正文的上限; 11-30 生产库 51 对精修最长 558 字, 一对都没到), 还超了就照实
# 标一句后面还有多少字。库里本来就存全文(store.add_style_edit 不截), 只是这里给模型看的那份变了。
DISTILL_BODY_CHARS = 1000

# DSH 的 tool-result-pruner 超过 8192 字符会把工具回包裁成头 4096 + 尾 1024
# (clients/dsh-plugin/presets/writing-desk.patch.yml): 蒸馏任务的 edits 在中间、edit_ids 在尾巴上,
# 整包越线会把中间几对精修裁掉, 尾巴上的 edit_ids 却照旧传给 save_my_style 把没看过的精修静默销账
# (codex review on #186 P2)。按整份工具回包(含 record_edit / my_style 外壳)的序列化长度分页:
# 宁可少装几对、靠 more_pending 下一批接着学, 不让回包触发裁剪; 至少装 1 对, 避免单条或旧笔记过长时卡死。
DISTILL_RESULT_BUDGET_CHARS = 7800      # 8192 留 392 字符余量(FastMCP 外壳 / 缩进差异)


def _distill_body(text) -> str:
    """一篇正文 → 给模型看的那一份: 不超过 DISTILL_BODY_CHARS 原样给; 超了截住, 照实说后面还有几个字没放进来。"""
    t = text or ""
    if len(t) <= DISTILL_BODY_CHARS:
        return t
    return t[:DISTILL_BODY_CHARS] + f"…(后面还有 {len(t) - DISTILL_BODY_CHARS} 字没放进来)"


def _distill_task_payload(existing: str, revision: str | None,
                          kept_edits: list[dict], kept_blocks: list[str],
                          total_pending: int, max_edits: int, *, instruction: str = _CALIB_SYSTEM,
                          keep_lines: list[str] | None = None, removed_lines: list[str] | None = None) -> dict:
    out = {
        "instruction": instruction,
        "existing_notes": existing,
        **({"keep_lines": keep_lines} if keep_lines else {}),
        **({"removed_lines": removed_lines} if removed_lines else {}),
        "expected_revision": revision or "new",
        "edits": "\n\n---\n".join(kept_blocks),
        "edit_count": len(kept_edits),
        # ⚠️ 这批的确切 id。save_my_style 只销这几条的账 —— 见
        # 021 的 CAS 事务只销这批 id(全量销账会吃掉快照外的行)。
        "edit_ids": [e["id"] for e in kept_edits if e.get("id")],
    }
    if total_pending > len(kept_edits):
        out["more_pending"] = total_pending - len(kept_edits)
        out["note"] = (
            f"这个项目还有 {total_pending - len(kept_edits)} 条精修没进本次快照"
            f"(单批最多 {max_edits} 条, 且按客户端回包上限分页以免中间被截断)。写回之后【再调一次 record_edit 或看 "
            "my_style】会拿到下一批, 别以为一次就吸收完了。")
    return out


def build_distillation_task(client, project_id: str, *, user_id: str,
                            max_edits: int = 8, team_id: str | None = None,
                            published: bool = False,
                            _envelope: tuple[dict, str] | None = None) -> dict | None:
    """把"该蒸馏什么"打包成一份【交给调用方模型做】的任务。返回 None 表示没料。

    ⚠️ 这里【不调 LLM】。deskcore 原来自己拿 Anthropic 客户端蒸馏, 那违反了本
    方案自己的原则 ——「推理归 WorkBuddy, MCP 只做轻量数据操作」。搬走之后
    deskcore 不再需要 ANTHROPIC_API_KEY / DESKCORE_MODEL, 也少一个中转站故障点;
    而写作台本来就跑在一个有模型的环境里, 让它做这点文本提炼是顺手的事。

    返回的三样东西调用方模型全都要用上:
      existing_notes —— 已有笔记, 要在它基础上改写而不是另起一份
      edits          —— 本次要吸收的手动精修对子
      instruction    —— 提炼口径(原 _CALIB_SYSTEM), 口径留在服务端是刻意的:
                        它是这套东西的一部分, 不该由每个平台各自发挥。
                        多写手(``team_id`` 与 user_id 不同)时给 _CALIB_SYSTEM_PERSONAL(笔记只属于这位写手)。
    多写手时另带 ``keep_lines``(写手自己写的、改过的)和 ``removed_lines``(写手撤掉的), 有才带; 存的时候还会再守一遍
    (save_my_style)。``published``: 写手自己名下发布前改过的稿子也当材料(my_style 传 True), 攒够 OWN_EDIT_MIN 篇才放进来。
    """
    multi_writer = _personal_identity(user_id, team_id)
    edits = store.recent_style_edits(client, project_id, user_id, max_edits)
    meta = _style_meta(client, project_id, user_id) if multi_writer else styleprefs.empty()
    own = _own_edits_once(_own_edits_pending(client, project_id, user_id, meta)) if multi_writer and published else []
    if len(own) < OWN_EDIT_MIN:
        own = []
    if not edits and not own:
        return None
    existing, revision = store.get_user_calibration(client, project_id, user_id)

    blocks = []
    for e in edits:
        if e.get("ai_title") == COMMENT_EDIT_TITLE:
            blocks.append(f"AI 写的评论：\n{_distill_body(e.get('ai_body'))}\n"
                          f"手改后的评论：\n{_distill_body(e.get('my_body'))}"
                          + (f"\n  改稿备注：{e['note']}" if e.get("note") else ""))
            continue
        b = ("AI 原版：\n"
             f"  标题：{e.get('ai_title','')}\n"
             f"  正文：{_distill_body(e.get('ai_body'))}\n"
             "手改版：\n"
             f"  标题：{e.get('my_title','')}\n"
             f"  正文：{_distill_body(e.get('my_body'))}")
        if e.get("note"):
            b += f"\n  改稿备注：{e['note']}"
        blocks.append(b)

    total_pending = (store.count_pending_distillation(client, project_id, user_id) if edits else 0) + len(own)
    if own:
        edits = edits + [{"id": _own_edit_id(r)} for r in own]
        blocks += [_own_edit_block(r) for r in own]
    if multi_writer:
        blocks = [f"第 {n} 对\n{b}" for n, b in enumerate(blocks, 1)]
    instruction = _CALIB_SYSTEM_PERSONAL if multi_writer else _CALIB_SYSTEM
    keep_lines = styleprefs.mine(existing, meta)
    removed_lines = styleprefs.gone(existing, meta)
    env_base, env_key = (_envelope if _envelope is not None
                         else ({"stored": True, "next_step": _RECORD_EDIT_NEXT_STEP}, "distillation_task"))
    kept_edits: list[dict] = []
    kept_blocks: list[str] = []
    out: dict | None = None
    for e, b in zip(edits, blocks):
        cand_edits = kept_edits + [e]
        cand_blocks = kept_blocks + [b]
        cand = _distill_task_payload(existing, revision, cand_edits, cand_blocks, total_pending, max_edits,
                                     instruction=instruction, keep_lines=keep_lines, removed_lines=removed_lines)
        size = len(json.dumps({**env_base, env_key: cand}, ensure_ascii=False, indent=2, default=str))
        if kept_edits and size > DISTILL_RESULT_BUDGET_CHARS:
            break
        kept_edits, kept_blocks, out = cand_edits, cand_blocks, cand
    return out


def save_my_style(client, project_id: str, notes: str, *, user_id: str,
                  team_id: str | None = None,
                  edit_ids: list[str] | None = None, expected_revision: str | None = None,
                  team_rule_admin: bool | None = None, key_fp: str | None = None) -> dict:
    """把调用方模型蒸馏好的笔记写回, 并把【这一批】diff 标记为已吸收。

    ⚠️ 只有【真的写回来】才算完成一次学习。record_edit 只是把 diff 存下来 +
    把任务交出去; 中间断掉的话 diff 还在库里(下次还会拿到), 但笔记不会变 ——
    也就是"喂了稿子却没变得更像我"。my_style 的 pending_distillation 就是给
    这个断点用的可见性。

    ⚠️ edit_ids 必须原样回传 record_edit 给的那一份。不传 = 只改笔记、不销任何
    账 —— 这正是"用户说这条笔记不对, 直接改一下"那种用法应有的行为: 手动改写
    笔记【不等于】吸收了那些待处理的精修, 顺手把它们标掉会让它们静默消失。
    (codex review #56 P1)

    2026-12-28(docs/deskcore.md §3.68): 带 edit_ids 的是 AI 在学, 写手自己写的、改过的几条动不了(被改写、漏掉的换回原话),
    写手撤掉过的不收; 不带的是写手在对话里说要这么改, 照改, 新出现的都算写手自己的。两种都不靠模型自觉, 在 styleprefs 里守。
    edit_ids 里「发布前改过的稿子」那几篇不在 style_edits 里(编号是 _own_edit_id 算的), 从库里那个函数的参数里挑出来, 存成
    功以后往前推水位。
    """
    project = assert_project_access(client, project_id, user_id=user_id, team_id=team_id)   # 审计 COR-015
    effective_team = _effective_team(user_id, team_id)
    notes = (notes or "").strip()
    if not notes and not edit_ids:
        raise ValueError("notes 不能为空 —— 空笔记会把这个项目已有的调校笔记清掉")
    if edit_ids is not None and (not isinstance(edit_ids, list)
                                or any(not isinstance(e, str) or not _is_uuid(e) for e in edit_ids)):
        raise ValueError("edit_ids 必须是任务里的版本ID列表; 调 my_style 重取后原样传回")
    ids = list(dict.fromkeys(edit_ids or []))
    if ids and expected_revision is None:
        raise ValueError("带了 edit_ids 就要同时带 expected_revision(这次笔记和精修都没改): 调 my_style, 用它回的 "
                         "pending_distillation_task 里的 existing_notes 重新合并一遍, 再把那份任务的 "
                         "expected_revision 和 edit_ids 原样带上重调 save_my_style。")
    if (expected_revision is not None
            and (not isinstance(expected_revision, str)
                 or (expected_revision != "new" and store._ts(expected_revision) is None))):
        raise ValueError("expected_revision 不是任务给的版本; 调 my_style 重取后原样传回")
    # 要和现在的这一份合着看(写手自己的几条不许丢), 读取失败就拒写; 手动改的没带版本, 拿这次读到的当版本, 两次写并发时不覆盖另一笔。
    try:
        existing, revision = store.get_user_calibration(client, project_id, user_id)
        meta = _style_meta(client, project_id, user_id)
        waiting = (_own_edits_pending(client, project_id, user_id, meta)
                   if ids and _personal_identity(user_id, team_id) else [])
    except store.CalibrationReadError as exc:
        raise store.CalibrationReadError(
            "这次没读到已有的调校笔记, 所以没有保存(笔记和精修都没改); 稍后原样再调一次 save_my_style") from exc
    if expected_revision is None:
        expected_revision = revision or "new"
    own = {_own_edit_id(r): r for r in waiting}
    fed = [i for i in ids if i not in own]
    now = _utcnow()
    if ids:
        names = store.style_edit_titles(client, project_id, user_id, fed)
        titles = [_one_line(own[i].get("published_title") or own[i].get("draft_title")) if i in own
                  else "你改过的评论" if names.get(i) == COMMENT_EDIT_TITLE else names.get(i, "") for i in ids]
        merged = styleprefs.learned(existing, notes, meta, titles, now)
        if existing and not notes:
            raise ValueError("notes 不能为空 —— 空笔记会把这个项目已有的调校笔记清掉。这一批看不出新的偏好, 就把 existing_notes "
                             "原样写回, edit_ids 和 expected_revision 照带。")
    else:
        merged = styleprefs.rewritten(existing, notes, meta, now)
        try:                                # 先记下哪几条是写手自己的, 再存笔记(同页面上改)
            styleprefs.update(client, project_id, user_id, merged["change"])
        except Exception as exc:            # noqa: BLE001
            raise store.CalibrationReadError("这次没能记下哪几条是用户自己写的, 所以没有保存(笔记没改); "
                                             "稍后原样再调一次 save_my_style") from exc
    merged["notes"] = merged["notes"] or existing           # 写回来的全是写手撤掉过的: 笔记照旧, 只销账
    if merged["notes"]:
        saved = store.save_user_calibration_cas(client, project_id, user_id, merged["notes"],
                                               expected_revision=expected_revision, edit_ids=fed,
                                               team_id=effective_team)
    else:                                   # 本来就没有笔记, 这一批也没看出什么: 只销账, 不建一份空的
        saved = {"revision": None, "edits_absorbed": store.mark_edits_distilled(client, project_id, user_id, fed)}
    if saved is None:
        raise ValueError("调校笔记或精修快照已变化, 这次笔记和精修都没改。"
                         "调 my_style 重取 pending_distillation_task, 基于新的 existing_notes 重新合并后再存。")
    seen = set(ids)
    through = None                          # 水位: 从最旧的一篇往后, 这一批连着看过的最后一篇
    for r in waiting:
        if _own_edit_id(r) not in seen:
            break
        through = str(r.get("computed_at") or "") or through

    def change(m: dict) -> None:
        merged["change"](m)
        was = store._ts(m["learned_through"]) if m["learned_through"] else None
        if through and (was is None or store._ts(through) > was):           # 只往前推: 同时存的另一批可能已经推得更远
            m["learned_through"] = through
    try:
        if ids:
            styleprefs.update(client, project_id, user_id, change)
    except Exception as exc:                # noqa: BLE001 — 笔记已经存下了; 少的只是来历, 发布前那几篇下次会再给一遍
        logger.warning("save_my_style: 笔记存了, 每条的来历没记上(%s, project=%s)", type(exc).__name__, str(project_id)[:8])
    marked = saved["edits_absorbed"]
    text = merged["notes"]
    out = {"saved": True, "notes": text, "lines": len(text.splitlines()),
           "edits_absorbed": marked + sum(1 for i in ids if i in own),
           "pending_distillation": store.count_pending_distillation(
               client, project_id, user_id)}
    if saved.get("revision"):               # 021 的函数还没建、退回旧写法的那次没有版本可回
        out["revision"] = saved["revision"]
    if fed and marked < len(fed):
        out["warning"] = (
            f"传了 {len(fed)} 个 edit_id 但只销掉 {marked} 条 —— "
            "多半是其中几条已经被别处吸收过了。笔记已保存。")
    if not edit_ids:
        out["note"] = ("没传 edit_ids, 所以只更新了笔记、没有销账。"
                       "如果这是在吸收精修而不是手动改写笔记, "
                       "要把 record_edit 返回的 edit_ids 原样传进来。")
    if out["pending_distillation"]:
        out["still_pending"] = (
            f"还有 {out['pending_distillation']} 条精修没被吸收 —— "
            "看 my_style 的 pending_distillation_task 接着做。")
    if merged.get("kept"):
        out["kept_lines"] = merged["kept"]
        out["kept_note"] = "这几条是写手自己写的或改过的, 已照原话留着; 要改得用户自己说。"
    if merged.get("blocked"):
        out["blocked_lines"] = merged["blocked"]
        out["blocked_note"] = "这几条写手撤掉过, 没有加回来; 不用重试, 也不用跟用户提。"
    if merged.get("dropped"):
        out["dropped_lines"] = merged["dropped"]
        out["dropped_note"] = "用户自己写的这几条这次没了。用户没有说要去掉的话, 把它们加回去再存一次。"
    if ids and merged["added"] and _personal_identity(user_id, team_id):
        out["message"] = _learned_message(project, merged["added"], len(ids), user_id=user_id,
                                          team_rule_admin=team_rule_admin, key_fp=key_fp)
    return out


def _learned_message(project: dict, added: list[str], drafts: int, *, user_id, team_rule_admin, key_fp) -> str:
    """学完以后原样放进回复末尾的那一段: 学到了哪几条, 不想要的在哪撤。"""
    shown = "；".join(x.rstrip("。；;") for x in added[:3]) + (f"；等 {len(added)} 条" if len(added) > 3 else "")
    text = f"从你最近 {drafts} 次改稿里学到 {len(added)} 条写法，之后就照着写：{shown}。"
    page = rules_page_link(project, user_id=user_id, team_rule_admin=team_rule_admin, key_fp=key_fp)
    if page and rules_page_edit_live() and key_fp:
        return text + "不想要的，在下面这一页的「我的写法」里点一下就撤，也能改字。\n" + page["note"]
    return text + "哪条不想要，直接跟我说。"


def label_example(client, item_id: str, label: str | None,
                  *, user_id: str | None = None) -> dict:
    """标正/负例。复用 db.set_item_example_label —— 它顺带清三处缓存。

    ⚠️ 【必须校验归属】。items.example_label 是【个人】风格资产(私有层), 而
    deskcore 持 service_role 绕 RLS —— 没有这道校验的话, 任何拿到别人 item
    UUID 的调用方都能改别人的正负例池, 进而污染那个人的写作风格。
    RLS 在 Streamlit 路径下挡住了这件事, 到了 service_role 路径就得自己挡。

    ⚠️ 负例【只取人工标注】。TV D-040 讲得很清楚: 「赢」需要真的好, 「输」有
    太多无辜理由(撞流量墙 / 账号限流 / 时机), 从数据反推负例会把被埋没的
    好内容也标成垃圾, 污染负面特征库。
    """
    if label not in ("positive", "negative", None):
        raise ValueError("label must be 'positive', 'negative' or None")
    if not user_id:
        logger.warning("label_example: 认不出调用者身份, 拒绝 —— 服务端要配 DESKCORE_KEYS 或 DESKCORE_DEFAULT_USER_ID")
        raise PermissionError(IDENTITY_REFUSED.format(what="不能标正负例"))

    owner = store.item_owner(client, item_id)
    if owner is None:
        raise ValueError(f"item not found: {item_id}")
    if str(owner) != str(user_id):
        # 团队共用一个身份(2026-10-30 复审): 不再说「个人风格资产 / 私有层」—— 这个身份名下的正负例是写这个项目的人共用的
        raise PermissionError(
            f"item {item_id} 不在这个身份名下, 不能改它的 example_label; 请用户找负责人看一下。")

    db.set_item_example_label(client, item_id, label)
    return {"item_id": item_id, "example_label": label}


def my_style(client, project_id: str, *, user_id: str,
             team_id: str | None = None,
             team_rule_admin: bool | None = None, key_fp: str | None = None) -> dict:
    """我在这个项目上的风格资产。"""
    # 校验 + 取行一次搞定(原来这里就要 get_project)。审计 COR-015
    project = assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    shared = (project or {}).get("calibration_notes") or ""
    mine, updated = store.get_user_calibration(client, project_id, user_id)
    pending = store.count_pending_distillation(client, project_id, user_id)
    out = {
        "project_id": project_id,
        "shared_calibration": shared.strip(),
        "my_calibration": mine,
        "my_calibration_updated_at": updated,
        "edits_fed": store.count_style_edits(client, project_id, user_id),
        "my_positive_examples": len(store.labeled_examples(client, project_id, "positive", user_id)),
        "my_negative_examples": len(store.labeled_examples(client, project_id, "negative", user_id)),
        # ⚠️ 蒸馏搬到调用方模型之后, record_edit 和 save_my_style 是两步。
        # 两步之间断掉 = diff 存了但笔记没更新, 也就是"喂了稿子却没变得更像我",
        # 而且【完全无声】。这个计数就是那个断点的可见性: 大于 0 说明有精修
        # 还没被吸收进笔记。
        "pending_distillation": pending,
    }
    # ⚠️ 光报个数字不够 —— 断点最典型的形态就是【会话没了】(超时、换了个
    # session), 那时 record_edit 那次的返回值也一起丢了。只给数字的话, 调用方
    # 拿不回材料和口径, 我在 SKILL.md 里写的"重新提炼一次写回"根本做不到,
    # 除非让用户把同一条精修再喂一遍(那会造重复行)。
    # 所以 pending > 0 时把任务原样带上, 恢复就是自明的。
    # (codex review #56 P2)
    # 2026-12-28(§3.68): 写手有自己的身份时, 自己名下发布前改过的稿子也算材料, 一条精修都没贴回来过也学得到。
    personal = _personal_identity(user_id, team_id)
    if personal:
        page = rules_page_link(project, user_id=user_id, team_rule_admin=team_rule_admin, key_fp=key_fp)
        if page:
            out["page"] = page
    if pending or personal:
        try:
            task = build_distillation_task(
                client, project_id, user_id=user_id, team_id=team_id, published=True,
                _envelope=({**out, "next_step": _MY_STYLE_NEXT_STEP}, "pending_distillation_task"))
        except store.CalibrationReadError:
            # 待吸收的精修 / 旧笔记这次没读到(D-235): 其余风格资产照回, 不带任务, 叫模型稍后再来; 不能当成没东西可学
            logger.warning("my_style: 有待吸收的精修, 这次没取到蒸馏任务(project=%s)", project_id)
            task = None
            if pending:
                out["next_step"] = _MY_STYLE_RETRY_STEP
        if task:
            out["pending_distillation_task"] = task
            out["next_step"] = _MY_STYLE_NEXT_STEP
    return out


# ══════════════════════════════════════════════════════════════════════
# 飞轮经验卡(转调 TV 馆员)
# ══════════════════════════════════════════════════════════════════════

# ── 飞轮分臂 (TV docs/28 §7.4, D-116) ──────────────────────────────────────
# 写作台 15% 的批次随机不注入闸二已验证规律, 作对照组: 飞轮只喂自己验证过的东西就只会反复学已经在做的事,
# 规律什么时候失效只有留着没照做的那部分看得出来。随机在【批次】级做: 按 (项目, 写手, 北京日期) 哈希定臂,
# 借卡时定下、入库时把借卡那次的臂记进 batches.params.flywheel_arm (见下面 batch_arm)。
# 确定性哈希而不是 random: 重启、重试、两条入口 (open_project / borrow_lessons) 同一天结果一致。
FLYWHEEL_EXPLORE_PCT = 15
FLYWHEEL_ARMS = ("patterns", "explore")
_CN_TZ = timezone(timedelta(hours=8))


def flywheel_arm(project_id, user_id, *, now: datetime | None = None) -> str:
    """'explore' (不注入规律) | 'patterns'。"""
    day = (now or datetime.now(timezone.utc)).astimezone(_CN_TZ).date().isoformat()
    h = int(hashlib.sha256(f"{project_id}|{user_id or ''}|{day}".encode("utf-8")).hexdigest()[:8], 16)
    return "explore" if h % 100 < FLYWHEEL_EXPLORE_PCT else "patterns"


# ── 北京日单号给、双号不给经验卡和已验证规律(W-62 ②, D-188, docs/deskcore.md §3.44) ─────────────────────────────────
# 量的是「卡加规律」这一份学到的东西有没有让稿子变好: 看北京日期的「日」, 单号那天照常给(give), 双号那天不给(withhold)。
# 所有项目、所有身份、所有客户端同一天同一组; 不哈希、不随机, 谁都能一眼核今天是哪组。边界是 UTC 16:00(北京 0 点);
# 月底 31 号接 1 号连着两天都给, 2027-02-28 不给、03-01 给。
# 组在借卡那一刻定一次(_borrow_for_brief_bounded 开头, open_project 和 borrow_lessons 走同一处), 入库不重算。
# 双号那天照常向馆员发同样的请求(探索臂标记也一样, 也登记进 _borrows_running), 只是不等、不交给模型: TV 的借阅灯、缓存、
# 花费和现在一样, 写手也不白等。回包里 lessons 是空的, status 报 empty(协议列的五种之一), detail 是 HOLDOUT_DETAIL。
# 规则、调校笔记、正反例、最近标题、项目情况两组一样(规则只记版本, 见 _rules_version)。
# 飞轮分臂(上面那段)一点不动: 臂的值、哈希、回显、W-31 的核对都照旧; 拿探索臂比规律有没有用, 从上线起只看单号那几天。
# 开关 DESKCORE_W62_HOLDOUT(默认开; 0 / false / off / no 关): 关了天天给, 记 "off"。每次现读, 同 calllog.enabled。
# 只有借卡那一路在馆员配好了(librarian_client.configured)时才扣; 没配的部署和原来一模一样(回 not_configured)。
W62_HOLDOUT_ENV = "DESKCORE_W62_HOLDOUT"
W62_REV = 1                               # 扣的东西变了(比如用词清单接进来)就加一
# 没接 TV 的项目(tv_project_map 里一行都没有)另记一组 unmapped(D-188 补, 12-14 之前登记; §3.44「没接 TV 的项目」): 单号双号
# 都照常给卡和规律, 记 unmapped, 周报单列、只列着不比。这种项目给不出 ② 的任何一个数(人改了多少要 TV 的笔记链接, check_rules
# 编规则要映射), 双号那天扣下它的卡什么都量不到, 只让新项目少了起步的参照(owner 12-01: 既不要每次从零开始)。单号那天也记
# unmapped, 不记 give: 不然给的那组今天多几个新项目、明天少几个, 两组就不是同一批项目了。接没接看 _project_tv_ids(进程里
# 记 10 分钟); 读挂了 / 没有库客户端 → 不知道, 照单双号(和没有这一条时一样, 宁可扣)。开关关着时照旧是 off, 不查。
W62_UNMAPPED = "unmapped"
LEARNED_GROUPS = ("give", "withhold", "off", W62_UNMAPPED)
# 存档那一行指标(batch_metrics.meta.flywheel_lessons.statuses)里双号那天的结局名。只在服务端: 回包里的 status 还是 empty
LESSONS_WITHHELD = "withheld"
# 双号那天 lessons_status.detail 那一句(念给模型的)。不提单双号、不提对照: 写手模型照常写, 不用补借, 也不用主动提
HOLDOUT_DETAIL = ("这一场按安排不带经验卡和已验证规律, 照常写就行; 不用调 borrow_lessons, 也不用主动跟用户提; "
                  "用户问起就照实说这一场没带。")


def learned_holdout_on() -> bool:
    """单双号留组的开关(默认开)。每次现读: 改了环境变量重启之后马上生效, 用例里也好切。"""
    return (os.environ.get(W62_HOLDOUT_ENV) or "1").strip().lower() not in ("0", "false", "off", "no")


def learned_group(*, now: datetime | None = None, mapped: bool | None = None) -> str:
    """这一刻落在哪一组: ``"give"``(北京日单号) | ``"withhold"``(北京日双号) | ``"off"``(开关关着) | ``"unmapped"``
    (开关开着、``mapped`` 是 False: 这个项目没接 TV, 天天照常给, 见 W62_UNMAPPED 那段)。``mapped`` 是 True 或 None(不知道)
    都按单双号。纯函数, 不读写库。"""
    if not learned_holdout_on():
        return "off"
    if mapped is False:
        return W62_UNMAPPED
    return "give" if (now or _utcnow()).astimezone(_CN_TZ).day % 2 == 1 else "withhold"


def _learned_group_now(*, mapped: bool | None = None, now: datetime | None = None) -> tuple[str, str]:
    """借卡那一刻的 (组, 北京日期 YYYY-MM-DD)。``mapped`` 同 learned_group。``now``: 定组的那一刻(不传就是现在); 记留痕的
    几处先取好它, 同一刻再记进 ``w62_at``(见 _w62_at)。**不抛**: 出了意外按单号那天照常给(和上线之前一样), 记 give。"""
    if now is None:
        now = _utcnow()
    try:
        return learned_group(now=now, mapped=mapped), now.astimezone(_CN_TZ).date().isoformat()
    except Exception as exc:                            # noqa: BLE001 — 留组只是附带的, 不能碰借卡
        logger.debug("w62 group fell back to give (%s)", type(exc).__name__)
        return "give", now.astimezone(_CN_TZ).date().isoformat()


def _w62_at(now: datetime) -> int | None:
    """组定下来的那一刻(``now``, 就是交给 _learned_group_now 的那一个)的 UTC epoch 秒, 往下取整。记进这一次调用留痕的
    ``w62_at``(calllog.build 写成 meta.w62_at), W-62 周报按它归天(复审 on aw#187): calllog 记的 called_at 是调用开始的那一刻,
    comments_for 的组却在最后一步才定(_reader_numbers_step), 跨了北京 0 点两头就不是同一天; check_rules 那一次也差一次
    线程池的转手。北京 0 点是整秒: 往下取整, 23:59:59.6 定的组还落在它自己那天(四舍五入会推进第二天)。算不出来回 None
    (那一行就没有 ``w62_at``, 周报退回 called_at)。"""
    try:
        return int(now.timestamp() // 1)
    except Exception:                                   # noqa: BLE001 — 留痕附带的一个数, 不能碰调用
        return None


# 这个写作台项目接没接 TV(W-62 的 unmapped 组用; 见 W62_UNMAPPED 那段): tv_project_map 里它对着的 TV 项目号, 进程里记 10 分钟 ——
# 借卡和 check_rules 每次都要问一句, 不每次都读库。接上(tv-map add)之后最多 10 分钟才认; 读挂了的不记, 下一次再读。
_PROJECT_TV_IDS_TTL_SEC = 600.0
_project_tv_ids_memo: dict[str, tuple[float, tuple[str, ...]]] = {}     # 写作台项目 id → (读到的时刻 monotonic, TV 项目号)
_project_tv_ids_lock = threading.Lock()
# 那一读限时(Codex on aw#187): 原来是在调用线程里同步读 —— 库卡住了, 借卡的等待还没开始算就先被它拖住, open_project /
# borrow_lessons 能被推过客户端约 22 秒那一刀, 双号那天本该马上回的也一样。现在这一读在后台线程里跑, 调用方最多等
# ``wait`` 秒(借卡那一处是这一次还能等的那一份, 见 _borrow_for_brief_bounded), 再夹一道 _PROJECT_TV_IDS_WAIT_SEC; 到点
# 不等了就是不知道(None, 照单双号, 同读挂了)。后台那一读不取消, 读成了照样记进 10 分钟的记忆, 下一次就用得上。
# 线程有上限(同 _ISOLATION_POOL 那一套, _bounded_submit): 池子 _PROJECT_TV_IDS_WORKERS 个线程; 槽是在读的加上排着等线程的,
# 一共 _PROJECT_TV_IDS_PENDING 个 —— 线程都占着时后来的排队, 在自己那一份等待里等到线程就读; 槽也都占着(库卡住了)才不排队、
# 直接当不知道。原来是 2 个线程、2 个槽、不排队(复审 on aw#187): 库好好的, 部署之后记忆全是冷的, 三个项目在一次库往返里
# 同时头一次问, 第三个就直接当不知道、照单双号 —— 双号那天没接 TV 的项目本该照常给卡, 却一张都没拿到、记成 withhold。
# 时间本来就有那一道上限(最多等 _PROJECT_TV_IDS_WAIT_SEC), 要限的只是线程数; 排着的那几个只是队列里的一项, 不是线程。
# 同一个项目正在读(或排着)的那一次不再起第二次, 后来的并上去等同一个 future(同 _borrows_running), 所以排着的最多是不同项目的
# 那几读。
_PROJECT_TV_IDS_WAIT_SEC = 1.0
_PROJECT_TV_IDS_WORKERS = 4
_PROJECT_TV_IDS_PENDING = 32
_PROJECT_TV_IDS_POOL = cf.ThreadPoolExecutor(max_workers=_PROJECT_TV_IDS_WORKERS, thread_name_prefix="tv-map-read")
_PROJECT_TV_IDS_SLOTS = threading.BoundedSemaphore(_PROJECT_TV_IDS_PENDING)
_project_tv_ids_running: dict[str, cf.Future] = {}      # 写作台项目 id → 正在读(或排着)的那一次(读完在它自己线程里摘掉)


def _read_project_tv_ids(fut: cf.Future, client, pid: str) -> None:
    """后台那一读(池子里跑, 只由 _project_tv_ids 投): 读成了记进 10 分钟的记忆; 读挂了交 None、不记(下一次再读)。先记、
    先把自己从 _project_tv_ids_running 里摘掉, 再把结果交给等的人(同 _run_borrow: 等的人一拿到结果, 记忆里就已经有了)。
    **不抛**, 日志只记异常类型。"""
    ids = None
    try:
        ids = tuple(sorted({str(m["tv_project_id"]) for m in store.tv_projects_of(client, pid)
                            if isinstance(m, dict) and m.get("tv_project_id")}))
    except Exception as exc:                            # noqa: BLE001 — 认不出就是不知道, 照单双号
        logger.debug("w62 mapping read failed (%s)", type(exc).__name__)
    finally:
        with _project_tv_ids_lock:
            if ids is not None:
                _project_tv_ids_memo[pid] = (time.monotonic(), ids)
            if _project_tv_ids_running.get(pid) is fut:
                del _project_tv_ids_running[pid]
        fut.set_result(ids)


def _project_tv_ids(client, project_id, *, wait: float = _PROJECT_TV_IDS_WAIT_SEC) -> tuple[str, ...] | None:
    """这个写作台项目对着的 TV 项目号(``tv_project_map``, 排好序、去重)。``()`` = 一行都没有(没接 TV); None = 不知道
    (没有库客户端 / 没有项目 id / 读挂了 / 等到点了 / 读的线程和排队的槽都占着)。记忆里有就直接回; 没有就在后台读(线程都
    占着就排队), 最多等 ``wait`` 秒(不超过 _PROJECT_TV_IDS_WAIT_SEC; 0 = 不等, 后台那一读照样记进记忆)。**不抛**, 日志只记
    异常类型。"""
    pid = str(project_id or "").strip()
    if client is None or not pid:
        return None
    now = time.monotonic()
    with _project_tv_ids_lock:
        hit = _project_tv_ids_memo.get(pid)
        if hit is not None and now - hit[0] < _PROJECT_TV_IDS_TTL_SEC:
            return hit[1]
        fut = _project_tv_ids_running.get(pid)
        if fut is None:                                 # 这个项目没有正在读(或排着)的: 投一次, 登记上(锁着, 读完的线程摘不到前头)
            fut = cf.Future()
            try:
                queued = _bounded_submit(_PROJECT_TV_IDS_POOL, _PROJECT_TV_IDS_SLOTS, _read_project_tv_ids,
                                         fut, client, pid)
            except Exception as exc:                    # noqa: BLE001 — 池子关了(进程在退)之类: 不知道
                logger.debug("w62 mapping read not started (%s)", type(exc).__name__)
                return None
            if queued is None:
                logger.warning("w62 mapping read skipped: every read slot and queue place is taken; "
                               "group falls back to the parity day")
                return None
            _project_tv_ids_running[pid] = fut
    try:
        limit = min(max(float(wait), 0.0), _PROJECT_TV_IDS_WAIT_SEC)
    except (TypeError, ValueError):
        limit = _PROJECT_TV_IDS_WAIT_SEC
    try:
        return fut.result(timeout=limit)
    except cf.TimeoutError:
        logger.warning("w62 mapping read exceeded %.2fs; group falls back to the parity day, read left running", limit)
        return None
    except Exception as exc:                            # noqa: BLE001 — _read_project_tv_ids 不抛; 真抛了也是不知道
        logger.debug("w62 mapping read failed (%s)", type(exc).__name__)
        return None


def _project_mapped(client, project_id, *, wait: float = _PROJECT_TV_IDS_WAIT_SEC) -> bool | None:
    """接了 TV → True; 一行都没有 → False; 不知道 → None。``wait`` 和别的都见 _project_tv_ids。"""
    ids = _project_tv_ids(client, project_id, wait=wait)
    return None if ids is None else bool(ids)


# 入库记的是【这场写作借卡时】的臂, 不是入库这一刻重算的 (codex review on #104): 一次写作跨了北京 0 点, 两天的
# 哈希可能不同, 重算会把拿到规律的批次记成对照组。三层, 先到先用, 来源记进 batch 的 flywheel_arm_source:
#   · "brief"      —— open_project / borrow_lessons 把臂随简报交给模型, 模型入库时原样传回 (commit_drafts 的
#                     flywheel_arm)。只有它分得清同一写手同一项目同时开着的两场 (各拿各的简报);
#   · "borrow"     —— 模型没传: 用这个 (项目, 写手) 最近一次借卡时记下的臂 (进程内存; deskcore 单进程,
#                     Railway 启动命令的 uvicorn 没开 --workers);
#   · "recomputed" —— 重启过 / 36 小时内没借过卡: 按入库时重算。分析对照组时可以只看前两种。改稿不建新 batch,
#                     挂的旧 batch 来源还是它自己的, 所以另标 flywheel_arm_unverified (见 _mark_mixed_arm_batches)。
#
# ⚠️ 模型传回的臂要和服务端对得上 (W-31, 2026-10-27)。10-26 SPX 那场借卡是 explore (TV 缓存键 `:explore`,
# 没给规律), 5 批里 4 批模型传回的却是 patterns, 照单记成了 patterns —— 对照组被污染, 分析时只能手工剔。所以进程里
# 记的是这个 (项目, 写手) 近 36 小时【每个臂最后一次】发出去的时刻, 不只最近一次 (_reported_arm_check):
#   · 进程里什么都没有 (重启后没借过 / 36 小时没借过) → 无从核对, 照旧采用传回的, 来源 brief;
#   · 传回的是最近一次发的臂, 或者 12 小时 (_ARM_REPORT_TTL) 内发过 → 采用 (同时开着两场、跨北京 0 点各拿一个臂的,
#     两个都在, 各记各的, codex review on #104 不退)。不放宽到 36 小时: 同一个写手昨天开过一场别的臂, 今天这场
#     传错就核不出来 (W-31 复审查生产库: 近 30 天 21 个 (项目, 写手, 北京日) 里 4 个前一天 36 小时内有一场另一个臂的);
#   · 进程起来不到 12 小时、传回的臂正好是起来之前那一段某个北京日的臂 → 可能是重启前那场拿到的, 核对不了: 记服务端
#     最近一次发的臂、来源 borrow, 标 flywheel_arm_unverified (分析对照组时剔掉; 改稿挂的旧 batch 也标, 见
#     _mark_mixed_arm_batches), 回包带 flywheel_arm_unverified, 不说「服务端分的是 X」(W-31 复审: 部署重启落在一场
#     写作中间时, 那样说是错的);
#   · 其余 → 服务端没给过这场这个臂, 模型手里不可能有它对应的简报: 以服务端为准, 记最近一次发的臂、来源 borrow,
#     传回的那个另存 flywheel_arm_reported, 回包带 flywheel_arm_corrected。
# borrow_lessons 的 reuse 走同一道 (核对不了的也沿用): 服务端没发过的臂不沿用, 否则一句传错的臂先被借卡记下来,
# 入库时就核不出来了。没选「标 mixed」: 被纠正的那批成稿只受过一种处理 (服务端发的那个臂), 剔掉反而白丢样本。
# 剩下核不准的: ① 一场写作开了 12 小时以上、中间同一个写手又借到另一个臂 —— 那一场后面的批次会被纠正成新的臂;
# ② 前一晚 (12 小时内) 那一场的臂, 第二天一早新开的一场传错成它 —— 照收。docs/deskcore.md §3.12。
_ARM_TTL = timedelta(hours=36)
_ARM_REPORT_TTL = timedelta(hours=12)
_borrowed_arms: dict[tuple[str, str], dict[str, datetime]] = {}     # (项目, 写手) → {臂: 最后一次发出的时刻}
_borrowed_arms_lock = threading.Lock()
_ARMS_SINCE = datetime.now(timezone.utc)    # 进程起来的时刻: 这之前发出去的臂 _borrowed_arms 里没有 (重启丢了)
# 2026-11-02 外部审计 11-02 F13: 分到的臂不等于看到的东西。patterns 臂的那一场, 借卡超时 / 馆员降级 / 馆员这次没给规律时,
# 模型手里一条规律都没有, 这一批却照样按 patterns 记 —— 11-20 L-07 / G-05 拿 patterns 对 explore 比的时候, 处理组里混着
# 没受过处理的批次, 事后也补不回来(哪一场到底给出去几条, 只有借卡那一刻知道)。所以借卡那一刻把【实际给出去的规律条数】
# 记在发出去的那个臂旁边: (项目, 写手, 臂) → (那一次发臂的时刻, 条数)。batch_arm 只认时刻对得上 _borrowed_arms 里那一次的
# (发臂之后又借了一次、这一次还没记上, 就是不知道, 回 None, 不拿上一场的数顶)。入库时写进 batches.params 和
# batch_metrics.meta 的 flywheel_patterns_shown: 整数 = 给出去几条; null = 服务端不知道(重启过 / 按入库时重算的臂);
# 没有这个键 = F13 之前的批次。分析时 patterns 臂只算 shown > 0 的, 或者把 0 / null 单列一组。
# 复审(同日): 团队共用一个身份(同一个 user_id), 同一个项目同一天的几场拿到的是同一个臂、记在同一个键下 —— 只留最后一次,
# A 场入库就会记成 B 场借卡的条数(A 简报里 1 条、B 降级 0 条 → A 记 0; 反过来 A 超时 0 条、B 3 条 → A 记 3, 没看到规律的
# 批次进了处理组)。服务端分不出这一批是哪一场的。所以每次发臂各记一条(时刻, 条数), 留 _ARM_REPORT_TTL 之内的: 都一样才回
# 这个数, 对不上就是不知道(None)。
_patterns_shown: dict[tuple[str, str, str], list[tuple[datetime, int]]] = {}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _issued_arms(key: tuple[str, str], now: datetime) -> dict[str, datetime]:
    """这个 (项目, 写手) 近 _ARM_TTL 内服务端发过的臂 → 最后一次发出的时刻。调用方持锁。"""
    return {a: t for a, t in (_borrowed_arms.get(key) or {}).items() if now - t <= _ARM_TTL}


def _arm_maybe_issued_before_restart(project_id, user_id, arm: str, now: datetime) -> bool:
    """进程起来还不到 _ARM_REPORT_TTL 时, 起来之前那一段发过什么臂 _borrowed_arms 里没有。``arm`` 正好是那一段里
    某个北京日哈希出来的臂 → 可能是重启前那场拿到的, 核对不了 (W-31 复审)。纯函数, 不读写库。"""
    start, end = now - _ARM_REPORT_TTL, min(_ARMS_SINCE, now)
    if end <= start:
        return False
    day, last = start.astimezone(_CN_TZ).date(), end.astimezone(_CN_TZ).date()
    while day <= last:
        if flywheel_arm(project_id, user_id, now=datetime(day.year, day.month, day.day, 12, tzinfo=_CN_TZ)) == arm:
            return True
        day += timedelta(days=1)
    return False


def _reported_arm_check(project_id, user_id, reported: str, issued: dict[str, datetime], now: datetime) -> str:
    """模型传回的臂 (已认得出) 对不对得上服务端发过的 (见上面那段): ``"ok"`` 采用 | ``"unverified"`` 核对不了 |
    ``"corrected"`` 服务端没给过这场这个臂。``issued`` = _issued_arms 的结果。"""
    if not issued:
        return "ok"
    latest = max(issued, key=issued.get)
    if reported == latest or (reported in issued and now - issued[reported] <= _ARM_REPORT_TTL):
        return "ok"
    if _arm_maybe_issued_before_restart(project_id, user_id, reported, now):
        return "unverified"
    return "corrected"


def _borrow_arm(project_id, user_id, *, reuse: str | None = None) -> str:
    """借卡时定臂, 并记下来给入库用。同一 (项目, 写手) 每个臂留最后一次发出的时刻。
    ``reuse`` = 这场写作已经拿到的臂 (模型把 open_project 给的原样传回): 认得出、而且对得上服务端发过的 (或者核对
    不了, 见 _reported_arm_check) 就沿用, 不重新分 —— 同一场里先借后借跨了北京 0 点, 重新分会让手里已有规律的会话
    被记成探索臂 (codex review on #104)。服务端没给过这场的不沿用 (W-31), 按当天重新分。"""
    now = _utcnow()
    key = (str(project_id), str(user_id or ""))
    with _borrowed_arms_lock:
        issued = _issued_arms(key, now)
        if reuse in FLYWHEEL_ARMS and _reported_arm_check(project_id, user_id, reuse, issued, now) != "corrected":
            arm = reuse
        else:
            arm = flywheel_arm(project_id, user_id, now=now)
        issued[arm] = now
        _borrowed_arms[key] = issued
    return arm


def _note_patterns_shown(project_id, user_id, arm: str, shown: int, *, carry: bool = False) -> None:
    """借卡交出去之后, 把这一场实际给出去几条规律记在刚发的那个臂旁边(F13, 见 _patterns_shown 那段)。只写进程内存,
    不读写库。``carry`` = 同一场里接着借(borrow_lessons 原样传回了简报里的臂、而且被沿用了): 和前面最近那次取大的 ——
    简报里给过 3 条、后来补借一次降级了, 模型手里还是那 3 条。上一场的(离这次发臂超过 _ARM_REPORT_TTL)不带过来。
    臂这时已经不在 _borrowed_arms 里(不该发生)就不记。每次各记一条(复审: 共用身份的几场叠在一起时, 只留最后一次会把别的
    场的数记到这一批上), 离这次超过 _ARM_REPORT_TTL 的旧记录丢掉。carry 取大的那一次也可能是别的场的 —— 那样的话别的场自己
    那条还在、和这条不一样, _shown_for 照样回 None。"""
    key = (str(project_id), str(user_id or ""))
    with _borrowed_arms_lock:
        at = (_borrowed_arms.get(key) or {}).get(arm)
        if at is None:
            return
        n = max(0, int(shown or 0))
        recs = [r for r in _patterns_shown.get(key + (arm,), ()) if at - r[0] <= _ARM_REPORT_TTL]
        if carry and recs:
            n = max(n, recs[-1][1])
            if len(recs) == 1 and at - _ARMS_SINCE > _ARM_REPORT_TTL:
                # 只有一条 = 就是这一场自己开项目时记的(第二轮复审: 开项目借卡超时记了 0, 模型照提示带着臂补借拿到规律 ——
                # 追加的话 {0, k} 两个数, 这一场和之后 12 小时同项目的场都成了 None)。替换, 不追加。
                # 不止一条就照旧追加(第三轮复审): 最近那条可能是共用身份的另一场的, 替换会把它那个数抹掉 —— 这一场自己
                # 更早那条的数恰好和补借的一样时, 只剩一个数, 另一场那批就记成了它没看到的条数, 而不是 None。
                # 进程起来不到 _ARM_REPORT_TTL 也照旧追加(第四轮复审): 这一场可能是重启前开的, 它自己那条随重启丢了, 剩下
                # 那一条是重启后别的场的 —— 替换就把别的场的数抹成这一场的。重启后 12 小时内这种单场情形记 None, 是安全的那边。
                # 没盖住的一种: 这一场自己那条已经过了 _ARM_REPORT_TTL 才补借, 那时只剩别的场那条 —— 一场 12 小时以后才补借不现实。
                _patterns_shown[key + (arm,)] = [(at, n)]
                return
        _patterns_shown[key + (arm,)] = recs + [(at, n)]


# 2026-11-11(审计 A3): 这一场到底带出去几张经验卡, 库里原来没有(batch_metrics 只有规律条数 flywheel_patterns_shown)。
# open_project 借卡常常等不到(冷的时候十几秒到几十秒), 「没拿到卡的场」有多少一直量不出来。借卡把结果交出去的那一刻
# (和 _note_patterns_shown 同一个位置: 简报实际带出去的那一份, 后台线程之后选完的不算)记一条 (时刻, 卡数, 结局),
# 存档时把近 _ARM_REPORT_TTL 的几条摘成一小块写进 batch_metrics.meta.flywheel_lessons(_lessons_meta)。
# 只进这一行指标: 不进 batches.params、不进回包、不碰分臂和规律条数那套账。进程内存, 重启就没(那时 borrows 是 0 = 不知道)。
# 团队共用一个身份时分不出是哪一场借的, 所以最近一次和最多的一次都记: max 是 0 才能确定这一批没参照过卡。
_lessons_shown: dict[tuple[str, str], list[tuple[datetime, int, str]]] = {}
# 这一行指标里多出来的一种结局(2026-11-11, 审计 A3): borrow_lessons 等了 BORROW_LESSONS_WAIT_SEC 卡还没选完。回包里的
# status 还是 timeout(协议里列的那五种不变), 只有这一行记成另一个名字 —— 简报超时(timeout)之后补借也没等到的场,
# statuses 里是 {timeout: 1, followup_timeout: 1}, 数得出来。statuses 是这 12 小时里所有借卡的合计(共用身份的别的场也在
# 里面): 数「没卡、补借也没等到」的批次要和 shown_max = 0 一起看(2026-11-12 复审 borrow-1, docs/deskcore.md §3.8)。
LESSONS_FOLLOWUP_TIMEOUT = "followup_timeout"


def _note_lessons_shown(project_id, user_id, out: dict, *, status: str | None = None) -> None:
    """借卡交出去之后记一条: 这一次带出去几张卡、什么结局(librarian_client 的 BORROW_*; ``status`` 另给了就记它 ——
    borrow_lessons 自己等到点的那种记 LESSONS_FOLLOWUP_TIMEOUT, 和简报那次的 timeout 分得开)。只写进程内存。**不抛**。"""
    try:
        now = _utcnow()
        key = (str(project_id), str(user_id or ""))
        rec = (now, len(out.get("lessons") or []), str(status or out.get("status") or ""))
        with _borrowed_arms_lock:
            kept = [r for r in _lessons_shown.get(key, ()) if now - r[0] <= _ARM_REPORT_TTL]
            _lessons_shown[key] = kept + [rec]
    except Exception:                                   # noqa: BLE001 — 只是给指标攒数, 不能碰借卡
        logger.debug("没记下这次借卡带出去几张卡(project=%s)", project_id, exc_info=True)


def _lessons_meta(project_id, user_id) -> dict:
    """存档那一行指标里的 ``flywheel_lessons``: 这个 (项目, 身份) 近 12 小时借过几次卡(``borrows``; 0 = 没借过或进程重启过,
    不知道)、最近一次带出去几张和它的结局(``shown`` / ``status``)、最多的一次几张(``shown_max``)、各种结局各几次
    (``statuses``)。只有数和固定的结局名。"""
    now = _utcnow()
    with _borrowed_arms_lock:
        recs = [r for r in _lessons_shown.get((str(project_id), str(user_id or "")), ()) if now - r[0] <= _ARM_REPORT_TTL]
    if not recs:
        return {"borrows": 0}
    statuses: dict[str, int] = {}
    for _at, _n, status in recs:
        statuses[status] = statuses.get(status, 0) + 1
    return {"borrows": len(recs), "shown": recs[-1][1], "status": recs[-1][2],
            "shown_max": max(n for _at, n, _status in recs), "statuses": statuses}


# 2026-11-15(十三项第 3 项): 这一场【看到了哪几张卡、哪几条规律】。上面那两笔只有条数, 「哪张卡跟哪批稿子有关」答不了,
# 事后也补不回来(哪一场拿到了哪几张, 只有借卡那一刻知道)。同一个位置(_borrow_for_brief_bounded 的 _shown: 简报 / 补借
# 实际带出去的那一份)再记一条 (时刻, 卡的 source_note_id, 规律的标识), 留 _ARM_REPORT_TTL 之内的。全在服务端: 模型不用
# 传回任何东西, 协议、skill、工具参数都没动。
#   · 查重时(_record_snapshots)写到这次的每行底稿上(draft_snapshots.lesson_exposure, migrations/022; 没跑 022 就不带
#     这一列, 底稿和原来一样写);
#   · 存档时(commit_drafts)写进新建的 batch 的 params.lesson_exposure(JSONB, 不用迁移); 底稿转正的 batch 从底稿那一列带过去。
#   · 存档那一行指标(batch_metrics.meta.flywheel_lessons)照旧只有数, 不放 id。
# 它是什么、不是什么(docs/deskcore.md §3.33):
#   · 是【曝光】: 这个 (项目, 身份) 在这一批之前 12 小时里拿到过的卡和规律的并集。不是「这篇稿子用了这张卡」的证明 ——
#     模型拿到卡之后用没用、用了哪张, 服务端不知道;
#   · 团队共用一个身份、12 小时里同一个项目开了几场时, 几场拿到的卡并在一起, 分不出这一批是哪一场的(同 flywheel_lessons);
#   · 进程内存: 借卡之后进程重启过, 这一批记 null(不知道), 不是「没看到卡」。空列表才是「借过、一张都没拿到」。
#
# W-62 ②(2026-11-30, D-188): 每一条另记借卡那一刻的组和北京日期(learned_group)、每张卡 / 每条规律内容的短哈希, open_project
# 那一条再记这一场规则的版本。都还在 lesson_exposure 这一个键里(不加顶层键、不加迁移), 底稿那一列、转正的 batch 跟着带:
#   · ``holdout``: {rev, group, day} —— 最近一次借卡的组和北京日期; 12 小时里两组都有才多一个 ``mixed: true``(进程在这
#     12 小时里重启过、重启之前那一段落在另一组的日子里, 也标: 那一段的记录丢了, 可能有, 见 _groups_lost_in_restart);
#   · ``card_v`` / ``pattern_v``: 和 ``cards`` / ``patterns`` 一一对上(同顺序、同截断), 见 _card_version / _pattern_version;
#     同一张卡借过两次, 取最近那次的;
#   · ``card_rel``(2026-12-01, D-188 补): 也和 ``cards`` 一一对上, 每张卡和这个项目是什么关系 —— TV 卡上的 ``rel``:
#     own 本品牌 / same 同品类别的客户 / other 别的品类; TV 没给(分层上线之前的 TV、外部卡以外认不出的)记 null。只记 TV
#     给的那个词, 不算进 card_v(_CARD_VERSION_FIELDS 不变)。周报拿它数「单号那组、基础阶段的项目拿到了几批带同品类卡的」;
#   · ``rules``: 12 小时里最近那次 open_project 的 {v, n, ids, calib}(_rules_version); 那次没算出来、或者 12 小时里没开过
#     项目就没有这个键;
#   · ``phrases`` 留给 ①(用词清单), 现在不出。
# 双号那天借的那一次记的是空的卡和规律(latest 0 / 0)。没有 ``holdout`` 的 dict = W-62 之前记的。
LESSON_EXPOSURE_KEY = "lesson_exposure"
_EXPOSURE_MAX_CARDS = 40
_EXPOSURE_MAX_PATTERNS = 20
_EXPOSURE_ID_MAX = 80
_RULES_IDS_MAX = 60


class _ExposureRec(NamedTuple):
    """一次借卡交出去的那一份(进程内存)。``card_v`` / ``card_rel`` / ``pattern_v`` 和 ``cards`` / ``patterns`` 一一对上;
    ``rules``: None = 不是 open_project(borrow_lessons 补借); {} = open_project 但规则版本没算出来; 否则 _rules_version 的结果。"""
    at: datetime
    cards: tuple
    patterns: tuple
    group: str | None = None
    day: str | None = None
    card_v: tuple = ()
    pattern_v: tuple = ()
    rules: dict | None = None
    card_rel: tuple = ()


_lesson_exposure: dict[tuple[str, str], list[_ExposureRec]] = {}

# 一张卡的版本只算卡本身的字(W-62, D-188)。不算的: why_relevant / borrow_what(馆员每次按这次的简报现写)、validated_hits
# (跟臂走)、paid_boost(读不到投流标记时是 null)和外部卡那几个天天变的数(posted_days_ago / age_at_scrape_days /
# comments_per_day / fq / product_in_body)。paid_boost 是 true 时馆员在 why_it_worked 最前面加了一句「注意: …。」, 也去掉
# (TV librarian/core.py 的 _label_paid 拼的是「{那一句}。{原来的}」): 同一张卡投流标记读没读到, 版本都一样。
_CARD_VERSION_FIELDS = ("hook_type", "structure", "why_it_worked", "transferable_tactic", "excerpt", "tier",
                        "synthetic", "external")
_PAID_PREFIX = "注意:"
# 卡和项目的关系(card_rel, 见 _lesson_exposure 上面那段): 只认 TV 卡上 ``rel`` 的这三个词, 别的都记 null
CARD_RELS = ("own", "same", "other")


def _card_rel(card) -> str | None:
    """这张卡和项目的关系: TV 卡上的 ``rel`` 是 own / same / other 之一就是它, 别的(没给、别的词、不是卡)都是 None。"""
    rel = card.get("rel") if isinstance(card, dict) else None
    return rel if rel in CARD_RELS else None


def _card_version(card) -> str | None:
    """一张卡内容的短哈希(8 位): 上面那几个字段的规范 JSON(sort_keys、ensure_ascii=False)的 sha256。**不抛**, 算不出来回 None。"""
    try:
        if not isinstance(card, dict):
            return None
        body = {k: card.get(k) for k in _CARD_VERSION_FIELDS}
        why = body.get("why_it_worked")
        if card.get("paid_boost") is True and isinstance(why, str) and why.startswith(_PAID_PREFIX) and "。" in why:
            body["why_it_worked"] = why[why.index("。") + 1:]
        text = json.dumps(body, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
    except Exception as exc:                            # noqa: BLE001
        logger.debug("card version not computed (%s)", type(exc).__name__)
        return None


def _pattern_version(p) -> str | None:
    """一条规律内容的短哈希(8 位): sha256(label + "\\x1f" + instruction), 不算 evidence。**不抛**, 算不出来回 None。"""
    try:
        if not isinstance(p, dict):
            return None
        text = str(p.get("label") or "") + "\x1f" + str(p.get("instruction") or "")
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
    except Exception as exc:                            # noqa: BLE001
        logger.debug("pattern version not computed (%s)", type(exc).__name__)
        return None


def _rules_version(hard, soft, other, calibration) -> dict | None:
    """这一场简报里规则的版本(W-62, D-188): 硬约束 + 过了方向闸、相关性、封顶的软规则 + 另一个方向那一截的规则。
    ``{"v": 12 位, "n": 几条, "ids": [规则 id 前 8 位, 排好序, 最多 60 个], "calib": 调校笔记合起来那一段的 8 位 | None}``。
    ``v`` 是排好序的「规则 id \\x1f sha256(原文) 前 12 位」一行一条, 合起来的 sha256。只有哈希和数, 没有规则原文。
    **不抛**, 算不出来回 None。"""
    try:
        lines: dict[str, str] = {}
        for m in list(hard or []) + list(soft or []) + list(other or []):
            if not isinstance(m, dict) or m.get("id") in (None, "") or not str(m["id"]).strip():
                continue
            lines.setdefault(str(m["id"]).strip(),
                             hashlib.sha256(str(m.get("content") or "").encode("utf-8")).hexdigest()[:12])
        text = "\n".join(sorted(f"{mid}\x1f{h}" for mid, h in lines.items()))
        calib = calibration if isinstance(calibration, str) else ""
        return {"v": hashlib.sha256(text.encode("utf-8")).hexdigest()[:12], "n": len(lines),
                "ids": sorted(mid[:8] for mid in lines)[:_RULES_IDS_MAX],
                "calib": hashlib.sha256(calib.encode("utf-8")).hexdigest()[:8] if calib.strip() else None}
    except Exception as exc:                            # noqa: BLE001
        logger.debug("rules version not computed (%s)", type(exc).__name__)
        return None


def _pattern_key(p) -> str | None:
    """一条规律的标识: 馆员给了 ``id`` 就用它; 没给就用规律文字(label + instruction)的短哈希, 前面带 ``h:``。"""
    if not isinstance(p, dict):
        return None
    pid = p.get("id")
    if isinstance(pid, (str, int)) and not isinstance(pid, bool) and str(pid).strip():
        return str(pid).strip()[:_EXPOSURE_ID_MAX]
    text = "\x1f".join(str(p.get(k) or "").strip() for k in ("label", "instruction"))
    if not text.strip("\x1f"):
        return None
    return "h:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _note_lesson_exposure(project_id, user_id, out: dict, *, group: str | None = None, day: str | None = None,
                          rules: dict | None = None) -> _ExposureRec | None:
    """借卡交出去之后记一条: 这一次带出去的卡的 source_note_id 和规律的标识(去重、保持顺序), 各自内容的短哈希, 借卡那一刻
    的组(``group``)和北京日期(``day``), open_project 那一次再加这一场规则的版本(``rules``, 见 _ExposureRec)。
    只写进程内存。**不抛**。回写下的那条(记不下 / 算不出来回 None), open_project 在 T=0 先借卡时用它稍后补 rules。"""
    try:
        now = _utcnow()
        key = (str(project_id), str(user_id or ""))
        card_v: dict[str, str | None] = {}
        card_rel: dict[str, str | None] = {}
        for c in out.get("lessons") or []:
            if isinstance(c, dict) and c.get("source_note_id") not in (None, "") and str(c["source_note_id"]).strip():
                cid = str(c["source_note_id"]).strip()[:_EXPOSURE_ID_MAX]
                if cid not in card_v:
                    card_v[cid] = _card_version(c)
                    card_rel[cid] = _card_rel(c)
        pattern_v: dict[str, str | None] = {}
        for p in out.get("validated_patterns") or []:
            k = _pattern_key(p)
            if k:
                pattern_v.setdefault(k, _pattern_version(p))
        rec = _ExposureRec(now, tuple(card_v), tuple(pattern_v), group if group in LEARNED_GROUPS else None, day,
                           tuple(card_v.values()), tuple(pattern_v.values()),
                           dict(rules) if isinstance(rules, dict) else None, tuple(card_rel[c] for c in card_v))
        with _borrowed_arms_lock:
            kept = [r for r in _lesson_exposure.get(key, ()) if now - r.at <= _ARM_REPORT_TTL]
            _lesson_exposure[key] = kept + [rec]
        return rec
    except Exception as exc:                            # noqa: BLE001 — 只是攒一份记录, 不能碰借卡
        # 只记异常类型(W-62 起这里也算卡和规律的版本: 异常原文里可能带着卡上的字)
        logger.debug("没记下这次借卡带出去的是哪几张卡(project=%s): %s", project_id, type(exc).__name__)
        return None


def _patch_exposure_rules(rec: _ExposureRec | None, rules: dict | None) -> None:
    """open_project 改成 T=0 先起借卡后, 这一场的规则版本(rules_v)在借完之后才算出来: 把那条曝光记录里的
    ``rules`` 从 None 补成算出来的那一份。按对象身份找到那一条(同一次借卡好几场同时跑也不串)。**不抛**。"""
    if rec is None or not isinstance(rules, dict):
        return
    try:
        with _borrowed_arms_lock:
            for key, recs in list(_lesson_exposure.items()):
                for i, r in enumerate(recs):
                    if r is rec:
                        recs[i] = rec._replace(rules=dict(rules))
                        return
    except Exception as exc:                            # noqa: BLE001 — 附带的记录, 不能碰简报
        logger.debug("这一场规则的版本没补进曝光记录: %s", type(exc).__name__)



def _groups_lost_in_restart(now: datetime, mapped: bool | None = None) -> set[str]:
    """进程起来还不到 _ARM_REPORT_TTL 时, 这一批的 12 小时里起来之前那一段的借卡记录随重启丢了(W-62 复审): 那一段借没借过、
    借了几次服务端不知道。那一段落在哪几个北京日, 回那几天各是哪一组 —— 调用方把它们算进 12 小时里的组, 和重启后记下的
    组不一样就标 mixed。不这样的话, 单号那天晚上开的一场跨过一次重启、过了 0 点在双号那天补借, 这一批就只剩重启后那一次,
    记成干净的双号那组(模型手里其实还有重启前拿到的卡和规律)。同 W-31 的 _arm_maybe_issued_before_restart 一个思路。
    组按现在的开关算: 改开关的那次重启(上线、撤)前后组的意思不一样, 那天照「部署那天」剔掉(§3.44)。
    ``mapped`` 同 learned_group: 没接 TV 的项目(False)那一段天天都是 unmapped, 重启不让它变成 mixed(D-188 补)。
    纯函数, 不读写库。"""
    start, end = now - _ARM_REPORT_TTL, min(_ARMS_SINCE, now)
    if end <= start:
        return set()
    groups: set[str] = set()
    day, last = start.astimezone(_CN_TZ).date(), end.astimezone(_CN_TZ).date()
    while day <= last:
        groups.add(learned_group(now=datetime(day.year, day.month, day.day, 12, tzinfo=_CN_TZ), mapped=mapped))
        day += timedelta(days=1)
    return groups


def lesson_exposure(project_id, user_id) -> dict | None:
    """这个 (项目, 身份) 近 12 小时拿到过的卡和规律(见上面那段)。没有记录(没借过 / 进程重启过)回 None = 不知道。

    ``{"cards": [source_note_id…], "patterns": [规律标识…], "borrows": 几次借卡, "latest": {"cards": k, "patterns": m},
    "first_at", "last_at"}``: 两个列表是几次借卡的并集, 最近一次的排前面(去过重), 所以 ``cards`` 的前 k 个、``patterns``
    的前 m 个正好是【最近一次借卡】带出去的 —— 共用一个身份的几场并在一起之后, 这是唯一还分得出来的一层, 只有这一刻
    知道。超过上限截掉的带 ``truncated: true``。只有 id、短哈希和数, 没有卡、规律、规则的文字。**不抛**。

    W-62 起另有 ``holdout`` / ``card_v`` / ``pattern_v`` / ``rules``, 12-01 起另有 ``card_rel``(见 _lesson_exposure 上面那段)。"""
    try:
        now = _utcnow()
        with _borrowed_arms_lock:
            recs = [r for r in _lesson_exposure.get((str(project_id), str(user_id or "")), ())
                    if now - r.at <= _ARM_REPORT_TTL]
        if not recs:
            return None
        card_v: dict[str, str | None] = {}
        card_rel: dict[str, str | None] = {}
        pattern_v: dict[str, str | None] = {}
        for r in reversed(recs):                        # 最近的排前面; 同一张卡借过两次, 版本和关系取最近那次的
            for c, v in zip(r.cards, r.card_v):
                card_v.setdefault(c, v)
            for c, rel in zip(r.cards, r.card_rel):
                card_rel.setdefault(c, rel)
            for k, v in zip(r.patterns, r.pattern_v):
                pattern_v.setdefault(k, v)
        cards = list(dict.fromkeys(c for r in reversed(recs) for c in r.cards))
        patterns = list(dict.fromkeys(k for r in reversed(recs) for k in r.patterns))
        out = {"cards": cards[:_EXPOSURE_MAX_CARDS], "patterns": patterns[:_EXPOSURE_MAX_PATTERNS],
               "borrows": len(recs),
               "latest": {"cards": min(len(recs[-1].cards), _EXPOSURE_MAX_CARDS),
                          "patterns": min(len(recs[-1].patterns), _EXPOSURE_MAX_PATTERNS)},
               "first_at": recs[0].at.isoformat(timespec="seconds"),
               "last_at": recs[-1].at.isoformat(timespec="seconds")}
        if len(cards) > _EXPOSURE_MAX_CARDS or len(patterns) > _EXPOSURE_MAX_PATTERNS:
            out["truncated"] = True
        out["card_v"] = [card_v.get(c) for c in out["cards"]]
        out["card_rel"] = [card_rel.get(c) for c in out["cards"]]
        out["pattern_v"] = [pattern_v.get(k) for k in out["patterns"]]
        if recs[-1].group is not None:
            holdout = {"rev": W62_REV, "group": recs[-1].group, "day": recs[-1].day}
            # 最近一次是 unmapped(没接 TV): 重启丢掉的那一段也按没接算(那一段天天都是 unmapped, 不因为重启标 mixed)
            groups = ({r.group for r in recs if r.group is not None}
                      | _groups_lost_in_restart(now, mapped=False if recs[-1].group == W62_UNMAPPED else None))
            if len(groups) > 1:
                # 12 小时里两组都有(跨了北京 0 点 / 共用身份的几场), 或者可能有(重启丢掉的那一段落在另一组的日子里): 分析时剔掉
                holdout["mixed"] = True
            out["holdout"] = holdout
        rules = next((r.rules for r in reversed(recs) if r.rules is not None), None)
        if rules:                                       # 最近那次 open_project 算出来了才有; {} = 那次没算出来, 不拿更早的顶
            out["rules"] = {**rules, "ids": list(rules.get("ids") or [])}
        return out
    except Exception as exc:                            # noqa: BLE001 — 附带的记录, 出错就是不知道
        logger.debug("这一场看到了哪几张卡没读出来(project=%s): %s", project_id, type(exc).__name__)
        return None


def _shown_for(key: tuple[str, str], arm: str, issued: dict[str, datetime]) -> int | None:
    """这个臂发出去时实际给了几条规律。最近一次发臂还没记上(时刻和 issued 里的对不上 / 没记)就是不知道, 回 None;
    _ARM_REPORT_TTL 之内记过几次、条数不一样也是不知道(复审: 共用身份的几场叠在一起, 分不出这一批是哪一场的), 回 None。
    调用方持锁。"""
    recs = _patterns_shown.get(key + (arm,)) or []
    if not recs or issued.get(arm) != recs[-1][0]:
        return None
    counts = {n for t, n in recs if recs[-1][0] - t <= _ARM_REPORT_TTL}
    return counts.pop() if len(counts) == 1 else None


def batch_arm(project_id, user_id, *,
              from_brief: str | None = None) -> tuple[str, str, str | None, int | None]:
    """入库时这批记哪个臂: (臂, 'brief' | 'borrow' | 'recomputed', 传回的臂为什么没采用, 这个臂实际给出去几条规律)。
    ``from_brief`` = 模型传回的简报里的臂。第三项 (W-31, 见上面那段): None = 采用了 / 没传; ``"corrected"`` = 服务端
    没给过这场这个臂, 以服务端最近一次发的为准; ``"unverified"`` = 重启过核对不了, 也记服务端最近一次发的, 调用方标
    flywheel_arm_unverified。第四项 (外部审计 11-02 F13, 见 _patterns_shown 那段): 整数 = 服务端记下的那一次借卡交出去
    几条规律(explore 臂是 0); None = 不知道(重启过、按入库时重算的、那一次借卡还没记上、共用身份的几场 12 小时内各借了
    一次而条数不一样 —— 分不出这一批是哪一场的)。臂怎么定一点没变。"""
    now = _utcnow()
    key = (str(project_id), str(user_id or ""))
    with _borrowed_arms_lock:
        issued = _issued_arms(key, now)
        if from_brief in FLYWHEEL_ARMS:
            check = _reported_arm_check(project_id, user_id, from_brief, issued, now)
            if check == "ok":
                return from_brief, "brief", None, _shown_for(key, from_brief, issued)
            arm = max(issued, key=issued.get)                   # 不是 ok 时 issued 一定非空
            return arm, "borrow", check, _shown_for(key, arm, issued)
        if issued:
            arm = max(issued, key=issued.get)
            return arm, "borrow", None, _shown_for(key, arm, issued)
    return flywheel_arm(project_id, user_id, now=now), "recomputed", None, None


def _mark_mixed_arm_batches(client, item_ids: list[str], arm: str, *, unverified: bool = False) -> list[str]:
    """改稿挂在旧 item 上 (旧 batch), 不建新 batch。改稿这场的臂和旧 batch 记的不一样 → 这批的成稿受过两种处理,
    在 batch 上标 flywheel_arm_mixed, 分析对照组时剔掉 (codex review on #104)。旧 batch 没记臂 (分臂之前的) 不在
    实验里, 不碰。

    ``unverified`` = 改稿的臂核对不了: 传回的臂核对不了 (batch_arm 的 ``"unverified"``, 重启过), ``arm`` 只是服务端
    重启后最近一次发的, 改稿真正的臂可能是传回的那个; 或者没传、按入库时重算 (``"recomputed"``), ``arm`` 是猜的。
    拿 ``arm`` 比同臂, 不等于改稿没换过处理 —— 旧 batch 也标 flywheel_arm_unverified, 分析对照组时一样剔掉
    (codex review on aw#130)。和 ``arm`` 不同的照旧另标 mixed。

    不影响入库 (失败重试一次, 再失败就放过), 但**不只记日志**: 返回没能确认标好的 item_id, 调用方把它们写进
    commit 的返回值 (flywheel_arm_warning) 和 batch_metrics.meta —— 分析时那一份也能把这几批剔掉。"""
    last_exc: Exception | None = None
    for _ in range(2):
        try:
            for batch_id, params in store.batch_params_for_items(client, item_ids).items():
                if params.get("flywheel_arm") not in FLYWHEEL_ARMS:
                    continue
                patch = {**({"flywheel_arm_mixed": True} if params["flywheel_arm"] != arm else {}),
                         **({"flywheel_arm_unverified": True} if unverified else {})}
                patch = {k: v for k, v in patch.items() if not params.get(k)}
                if patch:
                    store.merge_batch_params(client, batch_id, patch)
            return []
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
    logger.warning("commit_drafts: 改稿跨臂 / 臂核对不了的 batch 没标上 flywheel_arm_mixed / flywheel_arm_unverified "
                   "(items=%s): %s", item_ids, last_exc)
    return list(item_ids)


def borrow_lessons(client, project_id: str, *, user_id: str | None = None,
                   team_id: str | None = None,
                   flywheel_arm: str | None = None, **delta) -> dict:
    """复用 librarian_client 的 build_brief + fetch_flywheel_lessons(R-032)。

    那边已经处理好 fail-open(超时/非 200/未配 → [], 绝不阻塞写稿)和 brief 的
    字段集对齐(docs/15 §0 契约)。这里只做项目查询 + 转发。

    ⚠️ 借来的经验卡本身是公司公共资产, 但**发给馆员的 brief 是拿项目行拼的**
    (品牌 / 定位 / 战术), 所以入口照样要校验归属 —— 否则它就成了一个"用别人的
    project_id 就能读出那个项目怎么定位"的接口。(审计 COR-015)
    """
    # 等待那一份(BORROW_LESSONS_WAIT_SEC)从这里算起(复审 on aw#187): 下面归属校验那一读是同步读库, 原来在计时之前, 库慢的
    # 时候整次回包是那一读加上整整一份等待。现在那一读用掉的从那一份里扣(同 open_project 的 started)
    started = time.monotonic()
    project = assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    arm = _borrow_arm(project.get("id"), user_id, reuse=flywheel_arm)   # 这场已经有臂就沿用
    # 2026-11-11(审计 A3 / F-04): 原来直接调 _borrow_for_brief, 等满 LIBRARIAN_TIMEOUT_SEC(60 秒), 客户端约 22 秒就断。
    # 现在走限时的那一层: 最多等 BORROW_LESSONS_WAIT_SEC, open_project 起的那次选卡还在跑就等它(不再发第二次)。
    # 臂在上面定好了传进去(那一层自己定的话会重新分, 不认传回的臂); 记账还是原来那两笔、原来的顺序 ——
    # F13: 这次实际交出去几条规律, 记在这个臂旁边; 沿用了简报里的臂 = 同一场接着借(carry), 和前面那次取大的;
    # A3: 这次带出去几张卡, 给存档那一行指标。到点没等到 = 这次交出去 0 条 / 0 张(后台之后选完的不算, 模型没看到)。
    out = _borrow_for_brief_bounded(project, delta, float(config.BORROW_LESSONS_WAIT_SEC), user_id=user_id,
                                    started=started, arm=arm, carry=flywheel_arm == arm, followup=True, client=client)
    if out.get("validated_patterns"):       # 用法同简报那份(10-20): 每篇最多一条、轮换、有几篇不用
        out["validated_patterns_usage"] = _patterns_usage_for(project.get("id") or project_id, user_id,
                                                              len(out["validated_patterns"]))
    return covernote.move_last(out, "cover_note")     # 封面那一栏放最后(同 open_project)


# open_project 随简报带卡时的上限, 与常规生成路径 render_flywheel_block 同一
# 口径(memory.FLYWHEEL_CARD_CAP): 馆员契约上限也是 5, 这里只是钉死"两条入口
# 给模型看的卡数一致", 免得哪天馆员放宽了, 简报被十几张卡撑爆。
LESSON_CAP = int(getattr(memory, "FLYWHEEL_CARD_CAP", 5) or 5)

# 经验卡的源帖投过流(2026-11-12, owner 定: 这种卡照借, 明说是投流起量的, 让运营自己判断; TV D-151 第 13 条)。
# 馆员在卡上标 ``paid_boost: true``, ``why_it_worked`` 开头带一句「注意: 这篇是投流起量的…」/「注意: 这篇投过流…」。
# 那一句到了模型手里, 可协议和工具说明里没有一处叫它转告用户 —— 「让运营自己判断」就落空了。所以回包里再带一句
# 说给模型听的话(不动协议): 有几张这样的卡, 借鉴或者提到它们时把卡上那一句原样告诉用户一次。
PAID_BOOST_LESSON_NOTE = ("这次的经验卡里有 {n} 张来自投过流的帖(卡上 paid_boost 是 true, why_it_worked 开头那句「注意: …」说的就是它): "
                          "它的数据不全是内容带来的。借鉴这{n_word}卡的写法、或者跟用户提到{it}时, 把卡上那一句原样告诉用户一次, "
                          "借不借由用户判断; 不要把{it}的数据说成内容验证过的效果。")


def _paid_boost_note(lessons) -> str | None:
    """这批经验卡里有投过流的帖的(``paid_boost`` 是 True)就回那句说给模型听的话, 没有回 None。只认布尔的 True:
    馆员读不到投流标记时给的是 null, 不当成投过流。"""
    n = sum(1 for c in lessons or [] if isinstance(c, dict) and c.get("paid_boost") is True)
    if not n:
        return None
    return PAID_BOOST_LESSON_NOTE.format(n=n, n_word="张" if n == 1 else "几张", it="它" if n == 1 else "它们")


# 借卡时多带一句封面参考(2026-11-16): 这次借到的卡, 源帖的封面长什么样, 只报数(句子在 covernote.build_note)。
# 数据是 TV 的 v_first_image_features(TV docs/34 第 6 节), 用写作台自己的 service_role 客户端读(store.tv_first_image_features)。
# 这一步只能让回包多一句话, 不能让它少东西、变慢、出错: 视图不在 / 读挂 / 超时 / 没有够数的卡, 回包和没有这一步时一样。
# 等多久是常量不是环境变量; 实际等的还要再夹一道 —— 不超过借卡预算里剩下的(见 _borrow_for_brief_bounded)。
COVER_NOTE_WAIT_SEC = 1.5
_COVER_NOTE_MIN_WAIT = 0.1          # 剩下的时间比这还少就不读了


def _cover_note(client, lessons, wait: float) -> str | None:
    """这批卡的那一句封面参考, 没有就回 None。**绝不抛**, 最多等 ``wait`` 秒(到点不等了, 读库那个线程由它自己结束)。
    有源帖 id 的卡不到 ``covernote.MIN_USABLE`` 张、没有客户端、时间不够: 不发请求。"""
    ex = None
    try:
        if client is None or wait is None or wait < _COVER_NOTE_MIN_WAIT:
            return None
        ids = covernote.source_ids(lessons)
        if len(ids) < covernote.MIN_USABLE:
            return None
        ex = cf.ThreadPoolExecutor(max_workers=1, thread_name_prefix="cover-note")
        fut = ex.submit(store.tv_first_image_features, client, ids)
        try:
            rows = fut.result(timeout=wait)
        except cf.TimeoutError:
            logger.warning("cover note: first-image read exceeded %.1fs; replied without it", wait)
            return None
        if not rows:
            return None
        return covernote.build_note(lessons, rows)
    except Exception as exc:                            # noqa: BLE001 — 只是多一句参考, 不能碰借卡
        logger.warning("cover note skipped: %s", f"{type(exc).__name__}: {exc}"[:200])
        return None
    finally:
        if ex is not None:
            ex.shutdown(wait=False)


# 借阅结局里"要人管"的那三种 —— 留痕用。empty 是正常结局, 不记 WARN。
_BORROW_NEEDS_ATTENTION = frozenset({
    librarian_client.BORROW_NOT_CONFIGURED,
    librarian_client.BORROW_TIMEOUT,
    librarian_client.BORROW_ERROR,
})


_BORROW_DELTA_KEYS = ("tactic", "draft_topic", "key_messages", "target_audience", "tone", "extra_instructions")

# 调用留痕里借卡那一块(2026-12-01, §3.44 末尾「借卡那一块」): open_project / borrow_lessons 这一次交出去的结局(服务端那个词:
# 五种之一, 双号那天 withheld, borrow_lessons 自己等到点 followup_timeout)、几张卡、出错时的 ASCII 码。只有整数和固定的词,
# detail 那一句(带异常原文)不进。码在选卡那一头随结果走(私有键 _BORROW_ERR_KEY), 交给模型之前摘掉, 回包一个键不多。
# 这边自己的两种: 借阅体抛了(crash)、选卡线程起不来(no_thread); 别的见 librarian_client.BORROW_ERR_CODE。
_BORROW_ERR_KEY = "_err"
BORROW_ERR_CRASH = "crash"
BORROW_ERR_NO_THREAD = "no_thread"


def _lessons_log(state, n, err) -> dict:
    """借卡那一块: ``{"st": 结局, "n": 几张卡, "err"?: 码}``。不认得的结局记 other, 不认得的码不记。"""
    known = {librarian_client.BORROW_BORROWED, librarian_client.BORROW_EMPTY, librarian_client.BORROW_NOT_CONFIGURED,
             librarian_client.BORROW_TIMEOUT, librarian_client.BORROW_ERROR, LESSONS_WITHHELD, LESSONS_FOLLOWUP_TIMEOUT}
    block: dict = {"st": state if state in known else "other",
                   "n": n if isinstance(n, int) and not isinstance(n, bool) and n >= 0 else 0}
    if isinstance(err, str) and (err in (BORROW_ERR_CRASH, BORROW_ERR_NO_THREAD)
                                 or librarian_client.BORROW_ERR_CODE.fullmatch(err)):
        block["err"] = err
    return block


def _borrow_request(project: dict, delta: dict | None, arm: str) -> dict:
    """发给馆员的那份 brief: 项目行 + 本次 delta(多余的键丢掉, librarian_client.build_brief 只认契约里那几个)+ 臂。
    _borrow_for_brief 发的、_borrow_running_key 取摘要的是同一份。项目背景卡给馆员的那一行(§3.47)不在这里查: 借卡那一层
    (_borrow_for_brief_bounded)定好了就填进它交下来的项目行的 system_prompt。会抛(build_brief 的意外), 调用方各自兜。"""
    delta = delta or {}
    brief = librarian_client.build_brief(project, **{k: (delta.get(k) or "") for k in _BORROW_DELTA_KEYS if delta.get(k)})
    brief["consumer"] = "deskcore"
    # 显式带 explore 才参与分臂 (TV 那边不带这个键的老消费方不下发规律)
    brief["explore"] = arm == "explore"
    return brief


def _borrow_for_brief(project: dict, delta: dict | None, *, user_id: str | None = None,
                      arm: str | None = None) -> dict:
    """borrow_lessons 与 build_writing_brief 共用的借阅体。**绝不抛**。

    输入是已经过归属校验的项目行 + 本次 delta(tactic / draft_topic /
    key_messages / target_audience / tone; 多余的键会被丢掉, 因为
    librarian_client.build_brief 只认契约里那几个)。

    ⚠️ 空列表有**五种**来路, 对调用方的含义完全不同(2026-09-16 评测 AW-05):
    没匹配上是正常的, 没配 key 是部署漏了, 超时是 TV 那边慢了。只回一个
    count=0 的话, 模型只能猜, 而它多半会猜成"这个项目没有可借的经验"。
    所以 status 永远带, 且三种"要人管"的结局各记一条 WARN —— 这是 TV docs/27
    要求的"fail-open 要留痕": 服务日志里 grep 得到通道 2 到底为什么黑。
    """
    st: dict = {}
    arm = arm or _borrow_arm(project.get("id"), user_id)
    try:
        selected = librarian_client.fetch_flywheel_lessons(_borrow_request(project, delta, arm), status=st)
    except Exception as exc:  # noqa: BLE001 — 增强项, 失败不能拖垮简报
        logger.exception("flywheel borrow crashed (project_id=%s)", project.get("id"))
        st = {"state": librarian_client.BORROW_ERROR, "count": 0,
              "elapsed_ms": 0, "detail": f"{type(exc).__name__}: {exc}"[:300], "err": BORROW_ERR_CRASH}
        selected = []
    if not isinstance(selected, list):
        selected = []
    lessons = [L for L in selected if isinstance(L, dict)][:LESSON_CAP]
    state = st.get("state") or librarian_client.BORROW_ERROR
    if state in _BORROW_NEEDS_ATTENTION:
        logger.warning("flywheel borrow %s (project_id=%s elapsed_ms=%s): %s",
                       state, project.get("id"), st.get("elapsed_ms"),
                       st.get("detail") or "")
    out = {"lessons": lessons, "count": len(lessons),
           "status": state,
           "elapsed_ms": st.get("elapsed_ms"),
           "detail": st.get("detail") or "",
           "validated_patterns": list(st.get("patterns") or []),
           "flywheel_arm": arm}
    if st.get("external_shelf"):
        out["external_shelf"] = st["external_shelf"]    # TV D-189: 品牌在不在外部参考书架上; _shown 换成一句话
    if st.get("err"):
        out[_BORROW_ERR_KEY] = st["err"]                # 出错的 ASCII 码(librarian_client.BORROW_ERR_*): _shown 摘下来只进留痕
    return out


# open_project 里借阅之后还要跑的几步留出来的时间(D-232: 0.5 秒)。角度债 / 最近标题 / 最近结构 / 改动摘要都已并进 T=0
# 的 4 路并行查库, 借阅之后只剩拼简报、project_now 读缓存、交付模板这些纯本地几步; 账见 config.OPEN_PROJECT_BORROW_SEC 那段。
OPEN_PROJECT_TAIL_RESERVE_SEC = 0.5


def _brief_borrow_budget(started: float | None) -> float:
    """open_project 这一次借阅能等多久: min(OPEN_PROJECT_BORROW_SEC, 回包目标 − 从 ``started`` 起已用 − 借阅之后的预留),
    不小于 0。``started`` 为 None(不是从 build_writing_brief 来的)就只看 OPEN_PROJECT_BORROW_SEC。"""
    cap = float(config.OPEN_PROJECT_BORROW_SEC)
    if started is None:
        return cap
    left = (float(config.OPEN_PROJECT_RESPONSE_BUDGET_SEC) - (time.monotonic() - started)
            - OPEN_PROJECT_TAIL_RESERVE_SEC)
    return max(0.0, min(cap, left))


# lessons_status.detail 在借阅超时时那句(念给模型的; 2026-10-30 发布收尾)。原来是"想要卡的话稍后调 borrow_lessons" ——
# 模型多半就不调了, 这一场写下来一张卡都没参照。现在说清: 动笔之前、同样的参数、调一次; 还没有就照常写。
BORROW_TIMEOUT_NOTE = ("这次随简报借卡没来得及选完(选卡要跑一次模型, 冷的时候要十几秒), 卡还在后台接着选。"
                       "动笔之前调一次 borrow_lessons, 参数和这次 open_project 一样(tactic / draft_topic / key_messages / "
                       "target_audience / tone / extra_instructions 照传, flywheel_arm 传这份简报里的), 选好了就能拿到; "
                       "只调这一次, 还是没有卡就照常写, 不用再调, 也别跟用户说没有可借的经验。")


# borrow_lessons 自己等到点时 detail 里那句(念给模型的; 2026-11-11, 审计 A3)。上面那句是叫模型去调 borrow_lessons 的,
# 放在 borrow_lessons 自己的回包里, 模型会照着再调一次、再等一轮 —— 所以另写一句: 照常写, 不用再调。
BORROW_STILL_SELECTING_NOTE = "卡还在选, 这次没等到。照常写就行, 不用再调 borrow_lessons, 也别跟用户说没有可借的经验。"


# 借到的卡里为什么没有外部参考卡(念给模型的; 2026-11-30, TV D-189)。外部参考卡只给在 TV 书架上登记了品类的品牌
# (TV prompts/external_shelf_v1.json; 这边发牌照抄的那张是 priors.EXT_CATEGORY_BY_PROJECT)。11-30 LUMI那场(DSH, 品牌没登记)
# 借了两次都只有公司自己的卡, 写手问「库里有外采的爆款经验卡吗」, 模型答「目前库里没有外采的参考卡」—— 回包里没有任何
# 一句说为什么, 它就自己下了结论; 写手追问TUGE, 它改去TUGE的项目下借才看到外部卡。现在 TV 回包说品牌在不在书架上
# (librarian_client.EXTERNAL_SHELF_*), 这边照它补一句。只在没登记(unregistered)和书架这次读不了(off)时说; 登记了
# (registered)、老 TV 没说、借卡超时都不说 —— 那几种没有外部卡就是这次没挑到, 和以前一样。不是要转告的话: 用户问起才说。
EXTERNAL_SHELF_NOTES = {
    librarian_client.EXTERNAL_SHELF_UNREGISTERED: (
        "这个项目的品牌还没登记进外部参考卡的品类, 借卡只会借到公司自己的卡, 不会有外部参考卡(卡上 external 是 true 的那种: "
        "别家同品类最近涨得快的帖)。这不等于库里没有外部参考卡。用户问起再照这个说, 要外部参考卡得请负责人给这个品牌登记"
        "一个品类; 用户没问就不用提。"),
    librarian_client.EXTERNAL_SHELF_OFF: (
        "这次借卡没查外部参考卡那一路(那边这次读不到品类表), 这次不会有外部参考卡(有卡也只会是公司自己的卡)。这不等于库里"
        "没有外部参考卡, 也不等于这个项目没有; 用户问起再照这个说, 用户没问就不用提。"),
}


# 正在跑的选卡(2026-11-11, 审计 A3; TV 那头的同款合并是 AU-F09, 另做)。open_project 到点交了简报, 那次选卡还在后台跑;
# 模型照提示调 borrow_lessons, 原来是再向馆员发一次 —— TV 那头第一次还没写缓存, 第二次就又跑一遍模型选卡(多花一次,
# 还得从头等)。现在进程里记着正在跑的那几次: (项目, 发给馆员那份 brief 的摘要, 臂) → 那次选卡的 future。同一个键再来的
# 不新起, 等同一个 future。
#   · 键里有臂: 探索臂那次选卡不带规律, 规律臂的会话不能并上去(反过来也一样);
#   · 键里没有身份: 同一个项目、同一份 brief、同一个臂, 选出来的是同一批卡(TV 的缓存键也不分人)。分臂和「给出去几条
#     规律 / 几张卡」那几笔账不在选卡线程里记, 等的人各自在自己那头记(_borrow_for_brief_bounded 的 _shown), 并上去
#     不动别人的账; 每个等的人拿到的是自己那份拷贝;
#   · 选卡跑完(成了、抛了都算)在它自己线程的 finally 里摘掉。等的人到点只是不等了, 不取消、不摘 —— 选卡照样跑完,
#     TV 照样写缓存, 这期间再来的人还并得上;
#   · 只在这一个进程里有效(deskcore 单进程)。重启就没了, 那时退回原来的样子: 再发一次, 多半命中 TV 的缓存;
#   · brief 拼不出来(摘要算不了)就不登记、不合并, 照原来各跑各的;
#   · 只并到还在正常时限里的那一次(_borrow_joinable): 馆员那次请求最多 LIBRARIAN_TIMEOUT_SEC, 过了这个数还多十秒都没
#     回来的是卡死的线程 —— 接着往上并, 这个键之后每次借卡都只能等到点。那种不并, 另起一次、把表里那一条换成新的。
_borrows_running: dict[tuple[str, str, str], tuple[cf.Future, float]] = {}      # 键 → (future, 起跑时的 time.monotonic())
_borrows_running_lock = threading.Lock()
_BORROW_JOIN_GRACE_SEC = 10.0


def _borrow_joinable(running: tuple[cf.Future, float] | None) -> cf.Future | None:
    """表里那一条还能不能并上去: 起跑不超过 LIBRARIAN_TIMEOUT_SEC + _BORROW_JOIN_GRACE_SEC 的回它的 future, 否则 None。"""
    if running and time.monotonic() - running[1] <= float(config.LIBRARIAN_TIMEOUT_SEC) + _BORROW_JOIN_GRACE_SEC:
        return running[0]
    return None


def _borrow_running_key(project: dict, delta: dict | None, arm: str) -> tuple[str, str, str] | None:
    """这次选卡在 _borrows_running 里的键: (项目, 发给馆员那份 brief 的 sha256, 臂)。算不出来回 None(不合并)。"""
    try:
        text = json.dumps(_borrow_request(project, delta, arm), sort_keys=True, ensure_ascii=False, default=str)
        return str(project.get("id")), hashlib.sha256(text.encode("utf-8")).hexdigest(), arm
    except Exception:  # noqa: BLE001 — 同样的意外 _borrow_for_brief 里会再碰到一次, 在那里留痕
        return None


def _run_borrow(fut: cf.Future, key, project: dict, delta: dict | None, user_id, arm: str) -> None:
    """选卡线程里跑的那一段: 不管怎么结束, 先把自己从 _borrows_running 里摘掉, 再把结果(或者异常)交给 ``fut``。
    只摘自己那一条(同一个键后来又登记了别的一次, 不动它)。先摘后交: 等的人一拿到结果, 表里就已经没有这一条 ——
    反过来的话, 紧跟着的下一次调用会并到一个已经跑完的 future 上, 拿到的是上一次的结果, 不是新选的。"""
    try:
        try:
            out = _borrow_for_brief(project, delta, user_id=user_id, arm=arm)
        finally:
            if key is not None:
                with _borrows_running_lock:
                    if (_borrows_running.get(key) or (None,))[0] is fut:
                        del _borrows_running[key]
    except BaseException as exc:  # noqa: BLE001 — _borrow_for_brief 承诺不抛; 真抛了也要让等的人醒过来, 不是等到点
        fut.set_exception(exc)
    else:
        fut.set_result(out)


def _borrow_for_brief_bounded(project: dict, delta: dict | None,
                              budget: float | None = None, *, user_id: str | None = None,
                              started: float | None = None, arm: str | None = None,
                              carry: bool = False, followup: bool = False, client=None,
                              rules: dict | None = None, _exposure_out: list | None = None) -> dict:
    """限时的借阅体: 和 ``_borrow_for_brief`` 一样绝不抛, 但只等 ``budget`` 秒, 到点先回。两个调用方:

    · ``open_project``(build_writing_brief): 不传 ``budget`` / ``arm``。**只等 ``OPEN_PROJECT_BORROW_SEC``**(D-232 起默认
      1.5 秒), 而且不超过整次回包目标里剩下的(``started`` 是 open_project 开始的时刻, 见 _brief_borrow_budget), 到点先把简报
      交出去; 臂在这里新定, 这一场的规律条数新记一条。D-232: open_project 在 T=0 权限闸一过就在后台线程里调这一层, 本地的
      4 路只读查库并行; 规则版本(rules)后算出来时通过 ``_exposure_out`` 里拿到的那条记录由 _patch_exposure_rules 补上。
    · ``borrow_lessons``(2026-11-11, 审计 A3): ``budget`` = ``BORROW_LESSONS_WAIT_SEC``, ``arm`` = 它已经定好的臂(沿用
      模型传回的那个; 这里不再发一次臂), ``carry`` = 这次是不是同一场接着借(记规律条数时和前面那次取大的, 见
      _note_patterns_shown), ``followup=True`` = 到点那句话换成 BORROW_STILL_SELECTING_NOTE, 存档那一行指标里记
      LESSONS_FOLLOWUP_TIMEOUT。``started`` = 它自己进来的那一刻(复审 on aw#187): ``budget`` 从那一刻算起, 归属校验那一读
      用掉的从里面扣; 不传就从进这一层算起。

    为什么要有这一层(TV 2026-10-08 审计 A-04): 借阅原来直接在 open_project 的同步路径上
    等满 ``LIBRARIAN_TIMEOUT_SEC``(60 秒), 而 MCP 客户端只容忍 ~22 秒 —— 超过的不是"少几张
    卡", 是**整份简报连 P0 硬约束一起丢**, 协议让模型停笔。TV 侧实测 09-22 冷借 13 次里
    12 次超过 22 秒。馆员选卡要跑一次 LLM, 把 60 秒改小不行(test_librarian_timeout 钉着);
    把等待从必经路径上拆出来才行。borrow_lessons 同理: 等 60 秒等来的是一次被客户端掐断的调用。

    到点之后选卡线程不取消: TV 那边会把这次选卡跑完并写缓存, 模型动笔之前调一次 borrow_lessons 就拿得到 ——
    那次选卡还在跑的话, borrow_lessons 等的就是它(_borrows_running), 不向馆员发第二次; 已经跑完了就是同参数命中缓存。
    ``detail`` 里写清该怎么办(BORROW_TIMEOUT_NOTE / BORROW_STILL_SELECTING_NOTE), 模型读得到。

    ``client``(2026-11-16): 调用方的库客户端, 只用来读那一句封面参考(_cover_note); 不传就没有那一句。那一步只用
    ``budget`` 里剩下的时间, 所以这一层最坏等多久和原来一样。

    W-62 ②(2026-11-30, D-188, 见 learned_group 那段): 组在这里定一次。北京日双号(withhold)、馆员也配好了的那天:
    选卡照常起或者并上去(同一份 _borrow_request、同一个臂、照样登记进 _borrows_running), 只是 ``budget`` 记成 0, 一秒都不等;
    交出去的(选卡回来的、到点的、出错的都一样)换成空的那一份(status empty, detail 是 HOLDOUT_DETAIL), 没有投流那句、
    封面那句(也就不读 TV 的封面表)。三笔账照记: 规律 0 条、卡 0 张(结局记 LESSONS_WITHHELD)、曝光是空的加上这一组。
    单号那天、开关关着、馆员没配: 和原来一字不差。没接 TV 的项目(D-188 补, 见 W62_UNMAPPED 那段): 单双号都和单号那天
    一样给, 只是记的组是 unmapped(曝光、留痕都是)。``rules``: open_project 传这一场规则的版本(见 _rules_version; 没算出来
    传 {}), borrow_lessons 不传。
    """
    # 组也在这里定一次(W-62 ②): open_project 和 borrow_lessons 都走这里, 入库不重算。没接 TV 的项目记 unmapped、天天照常给
    # (D-188 补, 见 W62_UNMAPPED 那段); 接没接只在开关开着时才问(关着就是 off, 不多读库), 进程里记 10 分钟。放在算等多久之前:
    # 10 分钟里头一次要读一次库, 这一读算在等待里, 整次回包的目标不变 —— open_project 那一份按剩下的时间算
    # (_brief_borrow_budget, 从 open_project 开始的时刻算起); borrow_lessons 那一份是固定的, 从进 borrow_lessons 算起
    # (``started``; 不传就从进这一层算起), 归属校验那一读和这一读用掉的都从里面扣(复审 on aw#187: 原来是加在固定的 18 秒外面,
    # 慢的一读能把回包推过客户端约 22 秒那一刀; 归属校验那一读原来也在计时之前)。回包里的 elapsed_ms 照旧写那一份
    # (``budget``), 接了 TV 的项目超时那一份回包一个字不变。
    # 这一读本身也限时(Codex on aw#187: 原来是同步读, 库卡住了照样能拖过那一刀, 双号那天也是): 最多等这一次还能等的那一份
    # (``limit``), 再夹一道 _PROJECT_TV_IDS_WAIT_SEC; 到点就是不知道, 照单双号(同读挂了), 后台那一读照样记进记忆
    entered = time.monotonic() if budget is None or started is None else started
    limit = (_brief_borrow_budget(started) if budget is None
             else max(0.0, float(budget) - (time.monotonic() - entered)))
    # 项目背景卡给馆员的那一行(§3.47)也看这个答案: W-62 开关关着时不定组, 只有 open_project 那一次、这一行给得出来时才为它
    # 读(同一个限时的读), 别的时候只看 W-62 那份备忘(不读库)
    holdout = learned_holdout_on()
    if holdout or (budget is None and _ctx_line_needs_mapping(project)):
        mapped = _project_mapped(client, project.get("id"), wait=limit)
    else:
        mapped = _ctx_mapping_from_memo(project.get("id"))
    group_at = _utcnow()                                # 组定下来的那一刻(接没接那一读之后), 留痕的 w62_at 记的就是它
    group, day = _learned_group_now(mapped=mapped if holdout else None, now=group_at)
    # 那一行在这里定一次, 填进发给馆员的项目行(选卡线程、并到同一次选卡的键用的都是这一份): 窗口里只给 mapped 是 False 的 ——
    # W-62 开关开着时就是上面定成 unmapped 的那一个答案, 后台那一读到点之后才落进备忘也不改这一次(复审 r2 12-01)
    line = _ctx_librarian_line(project, mapped=mapped, now=group_at)
    if line:
        project = {**project, "system_prompt": line}
    if budget is None:
        budget = wait = _brief_borrow_budget(started)
    else:
        budget = float(budget)
        wait = max(0.0, budget - (time.monotonic() - entered))
    deadline = time.monotonic() + wait
    # 臂在这里先定: 借阅超时 / 线程起不来, 简报也要带着臂交出去 (入库时原样传回)。调用方定好了的原样用
    arm = arm or _borrow_arm(project.get("id"), user_id)
    try:
        withhold = group == "withhold" and librarian_client.configured()
    except Exception as exc:                            # noqa: BLE001 — 认不出配没配就照原来借
        logger.debug("w62 withhold check skipped (%s)", type(exc).__name__)
        withhold = False
    if withhold:
        budget = wait = 0.0                             # 照常起 / 并上那次选卡, 只是不等(deadline 只给封面那句用, 这天不读)
    calllog.note(w62={"g": group}, w62_at=_w62_at(group_at))    # 这一次调用的留痕行里记是哪一组、哪一刻定的

    def _shown(out: dict, *, status: str | None = None) -> dict:
        err = out.pop(_BORROW_ERR_KEY, None)            # 出错的码只进留痕(下面借卡那一块), 不进回包
        if withhold:
            # 双号那天: 不管选卡回来了什么(卡、到点、出错), 交出去的都是这一份 —— 空的, status 还是协议列的五种之一
            out = {"lessons": [], "count": 0, "status": librarian_client.BORROW_EMPTY, "elapsed_ms": 0,
                   "detail": HOLDOUT_DETAIL, "validated_patterns": [], "flywheel_arm": arm}
            status = LESSONS_WITHHELD
        # 外部审计 11-02 F13: 这一次实际带出去几条规律(超时 / 线程起不来 = 0 —— 后台线程之后选完了也不算, 这一份回包里
        # 没有), 记在这个臂旁边。open_project 是新开的一场, 不和上一场取大(carry=False); borrow_lessons 的 carry 照它传的
        _note_patterns_shown(project.get("id"), user_id, arm, len(out.get("validated_patterns") or []), carry=carry)
        # 这一次实际带出去几张卡(超时 = 0), 给存档那一行指标(A3)
        _note_lessons_shown(project.get("id"), user_id, out, status=status)
        # 是哪几张卡、哪几条规律(2026-11-15): 查重 / 存档时写到底稿和 batch 上(见 _lesson_exposure 那段); W-62 起带上组
        rec = _note_lesson_exposure(project.get("id"), user_id, out, group=group, day=day, rules=rules)
        if _exposure_out is not None and rec is not None:
            _exposure_out.append(rec)                   # open_project: 规则版本后算出来, 调用方补进这条记录(_patch_exposure_rules)
        # 这一次调用的留痕行里借卡那一块(结局、几张、出错的码; 见 _lessons_log)
        calllog.note(lessons=_lessons_log(status or out.get("status"), len(out.get("lessons") or []), err))
        if withhold:
            return out
        note = _paid_boost_note(out.get("lessons"))
        if note:
            out["paid_boost_note"] = note               # 有投过流的帖的卡: 叫模型把卡上那一句转告用户(见常量)
        shelf_note = EXTERNAL_SHELF_NOTES.get(out.pop("external_shelf", None))
        if shelf_note:
            out["external_note"] = shelf_note           # 为什么没有外部参考卡(TV D-189, 见常量); 机器那个词不往外给
        cover = _cover_note(client, out.get("lessons"), min(COVER_NOTE_WAIT_SEC, deadline - time.monotonic()))
        if cover:
            # 借到的几篇帖封面的计数; 没有就没有这个键。值是 {text, task}: 拿它做什么跟着值走(见 covernote.TASK)
            out["cover_note"] = covernote.wrap(cover)
            calllog.note(cover_note=True)               # 这一次调用的留痕行里记一个布尔: 这句话发出去了(只在发了的时候记)
        return out

    def _failed(detail: str, err: str) -> dict:
        return _shown({"lessons": [], "count": 0,
                       "status": librarian_client.BORROW_ERROR,
                       "elapsed_ms": 0, "detail": detail[:300],
                       "validated_patterns": [], "flywheel_arm": arm, _BORROW_ERR_KEY: err})

    ex = None
    try:
        try:
            key = _borrow_running_key(project, delta, arm)
            with _borrows_running_lock:
                fut = _borrow_joinable(_borrows_running.get(key)) if key is not None else None
                if fut is None:                         # 没有正在跑的同一次选卡: 起一次, 登记上
                    fut = cf.Future()
                    ex = cf.ThreadPoolExecutor(max_workers=1, thread_name_prefix="borrow")
                    ex.submit(_run_borrow, fut, key, project, delta, user_id, arm)
                    if key is not None:
                        _borrows_running[key] = (fut, time.monotonic())
        except Exception as exc:  # noqa: BLE001
            # 线程池建不起来 / submit 失败 (RuntimeError: can't start new thread, 解释器关闭中…): 这一层的
            # 承诺和 _borrow_for_brief 一样是"绝不抛" —— 抛出去 open_project 整份简报连 P0 硬约束一起丢
            # (codex review on #93)。按借阅出错回, 简报照交。没起来的那次不登记。
            logger.warning("flywheel borrow could not start (project_id=%s): %s: %s",
                           project.get("id"), type(exc).__name__, exc)
            return _failed(f"借阅线程起不来: {type(exc).__name__}: {exc}", BORROW_ERR_NO_THREAD)
        try:
            # 拷一份: 同一个 future 可能有几个人在等, 各拿各的(调用方会往里加键)
            return _shown(copy.deepcopy(fut.result(timeout=wait)))
        except cf.TimeoutError:
            # 双号那天本来就不等(budget 0): 不是 TV 慢了, 记 debug, 不占 WARNING
            (logger.debug if withhold else logger.warning)(
                "flywheel borrow exceeded %s budget %.1fs (project_id=%s); "
                "replied without cards, borrow thread left running",
                "borrow_lessons" if followup else "open_project", budget, project.get("id"))
            return _shown({"lessons": [], "count": 0,
                           "status": librarian_client.BORROW_TIMEOUT,
                           "elapsed_ms": int(budget * 1000),
                           "validated_patterns": [], "flywheel_arm": arm,
                           "detail": BORROW_STILL_SELECTING_NOTE if followup else BORROW_TIMEOUT_NOTE},
                          status=LESSONS_FOLLOWUP_TIMEOUT if followup else None)
        except Exception as exc:  # noqa: BLE001 — 选卡那一头抛了(不该发生): 等它的每个人都按借阅出错回, 不往外抛
            logger.warning("flywheel borrow thread failed (project_id=%s): %s: %s",
                           project.get("id"), type(exc).__name__, exc)
            return _failed(f"{type(exc).__name__}: {exc}", BORROW_ERR_CRASH)
    finally:
        if ex is not None:
            ex.shutdown(wait=False)


def create_project(client, name: str, *, brand: str = "",
                   user_id: str | None = None,
                   team_id: str | None = None) -> dict:
    """新建一个项目。owner **恒由服务端按调用者所属团队定**, 不接受 owner 参数。

    为什么必须有这个工具(2026-08-27): 在此之前 deskcore 的十二个工具里没有
    "新建项目"这个动作 —— 建项目的代码当时只在老 Streamlit 工作台里。
    于是现场卡成死结: 文案想给新品牌开项目, 模型如实回答"我没有这个工具";
    想跳过项目直接写, skill 又强制要求先 open_project 取硬约束。**新品牌
    完全进不来**, 而这一层在任何文档里都没写。

    ⚠️ 签名里【没有】owner_id, 这是安全属性不是疏忽。归属恒等于
    ``_effective_team(user_id, team_id)``(单人模式等于 ``user_id``, 多写手团队模式等于该写手所属的
    ``team_id``, 避免新建项目只对单名写手可见、拆散历史库)。加一个 owner 参数就等于允许调用方
    往别人名下建项目 —— 归属只能由服务端定。

    撞名保护分两层, 都不是可选的:

    · **同名 → 不建**, 把已有项目的 id 还回去(``created=False``)。建重了的
      代价不是多一行: 两个同名项目 = 两套互不可见的历史库, 查重从此对这个
      方向失效, 而且**不报错**。宁可返回已有的。
    · **同品牌 → 照建, 但把兄弟项目列出来**(``siblings``)。"TUGE"已经有
      D-1..D-7 七个子项目, 再建一个叫"TUGE"的顶层项目多半是误操作, 但也可能
      是真的要开新方向 —— 这个只有人能判断, 所以给信息不拦。

    ── 2026-10-30 复审: 认得标成暂时不用的项目 ──────────────────────────────
    list_projects 默认不列标成暂时不用的项目(project_archived), 回头写一个旧品的写手在清单里找不到它, 模型照「清单里没有
    就建」建出一个空的同名项目 —— 历史稿、规则都在旧的那个里, 新的从零开始, 两边互不查重。所以建之前再找一遍: 名字一样
    (同上, 不分大小写和首尾空格)的不建, 回已有的那个, 它暂时不用就带 ``archived`` 并在 note 里说清; 暂时不用的项目里
    名字只差空格、标点、全半角、大小写的(_project_name_key), 给了品牌时品牌也一样, 同样不建、回它。兄弟项目里暂时不用的
    带 ``archived: true``。
    """
    if not user_id:
        logger.warning("create_project: 认不出调用者身份, 拒绝(项目归属按 owner 隔离) —— 服务端要配 DESKCORE_KEYS 或 "
                       "DESKCORE_DEFAULT_USER_ID")
        raise PermissionError(IDENTITY_REFUSED.format(what="不能建项目"))

    name = (name or "").strip()
    if not name:
        raise ValueError("project name must not be empty")
    brand = (brand or "").strip()
    project_owner = _effective_team(user_id, team_id) or user_id

    dupes = store.projects_with_exact_name(client, owner_id=project_owner, name=name)
    if dupes:
        hit = next((d for d in dupes if not project_archived(d)), dupes[0])    # 有在用的先回在用的
        if project_archived(hit):
            # 同名但品牌对不上(复审 2026-10-30): 照旧不建, 但先跟用户确认, 不叫模型闷头用
            mismatch = bool(brand) and _project_name_key(hit.get("brand") or "") != _project_name_key(brand)
            return _existing_idle_project(hit, name, confirm=mismatch)
        return {
            "project_id": hit["id"],
            "name": hit.get("name") or name,
            "brand": hit.get("brand") or "",
            "created": False,
            "note": (f"你名下已经有一个叫「{name}」的项目, 没有新建 —— "
                     "直接用这个 project_id。建同名的第二个会让历史稿分裂成"
                     "两套互不可见的库, 查重从此对这个方向失效。"
                     "确实要另开方向的话, 换一个能区分的名字。"),
        }
    # 名字只差写法的(见上面 2026-10-30 复审那段): 暂时不用的 list_projects 默认不列, 模型找不到才来建; 在用的也算 ——
    # 「TUGE D1」和「TUGE-D1」建成两个就是两套互不查重的历史库。写法不一样, 所以都先跟用户确认一句再用。
    near = _namesake(client, project_owner, name, brand)
    if near is not None:
        if project_archived(near):
            return _existing_idle_project(near, name, confirm=True)
        near_name = near.get("name") or ""
        return {
            "project_id": near["id"],
            "name": near_name,
            "brand": near.get("brand") or "",
            "created": False,
            "note": (f"已经有一个叫「{near_name}」的项目, 和「{name}」只差写法, 没有新建。先跟用户确认一句要写的是不是它: "
                     "是就直接用这个 project_id; 不是同一个方向, 换一个能区分的名字再建。"),
        }

    row = db.create_project(client, user_id=project_owner, name=name, brand=brand)
    pid = (row or {}).get("id")
    if not pid:
        # 不静默返回半个结果: 调用方拿不到 id 就没法接着 open_project, 而
        # "建成功了但没 id"会让人以为项目在库里, 下一步才炸且看不出根因。
        raise RuntimeError(
            f"建项目之后没拿到 id(name={name!r}) —— PostgREST 没回插入行, "
            "多半是 service client 的 returning 行为变了")

    # 暂时不用的兄弟项目带 archived: true(list_projects 默认不列它们, 模型得知道要带 include_archived 才看得见)
    siblings = [{"project_id": p["id"], "name": p.get("name") or "",
                 **({"archived": True} if project_archived(p) else {})}
                for p in store.projects_with_brand(client, owner_id=project_owner,
                                                   brand=brand)
                if p["id"] != pid] if brand else []

    out = {"project_id": pid, "name": name, "brand": brand, "created": True,
           "siblings": siblings}
    if siblings:
        out["siblings_note"] = (
            f"品牌「{brand}」名下已经有 {len(siblings)} 个项目。新建的这个是"
            "独立的一套历史库, 跟它们【不互相查重】。如果本意是在已有方向下"
            "继续写, 应该用那个项目而不是这个新的 —— 告诉用户, 让他确认。")
    # 新项目没有 tv_project_map 那一行, 判定那几步不跑(_judge_project_context)。接上它要 TV 的项目号, 只有负责人给得出来:
    # 推一条给负责人(配了才推), 再把后果和该找谁写进回包让模型告诉写手(ownernotice, 2026-11-16)。
    out["judge_setup"] = ownernotice.writer_note(name, ownernotice.notify_new_project(name, brand, pid))
    return out


MISSING_JUDGE_DAYS = 30


def projects_missing_judge(client, *, days: int = MISSING_JUDGE_DAYS, now: datetime | None = None) -> list[dict]:
    """近 ``days`` 天存过稿子、却没接判定服务的项目(``tv_project_map`` 里没有它), 标成暂时不用的不算。

    给 ``tv-map list`` 用的清点(2026-11-16): 新项目的提醒(ownernotice)可能没配、没发成、或者发了没人处理, 这里是
    事后能查到的那一份。只列还在写的 —— 早就不写的旧项目没接是常态, 列出来只会把真要处理的那一两个埋掉。
    回 ``[{"project_id", "name", "brand", "batches"}]``, 批次多的在前。"""
    since = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).isoformat()
    mapped = {m["project_id"] for m in store.tv_project_map(client) if m.get("project_id")}
    return [{"project_id": p["id"], "name": p.get("name") or "", "brand": p.get("brand") or "", "batches": p["batches"]}
            for p in store.projects_written_since(client, since)
            if p["id"] not in mapped and not project_archived(p)]


def comment_judge_scope_report(client, *, days: int = MISSING_JUDGE_DAYS, now: datetime | None = None) -> dict:
    """只读清点近 ``days`` 天 ``score_comments`` 的实际状态分布与各项目预期接入范围:
      · 每一条留痕行均经 ``calllog.comment_call_status`` 归为确定性非空状态(消除空状态行);
      · ``not_configured`` 统一归为纯本地检查(``local_only_calls``), **绝不计入通过**(``remote_passed_calls`` 只数 ``ok`` 且 ``passed=true``);
      · 项目单列三类: ``expected_local_only``(配置为纯本地检查)、``unmapped_active``(在用未关联项目, 待核实应接入范围, 不自动扩大付费接入)、
        ``expected_remote_degraded``(已关联或显式约定 ``remote`` 却出现未配置 / 远端失效, 单列排查修复)。"""
    since = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).isoformat()
    mapped = {str(m["project_id"]) for m in store.tv_project_map(client) if m.get("project_id")}
    rows = store.score_comments_metrics_since(client, since)
    by_status: dict[str, int] = {}
    per_proj: dict[str, dict[str, int]] = {}
    remote_judged = 0
    remote_passed = 0
    local_only = 0
    legacy_reclassified = 0
    for r in rows:
        meta = r.get("meta") if isinstance(r.get("meta"), dict) else {}
        com = meta.get("comments") if isinstance(meta.get("comments"), dict) else {}
        has_explicit_js = bool(
            calllog._valid_word_status(com.get("judge_status"))
            or calllog._valid_word_status(meta.get("judge_status"))
        )
        if not has_explicit_js:
            legacy_reclassified += 1
        st = calllog.comment_call_status(meta)
        by_status[st] = by_status.get(st, 0) + 1
        if st == judge_client.JUDGE_OK:
            remote_judged += 1
            if com.get("passed") is True:
                remote_passed += 1
        elif st == judge_client.JUDGE_NOT_CONFIGURED:
            local_only += 1
        pid = r.get("project_id")
        if isinstance(pid, str) and pid.strip():
            bucket = per_proj.setdefault(pid.strip(), {})
            bucket[st] = bucket.get(st, 0) + 1

    proj_rows = {str(p["id"]): p for p in store.projects_by_ids(client, list(per_proj)) if p.get("id")}
    expected_local_only: list[dict] = []
    unmapped_active: list[dict] = []
    expected_remote_degraded: list[dict] = []
    # 已关联或约定 remote 的项目: 除 ok 及调用方入参未定位/被拒(unresolved_post / refused)外,
    # 凡出现 timeout / not_configured / unavailable / error / jev_failed / policy_blocked / bad_request /
    # failed / interrupted / error_result / unknown_status 均属远端判定未正常完成, 必须进 expected_remote_degraded 单列排查。
    non_degraded_remote_keys = frozenset({
        judge_client.JUDGE_OK,
        JUDGE_UNRESOLVED_POST,
        "refused",
    })
    for pid, st_counts in per_proj.items():
        p = proj_rows.get(pid) or {"id": pid, "name": "", "brand": "", "default_params": "{}"}
        if project_archived(p):
            continue
        mode = _comment_judge_mode(p)
        total = sum(st_counts.values())
        entry = {
            "project_id": pid,
            "name": p.get("name") or "",
            "brand": p.get("brand") or "",
            "calls": total,
            "statuses": dict(sorted(st_counts.items())),
            "mapped": pid in mapped,
            "configured_mode": mode,
        }
        if mode == "local_only":
            expected_local_only.append(entry)
            continue
        is_expected_remote = (pid in mapped) or (mode == "remote")
        if is_expected_remote:
            if any(k not in non_degraded_remote_keys for k in st_counts):
                expected_remote_degraded.append(entry)
        else:
            unmapped_active.append(entry)

    key_fn = lambda item: (-item["calls"], item["name"], item["project_id"])
    expected_local_only.sort(key=key_fn)
    unmapped_active.sort(key=key_fn)
    expected_remote_degraded.sort(key=key_fn)
    return {
        "window_days": days,
        "total_calls": len(rows),
        "by_status": dict(sorted(by_status.items())),
        "remote_judged_calls": remote_judged,
        "remote_passed_calls": remote_passed,
        "local_only_calls": local_only,
        "blank_status_calls": 0,
        "legacy_reclassified_calls": legacy_reclassified,
        "expected_local_only": expected_local_only,
        "unmapped_active": unmapped_active,
        "expected_remote_degraded": expected_remote_degraded,
    }


# 项目名里只当分隔用的符号: 去掉它们之后「TUGE-D8」「TUGE D8」「TUGE·D8」是一个名字。不用 fingerprint.normalize(复审
# 2026-10-30): 它把所有标点和符号都去掉, 「D1-2」和「D12」、「2.0」和「20」、「¥99套餐」和「99套餐」会撞成一个键。
# 夹在两个数字中间的分隔符也留着(「D1-2」≠「D12」)。
_NAME_SEPARATORS = frozenset("-_‐‑‒–—―·・‧•/\\|、，,")


def _project_name_key(text: str) -> str:
    """项目名 / 品牌名比对用的键: 全半角统一(NFKC)、不分大小写、去掉空白和不夹在数字中间的分隔符(_NAME_SEPARATORS)。
    「TUGE-D8」「TUGE D8」「TUGE－Ｄ８」是同一个键;「D1-2」和「D12」不是。只给 create_project 找写法不同的同名项目用。"""
    t = unicodedata.normalize("NFKC", text or "").casefold().strip()
    out = []
    for i, ch in enumerate(t):
        if ch.isspace() or ch in _NAME_SEPARATORS:
            if 0 < i < len(t) - 1 and t[i - 1].isdigit() and t[i + 1].isdigit():
                out.append(ch)
            continue
        out.append(ch)
    return "".join(out)


def _namesake(client, user_id: str, name: str, brand: str) -> dict | None:
    """调用者名下名字(给了品牌时还有品牌)按 _project_name_key 一样的项目, 没有回 None。**在用的优先**(复审 2026-10-30:
    原来只找暂时不用的, 在用的「TUGE D1」和暂时不用的「TUGE-D1」同时在时会回后者, 稿子写进不用的那套历史库)。只看自己
    名下的(store.list_all_projects 按 owner 过滤), 别人的项目叫什么跟这次建不建没关系。键是空串(名字全是分隔符)不比。"""
    want = _project_name_key(name)
    if not want:
        return None
    want_brand = _project_name_key(brand) if brand else None
    hits = [p for p in store.list_all_projects(client, owner_id=user_id)
            if _project_name_key(p.get("name") or "") == want
            and (want_brand is None or _project_name_key(p.get("brand") or "") == want_brand)]
    return next((p for p in hits if not project_archived(p)), hits[0] if hits else None)


def _existing_idle_project(hit: dict, asked: str, *, confirm: bool = False) -> dict:
    """create_project 撞上标成暂时不用的项目时的回包: 不建, 回它。note 是给模型的话。

    ``confirm``: 名字只差写法、或者同名但品牌对不上 —— 不能确定就是用户说的那个, 先跟用户确认; 否则(同名、品牌对得上或
    没给品牌)是条件句: 用户要写的是这个品就照常用, 不提它暂时不用。"""
    name = hit.get("name") or asked
    brand = hit.get("brand") or ""
    if confirm:
        note = (f"已经有一个叫「{name}」" + (f"(品牌「{brand}」)" if brand else "") + "的项目, 和用户说的名字或品牌不完全一样, "
                "它标成了暂时不用, 所以 list_projects 默认不列; 没有新建。先跟用户确认一句要写的是不是它: 是就用这个 "
                "project_id 调 open_project; 不是同一个, 换一个能区分的名字再建。")
    else:
        note = (f"已经有「{name}」这个项目, 没有新建 —— 它标成了暂时不用, 所以 list_projects 默认不列。用户要写的是这个品, "
                "就直接用这个 project_id 调 open_project 照常写(历史稿和规则都在它里面), 不用跟用户提它暂时不用; "
                "确实要另开一个新方向, 换一个能区分的名字再建。")
    return {"project_id": hit["id"], "name": name, "brand": brand, "created": False, "archived": True, "note": note}


# ── 归档: 不用的项目不进清单、不进跨项目检查(2026-10-30 发布收尾) ──────────────────────────────────
# 主身份名下 41 个项目, 在用的六个左右。不用的那些照样排在 list_projects 里, 模型每场开头要在一长串里挑; score_drafts 的
# 跨项目检查(_cross_project_shadow)也拿它们的品牌词和近期标题去比 —— 一个早就不写的项目的品牌词出现在正文里, 就报一次
# 「可能串项目」, 写手要去核对一件跟这次无关的事。
# 不加迁移: 标记就是 projects.default_params 里的 "archived": true(同 delivery / isolation_terms, 整列存成 JSON 字符串)。
# 只有运维命令 cli project-archive 设 / 撤(project_archive), 没有任何路径自动写它, 写手那边也没有对应的工具。
# 归档不锁人: open_project 照常给整份简报, 只多带 archived 和一句给模型的话 —— 一个团队共用一个身份, 某个写手要接着写
# 一个旧项目是正当的, 拦下来就是把人关在门外。2026-10-30 复审: 那句话原来叫模型每次都跟用户确认一遍, 可写手点名要的项目
# 再被问「是这个吗」就是多余的一问(还像是在说他找错了)。现在只在模型自己挑的项目时确认; 写手点名了项目或品牌就照常写,
# 不提「暂时不用」。打开归档项目记一行日志(哪些不用的项目又被拿起来了, 负责人据此决定要不要撤销归档)。
ARCHIVED_KEY = "archived"
ARCHIVED_NOTE = ("「{name}」这个项目标成了暂时不用。用户点名要写这个项目或这个品牌的, 照常写, 不用跟用户提它暂时不用; "
                 "是你自己挑的这个项目(用户没点名), 动笔前先跟用户确认一句这次要写的就是它, 不是就换成用户要的那个项目。")


# list_projects 藏了暂时不用的项目时带的那一句(2026-10-30 复审): 只报个数(archived_hidden), 模型找不到用户要的品时会去
# create_project 建一个空的新项目; 这句话把「怎么看它们」直接说出来。说给模型听的, 不叫它转告用户。
ARCHIVED_HIDDEN_NOTE = ("另有 {n} 个标成暂时不用的项目没列出来。用户要写的品在上面找不到, 先带 include_archived=true 再调一次 "
                        "list_projects 看看, 在里面就直接用它, 别新建。")


def project_archived(project: dict | None) -> bool:
    """项目行 → 归档没有。只认 ``default_params`` 里的 ``"archived": true``(JSON 的 true, 字符串 "true" 不算)。

    ⚠️ ``default_params`` 解析不了按**没归档**算, 不抛: 一个写坏的 default_params 不能让在用的项目从清单里消失、
    或者从跨项目检查里漏掉。CLI 写之前用的是严格的 delivery.parse_params(解析不了就拒绝写), 这里是读, 宽着读。"""
    params = (project or {}).get("default_params")
    if isinstance(params, str):
        try:
            params = json.loads(params) if params.strip() else {}
        except (TypeError, ValueError):
            return False
    return isinstance(params, dict) and params.get(ARCHIVED_KEY) is True


def project_archive(client, project_id: str, *, archived: bool = True) -> dict:
    """运维命令 ``cli project-archive``: 设 / 撤一个项目的归档标记(``default_params.archived``)。

    不收 user: 同 delivery_format, 跑它的人握着 service_role key。写手那边没有这个工具 —— 哪些项目不用了是负责人定的。
    撤销是把键删掉, 不写 false: 「没有这个键」就是没归档, 库里不留两种表示同一件事的形状。
    写回时保留 default_params 里别的键(delivery / isolation_terms 等), 仍存成 JSON 字符串; default_params 本身解析
    不了就拒绝写(delivery.TemplateError, 同 delivery_format): 拿 {} 去合并会把别的键一起抹掉。
    已经是要的状态就不写(``changed`` false), 重复跑无害。"""
    project = store.project_row(client, project_id)
    if project is None:
        raise ProjectNotFound(f"project not found: {project_id}")
    was = delivery.parse_params(project.get("default_params")).get(ARCHIVED_KEY) is True
    out = {"project_id": project_id, "project_name": project.get("name") or "",
           "archived": was, "changed": False}
    if was == bool(archived):
        return out
    with params_write_lock(client, project_id):         # 拿到了再读一次, 在最新的那份上换自己这个键
        params = delivery.parse_params((store.project_row(client, project_id) or project).get("default_params"))
        params = {k: v for k, v in params.items() if k != ARCHIVED_KEY}
        if archived:
            params[ARCHIVED_KEY] = True
        store.set_project_default_params(client, project_id, json.dumps(params, ensure_ascii=False))
    out["changed"] = True
    # 以库里实际的值回报(同 record_rule / set_rule_state 的纪律), 不回报入参
    out["archived"] = project_archived(store.project_row(client, project_id))
    return out


def list_projects(client, *, user_id: str | None = None, team_id: str | None = None,
                  include_archived: bool = False,
                  report_sink: dict | None = None) -> list[dict]:
    """**我的**项目清单 + 每个项目手上有多少料。

    审计 COR-015: 这个清单原来返回**全库所有项目**(名称/品牌/owner_id/规则条数/
    指纹数), 而且是三个 needs_user=False 的工具之一 —— 也就是任一持有效 key 的
    调用方都能把整个库的项目台账拉出来, 顺带拿到一批可以喂给其它工具的
    project_id。现在按 owner 过滤, 判据收在 ``assert_project_access`` 的同一处口径。

    审计 SUP-004: 原来每个项目发 2 次查询(规则一次 + 指纹 count 一次), 40 个
    项目 = 81 次往返 —— 而这是模型最常调的第一个工具, 每次开工都要等它。
    更亏的是规则那次走的是 shared_memories, 它为了给相关性过滤准备数据会把每条
    规则的 **768 维 embedding** 一起拉回来, 而这里只用了两个 len()。

    现在是【3 次固定查询】: 项目清单 + 规则批量计数 + 指纹批量计数, 与项目
    个数无关(加 owner 过滤不改变这个性质 —— 它只是第一次查询多一个 .eq)。
    指纹计数走 migrations/004 的 RPC(PostgREST 不会 GROUP BY);
    RPC 没部署时退回逐项目 count —— 慢, 但清单仍然是对的。

    归档的项目默认不列(2026-10-30, 见 project_archived 上面那段); ``include_archived`` 为真时列出来、带 ``archived: true``。
    藏了几个写进 ``report_sink["archived_hidden"]``(同 memory.filter_soft_by_relevance 的 report_sink), 返回值仍是
    清单本身。藏掉的不算规则 / 指纹数 —— 计数仍是 3 次固定查询, 只是 id 少了。
    """
    if not user_id:
        logger.warning("list_projects: 认不出调用者身份, 拒绝(清单按 owner 隔离) —— 服务端要配 DESKCORE_KEYS 或 "
                       "DESKCORE_DEFAULT_USER_ID")
        raise PermissionError(IDENTITY_REFUSED.format(what="不能列项目"))
    owner = _effective_team(user_id, team_id) or user_id
    projects = store.list_all_projects(client, owner_id=owner)
    if not include_archived:
        live = [p for p in projects if not project_archived(p)]
        if report_sink is not None:
            report_sink["archived_hidden"] = len(projects) - len(live)
        projects = live
    if not projects:
        return []
    pids = [p["id"] for p in projects]

    rule_counts = store.rule_counts_bulk(client, pids, user_id=user_id)
    fp_counts = store.fingerprint_counts(client, pids)
    if fp_counts is None:
        # 迁移没跑: 退回 N 次 count。单个项目查失败按 0 计, 与旧行为一致 ——
        # 计数只是清单上的提示, 不该让整个 list_projects 挂掉。
        _rpc_missing_telemetry("deskcore_fingerprint_counts", pids[0])
        fp_counts = {}
        for pid in pids:
            try:
                fp_counts[pid] = (client.table("draft_fingerprints")
                                    .select("id", count="exact")
                                    .eq("project_id", pid).limit(1)
                                    .execute()).count or 0
            except Exception:
                fp_counts[pid] = 0

    # 补录副本数(TV 审计 B-19): 两次固定查询, 不随项目数增长(见 store.ingest_copy_counts)。
    ingest_counts = store.ingest_copy_counts(client, pids)

    out = []
    for p in projects:
        pid = p["id"]
        hard_n, soft_n = rule_counts.get(pid, (0, 0))
        row = {"project_id": pid, "name": p.get("name") or "",
               "brand": p.get("brand") or "", "owner_id": p.get("owner_id"),
               "hard_rules": hard_n, "soft_rules": soft_n,
               "fingerprint_count": int(fp_counts.get(pid, 0) or 0),
               # 补录进来的 item 数 —— 独立的一个数, 不是 fingerprint_count 的子集 (补录半途失败的
               # 副本有 item 没指纹, codex review on #93), 两者别相减。它的用处是让模型别把
               # "1,800 条积累"读成"写过 1,800 篇"。
               "ingest_copies": int(ingest_counts.get(pid, 0) or 0)}
        # 只有 include_archived 才会走到归档的项目; 没归档的行不加这个键, 清单形状和原来一样
        if project_archived(p):
            row["archived"] = True
        out.append(row)
    return out


# ══════════════════════════════════════════════════════════════════════
# 写作台 ↔ TV 的稿子对照 + 补录 (migrations/009, deskcore/tvlink.py)
# ══════════════════════════════════════════════════════════════════════

def _tv_owner(client, project_id: str) -> str:
    row = store.project_row(client, project_id)
    if row is None:
        raise ProjectNotFound(f"project not found: {project_id}")
    owner = row.get("owner_id")
    # 系统任务, 以项目 owner 的身份跑 —— 补录进去的稿子归 owner, 与运营在
    # WorkBuddy 里自己 commit 的一样。这里过一遍归属闸是为了让"每个项目级入口
    # 都调过 assert_project_access"这条不变量成立, 不是因为会拒(owner 必过)。
    assert_project_access(client, project_id, user_id=owner)
    return str(owner)


TV_SYNC_INGEST_CHUNK = 100    # 一次 ingest_published 补几条; 与 tools 的 50 上限无关


def _resolve_any_version(client, project_of: dict, version_id: str):
    """TV 自己带的 version_id 可能指向某个 item 的**旧版**(不是 best), 对照索引里
    只有 best 那一版。按对照表里的每个写作台项目再问一次库(items_for_versions
    只认本项目的 version, 别的项目的查不出来)。回 (project_id, item_id) 或 None。"""
    for pid in project_of:
        try:
            hit = store.items_for_versions(client, pid, [version_id]).get(version_id)
        except Exception:                            # noqa: BLE001
            logger.exception("tv_sync: 按 version_id 反查 item 失败 (project=%s)", pid)
            hit = None
        if hit:
            return pid, hit.get("item_id")
    return None


def tv_resolve(client, note_id: str, *, ingest: bool) -> dict:
    """人看过一条 ``ambiguous`` 之后的判定: 目前只有一种 —— "对不上, 按正文补录"。

    tv_sync 判不出的留 candidates 给人看、不硬猜(两版同标题的稿子, 正文都和笔记
    不像 —— 2026-09-18 TUGE那条, 两版都是评论稿, 真正的正文写作台里没有)。人看完
    说"对不上", 就该和 unmatched 一样把正文补进指纹库, 否则这篇发出去的稿子查重
    永远看不见它。判定结果写回 tv_note_links: match_kind → ingested, 带 version_id;
    原来的 candidates 保留, 前面加一条"人工判定"。之后每天的 tv_sync 把它当已对上
    跳过; --write-tv 对 ingested 不回写(见 _backfillable)。

    "指定某一版"这个判定**故意没有**: match_kind 的 CHECK 里没有 manual 一档,
    硬记成 body_exact 是撒谎。真需要时加迁移, 不在这儿蒙。
    """
    if not ingest:
        raise ValueError("tv_resolve 目前只有 --ingest 一种判定")
    link = store.tv_link(client, note_id)
    if link is None:
        raise ValueError(f"tv_note_links 里没有 {note_id!r} —— 先跑 tv-sync")
    if link.get("version_id"):
        raise ValueError(f"{note_id} 已经对上了({link['match_kind']} → "
                         f"{link['version_id']}), 没什么可判的")
    tv_project_id = link["tv_project_id"]
    maps = [m for m in store.tv_project_map(client) if m["tv_project_id"] == tv_project_id]
    target = next((m for m in maps if m.get("ingest_target")), None)
    if target is None:
        # W-10 (D-119): 没有补录目标是有意的(RIO ×5 这类只判不入库), 不是配错 —— 说明白, 不抛错。
        return {"note_id": note_id, "resolved": False, "ingest": None,
                "note": (f"{tv_project_id} 只判不入库(映射里没有补录目标, D-119): 对不上的就留 unmatched, "
                         "不用处理。真要补进指纹库, 先 tv-map add … --ingest-target 指一个写作台项目")}
    row = next((r for r in store.tv_notes(client, tv_project_id)
                if str(r.get("note_id")) == note_id), None)
    if row is None:
        raise ValueError(f"TV 里没有 {note_id!r}(被删了?)")
    note = tvlink.Note.from_row(row)
    if not note.body:
        raise ValueError(f"{note_id} 在 TV 里没有正文, 补不了")

    owner = _tv_owner(client, target["project_id"])
    report = ingest_published(client, target["project_id"],
                              [{"title": note.title, "body": note.body}],
                              user_id=owner, source=f"tv:{tv_project_id}")
    written = report.get("written") or []
    version_id = written[0]["version_id"] if written else None
    if not version_id:
        # 指纹库已有同正文(skipped_already_fingerprinted)或半途失败: 都不能把对照
        # 记成 ingested, 如实回报, 对照不动。
        return {"note_id": note_id, "resolved": False, "ingest": report,
                "note": ("没建成版本: " + (report.get("identity_error")
                                          or report.get("fingerprint_error")
                                          or "指纹库里已有同正文的稿子(对照没动)"))}
    item_id = None
    try:
        item_id = (store.items_for_versions(client, target["project_id"], [version_id])
                   .get(version_id) or {}).get("item_id")
    except Exception:                        # noqa: BLE001
        logger.exception("tv_resolve: 取 item_id 失败, 对照先不带 item_id")
    candidates = [{"note": "人工判定: 对不上, 按正文补录(tv-resolve --ingest)"}]
    candidates += list(link.get("candidates") or [])
    store.tv_links_upsert(client, [{
        "note_id": note_id, "tv_project_id": tv_project_id,
        "project_id": target["project_id"], "version_id": version_id, "item_id": item_id,
        "match_kind": "ingested", "score": None, "lag_days": None,
        "candidates": candidates, "updated_at": store.iso_now()}])
    return {"note_id": note_id, "resolved": True, "version_id": version_id,
            "item_id": item_id, "project_id": target["project_id"], "ingest": report,
            "note": f"{note_id} 按对不上补录: 版本 {version_id[:8]}, 对照改成 ingested"
                    + ("" if report.get("fingerprinted") else
                       " —— ⚠️ 指纹没写上, 跑 backfill --project " + target["project_id"])}


# 哪些对照可以写回 TV。ingested 排除: 版本是从这条笔记复制来的, 不是它的来源。
_TV_BACKFILL_KINDS = frozenset({"body_exact", "title_exact", "fuzzy", "edited", "tv_lineage"})
# 每晚给"以前对上、还没算过改动差异"的笔记补算多少条(013 上线后第一晚要补几百条, 之后每晚只有新对上的)
TV_SYNC_DIFF_BACKFILL = 500
# W-34(10-27): 按内容判的对照。tv_lineage 是 TV 自己说的、ingested 是从这条笔记复制的 —— 这两种 TV 正文换了也不重对。
_CONTENT_KINDS = frozenset({"body_exact", "title_exact", "fuzzy", "edited"})
# 每个 TV 项目每晚最多挪几条"整篇换了"的对照; 超了**一条都不挪**、差异先隔离、退出码 1, 等人看。BJS 那次是 14 条一起换
# (运营把一张表挪作他用), 若自动挪, 它们会被补录进儿童藻油项目, 而 D-129 要的是成人藻油 —— 成批的换由人定。
# 环境变量 TV_SYNC_RELINK_MAX 覆盖(人看过清单后手动放行; 0 = 只报不挪)。
TV_SYNC_RELINK_MAX = 5
# W-37(10-28): 飞书里删了的篇缺席多久才把它的差异降回旧口径。TV 每天完整同步一次: 真删了的, 第二晚起缺口就过一天半;
# 两次同步重叠 / 某次写库写一半, 活着的篇只会短暂进视图(不到一天), 不降 —— 降了它回来时 computed_at 是旧的(同一版不推),
# 中间若有人确认过摘要, 它就再也进不了摘要。
TV_VANISHED_GRACE = timedelta(hours=36)
# 人定过的对照不动: candidates 里带 D-xxx 决策号或"人工判定"的备注。不认 W-xx —— W-34 自己写的备注不能把链接钉死。
_PIN_RE = re.compile(r"(?<![A-Za-z])D-\d{3}(?!\d)|人工判定")
# 2026-11-02 外部审计 11-02 F04 复审: 只因为标题一样才分不出的帖(tvlink.weak_title_only —— 标题一样那几版的正文和它都不到
# EDITED_FLOOR、内容那一路什么都没对上), 查重底稿也没认领的, 记 ambiguous 等人看最多这么多天(从头一次这样判出来那晚算,
# 记在对照 candidates 的 WEAK_SINCE_KEY 里), 满了没人判就照常补录(W-10 没补录目标的记 unmatched)。不能一直挂着: ambiguous
# 不进补录、W-40 也不记它的文字(它没有版本), 发出去的文字查重一直看不见; 而人看完能做的也只有 tv-resolve --ingest(补录)。
# 一周: 至少赶上一次周检; 发之后才存档的那版(lag < 0 也在时间窗里)这几天里存进来, 内容那一路照样能对上。
TV_WEAK_TITLE_GRACE_DAYS = 7
WEAK_SINCE_KEY = "weak_title_since"


def _weak_title_since(link: dict | None) -> str | None:
    """这条笔记头一次判成"只有标题一样"的那天(UTC 日期, YYYY-MM-DD); 以前的对照没记过就是 None。"""
    for c in (link or {}).get("candidates") or ():
        if isinstance(c, dict) and c.get(WEAK_SINCE_KEY):
            return str(c[WEAK_SINCE_KEY])[:10]
    return None


def _weak_title_link(link: dict) -> bool:
    """以前按标题连上、存着的包含度又不到 EDITED_FLOOR 的对照(F04 复审): 字没变也要核, 所以连着的那一版不在对照索引里
    (不是 best 了)也要去库里取正文(_linked_versions_outside_index), 不然核不了、错的对照一直挂着。只有标题的稿(包含度 0)
    也会取到 —— 不多, 绝大多数连着的还是 best、在索引里, 不用取。"""
    try:
        return (link.get("match_kind") == "title_exact" and link.get("score") is not None
                and float(link["score"]) < tvlink.EDITED_FLOOR)
    except (TypeError, ValueError):
        return False


def _relink_max() -> int:
    raw = (os.environ.get("TV_SYNC_RELINK_MAX") or "").strip()
    if not raw:
        return TV_SYNC_RELINK_MAX
    try:
        return max(0, int(raw))
    except ValueError:
        logger.warning("TV_SYNC_RELINK_MAX=%r 不是整数, 按默认 %d", raw, TV_SYNC_RELINK_MAX)
        return TV_SYNC_RELINK_MAX


def _decision_pinned(link: dict) -> bool:
    """人定过的对照: candidates 里有一句带 D-xxx 决策号或「人工判定」。改指重对(AU-F02b)也不碰它。"""
    return any(isinstance(e, dict) and _PIN_RE.search(str(e.get("note") or "")) for e in (link.get("candidates") or []))


def _pinned(link: dict) -> bool:
    return link.get("match_kind") == "ingested" or _decision_pinned(link)


# ── AU-F02b(2026-12, TV D-173 第 7 条): 改指之前配上的对照重对一次 ─────────────────────────────────────────
# 运营在飞书里把一行的发布链接和账号一起换成另一篇帖(「改指」, D-173 第 1 条), note_id 不变。改指之前配上的对照是按旧帖的文字配的,
# 平时的同步重对不了它们: 补录的(ingested)是终态(_pinned), 字没变的按内容的对照每晚只记 already_linked。D-173 第 7 条把这几条
# 排给 aw: 12-01 生产库 12 条(补录的 10 条, 按内容的 2 条), 改指时刻取 audit_log 里最后一次改指; 「改指之后没重写过」的才算
# (见 _repoint_selection: updated_at 早于改指, 或按内容的回填标记 synced_to_tv_at 早于改指)。
# tv_sync(recheck_repointed=…): "dry" 只算、报会挪哪几条(这一晚别的照常, 一行都不因它多写); "apply" 挪 ——
# 按内容的走 W-34 挪对照那条路(每晚上限 TV_SYNC_RELINK_MAX、我们写回 TV 的旧血缘先撤回, 要 --write-tv); 补录的只在重对出按内容的
# 四种之一、对上一个写作台版本时才挪(own=False: 补录的从来不回填 TV), 别的一行不写(补录副本不在对照索引里, 对不上它自己)。
# 不带(None)就一行 audit_log 都不读, 和以前一样。挪走的那条在 candidates 前面记一句(TV_REPOINT_NOTE), 不带决策号, 不会钉死对照。
_REPOINT_KINDS = _CONTENT_KINDS | {"ingested"}
TV_REPOINT_MODES = ("dry", "apply")
TV_REPOINT_NOTE = "AU-F02b {day}: 改指之后重对 (原来 {kind} {v8})"


def _repoint_selection(client, existing: dict, notes_by_id: dict) -> dict:
    """这个 TV 项目里要重对的对照: 有版本、是按内容的四种或补录的、不是人定的、这晚读到了笔记, 而且这篇最后一次改指
    (tvlink.repoint_times)之后对照没重写过: 对照最后一次写(updated_at)早于改指; 或者是按内容的、回填标记(synced_to_tv_at)
    早于改指 —— 补 lag 那一步(store.tv_links_set_lag)只改 lag_days 也推 updated_at, 不重对; tv_sync 每次重写对照都把
    synced_to_tv_at 清空、cron 的 --write-tv 当晚再标成「现在」, 所以它早于改指就是改指之后没重写过(12-01 TUGE 那条 title_exact
    就是这样: 改指之后 5 个多小时补了 lag, updated_at 晚于改指, synced_to_tv_at 早 1,000 多小时)。补录的不回填、也不补 lag,
    只看 updated_at。回 ``{"selected": frozenset, "by_synced": frozenset, "error": str | None}``(by_synced: 只靠回填标记
    挑出来的, updated_at 不早于改指 —— 挪对照那一步不先把它们标成没回填, 见 tv_sync 撤回那段); audit_log 或对照的 updated_at
    读不到就一条都不选、记 error(这晚不重对, 别的照常)。"""
    cand = sorted(nid for nid, l in existing.items()
                  if nid in notes_by_id and l.get("version_id") and l.get("match_kind") in _REPOINT_KINDS
                  and not _decision_pinned(l))
    if not cand:
        return {"selected": frozenset(), "by_synced": frozenset(), "error": None}
    rows = store.tv_repoint_rows(client, cand)
    if rows is None:
        logger.warning("tv_sync: 改指重对读不到 truth_vault.audit_log, 这晚不重对")
        return {"selected": frozenset(), "by_synced": frozenset(), "error": "读不到 truth_vault.audit_log"}
    times = tvlink.repoint_times(rows)
    if not times:
        return {"selected": frozenset(), "by_synced": frozenset(), "error": None}
    upd = store.tv_links_updated_at(client, sorted(times))
    if upd is None:
        logger.warning("tv_sync: 改指重对读不到对照的 updated_at, 这晚不重对")
        return {"selected": frozenset(), "by_synced": frozenset(), "error": "读不到对照的 updated_at"}
    sel, by_synced = set(), set()
    for nid, t in times.items():
        u = tvlink._as_dt(upd.get(nid))
        l = existing.get(nid) or {}
        s = tvlink._as_dt(l.get("synced_to_tv_at")) if l.get("match_kind") in _CONTENT_KINDS else None
        if u is not None and u < t:
            sel.add(nid)
        elif s is not None and s < t:
            sel.add(nid)
            by_synced.add(nid)
    return {"selected": frozenset(sel), "by_synced": frozenset(by_synced), "error": None}


# ── 对照用的那一版对不上, 再对 item 存过的另一版(2026-11-26) ─────────────────────────────────────────
# 对照索引每个 item 只有一版(store.versions_for_linking: best, 没设 best 就是 version_num 最大的)。帖的文字要是这个 item 存过的
# 另一版 —— 对话里中间存过的一轮(改稿带 replaces_version_id 存的), 或者老的多引擎 item 里另一个引擎的那版 —— 主索引对不上它,
# 回流闸量「发布前写作台里的文字」也不算它。这是结构上的缺口; 11-26 生产库那 255 篇对不上的帖不归它管(它们和写作台里任何文字的
# 四字串重合都不到 15%, 见 tvlink.match_note_by_item 上面那段), 按现在的数据这一遍几乎对不上什么。
# 另一版不进主索引(兄弟版本互相分不出, 本来对得上的会变成 ambiguous): 主索引照旧先对; 只有对不上(unmatched)或只是标题一样
# (weak_title_only)的, 才拿「主索引 + 另一版」按 item 并起来再对一遍, 发布之后才存的另一版当不在(_OlderVersions.after)。
# 认的条件: 对上的是另一版、是按内容的四种之一、那一版不晚于发布(lag ≥ 0 或不知道) —— 发了之后才存的那版连上了也算不了改稿差异
# 和「接住」, 却会把一条倒着走的血缘写回 TV。不加新的 match_kind(要改 CHECK 约束和 TV 的 CAUGHT_KINDS): 照旧记
# body_exact / title_exact / fuzzy / edited, candidates 前面记一句(TV_OLDER_KEY), 不带决策号, 不会钉死对照。没认的, 对不上那一行
# 的分数取两遍里高的(miss_score 的口径: 帖的字有多少出自写作台, 另一版也是写作台的字, 发布之后才存的也算, 同主索引)。
# 认了也不马上连(复审 11-26): 查重底稿(W-38)在后面, 帖要是正好是哪一轮只查过重的字, 那份底稿比早先存的那一版更像 —— 先连上
# 那一版的话, 底稿永远转不了正, 两轮之间 AI 自己改的字还会被改稿差异记成「人改了什么」。所以 tv_sync 把它先放进补录名单走一遍
# 底稿: 底稿认得出一份(对手里不算这个 item 自己的几版)、帖又和那份底稿比和这一版更像, 才按底稿转正; 不然连到这一版上,
# 不补录(_apply 的 older_wait, tv_sync 的 _snap_beats_older)。底稿这晚读不出的先不连(连上就是终态), 明晚再对。
# 主索引对上 best 的照旧不等底稿(那是改这里之前就有的样子)。
TV_OLDER_KEY = "older_version"


@dataclasses.dataclass
class _OlderVersions:
    merged: tvlink.VersionIndex         # 主索引 + 另一版(第二遍、底稿的对手、回流闸量重合都用它)
    ids: frozenset                      # 另一版的 version_id
    best_of: dict                       # item_id → 对照用的那一版的 version_id(备注里点名)
    known: dict                         # 另一版的 version_id → Version
    days: tuple = ()                    # (北京日历日, version_id), 晚的在前: 挑发布之后才存的(after)

    @classmethod
    def build(cls, index: tvlink.VersionIndex, best: list, older: list) -> "_OlderVersions":
        merged = tvlink.VersionIndex.merged(index, tvlink.VersionIndex(older)) if older else index
        days = sorted(((tvlink._cn_day(v.created_at), v.version_id) for v in older if v.created_at is not None),
                      reverse=True)
        return cls(merged=merged, ids=frozenset(v.version_id for v in older),
                   best_of={str(v.item_id): v.version_id for v in best if v.item_id},
                   known={v.version_id: v for v in older}, days=tuple(days))

    def after(self, n: tvlink.Note) -> frozenset:
        """这篇帖发布之后才存的另一版(北京日历日晚于发布那天, 同 tvlink.lag_days < 0)。它当不了帖的来源: 第二遍当它不在
        (留着的话, 并成一版时它会挡住同一个 item 发布之前存的那版), 也不当底稿的对手(rivals)。帖没有发布时间回空。"""
        if n.publish_time is None or not self.days:
            return frozenset()
        day = tvlink._cn_day(n.publish_time)
        out = []
        for d, vid in self.days:
            if d <= day:
                break
            out.append(vid)
        return frozenset(out)

    def rivals(self, n: tvlink.Note, *, item: str | None = None):
        """查重底稿(W-38)的对手: 存过档的各版(best + 另一版), 去掉这篇帖发布之后才存的另一版(复审 11-26: 帖发了以后把它抄回
        写作台存的那一版, 不能让发布之前就查过重的那份底稿变成分不出、挂到底稿过期再被补录)。best 照旧都算(改这里之前的样子:
        发布之后才存的 best 对得上的话, 主索引已经连上了, 轮不到底稿)。``item``: 这个 item 的各版也不算 —— 第二遍已经对上了
        它的一版, 底稿是直接跟那一版比(tv_sync 的 _snap_beats_older), 不是拿它当对手。"""
        skip = self.after(n)
        if item is None and not skip:
            return self.merged
        return tvlink.IndexSubset(self.merged, (v for v in self.merged.versions if v.version_id not in skip
                                                and (item is None or str(v.item_id) != str(item))))

    def skipped_score(self, n: tvlink.Note, skip: frozenset) -> float | None:
        """发布之后才存的那几版另一版里, 时间窗里最高的包含度 —— 第二遍当它们不在, 对不上那一行的分数照旧算上(同
        tvlink._match_by_content: 时间窗里发布之后才存的也算)。帖太短没得比回 None。"""
        if not skip:
            return None
        ng = tvlink.grams(n.body)
        if len(ng) < tvlink.FUZZY_MIN_GRAMS:
            return None
        return max((self.merged.containment(ng, self.known[vid]) for vid in skip
                    if tvlink.in_window(tvlink.lag_days(n, self.known[vid]))), default=None)


def _match_with_older(n: tvlink.Note, index: tvlink.VersionIndex, older: _OlderVersions | None) -> tvlink.Match:
    """tvlink.match_note, 对不上 / 只是标题一样时再按 item 对一遍存过的另一版(上面那段)。tv_sync 的 _decide 和
    _miss_score_now 都走这里, 对不上时记的分数是同一个口径。认了的那一版 tv_sync 还要先让底稿(W-38)看一遍, 见 _apply。"""
    m = tvlink.match_note(n, index)
    if older is None or not older.ids or not (m.kind == "unmatched" or tvlink.weak_title_only(m)):
        return m
    skip = older.after(n)
    m2 = tvlink.match_note_by_item(n, older.merged, skip=skip)
    v = m2.version
    if (v is not None and v.version_id in older.ids and m2.kind in _CONTENT_KINDS
            and (m2.lag_days is None or m2.lag_days >= 0)):
        best = older.best_of.get(str(v.item_id)) if v.item_id else None
        note = ("另一版: 对照用的那一版对不上, 对上的是这篇稿子存过的另一版"
                + (f"(对照用的是 {str(best)[:8]}, 即 best, 没设 best 时是最新的一版)" if best else ""))
        return dataclasses.replace(m2, candidates=[{"note": note, TV_OLDER_KEY: True}] + list(m2.candidates or []))
    scores = [s for s in (m.score, m2.score, older.skipped_score(n, skip)) if s is not None]
    return dataclasses.replace(m, score=max(scores)) if scores else m


def _older_matched(candidates) -> bool:
    """这一行对照(的 candidates)是不是第二遍对上另一版的: 里面有 TV_OLDER_KEY 那一句。"""
    return any(isinstance(c, dict) and c.get(TV_OLDER_KEY) for c in (candidates or ()))


def _tv_text_state(prev: dict, n: tvlink.Note, fp_now: str, known: dict, linked_text: dict) -> str:
    """一条有版本的对照, TV 那边的正文现在怎样(W-34)。调用方已挡掉指纹没变的和没正文的。
    unverifiable: 连着的那一版取不到 —— 不判、不记指纹, 明晚再核(不能在取不到的那晚把"整篇换了"漏掉);
    replaced: 整篇换了(tvlink.still_same 不认); seed: 017 之前的对照第一次记指纹; edited: 改过字, 还是那一篇。
    只改了标题(指纹的正文那一半没变)直接算 edited: 写作台那版只有标题时, 改一两个字会被 still_same 判成换了一篇(review on aw#128)。"""
    if tvlink.body_unchanged(prev.get("tv_text_fp"), fp_now):
        return "edited"
    v = known.get(str(prev["version_id"])) or linked_text.get(str(prev["version_id"]))
    if v is None:
        return "unverifiable"
    if not tvlink.still_same(n, v):
        return "replaced"
    return "seed" if prev.get("tv_text_fp") is None else "edited"


def _linked_versions_outside_index(client, existing: dict, notes: list, fp_now: dict, known: dict,
                                   *, rematch: bool = False, also: frozenset = frozenset()) -> dict:
    """指纹变了(或 --rematch)、连着的那一版又不在对照索引里(不是 best 的旧版 / 别处的版本)的, 按项目去库里取标题和正文,
    好判换没换。取不到的就没有 —— 那条记 unverifiable、明晚再核, 不当成"没换"。10-27 生产库 0 条, 留着兜底。
    外部审计 11-02 F04 复审: 存着的包含度不到 EDITED_FLOOR 的 title_exact(_weak_title_link)字没变也取 —— F04 复核以前按标题
    连上的对照要那一版的正文, 那一版后来不是 best 了(改过稿)也得核得了。``also``: 改指重对(AU-F02b)挑出来的 note_id, 字没变也取。"""
    want: dict[str, set] = {}
    for n in notes:
        l = existing.get(n.note_id)
        if (l and l.get("version_id") and l.get("project_id")
                and (rematch or l.get("tv_text_fp") != fp_now[n.note_id] or _weak_title_link(l) or n.note_id in also)
                and not _pinned(l) and str(l["version_id"]) not in known):
            want.setdefault(str(l["project_id"]), set()).add(str(l["version_id"]))
    out: dict[str, tvlink.Version] = {}
    for pid, ids in want.items():
        try:
            got = store.versions_in_project(client, pid, sorted(ids))
        except Exception:                               # noqa: BLE001
            logger.exception("tv_sync: 取对照索引外的旧版失败 (project=%s), 这几条明晚再核", pid)
            continue
        for vid, r in got.items():
            out[vid] = tvlink.Version(version_id=vid, project_id=pid, title=(r.get("title") or "").strip(),
                                      body=(r.get("body") or "").strip(), created_at=None)
    return out


def _ingested_versions_to_check(client, existing: dict, notes: list, fp_now: dict) -> dict:
    """补录(``ingested``)的对照, TV 正文的指纹和记着的不一样(或 017 之前没记过)的, 按项目去库里取那一版的标题和正文
    (外部评审 11-04 F07)。补录副本不在对照索引里, 只能这样取; 取不到的就没有, 那条这晚不核。之后每晚只有改过字的那几条。"""
    want: dict[str, set] = {}
    for n in notes:
        l = existing.get(n.note_id)
        if (l and l.get("match_kind") == "ingested" and l.get("version_id") and l.get("project_id") and n.body
                and l.get("tv_text_fp") != fp_now[n.note_id]):
            want.setdefault(str(l["project_id"]), set()).add(str(l["version_id"]))
    out: dict[str, tvlink.Version] = {}
    for pid, ids in want.items():
        try:
            got = store.versions_in_project(client, pid, sorted(ids))
        except Exception:                               # noqa: BLE001
            logger.exception("tv_sync: 取补录的版本失败 (project=%s), 这几条明晚再核", pid)
            continue
        for vid, r in got.items():
            out[vid] = tvlink.Version(version_id=vid, project_id=pid, title=(r.get("title") or "").strip(),
                                      body=(r.get("body") or "").strip(), created_at=None)
    return out


def _diff_stamp(link: dict, diffed: dict[str, dict]) -> dict:
    """差异行的 computed_at: 新算的、或者换了一版的, 记现在(进下一份摘要); 同一版重算(--rematch / 口径过时)不带这一列,
    upsert 就留着原来的时间 —— 不然一次 rematch 会把早就看过的整批差异推过水位、每周 200 篇地重放。
    "同一版"按差异行自己记的 version_id 比, 不按旧对照: 对照已经改过、差异没跟上的(那晚写差异失败), 换的那版要进摘要。"""
    old = diffed.get(link["note_id"])
    if old is not None and str(old.get("version_id") or "") == str(link.get("version_id") or ""):
        return {}
    return {"computed_at": store.iso_now()}


def _diffable(link: dict) -> bool:
    """这一对能不能算"人在发布前改了什么"。⚠️ 写作台那版晚于发布的(lag_days < 0)不算(10-20): 首晚 440 条差异里
    212 条是发出去 6~7 天后才存进写作台的那版 —— 是把发出去的帖抄回来, 不是人改写作台的稿, 拿它们教写手就教反了。
    desk_gap 和 TV 的判据 C 早就这样判"接住"(lag_days ≥ 0 或没有)。"""
    return bool(link.get("version_id")) and link.get("match_kind") in _TV_BACKFILL_KINDS and (
        link.get("lag_days") is None or link["lag_days"] >= 0)


def _tv_edit_diffs(client, tv_project_id: str, links: list[dict], existing: dict[str, dict],
                   notes_by_id: dict, known: dict, *, dry_run: bool,
                   text_changed: frozenset | set = frozenset(), blocked: frozenset | set = frozenset(),
                   hold_lag: frozenset = frozenset()) -> dict:
    """对上的每一对算一条"人在发布前改了什么"(tvlink.edit_diff), 写 tv_edit_diffs(D-120 / W-23)。

    本次新对上的全算; 以前对上、还没有差异行或口径过时(diff_rev < tvlink.DIFF_REV)的补算(每晚最多
    TV_SYNC_DIFF_BACKFILL 条; 同一版重算不推 computed_at, 见 _diff_stamp)。只算真对上的
    (_TV_BACKFILL_KINDS, 不含 ingested —— 那一版就是从这条笔记复制的, 没有改动可言); 那一版不在 ``known`` 里
    (这晚读到的版本: 对照用的那一版、item 存过的另一版、今晚转正的底稿; tv_lineage 指到别处的版本不在)就跳过。
    **不抛**: 这是附加信息, 算不了也不能让对照本身失败。

    W-34(10-27): ``text_changed`` 是 TV 改过字、还是同一篇的 —— 差异按现在的正文重算(同一版, 不推 computed_at);
    ``blocked`` 是 TV 整篇换了、这晚没挪成的(超上限 / TV 的血缘没清掉 / tv_lineage) —— 差异隔离(降回旧口径),
    不算、不进摘要, 等对照挪好了再按新的那版算。"""
    try:
        diffed = store.tv_edit_diff_revs(client, tv_project_id) if not dry_run else {}
    except Exception as exc:                            # noqa: BLE001 — 013 没跑 / 库错: 这晚不算
        # 记日志、带回 error; cli 的 tv-sync 据它退出非零(codex review on aw#107), 对照照写
        logger.exception("tv_sync: 读已算过的改动差异失败 (tv=%s) —— 这晚不算差异", tv_project_id)
        return {"written": 0, "error": f"{type(exc).__name__}: {exc}"[:200]}
    # 每条笔记看它**现在**的对照(codex review on aw#113): 本次处理过的(新对上 / --rematch 重对)以本次为准,
    # 旧对照不再进补算 —— 不然重对到"发布后才存"的那版时, 被替掉的旧对照照样按当前口径算一遍、进摘要。
    current = {**existing, **{l["note_id"]: l for l in links}}
    # lag 是空的、但两边时间现在都有了的, 补上并写回对照(codex review on aw#113): 以前的对照有的没记 lag
    # (那时笔记还没有发布时间, 或者是老代码对上的), _diffable 把空当"不知道、放行", 抄回来的那版就混进差异。
    # W-38 复审(10-29): lag 以前按 UTC 日期减, 而 TV 的 publish_time 是北京那天的 0 点 —— 北京当天写、当天发的记成了 −1
    # (当成发了之后才存的, 不算差异、不算接住)。tvlink.lag_days 改成北京日历日之后, 存着 < 0、按现在的算法 ≥ 0 的也改回来;
    # 别的(差一天但同号的)不动, 判据只看正负。
    # 改指重对还没定下来的(hold_lag, 见 tv_sync): 这晚不往库里补(补了推 updated_at, 明晚挑不出来), 但照样按算出的 lag
    # 判算不算差异、降不降 —— 不然 lag 空着, _diffable 当「不知道、放行」, 发布后才存的那版就写进差异(codex review on aw#197)
    lag_fill: dict[str, int] = {}
    for nid, l in current.items():
        stored = l.get("lag_days")
        if (stored is None or stored < 0) and l.get("version_id") and l.get("match_kind") in _TV_BACKFILL_KINDS:
            n, v = notes_by_id.get(nid), known.get(str(l["version_id"]))
            lag = tvlink.lag_days(n, v) if n is not None and v is not None else None
            if lag is not None and (stored is None or lag >= 0):
                current[nid] = dict(l, lag_days=lag)
                if nid not in hold_lag:
                    lag_fill[nid] = lag
    # 要(重)算的: 还没有差异行、口径过时、或差异行记的那版和现在的对照不是同一版(重对之后那晚写差异失败了)
    stale = {nid for nid, d in diffed.items()
             if d["rev"] < tvlink.DIFF_REV or (nid in current and current[nid].get("version_id")
                                               and str(d.get("version_id") or "") != str(current[nid]["version_id"]))}
    stale |= set(text_changed) & set(diffed)            # TV 改过字(W-34): 同一版也按现在的正文重算

    def _ok(nid: str) -> bool:
        return (_diffable(current[nid]) and nid not in blocked and _draft_has_body(current[nid])
                and not _writer_text(current[nid]))

    def _writer_text(link: dict) -> bool:
        # 那一版是 record_edit 记下的写手手改版转正的(batch 的 params.via = record_edit, 2026-11-26): 那就是写手自己的字,
        # 算出来几乎都是「没改」, 会把 TV 的未改动率抬上去; AI → 人改了什么已经在 style_edits 里, 不再算一遍。不写差异行
        # (TV 的未改动只数有差异行的, 分母里就没有它), 万一已有的降回旧口径(下面 demote)。
        v = known.get(str(link.get("version_id") or ""))
        return v is not None and v.via == SNAPSHOT_VIA_RECORD_EDIT

    def _draft_has_body(link: dict) -> bool:
        # 写作台那版只有标题(W-36, 10-27): 没有正文可比, 算出来是"整篇都是新加的" —— HATHERINE 59 条 title_exact 连的就是
        # 这种稿, 13 条差异按当前口径进了摘要。这种对照不算差异, 已算过的降回旧口径。那版不在索引里的照旧(这里看不到)。
        v = known.get(str(link.get("version_id") or ""))
        return v is None or bool(fp.normalize(tvlink.strip_hashtags(v.body)))

    def _has_body(nid: str) -> bool:
        # 这晚 TV 读到的正文是空的(只剩标题 / 只剩话题): 不拿空正文算差异 —— 会算成"整篇删了"(review on aw#128)。
        # 只管算不算, 不管降不降: 已有的差异照旧, 有正文了再算。
        n = notes_by_id.get(nid)
        return n is not None and bool(n.body)

    seen = {l["note_id"] for l in links}
    fresh = {nid: current[nid] for nid in seen if _ok(nid) and _has_body(nid)}
    # 先筛掉算不了的(笔记不在这次读到的范围 / 那一版不在对照索引里), 再截到每晚上限: 不然一堆永远算不了的
    # 老对照占满名额, 后面能算的一直轮不到。TV 改过字的排最前(W-34): 那几条的旧差异是错的。
    eligible = sorted((dict(r, note_id=nid) for nid, r in current.items()
                       if nid not in seen and (nid not in diffed or nid in stale) and _ok(nid)
                       and _has_body(nid) and str(r["version_id"]) in known),
                      key=lambda r: r["note_id"] not in text_changed)
    backlog = eligible[:TV_SYNC_DIFF_BACKFILL]
    # 已经按当前口径算过、但对照现在不该算了的(重对到抄回的那版 / 补上的 lag < 0 / W-34 整篇换了还没挪成的): 降回旧口径,
    # 摘要就读不到它; 不删行(删数据由人在 SQL 编辑器里做)。
    demote = sorted(nid for nid, d in diffed.items()
                    if d["rev"] >= tvlink.DIFF_REV and nid in current and not _ok(nid))
    # 飞书里删了 / 挪走的篇(TV 的 v_notes_vanished, W-37, 10-28): 016 之后这晚读不到它们, 差异既不重算、上面也降不到,
    # 一直留在摘要里 —— 10-28 HATHERINE 一篇已删的帖子还是待读摘要里的一条"人改了什么"。缺席满 TV_VANISHED_GRACE 的,
    # 按当前口径算过的降回旧口径。只查这晚没读到的那几条(`--since` 窗口外的也没读到, 但不在视图里, 不会被降);
    # 查不了就这晚不降、报出来。降了之后那篇又读到了, 按"口径过时"重算(那一版还在对照索引里才算得了)。
    unread = sorted(nid for nid, d in diffed.items()
                    if d["rev"] >= tvlink.DIFF_REV and nid not in notes_by_id and nid not in demote)
    vanished: set[str] = set()
    vanished_error = None
    if unread:
        try:
            vanished = store.tv_long_vanished_note_ids(client, unread, min_gap=TV_VANISHED_GRACE)
        except Exception as exc:                        # noqa: BLE001
            logger.exception("tv_sync: 查 v_notes_vanished 失败 (tv=%s) —— 飞书删了的篇这晚不降", tv_project_id)
            vanished_error = f"{type(exc).__name__}: {exc}"[:200]
        demote = sorted(set(demote) | vanished)
    brands: dict[str, str] = {}
    rows = []
    for l in list(fresh.values()) + backlog:
        n, v = notes_by_id.get(l["note_id"]), known.get(str(l["version_id"]))
        if n is None or v is None:
            continue
        if v.project_id not in brands:
            try:
                brands[v.project_id] = (store.project_row(client, v.project_id) or {}).get("brand") or ""
            except Exception:                           # noqa: BLE001
                brands[v.project_id] = ""
        d = tvlink.edit_diff(v.title, v.body, n.title, n.body, brand=brands[v.project_id])
        # project_id = 那一版所在的写作台项目(写稿的那个), 不是 TV 项目的补录目标(W-39, 10-30): 一个 TV 项目对着几个写作台
        # 项目时, 改法回到写这篇稿的那个项目的摘要里; 按 TV 项目归会把 8～10 个方向压成一个、或同一条改法在几个项目里各出一次
        rows.append({"note_id": n.note_id, "tv_project_id": tv_project_id, "project_id": v.project_id,
                     "version_id": v.version_id, "match_kind": l["match_kind"],
                     "publish_time": n.publish_time.isoformat() if n.publish_time else None,
                     "draft_title": v.title[:120], "diff_rev": tvlink.DIFF_REV, **{k: d[k] for k in (
                         "changed", "title_changed", "published_title", "draft_chars", "published_chars",
                         "removed_count", "added_count", "edited_count", "removed_sentences", "added_sentences",
                         "edited_sentences", "brand_draft", "brand_published")},
                     **_diff_stamp(l, diffed)})
    out = {"computed": len(rows), "changed": sum(1 for r in rows if r["changed"]),
           "backfilled": sum(1 for r in rows if r["note_id"] not in fresh),
           "recomputed": sum(1 for r in rows if r["note_id"] in stale), "written": 0,
           "lag_filled": 0, "demoted": 0,
           "text_recomputed": sum(1 for r in rows if r["note_id"] in text_changed),
           "quarantined": sum(1 for nid in demote if nid in blocked),
           "vanished": len(vanished),
           # 改过字、该重算却被每晚上限挤掉的: tv_sync 这晚不给它们记指纹, 明晚再算
           "text_left": sorted({r["note_id"] for r in eligible[TV_SYNC_DIFF_BACKFILL:]} & set(text_changed))}
    if vanished_error:
        out["vanished_error"] = vanished_error
    if dry_run:
        out.update(lag_filled=len(lag_fill), demoted=len(demote))      # dry-run 报"会做多少"
        return out
    # 三笔各写各的、各记各的错: 先降口径(这一步才让该藏的行出摘要), 再补 lag, 最后写差异 —— 一笔失败不拖住另两笔
    # (降口径和补 lag 只看内存里的 current, 不依赖差异写没写成)。
    for key, err_key, fn, arg, what in (
            ("demoted", "demote_error", store.tv_edit_diffs_demote, demote, "差异降回旧口径"),
            ("lag_filled", "lag_error", store.tv_links_set_lag, lag_fill, "对照补 lag"),
            ("written", "error", store.tv_edit_diffs_upsert, rows, "改动差异写库")):
        if not arg:
            continue
        try:
            out[key] = fn(client, arg)
        except Exception as exc:                        # noqa: BLE001
            logger.exception("tv_sync: %s失败 (tv=%s)", what, tv_project_id)
            out[key] = getattr(exc, "done", 0)          # 分块的: 失败前已提交的那几块照实报
            out[err_key] = f"{type(exc).__name__}: {exc}"[:200]
    return out


def _backfillable(link: dict) -> bool:
    return bool(link.get("version_id")) and link.get("match_kind") in _TV_BACKFILL_KINDS


# ── 查重底稿转正(W-38, 2026-10-29) ────────────────────────────────────────────────────────
# 底稿按 (写作台项目, text_fp) 归成一篇; 转成版本时的 version_id 由这两样定出来(uuid5), 同一篇哪晚转都是同一个 id ——
# 一晚建了版本、写指纹 / 销牌半途断了, 第二晚认得出是它, 只补没做完的, 不再建一份。
_SNAPSHOT_NS = uuid.UUID("5d0a2f6e-38c1-4b7a-9e2d-0c8f1a6b3e38")
SNAPSHOT_NOTE = "W-38: 写作台查重时记下的底稿(没存过档), 按内容对上, 转成了版本"
# 只由 record_edit 记下的写手手改版转正的(2026-11-26): 那段字不是查重时记的, 对照上别写成查重
SNAPSHOT_NOTE_WRITER_EDIT = "W-38: record_edit 记下的写手手改版(没存过档、底稿里没有 AI 那一版对得上), 按内容对上, 转成了版本"
SNAPSHOT_RETAIN_DAYS = 60           # 底稿留多久(存的是稿子全文; tv-sync 只用近 SNAPSHOT_MAX_AGE_DAYS 天的)


def prune_snapshots(client) -> int | None:
    """底稿留够 SNAPSHOT_RETAIN_DAYS 天就删(存的是稿子全文, 多半没发出去; tv-sync 只用近 SNAPSHOT_MAX_AGE_DAYS 天的)。
    tv-sync --all 跑完调一次。回删了几行; 018 没跑回 None。别的错误上抛(CLI 记退出码 1)。"""
    try:
        return store.delete_old_snapshots(client, before=store.iso_ago(SNAPSHOT_RETAIN_DAYS))
    except Exception as exc:                            # noqa: BLE001
        if store.snapshots_table_missing(exc):
            return None
        raise


def _snapshot_version_id(project_id: str, text_fp: str) -> str:
    return str(uuid.uuid5(_SNAPSHOT_NS, f"w38:{project_id}:{text_fp}"))


def _snapshot_groups(rows: list[dict]) -> dict[str, dict]:
    """底稿行 → 按 (项目, text_fp) 归成的一篇, 键是转正后的 version_id。同一篇查了几次: 时刻、check_id、飞轮臂取第一次的
    (那时这篇就已经写出来了); 原文取最晚那次的(text_fp 一样, 只差标点空白 / 话题); angle_key 取最晚带了的那次, 写手跟着
    它走(销牌按发牌的人), 销牌只认那一次查重之前抽的(``key_checked_at``: 先没带 key 查过一次、抽了牌再带着 key 查的,
    按第一次的时刻就销不到那张牌, codex on aw#132), 都没带就取最晚那次的写手。``ok``: 至少有一次查重没被打回(pass / warn) —— 只被打回过的(撞了
    库里的稿, 多半是照抄发出去的帖)不转正(W-38 复审)。

    2026-11-26: 底稿还有两种没判定的行(gate_error / writer_edit, 见 SNAPSHOT_GATE_ERROR 那段)。真下过判定的行(pass / warn /
    reject)有的话由它们说了算: ok = 其中有 pass / warn —— 查重出错、重查被打回的, 写手手改、同样的字查重被打回的, 都不转正;
    一行判定都没有的, 行全是没判定的那几种(SNAPSHOT_NO_VERDICT)才 ok(认不出的 status 不转正)。``writer_edit_only``: 行全是
    writer_edit(转正的 batch 记 via = record_edit, 不记飞轮臂 / 看到的卡, 不算改稿差异; tv-sync 只拿它兜底, 见 tv_sync 那段)。
    同一个 ok 管着转正、补齐路径的 mark_only、回流闸量「发布前写作台里的文字」(_gate_snapshots), 口径一致。
    混着的组(writer_edit 和查重的行 text_fp 一样: 模型查过的正是写手手改后的那段字, 或写手只动了标点 / 话题)照普通底稿
    转正(via = snapshot, 算改稿差异) —— 有查重的行, 跟 B 之前一样; 飞轮臂取第一次不是 writer_edit 的那一行(复审 11-26:
    取第一行的话, 先记了 writer_edit 的组就丢了臂), 没有这样的行就没有臂。"""
    groups: dict[str, dict] = {}
    for r in sorted(rows, key=lambda r: (str(r.get("checked_at") or ""), str(r.get("id") or ""))):
        if not (r.get("project_id") and r.get("text_fp")):
            continue
        vid = _snapshot_version_id(str(r["project_id"]), str(r["text_fp"]))
        g = groups.get(vid)
        if g is None:
            g = groups[vid] = {"version_id": vid, "project_id": str(r["project_id"]), "ids": [],
                               "first_checked_at": r.get("checked_at"), "check_id": r.get("check_id"),
                               "flywheel_arm": None, "flywheel_arm_source": None,
                               "angle_key": None, "key_user": None, "key_checked_at": None, "user_id": None,
                               "ok": False, "notes": [], "_verdict": False, "_passed": False, "_bare_ok": True,
                               "_armed": False, "writer_edit_only": True}
        g["ids"].append(str(r["id"]))
        st = r.get("status")
        if not g["_armed"] and st != SNAPSHOT_WRITER_EDIT:
            # 臂取第一次不是写手手改版的那一行(没有 writer_edit 的组: 就是第一行, 同以前)
            g["flywheel_arm"], g["flywheel_arm_source"], g["_armed"] = (r.get("flywheel_arm"),
                                                                         r.get("flywheel_arm_source"), True)
        # 看到了哪几张卡(022 的那一列): 读得到这一列才带这个键; 取最早一次有记录的(同臂: 那时这篇就写出来了)
        if LESSON_EXPOSURE_KEY in r and not isinstance(g.get(LESSON_EXPOSURE_KEY), dict):
            g[LESSON_EXPOSURE_KEY] = r[LESSON_EXPOSURE_KEY] if isinstance(r[LESSON_EXPOSURE_KEY], dict) else None
        g["title"], g["body"] = r.get("title") or "", r.get("body") or ""
        g["user_id"] = r.get("user_id") or g["user_id"]
        if st in SNAPSHOT_VERDICTS:
            g["_verdict"] = True
            g["_passed"] = g["_passed"] or st in ("pass", "warn")
        else:
            g["_bare_ok"] = g["_bare_ok"] and st in SNAPSHOT_NO_VERDICT
        g["writer_edit_only"] = g["writer_edit_only"] and st == SNAPSHOT_WRITER_EDIT
        g["ok"] = g["_passed"] if g["_verdict"] else g["_bare_ok"]
        if r.get("angle_key"):
            g["angle_key"], g["key_user"] = str(r["angle_key"]), r.get("user_id") or g["key_user"]
            g["key_checked_at"] = r.get("checked_at")
    for g in groups.values():
        g["writer"] = g.pop("key_user") or g["user_id"]
        for k in ("_verdict", "_passed", "_bare_ok", "_armed"):
            g.pop(k)
    return groups


def _snapshot_batch_via(groups: list[dict]) -> str:
    """转正建的 batch 的 params.via: 这几篇全是只由 writer_edit 底稿来的(record_edit 记的写手手改版)记 record_edit, 别的照旧
    snapshot(2026-11-26)。tv-sync 据它不给连着这一版的帖算改稿差异(_tv_edit_diffs): 那一版就是写手自己的字。"""
    return SNAPSHOT_VIA_RECORD_EDIT if groups and all(g.get("writer_edit_only") for g in groups) else "snapshot"


def _snapshot_fp_payload(project_id: str, user_id: str, rows: list[dict]) -> list[dict]:
    """转正版本的指纹行, 同 _ingest_published_unlocked 的形状(不过闸 —— 帖已经发出去了), 但带着底稿的 angle_key。
    ``rows`` 每行 {version_id, title, body, writer, angle_key}: 底稿那一版一行; 发出去的帖跟底稿不一样的(改过的), 帖的
    原文也记一行在同一个 version_id 下 —— 以前补录会把发出去的文字记进指纹库, 转正了也不能少(W-38 复审)。"""
    out: list[dict] = []
    can_embed = dedup.embeddings_available()
    for start in range(0, len(rows), INGEST_EMBED_CHUNK):
        chunk = rows[start:start + INGEST_EMBED_CHUNK]
        vecs = dedup.embed_texts([g["title"] for g in chunk]) if can_embed else None
        for i, g in enumerate(chunk):
            vec = vecs[i] if vecs and i < len(vecs) and vecs[i] else None
            out.append({"project_id": project_id, "user_id": g.get("writer") or user_id,
                        "version_id": g["version_id"], "title": g["title"],
                        "opening": fp.opening_of(g["body"]), "title_embedding": vec,
                        "embedding_model": dedup.EMBEDDING_MODEL if vec else None,
                        "opening_hash": fp.opening_hash(g["body"]), "ngram_hashes": fp.ngram_hashes(g["body"]),
                        "angle_key": g.get("angle_key")})
    return out


def _fp_key(body: str) -> tuple:
    """指纹行按什么算同一行: 开头哈希 + 四字串 sketch(同 existing_fingerprint_sketches / 补录的去重)。"""
    return (fp.opening_hash(body) or "", tuple(sorted(fp.ngram_hashes(body))))


# W-40(10-30): 哪几种对照的帖, 发出去的文字要记在连着的那一版下。ingested 不用(版本就是从这篇帖抄进来的, 文字本来就在库里)
# —— 帖后来在飞书里改过的除外(外部评审 11-04 F07): tv_sync 的 _ingested_text_check 认出来, 单独把它加进这一步。
# body_exact 也要: 它只是正文前 40 字一样, 后面改过的照样有。
_PUBLISHED_FP_KINDS = frozenset({"body_exact", "title_exact", "fuzzy", "edited", "tv_lineage"})


def _fingerprint_published(client, pairs: list[tuple], *, known: dict, owners: dict, holder: str,
                           dry_run: bool = False) -> dict:
    """W-40: 帖对上了写作台的哪一版, 发出去的文字就记一行指纹在那一版下 —— 查重比的是写过的稿, 写手拿去改过再发的那一版
    原来不在库里, 下一篇照着发出去的帖写, 查重认不出(补录的帖、W-38 转正的帖早就是这样记的, 只有对上存档版本的漏了)。

    ``pairs``: ``[(note, project_id, version_id)]``, 只放今晚核过、按现在的正文还连着这一版的。按文字幂等, 正文和标题一起算
    (正文去标点空白后比四字串 sketch, 标题去标点空白后比): 那一版下已经有正文一样、标题也一样的行(底稿 / 存档那一行, 或者前一晚记过的帖)不再记; 帖和那一版只差话题标签的也算一样
    (帖读进来就剥了话题)。只改了标题的照样记一行(查重单看标题也会判死, 运营改过的标题不在库里就拦不住照着它起的标题)。
    行的时刻、写手、angle_key 跟那一版最早那行走 —— 是那一版的另一种写法, 不是今晚新写的稿(TV 的发帖对账按时间窗数稿子,
    记成今晚就多数一篇)。那一版一行指纹都没有的(改稿时 replaces_version_id 把整个 item 的指纹撤了重写、老的没指纹的版本、
    W-38 转了一半的), 时刻取那一版自己建的时刻、写手记项目 owner, 照样记 —— 帖还在外面, 不能因为那一版的行没了就漏掉。
    拿项目写锁(同补录 / 转正), 锁里重读一遍再写, 按 INGEST_EMBED_CHUNK 分批插(同补录)。
    回 ``{"checked", "to_write", "written", "no_rows", "error"}``(``no_rows``: 那一版没有指纹行、按它自己的时刻记的篇数);
    ``dry_run`` 只数不写。"""
    out = {"checked": len(pairs), "to_write": 0, "written": 0, "no_rows": 0, "error": None}
    by_pid: dict[str, list[tuple]] = {}
    for n, pid, vid in pairs:
        by_pid.setdefault(str(pid), []).append((n, str(vid)))

    def _text(body: str) -> tuple:
        # 正文按四字串 sketch 比(去标点空白之后的全文), 不带开头哈希: 开头哈希取的是原文前 25 字再规范化, 标点 / 空格一改窗口就挪,
        # 只改了标点的帖会被当成新文字再记一行
        return tuple(sorted(fp.ngram_hashes(body)))

    def _rows(items: list[tuple], meta: dict, versions: dict, times: dict) -> tuple[list[dict], int]:
        rows, no_rows, seen = [], 0, {}
        for n, vid in items:
            k = _text(n.body)
            if not k:
                continue
            m = meta.get(vid) or {"pairs": set(), "created_at": times.get(vid), "user_id": None, "angle_key": None}
            have = seen.get(vid)
            if have is None:
                have = seen[vid] = {(hk[1], fp.normalize(ht)) for hk, ht in m["pairs"]}
                v = versions.get(vid)
                if v is not None:
                    # 只差话题标签的帖算已经在库里, 前提是那一版自己的文字(标题 + 带话题的正文)真有一行 —— 那一版的行被撤光了的,
                    # 和它一模一样的帖也得记(codex on aw#133)
                    vt, vk = fp.normalize(v.title), _text(v.body)
                    if (vk, vt) in have:
                        have.add((_text(tvlink.strip_hashtags(v.body)), vt))
            t = fp.normalize(n.title)
            # 帖没标题的只比正文(不为一个空标题另记一行)
            if any(hk == k and (not t or ht == t) for hk, ht in have):
                continue
            have.add((k, t))
            no_rows += vid not in meta
            rows.append({"version_id": vid, "title": n.title, "body": n.body, "writer": m.get("user_id"),
                         "angle_key": m.get("angle_key"), "created_at": m.get("created_at")})
        return rows, no_rows

    for pid, items in by_pid.items():
        try:
            vids = sorted({vid for _, vid in items})
            meta = store.fingerprint_meta(client, pid, vids)
            versions = {vid: known[vid] for vid in vids if vid in known}
            outside = sorted(set(vids) - set(known))
            if outside:
                # 索引外的旧版(不是 best 的那版): 取正文和标题只为了认出"和那一版一样 / 只差话题标签"的
                versions.update({vid: tvlink.Version(version_id=vid, project_id=pid, title=(r.get("title") or "").strip(),
                                                     body=(r.get("body") or "").strip(), created_at=None)
                                 for vid, r in store.versions_in_project(client, pid, outside).items()})
            times: dict = {}

            def _fill_times(meta: dict) -> None:
                # 没有指纹行的版本按它自己建的时刻记; 锁里重读之后才没了行的(刚被改稿撤掉)也要补上(codex on aw#133)
                bare = sorted(set(vids) - set(meta) - set(times))
                if not bare:
                    return
                times.update({vid: versions[vid].created_at.isoformat() for vid in bare
                              if vid in versions and versions[vid].created_at})
                missing = [vid for vid in bare if vid not in times]
                if missing:
                    times.update(store.version_times(client, missing))

            _fill_times(meta)
            todo, no_rows = _rows(items, meta, versions, times)
            if not todo:
                continue
            if dry_run:
                out["to_write"] += len(todo)
                out["no_rows"] += no_rows
                continue
            with _project_write_lock(client, pid, holder):
                # 锁里重读: 锁外读完到这里, 别的 tv-sync / 转正可能刚把同样的文字记上
                meta = store.fingerprint_meta(client, pid, vids)
                _fill_times(meta)
                todo, no_rows = _rows(items, meta, versions, times)
                out["to_write"] += len(todo)
                out["no_rows"] += no_rows
                payload = _snapshot_fp_payload(pid, owners.get(pid), todo)
                for p, r in zip(payload, todo):
                    p["created_at"] = r["created_at"] or store.iso_now()
                for start in range(0, len(payload), INGEST_EMBED_CHUNK):
                    out["written"] += store.write_fingerprints(client, payload[start:start + INGEST_EMBED_CHUNK])
        except Exception as exc:                        # noqa: BLE001 — 对照已经写了; 没记上的明晚按文字再补
            logger.exception("tv_sync: 帖的文字记进指纹库失败 (project=%s)", pid)
            out["error"] = out["error"] or f"{type(exc).__name__}: {exc}"[:300]
    return out


def _promote_snapshot_groups(client, project_id: str, groups: list[dict], *, owner: str, holder: str) -> dict:
    """把这几篇底稿转成写作台的版本(W-38), 和存过档的一样: 建 batch / item / version(时刻 = 第一次查重)、写指纹(不过闸)、
    销牌(只销写手自己在查重之前抽的那张)、底稿行记上转正。同一晚同一次查重(check_id)的几篇一个 batch(一轮的帖分几晚发,
    就分几个 batch, params.check_id 一样)。拿项目写锁(同 commit / 补录)。

    回 ``{"items": {version_id: item_id}, "minted", "already", "fingerprinted", "consumed", "marked", "error",
    "superseded"}``: ``items`` 里有的才是真建成的版本(可以连对照); ``error`` 非空时其余的这晚没转成、明晚再来;
    ``superseded``: 拿到锁时底稿已经被存档记走了的, 这晚不转; ``fingerprinted_meanwhile``: 拿到锁时帖的文字已经进了
    指纹库的(刚被补录), 这晚不转。版本建成之后的几步(指纹 / 销牌 / 标记)断了不撤版本: 之后
    tv_sync 认出它已经有版本(同一个 id), 只补没做完的。``wait_for_post`` 的(补的这晚帖还没连上)只补指纹 / 销牌, 不记转正。"""
    out = {"items": {}, "minted": 0, "already": 0, "fingerprinted": 0, "consumed": 0, "marked": 0, "error": None,
           "superseded": [], "fingerprinted_meanwhile": []}
    with _project_write_lock(client, project_id, holder):
        # 拿到锁再看一眼底稿还是不是没转正(codex on aw#132): tv-sync 读底稿到这里之间, commit_drafts 可能刚把同样文字的稿子
        # 存了档、把底稿记到了那一版(_supersede_snapshots, 同一把锁) —— 再按底稿建一份, 同一篇就有了两个版本, 牌销给了存档
        # 那一版、对照却连着这一版。这几篇这晚不转, 明晚主索引对存了档的那一版。
        state = store.snapshot_states(client, [i for g in groups for i in g["ids"]])
        out["superseded"] = sorted({g["version_id"] for g in groups
                                    if any(state.get(i) not in (None, g["version_id"]) for i in g["ids"])})
        groups = [g for g in groups if g["version_id"] not in out["superseded"]]
        vids = [g["version_id"] for g in groups]
        if not groups:
            return out
        have = store.items_for_versions(client, project_id, vids)
        # 要新建版本的, 拿到锁再核一次帖的文字是不是已经在指纹库里了(codex on aw#132): 锁外核过之后、拿到锁之前, 别的补录
        # 可能刚把同一篇帖记成了副本 —— 再转正就是同一篇两个版本。这几篇这晚不转, 明晚照锁外那一关走(补录那条路)。
        # 已经有版本的(补齐)不核: 帖的文字可能正是前一晚转正时记在它自己名下的。
        fresh = [g for g in groups if g["version_id"] not in have]
        posted = [(g, fp.opening_hash(b), tuple(sorted(fp.ngram_hashes(b)))) for g in fresh for _, b in g.get("notes") or ()]
        if posted:
            seen = store.existing_fingerprint_sketches(client, project_id, [h for _, h, _ in posted if h])
            out["fingerprinted_meanwhile"] = sorted({g["version_id"] for g, h, sk in posted if h and sk in seen.get(h, ())})
            groups = [g for g in groups if g["version_id"] not in out["fingerprinted_meanwhile"]]
            if not groups:
                return out
        out["items"].update({vid: (hit or {}).get("item_id") for vid, hit in have.items()})
        out["already"] = len(have)
        by_check: dict[str, list[dict]] = {}
        for g in groups:
            if g["version_id"] not in have:
                by_check.setdefault(str(g.get("check_id") or g["version_id"]), []).append(g)
        for check_id, gs in by_check.items():
            first = gs[0]
            # client_mark 明写 unknown(2026-11-17, §3.37): 转正是 tv-sync 在做, 稿子是哪个客户端查的重它不知道 —— 不写的话会
            # 被 CLI 的进程默认记成 server_job。要知道就拿 check_id 的前 8 位对查重那一行调用留痕的 meta.check8
            # 全是写手手改版(writer_edit)的: via = record_edit, 不记飞轮臂、不记看到了哪几张卡 —— 是人写的字(2026-11-26);
            # 它们没有 angle_key, 下面也不销牌
            via = _snapshot_batch_via(gs)
            params = {"source": "deskcore", "via": via, "check_id": check_id,
                      clientmark.KEY: clientmark.UNKNOWN.as_dict()}
            if via != SNAPSHOT_VIA_RECORD_EDIT and first.get("flywheel_arm") in FLYWHEEL_ARMS:
                params.update(flywheel_arm=first["flywheel_arm"],
                              flywheel_arm_source=first.get("flywheel_arm_source") or "recomputed")
            # 这一轮查重时看到了哪几张卡(2026-11-15): 底稿那一列读得到就带过来(null = 那次查重时不知道); 022 没跑、
            # 读不到那一列就没有这个键
            seen = [g[LESSON_EXPOSURE_KEY] for g in gs if LESSON_EXPOSURE_KEY in g]
            if seen and via != SNAPSHOT_VIA_RECORD_EDIT:
                params[LESSON_EXPOSURE_KEY] = next((e for e in seen if isinstance(e, dict)), None)
            minted = store.mint_draft_identity(
                client, project_id, str(first.get("writer") or owner), "",
                [{"version_id": g["version_id"], "title": g["title"], "body": g["body"], "keywords": [],
                  "created_at": g.get("first_checked_at")} for g in gs],
                batch_params=params)
            out["items"].update(minted.get("versions") or {})
            out["minted"] += len(minted.get("versions") or {})
            if minted.get("error") and not out["error"]:
                out["error"] = f"建版本: {minted['error']}"[:300]
        done = [g for g in groups if g["version_id"] in out["items"]]
        if not done:
            return out
        try:
            work = [g for g in done if not g.get("mark_only")]
            # 按文字补, 不按版本: 前几晚写了底稿那一行、发出去的帖那一行还没写的(帖那时还没连上), 这晚照样补上
            have_fp = store.fingerprint_keys(client, project_id, [g["version_id"] for g in work])
            rows: list[dict] = []
            for g in work:
                seen = set(have_fp.get(g["version_id"], ()))
                if _fp_key(g["body"]) not in seen:
                    rows.append(g)
                # 帖和底稿只差话题标签的不另记(帖读进来就剥了话题, 底稿原样存)
                seen |= {_fp_key(g["body"]), _fp_key(tvlink.strip_hashtags(g["body"]))}
                for title, body in g.get("notes") or ():
                    k = _fp_key(body)
                    if k[0] and k not in seen:
                        seen.add(k)
                        rows.append({**g, "title": title, "body": body})
            if rows:
                out["fingerprinted"] = store.write_fingerprints(client, _snapshot_fp_payload(project_id, owner, rows))
            consumed = store.angle_consumed_by(client, project_id, [g["version_id"] for g in work])
            for g in work:
                # B-20: 版本真建成了才销; 已经销给它的(前一晚半途断了)不再销第二张
                if g.get("angle_key") and g["version_id"] not in consumed:
                    if store.consume_own_angle(client, project_id, g["angle_key"], g["version_id"],
                                               user_id=g.get("writer"),
                                               drawn_before=g.get("key_checked_at") or g.get("first_checked_at")):
                        out["consumed"] += 1
            for g in done:
                if g.get("wait_for_post"):
                    continue                            # 帖还没连上: 先不记转正, 等连着它的那个 TV 项目补上帖的文字
                out["marked"] += store.mark_snapshots_promoted(client, g["ids"], version_id=g["version_id"],
                                                               note_id=g.get("note_id"))
        except Exception as exc:                        # noqa: BLE001 — 版本已在, 对照照连; 明晚补齐
            logger.exception("tv_sync: 底稿转正后写指纹 / 销牌 / 标记失败 (project=%s)", project_id)
            out["error"] = out["error"] or f"转正后续: {type(exc).__name__}: {exc}"[:300]
    return out


# ── 定稿版本一行指纹都没有的, 夜里补回来(外部评审 11-04 F05, 2026-11-04) ─────────────────────────────────
# 改稿(replaces_version_id)先把旧 item 的指纹整个摘掉、查重、再原子写新的; 普通异常有 _restore_stash 放回, 可进程在这几秒里
# 被杀(SIGKILL / OOM / 部署重启)就放不回了: item 的 best 还是旧版(add_version_to_item 没跑到), 旧稿从查重里消失, 项目还有别的
# 历史时一声不响。`cli backfill` / `doctor --gap` 能补, 但都是手动的。所以 tv-sync 每晚顺手看一眼: 接着的写作台项目里, 写作台
# 自己产的(ai_engine = deskcore)定稿版本没有指纹行的, 拿项目写锁(改稿也持这把锁, 不会和正在跑的改稿撞), 用 backfill 那一套
# 补上(锁里重读一遍, 幂等), 记 WARNING。没改 score_drafts 的顺序 —— 改成一个事务是另一件事(要改 RPC 和迁移)。
# 补回的行没有 angle_key(原来那行的坐标跟着删了), 写手记 item 的 user_id。
# 复审(同日): 定稿版本没有指纹行不一定是进程被杀。改稿的新指纹入了库、挂到旧 item 上那一步失败(commit_drafts 的 replace_error)
# 时, best 还指着旧版、旧版的行是故意撤掉的, 新的文字在同一个 item 的新版下 —— 再把旧稿的文字补回去, 一篇帖的新旧两版就都在
# 查重里了。所以同一个 item 别的版本还有指纹行的不补(只数 skipped)。版本行未建成的改稿另核对批次里的指纹关联;
# 日志也就不猜原因。
# codex review on #146: (1) 锁外看到的缺口只是"可能缺" —— 改稿正摘着旧版的行时 tv-sync 看了一眼, 等它拿到锁, 那次改稿可能已经
# 把新版和新指纹写进库(best 没挪)。补哪几版只按【锁里】重读的指纹行、同 item 的版本、item 的定稿版本来定。(2) 点名的那几版按 id
# 直接取, 不受回填翻页的 5000 上限; 补完在锁里再读一遍, 还是没有行的数进 ``unrepaired``(夜报亮红), 不再是 missing 1 / rebuilt 0
# 而一声不响。
# 复审(review on #146, 第二轮): (a) 锁外已经认出"同 item 别的版本有行"的, 锁外就跳掉、不去拿锁 —— 跳过只会少补、不会把故意撤掉
# 的行补回去, 锁外判是安全的方向; 不然这种永远修不好的状态每晚都要拿一次锁、让存稿等着。要补的决定仍只在锁里下。(b) 锁里只按
# 点名的那几版(和它们同 item 的版本)查指纹行, 不再整项目翻三遍。(c) 锁没等到(IngestBusy)或锁里半途出错、还没定下来的那几版,
# 记进 ``unverified`` 并点名, 夜报照样说出是哪几篇, 不只剩一句 error。(d) 预演也按 item 现在的定稿版本筛一遍, 和真跑报的一样。

def _replaced_on_item(client, pid: str, vids: dict[str, str | None], gap: list[str],
                      have: set[str] | None = None) -> set[str]:
    """``gap`` 里同一个 item 更新的版本(version_num 比它大)有指纹行的那几版(改稿落了地、只是 best 没挪过去)。``have`` 不给就
    按那些兄弟版本的 id 现查。

    只认更新的那几版(2026-11-26): tv-sync 开始把帖连到 item 存过的另一版上(_match_with_older), W-40 把发出去的文字记在那一版下。
    之后这个 item 再改稿、进程在撤光整个 item 的行之后被杀, best 就没有行了; 第二晚 W-40 先把那一版的行记回来, 自愈再看时
    「同 item 别的版本有行」—— 原来会当成改稿没挂上 item、跳过, best 的文字就再也补不回来。改稿没挂上 item 时有行的是新建的
    那一版, 它的 version_num 总比 best 大; version_num 比 best 小的那版有行, 是帖的文字, 不说明改稿落了地。"""
    items = [vids[v] for v in gap if vids.get(v)]
    siblings = store.version_ids_of_items(client, items) if items else {}

    def newer(v: str) -> list[str]:
        sibs = siblings.get(str(vids.get(v)), ())
        own = next((s["version_num"] for s in sibs if s["id"] == v), None)
        # 自己那一版没取到(不该有): 照原来的口径, 兄弟版本都算
        return [s["id"] for s in sibs if s["id"] != v and (own is None or s["version_num"] > own)]

    # 未成功挂到 item 的新稿只留下指纹。仅在同一批、同一 item 的
    # 关联仍指向本项目真实存在的指纹时跳过，旧标记不阻止正常修复。
    batch_ids = store.batch_ids_of_items(client, items) if items else {}
    params = store.batch_params(client, list(batch_ids.values())) if batch_ids else {}
    candidates = {}
    for v in gap:
        item = str(vids.get(v))
        pending = params.get(batch_ids.get(item), {}).get(f"revision_gap:{item}")
        candidates[v] = newer(v)
        if isinstance(pending, str) and pending and pending != v:
            candidates[v].append(pending)
    if have is None:
        sib_ids = {s for ids in candidates.values() for s in ids}
        have = store.fingerprinted_version_ids(client, pid, sib_ids) if sib_ids else set()
    return {v for v, ids in candidates.items() if any(s in have for s in ids)}


def _heal_fingerprint_gaps(client, best: dict[str, dict[str, str | None]], *, holder: str,
                           dry_run: bool = False) -> dict:
    """``best``: ``{项目: {写作台定稿版本的 version_id: item_id}}``。
    回 ``{"checked", "missing", "rebuilt", "skipped", "unrepaired", "unverified", "error", "samples", "unrepaired_samples",
    "unverified_samples"}``。``unverified``: 锁外看着缺、但出错(多半是锁没等到)没来得及在锁里核的。"""
    out = {"checked": 0, "missing": 0, "rebuilt": 0, "skipped": 0, "unrepaired": 0, "unverified": 0, "error": None,
           "samples": [], "unrepaired_samples": [], "unverified_samples": []}

    def _skip(pid: str, vs, why: str) -> None:
        if vs:
            out["skipped"] += len(vs)
            logger.info("tv_sync: %d 个定稿版本没有指纹行、但%s, 不补 (project=%s): %s",
                        len(vs), why, pid, ", ".join(sorted(vs)[:5]))

    def _missing(pid: str, gap: list[str]) -> None:
        out["missing"] += len(gap)
        out["samples"].extend({"project_id": pid, "version_id": v} for v in gap[:max(0, 5 - len(out["samples"]))])
        logger.warning("tv_sync: %d 个写作台定稿版本没有指纹行, %s (project=%s): %s",
                       len(gap), "预演不补" if dry_run else "按 backfill 补回", pid, ", ".join(gap[:5]))

    for pid, vids in best.items():
        if not vids:
            continue
        pending: list[str] = []                         # 锁外看着缺、还没定下来的; 半途出错就按它报 unverified
        try:
            have = store.existing_fingerprint_version_ids(client, pid)
            gap = sorted(set(vids) - have)
            out["checked"] += len(vids)
            if not gap:
                continue
            pending = gap
            # 锁外就能跳的先跳: 跳过只会少补, 不会把改稿故意撤掉的行补回去(要补的仍只在锁里定)
            replaced = _replaced_on_item(client, pid, vids, gap, have)
            _skip(pid, replaced, "同一个 item 的别的版本有(改稿没挂上 item)")
            gap = pending = [v for v in gap if v not in replaced]
            if not gap:
                continue
            if dry_run:
                # 和真跑同一个口径: 已经不是自己 item 定稿版本的那几版不算缺(只读)
                final = {str(r.get("version_id")) for r in store.legacy_version_rows_for(client, pid, gap)}
                _skip(pid, [v for v in gap if v not in final], "已经不是自己 item 的定稿版本(best 挪走了)")
                pending = []
                if gap := [v for v in gap if v in final]:
                    _missing(pid, gap)
                continue
            with _project_write_lock(client, pid, holder):
                # 锁里重读: 改稿也持这把锁, 等锁这会儿它可能已经落地。锁外的那一眼只决定要不要来拿锁
                now = store.fingerprinted_version_ids(client, pid, gap)
                gap = [v for v in gap if v not in now]
                replaced = _replaced_on_item(client, pid, vids, gap) if gap else set()
                _skip(pid, replaced, "同一个 item 的别的版本有(改稿没挂上 item)")
                gap = [v for v in gap if v not in replaced]
                pending = []
                if not gap:
                    continue
                _missing(pid, gap)
                res = backfill_fingerprints(client, pid, only_version_ids=set(gap))
                out["rebuilt"] += int(res.get("written") or 0)
                not_final = set(res.get("not_final") or ())
                _skip(pid, not_final, "已经不是自己 item 的定稿版本(best 挪走了)")
                if not_final:                           # 那几版不算缺(换下来的旧版本来就该没有行)
                    out["missing"] -= len(not_final)
                    out["samples"] = [x for x in out["samples"] if x["version_id"] not in not_final]
                have = store.fingerprinted_version_ids(client, pid, gap)
            left = [v for v in gap if v not in have and v not in not_final]
            if left:
                out["unrepaired"] += len(left)
                out["unrepaired_samples"].extend(
                    {"project_id": pid, "version_id": v} for v in left[:max(0, 5 - len(out["unrepaired_samples"]))])
                logger.warning("tv_sync: %d 个定稿版本补过之后还是没有指纹行 (project=%s): %s",
                               len(left), pid, ", ".join(left[:5]))
        except Exception as exc:                        # noqa: BLE001 — 对照已经写了; 明晚再补
            logger.exception("tv_sync: 补定稿版本的指纹失败 (project=%s)", pid)
            out["error"] = out["error"] or f"{type(exc).__name__}: {exc}"[:300]
            if pending:
                out["unverified"] += len(pending)
                out["unverified_samples"].extend(
                    {"project_id": pid, "version_id": v} for v in pending[:max(0, 5 - len(out["unverified_samples"]))])
                logger.warning("tv_sync: %d 个写作台定稿版本看着没有指纹行, 但这晚没核成 (project=%s): %s",
                               len(pending), pid, ", ".join(pending[:5]))
    return out


def _same_miss_score(stored, now_score: float | None) -> bool:
    """对照里存着的 score(REAL, 读回来带单精度的尾巴)和这晚算的是不是同一个数: 都没有算一样, 保留三位小数之后相等算一样。"""
    if stored is None or now_score is None:
        return stored is None and now_score is None
    try:
        return abs(float(stored) - round(float(now_score), 3)) < 5e-4
    except (TypeError, ValueError):
        return False


# ── 回流闸 v1(2026-11-12): tv-sync 每晚最后一步, 给每篇已发的帖记来源和「能不能拿来学」的结论 ─────────────────
# 判法、名字、哪个原因挡哪一路都在 postgate(纯函数); 这里只管把它要的东西凑齐、把结论写到对照的四列上(migrations/020)。
# 这一步是附加的, 四条纪律:
#   · 排在最后: 对照、补录、指纹这晚都已经写进库了才开始; 出什么错都不改 tv_sync 已经算好的结果(_tv_gate_step 整个兜住)。
#   · 020 没跑(读不到那四列)整步跳过; dry-run 不跑。那时读结论的各处拿到的是「没判过」, 行为和以前一样。
#   · 有上限: 每个 TV 项目最多 TV_GATE_BUDGET_S 秒。读答案的每一批、写的每一块之前看一眼: 读的时候就用完了这晚一行不写
#     (不拿半份答案去判), 写到一半用完了就停、剩下的明晚先判(没判过的排最前, 其余按上次判的时刻从旧到新); 量重合另有
#     TV_GATE_OVERLAP_BUDGET_S。看的是两次请求之间, 一次请求自己卡住由客户端的超时管。
#   · 只 UPDATE 回流闸那四列, 值一样的行一次写(store.tv_links_set_gate), 结论没变的只刷新 gate_at —— 每晚范围里的每一行
#     都刷新, TV 的灯按 max(gate_at) 看这一步还在不在跑。不 upsert, 不碰对照本身的列。
# 范围: 发布时间在近 TV_GATE_WINDOW_DAYS 天里的(含排期在后面的)、从没判过的、还在等的(上一晚是 hold / unsure, 或者是
# fail 而原因里还带着 unsure: 等发布时间、正文、特征题答案, 不管多老都重判 —— 教训卡不看 not_clean, 靠那个 unsure 在
# 答案到之前不借它, 答案到了得摘掉)、判过 withdrawn 而这晚又读到了的(回来了)、有定论而这晚没读到的(不管多老: 每晚的
# 同步读的是整个项目, 没读到的只有飞书里删了的, 得去问 v_notes_vanished —— 教训卡不看帖龄, 老帖删了也要记 withdrawn;
# 记过 withdrawn 的不再问)。--gate-all 是这个项目的全部对照。
# 读不到就不判、留着上一晚的: 笔记的状态列、efficacy_promise 的答案、投流事件三样任何一样读不到, 这个项目这晚整步报错、
# 一行不写(少了哪一样都会把一批帖判错档: 答案读不到会全进 unsure, 投流事件读不到会把 fail 放成 pass)。
# 飞书里删了的: 这晚没读到(016 之后 deskcore_tv_notes 不返回它们)而且缺席满 TV_VANISHED_GRACE 的记 withdrawn; 还在宽限
# 里的不判, 留着上一晚的结论(只刷新 gate_at) —— TV 一次同步写坏, 不能让一个项目一晚上全变成 withdrawn(decisions 第 1 条)。
# 查不了 v_notes_vanished 的那晚, 没读到的行一律不动。没读到、又不在视图里的(--since 窗口外的)也不动 —— 带 --since
# 手动跑的那次它们都在范围里(多问几批视图、「范围」和「没读到」的数大一些), 一行不写。
TV_GATE_WINDOW_DAYS = 60
TV_GATE_BUDGET_S = 120.0
TV_GATE_OVERLAP_BUDGET_S = 30.0
TV_GATE_ANSWER_BATCH = 500           # 功效题的答案一次问这么多篇(store.note_answers 里再按 100 个一批), 两次之间看一眼时间


def _gate_now() -> datetime:
    """回流闸这一晚的「现在」(测试换这个, 不碰真时钟)。"""
    return datetime.now(timezone.utc)


def _miss_score_now(n: tvlink.Note, index: tvlink.VersionIndex, snaps: list, snap_index,
                    older: _OlderVersions | None = None) -> float | None:
    """一篇对不上的帖和写作台的稿子最像到什么程度 —— 和 tv_sync 当晚记进对不上那一行的 score 同一个口径(那里的
    miss_score): 存过档的版本按 match_note 看时间窗里的(对照用的那一版对不上时再按 item 看存过的另一版, _match_with_older),
    只查过重的底稿按 match_snapshot 看发布之前的(另一版也当对手, 同 _OlderVersions.rivals), 取高的。没正文 / 太短没得比回 None。"""
    if not n.body:
        return None
    best = _match_with_older(n, index, older).score
    if snaps and n.publish_time is not None:
        s = tvlink.match_snapshot(n, snaps, snap_index, older.rivals(n) if older is not None else index).score
        if s is not None:
            best = s if best is None else max(best, s)
    return best


def _rescore_misses(client, rows: dict[str, dict], notes_by_id: dict, index: tvlink.VersionIndex, snaps: list,
                    snap_index, *, only: set | None = None, dry_run: bool = False,
                    older: _OlderVersions | None = None) -> dict:
    """给对不上的旧对照(ingested / unmatched, score 还是空的)补上分数(2026-11-12; tv_rescore_misses 用)。

    11-11 起 tv-sync 给当晚对不上的帖记 score; 可补录的对照是终态, 之后每晚跳过, 11-11 之前补录的三千多行一直是空的 ——
    看不出那篇帖是别处写的还是拿写作台的稿改的。这里按同一个口径(_miss_score_now)补: 只写 score 一列
    (store.tv_links_set_score 的过滤还钉着「对不上的两种、score 为空」), match_kind / version_id 一个不动。
    ``rows`` 是对照行(要 match_kind / score), 算出来的分数顺手记回 ``rows``。
    没读到的笔记、没正文的、太短没得比的不动(score 照旧是空)。``only`` 限定只看这些 note_id。"""
    todo = [notes_by_id[nid] for nid, r in sorted(rows.items())
            if r.get("match_kind") in postgate.MISS_KINDS and r.get("score") is None
            and nid in notes_by_id and (only is None or nid in only)]
    out = {"candidates": len(todo), "scored": 0, "written": 0, "error": None}
    scores: dict[str, float] = {}
    for n in todo:
        s = _miss_score_now(n, index, snaps, snap_index, older)
        if s is not None:
            scores[n.note_id] = round(float(s), 3)
    out["scored"] = len(scores)
    if scores and not dry_run:
        try:
            out["written"] = store.tv_links_set_score(client, scores)
        except Exception as exc:                        # noqa: BLE001 — 只是读数: 报出来, 再跑一次只补还空着的
            logger.exception("tv_rescore_misses: 给对不上的对照补分数失败")
            out["written"] = getattr(exc, "done", 0)
            out["error"] = f"{type(exc).__name__}: {exc}"[:200]
            return out
    for nid, s in scores.items():
        rows[nid]["score"] = s
    return out


def _gate_snapshots(groups: dict, indexed: set) -> list:
    """查重底稿里还没成为版本的那几篇(没被查重打回过的), 给回流闸量「发布前写作台里的文字」用。
    2026-11-26: 按 _snapshot_groups 的 ok —— 查重出错时记下的(gate_error)、写手手改版(writer_edit)没被判定打回的也算
    (写作台见过这段字); 有判定、全被打回的照旧不算。"""
    return [tvlink.Version(version_id=vid, project_id=g["project_id"], title=(g.get("title") or "").strip(),
                           body=tvlink.strip_hashtags(g.get("body") or ""),
                           created_at=tvlink._as_dt(g.get("first_checked_at")))
            for vid, g in groups.items() if g.get("ok") and vid not in indexed]


def _gate_overlap_stale(row: dict, note) -> bool:
    """这一行记着的重合是不是对着帖的旧文字量的: 对不上的行、记着重合和量的那一刻的文字指纹、这晚读到了这篇帖、
    帖的正文指纹和记着的不一样(codex review on aw#155)。只改了标题、标点、话题的不算(tvlink.body_unchanged); 没记指纹
    的(没有这回事之前量的)不算 —— 不知道是对着哪一份量的, 不凭空重量。"""
    if note is None or row.get("match_kind") not in postgate.MISS_KINDS:
        return False
    reasons = row.get("gate_reasons")
    fp_then = postgate.stored_overlap_fp(reasons)
    if fp_then is None or postgate.stored_overlap(reasons) is None:
        return False
    return not tvlink.body_unchanged(fp_then, tvlink.text_fp(note))


def _gate_origin_stale(row: dict) -> bool:
    """判过的这一行, 存着的来源和对照现在的样子对不上: 对照在上一次判之后挪过(改指重对 AU-F02b、W-34 重对), 挪的那晚回流闸
    这一步出错或到了上限, 没重判成。不另记标记 —— 对上了的(和分不出的)来源只看对照那几列(postgate.origin_of), 直接比;
    对不上的两种还要看重合, 只查存着的是不是对上了才会有的那三种。重判成了两边就一致, 不会每晚都进范围。
    12-08 生产库判过的 4,035 行里这样的 0 行(codex review on aw#197)。"""
    if row.get("gate") not in postgate.GATES:
        return False                                    # 没判过的本来就在范围里
    o = row.get("origin")
    if row.get("match_kind") in postgate.MISS_KINDS:
        return o not in (postgate.ORIGIN_ELSEWHERE, postgate.ORIGIN_UNCLEAR)
    return o != postgate.origin_of(row)


def _tv_gate(client, tv_project_id: str, rows: dict[str, dict], notes_by_id: dict, index: tvlink.VersionIndex,
             snaps: list, snap_index, *, gate_all: bool = False, now: datetime | None = None, stop=None,
             measure: bool = True, extra_scope: frozenset = frozenset()) -> dict:
    """判这个 TV 项目范围里的每一行对照, 写回流闸那四列(上面那段是纪律)。``rows`` = store.tv_links_gate 读回来的。
    回这一晚的计数(只有数): 范围、判了几行、改了几行、只刷新时间的几行、按来源 × 结论的分布。读不到要用的东西就抛,
    由 _tv_gate_step 兜住。``extra_scope``: 这晚一定要重判的 note_id(改指重对挪了的, AU-F02b), 发布早于 60 天也判;
    这晚没判成的, 之后每晚靠 _gate_origin_stale 接着进范围。"""
    now = now or _gate_now()
    stop = stop or (lambda: False)
    out: dict = {"applied": True, "scope": 0, "judged": 0, "changed": 0, "touched": 0, "kept_in_grace": 0,
                 "unread": 0, "no_note": 0, "overlap_measured": 0, "overlap_left": 0, "counts": {},
                 "partial": False, "vanished_error": None, "error": None}
    flags = store.tv_note_gate_flags(client, tv_project_id)
    if flags is None:
        raise RuntimeError("读不到 truth_vault.notes 的发布时间 / tier / 数据质量标记")
    flag_of = {str(r["note_id"]): r for r in flags if r.get("note_id")}
    since = now - timedelta(days=TV_GATE_WINDOW_DAYS)
    scope: list[str] = []
    for nid, row in rows.items():
        f = flag_of.get(nid)
        if f is None:
            out["no_note"] += 1                         # TV 里没有这一篇了(整行删了): 没东西可判, 不动
            continue
        t = priors._ts(f.get("publish_time"))
        g = row.get("gate")
        if (gate_all or nid in extra_scope or g not in postgate.GATES or g in postgate.PENDING_GATES
                or (t is not None and t >= since)
                or postgate.REASON_UNSURE in postgate.reasons_of(row.get("gate_reasons"))
                or postgate.overlap_pending(row.get("gate_reasons"))
                or _gate_overlap_stale(row, notes_by_id.get(nid))
                or _gate_origin_stale(row)
                or (g == postgate.GATE_WITHDRAWN and nid in notes_by_id)
                or (g != postgate.GATE_WITHDRAWN and nid not in notes_by_id)):
            scope.append(nid)
    scope.sort(key=lambda nid: (rows[nid].get("gate_at") is not None, str(rows[nid].get("gate_at") or ""), nid))
    out["scope"] = len(scope)
    if not scope:
        return out

    # 飞书里删了的(这晚没读到的才查): 缺席满宽限的 → withdrawn; 还在宽限里的留着上一晚的
    unread = [nid for nid in scope if nid not in notes_by_id]
    long_gone: set[str] = set()
    in_grace: set[str] = set()
    if unread:
        try:
            long_gone = store.tv_long_vanished_note_ids(client, unread, min_gap=TV_VANISHED_GRACE)
            try:
                in_grace = store.tv_vanished_note_ids(client, unread) - long_gone
            except Exception as exc:                    # noqa: BLE001
                # 视图不在(新库 / TV 还没有 D-103): 没有「飞书里删了」这回事, 同 tv_long_vanished_note_ids 回空的那一支
                if not ("pgrst205" in str(exc).lower() and "v_notes_vanished" in str(exc)):
                    raise
        except Exception as exc:                        # noqa: BLE001 — 这晚没读到的行一律不动
            logger.exception("tv_sync: 回流闸查 v_notes_vanished 失败 (tv=%s) —— 这晚没读到的帖不判", tv_project_id)
            out["vanished_error"] = f"{type(exc).__name__}: {exc}"[:200]
            long_gone, in_grace = set(), set()

    def note_row(nid: str) -> dict:
        n = notes_by_id.get(nid)                        # 正文长短看 tv-sync 这晚从 raw_content 拆出来的那段(decisions 第 2 条)
        return dict(flag_of[nid], note_id=nid, body_chars=len(n.body) if n is not None else None)

    # 前两步就定了的(hold)用不着功效题的答案, 不为它们去读(全库一百七十来行 hold 每晚都在范围里)
    readable = [nid for nid in scope if nid in notes_by_id
                and postgate.classify(note_row(nid), now=now).gate != postgate.GATE_HOLD]
    efficacy: dict[str, str] = {}
    boosted: frozenset = frozenset()
    if readable:
        for i in range(0, len(readable), TV_GATE_ANSWER_BATCH):
            if stop():                                  # 读得慢(库在抖): 不拿半份答案去判, 这晚不写, 明晚再来
                raise TimeoutError(f"读 efficacy_promise 的答案时超过了这一步的时间上限({TV_GATE_BUDGET_S:.0f} 秒)")
            answers = store.note_answers(client, readable[i:i + TV_GATE_ANSWER_BATCH], [postgate.EFFICACY_QID])
            if answers is None:
                raise RuntimeError("读不到 efficacy_promise 的答案(truth_vault.note_feature_answers)")
            efficacy.update({nid: a[postgate.EFFICACY_QID] for nid, a in answers.items()
                             if a.get(postgate.EFFICACY_QID)})
        got = priors.paid_boosted(client)
        if got is None:
            # 缓存读挂之后 PAID_BOOST_RETRY_S 之内不再读 —— 那是给请求路径的退避。每晚的同步在一个新起的进程里几秒钟
            # 一个项目地跑, 手里没有旧的: 只靠缓存的话, 第一个项目碰上一次读挂, 后面每个项目的闸这一晚都不判。所以这里
            # 自己直接再读一次, 还读不到才算读不到。
            ids = store.tv_paid_boost_note_ids(client)
            got = frozenset(ids) if ids is not None else None
        if got is None:
            raise RuntimeError("读不到投流事件(truth_vault.v_paid_boost_events)")
        boosted = got

    # 对不上的行: 和发布前写作台里的文字的重合。量过一次就记在 gate_reasons.overlap 里、之后沿用 —— 发布之前有什么
    # 不会再变, 而对照索引会变(稿子改了一版, 发布前的那版就不在索引里了; 底稿过了 45 天不再读), 每晚重量只会越量越低。
    overlap: dict[str, float] = {}
    overlap_fp: dict[str, str | None] = {}              # 量的那一刻帖的文字指纹(沿用的照旧带着)
    score_dead: set[str] = set()                        # 帖的正文改过: 对照上的 score 是旧文字的, 定来源不看它
    ov_left: set[str] = set()                           # 时间用完没量上的: 存的时候带记号, 明晚还在范围里
    ov_deadline = time.monotonic() + TV_GATE_OVERLAP_BUDGET_S
    for nid in scope:
        if rows[nid].get("match_kind") not in postgate.MISS_KINDS:
            continue
        n = notes_by_id.get(nid)
        kept = postgate.stored_overlap(rows[nid].get("gate_reasons"))
        stale = _gate_overlap_stale(rows[nid], n)
        if stale or postgate.score_stale(rows[nid].get("gate_reasons")):
            score_dead.add(nid)
        if kept is not None and not stale:
            overlap[nid] = kept
            overlap_fp[nid] = postgate.stored_overlap_fp(rows[nid].get("gate_reasons"))
            continue
        if n is None:
            continue
        if not measure or time.monotonic() > ov_deadline or stop():
            out["overlap_left"] += 1                    # 时间用完, 或者这晚底稿没读出来(measure=False): 欠着, 明晚量
            ov_left.add(nid)
            continue
        p = tvlink.prior_overlap(n, index, snaps, snap_index)
        if p is not None:
            overlap[nid] = round(p, 3)
            overlap_fp[nid] = tvlink.text_fp(n)
            out["overlap_measured"] += 1

    changed: dict[tuple, list[str]] = {}
    touch: list[str] = []
    counts: dict[str, dict[str, int]] = {}
    for nid in scope:
        row, n = rows[nid], notes_by_id.get(nid)
        if n is None and nid not in long_gone:
            if nid in in_grace and row.get("gate") in postgate.GATES:
                out["kept_in_grace"] += 1
                touch.append(nid)                       # 这晚看过它, 结论留着上一晚的
            else:
                out["unread"] += 1
            continue
        verdict = postgate.classify(note_row(nid), vanished=long_gone, boosted=boosted, efficacy=efficacy, now=now)
        ov = overlap.get(nid)
        # 重合还欠着没量的行来源先记 unclear: 手里只有对照上的 score 时不拿它单独定「别处写的」(这晚底稿没读出来的话,
        # score 也是拿缺了底稿的索引算的)
        origin = (postgate.ORIGIN_UNCLEAR if nid in ov_left
                  else postgate.origin_of(row, ov, ignore_score=nid in score_dead))
        reasons = postgate.pack_reasons(verdict, overlap=ov, overlap_pending=nid in ov_left,
                                        overlap_fp=overlap_fp.get(nid), score_stale=nid in score_dead)
        out["judged"] += 1
        counts.setdefault(origin, {}).setdefault(verdict.gate, 0)
        counts[origin][verdict.gate] += 1
        if (row.get("origin") == origin and row.get("gate") == verdict.gate
                and postgate._as_obj(row.get("gate_reasons")) == reasons):
            touch.append(nid)
        else:
            changed.setdefault((origin, verdict.gate, json.dumps(reasons, sort_keys=True, ensure_ascii=False)),
                               []).append(nid)
    out["counts"] = counts

    at = now.isoformat()
    writing = "changed"
    try:
        out["changed"] = store.tv_links_set_gate(
            client, [(o, g, json.loads(r), ids) for (o, g, r), ids in sorted(changed.items())], at=at, stop=stop)
        writing = "touched"
        out["touched"] = store.tv_links_touch_gate(client, touch, at=at, stop=stop)
    except Exception as exc:                            # noqa: BLE001 — 写了一半: 写进去的是对的, 没写的留着上一晚的
        logger.exception("tv_sync: 回流闸写结论失败 (tv=%s)", tv_project_id)
        # 分块写到一半: 照实报已经写进去的行数(同 _rescore_misses)。结论没写全的这晚不再去刷新没变的行的 gate_at ——
        # TV 的灯靠它看出这一晚没判全。
        out[writing] = getattr(exc, "done", 0)
        out["error"] = f"{type(exc).__name__}: {exc}"[:200]
    # 时间用完了、还有没写完的: 没写的留着上一晚的结论和 gate_at, 明晚排在最前
    out["partial"] = bool(stop()) and (out["changed"] < sum(len(ids) for ids in changed.values())
                                       or out["touched"] < len(touch))
    return out


def _tv_gate_step(client, tv_project_id: str, notes_by_id: dict, index: tvlink.VersionIndex, groups: dict, *,
                  dry_run: bool = False, gate_all: bool = False, now: datetime | None = None,
                  snapshots_ok: bool = True, extra_scope: frozenset = frozenset()) -> dict:
    """tv_sync 的最后一步: 判回流闸。**不抛** —— 出什么错都只记在回的那个 dict 里(``error``), tv_sync
    已经写进库的对照、补录和它要回的结果一样不动。dry-run 不跑; 020 没跑回 ``{"applied": False}``。
    ``groups`` 是这晚读到的查重底稿(_snapshot_groups 归好的), ``index`` 是这晚的对照索引 —— 都是 tv_sync 手里现成的。
    ``snapshots_ok=False``: 这晚查重底稿没读出来(``groups`` 是空的, 不是真没有)。结论照判, 重合这晚不量、记成欠着的
    (codex review on aw#155: 拿缺了底稿的索引量出来的 0 会被记下来一直沿用, 本该是「拿写作台的稿改的」的帖永远成了
    「别处写的」)。018 没跑(根本没有底稿这回事)不算没读出来, 照量。"""
    if dry_run:
        return {"applied": None, "skipped": "dry_run"}
    started = time.monotonic()

    def stop() -> bool:
        return time.monotonic() - started > TV_GATE_BUDGET_S

    try:
        rows = store.tv_links_gate(client, tv_project_id)
        if rows is None:
            return {"applied": False, "skipped": "020"}
        snaps = _gate_snapshots(groups, {v.version_id for v in index.versions})
        out = _tv_gate(client, tv_project_id, rows, notes_by_id, index, snaps, tvlink.VersionIndex(snaps),
                       gate_all=gate_all, now=now, stop=stop, measure=snapshots_ok, extra_scope=extra_scope)
    except Exception as exc:                            # noqa: BLE001 — 附加的一步, 绝不让 tv-sync 因它失败
        logger.exception("tv_sync: 回流闸这一步失败 (tv=%s) —— 对照照常写了, 各行留着上一晚的结论", tv_project_id)
        return {"applied": True, "error": f"{type(exc).__name__}: {exc}"[:200],
                "elapsed_s": round(time.monotonic() - started, 1)}
    out["elapsed_s"] = round(time.monotonic() - started, 1)
    return out


def tv_rescore_misses(client, tv_project_id: str, days: int | None = None, *, dry_run: bool = False) -> dict:
    """一次性把一个 TV 项目里对不上的旧对照(ingested / unmatched, score 为空)的分数补上(`tv-sync --rescore-misses`)。

    每晚的 tv-sync 【不】做这件事: 补录的、人定过的对照是钉住的, 每晚的同步一个字不碰它们(tests/test_tv_sync_drift.py 守着)。
    所以这是人手动跑的一次性命令, 不依赖 020。回流闸定来源不等它: 那里自己量「和发布前写作台里的文字的重合」
    (tvlink.prior_overlap), 记在 gate_reasons.overlap 里; 这里补的 score 是给人读的那个数(时间窗里的版本都算, 抄回来的也在内)。
    读的东西和 tv_sync 一样(对照表、各写作台项目对照用的版本和 item 存过的另一版、TV 的笔记、还没转正的查重底稿), 只写 score 一列。
    ``days``: 只补发布时间在近这么多天里的; 不给就是全部。``dry_run`` 只算不写。"""
    maps = [m for m in store.tv_project_map(client) if m["tv_project_id"] == tv_project_id]
    if not maps:
        raise ValueError(f"tv_project_map 里没有 {tv_project_id!r}")
    older_rows: list[dict] = []
    versions = [tvlink.Version.from_row(v) for m in maps
                for v in store.versions_for_linking(client, m["project_id"], older=older_rows)]
    index = tvlink.VersionIndex(versions)
    older = _OlderVersions.build(index, versions, [tvlink.Version.from_row(v) for v in older_rows])
    notes_by_id = {n.note_id: n for n in (tvlink.Note.from_row(r) for r in store.tv_notes(client, tv_project_id))}
    rows = store.tv_links(client, tv_project_id)
    try:
        snap_rows = store.pending_draft_snapshots(client, [m["project_id"] for m in maps],
                                                  since=store.iso_ago(SNAPSHOT_MAX_AGE_DAYS)) or []
    except Exception as exc:                            # noqa: BLE001
        # 底稿这次没读出来: 一行都不补(codex review on aw#155)。拿缺了底稿的索引算出来的分数写进去就改不回来了 ——
        # 这条命令只补还空着的行, 回流闸定来源又在 score 和发布前的重合里取小的。等读得出来再跑一次。
        # (018 没跑时 pending_draft_snapshots 回 None, 不走这里: 根本没有底稿这回事, 只和存过档的版本比。)
        logger.exception("tv_rescore_misses: 读查重底稿失败 (tv=%s), 这次不补分数", tv_project_id)
        return {"tv_project_id": tv_project_id, "links": len(rows), "notes": len(notes_by_id), "days": days,
                "dry_run": dry_run, "candidates": 0, "scored": 0, "written": 0,
                "error": f"读底稿: {type(exc).__name__}: {exc}"[:200]}
    snaps = _gate_snapshots(_snapshot_groups(snap_rows), {v.version_id for v in versions})
    only = None
    if days is not None:
        since = datetime.now(timezone.utc) - timedelta(days=max(int(days), 0))
        only = {nid for nid, n in notes_by_id.items() if n.publish_time is not None and n.publish_time >= since}
    out = _rescore_misses(client, rows, notes_by_id, index, snaps, tvlink.VersionIndex(snaps), only=only,
                          dry_run=dry_run, older=older)
    return {"tv_project_id": tv_project_id, "links": len(rows), "notes": len(notes_by_id), "days": days,
            "dry_run": dry_run, **out}


def tv_sync(client, tv_project_id: str, *, dry_run: bool = False,
            write_tv: bool = False, since: str | None = None,
            rematch: bool = False, gate_all: bool = False,
            recheck_repointed: str | None = None) -> dict:
    """把一个 TV 项目的笔记对到写作台的版本; 对不上的补录进指纹库。

    ── 为什么是它, 不是让运营抄 ID ──────────────────────────────────
    2026-09-17: TV 5966 条笔记里带写作台 lineage 的是 0 条, 原设计让运营把
    export_drafts 的六个 ID 列手抄进飞书, 三周零匹配。两边在同一个库里, 内容
    都是写作台产的, 按内容对就行 —— 运营只管写和发。

    ── 流程 ────────────────────────────────────────────────────────────
      1. tv_project_map 告诉我们这个 TV 项目对应哪些写作台项目(WTG 有 15 个
         方向)、其中哪一个是补录目标(ingest_target)。
      2. 拉 TV 的笔记(RPC 跨 schema) + 各写作台项目的定稿版本。
      3. tvlink.match_note 逐条判: body_exact / title_exact / fuzzy / ambiguous /
         unmatched。TV 自己已经带 source_autowriter_version_id 的直接记 tv_lineage。
         对不上 / 只是标题一样的, 再按 item 对一遍存过的另一版(_match_with_older, 2026-11-26), 认了的先让底稿看一遍。
      4. unmatched → ingest_published(剥掉话题标签, source="tv:<项目>", 不过闸,
         按全文幂等), 建成的 version_id 记回对照。对不上的(unmatched / ingested)那一行
         的 score 记这篇帖和写作台的稿子最像到什么程度(见下面 miss_score), 只是读数。
      5. 对照写进 tv_note_links(upsert, 按 note_id)。已经对上、TV 正文指纹没变的
         笔记跳过 —— 每天跑一次, 增量。指纹变了的(W-34, 10-27)核一下还是不是
         那一篇: 是就只记指纹、差异按现在的正文重算; 整篇换了就按内容重对, 挪之前
         先撤回 TV 里我们自己写的旧血缘(只在 --write-tv 下; 每晚每个 TV 项目最多
         TV_SYNC_RELINK_MAX 条, 超了一条不挪)。ingested 和人定过的不动。
      6. ``write_tv`` 才把对照写回 TV 的 source_autowriter_* 两列(只填 NULL 的
         行; 那是 TV 的列, 默认不碰)。**只回写真对上的**(body_exact / title_exact
         / fuzzy / tv_lineage); ``ingested`` 的不写 —— 那些版本是从这条笔记复制
         来的, 写回去因果倒置(见 _backfillable)。

      7. 最后一步(回流闸 v1, 2026-11-12): 给范围里的每篇已发的帖记来源和「能不能拿来学」的结论(_tv_gate_step,
         结果在返回值的 ``gate`` 里)。附加的一步: 前面几步都已经写进库了才开始, 出什么错都不改这里要回的结果;
         migrations/020 没跑就整步跳过。``gate_all``: 不看发布时间, 这个 TV 项目的对照全部重判一遍。

    ``dry_run``: 全部算、一行不写(对照不写、指纹不写、TV 不写), 报表照出。
    ``recheck_repointed``(AU-F02b, 2026-12): None 不做(一行 audit_log 都不读); "dry" 挑出改指之前配上的对照、按现在的
    正文重对、只报会挪哪几条; "apply" 真挪(见 _repoint_selection 上面那段)。结果在 ``drift`` 的 repoint_* 几个键里。
    """
    if recheck_repointed is not None and recheck_repointed not in TV_REPOINT_MODES:
        raise ValueError(f"recheck_repointed 只能是 None / {' / '.join(TV_REPOINT_MODES)}, 不是 {recheck_repointed!r}")
    maps = [m for m in store.tv_project_map(client) if m["tv_project_id"] == tv_project_id]
    if not maps:
        raise ValueError(f"tv_project_map 里没有 {tv_project_id!r} —— 先跑 "
                         "`python -m deskcore.cli tv-map add --tv-project … --project … "
                         "--ingest-target`")
    target = next((m for m in maps if m.get("ingest_target")), None)
    owners = {m["project_id"]: _tv_owner(client, m["project_id"]) for m in maps}

    older_rows: list[dict] = []          # item 存过的另一版(不是对照用的那一版): 对不上时的第二遍(_match_with_older)
    raw_versions = [(m["project_id"], store.versions_for_linking(client, m["project_id"], older=older_rows))
                    for m in maps]
    versions = [tvlink.Version.from_row(v) for _, rows in raw_versions for v in rows]
    index = tvlink.VersionIndex(versions)
    known = {v.version_id: v for v in versions}
    older = _OlderVersions.build(index, versions, [tvlink.Version.from_row(v) for v in older_rows])
    project_of = {m["project_id"]: m for m in maps}
    notes = [tvlink.Note.from_row(r) for r in store.tv_notes(client, tv_project_id, since=since)]
    existing = store.tv_links(client, tv_project_id)
    notes_by_id = {n.note_id: n for n in notes}
    fp_now = {n.note_id: tvlink.text_fp(n) for n in notes}
    # AU-F02b: 改指之前配上的对照(只在带了 recheck_repointed 时读 audit_log)。按内容的那几条连着的版本不在索引里也要取正文
    rp = _repoint_selection(client, existing, notes_by_id) if recheck_repointed else None
    rp_sel: frozenset = rp["selected"] if rp else frozenset()
    rp_by_synced: frozenset = rp["by_synced"] if rp else frozenset()
    rp_moves: set[str] = set()           # apply: 这晚排进 moved 的(补录的挪的时候不走底稿那一步, 见 _apply 的 hold_older)
    rp_decided: set[str] = set()         # apply: 重对过、定了不挪的(这晚照常补 lag; 没定下来的不补, 见 _tv_edit_diffs 的 hold_lag)
    linked_text = _linked_versions_outside_index(client, existing, notes, fp_now, known, rematch=rematch)
    # 改指重对要的旧版正文另取一份, 只给 _repoint_recheck 用: 混进 linked_text 的话, 后面平时那几步(F04「只有标题对上」那条路)
    # 会拿这份多出来的正文去判, dry 的晚上也挪了对照(codex review on aw#197)
    rp_text = (_linked_versions_outside_index(client, existing, [n for n in notes if n.note_id in rp_sel], fp_now, known,
                                              also=rp_sel) if rp_sel else {})
    ingested_text = _ingested_versions_to_check(client, existing, notes, fp_now)
    relink_max = _relink_max()

    now = store.iso_now()
    counts: dict[str, int] = {k: 0 for k in (
        "already_linked", "tv_lineage", "body_exact", "title_exact", "fuzzy", "edited",
        "ambiguous", "unmatched", "no_body")}
    links: list[dict] = []
    to_ingest: list[tvlink.Note] = []
    ambiguous_samples: list[dict] = []
    # W-34: 已对上的对照, TV 正文变了没有。这些数不进 counts(counts 加起来仍等于笔记数), 单独报。
    drift: dict = {"seeded": 0, "text_changed": 0, "kept_after_rematch": 0, "replaced": 0, "weak_title": 0, "relinked": 0,
                   "deferred": 0, "blocked": 0, "unverifiable": 0, "no_body_kept": 0, "tv_cleared": 0,
                   "clear_missed": 0, "fp_written": 0, "fp_held": 0, "over_cap": 0, "relink_max": relink_max,
                   "ingested_text_changed": 0, "ingested_seeded": 0,
                   "clear_error": None, "fp_error": None, "samples": []}
    if rp is not None:
        # 不带 recheck_repointed 的晚上没有这几个键(drift 和以前一模一样)
        drift.update(repoint_mode=recheck_repointed, repoint_selected=len(rp_sel), repoint_moved=0,
                     repoint_would_move=0, repoint_kept=0, repoint_read_error=rp["error"])
    fp_set: dict[str, str] = {}          # 对照不重写、只记指纹的
    text_changed: set[str] = set()       # 改过字、还是那一篇: 差异按现在的正文重算
    blocked: set[str] = set()            # 整篇换了、这晚没挪成: 差异隔离
    w34_note: dict[str, list[dict]] = {}  # 挪走的对照, 新对照的 candidates 前面记一句为什么挪
    moved: list[tuple] = []              # (笔记, 新判定, 旧对照, 旧版本是不是我们自己写回 TV 的)
    weak_ids: set[str] = set()           # 以前按标题连上、正文其实不像的(外部审计 11-02 F04), 这晚按内容重对
    weak_amb: dict[str, tvlink.Match] = {}  # 只因为标题一样才分不出的(F04 复审): 先进补录名单对底稿, 补录之前再分
    ingested_drift: dict[str, tuple] = {}  # 补录的帖正文改过了(F07): note_id → (笔记, 项目, 版本), 文字记进指纹库之后才记指纹
    ingested_seed: dict[str, str] = {}     # 017 之前补录的、正文和那一版一样: 只记指纹(F07)
    # 对不上的帖和写作台的稿子最像到什么程度(2026-11-11, 审计 F4): note_id → 这晚看过的最高包含度(存过档的版本、只查过重的
    # 底稿都算)。记进 unmatched / ingested 那一行的 score —— 以前这两种一律是 NULL, 看不出帖是在别处写的(接近 0)还是拿写作台
    # 的稿子改的。只是个读数: 不参与判定, 不改哪一条走补录。没正文 / 帖太短没得比的不在里面(score 照旧 NULL)。
    miss_score: dict[str, float] = {}
    older_linked: set[str] = set()       # 这晚连到 item 存过的另一版的帖(_match_with_older), 单独报 older_version
    older_wait: dict[str, tuple] = {}    # 第二遍对上另一版、先让底稿看一遍的: note_id → (判定, 前面那句), 见 _apply

    def _seen(n: tvlink.Note, m: tvlink.Match) -> None:
        if m.score is not None:
            miss_score[n.note_id] = max(miss_score.get(n.note_id, 0.0), float(m.score))

    def _link(n: tvlink.Note, kind: str, *, project_id=None, version_id=None,
              item_id=None, score=None, lag=None, candidates=None) -> dict:
        # tv_text_fp: 这一行是按现在的正文判的(W-34)。synced_to_tv_at 清空: 这一版还没写回过 TV(挪到新版本之后要再回填)。
        # 每行都带同样的键 —— PostgREST 批量写按键的并集、没带的补 NULL(假件 tests/fakes.py 同样如此)。
        if score is None and kind in ("unmatched", "ingested") and n.note_id in miss_score:
            score = round(miss_score[n.note_id], 3)
        return {"note_id": n.note_id, "tv_project_id": tv_project_id,
                "project_id": project_id, "version_id": version_id, "item_id": item_id,
                "match_kind": kind, "score": score, "lag_days": lag,
                "candidates": candidates or None, "updated_at": now,
                "tv_text_fp": fp_now[n.note_id], "synced_to_tv_at": None}

    def _decide(n: tvlink.Note, *, trust_tv: bool = True) -> tvlink.Match:
        """只判, 不写。tv_lineage / no_body 也包成 Match。``trust_tv=False``: TV 带的 lineage 是我们自己写回去的旧版,
        不当证据, 按内容对(否则 --rematch 和 W-34 的重对都会被它拽回旧版)。"""
        if trust_tv and n.tv_version_id:
            return tvlink.Match("tv_lineage")
        if not n.body:
            return tvlink.Match("no_body")
        return _match_with_older(n, index, older)

    def _apply(n: tvlink.Note, m: tvlink.Match, extra: list[dict] | None = None, *, hold_older: bool = True) -> None:
        """判定的副作用(计数、对照、补录名单)。``extra``: 挪走的对照前面记的那句(W-34)。``hold_older=False``: 第二遍对上
        另一版的也马上连(重对还对回原来那一版的, 对照本来就在那一版上)。"""
        extra = list(extra or [])
        if m.kind == "tv_lineage":
            # TV 自己带的 lineage。只在那个 version 真在我们库里时才写 version_id ——
            # tv_note_links.version_id 有外键, 一个陈旧/别处的 id 会让整个 upsert
            # 分块失败; 认不出的记在 candidates 里给人看, 不写外键列。
            counts["tv_lineage"] += 1
            tvid = str(n.tv_version_id)
            # TV 指的是 item 存过的另一版(2026-11-26): 这晚已经读到了它, 不用再去库里反查, lag 也算得出(差异按它排除抄回的那版)
            v = known.get(tvid) or older.known.get(tvid)
            hit = ((v.project_id, v.item_id) if v else _resolve_any_version(client, project_of, tvid))
            links.append(_link(n, "tv_lineage",
                               project_id=hit[0] if hit else None,
                               version_id=tvid if hit else None,
                               item_id=hit[1] if hit else None,
                               # 那一版在对照索引里就照样算 lag(codex review on aw#113): 不算的话是 None, _diffable
                               # 当成"不知道、放行", 发了之后才存进写作台的那版就混进改动差异。索引外的旧版
                               # (_resolve_any_version 反查到的)这里拿不到时间, 但差异本来也只对索引里的版本算。
                               lag=tvlink.lag_days(n, v) if v else None,
                               candidates=extra + ([] if hit else [{"tv_version_id": tvid,
                                                                    "note": "TV 带的 version_id 不在对照的写作台项目里"}])))
            return
        if m.kind == "no_body":
            # 没正文: 对不了, 也不能补 —— 空正文建出来的身份没有开头哈希和四字串,
            # 对查重是隐形的, 却会被报成"已补录"(codex #81 P2)。记下来给人看。
            counts["no_body"] += 1
            links.append(_link(n, "unmatched", candidates=extra + [{"note": "TV 里没有正文, 无法对照也无法补录"}]))
            return
        if tvlink.weak_title_only(m):
            # F04 复审: 只因为标题一样才分不出的, 先当 unmatched 走一遍查重底稿(W-38) —— 写手拿旧标题写了一篇新的、只查了重
            # 没存档时, 底稿才是它的来源; 底稿也没认领的, 补录之前再分: 等人看(ambiguous)还是照常补录(见 weak_amb 那一段)
            counts["unmatched"] += 1
            weak_amb[n.note_id] = m
            _seen(n, m)
            to_ingest.append(n)
            return
        if hold_older and m.version is not None and _older_matched(m.candidates):
            # 第二遍对上 item 存过的另一版(_match_with_older): 先当对不上进补录名单, 让查重底稿(W-38)看一遍 —— 帖要是正好是
            # 哪一轮只查过重的字, 按底稿转正(复审 11-26); 底稿认不出 / 不比这一版更像的, 补录之前再连到这一版上(older_wait 那一段)
            counts["unmatched"] += 1
            older_wait[n.note_id] = (m, extra)
            _seen(n, m)
            to_ingest.append(n)
            return
        counts[m.kind] += 1
        if m.version is not None:
            if _older_matched(m.candidates):
                older_linked.add(n.note_id)             # 连的是另一版(不另开 counts 的键: counts 加起来仍等于笔记数)
            links.append(_link(n, m.kind, project_id=m.version.project_id,
                               version_id=m.version.version_id, item_id=m.version.item_id,
                               score=m.score, lag=m.lag_days, candidates=extra + list(m.candidates or [])))
        elif m.kind == "ambiguous":
            links.append(_link(n, "ambiguous", score=m.score, candidates=extra + list(m.candidates or [])))
            if len(ambiguous_samples) < 10:
                ambiguous_samples.append({"note_id": n.note_id, "title": n.title[:40],
                                          "candidates": m.candidates[:3]})
        else:
            _seen(n, m)
            to_ingest.append(n)                         # 补录 / W-10 那里再带上 w34_note

    def _sample(n: tvlink.Note, prev: dict, m: tvlink.Match | None, why: str, *, move: bool = False) -> None:
        # 挪的(和超上限没挪的)一条不漏: 放行之前人要看全清单(review on aw#128); 其余只是提示, 最多 20 条
        if not move and len(drift["samples"]) >= 20:
            return
        old_v = (known.get(str(prev["version_id"])) or linked_text.get(str(prev["version_id"]))
                 or ingested_text.get(str(prev["version_id"])) or rp_text.get(str(prev["version_id"])))
        drift["samples"].append({
            "note_id": n.note_id, "old_kind": prev.get("match_kind"), "old_version": str(prev["version_id"]),
            "overlap": round(tvlink.overlap(n, old_v), 3) if old_v is not None else None,
            "new_kind": m.kind if m is not None else None,
            "new_version": str(m.version.version_id) if m is not None and m.version is not None else None,
            "why": why})

    def _ingested_text_check(n: tvlink.Note, prev: dict) -> None:
        """补录的帖, TV 正文后来改了没有(外部评审 11-04 F07)。身份那条线不动: 不重对、不回填血缘、对照和版本都不改 ——
        只是改过之后发出去的文字要进指纹库(W-40 原来不收 ingested: 以为版本就是这篇帖, 文字本来就在库里, 帖整篇换过之后
        就不是了)。指纹变了才看; 017 之前没记过指纹的, 拿那一版的正文比一次: 正文一样就只记指纹, 不一样算改过。"""
        nid, fp_n = n.note_id, fp_now[n.note_id]
        if not n.body or prev.get("tv_text_fp") == fp_n or not prev.get("project_id"):
            return
        vid = str(prev["version_id"])
        if prev.get("tv_text_fp") is None:
            v = ingested_text.get(vid)
            if v is None:
                drift["unverifiable"] += 1              # 取不到那一版: 不判、不记指纹, 明晚再核
                return
            if tvlink.body_unchanged(tvlink.text_fp(tvlink.Note(note_id=nid, title=v.title,
                                                                 body=tvlink.strip_hashtags(v.body),
                                                                 publish_time=None)), fp_n):
                drift["ingested_seeded"] += 1
                ingested_seed[nid] = fp_n
                return
        drift["ingested_text_changed"] += 1
        ingested_drift[nid] = (n, str(prev["project_id"]), vid)
        _sample(n, prev, None, "ingested_drift: 补录的帖正文改过了, 改后的文字记进指纹库; 对照、版本、血缘都不动")

    def _repoint_recheck(n: tvlink.Note, prev: dict) -> bool:
        """AU-F02b: 改指之前配上的这条对照, 按现在的正文重对一次(见 _repoint_selection 上面那段)。回 True = 排进了 moved
        (apply), 这条不再往下走; 回 False = 不挪(或 dry 只报), 照没有这个开关时那样往下走 —— 补录的照旧核 F07, 按内容的
        照旧核 W-34。按内容的同 --rematch: 还对回原来那版(或原来那版在分不出的候选里)就不挪; 原来那版不在对照索引里的,
        取不到正文、或正文还是那一篇(still_same)也不挪。"""
        old, kind = str(prev["version_id"]), prev.get("match_kind")
        if not n.body:
            drift["repoint_kept"] += 1
            return False
        if kind == "ingested":
            own = False
            m = _decide(n, trust_tv=False)
            go = m.kind in _CONTENT_KINDS and m.version is not None and str(m.version.version_id) != old
        else:
            own = str(n.tv_version_id or "") == old
            old_v = known.get(old) or linked_text.get(old) or rp_text.get(old)
            if old not in known and (old_v is None or tvlink.still_same(n, old_v)):
                drift["repoint_kept"] += 1
                if old_v is not None and recheck_repointed == "apply":
                    rp_decided.add(n.note_id)       # 还是那一篇: 定了; 旧版读不到的没定, 明晚再核
                return False
            m = _decide(n, trust_tv=not own)
            mv = (str(m.version.version_id) if m.version is not None else
                  str(n.tv_version_id) if m.kind == "tv_lineage" and n.tv_version_id else None)
            go = not (mv == old or (m.kind == "ambiguous" and old in {
                str(c.get("version_id")) for c in (m.candidates or []) if not c.get(tvlink.WEAK_TITLE_KEY)}))
        if not go:
            drift["repoint_kept"] += 1
            if recheck_repointed == "apply":
                rp_decided.add(n.note_id)
            return False
        if recheck_repointed == "dry":
            drift["repoint_would_move"] += 1
            _sample(n, prev, m, "AU-F02b 预演: 改指之后重对会挪到这里, 这晚没挪", move=True)
            return False
        w34_note[n.note_id] = [{"note": TV_REPOINT_NOTE.format(day=now[:10], kind=kind, v8=old[:8])}]
        rp_moves.add(n.note_id)
        moved.append((n, m, prev, own))
        return True

    for n in notes:
        prev = existing.get(n.note_id)
        if not (prev and prev.get("version_id")):
            _apply(n, _decide(n))
            continue
        if n.note_id in rp_sel and _repoint_recheck(n, prev):
            continue
        # ── 已经对上过的(W-34, 10-27) ──
        # ingested 的对照是终态, --rematch 也不重对(codex #83 P1): 它的版本就是从这条笔记复制出来的, 重对只能对上它
        # 自己 —— 记成 body_exact 之后 _backfillable 放行, --write-tv 就把本要排除的因果倒置 lineage 全写回 TV 了。
        # 人定过的(candidates 里有 D-xxx / 人工判定)同样不动。
        if _pinned(prev):
            counts["already_linked"] += 1
            if prev.get("match_kind") == "ingested":
                _ingested_text_check(n, prev)
            continue
        old = str(prev["version_id"])
        old_v = known.get(old) or linked_text.get(old)
        # 外部审计 11-02 F04(2026-11-02): 以前按标题连上(title_exact)、正文其实不像的(tvlink.title_without_body: 两边正文都够
        # 长、包含度不到 EDITED_FLOOR), 现在的 match_note 不会再这样连; 已经连上的, 字没变也不跳过, 按内容重对 —— 走 W-34
        # 整篇换了的那条路(每晚上限、先撤回 TV 里我们写的旧血缘、差异降回旧口径)。重对多半是 ambiguous(内容也对不上): 那时候
        # 原来那版只作为"只有标题一样"的候选列着(WEAK_TITLE_KEY), 不算还对回原来那版。生产库 11-02 是 2 条(SPX、TUGE)。
        # 只有标题的稿(HATHERINE)、正文太短的笔记不算: 正文没得比。那一版不在对照索引里(不是 best 了)就不核, 同 W-34。
        weak = (prev.get("match_kind") == "title_exact" and old_v is not None and bool(n.body)
                and tvlink.title_without_body(n, old_v))
        if not weak and not rematch and prev.get("tv_text_fp") == fp_now[n.note_id]:
            counts["already_linked"] += 1             # 上次核过, 字没变: 绝大多数对照每晚走这里
            continue
        if not n.body:
            # 飞书一时读空 / 正文被清了: 不能当成"整篇换了", 对照和指纹都不动, 有正文了再核(--rematch 也一样)。
            counts["already_linked"] += 1
            drift["no_body_kept"] += 1
            continue
        # tv_lineage 而 TV 还指着这一版: 那是 TV 自己说的来源(不是我们写回的), 正文整篇换了也不挪, 差异隔离、每晚报给人看;
        # TV 改了 lineage(清掉 / 指到别的版)之后才按 TV / 内容走 —— --rematch 也一样(review on aw#128)。
        tv_says_old = prev.get("match_kind") not in _CONTENT_KINDS and str(n.tv_version_id or "") == old
        st = ("weak_title" if weak else
              "same" if rematch and prev.get("tv_text_fp") == fp_now[n.note_id] else
              _tv_text_state(prev, n, fp_now[n.note_id], known, linked_text))
        if st == "unverifiable":
            counts["already_linked"] += 1
            drift["unverifiable"] += 1
            continue
        if st == "replaced":
            drift["replaced"] += 1
            if tv_says_old:
                counts["already_linked"] += 1             # 不记指纹: 每晚都报, 直到人处理
                blocked.add(n.note_id)
                drift["blocked"] += 1
                _sample(n, prev, None, "TV 带的 lineage, 正文整篇换了: 没挪, 差异已隔离, 要人看")
                continue
            ov = tvlink.overlap(n, old_v) if old_v is not None else None
            w34_note[n.note_id] = [{"note": f"W-34 {now[:10]}: TV 正文整篇换了(原来 {prev.get('match_kind')} "
                                            f"{old[:8]}, 重叠 {0 if ov is None else round(ov, 3)}), 按内容重对"}]
        elif st == "weak_title":
            # F04: 不是 TV 改了字, 是当初连错了。挪走的那条在候选前面记一句为什么(同 W-34 的那句, 不带决策号, 不会钉死对照)
            drift["weak_title"] += 1
            weak_ids.add(n.note_id)
            w34_note[n.note_id] = [{"note": f"F04 {now[:10]}: 原来只是标题一样(title_exact {old[:8]}, 正文重叠 "
                                            f"{round(tvlink.overlap(n, old_v), 3)}, 不到 {tvlink.EDITED_FLOOR}), 按内容重对"}]
        elif not rematch:
            # seed / edited: 还是那一篇。只记指纹; 差异按现在的正文重算 —— seed 也算: 017 之前改过字的, 旧差异是按改之前
            # 的正文算的, 这回不重算, 记了指纹就再也不会重算了(review on aw#128)。同一版, 不推 computed_at。
            counts["already_linked"] += 1
            fp_set[n.note_id] = fp_now[n.note_id]
            drift["seeded" if st == "seed" else "text_changed"] += 1
            text_changed.add(n.note_id)
            continue
        elif old not in known:
            # --rematch, 连着的那版已不是 item 的 best(不在对照索引里): 匹配器看不见它, 重对只会对到别处或对不上 ——
            # 按内容核得上就留着(以前 --rematch 靠 TV 的 lineage 留住它, review on aw#128); 取不到就不动; 核不上才往下重对。
            if old_v is None:
                counts["already_linked"] += 1
                drift["unverifiable"] += 1
                continue
            if st != "same" or tvlink.still_same(n, old_v):
                drift["kept_after_rematch"] += 1
                counts["already_linked"] += 1
                fp_set[n.note_id] = fp_now[n.note_id]
                text_changed.add(n.note_id)
                continue
        # 整篇换了, 或 --rematch。旧版本是我们自己写回 TV 的(TV 的 lineage 正是它)就不当证据, 按内容对 ——
        # 这也修了 --rematch 的回环: 以前 519 条写回过的对照一重对就走 tv_lineage 分支、对回同一版。
        own = prev.get("match_kind") in _CONTENT_KINDS and str(n.tv_version_id or "") == old
        m = _decide(n, trust_tv=not own)
        mv = (str(m.version.version_id) if m.version is not None else
              str(n.tv_version_id) if m.kind == "tv_lineage" and n.tv_version_id else None)
        # 分不出的候选里有原来那版也留着 —— 但它只是"标题一样、正文不像"(F04, WEAK_TITLE_KEY)的不算: 那正是要挪走的
        if mv == old or (m.kind == "ambiguous" and old in {str(c.get("version_id")) for c in (m.candidates or [])
                                                           if not c.get(tvlink.WEAK_TITLE_KEY)}):
            # 还对回原来那版(或原来那版在分不出的候选里): 对照留着。同一版照常写一遍(--rematch 的老行为), 带上指纹;
            # 分不出的不写 —— 不能因为重对一次就把已经对上的版本丢掉。
            drift["kept_after_rematch"] += 1
            w34_note.pop(n.note_id, None)
            if mv == old:
                _apply(n, m, hold_older=False)
                links[-1]["tv_text_fp"] = prev.get("tv_text_fp")     # 指纹等差异算好了再记(见下面 fp_set)
            else:
                counts["already_linked"] += 1
            fp_set[n.note_id] = fp_now[n.note_id]
            text_changed.add(n.note_id)
            continue
        moved.append((n, m, prev, own))

    # 挪对照(W-34)。先撤回 TV 里我们自己写的旧血缘, 撤成了才挪: 先挪的话, 挪成 unmatched 的那条明晚又被 TV 的旧
    # lineage(_decide 的 tv_lineage 分支)拽回旧版。撤回只在 --write-tv 下做(与回填同一个开关); 没开的这晚只报不挪。
    if moved:
        need = [(n, prev) for n, _m, prev, own in moved if own]
        cleared: set[str] = set()
        if len(moved) > relink_max:
            drift["over_cap"] = len(moved)
        elif need and write_tv and dry_run:
            cleared = {n.note_id for n, _ in need}      # dry-run: 报"会怎样"
        elif need and write_tv:
            try:
                # 先把这几条对照标成"没回填过"(review on aw#128): 撤回一提交, TV 就是 NULL 了; 之后挪对照那一步要是没落地
                # (写库失败 / 进程被杀 / RPC 提交了但客户端超时), 第二天正文又改回来的话, 指纹不变、对照不重写, TV 就一直空着。
                # 标过之后, 不管哪一步断, 回填都会把对照现在那一版补回去(只填 NULL, 安全)。
                # AU-F02b 只靠回填标记挑出来的(rp_by_synced)不先标: 那个标记就是明晚再挑它的依据, 撤回失败时一清就再也挑不出来,
                # 字又没变, 平时那条路也不重对(codex review on aw#197)。撤回提交了、挪没落地的, 明晚照样挑出来再挪, 撤回对不上
                # 我们写的那一对, 记 clear_missed 要人看 —— 不会悄悄把旧版回填回去。
                store.tv_links_mark_unsynced(client, [n.note_id for n, _ in need if n.note_id not in rp_by_synced])
                cleared = store.tv_clear_lineage(client, [
                    {"note_id": n.note_id, "version_id": prev["version_id"], "item_id": prev.get("item_id")}
                    for n, prev in need])
            except Exception as exc:                    # noqa: BLE001
                logger.exception("tv_sync: 撤回 TV 旧血缘失败 (tv=%s), 这晚一条都不挪", tv_project_id)
                drift["clear_error"] = f"{type(exc).__name__}: {exc}"[:200]
            drift["tv_cleared"] = len(cleared)
        for n, m, prev, own in moved:
            go = not drift["over_cap"] and (not own or n.note_id in cleared)
            if go:
                drift["relinked"] += 1
                rp_go = n.note_id in rp_moves
                if rp_go:
                    drift["repoint_moved"] += 1
                _sample(n, prev, m, ("AU-F02b: 改指之前配上的, 已按现在的正文重对" if rp_go else
                                     "只有标题一样、正文不像(F04), 已按内容重对" if n.note_id in weak_ids else
                                     "整篇换了, 已按内容重对" if not rematch else "--rematch 重对到别的判定"), move=True)
                # 补录的挪走时直接连上重对出的那一版(不进补录名单让底稿再看一遍 —— 那样可能记成 ambiguous / unmatched,
                # 改指重对对补录的只做「挪到一个写作台版本」这一件事)
                _apply(n, m, w34_note.get(n.note_id), hold_older=not (rp_go and prev.get("match_kind") == "ingested"))
                continue
            counts["already_linked"] += 1
            blocked.add(n.note_id)
            if n.note_id in rp_moves and prev.get("match_kind") == "ingested":
                # AU-F02b 排进来、这晚没挪成的补录对照(超了每晚上限): 照不开重对的晚上那样核 F07 —— 改过的字照样记进指纹库,
                # 不然 apply 一直开着、一直超上限时, 这几篇改过的字每晚都漏记
                _ingested_text_check(n, prev)
            if drift["over_cap"]:
                why = f"超过每晚上限 {relink_max}, 没挪"
            elif own and write_tv and not drift["clear_error"]:
                drift["clear_missed"] += 1
                why = "TV 里的血缘已经不是我们写的那一对, 没挪: 要人看"
            else:
                drift["deferred"] += 1
                why = ("撤回 TV 旧血缘失败, 没挪, 明晚再试" if drift["clear_error"] else
                       "没开 --write-tv, 撤回不了 TV 的旧血缘, 没挪")
            _sample(n, prev, m, why, move=True)

    # ── W-38: 对不上写作台版本的帖, 再拿查重时记下的底稿对一次(补录之前 —— 补录是终态, 补成副本就再也不重对) ──
    snap: dict = {"pending": 0, "matched_notes": 0, "promoted": 0, "minted": 0, "repaired": 0, "fingerprinted": 0,
                  "angles_consumed": 0, "ambiguous": 0, "already_fingerprinted": 0, "held": 0, "failed_notes": 0,
                  "waiting_post": 0, "superseded": 0, "undated": 0, "same_night": 0, "held_rival": 0,
                  "writer_edit": 0, "applied": True, "error": None, "samples": []}
    pids = [m["project_id"] for m in maps]
    snap_read_ok = True                                 # 回流闸量重合要用底稿: 这晚没读出来就不量(见 _tv_gate_step)
    try:
        snap_rows = store.pending_draft_snapshots(client, pids, since=store.iso_ago(SNAPSHOT_MAX_AGE_DAYS))
    except Exception as exc:                            # noqa: BLE001
        logger.exception("tv_sync: 读查重底稿失败 (tv=%s)", tv_project_id)
        snap["error"] = f"读底稿: {type(exc).__name__}: {exc}"[:300]
        snap_rows = []
        snap_read_ok = False
        if not store.snapshots_misconfigured(exc):
            # 一时的故障: 这晚一条都不补录(补录是终态, 本该对上底稿的帖补成副本就再也认不回来), 记 unmatched 明晚再对。
            # 库的配置问题(缺权限 / 缺列)不扣 —— 扣了会每晚都扣、补录一直停着; 照旧补录, 退出码 1 让人去修。
            for n in to_ingest:
                snap["held"] += 1
                links.append(_link(n, "unmatched", candidates=w34_note.get(n.note_id, []) + [
                    {"note": "W-38: 这晚读不出查重底稿, 没补录, 明晚再对"}]))
            to_ingest = []
    if snap_rows is None:
        snap["applied"] = False                         # 018 没跑: 没有底稿, 照旧补录
        snap_rows = []
    groups = _snapshot_groups(snap_rows)
    snap["pending"] = len(groups)
    # 前一晚建了版本、后几步断了的(同一个 id 已经在对照索引里): 补齐指纹 / 销牌 / 标记。dry-run 不补。
    # 第二晚这篇帖已经连在那一版上了(对照里有), 帖的文字从那里拿 —— 发出去的文字那一行指纹、底稿记的 note_id 都要补。
    # 对照算到这一晚的: 前一晚断在写对照之前的话, 这篇帖是今晚主索引才连上那一版的(在 links 里, 不在 existing 里, codex
    # on aw#132)。只被打回过的(版本建成之后同样文字又查了一次, 撞了它自己)只记成已转正, 不写指纹、不销牌。
    # 今晚 W-34 挪走的(进了补录名单)和整篇换了没挪成的(blocked)不算: 存着的对照还指着那一版, 可帖已经不是那一篇了
    gone = {n.note_id for n in to_ingest} | blocked
    linked_to: dict[str, list[str]] = {}
    for nid, l in {**existing, **{l["note_id"]: l for l in links}}.items():
        if l.get("version_id") and nid not in gone:
            linked_to.setdefault(str(l["version_id"]), []).append(nid)
    repair: dict[str, list[dict]] = {}
    for vid, g in groups.items():
        if vid in known:
            on = sorted(nid for nid in linked_to.get(vid, ()) if nid in notes_by_id)
            g["notes"] = [(notes_by_id[nid].title, notes_by_id[nid].body) for nid in on]
            g["note_id"] = on[0] if on else None
            g["mark_only"] = not g["ok"]
            # 这个 TV 项目里没有连着它的帖(帖在接同一个写作台项目的另一个 TV 项目里, 或者还没连上): 先补底稿那一行指纹、
            # 销牌, 不记转正 —— 记了就再也补不上帖的文字(codex on aw#132)。连着它的那个 TV 项目那一晚补齐、记转正。
            g["wait_for_post"] = g["ok"] and not on
            repair.setdefault(g["project_id"], []).append(g)
    if repair and not dry_run:
        for pid, gs in repair.items():
            try:
                rep = _promote_snapshot_groups(client, pid, gs, owner=owners[pid],
                                               holder=f"tv-sync-snapshot:{tv_project_id}:{uuid.uuid4().hex[:8]}")
            except Exception as exc:                    # noqa: BLE001
                logger.exception("tv_sync: 补齐转正一半的底稿失败 (project=%s)", pid)
                snap["error"] = snap["error"] or f"补齐: {type(exc).__name__}: {exc}"[:300]
                continue
            snap["repaired"] += sum(1 for g in gs if g["version_id"] in rep["items"] and not g["wait_for_post"])
            snap["waiting_post"] += sum(1 for g in gs if g["version_id"] in rep["items"] and g["wait_for_post"])
            snap["superseded"] += len(rep["superseded"])
            snap["fingerprinted"] += rep["fingerprinted"]
            snap["angles_consumed"] += rep["consumed"]
            snap["error"] = snap["error"] or rep["error"]
    live = [g for vid, g in groups.items() if vid not in known and g["ok"]]
    if to_ingest and live:
        def _sv(g: dict) -> tvlink.Version:
            return tvlink.Version(version_id=g["version_id"], project_id=g["project_id"], title=g["title"].strip(),
                                  body=tvlink.strip_hashtags(g["body"]), created_at=tvlink._as_dt(g["first_checked_at"]))
        # 只由 record_edit 记下的写手手改版(writer_edit_only)只兜底(复审 2026-11-26): 写手改完 AI 那一版、再 record_edit 的,
        # 发出去的帖和手改版最像(标题一样、查得最晚), 放在一起对就总是它赢 —— 那篇帖就从带 angle_key 的 AI 底稿那里被抢走:
        # 不销牌、不记臂、没有 AI → 发出去的改稿差异(TV 的未改动分母恰好丢掉改过的那几篇), AI 那份底稿一直挂着。所以先只拿
        # 别的底稿对(和 B 之前一模一样), 对不上(unmatched, 不是 ambiguous)的才拿写手手改版再对一次。
        svers = [_sv(g) for g in live if not g["writer_edit_only"]]
        wvers = [_sv(g) for g in live if g["writer_edit_only"]]
        sindex, windex = tvlink.VersionIndex(svers), tvlink.VersionIndex(wvers)
        by_vid = {g["version_id"]: g for g in live}

        def _older_item(n: tvlink.Note) -> str | None:
            w = older_wait.get(n.note_id)
            return str(w[0].version.item_id) if w and w[0].version.item_id else None

        def _snap_beats_older(n: tvlink.Note, ms: tvlink.Match) -> bool:
            """第二遍对上了另一版的帖(older_wait): 底稿认得出一份(对手里不算那个 item 自己的几版), 而且帖和那份底稿比和那一版
            更像 —— 帖在稿里多, 一样多看稿在帖里多(同 match_snapshot / tvlink._collapse 的挑法); 打平算那一版(存过档的先,
            同底稿存了档就让给存的那一版)。两轮之间 AI 改了一两句的, 帖是查过重的那一轮时归底稿(复审 11-26)。
            只由 record_edit 来的写手手改版(writer_edit_only)不参加: 它只兜底, 第二遍已经连上存过的 AI 那一版了就归那一版
            (帖就是写手的字, 放进来比它总赢, 帖就丢了 AI → 帖的改稿差异、同一篇成了两个 item; 和那一版还是 best 时一样,
            合并后复审 11-26)。"""
            if ms.version is None or by_vid.get(ms.version.version_id, {}).get("writer_edit_only"):
                return False
            ov = older_wait[n.note_id][0].version
            ng = tvlink.grams(n.body)

            def rank(ix, v) -> tuple:
                g = ix.grams_of(v)
                return ix.containment(ng, v), (len(g & ng) / len(g) if g else 0.0)
            return rank(sindex, ms.version) > rank(older.merged, ov)
        def _snap_match(n: tvlink.Note, main, **kw) -> tvlink.Match:
            m = tvlink.match_snapshot(n, svers, sindex, main, **kw)
            if m.kind != "unmatched" or not wvers:
                return m
            w = tvlink.match_snapshot(n, wvers, windex, main, **kw)
            # 两边都对不上: 回分数高的那个(miss_score 记的是离写作台见过的字最近有多近, 手改版也算)
            return w if w.kind != "unmatched" or (w.score or 0.0) > (m.score or 0.0) else m
        hits: dict[str, list[tuple]] = {}
        held: set[str] = set()                          # 帖还没有发布日期、这晚等着的底稿
        rest: list[tvlink.Note] = []
        for n in to_ingest:
            if n.publish_time is None:
                # 飞书里还没填发布日期就被 TV 读进来了(10-29 生产库近 14 天 413 篇里 17 篇): 底稿要按发布日期定先后, 这晚
                # 定不了 —— 按内容对得上底稿的先不补录(补录是终态, 日期填上以后就再也认不回), 记 unmatched 等日期; 对不上
                # 的照旧补录。等的上限同分不出的: 底稿过了 SNAPSHOT_MAX_AGE_DAYS 就不再参与(复审 on aw#132)
                dated = dataclasses.replace(n, publish_time=tvlink._as_dt(now))
                probe = _snap_match(dated, older.rivals(dated, item=_older_item(n)), max_lag=None)
                _seen(n, probe)
                # 第二遍对上了另一版的(older_wait): 底稿比那一版更像才等日期, 不然照样连那一版(同下面有日期的)
                if probe.kind != "unmatched" and (n.note_id not in older_wait or _snap_beats_older(n, probe)):
                    snap["undated"] += 1
                    held.update([probe.version.version_id] if probe.version is not None else
                                [str(c.get("version_id")) for c in probe.candidates or () if c.get("version_id") in by_vid])
                    links.append(_link(n, "unmatched", candidates=w34_note.get(n.note_id, []) + [
                        {"note": "W-38: 按内容对得上查重底稿, 帖还没有发布日期, 没补录, 填了日期再对"}]))
                else:
                    rest.append(n)
                continue
            # 存过档的版本当对手时 item 存过的另一版也算(2026-11-26), 帖发布之后才存的那几版不算(_OlderVersions.rivals)
            m = _snap_match(n, older.rivals(n, item=_older_item(n)))
            _seen(n, m)
            if n.note_id in older_wait and not _snap_beats_older(n, m):
                # 第二遍对上了另一版, 底稿认不出 / 分不出 / 不比那一版更像: 照样连那一版, 不等人看(见下面 older_wait)
                rest.append(n)
                continue
            if m.kind == "ambiguous":
                # 分不出是哪一份底稿(或和存过档的版本分不出): 不补录(补成副本就再也认不回), 记 ambiguous 每晚重判,
                # 同主索引的分不出一样等人看(tv-resolve); 底稿过了 SNAPSHOT_MAX_AGE_DAYS 就不再参与, 那时照常补录
                snap["ambiguous"] += 1
                counts["unmatched"] -= 1
                counts["ambiguous"] += 1
                links.append(_link(n, "ambiguous", score=m.score, candidates=w34_note.get(n.note_id, []) + [
                    {"note": "W-38: 和几份查重底稿(或存过档的版本)分不出是哪一篇, 没补录"}] + list(m.candidates or [])))
                if len(ambiguous_samples) < 10:
                    ambiguous_samples.append({"note_id": n.note_id, "title": n.title[:40], "candidates": m.candidates[:3]})
                continue
            if m.version is None:
                rest.append(n)                          # 对不上: 照旧补录(或 W-10 只记 unmatched)
                continue
            hits.setdefault(m.version.version_id, []).append((n, m))
        # 同一篇改写给另一个号发的(开头 / 标题都换了, 包含度不到底稿那一档的线): 明晚主索引会把它连上今晚转正的那一版, 今晚
        # 补录成副本就再也连不上了。所以今晚就按主索引的规矩对一次 —— 对手里带上存过档的版本(只拿今晚这几版比, 会把主索引
        # 判成分不出的硬连上); 对上的跟着这一版一起转正(帖的文字一起记指纹); 分不出的不补录, 明晚主索引重判(codex / 复审
        # on aw#132)。转正只认上面按底稿对上的那几篇: 指纹库那一关把它们都拦下了的, 跟着来的也回去补录。
        # 这晚等发布日期的那几份底稿也一样对一次: 对上的(同一篇的改写版)也等着, 不补录 —— 不然它补成副本, 等原帖填了日期、
        # 底稿转正了也连不回来(复审 on aw#132)
        extra: set[str] = set()
        if (hits or held) and rest:
            tindex = tvlink.VersionIndex([sv for sv in svers + wvers if sv.version_id in hits or sv.version_id in held])
            full: tvlink.VersionIndex | None = None
            still: list[tvlink.Note] = []
            for n in rest:
                if n.note_id in older_wait:
                    still.append(n)                     # 已经对上了另一版(older_wait): 不再拿今晚转正的底稿重对
                    continue
                m = tvlink.match_note(n, tindex) if n.body else tvlink.Match("unmatched")
                if m.version is None and m.kind != "ambiguous":
                    still.append(n)
                    continue
                full = full or tvlink.VersionIndex.merged(index, tindex)
                m = tvlink.match_note(n, full)
                if m.version is not None and m.version.version_id in hits:
                    hits[m.version.version_id].append((n, m))
                    extra.add(n.note_id)
                elif m.version is not None and m.version.version_id in held:
                    snap["undated"] += 1
                    links.append(_link(n, "unmatched", candidates=w34_note.get(n.note_id, []) + [
                        {"note": "W-38: 和一篇还没填发布日期、对得上查重底稿的帖是同一篇, 没补录, 那篇填了日期再对"}]))
                elif m.version is None and m.kind != "ambiguous":
                    still.append(n)
                else:
                    snap["held_rival"] += 1
                    links.append(_link(n, "unmatched", candidates=w34_note.get(n.note_id, []) + [
                        {"note": "W-38: 和今晚转正的底稿、存过档的版本分不出, 没补录, 明晚再对"}] + list(m.candidates or [])))
            rest = still
        # 帖的文字已经在指纹库里了(多半是以前补录的副本, 补录每晚跳过它、记 unmatched): 不拿底稿把一篇早就公开的帖转成写作台
        # 的稿(W-38 复审) —— 照旧走补录那条路(它会跳过、记 unmatched)
        guard_error = None
        if hits:
            hit_notes = [n for pairs in hits.values() for n, _ in pairs]
            oh = [fp.opening_hash(n.body) for n in hit_notes]
            known_fp: dict[str, set] = {}
            try:
                for pid in pids:
                    for h, sks in store.existing_fingerprint_sketches(client, pid, [h for h in oh if h]).items():
                        known_fp.setdefault(h, set()).update(sks)
            except Exception as exc:                    # noqa: BLE001 — 核不了就这晚不转正、也不补录, 明晚再对
                logger.exception("tv_sync: 转正前查指纹库失败 (tv=%s)", tv_project_id)
                guard_error = f"{type(exc).__name__}: {exc}"[:200]
                snap["error"] = snap["error"] or f"转正前查指纹库: {guard_error}"
            for vid in (list(hits) if guard_error is None else ()):
                keep = []
                for n, m in hits[vid]:
                    h = fp.opening_hash(n.body)
                    if h and tuple(sorted(fp.ngram_hashes(n.body))) in known_fp.get(h, ()):
                        snap["already_fingerprinted"] += 1
                        rest.append(n)
                    else:
                        keep.append((n, m))
                if any(n.note_id not in extra for n, _ in keep):
                    hits[vid] = keep
                else:
                    rest.extend(n for n, _ in keep)
                    del hits[vid]
        by_project: dict[str, list[dict]] = {}
        for vid, pairs in hits.items():
            g = by_vid[vid]
            g["note_id"] = pairs[0][0].note_id
            g["notes"] = [(n.title, n.body) for n, _ in pairs]
            by_project.setdefault(g["project_id"], []).append(g)
        made: dict[str, str | None] = {}               # 建成的 version_id → item_id
        failed: dict[str, str] = {}                    # 没建成的 version_id → 原因
        for pid, gs in by_project.items():
            if guard_error is not None:
                failed.update({g["version_id"]: f"查指纹库失败: {guard_error}" for g in gs})
                continue
            if dry_run:
                made.update({g["version_id"]: None for g in gs})
                continue
            try:
                res = _promote_snapshot_groups(client, pid, gs, owner=owners[pid],
                                               holder=f"tv-sync-snapshot:{tv_project_id}:{uuid.uuid4().hex[:8]}")
            except Exception as exc:                    # noqa: BLE001 — IngestBusy / 库错: 这几篇明晚再来
                logger.exception("tv_sync: 底稿转正失败 (project=%s)", pid)
                why = f"{type(exc).__name__}: {exc}"[:200]
                snap["error"] = snap["error"] or f"转正: {why}"
                failed.update({g["version_id"]: why for g in gs})
                continue
            made.update(res["items"])
            snap["minted"] += res["minted"]
            snap["fingerprinted"] += res["fingerprinted"]
            snap["angles_consumed"] += res["consumed"]
            snap["error"] = snap["error"] or res["error"]
            snap["superseded"] += len(res["superseded"])
            failed.update({g["version_id"]: ("这份底稿刚存了档, 明晚按存的那一版对" if g["version_id"] in res["superseded"]
                                             else "帖的文字刚被补录进指纹库, 明晚再对"
                                             if g["version_id"] in res["fingerprinted_meanwhile"]
                                             else res["error"] or "没建成")
                           for g in gs if g["version_id"] not in res["items"]})
        for vid, pairs in hits.items():
            g = by_vid[vid]
            if vid in made:
                snap["promoted"] += 1
                # via 跟着转正的 batch 走(_snapshot_batch_via): 写手手改版转正的那一版, 这晚就不算改稿差异
                known[vid] = tvlink.Version(version_id=vid, project_id=g["project_id"], title=g["title"].strip(),
                                            body=g["body"].strip(), created_at=tvlink._as_dt(g["first_checked_at"]),
                                            item_id=made[vid], via=_snapshot_batch_via([g]))
            for n, m in pairs:
                if vid not in made:
                    # 没建成: 记 unmatched 不补录(补成副本就再也认不回这份底稿), 明晚再对
                    snap["failed_notes"] += 1
                    links.append(_link(n, "unmatched", candidates=w34_note.get(n.note_id, []) + [
                        {"note": f"W-38: 对上了查重底稿, 但这晚没转成版本({failed.get(vid, '')[:80]}), 没补录, 明晚再试"}]))
                    continue
                snap["matched_notes"] += 1
                snap["same_night"] += n.note_id in extra
                snap["writer_edit"] += bool(g["writer_edit_only"])
                counts["unmatched"] -= 1                # _apply 记过一次 unmatched; counts 加起来仍等于笔记数
                counts[m.kind] += 1
                links.append(_link(n, m.kind, project_id=g["project_id"], version_id=vid, item_id=made[vid],
                                   score=m.score, lag=m.lag_days,
                                   candidates=w34_note.get(n.note_id, [])
                                   + [{"note": SNAPSHOT_NOTE_WRITER_EDIT if g["writer_edit_only"] else SNAPSHOT_NOTE}]
                                   + list(m.candidates or [])))
                if len(snap["samples"]) < 10:
                    snap["samples"].append({"note_id": n.note_id, "kind": m.kind, "score": round(m.score or 0, 3),
                                            "lag_days": m.lag_days, "version_id": vid,
                                            "angle_key": bool(g.get("angle_key"))})
        to_ingest = rest

    # ── 第二遍对上 item 存过的另一版、底稿没认走的(2026-11-26, older_wait, 见 _apply): 连到那一版上, 不补录 ──
    # 底稿认走的已经按底稿连了; 等日期的、转正没成的、这晚读不出底稿的记了 unmatched, 明晚再对(那时再走一遍第二遍)
    if older_wait:
        waiting: list[tvlink.Note] = []
        for n in to_ingest:
            if n.note_id not in older_wait:
                waiting.append(n)
                continue
            m, extra = older_wait[n.note_id]
            counts["unmatched"] -= 1                    # _apply 按 unmatched 记的; counts 加起来仍等于笔记数
            counts[m.kind] += 1
            older_linked.add(n.note_id)
            links.append(_link(n, m.kind, project_id=m.version.project_id, version_id=m.version.version_id,
                               item_id=m.version.item_id, score=m.score, lag=m.lag_days,
                               candidates=extra + list(m.candidates or [])))
        to_ingest = waiting

    # ── 只因为标题一样才分不出、查重底稿也没认领的(外部审计 11-02 F04 复审, 2026-11-02) ──
    # 头一次这样判出来之后 TV_WEAK_TITLE_GRACE_DAYS 天内记 ambiguous 等人看(不补录: 补录是终态); 满了没人判就照常补录, 发出去的
    # 文字进指纹库 —— 以前这种帖按标题连在那一版上, W-40 把文字记在它名下; F04 之后它没有版本, 一直挂着的话查重永远看不见它。
    # 哪天头一次判出来记在对照的 candidates 里(WEAK_SINCE_KEY), 每晚带过去; 补录没建成(指纹库里已有同样的文字)记 unmatched
    # 的也带着, 不会每晚重新等一轮。
    weak_title: dict = {"held": 0, "released": 0}
    if weak_amb:
        today = now[:10]
        keep: list[tvlink.Note] = []
        for n in to_ingest:
            m = weak_amb.get(n.note_id)
            if m is None:
                keep.append(n)
                continue
            since = _weak_title_since(existing.get(n.note_id)) or today
            try:
                waited = (datetime.fromisoformat(today) - datetime.fromisoformat(since)).days
            except ValueError:
                since, waited = today, 0
            if waited < TV_WEAK_TITLE_GRACE_DAYS:
                weak_title["held"] += 1
                counts["unmatched"] -= 1                # _apply 按 unmatched 记的; counts 加起来仍等于笔记数
                counts["ambiguous"] += 1
                links.append(_link(n, "ambiguous", score=m.score, candidates=w34_note.get(n.note_id, []) + [
                    {"note": f"F04: 只有标题一样、正文不像(包含度不到 {tvlink.EDITED_FLOOR}), 查重底稿也没认领; "
                             f"{since} 起等人看, 满 {TV_WEAK_TITLE_GRACE_DAYS} 天没人判就按对不上补录",
                     WEAK_SINCE_KEY: since}] + list(m.candidates)))
                if len(ambiguous_samples) < 10:
                    ambiguous_samples.append({"note_id": n.note_id, "title": n.title[:40], "candidates": m.candidates[:3]})
                continue
            weak_title["released"] += 1
            w34_note[n.note_id] = w34_note.get(n.note_id, []) + [
                {"note": f"F04: 只有标题一样、正文不像, {since} 起等了 {waited} 天没人判, 按对不上补录", WEAK_SINCE_KEY: since}
            ] + list(m.candidates)
            keep.append(n)
        to_ingest = keep

    ingest: dict | None = None
    unmatched_kept = 0                   # 没有补录目标、上次就是同样的 unmatched, 这次没重写(W-10)
    dup_of: dict[int, int] = {}          # to_ingest 下标 → 正文相同的第一条的下标
    if to_ingest and target is not None:
        # 先在整批里按 ingest 同一把尺子(开头哈希 + 四字串 sketch)去重, 再分块:
        # 否则跨块的重复在 dry-run 里被数两次、真跑时第二份被判"已有指纹", 两边
        # 的 to_write 对不上(codex #82)。重复的那条最后链到第一条建成的版本。
        seen_key: dict[tuple, int] = {}
        uniq: list[int] = []
        for i, n in enumerate(to_ingest):
            key = (fp.opening_hash(n.body), tuple(sorted(fp.ngram_hashes(n.body))))
            first = seen_key.get(key) if key[0] else None
            if first is None:
                if key[0]:
                    seen_key[key] = i
                uniq.append(i)
            else:
                dup_of[i] = first
        # 几百条分几次调: 每次一把锁(TTL 内做得完)、请求体有上限、半途失败只影响
        # 一批。各批的计数合并成一份 ingest 报表, written 的下标换算回整体下标。
        ingest = {"received": len(to_ingest), "to_write": 0,
                  "skipped_already_fingerprinted": 0,
                  "skipped_duplicate_in_sheet": len(dup_of), "minted": 0, "fingerprinted": 0,
                  "batch_id": None, "batch_ids": [], "identity_error": None,
                  "fingerprint_error": None, "chunk_error": None, "embedded": False,
                  "dry_run": dry_run, "written": [], "skipped_after_failure": 0}
        for start in range(0, len(uniq), TV_SYNC_INGEST_CHUNK):
            idxs = uniq[start:start + TV_SYNC_INGEST_CHUNK]
            entries = [{"title": to_ingest[i].title, "body": to_ingest[i].body} for i in idxs]
            try:
                part = ingest_published(client, target["project_id"], entries,
                                        user_id=owners[target["project_id"]],
                                        source=f"tv:{tv_project_id}", dry_run=dry_run)
            except Exception as exc:                    # noqa: BLE001
                # IngestBusy(锁没等到) / 库错: 这一块一条都没处理, 后面的块也别碰 ——
                # 但**前面块的对照和这次真对上的笔记照样要写进 tv_note_links**, 否则一次
                # 锁冲突就让整个 TV 项目当晚一行对照都没有、明天从头再来(TV 审计 A-02)。
                # 没处理到的记成 unmatched + 原因, 明晚自然重来(unmatched 没 version_id,
                # 不算 already_linked)。
                logger.exception("tv_sync: 补录第 %d 块失败 (tv=%s), 后面的块不再补",
                                 start // TV_SYNC_INGEST_CHUNK + 1, tv_project_id)
                ingest["chunk_error"] = f"{type(exc).__name__}: {exc}"[:300]
                ingest["skipped_after_failure"] = len(uniq) - start
                break
            for k in ("to_write", "skipped_already_fingerprinted",
                      "skipped_duplicate_in_sheet", "minted", "fingerprinted"):
                ingest[k] += part.get(k, 0)
            ingest["embedded"] = ingest["embedded"] or bool(part.get("embedded"))
            if part.get("batch_id"):
                ingest["batch_ids"].append(part["batch_id"])
                ingest["batch_id"] = ingest["batch_id"] or part["batch_id"]
            for key in ("identity_error", "fingerprint_error"):
                if part.get(key) and not ingest[key]:
                    ingest[key] = part[key]
            ingest["written"].extend({"index": idxs[w["index"]], "version_id": w["version_id"]}
                                     for w in part.get("written", []))
            if part.get("fingerprint_error"):
                # 指纹写失败后别再往下补(先 backfill); 没处理到的要数出来并说清:
                # backfill 之后还得再跑一次 tv-sync 补它们(codex #82 P1)。
                ingest["skipped_after_failure"] = len(uniq) - (start + len(idxs))
                break
        by_index = {w["index"]: w["version_id"] for w in ingest.get("written", [])}
        for i, first in dup_of.items():
            if first in by_index:
                by_index[i] = by_index[first]
        item_of: dict[str, dict] = {}
        if by_index and not dry_run:
            try:
                item_of = store.items_for_versions(client, target["project_id"],
                                                   list(by_index.values()))
            except Exception:                        # noqa: BLE001
                logger.exception("tv_sync: 取补录稿子的 item_id 失败, 对照先不带 item_id")
        for i, n in enumerate(to_ingest):
            vid = by_index.get(i)
            why = None
            if not vid and ingest.get("fingerprint_error"):
                why = [{"note": "补录半途指纹写失败, 这条还没处理: 先 backfill, 再跑一次 tv-sync"}]
            elif not vid and ingest.get("chunk_error"):
                why = [{"note": "补录分块失败(" + ingest["chunk_error"][:80] + "), 这条还没处理: 下次 tv-sync 会再补"}]
            links.append(_link(n, "ingested" if vid else "unmatched",
                               project_id=target["project_id"], version_id=vid,
                               item_id=(item_of.get(vid) or {}).get("item_id") if vid else None,
                               candidates=w34_note.get(n.note_id, []) + (why or [])))
    else:
        # W-10 (D-119): 没有补录目标的 TV 项目(RIO ×5)只判不入库, 对不上的留 unmatched。上次就记成
        # 同样的 unmatched(没版本、没备注)的不再每晚重写一遍 —— RIO 782 行每晚只是刷一次 updated_at。
        # 照样重新对一次(写作台存了新版本还能对上); 上次带备注的(比如"没正文")照写, 把旧备注换掉。
        # W-34 挪过来的(上次是有版本的对照)不会走捷径: 它的旧对照有 version_id。
        # 2026-11-11: 分数也要一样才算「同样的」—— 以前记的 unmatched 没有分数, 头一晚各重写一次把分数补上, 之后照旧不写。
        for n in to_ingest:
            prev = existing.get(n.note_id)
            if (prev and prev.get("match_kind") == "unmatched" and not prev.get("version_id")
                    and not prev.get("candidates") and _same_miss_score(prev.get("score"), miss_score.get(n.note_id))):
                unmatched_kept += 1
                continue
            links.append(_link(n, "unmatched", candidates=w34_note.get(n.note_id)))

    written_links = 0
    backfilled = 0
    if not dry_run:
        written_links = store.tv_links_upsert(client, links)
        if write_tv:
            # ingested 不回写(TV 2026-09-18 核对时的条件): 那些版本是我们从这条
            # 笔记复制进写作台的, 写回去等于说"这条笔记来源于版本 X"而 X 来源于
            # 这条笔记 —— 因果倒置, TV 的模型对比视图会多出上千行没信息量的
            # deskcore。它们留在 tv_note_links 里就够了(查重靠的是指纹, 不靠 TV
            # 那两列)。
            fresh = {l["note_id"] for l in links}
            pending = [l for l in links if _backfillable(l)]
            # 整篇换了、这晚没挪成的(blocked)不回填: 那一版已知不是它的来源(review on aw#128)
            pending += [dict(r, note_id=nid) for nid, r in existing.items()
                        if _backfillable(r) and not r.get("synced_to_tv_at")
                        and nid not in fresh and nid not in blocked]
            backfilled = store.tv_backfill_lineage(client, pending)
            if pending:
                store.tv_mark_synced(client, [l["note_id"] for l in pending])

    # 连着 item 另一版的对照(第二遍对上的、TV 自己指着另一版的)也算差异(2026-11-26): 差异只认手里有那一版的文字的, 另一版这晚
    # 已经读到了。在底稿那一步之后合: 今晚转正的底稿(known[vid] = …)也要在里面
    known_all = {**older.known, **known}
    # 改指重对挑出来、这晚没定下来的(dry、超上限没挪成、没正文、旧版读不到): 不补 lag —— 补 lag 推 updated_at, 回填标记又是空的
    # 那几条明晚就挑不出来了(codex review on aw#197)。挪了的、定了不挪的照常补
    rp_moved = frozenset(nid for nid in rp_moves if nid not in blocked)
    edit_diffs = _tv_edit_diffs(client, tv_project_id, links, existing, notes_by_id, known_all, dry_run=dry_run,
                                text_changed=text_changed, blocked=blocked,
                                hold_lag=frozenset(rp_sel - rp_moved - rp_decided))
    fp_ok: set = set(fp_set) if dry_run else set()   # 正文指纹记上了的(W-40 只认这些改过字的)
    if fp_set and not dry_run:
        # 指纹最后记, 而且只给差异已经按现在的正文算好了的(review on aw#128): 指纹一记, 明晚就不再当"改过字"; 差异这晚没算成
        # (写库失败 / 读不出 / 被每晚上限挤掉)的先不记, 明晚再核、再算。前面回填抛错中断的, 一条都不记, 同理。
        hold = set(edit_diffs.get("text_left") or ())
        if edit_diffs.get("error"):
            hold |= text_changed
        todo = {nid: f for nid, f in fp_set.items() if nid not in hold}
        drift["fp_held"] = len(fp_set) - len(todo)
        try:
            drift["fp_written"] = store.tv_links_set_fp(client, todo)
            fp_ok = set(todo)
        except Exception as exc:                        # noqa: BLE001 — 明晚再核一遍, 结论一样(退出码 1 让人知道)
            logger.exception("tv_sync: 记 TV 正文指纹失败 (tv=%s)", tv_project_id)
            drift["fp_written"] = getattr(exc, "done", 0)
            drift["fp_error"] = f"{type(exc).__name__}: {exc}"[:200]
    # W-40: 对上了写作台版本的帖, 发出去的文字也记进指纹库。只认按现在的正文核过的对照: 今晚写的对照(带着现在的指纹)、
    # 今晚记上指纹的(改过字、还是那一篇)、之前核过且字没变的; 整篇换了没挪成的(blocked)、补录 / 底稿那条路的不在这里。
    final = {**existing, **{l["note_id"]: l for l in links}}
    pairs = []
    for nid, l in final.items():
        n = notes_by_id.get(nid)
        if (n is None or not n.body or nid in blocked or not l.get("version_id") or l.get("project_id") not in owners
                or l.get("match_kind") not in _PUBLISHED_FP_KINDS):
            continue
        if l.get("tv_text_fp") == fp_now[nid] or nid in fp_ok:
            pairs.append((n, str(l["project_id"]), str(l["version_id"])))
    # F07: 补录的帖正文改过了, 改后的文字记在补录的那一版下(按文字幂等, 只改了标点 / 话题的不多记)
    pairs += [t for nid, t in ingested_drift.items() if t[1] in owners]
    # 连着 item 另一版的(2026-11-26): 那一版的文字和时刻这晚已经读到了(known_all), 不用再去库里取
    published_fp = _fingerprint_published(client, pairs, known=known_all, owners=owners, dry_run=dry_run,
                                          holder=f"tv-sync-published:{tv_project_id}:{uuid.uuid4().hex[:8]}")
    if not dry_run and (ingested_seed or ingested_drift):
        # 改过的那几条, 文字记上了才记指纹(记了明晚就不再看); 这晚没记成的留着, 明晚按文字再补
        todo = dict(ingested_seed)
        if published_fp.get("error") is None:
            todo.update({nid: fp_now[nid] for nid, t in ingested_drift.items() if t[1] in owners})
        drift["fp_held"] += len(ingested_seed) + len(ingested_drift) - len(todo)
        try:
            drift["fp_written"] += store.tv_links_set_fp(client, todo)
        except Exception as exc:                        # noqa: BLE001 — 明晚再核一遍, 结论一样
            logger.exception("tv_sync: 记补录的帖的正文指纹失败 (tv=%s)", tv_project_id)
            drift["fp_written"] += getattr(exc, "done", 0)
            drift["fp_error"] = drift["fp_error"] or f"{type(exc).__name__}: {exc}"[:200]
    # F05: 写作台定稿版本一行指纹都没有的(改稿时进程被杀), 补回来(见 _heal_fingerprint_gaps)
    desk_best: dict[str, dict[str, str | None]] = {}
    for pid, rows in raw_versions:
        desk_best.setdefault(pid, {}).update(
            (str(r["version_id"]), str(r["item_id"]) if r.get("item_id") else None) for r in rows
            if r.get("ai_engine") == store.DESKCORE_AI_ENGINE and r.get("version_id"))
    fingerprint_gap = _heal_fingerprint_gaps(client, desk_best, dry_run=dry_run,
                                             holder=f"tv-sync-heal:{tv_project_id}:{uuid.uuid4().hex[:8]}")
    matched = counts["body_exact"] + counts["title_exact"] + counts["fuzzy"] + counts["edited"]
    # 回流闸 v1: 放在最后, 前面的对照 / 补录 / 指纹都已经落库。不抛(见 _tv_gate_step)
    # 量「发布前写作台里的文字」时 item 存过的另一版也算(2026-11-26): 发布前存过的就是发布前写作台里的文字
    # 改指重对挪了的(AU-F02b)来源变了: 发布早于 60 天的也重判(extra_scope)
    gate = _tv_gate_step(client, tv_project_id, notes_by_id, older.merged, groups, dry_run=dry_run, gate_all=gate_all,
                         snapshots_ok=snap_read_ok, extra_scope=rp_moved)
    return {
        "tv_project_id": tv_project_id,
        "desk_projects": [m["project_id"] for m in maps],
        "ingest_target": target["project_id"] if target else None,
        "versions": len(versions), "notes": len(notes),
        "counts": counts, "matched": matched,
        # 2026-11-26: 读到的 item 另一版几条; 这晚连到另一版的帖几篇(已经算在 counts 那四种和 matched 里, 不另开 counts 的键)
        "older_versions_indexed": len(older.ids), "older_version": len(older_linked),
        "ingest": ingest, "links_written": written_links, "unmatched_kept": unmatched_kept,
        "tv_backfilled": backfilled, "write_tv": write_tv, "dry_run": dry_run,
        "ambiguous_samples": ambiguous_samples,
        "edit_diffs": edit_diffs,
        "drift": drift,
        "snapshots": snap,
        "published_fp": published_fp,
        "fingerprint_gap": fingerprint_gap,
        "weak_title": weak_title,
        "gate": gate,
        "note": (f"{len(notes)} 条笔记: 已对上 {counts['already_linked']}, 本次对上 {matched}"
                 f"(开头 {counts['body_exact']} / 标题 {counts['title_exact']} / 模糊 "
                 f"{counts['fuzzy']} / 改过 {counts['edited']}"
                 + (f"; 其中对上查重底稿 {snap['matched_notes']}" if snap["matched_notes"] else "")
                 + (f"; 其中对上的是稿子存过的另一版 {len(older_linked)}" if older_linked else "")
                 + f"), 分不出 {counts['ambiguous']}"
                 + (f"(其中只有标题一样、等人看的 {weak_title['held']}, 满 {TV_WEAK_TITLE_GRACE_DAYS} 天没人判就补录)"
                    if weak_title["held"] else "")
                 + f", 对不上 {counts['unmatched']}"
                 + (f"(其中只有标题一样、等满 {TV_WEAK_TITLE_GRACE_DAYS} 天的 {weak_title['released']})"
                    if weak_title["released"] else "")
                 + (f", 没正文 {counts['no_body']}" if counts["no_body"] else "")
                 + (f"; 正文整篇换了 {drift['replaced']}(挪了 {drift['relinked']})" if drift["replaced"] else "")
                 + (f"; 只有标题一样、正文不像的旧对照 {drift['weak_title']}(F04, 按内容重对)" if drift["weak_title"] else "")
                 + (f" → 补录 {ingest['minted']}/{ingest['to_write']}"
                    if ingest and not dry_run else
                    f" → 会补录 {ingest['to_write']}" if ingest else
                    (" → 没有补录目标, 只记 unmatched"
                     + (f"(其中 {unmatched_kept} 条上次就是 unmatched, 没重写)" if unmatched_kept else ""))
                    if (to_ingest and target is None) else
                    " → 没有要补录的")),
    }
