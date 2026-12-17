"""
Configuration module for XHS Content Workstation.
Loads settings from environment variables, with fallback to st.secrets
when running on Streamlit Cloud.
"""

import math
import os


def _get_secret(key: str, default: str = "") -> str:
    """Read from env var first, then fall back to st.secrets if available."""
    val = os.environ.get(key, "")
    if not val:
        try:
            import streamlit as st
            val = str(st.secrets.get(key, ""))
        except Exception:
            pass
    return val or default


def _bounded_number(key: str, default: float, lo: float, hi: float) -> float:
    """读一个数值型 env, 写坏或越界时退回默认值 / 夹到界内。

    ⚠️ 不直接 ``float(...)``: config 是模块级求值, 一个手滑写成 ``8s`` 的值会让
    import 当场抛 ValueError —— deskcore / worker / Streamlit 三个进程一起起不来,
    而那只是一个增强项的超时。增强项的配置错了, 该退回默认值, 不该拖垮主服务。

    ⚠️ ``nan`` / ``inf`` 也算写坏(codex review P2 on #92)。``float("nan")`` 不抛, 而且
    **夹不住**: 跟 NaN 比大小一律是 False, ``max(nan, lo)`` 原样回 nan, ``min`` 同理 ——
    于是 ``JUDGE_MAX_WORKERS=NaN`` 走到下面的 ``int(nan)`` 在 import 时抛 ValueError(上面
    那条要防的正是这个), ``JUDGE_TIMEOUT_SEC=NaN`` 则一路变成 requests 的超时和线程池的
    截止。``inf`` 虽然会被夹到上限, 但没人会有意写 inf, 那是手滑, 同样退回默认值。
    """
    raw = _get_secret(key)
    try:
        val = float(raw) if raw else default
    except ValueError:
        return default
    if not math.isfinite(val):
        return default
    return min(max(val, lo), hi)


# ── Anthropic ──────────────────────────────────────────────────────────────
ANTHROPIC_API_KEY: str = _get_secret("ANTHROPIC_API_KEY")
# Optional: set to a proxy base URL (e.g. https://vip.aipro.love) to route
# Claude requests through a third-party API gateway. Leave empty to use the
# official Anthropic endpoint.
ANTHROPIC_BASE_URL: str = _get_secret("ANTHROPIC_BASE_URL")

# prompt cache 的存活时间(审计 SUP-001)。"5m" = 官方默认, "1h" = 延长版。
#
# 账怎么算(以 base input 价为 1×):
#   写入   5m = 1.25×   1h = 2×
#   命中   两者都是 0.1×
# 于是【一小时内跑 n 批】的总价:
#   现状(5m, 批间隔 >5min 每批必 miss)  = 1.25n     ← 比不开缓存还贵 25%
#   1h                                  = 2 + 0.1(n-1)
#   不开缓存                            = n
# n≥2 时 1h 就已经比现状便宜, n=10 时是 2.9 对 12.5。只有"一小时里孤零零
# 跑一批"这种情况 1h 更亏(2 对 1.25)——那种用法本来也没有缓存可言。
#
# 默认选 1h: 这个工作台的实际节奏是"坐下来连着排几批", 批与批之间常常超过
# 5 分钟但远小于 1 小时, 正好落在 5m 缓存最亏的区间里。
#
# ⚠️ 改之前先量基线: telemetry 里的 cache_create / (cache_create + cache_read)。
# 那个比值长期 > 0.5 说明每批都在重写缓存, 正是 1h 能救的形状。
# ⚠️ 中转站(ANTHROPIC_BASE_URL)若不认 ttl 字段, generator 会自动降级成 5m
# 并埋一行 anthropic_cache_ttl_rejected —— 不会让整批生成挂掉。
ANTHROPIC_CACHE_TTL: str = (_get_secret("ANTHROPIC_CACHE_TTL") or "1h").strip().lower()
if ANTHROPIC_CACHE_TTL not in ("5m", "1h"):
    ANTHROPIC_CACHE_TTL = "1h"

# Available Claude models: model_id -> display label
# 2026-10-09 换了中转站(New API 一类的网关), 模型名是 claude-sonnet-5-5 这种【不带日期】的
# 形态。只列 Claude 5 系当前 GA 的; 4.x 全部退到 MODEL_PRICING 的"历史"块(DB 里旧 batch 的
# 成本回算还要用)。Thinking 仍走 -thinking 后缀(网关约定, 非官方 API 参数) —— 新网关认不认
# 这个后缀还没实测: 不认的话选它整批生成会直接报 404, 不会静默, 那时把那一行删掉即可。
CLAUDE_MODELS: dict[str, str] = {
    # ── Haiku ─────────────────────────────────────────────
    "claude-haiku-5-5":                    "Haiku 5.5（最快/最省）",
    # ── Sonnet ────────────────────────────────────────────
    "claude-sonnet-5-5":                   "Sonnet 5.5（默认，性价比）",
    # ── Opus ──────────────────────────────────────────────
    "claude-opus-5-5":                     "Opus 5.5（最强）",
    "claude-opus-5-5-thinking":            "Opus 5.5 Thinking（深度推理）",
}

# Synchronous Messages output, independent of context window. The thinking
# alias routes to Opus. https://platform.claude.com/docs/en/about-claude/models/overview
CLAUDE_OUTPUT_LIMITS = {
    "claude-haiku-5-5": 128_000,
    "claude-sonnet-5-5": 128_000,
    "claude-opus-5-5": 128_000,
    "claude-opus-5-5-thinking": 128_000,
}


def get_max_output_tokens(model: str) -> int:
    """Only allow a small output budget for unverified relay aliases."""
    return CLAUDE_OUTPUT_LIMITS.get(model, 8192)


# Default model (can be overridden via env var)
# Sonnet 5.5: 写稿和 backend utility calls(memory merger / calibration / compliance)都用它 ——
# 官方价 $2/$10, 比 Sonnet 4.6($3/$15)便宜且更强; Opus 5.5 留给面板上手动选。
# ⚠️ 部署的 secrets 里若显式设了 CLAUDE_MODEL=claude-sonnet-4-6 之类旧名, 这个默认值不生效, 要改或删。
CLAUDE_MODEL: str = _get_secret("CLAUDE_MODEL") or "claude-sonnet-5-5"

# ── 备用中转站 (D-148, 可选) ─────────────────────────────────────────────────
# 主中转站(ANTHROPIC_BASE_URL)慢 / 挂 / 欠费时自动改打备用站, 不至于一直卡着。
# 和 truth-vault、Jev 同名同语义, 机制在 relay_failover.py, 运维说明见 README「备用中转站」。
# 两个都填了才算启用; 缺一个 = 没配, 行为和现在完全一样(同一个 client、同样的重试和超时)。
# 备用站必须认同样的模型名(CLAUDE_MODELS 里那些), 不改模型名。
# 地址和 key 都按 secret 管, 别写进代码或文档。validate_config() 不变: 主站 key 仍然必填。
ANTHROPIC_BASE_URL_BACKUP: str = _get_secret("ANTHROPIC_BASE_URL_BACKUP")
ANTHROPIC_API_KEY_BACKUP: str = _get_secret("ANTHROPIC_API_KEY_BACKUP")
# 手动开关: "backup" = 只走备用站; "primary" = 只走主站、不切换(= 没配备用站); 空 / "auto" = 自动。
RELAY_FORCE: str = _get_secret("RELAY_FORCE")
# 可调项(一般不用动, 留空 = 用默认): 主站单次限时秒数(本仓默认 60), 主站慢成功按失败计的阈值
# (本仓默认 30, 流式调用不按慢判, 0 = 关), 连续几次失败熔断(默认 2), 熔断多久(默认 1200 秒)。
RELAY_PRIMARY_TIMEOUT_S: str = _get_secret("RELAY_PRIMARY_TIMEOUT_S")
RELAY_SLOW_S: str = _get_secret("RELAY_SLOW_S")
RELAY_BREAKER_FAILS: str = _get_secret("RELAY_BREAKER_FAILS")
RELAY_BREAKER_COOLDOWN_S: str = _get_secret("RELAY_BREAKER_COOLDOWN_S")

# ── Google Gemini ──────────────────────────────────────────────────────────
GOOGLE_API_KEY: str = _get_secret("GOOGLE_API_KEY")
GOOGLE_BASE_URL: str = _get_secret("GOOGLE_BASE_URL")  # optional proxy, e.g. https://your-relay.com

# Available Gemini models: model_id -> display label
# 3.5 Flash launched GA at Google I/O 2026 (2026-05-19); 2.5 Flash remains
# the cheapest stable option.
GEMINI_MODELS: dict[str, str] = {
    "gemini-3.5-flash":       "Gemini 3.5 Flash（最新，GA）",
    "gemini-3.1-pro-preview": "Gemini 3.1 Pro Preview",
    "gemini-2.5-pro":         "Gemini 2.5 Pro（GA 稳定版）",
    "gemini-2.5-flash":       "Gemini 2.5 Flash（均衡，高吞吐）",
    "gemini-2.5-flash-lite":  "Gemini 2.5 Flash-Lite（最快最省）",
}

# Default model (can be overridden via env var)
GEMINI_MODEL: str = _get_secret("GEMINI_MODEL") or "gemini-2.5-pro"

# ── Supabase ───────────────────────────────────────────────────────────────
SUPABASE_URL: str = _get_secret("SUPABASE_URL")
SUPABASE_ANON_KEY: str = _get_secret("SUPABASE_ANON_KEY")
# R-018: service_role key, 绕 RLS。从环境/secrets 注入, 不要硬编码。Streamlit app 路径绝不使用。
# 写作台(deskcore)必需: 它用这把连库, 而且这把还兼两件事(ROC1.0 审查补记):
#   · 钥匙指纹 key_fp 的 HMAC 根(deskcore/identity.key_fingerprint: 先用它, 没有才用 DESKCORE_VIEW_SECRET);
#   · 查看链接签名钥匙的回退(deskcore/viewpage: 先用 DESKCORE_VIEW_SECRET, 没配才从它派生)。两处优先顺序相反,
#     别为了统一去调换 identity 那边: 那样线上所有 key_fp 当场全变。
# ⚠️ 轮换(泄露时在 Supabase Dashboard rotate)的后果, 事先要知道: 所有 key_fp 一起变, rule_edits.by_key
#    这类按指纹记的留痕前后对不上; 规定页能改规则的 v4 链接全部失效; 没配 DESKCORE_VIEW_SECRET 时,
#    稿子页和规定页发出去的所有链接也一起失效。建议另配 DESKCORE_VIEW_SECRET(可选), 让查看链接不跟着轮换。
#    详见 docs/deskcore-runbook.md 第 1 步的 env 表。
SUPABASE_SERVICE_ROLE_KEY: str = _get_secret("SUPABASE_SERVICE_ROLE_KEY")

# ── Feishu (Lark) Webhook ──────────────────────────────────────────────────
FEISHU_WEBHOOK_URL: str = _get_secret("FEISHU_WEBHOOK_URL")

# 写作台(deskcore): 写手新建了项目时提醒负责人去接判定服务(deskcore/ownernotice.py, 2026-11-16)。
# 填一个飞书群机器人的 webhook 地址; 不配就不发, 建项目的返回里会改成请写手转告负责人。
# 故意不复用上面那个: 那是稿件推送的群。机器人开了关键词校验的话, 关键词填「写作台」。
DESKCORE_OWNER_WEBHOOK_URL: str = _get_secret("DESKCORE_OWNER_WEBHOOK_URL")

# ── Flywheel librarian (TV pull 馆员, R-032) ─────────────────────────────────
# 写稿时向 TV 的 LLM 馆员服务借阅匹配的"真实爆款经验"注入 P2(见 docs/15 +
# librarian_client.py)。URL/KEY 由 TV 侧给(部署在 Railway)。
# 留空 = 不接飞轮:写稿照常, 只是少了"真实爆款参照"这一节(纯增强项, 非前置依赖)。
LIBRARIAN_URL: str = _get_secret("LIBRARIAN_URL")       # 例 https://truth-vault-production.up.railway.app
LIBRARIAN_API_KEY: str = _get_secret("LIBRARIAN_API_KEY")
# 默认 60 秒。这个数被猜错过两次, 下面是它的来历 (D-074):
#   8s  (原值)  —— 按"一次 HTTP 往返"估的。而馆员选卡【走 LLM】(TV 侧 librarian/core.py:
#                  claude-sonnet-4-6 读最多 50 张候选卡), 冷路径必超时。实测形态是
#                  TV 把卡选好写进缓存、写手在第 8 秒挂断, 一张没拿到 —— 每次都在白烧 token。
#   30s (第一次修) —— 仍不够。2026-09-21 实测: 一次 22s 成功, 另一次超时而 TV 侧缓存行
#                  在 30-50s 之间落地。
#   60s (现在)  —— 覆盖上面两个样本并留余量。
#
# ⚠️ 60 仍然是从【2 个样本】外推的, 不是实测分位数。TV 侧 v1.16 已经给馆员缓存行加了
#    select_ms(只在冷路径写), 攒够 ≥20 次之后按 p95 重定, 别再用这个外推值:
#      select percentile_cont(0.95) within group (order by select_ms)/1000.0
#      from truth_vault.flywheel_librarian_cache where select_ms is not null;
#
# ⚠️ 代价说清楚: 借阅在 build_writing_brief(= open_project, 【必经调用】)的同步路径上。
#    TV 挂住时每次 open_project 都要等 60s; 若 MCP 客户端自身超时低于 60s, 整份简报
#    (含 P0 硬约束)会一起丢 —— 那正好违反 core.py 里"借卡失败不能影响简报"那条不变量。
#    我们只测到过客户端容忍 ~22s, 60s 之上认不认【没有证据】。这是本决定最大的未知数。
#    出事时改 Railway 上这个 env 变量即时生效, 不用发版。
# 写坏(``60s``、``nan``、空串)退回 60, 夹在 1–300(ROC1.0 审查: 原来裸 ``float()``, 写坏 import 当场抛, 整个写作台起不来)。
LIBRARIAN_TIMEOUT_SEC: float = _bounded_number("LIBRARIAN_TIMEOUT_SEC", 60.0, 1.0, 300.0)


# google-genai 客户端(clients.get_genai_client)每次请求的超时, 单位秒(ROC1.0 审查)。锁定的 google-genai 0.8.0
# 不传 timeout 时 requests 一直等: embedding 端点(或 GOOGLE_BASE_URL 中转)挂住, open_project 的软规则相关性筛选、
# check_drafts / commit_drafts 的查重(commit 还在项目写锁里)、夜里 tv-sync 的补向量都会一起卡死、不报错。到点抛超时,
# dedup.embed_texts 原有的 except 接住、回 None, 查重走已有的 semantic_degraded 降级。连接、每次读各算一次, 不是总时长。
# 10 秒: 一次 embedding 正常一两秒; open_project 主线程上那次也得留在 MCP 客户端 ~22 秒容忍之内。可选, 不设用默认; 夹在 1–120。
# ⚠️ 同一个单例也给根目录 generator.py 的 GeminiEngine 用(Streamlit 那条生成链路, 生产没部署); 哪天恢复要把这个调大。
GOOGLE_HTTP_TIMEOUT_SEC: float = _bounded_number("GOOGLE_HTTP_TIMEOUT_SEC", 10.0, 1.0, 120.0)


# ── 入库判定 judge(JevforCoentent 仓的 /judge_draft, docs/00 #4)──────────────
# commit_drafts 入库之后, 把真的建成了 versions 行的稿子逐篇发给 judge, 答案由 judge
# 写进 TV 的账本 note_feature_answers(subject_type='aw_version')。和馆员一样是
# **增强项**: 留空 = 不接, commit_drafts 照常, 返回里 judge_status=not_configured。
# 见 judge_client.py 与 docs/deskcore.md §3.8。
JUDGE_URL: str = _get_secret("JUDGE_URL")          # 例 https://judge-production-601c.up.railway.app（不带 -601c 的是另一个服务）
JUDGE_API_KEY: str = _get_secret("JUDGE_API_KEY")  # 发在 X-Judge-Key 头里
# 8 秒是 docs/00 #4 定的「超时即跳过」。这里是【整批判定的共同截止】, 不是每篇各 8 秒 ——
# 多篇并行(JUDGE_MAX_WORKERS)、到点没回来的一律记 timeout, 所以 commit_drafts 因判定
# 多出来的时间有上界。上限夹在 15 秒: commit 本身 1~3 秒(以 elapsed_ms 实测为准)+ 判定,
# 要留在 MCP 客户端实测能容忍的 ~22 秒之内(见上面 LIBRARIAN_TIMEOUT_SEC 那段与 D-074)。
# ⚠️ 8 秒同样没有实测分位数撑着 —— 等 batch_metrics 里 deskcore_commit 的 phase_ms.judge
#    攒够样本再定(查法见 docs/deskcore.md §3.8)。
JUDGE_TIMEOUT_SEC: float = _bounded_number("JUDGE_TIMEOUT_SEC", 8.0, 1.0, 15.0)
# 整个 commit_drafts 的回包目标(J-08, 2026-10-16 用 batch_metrics 实测定)。判定实际拿到的截止是
# min(JUDGE_TIMEOUT_SEC, 本值 − 入库已用 − 跨项目检查的 1.5 秒), 不到 1 秒就一篇不发、整批记 timeout。
# 为什么要这一道: 上面「commit 本身 1~3 秒」的假设被实测推翻了 —— 10-12~10-15 有判定的 9 批,
# 判定段最长 4.3 秒(单篇最长 3.4 秒, 8 秒截止一次没碰到), 但**入库段** 10 篇一批从 4~9 秒涨到
# 11~12 秒(10-15 三批)。12.3 + 1.5 + 判定拿满 8 = 21.8 秒, 贴着 ~22 秒的客户端容忍; 超过的后果
# 不是"少判一篇", 而是调用方看到入库失败、回头重试撞上自己刚写的指纹。判定超时只是影子期少一条
# 账本记录(judge 那边可能照样判完), 两害取轻。20 = 22 留 2 秒余量; 不开 env, 要改先看实测。
COMMIT_RESPONSE_BUDGET_SEC: float = 20.0
# 用户写的正则(forbidden_regex)执行期的时限(codex review on aw#115, 见 validator.search_user_regex): 一条正则规则在一次检查里
# 共用这一份 —— score_drafts 存档时的代码查规则(deskcore/rulecheck.check, 一批几篇几个部位一起算)和 AW 生成链路的
# check_hard_rules(一篇的标题 + 正文)。到点这条就当这次没查, 不算命中。所以一次检查最多多花约 (正则规则条数) × 本值: 到点之后
# regex 隔一阵才看一次表, 实测最多再拖两成多; 这个进程第一次用到某条正则时的编译也从这一份里扣(打断不了, 换出来的写法有长度
# 上限 validator.MAX_TRANSLATED_CHARS、重复展开有上限 validator.MAX_REPEAT_UNROLL, 编一次 0.1 秒以内; 一个进程扫一次的码位表不扣)。0.1 秒 × 20 条 ≈ 2.5 秒, 在上面 20 秒的回包目标里占一成多(生产库现在
# 一条结构化正则都没有)。正常的规则一批 20 篇 × 1500 字实测几毫秒到十几毫秒, 0.1 秒够查完(codex review on aw#115 第五轮之前
# 字集是逐个码位列的, 一个 \b 词表一批就到点 —— 别再那么写); 往大调之前先算清楚上面那笔账。夹在 0.01~1 秒。
REGEX_SEARCH_TIMEOUT_SEC: float = _bounded_number("REGEX_SEARCH_TIMEOUT_SEC", 0.1, 0.01, 1.0)
# 写作台一次代码查规则(deskcore/rulecheck.check: score_drafts 的 rule_checks)里**所有**正则规则加起来的总上限(codex review on
# aw#115)。上面那份是每条各一份, 一条接一条跑: 慢正则一多就是 (条数) × 本值, 没有封顶 —— 本值调到 1 秒时 20 条就吃满 20 秒的
# 回包目标, 判定、跨项目检查都没时间了, 存档已经成功、客户端却超时, 重试撞上自己刚写的指纹。到了总上限, 还没查完的正则规则从
# 那一篇起报没查(rule_checks_unchecked), 不算命中。2.5 秒 = 默认 0.1 秒 × 20 条多一点, 正常的规则一批几毫秒到十几毫秒碰不到;
# 到点之后 regex 隔一阵才看一次表, 同上最多再拖两成多。一条规则查完所有稿子再轮下一条、硬约束在前, 每条正则拿到的是它自己那一份
# 和「剩下的 ÷ 还没轮到的正则条数」取小(独立复审 on aw#115 第八轮: 按篇轮的话几条慢的建议规则在第一篇就把总上限用光, 后面每篇
# 上一毫秒就查完的硬规则都报没查)。AW 生成链路的 check_hard_rules 一篇一查、不在回包路径上, 不受这条管。
# 夹在 0.1~5 秒。
REGEX_CHECK_TOTAL_SEC: float = _bounded_number("REGEX_CHECK_TOTAL_SEC", 2.5, 0.1, 5.0)
# 写手侧判稿工具(judge_draft / repair_plan_for / list_banks, 2026-10-09 从写手机器上的 judge.mcp_server 并进
# deskcore)一次请求的超时。单篇、同步、模型在等 —— 必须留在 MCP 客户端 ~22 秒容忍之内(上面那段);
# Jev 实测一篇 10~12 次调用 4.5 秒(JevforCoentent docs/31 §5.4), 18 秒够, 上限夹 20。
JUDGE_DRAFT_TOOL_TIMEOUT_SEC: float = _bounded_number("JUDGE_DRAFT_TOOL_TIMEOUT_SEC", 18.0, 1.0, 20.0)
# ── open_project 随简报借卡的预算(TV 2026-10-08 审计 A-04)──────────────────────
# 借阅在 open_project 的必经同步路径上, 原来直接等满 LIBRARIAN_TIMEOUT_SEC(60 秒); 而 MCP
# 客户端只容忍 ~22 秒 —— 超过就是**整份简报(含 P0 硬约束)一起丢**, 协议让模型停笔。
# TV 侧 flywheel_librarian_cache.select_ms 实测: 09-22 冷借 13 次里 12 次 >22 秒、6 次 >60 秒;
# 那之后写作台周产量 175 → 16 → 0。所以 open_project 里的借阅只等这么久: 到点就把简报先
# 交出去(lessons_status.status=timeout), 借阅线程继续跑完、TV 那边照样写缓存, 模型想要卡
# 时调 borrow_lessons 同参数命中缓存即回。borrow_lessons 工具自己的等待上限见下面 BORROW_LESSONS_WAIT_SEC
# (2026-11-11 之前它等满 LIBRARIAN_TIMEOUT_SEC)。上限 20: 必须留在 ~22 秒客户端容忍之内。
# 2026-12-15 D-232 发布收尾: 默认 15 → 1.5 秒。open_project 改成【权限闸一过 T=0 就在后台起选卡】、本地 4 路只读
# 查库并行, 不再让写手开场干等 15 秒; 选卡线程不取消, 热缓存当场带卡, 冷选卡先交简报/规则/背景卡, 动笔前
# borrow_lessons 0.6 秒无缝接棒(生产实测补借 4/4 成功、中位 0.62 秒)。这笔预算只等【从 open_project 起】的这
# 1.5 秒, 到点先交简报; 上限仍留 20 秒, 1–20 的环境变量热调能力照旧(下限随默认收到 0.5)。
# 账: open_project 目标 5 秒(下面 OPEN_PROJECT_RESPONSE_BUDGET_SEC) = 并行查库 ~1 秒 + 借卡 1.5 + 收尾预留 0.5
# (core.OPEN_PROJECT_TAIL_RESERVE_SEC), 远在客户端 ~22 秒容忍之内。BORROW_LESSONS_WAIT_SEC 仍 18 秒, 专门兜
# 18~21 秒的极端慢选卡。
OPEN_PROJECT_BORROW_SEC: float = _bounded_number("OPEN_PROJECT_BORROW_SEC", 1.5, 0.5, 20.0)
# open_project 整次的回包目标(D-232: 5 秒 = 并行查库 + 借卡 1.5 + 预留 0.5; 范围 [3, 20], 留住环境变量热调能力)。
# 借阅只拿它扣掉"借阅之前已用"和"借阅之后的预留"剩下的那段, 不够 0 就一秒都不等(借阅线程照样起, TV 那边照样写缓存)。
OPEN_PROJECT_RESPONSE_BUDGET_SEC: float = _bounded_number("OPEN_PROJECT_RESPONSE_BUDGET_SEC", 5.0, 3.0, 20.0)
# ── borrow_lessons 自己等多久(2026-11-11, 审计 A3; HANDOFF F-04 剩下的那一半)──────────────
# 它原来等满 LIBRARIAN_TIMEOUT_SEC(60 秒), 客户端约 22 秒就断: 冷选卡慢的那几场(11-05 起 5 次超过 22 秒, 最长 60 秒),
# 模型照简报里那句话来补借, 等到的是一次被掐断的调用, 不是「卡还没好」。现在最多等这么久, 到点回 status=timeout 和一句
# 「卡还在选, 这次照常写, 不用再调」(core.BORROW_STILL_SELECTING_NOTE); 选卡那一头不取消, 选完照样进 TV 的缓存。
# 18 = 22 留出进门的归属校验(1 次库往返)和回包; 同 JUDGE_DRAFT_TOOL_TIMEOUT_SEC 的取法, 上限夹 20。W-62 问一句接没接 TV
# 的那一读(10 分钟里头一次)算在这 18 秒里面, 从里面扣, 不另加(core._borrow_for_brief_bounded)。
# 馆员那次请求自己的超时还是 LIBRARIAN_TIMEOUT_SEC —— 后台那次选卡要跑得完, 那个数不能跟着改小。
BORROW_LESSONS_WAIT_SEC: float = _bounded_number("BORROW_LESSONS_WAIT_SEC", 18.0, 1.0, 20.0)
# 一次 commit 里最多同时发几篇。judge 那边 /judge_draft 一篇一请求、由 uvicorn 线程池并发;
# Jev 限流 1,200 次/分。一篇 2~4 次 Jev 调用, 8 路并发 ≈ 每秒十来次, 离限流很远。
JUDGE_MAX_WORKERS: int = int(_bounded_number("JUDGE_MAX_WORKERS", 8, 1, 16))
# ── 规则编译(Jev POST /compile_rules, 2026-10-20, D-121)──────────────────────────────
# 一次请求编 ≤ 60 条(Jev 的上限), 最坏耗时 = 2 次调用 × (重试 + 1) × 单次超时 + 退避, Jev 默认约 361 秒
# (JevforCoentent README「规则编译」), 所以读超时要 ≥ 400 秒; 夹在 60–900。端点没有整体截止时间, 调用方先断开
# 服务端也照样跑完、照样花钱 —— 宁可等久一点。⚠️ 这么长的等待只许出现在后台线程和 CLI 里, 写手的工具一律不调它
# (工具预算 20 秒, 见上面 JUDGE_DRAFT_TOOL_TIMEOUT_SEC)。
RULE_COMPILE_TIMEOUT_SEC: float = _bounded_number("RULE_COMPILE_TIMEOUT_SEC", 420.0, 60.0, 900.0)
# 一次请求最多几条: Jev 的 CompileRequest.rules 是 1–60 条, 超了整批 422。
RULE_COMPILE_BATCH: int = int(_bounded_number("RULE_COMPILE_BATCH", 60, 1, 60))
# open_project / record_rule / check_rules 发现有规则没编时, 后台起一个线程去编(写手的请求不等它)。0 = 关掉后台补编,
# 只剩 CLI 的 compile-rules(比如 Jev 那边编译出了问题、要先停掉花钱的时候)。
RULE_COMPILE_AUTO: bool = (_get_secret("RULE_COMPILE_AUTO") or "1").strip() not in ("0", "false", "False", "off")
# 存完档之后在后台给这个项目还没有规则题答案的旧稿补查(deskcore/core.py 的 _rule_sweep, 2026-11-11): 每次存档最多查 20 版,
# 只花 Jev 规则题的钱, 写手和模型都看不到。0 = 关掉(比如要先停掉这笔 Jev 开销的时候); 改稿的后台复查不受它管。
RULE_SWEEP_AUTO: bool = (_get_secret("RULE_SWEEP_AUTO") or "1").strip() not in ("0", "false", "False", "off")
# 存完档之后在后台把这一批存进去的每一版交给 Jev 判一次人感题(含暗题), 答案只落 TV 账本(run_tag=shadow-human),
# 写手和模型都看不到、不影响参考分和任何一句话(deskcore/core.py 的 _shadow_human, 2026-11-15, 十三项第 7 项)。
# 默认【开】, 不用配任何环境变量; DESKCORE_SHADOW_HUMAN=0 关掉(比如要先停掉这笔 Jev 开销的时候)。
# 花费: 人感题是按段判的, 一篇多发一次 /judge_draft, Jev 那边每段至少一次模型调用(正文每个非空行算一段)。
SHADOW_HUMAN: bool = (_get_secret("DESKCORE_SHADOW_HUMAN") or "1").strip() not in ("0", "false", "False", "off")
# 那一次请求的读超时。逐段判, 一篇十几到几十次 Jev 调用是串着跑的, 比写手侧的 18 秒长得多; 只在后台线程里等。
# 写作台这边等不到不代表 Jev 没判完、没写账本(同存档那次判定的 timeout)。
SHADOW_HUMAN_TIMEOUT_SEC: float = _bounded_number("DESKCORE_SHADOW_HUMAN_TIMEOUT_SEC", 180.0, 10.0, 600.0)
# ── 回流闸 v1(2026-11-12, docs/deskcore.md §3.30): 写作台「学」的那一路要不要按结论筛 ────────────────────
# tv-sync 每晚给每篇已发的帖记结论(tv_note_links.gate, migrations/020; 判法在 deskcore/postgate.py), 这个开关管的是
# 【读】的一方: 开了之后简报的 working 标题、发牌的起量帖参照不再用判过、没放行的帖, 同一个 TV 项目对着的几个写作台项目
# 也看得到彼此发出去的标题(A8)。默认【开】(2026-11-16, owner 看过三晚的结论分布之后定的: 11-13 / 11-14 / 11-15 三晚
# 没放行的都是 446 篇, 每晚只有「暂缓 → 放行」十几篇)。关着、或者 020 还没跑、或者那几列读不出来, 简报和发牌同没有闸时
# 一字不差。开关在代码里, 不用谁去改服务的环境变量; 环境变量只是应急的覆盖(要临时关: RETURN_GATE_ENFORCE=0)。
RETURN_GATE_ENFORCE_DEFAULT = "1"
RETURN_GATE_ENFORCE: bool = ((_get_secret("RETURN_GATE_ENFORCE") or RETURN_GATE_ENFORCE_DEFAULT).strip().lower()
                             in ("1", "true", "on"))

# ── Auth cookie (R-040) ─────────────────────────────────────────────────────
# refresh token 走 stx CookieManager(JS 写入, 无法 HttpOnly —— 架构限制)。
# 能做的加固: Secure 标志(仅 HTTPS 发送, 防中间人嗅探)。生产默认开;
# 本地 http 开发 cookie 带 Secure 会写不进浏览器, 用 AUTH_COOKIE_SECURE=0 关。
AUTH_COOKIE_SECURE: bool = (
    os.environ.get("AUTH_COOKIE_SECURE", "1") not in ("0", "false", "False")
)

# ── Memory system thresholds ───────────────────────────────────────────────
# 下面这几个数值项(以及 MAX_INJECTED_MEMORIES_PER_SCOPE / DEDUP_* / MAX_IMAGE_DIMENSION / SESSION_SEAL_THRESHOLD)
# 都走 _bounded_number(ROC1.0 审查): 写坏退回默认、越界夹到界内, 不再在 import 时抛 ValueError 拖垮 deskcore。
# 读法因此跟 _bounded_number 一样先 env 再 st.secrets(原来只读 env); 生产没有 secrets.toml, 实际一样。
MEMORY_AUTO_CONFIRM_THRESHOLD: int = int(_bounded_number("MEMORY_AUTO_CONFIRM_THRESHOLD", 3, 1, 50))

# When True, user-typed feedback / extra_instructions are routed
# through an AI classifier that decides per input whether it's a merge
# candidate for an existing rule, a brand-new rule, a taste observation
# (→ calibration notes), or a one-off session instruction (24h TTL).
# Turn off to fall back to the legacy "write-straight-to-session-memory"
# behavior introduced in 2.4.0.
# ⚠️ 只作用于已停服的 Streamlit/worker 路径(memory.ingest_*), 线上 deskcore 不读它。ROC1.0 起默认关:
# 开着每条反馈多一次 Claude 分类; 哪天重新拉起 Streamlit/worker 要先经 owner 批准(D-119)再显式设 1。
ENABLE_MEMORY_MERGE: bool = (
    os.environ.get("ENABLE_MEMORY_MERGE", "0") not in ("0", "false", "False")
)

# Maximum number of ``severity='soft'`` rule-memories injected per scope
# (global / project).  Hard rules (compliance / brand lines) are NOT
# subject to this cap — they always feed the P0 tier in full.
#
# Lowered from 40 → 12 in 2026-05: at 40 the system prompt routinely
# carried 80+ "必须执行" lines (40 global + 40 project + calibration +
# few-shots + session), which drowned model attention and caused the
# user-reported "hard requirements not being respected" — there were so
# many same-priority "rules" the model couldn't tell which ones were
# non-negotiable.
#
# 12 → 18 in 2026-08: 个人技艺库上线之后, 一个人的 global 池子从"偶尔记一条"
# 变成"几十条沉淀下来的写作技艺"(策略的 18 条旧规则 + 9 条 A 档技艺 = 27 条抢
# 12 个名额)。而 _rank_memories_for_injection 对 7 天内的新规则一律优先, 于是
# 灌一批新的就会把她自己设了几个月的旧规则**整批挤掉 7 天, 且无任何提示**。
#
# 18 是权衡后的数, 不是随手放宽: 上面那次事故的现场是 40+40=80 行同优先级
# 指令; 18+18=36 行仍在当时 24 行(12+12)与 80 行之间的低位。再往上调之前,
# 先确认 soft 规则的相关性过滤真的在起作用 —— 今天 110 条规则里只有 2 条有
# embedding, filter_soft_by_relevance 对无向量的一律放行, 所以这道闸目前几乎
# 是空的, cap 是唯一在限流的东西。
# 夹在 0–100; 0 照旧视同默认(deskcore core.soft_rule_cap 的 ``or 18``), 不是关掉。
MAX_INJECTED_MEMORIES_PER_SCOPE: int = int(_bounded_number("MAX_INJECTED_MEMORIES_PER_SCOPE", 18, 0, 100))

# ── 去重自动重生硬闸门（Stage B1+B2）─────────────────────────────────────
# 当文本或语义去重命中时，是否自动让单条文案重新生成？
#   ENABLE_DEDUP_REGEN=true  → 命中后调一次 1-item 生成调用避开；
#   失败次数超过 DEDUP_REGEN_MAX_RETRIES → 标记 item.status='needs_revision'
# 默认 OFF：自动重生会增加 token 成本和耗时；先用埋点观察基线，
# 再决定是否开启。
# ⚠️ 这一节三项只作用于已停服的 Streamlit/worker 路径(generation_service), 线上 deskcore 不读;
#    写作台查重的阈值在 deskcore/fingerprint.py(TITLE_SIM_HARD / TITLE_SIM_WARN)。
ENABLE_DEDUP_REGEN: bool = (
    os.environ.get("ENABLE_DEDUP_REGEN", "0") not in ("0", "false", "False")
)
DEDUP_REGEN_MAX_RETRIES: int = int(_bounded_number("DEDUP_REGEN_MAX_RETRIES", 2, 0, 10))
# 触发自动重生的语义相似度阈值（cos similarity）；与 dedup.HARD_DUPLICATE_THRESHOLD
# 同步默认 0.92，但允许通过环境变量收紧到 0.88 等更激进的值。
DEDUP_SEMANTIC_THRESHOLD: float = _bounded_number("DEDUP_SEMANTIC_THRESHOLD", 0.92, 0.5, 0.999)

# ── 失败位补量(undercount top-up, R-033)──────────────────────────────────
# 多样性硬约束明确允许模型"宁可少出一条也不要硬出重复项"(_make_user_prompt /
# _build_dedup_instruction), 所以"要 10 篇只回 8 篇"是 prompt 授权的正常行为;
# 个别槽位 JSON 损坏同理。开启时, 每次引擎调用结束后如有失败位, 把已产出标题
# 加入避重清单后**恰好按缺口数**再调一次(每次调用最多补 1 刀, 不递归)。
# 成本: 仅在出现缺口时多一次小调用; 仍补不满时保留原错误如实上报。
# 整调用级 API 失败不补(retry middleware 已重试过)。
# ⚠️ 只作用于已停服的 Streamlit/worker 路径(generator.py), 线上 deskcore 不读它。ROC1.0 起默认关:
# 开着有缺口时多一次 Claude 调用; 哪天重新拉起 Streamlit/worker 要先经 owner 批准(D-119)再显式设 1。
ENABLE_UNDERCOUNT_TOPUP: bool = (
    os.environ.get("ENABLE_UNDERCOUNT_TOPUP", "0") not in ("0", "false", "False")
)

# ── Compliance recheck ────────────────────────────────────────────────────
# When True, generate_batch runs a second Claude call after generation to
# verify each version respected the active project memories and session
# instructions. Violations are tagged in token_usage["compliance_violation"]
# for UI surfacing — versions are NOT automatically regenerated.
#
# 历史上这里还有一个 ``COMPLIANCE_AUTO_REGEN`` flag 暗示"打开后自动重生违规
# 版本"，但 ``_apply_compliance_recheck`` 内部从未实装重生逻辑，开关存在但
# 不生效。已删除以免运维误以为打开就能用——硬规则违规的重生路径走
# ``_run_semantic_dedup_pass`` 的 ``regen_ctx`` 管线（按相似度阈值触发）。
# ⚠️ 只作用于已停服的 Streamlit/worker 路径(generator.py), 线上 deskcore 不读它。ROC1.0 起默认关:
# 开着每批多一次 Claude 调用; 哪天重新拉起 Streamlit/worker 要先经 owner 批准(D-119)再显式设 1。
ENABLE_COMPLIANCE_CHECK: bool = (
    os.environ.get("ENABLE_COMPLIANCE_CHECK", "0") not in ("0", "false", "False")
)

# ── Image handling ─────────────────────────────────────────────────────────
MAX_IMAGE_DIMENSION: int = int(_bounded_number("MAX_IMAGE_DIMENSION", 1568, 256, 8192))
SUPPORTED_IMAGE_FORMATS: list[str] = ["jpg", "jpeg", "png", "webp"]

# ── Generation defaults ────────────────────────────────────────────────────
DEFAULT_GENERATION_COUNT: int = 10
MAX_GENERATION_COUNT: int = 50
MAX_ITERATION_ROUNDS: int = 3

# ── Model pricing (per 1M tokens, USD) ────────────────────────────────────
# Claude 部分用**中转站实际计费**（截至 2026-05）——不是 Anthropic 官方价。
# 不同 Opus 版本价差 3 倍（Opus 4.1 是 Opus 4.5+ 的 3 倍），所以必须按
# model id 精细分档，不能用"family 一锅"。
#
# **Pricing keys ≠ selectable models**：``CLAUDE_MODELS`` 是 UI 下拉里
# 可选的"当前还能用的 model"列表（只有 4 个）；本表是历史成本计算用，
# 包含**已下线但 DB 里仍有 batch 记录的 retired model 价档**——历史回看
# 面板算成本时需要按当时价精确路由，不然估算偏差很大（如 opus-4-1 实际
# $27 vs 4.5+ $9，3 倍价差，被错误 fallback 到 4.7 价档会让历史成本
# 低估 67%）。
#
# Anthropic 的 input/cache_read/cache_create 三个 token 计数**互斥**:
#   总输入 token = input_tokens + cache_creation_input_tokens + cache_read_input_tokens
# Gemini 的 cached_content_token_count 是 prompt_token_count 的**子集**:
#   非缓存输入 = prompt_token_count - cached_content_token_count
# `estimate_cost_usd` 按 engine 类型分别处理这两种语义。
#
# 价格匹配采用"最长 model-id 前缀"策略（``get_pricing``），所以 dated
# 全 id 与 alias 都能正确路由（``claude-sonnet-4-6`` 直接命中 Sonnet 4.6
# 那档）。
#
# Gemini 价格暂仍按 Google 官方公开价；中转站 Gemini 实际价待用户提供后再调。
# 中转站倍率: 旧站实测 1.8× 官方价(sonnet-4-6 官方 $3 → 实付 5.40, opus $5 → 9.00, haiku-4-5 $1 → 1.80,
# 下面 4.x 历史行就是那组实付价)。2026-10-09 换的新站倍率还没拿账单核过, 先沿用 1.8; 核过后只改这一个数,
# 5.x 的价档全由它算出来。4.x 历史行是旧站的实付价, 不随它变。
RELAY_PRICE_MULTIPLIER: float = 1.8


def _relay(input_usd: float, output_usd: float) -> dict[str, float]:
    """官方 $/M 价 → 中转站价档。cache_write = 1.25× input, cache_read = 0.1× input(官方比例, 1h 缓存写是 2×, 这里按 5m 档估)。"""
    m = RELAY_PRICE_MULTIPLIER
    return {"input": round(input_usd * m, 4), "output": round(output_usd * m, 4),
            "cache_write": round(input_usd * 1.25 * m, 4), "cache_read": round(input_usd * 0.1 * m, 4)}


MODEL_PRICING: dict[str, dict[str, float]] = {
    # ── Claude 当前可选（CLAUDE_MODELS 里有）: 官方 2026-10 价 × RELAY_PRICE_MULTIPLIER ─────
    "claude-haiku-5-5":   _relay(0.10, 0.50),
    "claude-sonnet-5-5":  _relay(2.00, 10.00),
    # ``claude-opus-5-5-thinking`` 经 get_pricing 最长前缀匹配命中本档, 无需单列。
    "claude-opus-5-5":    _relay(4.00, 20.00),
    # Fable 5.1 不在 CLAUDE_MODELS 里(新站有没有待确认), 列价档是给 get_pricing 的"未知 id 按最贵算"兜底用。
    "claude-fable-5-1":   _relay(10.00, 50.00),
    # ── Claude 4.x: 2026-10-09 换站后退出面板, DB 历史 batch 仍引用（仅用于成本回算, 旧站实付价）──
    "claude-haiku-4-5":   {"input": 1.80, "output": 9.00,   "cache_write": 2.25,   "cache_read": 0.18},
    "claude-sonnet-4-6":  {"input": 5.40, "output": 27.00,  "cache_write": 6.75,   "cache_read": 0.54},
    "claude-opus-4-6":    {"input": 9.00, "output": 45.00,  "cache_write": 11.25,  "cache_read": 0.90},
    "claude-opus-4-7":    {"input": 9.00, "output": 45.00,  "cache_write": 11.25,  "cache_read": 0.90},
    "claude-opus-4-8":    {"input": 9.00, "output": 45.00,  "cache_write": 11.25,  "cache_read": 0.90},
    # 2026-05 旧中转站分组下线; 用户的历史 batch 大量用这些 model id
    "claude-sonnet-4-5":  {"input": 5.40, "output": 27.00,  "cache_write": 6.75,   "cache_read": 0.54},
    "claude-opus-4-1":    {"input": 27.00, "output": 135.00, "cache_write": 33.75, "cache_read": 2.70},
    "claude-opus-4-5":    {"input": 9.00, "output": 45.00,  "cache_write": 11.25,  "cache_read": 0.90},
    # ── Gemini（官方价，待中转站价格更新）──────────────────────────────
    "gemini-pro":         {"input": 1.25, "output": 10.00,  "cache_write": 0.0,    "cache_read": 0.31},
    "gemini-flash":       {"input": 0.30, "output": 2.50,   "cache_write": 0.0,    "cache_read": 0.075},
    "gemini-flash-lite":  {"input": 0.10, "output": 0.40,   "cache_write": 0.0,    "cache_read": 0.025},
}


def get_pricing(model_id: str) -> dict[str, float]:
    """Resolve a model id to its pricing dict via **longest-prefix match**.

    ``claude-sonnet-4-6`` → ``claude-sonnet-4-6`` 那一档；
    ``claude-opus-4-7``   → ``claude-opus-4-7`` 那一档。
    遍历所有 key 按长度倒序，先匹到长 key 就返回——保留长度倒序逻辑是
    为了将来如果加回 family-level fallback（如 ``claude-opus``）也不会
    让前缀短的优先抢走精确的 model 价档。

    Gemini 走 substring 兜底（flash-lite / flash / pro 三档命名稳定）。
    完全未知 / 已下线的 model id fallback 到最贵的 claude-fable-5-1，
    宁可高估也不 silently miss（用户跑历史 batch 用了已 retire 的 model
    时也能给出合理数字而不是 KeyError）。
    """
    mid = (model_id or "").lower()
    # 1. Claude: 按完整 model-id 前缀最长匹配（移除 ``claude/`` 路由前缀如有）
    if mid.startswith("claude/"):
        mid_stripped = mid[len("claude/"):]
    else:
        mid_stripped = mid
    # 按 key 长度倒序（让 ``claude-opus-4-5`` 先于 ``claude-opus`` 匹中,如果哪天
    # 加回 family-level fallback 也不会被前缀短的优先抢走）
    claude_keys = [k for k in MODEL_PRICING if k.startswith("claude-")]
    for key in sorted(claude_keys, key=len, reverse=True):
        # R-042: 前缀匹配要求 key 后紧跟边界("-"或串尾) —— 否则将来出现
        # claude-opus-4-10 会 startswith 命中 "claude-opus-4-1"($27 最贵档),
        # 历史成本暴算 3 倍。dated 全 id(-20251001)与 -thinking 后缀都带
        # "-" 边界, 不受影响。
        if mid_stripped == key or mid_stripped.startswith(key + "-"):
            return MODEL_PRICING[key]
    # 2. Gemini: 命名稳定，子串匹配够用
    if "flash-lite" in mid:
        return MODEL_PRICING["gemini-flash-lite"]
    if "flash" in mid:
        return MODEL_PRICING["gemini-flash"]
    if "gemini" in mid:
        return MODEL_PRICING["gemini-pro"]
    # 3. 未知：回退到最贵的（高估好过 silently miss）。Fable 5.1 是当前最贵档
    #    （官方 $10/$50, Opus 5.5 的 2.5 倍）。
    return MODEL_PRICING["claude-fable-5-1"]


def estimate_cost_usd(model_id: str, usage: dict) -> float:
    """Compute the USD cost of a single LLM call from its ``token_usage`` dict.

    Engine identified by model id substring. The ``usage`` dict can contain
    any subset of these keys (missing = 0):
      - ``input``         (Anthropic: non-cached input; Gemini: full prompt incl. cached)
      - ``output``        output tokens
      - ``cache_read``    tokens served from cache
      - ``cache_create``  tokens written into cache (Anthropic only; Gemini implicit cache has no write fee)
      - ``thinking``      thinking tokens (Gemini 2.5+ / Claude thinking models — billed as output)
    """
    if not isinstance(usage, dict):
        return 0.0
    p = get_pricing(model_id)
    mid = (model_id or "").lower()
    is_gemini = "gemini" in mid

    if is_gemini:
        # Gemini: cached_content_token_count is a SUBSET of prompt_token_count.
        # Avoid double-counting by subtracting from input before applying base rate.
        cache_read = int(usage.get("cache_read") or 0)
        regular_input = max(0, int(usage.get("input") or 0) - cache_read)
        cost = (
            regular_input          * p["input"]
            + cache_read           * p["cache_read"]
            + int(usage.get("output") or 0)   * p["output"]
            + int(usage.get("thinking") or 0) * p["output"]
        )
    else:
        # Anthropic: input / cache_read / cache_create are mutually exclusive.
        cost = (
            int(usage.get("input") or 0)         * p["input"]
            + int(usage.get("cache_read") or 0)  * p["cache_read"]
            + int(usage.get("cache_create") or 0) * p["cache_write"]
            + int(usage.get("output") or 0)      * p["output"]
            + int(usage.get("thinking") or 0)    * p["output"]
        )
    return cost / 1_000_000.0


def estimate_cache_savings_usd(by_model: dict) -> float:
    """估算"如果不开 cache、按 input 全价计费"会比当前多花多少 USD。

    ``by_model`` 形如 ``{"claude/claude-opus-4-7": {"cache_read": N, ...}, ...}``，
    通常来自 ``BatchMetrics.meta["token_totals"]["by_model"]``。
    """
    if not isinstance(by_model, dict):
        return 0.0
    saved = 0.0
    for model_full, usage in by_model.items():
        if not isinstance(usage, dict):
            continue
        p = get_pricing(model_full)
        cache_read = int(usage.get("cache_read") or 0)
        # cache_read 命中部分本来要按 input rate 收，现在按 cache_read rate 收，
        # 差额就是省下来的钱。
        saved += cache_read * (p["input"] - p["cache_read"]) / 1_000_000.0
    return saved


# ── Model context windows (Phase 2: session window management) ────────────
# 每个 model 的 input + output 总 token 上限。session 累积 running_input_tokens
# 接近这个值时(默认 80%)前端面板给软警告;API 真返回 context_length_exceeded
# 才硬切到新 session(中转站给的实际余量经常比官方大,先看软警告再硬撞)。
#
# Claude Sonnet 4.6 官方支持 1M context beta header (anthropic-beta:
# context-1m-2025-08), 但默认走 200K 档。这里取 200K 保守值——开 1M
# 需要请求时带 beta header,目前 ClaudeEngine 没传,保持一致。
#
# Gemini 2.5 Pro 1M、Gemini Flash 1M; 中转站没显式说明窗口,按官方默认。
MODEL_CONTEXT_WINDOWS: dict[str, int] = {
    # 5.5 系按 200K 保守值: 新网关给的实际余量没实测过, 先看软警告再硬撞(上面那段的原则)。
    "claude-haiku-5-5":   200_000,
    "claude-sonnet-5-5":  200_000,
    "claude-opus-5-5":    200_000,
    "claude-fable-5-1":   200_000,
    "gemini-pro":         1_000_000,
    "gemini-flash":       1_000_000,
    "gemini-flash-lite":  1_000_000,
}

# 历史已下线 / 换站后退出面板的 model 的窗口(给老数据回算用, 跟 MODEL_PRICING 的
# 历史价档同步保留)
MODEL_CONTEXT_WINDOWS.update({
    "claude-haiku-4-5":   200_000,
    "claude-sonnet-4-6":  200_000,
    "claude-opus-4-6":    200_000,
    "claude-opus-4-7":    200_000,
    "claude-opus-4-8":    200_000,
    "claude-sonnet-4-5":  200_000,
    "claude-opus-4-1":    200_000,
    "claude-opus-4-5":    200_000,
})


def get_context_window(model_id: str) -> int:
    """Resolve model id to context window via longest-prefix match.

    跟 ``get_pricing`` 同套路: ``claude/`` 前缀剥离 + 最长 key 优先 +
    Gemini 子串兜底 + unknown fallback 200K(保守)。
    """
    mid = (model_id or "").lower()
    if mid.startswith("claude/"):
        mid = mid[len("claude/"):]
    claude_keys = [k for k in MODEL_CONTEXT_WINDOWS if k.startswith("claude-")]
    for key in sorted(claude_keys, key=len, reverse=True):
        # R-042: 同 get_pricing —— 要求 "-" 或串尾边界, 防 4-1 误配未来 4-10
        if mid == key or mid.startswith(key + "-"):
            return MODEL_CONTEXT_WINDOWS[key]
    if "flash-lite" in mid:
        return MODEL_CONTEXT_WINDOWS["gemini-flash-lite"]
    if "flash" in mid:
        return MODEL_CONTEXT_WINDOWS["gemini-flash"]
    if "gemini" in mid:
        return MODEL_CONTEXT_WINDOWS["gemini-pro"]
    return 200_000


# Phase 2.3：session 当前 prefix 占用达到 window_limit 的这个比例时自动封窗
# （seal → 下一批路由到新 session，新 session 懒同步最近 50 条 approved 历史，
# 避重自动接续 + dedup_block 照常注入，所以无需额外"摘要注入"）。
# 取 0.8 留 20% 余量给输出 / thinking / 每批浮动的 memories·dedup_block——
# 实际撞窗口的硬边界仍靠 API 返回 context_length_exceeded 兜底。
SESSION_SEAL_THRESHOLD: float = _bounded_number("SESSION_SEAL_THRESHOLD", 0.8, 0.1, 0.99)


def compute_base_prompt_hash(base_prompt: str) -> str:
    """sha256 hex digest of the normalized base_prompt — Phase 2 session
    routing 用的 hash 维度。

    只对 ``project.system_prompt`` (即"项目人格"那段最稳定的内容) 做 hash,
    不含 memories / calibration / examples——那些每批可能变,如果让它们
    参与 hash, session 几乎每批都得切, cache 复用就失效了。

    用户每批产生新记忆或调校笔记是常态; 那些变化在分层 system prompt
    里只让 P0/P1 层失效 cache, 不影响 session 路由身份。
    """
    import hashlib
    return hashlib.sha256((base_prompt or "").strip().encode("utf-8")).hexdigest()


# ── App ────────────────────────────────────────────────────────────────────
APP_TITLE: str = "小红书内容自动化工作台"
APP_VERSION: str = "2.17.0-phase2.3"


def validate_config() -> list[str]:
    """Return a list of missing required config keys."""
    missing = []
    if not ANTHROPIC_API_KEY:
        missing.append("ANTHROPIC_API_KEY")
    if not SUPABASE_URL:
        missing.append("SUPABASE_URL")
    if not SUPABASE_ANON_KEY:
        missing.append("SUPABASE_ANON_KEY")
    return missing
