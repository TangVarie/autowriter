"""deskcore/app.py — 写作台内核服务 (TV D-041 / R-034)。

三个入口, 同一套 tools:
  1. MCP over streamable HTTP   /mcp                ← WorkBuddy / Claude Code / CodeBuddy
  2. 纯 REST                     POST /tool/{name}   ← 兜底 + 自测 + 不支持 MCP 的平台
  3. CLI                        deskcore/cli.py      ← 本地 dry-run 与 selftest

鉴权与身份 (X-Deskcore-Key → user_id, 见 identity.py):
  key 支持两种传法, 优先级从高到低 ——
    a) header  X-Deskcore-Key: <key>
    b) header  Authorization: Bearer <key>
  原来还收 c) query ?key=<key>, 是怕 WorkBuddy 的 HTTP MCP 配不了自定义 header
  (官方只说了支持 HTTP MCP 和 OAuth, 没有权威文档)。2026-10-23 停收 (W-09):
  10-16 起两个部署的 /health 计数里 query 都是 0 (10-18 header 2,291; 10-20 部署
  到 10-23 header 2,904、bearer 0), 没有客户端在用, 而查询串会进访问日志和
  代理日志、事后删不掉。带 ?key= 而没有 header 的请求
  现在直接 401 并说明要改用 header, 计数仍记一次 query, 好看出还有没有人在试。
  钥匙对不上时的 401 自己说清为什么(2026-11-11, identity.key_shape): 只说对方发来的那一串长什么样(长度、
  最后 4 位、有没有空格 / 引号 / 省略号 / 多出来的 Bearer), 不碰服务端配的钥匙; /health 的 auth_rejections
  按固定的几个原因计数, 每拒一次一行 WARNING。REST 和 /mcp 是同一个中间件、同一份 JSON。见 docs/deskcore.md §3.23。

降级:
  读类工具出错 → 返回带 error 的可用结构 + 服务端 logger.exception 留痕。
  check_drafts 例外 → 出错抛 500。查重静默放行 = 重演 config.py 那个
  ENABLE_DEDUP_REGEN 默认关着的老问题。

部署 (Railway 上的独立 service):
  start:  uvicorn deskcore.app:app --host 0.0.0.0 --port $PORT
  env:    SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY   (service_role, 绕 RLS)
          GOOGLE_API_KEY          embedding; 不设则查重降级为纯确定性
          DESKCORE_KEYS 或 DESKCORE_API_KEY + DESKCORE_DEFAULT_USER_ID
          ⚠️ 【必填】。都不配时所有请求 401(ROB-003 起 fail-closed) —— 本服务
             持 service_role 绕 RLS, 匿名放行等于开放全部租户数据。本地开发
             要免 key 跑, 显式设 DESKCORE_ALLOW_ANONYMOUS=1。
          LIBRARIAN_URL / LIBRARIAN_API_KEY          借爆款经验卡; 不设则跳过
          DESKCORE_ALLOWED_HOSTS    可选, 逗号分隔; 设了才开 MCP 的 Host 校验
          DESKCORE_VIEW_PAGE / DESKCORE_VIEW_SECRET / DESKCORE_PUBLIC_URL   都可选, 管「排好版的页面」
             (GET /v/{令牌}, 见 viewpage.py): 都不配也能用 —— 签名的钥匙从 service_role 派生, 地址用
             Railway 给的公网域名; DESKCORE_VIEW_PAGE=0 整个关掉。
             DESKCORE_PLAIN_LAYOUT=0 不给没有交付模板的项目那句默认的排法(core.PLAIN_LAYOUT_NEXT_STEP, 默认给)。
          DESKCORE_OPS_TOKEN        可选, 随机 ≥ 32 个字符: 运营面板(监控服务)服务对服务打 /ops/… 那几个路由用的那一把
             (docs/deskcore.md §3.55、§3.65)。没设或太短 = 这几个路由 404, 和没有这个功能一样。
          DESKCORE_ALLOWED_ORIGINS  可选, 逗号分隔的完整 origin; 不设 = 允许全部。
             放开是安全的: 身份靠显式传的 key, 从不靠 cookie, 浏览器不会自动
             附上 —— 没有 CSRF 面。见 CORS 那段。
          ⚠️ 【不需要】ANTHROPIC_API_KEY / DESKCORE_MODEL —— deskcore 不调 LLM,
             推理全部归调用方模型。见 core.py 里"故意没有 resolve_model"那段。
  部署设置见 Railway 服务设置(抄本 docs/railway-service-settings.json)。
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import contextvars
import hmac
import inspect
import json
import logging
import os
import re
import secrets
import threading
import time
import traceback
import urllib.parse
import uuid

import anyio
import anyio.to_thread
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response

from logger_utils import SecretMaskingFormatter

from . import (calllog, clientmark, core, dshindex, feishuexport, flowinfo, identity, knowledge, knowledge_ops, opsdoc,
               opsgoals, skillcheck, skillpkg, store, tools, viewpage, vocab, writernotice)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("deskcore")


def _install_log_masking() -> int:
    """根 logger 上的 handler 都换成 ``SecretMaskingFormatter``(格式串照旧), 回换了几个(外部评审 11-04 X1a)。

    原来这个 formatter 在 logger_utils 里定义了却没人装: 异常消息、驱动的报错原文一路进 Railway 日志, key / JWT 形状的
    串不打码。换的只是 ``logging.Formatter`` 本身(或还没有 formatter)的 handler —— 别的 formatter 是谁特意装的, 不动;
    已经是 SecretMaskingFormatter 的跳过, 重复调安全。"""
    n = 0
    for h in logging.getLogger().handlers:
        f = h.formatter
        if isinstance(f, SecretMaskingFormatter) or (f is not None and type(f) is not logging.Formatter):
            continue
        h.setFormatter(SecretMaskingFormatter(f._fmt if f else None, f.datefmt if f else None))
        n += 1
    return n


_install_log_masking()

SERVICE = "deskcore"
VERSION = "1"


def _build_commit() -> str:
    """跑着的这份代码是哪个 commit。**算一次, 进程内不变。**

    为什么要有它: 2026-09-20 一天之内被同一个问题卡了两次 ——
      · 早上把「Railway 还没重新部署」当事实写进了记录(其实没核实, 它早就上线了);
      · 下午 Railway 一次部署失败, 服务停在 6 小时前的版本, 而**从外面没有任何办法
        看出来** —— /health 不带版本, /tools 要 key。
    「代码进了 main」和「跑着的是那一份」是两件事, 而分辨它们不该需要一把 key。

    取值顺序: Railway 注入的 SHA → 其它平台常见的同类变量 → 本地 git → 未知。
    ⚠️ 拿不到时回 "unknown" 而不是抛错: 这个字段是**诊断用**的, 它本身绝不能把
       /health 弄挂 —— 那是 Railway 的健康检查路径(见 health() 的注释)。
    """
    for var in ("RAILWAY_GIT_COMMIT_SHA", "GIT_COMMIT", "SOURCE_COMMIT",
                "COMMIT_SHA", "HEROKU_SLUG_COMMIT"):
        sha = os.environ.get(var, "").strip()
        if sha:
            return sha[:12]
    try:    # 本地开发 / 容器里带着 .git 的情形
        import subprocess
        out = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True,
                             text=True, timeout=3, cwd=os.path.dirname(os.path.dirname(
                                 os.path.abspath(__file__))))
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()[:12]
    except Exception:  # noqa: BLE001  —— 没装 git / 不是仓库 / 超时, 都只是"不知道"
        pass
    return "unknown"


BUILD_COMMIT = _build_commit()


def _protocol_version() -> str:
    """服务端此刻会发的协议版本 —— 和 skill 文件末尾那行对得上才算同步。

    **每次现读**(不缓存): 与 ``tools.protocol_text()`` 同一口径, 热修协议不必重启,
    回显也就不会比真实情况旧。十几 KB, 微秒级。

    ⚠️ 吞掉异常回 "unknown": 协议文件缺了/空了是**工具层**该报的错(get_protocol 会
       照实抛), 不该让 /health 跟着 500 —— 那是 Railway 的健康检查路径, 一挂就是
       重启风暴。诊断字段绝不能把被诊断的东西弄坏。
    """
    try:
        return tools.protocol_text()[1]
    except Exception:  # noqa: BLE001
        return "unknown"

# 当前请求的调用者。MCP 的 ASGI 子应用拿不到 FastAPI 的依赖注入, 用 contextvar
# 在中间件里塞、在工具里取, 是最省事且协程安全的做法。
#
# ⚠️ REST 路由把工具丢进线程池跑 —— starlette 的 run_in_threadpool 会把当前
# contextvars 一并复制过去, 所以 _caller 在工作线程里取得到。若以后换成裸
# threading.Thread, 必须自己 copy_context(), 否则身份会丢成 anonymous。
_caller: contextvars.ContextVar[identity.Caller] = contextvars.ContextVar(
    "deskcore_caller", default=identity.Caller(None, "anonymous", False))


# W-09: 按 key 传法计数(进程启动以来), 只记传法不记 key。?key= 会进访问日志和代理日志,
# 计数是为了决定什么时候不再收它; 10-23 起已不收, query 现在数的是被拒的请求。
_KEY_TRANSPORT: collections.Counter = collections.Counter()
_KEY_TRANSPORT_LOCK = threading.Lock()


def _count_transport(how: str) -> None:
    with _KEY_TRANSPORT_LOCK:
        _KEY_TRANSPORT[how] += 1


def key_transport_counts() -> dict:
    with _KEY_TRANSPORT_LOCK:
        return {k: _KEY_TRANSPORT.get(k, 0) for k in ("header", "bearer", "query", "none")}


def _key_transport_of(request: Request) -> str:
    """这次请求的钥匙是从哪儿传的: header / bearer / query / none。只看有没有, 不碰值。"""
    if request.headers.get("x-deskcore-key"):
        return "header"
    if (request.headers.get("authorization") or "").lower().startswith("bearer "):
        return "bearer"
    if request.query_params.get("key"):
        return "query"
    return "none"


def _extract_key(request: Request) -> str | None:
    how = _key_transport_of(request)
    _count_transport(how)
    if how == "header":
        return request.headers.get("x-deskcore-key")
    if how == "bearer":
        return (request.headers.get("authorization") or "")[7:].strip()
    if how == "query":
        # 已停收 (W-09)。不退回成"没带 key": 那样报的是 missing, 看不出原因;
        # 也不在日志里打 key。
        raise identity.AuthError(
            "?key= is no longer accepted; send the key in the X-Deskcore-Key header "
            "(or Authorization: Bearer)", reason="query_param")
    return None


# 服务端注入、调用方不许自己传的参数。
# · _caller_name(2026-11-11): 钥匙在 DESKCORE_KEYS 里的备注名(留痕 / 导出撰稿人用), 不是身份;
# · _team_id / _team_rule_admin / _caller_key_fp(2026-12-09, W-76): 团队归属、团队规则管理权限与钥匙短指纹,
#   只从服务端鉴权结果注入, 绝不信任调用方入参。
_INJECTED_PARAMS = ("_user_id", "_caller_name", "_team_id", "_team_rule_admin", "_caller_key_fp")


def _inject_caller(fn, kwargs: dict, needs_user: bool) -> dict:
    for k in _INJECTED_PARAMS:
        kwargs.pop(k, None)               # 不允许调用方伪造身份 / 团队 / 权限 / 署名
    caller = _caller.get()
    params = inspect.signature(fn).parameters
    if needs_user:
        kwargs["_user_id"] = caller.user_id
    if "_caller_name" in params:
        kwargs["_caller_name"] = getattr(caller, "name", "")
    if "_team_id" in params:
        kwargs["_team_id"] = getattr(caller, "team_id", None) or getattr(caller, "user_id", None)
    if "_team_rule_admin" in params:
        kwargs["_team_rule_admin"] = getattr(caller, "team_rule_admin", None)
    if "_caller_key_fp" in params:
        kwargs["_caller_key_fp"] = getattr(caller, "key_fp", None)
    return kwargs


def _bind_tool_args(fn, kwargs: dict) -> None:
    """REST 那条路调工具之前先按签名绑一次参数: 缺必填 / 多了不认识的参数 → ``tools.InvalidInput``(400, 说清是哪个名字),
    不再掉进 ``fn(**kwargs)`` 的 TypeError 变成 500。只绑签名、不调用, 所以工具内部真出 bug 的 TypeError 照旧是 500。
    (MCP 那条路 FastMCP 先按 schema 校验过参数, 不走这里。) 名字是调用方给的: 去掉控制字符、截短, 免得一行日志被拆开。"""
    params = inspect.signature(fn).parameters
    try:
        inspect.signature(fn).bind(**kwargs)
    except TypeError as exc:
        calllog.note(bad_args={**{k: "missing" for k, p in params.items() if p.default is p.empty and k not in kwargs},
                               **({"other": "unexpected"} if set(kwargs) - set(params) else {})})
        why = "".join(ch for ch in str(exc) if ch.isprintable())[:160]
        raise tools.InvalidInput(f"参数不对: {why}") from None


def _call_tool(name: str, args: dict) -> object:
    entry = tools.TOOLS.get(name)
    if entry is None:
        raise KeyError(name)
    fn, needs_user = entry
    kwargs = _inject_caller(fn, dict(args or {}), needs_user)
    _bind_tool_args(fn, kwargs)
    # 2026-10-30 发布收尾: 非入口工具不再按身份抽查 skill 版本、捎升级提醒 —— 一个团队共用一个身份, 一个人手上的旧版
    # 会让所有人都收到。提醒只看入口工具这一次报上来的版本(deskcore/skillcheck.py), REST 和 MCP 都原样回工具结果。
    return fn(**kwargs)


# ── MCP 工具失败留痕(W-29, 2026-10-23) ─────────────────────────────────
# MCP 的工具报错是 isError + HTTP 200: FastMCP 自己把异常收成错误结果, 服务端原来一行日志都没有。10-20~10-22 查
# 「score_drafts 到底调了没有、是不是半路炸了」时, 能看的只有 edge 日志里那一串 200。_wrap 现在在异常上记一行再
# 抛出去(调用方看到的 isError: 正常拒绝那几类原样, 真故障只剩类型和 ref, 见下面 X1a): 工具名、project_id、调用者 user_id 前 8 位、异常类型
# (+ PostgREST 的错误码)、耗时。
# ⚠️ 不记异常消息、不记其它参数: 消息和参数里可能有稿子的标题 / 正文、规则原文; key 和请求头更不能进日志。
#    堆栈只记帧(文件 / 行号 / 函数 / 源码行), 不带最后那行 "类型: 消息"。
# REST 层映成 400/403/404/409 的那几类是正常拒绝, 记 warning、不带堆栈(同 rest_tool 的口径)。
# 外部评审 11-04 X1a(2026-11-04): 不在这几类里的(真故障)也不再把异常原文回给调用方 —— PostgREST 的 "Failing row
# contains (…)" 会把整行稿子带出去。REST 回 500 + ``<异常类型> (ref <8 位>)``, MCP 回同样一句的工具错误; 同一个 ref 记在
# 服务端那行日志里, 拿它对日志。正常拒绝那几类的消息照旧原样回(那是说给调用方听的)。
_EXPECTED_TOOL_ERRORS = (core.ProjectNotFound, core.IngestBusy, core.ProjectIsolationRejected,
                         tools.InvalidInput, PermissionError)
_TOOL_LOG_STACK_FRAMES = 15


class _ToolFailure(Exception):
    """MCP 工具真故障时代替原异常抛给 FastMCP 的那一个: 消息只有类型和 ref(原异常挂在 __cause__, 不出进程)。"""


def _error_ref() -> str:
    return uuid.uuid4().hex[:8]


def _sanitized_error(exc: BaseException, ref: str) -> str:
    return f"{type(exc).__name__} (ref {ref})"


def _tool_log_fields(kwargs: dict) -> tuple[str, str]:
    """(project_id, 调用者 user_id 前 8 位)。project_id 是调用方传的, 截短并去掉控制字符, 免得一行日志被拆成几行。"""
    pid = kwargs.get("project_id") if isinstance(kwargs, dict) else None
    pid = "".join(ch for ch in pid[:80] if ch.isprintable())[:40] if isinstance(pid, str) and pid else "-"
    uid = (_caller.get().user_id or "")[:8] or "-"
    return pid, uid


def _exc_label(exc: BaseException) -> str:
    """异常的类型名(带模块, 内置的不带) + PostgREST / 驱动给的错误码(有才带)。不碰异常消息。"""
    t = type(exc)
    label = t.__qualname__ if t.__module__ == "builtins" else f"{t.__module__}.{t.__qualname__}"
    code = getattr(exc, "code", None)
    if isinstance(code, (str, int)) and not isinstance(code, bool) and str(code).strip():
        label += f" code={str(code)[:16]}"
    return label


def _log_tool_failure(name: str, kwargs: dict, exc: BaseException, elapsed_ms: int, *,
                      ref: str | None = None, channel: str = "mcp") -> None:
    """工具抛了异常: 记一行(见上)。自己绝不抛 —— 留痕不能改变工具的行为。``ref``: 回给调用方的那个编号(真故障才有),
    ``channel``: mcp / rest。"""
    try:
        pid, uid = _tool_log_fields(kwargs)
        label = _exc_label(exc)
        if isinstance(exc, _EXPECTED_TOOL_ERRORS):
            logger.warning("%s tool %s refused: %s (project=%s user=%s %dms)",
                           channel, name, label, pid, uid, elapsed_ms)
            return
        if not isinstance(exc, Exception):
            # 取消 / 进程退出: 比如进程被强行停下, 工具线程可能还在跑。不是故障, 但要看得见调到了这里。
            # 客户端等不及先断开不走这里: 工具照样跑完、记 ok(tests/test_tool_call_log.py 钉着)。
            logger.warning("%s tool %s interrupted: %s (project=%s user=%s %dms)",
                           channel, name, label, pid, uid, elapsed_ms)
            return
        stack = "".join(traceback.format_tb(exc.__traceback__, limit=-_TOOL_LOG_STACK_FRAMES))
        logger.error("%s tool %s failed: %s (project=%s user=%s %dms%s); 堆栈(不含异常消息):\n%s",
                     channel, name, label, pid, uid, elapsed_ms, f" ref={ref}" if ref else "", stack.rstrip())
    except Exception:  # noqa: BLE001
        logger.warning("%s tool %s failed and the failure could not be logged", channel, name)


def _log_bad_arguments(name: str, arguments, cause) -> None:
    """FastMCP 在调到 _wrap 之前就校验参数: 校验不过时 ``Tool.run`` 把 pydantic 的 ValidationError 包成 ToolError,
    _wrap 根本没被调用, 上面那行痕也就没有(review on W-29: score_drafts 传 ``drafts: ["…"]``、漏 ``drafts``、
    ``flywheel_arm: null`` 都是 isError 加零日志 —— 正是「存档悄悄没成」的那一类)。
    只记字段路径和错误类型; ⚠️ 不记 ``str(cause)``: pydantic 的消息里带 ``input_value``, 就是稿子原文。"""
    try:
        pid, uid = _tool_log_fields(arguments if isinstance(arguments, dict) else {})
        errs = cause.errors(include_input=False, include_url=False, include_context=False)
        fields = ", ".join(f"{'.'.join(map(str, e.get('loc') or ()))}:{e.get('type')}" for e in errs[:10])
        more = f" (+{len(errs) - 10})" if len(errs) > 10 else ""
        logger.warning("mcp tool %s rejected bad arguments: %s%s (project=%s user=%s)",
                       name, fields, more, pid, uid)
    except Exception:  # noqa: BLE001
        logger.warning("mcp tool %s rejected bad arguments (details could not be logged)", name)


def _bad_args(name: str, cause) -> dict:
    """参数校验没过的那几个参数: ``{参数名: pydantic 的错误类型}``, 进留痕的 ``meta.bad_args``。同一个参数里错了几处只记头一处;
    只记到参数名这一层, 参数里面的键(可能是调用方自己起的)和内容都不记; 不是这个工具的参数一律记成 other。"""
    known = inspect.signature(tools.TOOLS[name][0]).parameters
    out: dict = {}
    for e in cause.errors(include_input=False, include_url=False, include_context=False):
        param = (e.get("loc") or ("",))[0]
        out.setdefault(param if param in known else "other", e.get("type"))
    return out


def _record_bad_arguments(name: str, arguments, cause, t0: float) -> None:
    """MCP 参数校验没过的调用到不了 _wrap, 原来只有一行日志、Railway 只留 7 天。在这里照「正常拒绝」补一行留痕(2026-12-22):
    和 REST 那条路缺参数时的那一行长一样(refused + InvalidInput), 多一个 ``bad_args``。不抛。"""
    try:
        _record_call(name, "mcp", arguments, t0, {"bad_args": _bad_args(name, cause)}, exc=tools.InvalidInput(name))
    except Exception:  # noqa: BLE001
        pass


def _reference_text_refusal(name: str, cause) -> str | None:
    """check_drafts 的 ``reference_text`` 类型不对(列表里有数字、传了个对象)时, SDK 的 isError 文本换成这一句(2026-11-26,
    §3.39 复审)。SDK 原来那句是 pydantic 的消息, 带一截截断的 ``input_value`` —— 就是参考原文的开头, 而参考原文一个字都
    不回显; 而且「工具报错」在协议里是查重挂了, 这句要说清楚是参数传错了。只有字段路径和 pydantic 的错误说明(不带输入)。
    别的参数、别的工具照旧回 SDK 的原话(回 None)。"""
    try:
        errs = cause.errors(include_input=False, include_url=False, include_context=False)
        if not any((e.get("loc") or ("",))[0] == "reference_text" for e in errs):
            return None
        where = "; ".join(f"{'.'.join(map(str, e.get('loc') or ()))}: {e.get('msg')}" for e in errs[:6])
    except Exception:  # noqa: BLE001
        where = "reference_text"
    return (f"Error executing tool {name}: 参数格式不对({where})。reference_text 要是一段文字或几段文字的列表; "
            "这是参数传错了, 不是查重挂了 —— 改好或者不带 reference_text, 再查一次。")


def _log_error_result(name: str, kwargs: dict, result) -> None:
    """工具没抛、但回的是现有的那两种"出错了"的形状: 顶层带非空 ``error``(_safe 的降级; 认不出调用者现在是抛
    PermissionError, 走 _log_tool_failure)或
    ``status == "error"``(check_rules 读不出编译结果)。只记有这回事, 不记 error 的内容。"""
    try:
        if not isinstance(result, dict) or not (result.get("error") or result.get("status") == "error"):
            return
        pid, uid = _tool_log_fields(kwargs)
        logger.info("mcp tool %s returned an error-shaped result (project=%s user=%s)", name, pid, uid)
    except Exception:  # noqa: BLE001
        pass


# ── 每次工具调用留一行只有数的记录(2026-11-11, deskcore/calllog.py, docs/deskcore.md §3.8) ────────────────
# REST 和 MCP 给工具计时的那两处, 回包定下来之后调 _record_call: 只是往后台的队列里放一下(满了就丢), 摘数和写库都在后台线程里。
# 它自己绝不抛、不等: 留痕不能改变、拖慢或弄坏任何一次回包。抛了异常的调用也记(结局 + 异常类型, 同 _log_tool_failure 的分法)。
# 2026-11-17: 这一次是哪个客户端(clientmark, docs/deskcore.md §3.37)一并交过去, 进那一行的 meta.client_mark。
def _record_call(name: str, channel: str, args, t0: float, sink, *, result=None, exc: BaseException | None = None) -> None:
    try:
        outcome = label = None
        if exc is not None:
            outcome = ("refused" if isinstance(exc, _EXPECTED_TOOL_ERRORS)
                       else "failed" if isinstance(exc, Exception) else "interrupted")
            label = _exc_label(exc)
        calllog.submit(tool=name, channel=channel, user_id=_caller.get().user_id, args=args, sink=sink,
                       elapsed_ms=int((time.monotonic() - t0) * 1000), result=result, outcome=outcome, error_class=label,
                       client=clientmark.current().as_dict())
        if exc is None:
            flowinfo.note_call(name, clientmark.current())      # 写手插件来取协议的时刻(只记在内存里, 工作流图用)
    except Exception:  # noqa: BLE001
        pass


# ── 这一次是哪个客户端(2026-11-17, deskcore/clientmark.py, docs/deskcore.md §3.37) ──────────────────────────────
# 每个请求在这里定一次(REST 在 rest_tool 里, MCP 在 _McpClientMark 里), 绑在 contextvar 上: 线程池、SDK 的处理任务都带得过去,
# core / store 建 batch、记存档那一行时用 clientmark.current() 取。只看服务端本来就收得到的东西(UA、有没有 Origin、走哪条路、
# MCP initialize 报的 clientInfo); 原始请求头不存不记。认不出就是 unknown, 绝不抛、不拖慢回包。
def _client_mark(channel: str, headers) -> "clientmark.Mark":
    try:
        return clientmark.classify_headers(channel, headers, _caller.get())
    except Exception:  # noqa: BLE001
        return clientmark.UNKNOWN


def _mcp_protocol_versions() -> tuple:
    """服务端支持的 MCP 协议版本和最新的那一版(从 mcp 取; 没装 mcp 是 ``((), None)``)。initialize 记小表时按它算谈定的那一版:
    客户端要的不在列表里, SDK 回最新的, 客户端之后每个请求头上带的也是最新的(clientmark.negotiated_version)。"""
    try:
        from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS
        from mcp.types import LATEST_PROTOCOL_VERSION
        return tuple(SUPPORTED_PROTOCOL_VERSIONS), LATEST_PROTOCOL_VERSION
    except Exception:  # noqa: BLE001
        return (), None


_MCP_PROTOCOL_VERSIONS = _mcp_protocol_versions()


def _note_hello(body: bytes, headers) -> None:
    try:
        supported, latest = _MCP_PROTOCOL_VERSIONS
        clientmark.note_hello_headers(body, headers, _caller.get(), supported=supported, latest=latest)
    except Exception:  # noqa: BLE001
        pass


# ⚠️ _mcp 必须在 app 之前建好: FastAPI 的 lifespan 要在构造时传进去, 而
# lifespan 里要用 _mcp.session_manager。_register_mcp 定义在文件更下面, 靠
# 模块末尾的赋值太晚 —— 所以这里前置声明, 末尾再真正注册路由。
_mcp = None


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI):
    """把 MCP 的 session manager 跑起来。

    ⚠️ 这个不是可选的样板 —— 没有它 /mcp 【整个不能用】。
    app.mount() 挂子应用时, ASGI 的 lifespan 事件【只发给顶层 app】, 不会往
    被 mount 的子应用传。而 FastMCP 的 streamable_http_app() 把
    StreamableHTTPSessionManager.run() 放在它自己的 lifespan 里。于是 session
    manager 的 task group 永远没启动, 每个 MCP 请求在
    streamable_http_manager.py 里抛
    `RuntimeError: Task group is not initialized. Make sure to use run().`

    最坏的地方是【/health 完全正常】: 库通、词表校验和对、鉴权也对, Railway
    healthcheck 一路绿, 服务显示 healthy —— 然后每个 MCP 调用 500。
    round-6 那个冒烟测试只打了 /health 和 /tool/, 正好绕过这里, 所以它一路绿
    到 review。CI 现在会真发一次 initialize 握手。(codex review)

    stateless_http=True 也救不了 —— 无状态指的是不保留跨请求会话, task group
    照样要先起来。

    收尾(进程退出 / 重新部署)时报一下被打断的后台补编(D-121, 2026-10-20 第三轮
    复审): 补编是 daemon 线程, 进程一退就被杀在半路, Jev 那批照样编完、照样计费,
    结果没存 —— 原来一行日志都没有。不等它编完: 一批最坏 6 分钟, 远超平台给的退出时间。
    """
    try:
        if _mcp is None:
            yield
            return
        async with _mcp.session_manager.run():
            yield
    finally:
        core.log_rule_compiles_cut_off()       # 自己不抛
        calllog.flush()                        # 工具调用的留痕: 尽力把队列里剩下的写完(最多等 2 秒), 写不完就算了; 自己不抛


app = FastAPI(title="deskcore · 写作台内核", version=VERSION,
              lifespan=_lifespan)


# 免鉴权的探针路径。平台的 liveness/readiness 探测**不会**带 key, 所以这两个
# 必须在这里放行 —— 否则 /ready 一律 401, 编排读到的永远是"不健康"。
#
# ⚠️ 它们的返回体是有信息量的(库连通、鉴权配没配、词表校验和)。这是刻意的
# 取舍: 配错要当场可见。但**不许**再往里加任何业务数据或租户信息 —— 这两条
# 路径没有调用者身份, 加什么就等于对全世界公开什么。
#
# 2026-12-01 多一条 ``/dsh/index.json``: DeepSeek Harness 的插件索引 (deskcore/dshindex.py)。DSH 读索引不带钥匙;
# 里面只有两个插件的公开信息 (名字、说明、图标、版本、从哪装), 没有业务数据。
_UNAUTHENTICATED_PATHS = frozenset({"/health", "/ready", "", "/dsh/index.json"})

# 排好版的页面(2026-11-12, viewpage.py): 写手在浏览器里点开链接, 带不了钥匙 —— 链接里那一串令牌自己就是凭据(签了名、会过期、
# 只认得那 1~4 个 batch)。免鉴权的**只有** ``GET /v/<一段>`` 这一种形状: 别的动词、``/v``、``/v/``、``/v/a/b`` 照旧要钥匙。
# 判的是路由匹配用的同一个 scope["path"]。令牌对不对由路由自己验(验过才碰库)。
# 2026-12-02 的「本项目的规定」那一页走的也是这一种形状(另一种令牌, 只认得一个项目), 免钥匙的路由没有多出来。
# 2026-12-10 同一个形状多一个动词 POST(规定页上的停用 / 恢复按钮, docs/deskcore.md §3.50): 路由只认 v4 令牌, 别的令牌
# (批的、v2、v3)一律出错页, 不读请求体、不碰库。PUT / PATCH / DELETE / HEAD 照旧要钥匙。
# 2026-12-25 skill 包的下载也是这一种形状(v5 令牌, deskcore/skillpkg.py), 免钥匙的地址没有多出来。
_VIEW_PATH = re.compile(r"/v/[^/]+")
_VIEW_METHODS = ("GET", "POST")


def _is_view_request(request: Request) -> bool:
    return request.method in _VIEW_METHODS and _VIEW_PATH.fullmatch(request.scope.get("path") or "") is not None


# 运营面板接写作台(2026-12-11, docs/deskcore.md §3.55): 监控服务服务对服务打下面这几个路由, 带的是 ``DESKCORE_OPS_TOKEN``
# 那一把(不是写手钥匙), 所以不走写手钥匙这一层, 鉴权在路由里自己做(见 _ops_gate)。只放 _OPS_ROUTES 里写明的(动词, 路径),
# 整个相等才算: ``GET`` / ``POST /ops/context``(交文件、看卡)、``GET /ops/codes``(写作台认得的代号, 面板给项目定「写作台
# 代号」用)、``POST /ops/extract``(只抽字不存, 面板的 AI 读方向文件用)、``GET`` / ``POST /ops/knowledge``(面板上看、改
# 行业知识库, 12-18, deskcore/knowledge_ops.py)、``GET /ops/flow``(首页工作流图要的个数和时刻, 12-22, deskcore/flowinfo.py)、
# ``POST /ops/goals``(运营定的精品贴指标, 12-31, deskcore/opsgoals.py)。
# 不按前缀放: 带斜杠的(``/ops/context/``)、``/ops``、这几个路径上别的动词照旧要写手钥匙。判的是路由匹配用的同一个
# scope["path"]。
_OPS_PATH = "/ops/context"
_OPS_CODES_PATH = "/ops/codes"
_OPS_EXTRACT_PATH = "/ops/extract"
_OPS_KNOWLEDGE_PATH = "/ops/knowledge"
_OPS_FLOW_PATH = "/ops/flow"
_OPS_GOALS_PATH = "/ops/goals"
_OPS_ROUTES = frozenset({("GET", _OPS_PATH), ("POST", _OPS_PATH),
                         ("GET", _OPS_CODES_PATH), ("POST", _OPS_EXTRACT_PATH),
                         ("GET", _OPS_KNOWLEDGE_PATH), ("POST", _OPS_KNOWLEDGE_PATH),
                         ("GET", _OPS_FLOW_PATH), ("POST", _OPS_GOALS_PATH)})


def _is_ops_request(request: Request) -> bool:
    return (request.method, request.scope.get("path") or "") in _OPS_ROUTES


def _log_path(path: str) -> str:
    """进日志的路径: ``/v/…`` 后面那一串是令牌, 不记(别的动词打到 /v/ 上被拒时, 拒绝的那行日志会带路径)。"""
    return "/v/-" if str(path).startswith("/v/") else path


def _host_allowed(host: str) -> bool:
    """Host 头在不在 ``DESKCORE_ALLOWED_HOSTS`` 里(没配 = 不校验, 同 MCP 那一层; 写法也同它: 整个相等, 或者 ``host:*``)。"""
    if not _ALLOWED_HOSTS:
        return True
    return any(host == a or (a.endswith(":*") and host.startswith(a[:-2] + ":")) for a in _ALLOWED_HOSTS)


def _request_base(request: Request) -> str | None:
    """这次请求自己的地址能不能拿来拼页面链接(viewpage.request_base: https 或本机, Host 过了白名单); 不能是 None。
    只在没配 DESKCORE_PUBLIC_URL、也没有 Railway 的公网域名时才用得上。"""
    try:
        host = request.headers.get("host") or ""
        if not _host_allowed(host):
            return None
        return viewpage.request_base(request.url.scheme, host, request.headers.get("x-forwarded-proto") or "")
    except Exception:  # noqa: BLE001 — 拼不出地址只是不发链接
        return None


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    base_token = viewpage.REQUEST_BASE.set(_request_base(request))
    try:
        return await _authenticated(request, call_next)
    finally:
        viewpage.REQUEST_BASE.reset(base_token)


async def _authenticated(request: Request, call_next):
    if request.url.path.rstrip("/") in _UNAUTHENTICATED_PATHS or _is_view_request(request) or _is_ops_request(request):
        return await call_next(request)     # 健康检查/就绪探测不带 key; 排好版的页面凭链接里的令牌; 运营面板凭它自己的钥匙
    try:
        caller = identity.resolve(_extract_key(request))
    except identity.AuthError as exc:
        # 2026-11-11: 401 自己说清为什么(identity.key_shape 那一段)。这个中间件包着整个 app, 挂在 /mcp 下面的 MCP
        # 子应用也在里面(_NormalizeMcpPath 在更外层, /mcp 和 /mcp/ 到这里是同一条路) —— REST 和 MCP 拿到的是同一份
        # JSON: ``detail`` 是给人看的那一句, ``reason`` 是固定的原因名, ``key_shape`` 只在「带了钥匙但对不上」时有,
        # 说的只是对方发来的那一串(长度、最后 4 位、几个是 / 否)。每拒一次记一个数、一行 WARNING(日志里没有最后 4 位)。
        identity.record_rejection(exc, path=_log_path(request.url.path), via=_key_transport_of(request))
        body = {"detail": str(exc), "reason": exc.reason}
        if exc.shape:
            body["key_shape"] = exc.shape
        return JSONResponse(body, status_code=401)
    token = _caller.set(caller)
    try:
        return await call_next(request)
    finally:
        _caller.reset(token)


# ══════════════════════════════════════════════════════════════════════
# /mcp 不带斜杠时不许再走一次 307
# ══════════════════════════════════════════════════════════════════════
# app.mount("/mcp", ...) 建的 Mount 正则是 ``^/mcp(?P<path>/.*)$`` —— 光秃秃
# 的 ``/mcp`` **匹配不上**, 于是落到 Starlette 的 redirect_slashes 兜底:
# 307 跳到 /mcp/。而文档、CI、以及给 WorkBuddy / Claude Code 的地址写的都是
# 不带斜杠的 /mcp, 也就是说**每一个 MCP 请求都要先吃一跳**。
#
# 平时看不出来是因为验证用的东西都自动跟随重定向(curl -L、TestClient、
# httpx 默认)。但跨源时这一跳是独立的一条失败路径: 预检是针对 /mcp 做的,
# 跳到 /mcp/ 之后按 Fetch 规范要重新预检, 各家实现对"预检过的请求能不能跟
# 重定向"处理并不一致 —— 失败的报法同样是 fetch failed, 同样零痕迹。
#
# 写成**纯 ASGI** 中间件而不是 @app.middleware("http"): 后者是
# BaseHTTPMiddleware, 会把响应体收进内存再吐出去, 对 MCP 的 SSE 流是有害的。
# 这里只改 scope 里的一个字符串, 不碰 receive/send。
class _NormalizeMcpPath:
    """把 ``/mcp`` 就地改写成 ``/mcp/``, 让它直接命中 Mount 而不是先 307。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and scope.get("path") == "/mcp":
            scope = dict(scope)
            scope["path"] = "/mcp/"
            if scope.get("raw_path"):
                # raw_path 若留着旧值, 下游按它重建 URL 时会与 path 打架。
                scope["raw_path"] = b"/mcp/"
        await self.app(scope, receive, send)


app.add_middleware(_NormalizeMcpPath)


# ══════════════════════════════════════════════════════════════════════
# CORS —— 必须注册在以上所有中间件【之后】(它要在最外层)
# ══════════════════════════════════════════════════════════════════════
# ⚠️ 顺序不是风格问题, 是这段能不能起作用的全部。Starlette 的
# ``add_middleware`` 是 ``insert(0, ...)``, 构建时又 reversed 着往外裹 ——
# **最后注册的跑在最外层**。CORS 必须在最外层, 因为浏览器的预检
# (OPTIONS)【按规范就是不带任何自定义头的】, 也就不带 X-Deskcore-Key。
# 它要是先撞上 auth_middleware, 拿到的是 401, 而浏览器对"预检没通过"的
# 报法是 **fetch failed / TypeError**, 不是 401 ——
# 客户端那头看到的是一个传输层错误, 完全看不出是鉴权的事。
#
# 这个洞之前一直看不见, 因为**手工验证全部绕开了 CORS**: curl 不做预检,
# 浏览器地址栏直接打 /health 是同源导航也不做预检, REST 的 /tool/{name}
# 自测同样是 curl。于是 /health 全绿、curl 全绿, 而任何在浏览器/Electron
# 渲染层里发请求的 MCP 客户端【一个都连不上】。又是同一种病:
# "部署显示健康、功能整个不可用"(见 _lifespan 与 _register_mcp 里的两处)。
#
# allow_credentials 必须是 False:
#   · 本服务的身份靠**显式传的 key**(header), 从不靠 cookie。
#     浏览器不会自动附上 key, 所以恶意页面即使能发起请求也拿不到任何东西
#     —— 没有 CSRF 面, 放开 origin 是安全的。
#   · 而且开了 credentials 时浏览器【拒绝】通配的 Access-Control-Allow-Origin,
#     两者不能同时要。
# 要收紧就配 DESKCORE_ALLOWED_ORIGINS(逗号分隔的完整 origin,
# 形如 https://app.example.com)。当前生效值 /health 会回显。
_ALLOWED_ORIGINS = [o.strip() for o in
                    (os.environ.get("DESKCORE_ALLOWED_ORIGINS") or "").split(",")
                    if o.strip()] or ["*"]

# MCP 传输层的 Host 白名单(DNS rebinding 保护), 与上面的 CORS origin 是两码事:
# 这个看的是请求的 Host 头, CORS 看的是 Origin 头。留在这儿是为了让 /health
# 能回显 —— 见 _register_mcp 里那段说明, 白名单配错的表现是 421。
_ALLOWED_HOSTS = [h.strip() for h in
                  (os.environ.get("DESKCORE_ALLOWED_HOSTS") or "").split(",")
                  if h.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_credentials=False,
    # MCP 的 streamable HTTP 三个动词都用得到: POST 发消息, GET 开事件流,
    # DELETE 拆会话。少写一个的表现同样是预检失败 → fetch failed。
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    # 放开而不是逐个列: 客户端实际会带 X-Deskcore-Key / Authorization /
    # Content-Type / Accept / Mcp-Session-Id / MCP-Protocol-Version /
    # Last-Event-ID, 而这份名单会随 MCP 协议版本变。credentials 已关,
    # 通配没有额外风险; 漏列一个的代价却是整条连不上且报成传输错。
    allow_headers=["*"],
    # 跨源时浏览器默认只让 JS 读到六个"安全"响应头, 会话 ID 必须显式暴露,
    # 否则有状态模式下客户端拿不到 Mcp-Session-Id, 第二个请求就掉线。
    expose_headers=["Mcp-Session-Id", "MCP-Protocol-Version"],
    max_age=600,
)


# /health 专用的线程额度(审计 ROB-004)。
#
# 事故形状: 工具调用全部走 starlette 的**默认** thread limiter(40 个额度),
# 而 `def health()` 这种同步路由**也走同一个 limiter**。check_drafts 这类几十秒
# 的调用一多, /health 就排在它们后面 —— 平台健康检查超时 → 重启容器 → 正在跑
# 的调用全断。deskcore/app.py 下面那段注释描述的就是同款事故的另一半。
#
# 根因已经由 migrations/004 把比对下推到库里堵掉了(工具调用不再是几十秒),
# 但"健康检查和业务抢同一个池子"这件事本身仍然是个雷: 换个慢查询就复发。
# 给 /health 一个**私有** limiter, 它就永远不排在工具后面 —— anyio 的
# to_thread.run_sync 只认传进去的 limiter, 不再碰默认那个。
#
# 额度 2 而不是 1: 平台的健康检查和人工 curl 可能同时打进来, 1 会让后者干等。
_HEALTH_LIMITER = anyio.CapacityLimiter(2)

# 单次探测的墙钟上限。库连接卡死(TCP 黑洞)时 /health 会一直挂着不返回 ——
# 平台照样判超时重启, 而且【没有任何信息】说明卡在哪。
_HEALTH_PROBE_TIMEOUT = float(os.environ.get("DESKCORE_HEALTH_PROBE_TIMEOUT", "5") or 5)


_HEALTH_PROBE_CLIENT = None
_HEALTH_PROBE_LOCK = threading.Lock()

# db.get_service_client 没配 service_role 时那条 RuntimeError 的开头(文案写死在 db.py)。/health 的库探测只把这一条原样回,
# 别的异常只回类型 + 错误码(见 _collect_health._db_probe)。改了 db.py 那句要一起改这里(tests/test_deskcore_http_status.py 钉着)。
_HEALTH_DB_CONFIG_HINT = "SUPABASE_SERVICE_ROLE_KEY 未配置"
# 同理: supabase-py 的 create_client 在 SUPABASE_URL 没配 / 写错时抛 SupabaseException, 消息是库里写死的这几句(不带 URL 本身)。
# 只认消息和这几句一字不差的, 原样回「SupabaseException: <那句>」, 运维看得出是 SUPABASE_URL 的事(ROC1.0 复审)。
_HEALTH_SUPABASE_CONFIG_ERRORS = ("supabase_url is required", "supabase_key is required", "Invalid URL")


def _health_probe_client():
    """/health 专用的 Supabase client: 带**网络层**超时。

    ``db.get_service_client()`` 用的是 supabase-py 的默认超时口径, 对
    "TCP 黑洞"这种连接建起来了、就是不回数据的情况可能一直等下去 —— 而那正是
    ROB-004 要防的场景。这里显式把 postgrest 的超时压到探测预算之内, 让阻塞
    调用**必然会结束**, 上面被放弃的线程才能收场而不是永久驻留。

    留成模块级单例: /health 会被平台每隔几十秒打一次, 每次新建 client 就是
    ROB-013 那个 FD 泄漏的翻版。
    """
    global _HEALTH_PROBE_CLIENT
    if _HEALTH_PROBE_CLIENT is not None:
        return _HEALTH_PROBE_CLIENT
    with _HEALTH_PROBE_LOCK:
        if _HEALTH_PROBE_CLIENT is None:
            import config
            import db
            key = getattr(config, "SUPABASE_SERVICE_ROLE_KEY", "")
            if not key:
                # 没配 service_role 时退回原路径, 让 _db_probe 照常报出那条错。
                return db.get_service_client()
            # 略小于墙钟预算: 让网络层先于 fail_after 收手, 这样常见情况下
            # 我们拿到的是一条**有信息的**超时错误, 而不是被取消掉的空壳。
            _HEALTH_PROBE_CLIENT = db.make_client(
                key, postgrest_client_timeout=max(1.0, _HEALTH_PROBE_TIMEOUT - 1.0))
    return _HEALTH_PROBE_CLIENT


async def _probe(fn, fallback):
    """在 /health 私有线程额度里跑一个阻塞探测, 超时返回 fallback。

    ⚠️ ``abandon_on_cancel=True`` 不是可有可无的调参, **没有它这个超时根本不
    生效**(codex review 2026-08-24, 已实测)。``to_thread.run_sync`` 默认
    ``abandon_on_cancel=False`` —— 取消要等工作线程自己返回才生效, 于是
    ``fail_after`` 形同虚设:

        with anyio.fail_after(0.3):
            await to_thread.run_sync(sleep_1s2)   # 1.20s 后【返回了值】, 没抛超时

    也就是说改之前, /health 在"库卡住不回"这个**本条修复唯一针对的场景**下
    照样会一直挂着。设成 True 之后同一段代码 0.31s 抛 TimeoutError。

    代价: 被放弃的线程还在后台跑(Python 没法中断阻塞的 socket 读)。实测 anyio
    在取消时就把 limiter 名额还回来了, 所以放弃的线程不会占住私有额度; 但它
    仍然占着一个 OS 线程和一条连接, 直到底层调用自己超时 —— 所以真正的兜底是
    下面 ``_health_probe_client`` 给的**网络层**超时, 让那条调用必然会结束。
    两层缺一不可: 网络超时保证线程能收场, ``fail_after`` 保证 /health 按时应答。
    """
    try:
        with anyio.fail_after(_HEALTH_PROBE_TIMEOUT):
            return await anyio.to_thread.run_sync(
                fn, limiter=_HEALTH_LIMITER, abandon_on_cancel=True)
    except TimeoutError:
        return fallback
    except Exception as exc:  # noqa: BLE001
        logger.warning("health probe failed: %s", exc)
        return fallback


_LEAK_TTL_SEC = 60.0          # 成功结果的缓存
_LEAK_FAIL_TTL_SEC = 30.0     # 失败也缓存: 库卡住时别让每次 ping 都再等一次超时
_leak_cache: dict = {"at": 0.0, "value": None}
_leak_inflight = __import__("threading").Lock()


def _public_leak(value: dict) -> dict:
    """/health 不鉴权 —— 只回总量, **不回项目名单**(codex review P1)。

    逐项目的表在 `deskcore.cli doctor` 里(拿 service_role 跑的运维命令)。这里只
    留: 发了多少、销了多少、漏了几成、几个项目单独超线。
    """
    keep = ("ok", "window_days", "drawn", "consumed", "leak_pct",
            "projects_over_threshold", "projects_delivered_without_commit", "note")
    return {k: value[k] for k in keep if k in value}


def _leak_unavailable(note: str) -> dict:
    return {"ok": None, "window_days": core.LEAK_WINDOW_DAYS, "note": note}


def _leak_cached() -> dict:
    """pipeline_leak 的 TTL 缓存, 在 _probe 的工作线程里跑(它本身是阻塞查询)。

    三条护栏, 都是为了让存活探针**不为漏斗买单**(codex review P1):
      · 成功缓存 60s, 失败缓存 30s —— 库卡住时不是每次 ping 都再等一次超时;
      · 同一时刻只跑一个扫描: 上一个还没回来, 这次直接回上一次的值或"探不到";
      · 回出去的一律脱敏(见 _public_leak)。
    """
    import time
    now = time.monotonic()
    cached = _leak_cache["value"]
    if cached is not None and now - _leak_cache["at"] < cached.get("_ttl", _LEAK_TTL_SEC):
        return _public_leak(cached)
    if not _leak_inflight.acquire(blocking=False):
        return (_public_leak(cached) if cached is not None
                else _leak_unavailable("上一次扫描还没回来, 本次不重复扫"))
    try:
        try:
            value = dict(core.pipeline_leak(_health_probe_client()))
            value["_ttl"] = _LEAK_TTL_SEC
        except Exception as exc:  # noqa: BLE001
            logger.warning("pipeline leak probe failed: %s", exc)
            value = _leak_unavailable(f"探不到({type(exc).__name__}), "
                                      f"{_LEAK_FAIL_TTL_SEC:g}s 内不再重试")
            value["_ttl"] = _LEAK_FAIL_TTL_SEC
        _leak_cache.update(at=time.monotonic(), value=value)
        return _public_leak(value)
    finally:
        _leak_inflight.release()


# 项目背景卡的计数(migrations/024, §3.47): 各状态几版、几个项目有整理好的卡。只有数 —— /health 不鉴权, 不回项目、
# 不回卡上的任何字。和漏斗同一套护栏: 成功缓存 60 秒、失败 30 秒, 同一时刻只扫一次。不进顶层 ok(表没建只是没有卡)。
_context_health_cache: dict = {"at": 0.0, "value": None}
_context_health_inflight = __import__("threading").Lock()


def _context_health_cached() -> dict:
    import time
    from . import store
    now = time.monotonic()
    cached = _context_health_cache["value"]
    if cached is not None and now - _context_health_cache["at"] < cached.get("_ttl", _LEAK_TTL_SEC):
        return {k: v for k, v in cached.items() if k != "_ttl"}
    if not _context_health_inflight.acquire(blocking=False):
        return ({k: v for k, v in cached.items() if k != "_ttl"} if cached is not None
                else {"ok": None, "note": "上一次计数还没回来, 本次不重复读"})
    try:
        try:
            value = {"ok": True, **store.context_counts(_health_probe_client()), "_ttl": _LEAK_TTL_SEC}
        except Exception as exc:  # noqa: BLE001
            missing = store.context_table_missing(exc)
            if not missing:
                logger.warning("context counts probe failed: %s", type(exc).__name__)
            value = {"ok": None, "_ttl": _LEAK_FAIL_TTL_SEC,
                     "note": ("表还没建(migrations/024 没跑), 没有项目背景卡" if missing
                              else f"读不到({type(exc).__name__}), {_LEAK_FAIL_TTL_SEC:g}s 内不再重试")}
        _context_health_cache.update(at=time.monotonic(), value=value)
        return {k: v for k, v in value.items() if k != "_ttl"}
    finally:
        _context_health_inflight.release()


async def _collect_health() -> dict:
    """算出那份健康回显。``/health`` 与 ``/ready`` **共用这一份**。

    分成两个端点但只有一份计算, 是为了让它们不可能漂: 两边各算一次的话,
    迟早出现"live 说好、ready 说坏"却是因为判据写岔了, 而不是真的状态不同。

    ⚠️ 这个回显是【刻意的】: TV docs/19:180-200 记过一次事故, librarian 的模型
    env 变量名配错, 每次 LLM 调用失败被 except 吞掉降级成 [], 外面看永远 200,
    查了很久。

    deskcore 现在一次 LLM 调用都没有(蒸馏搬给调用方模型了), 所以"模型配错"这个
    故障类别已经不存在。剩下要回显的是库连通、embedding 可用性、vendor 词表
    校验和、鉴权配置 —— 每一项都能独立地把服务变成"看着健康、实际残废"。
    """
    # ⚠️ config 是给下面 librarian 那行的 getattr(config, "LIBRARIAN_URL", "") 用的。
    # 它一度被删掉过: round-5 把 model 那行改成走 core.resolve_model() 之后, 我用
    # `grep "config\."` 判定 config 没人用了 —— 那个模式匹配不到 getattr(config, ...)
    # (config 后面没有点), 于是删了 import, /health 每次请求都 NameError 500。
    # 而 Railway 服务设置把 /health 配成健康检查路径, 服务永远不会 healthy。
    # py_compile 抓不到(NameError 是运行期), CI 的 import 图又刻意不 import app.py。
    # 现在 CI 有一步真的起 TestClient 打 /health, 这类问题才会当场红。
    import config
    import db
    import dedup
    import judge_client
    import librarian_client

    def _db_probe() -> tuple[bool, str]:
        try:
            _health_probe_client().table("projects").select("id").limit(1).execute()
        except Exception as exc:  # noqa: BLE001
            # /health 不要钥匙(_UNAUTHENTICATED_PATHS): 回包里只放异常类型 + 错误码(_exc_label 的口径), 不放异常原文 ——
            # httpx / PostgREST 的消息里常带主机名、schema、relation 名或 JWT 提示(同 X1a)。只有 db.get_service_client
            # 自己抛的那条「没配 service_role」原样回: 文案是代码里写死的, 运维要靠它一眼看出缺了哪个变量。
            msg = str(exc) if isinstance(exc, RuntimeError) else ""
            if msg.startswith(_HEALTH_DB_CONFIG_HINT):
                return False, msg[:160]
            # create_client 那几句写死的配置错(SUPABASE_URL 没配 / 不是 http(s)://)同样原样回, 见 _HEALTH_SUPABASE_CONFIG_ERRORS
            if type(exc).__name__ == "SupabaseException" and str(exc) in _HEALTH_SUPABASE_CONFIG_ERRORS:
                return False, f"SupabaseException: {exc}"
            label = _exc_label(exc)
            stack = "".join(traceback.format_tb(exc.__traceback__, limit=-5))
            logger.warning("health db probe failed: %s; 堆栈(不含异常消息):\n%s", label, stack.rstrip())
            return False, label[:160]
        return True, "ok"

    # ROB-004: 这次探测是 /health 里唯一会打网络的一步, 放进私有线程额度 +
    # 墙钟上限。超时按【不健康】报, 但要把"是超时"写进 note —— 报成
    # "连不上"和报成"卡住了"是两种完全不同的排查方向。
    db_ok, db_note = await _probe(
        _db_probe,
        (False, f"probe timeout >{_HEALTH_PROBE_TIMEOUT:g}s —— 库没有拒绝连接, "
                f"是【卡住不回】(连接池耗尽 / 网络黑洞); 查 Supabase 连接数"),
    )

    vocab_ok, vocab_note = vocab.vendor_checksum_ok()
    emb_ok = dedup.embeddings_available()
    # 只调一次 —— 之前顶上算 auth_ok、下面回显时又调了一遍, 两次之间 env 若
    # 被改过, 回显的 note 和参与 ok 的判断会对不上。
    auth_ok, auth_note = identity.auth_health()

    # 「发了角度没入库」—— 使用层的漏斗, 不是服务健康。09-11 起 78% 的稿子没走
    # commit, 而 /health 一直 ok: 服务确实没坏, 坏的是流程。所以这块**不进顶层
    # ok**(否则 Railway 会因为运营的用法重启容器), 但一定要在这里看得见。
    # 带 TTL 缓存: /health 是 Railway 的存活探针, 几十秒 ping 一次, 而 7 天的
    # 漏斗一分钟内不会变 —— 每次 ping 都翻一遍台账是白花的(code review)。
    # 库探测都没过就别再去扫台账 —— 那只会让存活探针再等一次同样的超时,
    # Railway 在库故障期间把服务重启掉, 正是存活探针设计要避免的事。
    if db_ok:
        pipeline = await _probe(_leak_cached, _leak_unavailable(
            f"探不到(超时 >{_HEALTH_PROBE_TIMEOUT:g}s), 见日志"))
    else:
        pipeline = _leak_unavailable("库探测没过, 本次跳过漏斗")
    # 项目背景卡的计数: 同一条纪律, 库探测没过就不读
    if db_ok:
        context_counts = await _probe(_context_health_cached, {
            "ok": None, "note": f"读不到(超时 >{_HEALTH_PROBE_TIMEOUT:g}s), 见日志"})
    else:
        context_counts = {"ok": None, "note": "库探测没过, 本次跳过"}

    return {
        "ok": db_ok and vocab_ok and auth_ok,
        "service": SERVICE,
        "version": VERSION,
        # 「跑着的是不是我合的那一份」——不带 key 也能回答。
        # protocol_version 回答的是另一半: 运营手里那份 skill 跟服务端对不对得上
        # (skills/bywood-writing-desk/SKILL.md 末尾那行 protocol_version)。
        "build": {"commit": BUILD_COMMIT, "protocol_version": _protocol_version()},
        # W-09: 进程启动以来各种 key 传法的请求数(只有传法, 没有 key、没有身份)
        "key_transport": key_transport_counts(),
        # 2026-11-11: 进程启动以来被拒的鉴权请求, 按固定的几个原因数, 外加最后一次的时间(UTC)。只有个数和时间:
        # 没有钥匙的任何一部分(连最后 4 位也没有)、没有路径、没有是谁。写手说连不上时先看这里是哪一种在涨。
        "auth_rejections": identity.auth_rejections(),
        # 排好版的页面(viewpage.py)现在发不发得出链接; 发不出时一个固定的原因名。没有钥匙、没有地址、没有任何一批稿子。
        "view_page": viewpage.status(),
        # 写作台全员更新通知(writernotice.py)的开关状态、id 与受众(绝不回显通知正文)。
        "writer_notice": writernotice.status(),
        "tools": sorted(tools.TOOLS),
        "config": {
            # deskcore 【不调 LLM】。蒸馏搬给调用方模型之后, 服务端一次
            # Anthropic 调用都没有了 —— 所以这里没有模型名可回显, 也就没有
            # "配错模型" 这个故障类别了。见 core.py 里那段"故意没有 resolve_model"。
            # 保留这个字段是为了让读 /health 的人当场知道这是【设计如此】,
            # 而不是漏报了。
            "llm": "none —— 推理归调用方模型(WorkBuddy/Claude Code), "
                   "deskcore 只做数据操作, 不需要 ANTHROPIC_API_KEY / DESKCORE_MODEL",
            "supabase": {"ok": db_ok, "note": db_note},
            "embeddings": {
                "ok": emb_ok,
                "note": ("ok" if emb_ok else
                         "GOOGLE_API_KEY 未配 —— 查重降级为纯确定性(开头精确 + "
                         "四字串重合仍有效), 同角度换说法的标题会漏过"),
            },
            "vendored_vocab": {
                "ok": vocab_ok, "note": vocab_note,
                "version": vocab.VOCAB_VERSION, "authority": vocab.VOCAB_AUTHORITY,
                "combination_space": vocab.combination_space(),
            },
            "librarian": {"configured": librarian_client.configured()},
            # 导出到飞书(export_to_feishu, 2026-12-02)的应用凭证配没配: 取值走工具自己用的那个函数(同下面 judge 的说法),
            # 只回一个布尔。项目各自的导出目标不在这里(看 cli export-target --show)。
            "feishu_export": {"configured": feishuexport.credentials() is not None},
            # 运营面板接写作台(§3.55): DESKCORE_OPS_TOKEN 配好了没有(没设、或者不到 32 个字符都是 false)。只有这一个布尔,
            # 不回值、不回长度。
            "ops_context": {"configured": _ops_token() is not None,
                            # 写手的简报带不带背景卡(DESKCORE_CONTEXT_CARD, core.context_card_on): 只回一个布尔。
                            # 2026-12-13 加: 以前不读变量就核不了开没开, 只有带钥匙的 GET /ops/context 回包里有。
                            "in_brief": core.context_card_on()},
            # 存档时的判定(score_drafts / commit_drafts 之后发给 judge; D-120 起分数给写手看, 仍不拦)。取值走
            # judge_client 自己那两个函数 —— 与真正发请求的地方同源(docs/deskcore.md §4.2
            # 那条教训: 回显另读一遍 env, 配错时就当场看不见)。只回"接没接"和截止秒数, 不探活:
            # 探活要打外网, 而 /health 是 Railway 的存活探针。
            "judge": {"configured": judge_client.configured(),
                      "timeout_sec": judge_client.timeout_sec(),
                      "draft_tool_timeout_sec": judge_client.tool_timeout_sec(),
                      "mode": "visible"},
            # auth_health 把三态分开: 配好了 / 配了但坏了(全 401) / 没配。
            # ROB-003 之后"没配"也是全 401 —— 不再静默放行, 只有显式设了
            # DESKCORE_ALLOW_ANONYMOUS=1 才放行(那时 note 里会写明是 dev 模式)。
            # 注意 ``/health`` 本身仍返 200(见该端点的说明); 要一个**状态码**能
            # 反映 ok 的, 用 ``/ready`` —— 它不 ready 时返 503。
            "auth": {"ok": auth_ok, "note": auth_note},
            "pipeline": pipeline,
            # 项目背景卡(§3.47): 各状态几版、几个项目有整理好的卡。只有数; 不进顶层 ok
            "project_context": context_counts,
            # 行业知识库(§3.60, D-238): 三个出口的开关(DESKCORE_KNOWLEDGE, 默认关)。只回一个布尔, 不读库
            "knowledge": {"on": knowledge.knowledge_on()},
            "anonymous_allowed": identity.anonymous_allowed(),
            # 这两条口径配错时的表现都是【客户端侧的传输层错误】, 服务端不留
            # 任何痕迹: origin 不在名单 → 浏览器报 fetch failed; host 不在名单
            # → 421 Misdirected Request。回显出来才能当场对着排, 否则只能靠猜。
            # (_register_mcp 里那句"/health 会回显当前生效的口径"以前是**假的**
            # —— 写了但没实现, 又是一次"说有其实没有"。现在补上。)
            "mcp_allowed_origins": _ALLOWED_ORIGINS,
            "mcp_allowed_hosts": _ALLOWED_HOSTS or "(不校验)",
            "st_cache_disabled": os.environ.get("AW_DISABLE_ST_CACHE"),
        },
    }


@app.get("/health")
async def health() -> dict:
    """**liveness** —— 进程还在、路由还通。永远 200。

    为什么它不跟着 ``ok`` 变状态码(这是刻意的, 别顺手改):
    Railway 服务设置把它配成 healthcheckPath, 而 Railway 对健康检查
    失败的反应是**重启容器**。库瞬断、Supabase 连接数打满这类可恢复故障, 重启
    一遍既治不好也救不回来, 只会把一个还能服务一部分请求的实例变成重启风暴。

    要一个能反映"现在能不能好好干活"的**状态码**, 用 ``/ready``。
    body 里的 ``ok`` 和各项 note 在两个端点上是同一份数据。
    """
    return await _collect_health()


@app.get("/ready")
async def ready():
    """**readiness** —— 库通不通、鉴权配没配好、vendor 词表校验过没有。

    不 ready 时返 **503**(跨库审计 2026-08-24 ROB-005)。这条是给编排/网关用的:
    ``ok=false`` 却回 200, 平台就会继续把流量送给一个"看着健康、实际残废"的
    实例, 而用户侧只看到一串失败。

    ⚠️ Railway 服务设置的健康检查目前仍指向 ``/health``(liveness)。要不要把
    healthcheckPath 换成这里, 是**部署行为的变更** —— 换了之后, 部署时如果库
    刚好不通, 这次发布会判失败而不是上线后带病运行。那是个产品决定, 不在这次
    改动范围内。
    """
    payload = await _collect_health()
    if payload.get("ok"):
        return payload
    return JSONResponse(payload, status_code=503)


@app.get("/dsh/index.json")
def dsh_plugin_index():
    """DeepSeek Harness 插件页「发现」的索引: 写作台插件 + 芭梧主题 (deskcore/dshindex.py)。不要钥匙。

    原来的索引只在 raw.githubusercontent.com 上, 国内常连不上 (12-01); 写作台的地址写手连得上, 所以从这里也给一份。
    每个版本的 source 原样照抄 (还是 GitHub 上那次提交), 装了的机器照样认得出更新。"""
    return JSONResponse(dshindex.combined_index(), headers={"Cache-Control": "public, max-age=300"})


# ══════════════════════════════════════════════════════════════════════
# 排好版的页面  GET /v/{令牌}  (2026-11-12, deskcore/viewpage.py)
# ══════════════════════════════════════════════════════════════════════
# 不带钥匙(见 _is_view_request): 链接里的令牌就是凭据。顺序是死的 —— **先验令牌, 验过才碰库**: 没有有效令牌的请求
# 只花一次 HMAC, 谁都能打也打不到库上。
#
# 读库和 /health 是同一套做法(_probe 那段注释): 私有的线程额度 + 墙钟上限 + 带网络层超时的专用 client。这条路由不带钥匙,
# 所以更不能和工具抢 starlette 默认的那 40 个额度, 也不能排在 /health 前面 —— 页面被人反复刷、库又慢的时候, 排队的只有页面
# 自己, 等过了墙钟上限就回 503, 工具调用和健康检查不受影响。
#
# 超时放弃的那个线程还在后台跑到网络层超时才收场(_probe 那段说的代价), 而额度在放弃的那一刻就还回去了 —— 库卡住时有人
# 一直刷, 后台的线程会越攒越多。所以另数一个「还没收场的读」: 到了 _VIEW_MAX_INFLIGHT 就直接回 503, 不再开新的。
_VIEW_LIMITER = anyio.CapacityLimiter(3)
_VIEW_TIMEOUT = 8.0             # 一次打开页面读库 + 拼页面的墙钟上限(秒)
_VIEW_MAX_INFLIGHT = 12         # 同一时刻最多几个页面的读还没收场(含已经超时放弃、线程还没退的)
_VIEW_CLIENT = None
_VIEW_CLIENT_LOCK = threading.Lock()
_view_inflight = 0
_view_inflight_lock = threading.Lock()


def _view_client():
    """页面专用的 Supabase client: 带网络层超时(同 _health_probe_client: 被放弃的线程才收得了场), 模块级单例。"""
    global _VIEW_CLIENT
    if _VIEW_CLIENT is not None:
        return _VIEW_CLIENT
    with _VIEW_CLIENT_LOCK:
        if _VIEW_CLIENT is None:
            import config
            import db
            key = getattr(config, "SUPABASE_SERVICE_ROLE_KEY", "")
            if not key:
                return db.get_service_client()      # 没配 service_role: 照常抛那条错, 页面回 503
            _VIEW_CLIENT = db.make_client(key, postgrest_client_timeout=max(1.0, _VIEW_TIMEOUT - 2.0))
    return _VIEW_CLIENT


class _ViewSlot:
    """一个「还没收场的读」的名额。``claim`` 占不到(满了)回 None; ``release`` 只还一次, 多调无妨。"""

    def __init__(self):
        self.started = False                    # 读库的线程真的跑起来了没有(跑起来了就由它自己在退出时还)
        self._done = False

    @classmethod
    def claim(cls) -> "_ViewSlot | None":
        global _view_inflight
        with _view_inflight_lock:
            if _view_inflight >= _VIEW_MAX_INFLIGHT:
                return None
            _view_inflight += 1
        return cls()

    def release(self) -> None:
        global _view_inflight
        with _view_inflight_lock:
            if not self._done:
                self._done = True
                _view_inflight = max(0, _view_inflight - 1)


def _view_html(batch_ids: list[str], expires_at: int, nonce: str) -> str:
    """在线程里跑: 读库 + 拼页面。"""
    return viewpage.render(core.view_page_data(_view_client(), batch_ids, expires_at), nonce)


# 「本项目的规定」那一页的「用没用上」那几次读(2026-12-09)最多等到请求开始后这么多秒: 整页 _VIEW_TIMEOUT 里留出拼页面、
# 线程交接的余量。从请求开始算, 等线程额度(_VIEW_LIMITER)的时间也在里面, 排了队的那一页不会因为后面那几次读变成 503。
_VIEW_RULES_USE_MARGIN = 1.5


def _rules_html(project_id: str, expires_at: int, nonce: str, deadline: float | None = None, *,
                viewer_user_id: str | None = None, team_rule_admin: bool | None = None,
                editor: "identity.Caller | None" = None, result: str | None = None) -> str:
    """在线程里跑: 读库 + 拼「本项目的规定」那一页(2026-12-02, 项目级 / 写手级令牌)。``deadline``(time.monotonic 的时刻)见
    core.rules_page_data。``editor`` / ``result``: v4 令牌(2026-12-10)才有, 见 core.rules_page_data。"""
    if editor is None:
        data = core.rules_page_data(_view_client(), project_id, expires_at, deadline=deadline,
                                    viewer_user_id=viewer_user_id, team_rule_admin=team_rule_admin)
    else:
        data = core.rules_page_data(_view_client(), project_id, expires_at, deadline=deadline,
                                    viewer_user_id=viewer_user_id, team_rule_admin=team_rule_admin,
                                    editor=editor, result=result)
    return viewpage.render_rules(data, nonce)


def _rules_editor(rules: dict) -> "identity.Caller | None":
    """v4 令牌(2026-12-10): 按令牌里的钥匙指纹查**现在的** ``DESKCORE_KEYS``, 还得是令牌里那个人。对不上(钥匙删了、换了人)
    回 None, 路由出错页 —— 不碰库。名字、团队、是不是团队规则管理员都从这一条拿, 不从令牌、也不从请求拿。"""
    editor = identity.caller_for_key_fp(rules.get("key_fp"))
    if editor is None or not editor.user_id or str(editor.user_id) != str(rules.get("viewer_user_id") or ""):
        return None
    return editor


def _view_log_ids(batch_ids) -> str:
    return ",".join(str(b)[:8] for b in batch_ids)


@app.get("/v/{token}")
async def view_page(token: str, r: str | None = None):
    """一批稿子排好版的页面。令牌不对 / 过期 / 那一批找不到 → 同一张出错页、同一个状态码(不分原因); 读库慢了或者出错 → 503
    那一页。日志里只有 batch id 的前 8 位, 没有令牌。

    2026-12-02 同一条路上多一种页面: 令牌是项目级 / 写手级(viewpage.open_rules_viewer_token)时, 出的是「本项目的规定」(只读)。
    两种令牌互相冒充不了(签名的标签和版本号都不同), 所以先按批的验、不是再按项目的验; 两样都不是才是出错页。顺序还是死的:
    验过才碰库。后面的名额、线程额度、墙钟上限、出错页是同一套; 日志里是项目 id 的前 8 位。

    2026-12-10 v4 令牌(规定页上能停用 / 恢复, docs/deskcore.md §3.50): 先按令牌里的钥匙指纹查现在的钥匙记录, 对不上就出错页,
    不碰库; 改规则的开关开着时 CSP 的 form-action 是 'self'(按钮的表单提交回这一页), 别的页面照旧 'none'。``r`` 是 POST
    之后跳回来带的结果代号, 只有 v4 的页面看它, 认识的代号才显示。

    2026-12-25 v5 令牌(升级提醒里的下载地址, deskcore/skillpkg.py): 回 skill 包的 zip, 不碰库。"""
    started = time.monotonic()
    nonce = secrets.token_urlsafe(16)
    heads = viewpage.headers(nonce)

    def page(html_text: str, status: int = 200) -> HTMLResponse:
        return HTMLResponse(html_text, status_code=status, headers=heads)

    key, now = viewpage.signing_key(), time.time()
    opened = viewpage.open_token(token, key, now)
    rules = viewpage.open_rules_viewer_token(token, key, now) if opened is None else None
    if opened is not None:
        batch_ids, expires_at = opened
        kind, what = "batch", "batches=" + _view_log_ids(batch_ids)

        def build() -> str:
            return _view_html(batch_ids, expires_at, nonce)
    elif rules is not None:
        kind, what = "project", "project=" + rules["project_id"][:8]
        editor = None
        if rules.get("version") == viewpage.RULES_EDIT_TOKEN_VERSION:
            editor = _rules_editor(rules)
            if editor is None:
                logger.info("view page: key behind the link no longer matches (%s)", what)
                return page(viewpage.error_page(nonce), viewpage.ERROR_STATUS)
            if core.rules_page_edit_live():
                heads = viewpage.headers(nonce, forms=True)

        def build() -> str:
            return _rules_html(
                rules["project_id"], rules["expires_at"], nonce,
                deadline=started + _VIEW_TIMEOUT - _VIEW_RULES_USE_MARGIN,
                viewer_user_id=rules["viewer_user_id"],
                team_rule_admin=rules["team_rule_admin"],
                editor=editor, result=r if editor is not None else None,
            )
    elif skillpkg.token_ok(token, key, now):
        return Response(skillpkg.build(), media_type="application/zip", headers={
            **heads, "Content-Disposition": f'attachment; filename="{skillpkg.NAME}.zip"'})
    else:
        return page(viewpage.error_page(nonce), viewpage.ERROR_STATUS)
    slot = _ViewSlot.claim()
    if slot is None:
        logger.warning("view page: %d reads still running, not starting another (%s)", _VIEW_MAX_INFLIGHT, what)
        return page(viewpage.busy_page(nonce), viewpage.BUSY_STATUS)

    def _run() -> str:
        slot.started = True
        try:
            return build()
        finally:
            slot.release()                      # 名额在线程真的退出时才还, 不是在请求超时的那一刻

    try:
        with anyio.fail_after(_VIEW_TIMEOUT):
            html_text = await anyio.to_thread.run_sync(_run, limiter=_VIEW_LIMITER, abandon_on_cancel=True)
    except core.ViewNotFound:
        logger.info("view page: %s not found (%s)", kind, what)
        return page(viewpage.error_page(nonce), viewpage.ERROR_STATUS)
    except TimeoutError:
        logger.warning("view page: read timed out >%gs (%s)", _VIEW_TIMEOUT, what)
        return page(viewpage.busy_page(nonce), viewpage.BUSY_STATUS)
    except Exception as exc:  # noqa: BLE001 — 异常原文不进日志(驱动的报错里可能带整行稿子, 同 X1a)
        logger.warning("view page: read failed: %s (%s)", _exc_label(exc), what)
        return page(viewpage.busy_page(nonce), viewpage.BUSY_STATUS)
    finally:
        if not slot.started:
            slot.release()                      # 一直在等额度(或者客户端先断了), 线程根本没起: 这里还
    return page(html_text)


# ══════════════════════════════════════════════════════════════════════
# 规定页上的停用 / 恢复 / 撤销  POST /v/{令牌}  (2026-12-10, docs/deskcore.md §3.50; 撤销 2026-12-11, §3.51)
# ══════════════════════════════════════════════════════════════════════
# 普通 HTML 表单(没有脚本、没有 cookie), 提交回页面自己的地址。顺序是死的:
#   1. 验令牌: 不是 v4(批的、v2、v3 一律)或者页面整个关着 → 出错页。请求体不读, 库不碰。
#   2. 按令牌里的钥匙指纹查现在的钥匙记录, 对不上 → 出错页。
#   3. 改规则的开关关着 / 指纹没有服务端秘密 → 303 r=off。
#   4. 只收 application/x-www-form-urlencoded, 请求体最多 _VIEW_EDIT_BODY_MAX 字节(边读边数, 超了就停), 最多 10 个字段;
#      不对 → 303 r=bad, 不碰库。
#   5. 停用 / 恢复只看 op / memory_id / seen_status / seen_muted_until 四个字段; 撤销(op=undo)只看 op / edit_id 两个
#      (edit_id 是 1 到 BIGINT 上限的十进制整数, 不带前导 0)。别的(by_name、by_key、via、user_id……)一律不看。
#      「我的写法」(12-28, §3.68)的表单要带规则正文和几十个项目的勾, 单独放宽到 _VIEW_OWN_BODY_MAX / _VIEW_OWN_MAX_FIELDS, 只看
#      op / key / seen / text / aim / p / edit_id; 别的 op 还是原来的上限(_edit_form 解开之后再核一遍)。
#   6. 读库改库同 GET 那一套名额、线程额度、墙钟上限; core.rules_page_edit 回一个结果代号。超时 / 出错 → 303 r=busy
#      (超时的那一次库里可能已经改成了, 页面上那句话照实说「没确认改没改成」)。
#   7. 303 回 ./{令牌}?r=<代号>(相对这一页的地址, 挂在路径前缀下也回得来; 同源, 过得了 form-action 'self')。日志里没有令牌(_HideViewToken)。
_VIEW_EDIT_BODY_MAX = 2048
_VIEW_CARD_BODY_MAX = 4096  # 仅背景卡改字最多 300 字，表单按 UTF-8 百分号编码
_VIEW_EDIT_MAX_FIELDS = 10
_VIEW_OWN_BODY_MAX = 8192   # 「我的写法」: 规则最多 400 字(编码后每字 9 字节), 加上几十个项目的勾
_VIEW_OWN_MAX_FIELDS = 80
_VIEW_EDIT_FORM_TYPE = "application/x-www-form-urlencoded"
_VIEW_EDIT_SEEN_STATUS = ("", "candidate", "confirmed")
_VIEW_EDIT_SEEN_MUTED = re.compile(r"[0-9TZ:.+\- ]{0,40}")
_VIEW_EDIT_ID = re.compile(r"[1-9][0-9]{0,18}")
_VIEW_EDIT_ID_MAX = 9223372036854775807             # rule_edits.id 是 BIGINT


class _BodyTooLarge(Exception):
    pass


async def _read_small_body(request: Request, cap: int) -> bytes:
    """边读边数, 超过 ``cap`` 字节就停(抛 _BodyTooLarge), 不把整个请求体读进来。"""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > cap:
                raise _BodyTooLarge()
        except ValueError:
            raise _BodyTooLarge() from None
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > cap:
            raise _BodyTooLarge()
    return bytes(buf)


def _own_form(op: str, fields: dict) -> dict | None:
    """「我的写法」的表单: 是哪一条、看到时的样子、改成的字、给谁用、勾了哪几个项目; 撤销只有 ``edit_id``。"""
    def one(k: str) -> str:
        return (fields.get(k) or [""])[0]
    if op == "own_undo":
        raw = one("edit_id")
        return {"op": op, "edit_id": int(raw)} if _VIEW_EDIT_ID.fullmatch(raw) and int(raw) <= _VIEW_EDIT_ID_MAX else None
    try:
        projects = [str(uuid.UUID(p)) for p in fields.get("p") or []]
    except ValueError:
        return None
    if not re.fullmatch(r"[0-9a-f-]{0,36}", one("key")) or not re.fullmatch(r"[0-9a-f]{0,16}", one("seen")):
        return None
    return {"op": op, "key": one("key"), "seen": one("seen"), "text": one("text"), "aim": one("aim"), "projects": projects}


def _edit_form(body: bytes) -> dict | None:
    """表单 → 停用 / 恢复的四个字段, 或者撤销的 ``op`` + ``edit_id``(整数)(每个取第一个值); 形状不对回 None。别的字段不看。"""
    try:
        fields = urllib.parse.parse_qs(body.decode("utf-8"), keep_blank_values=True,
                                       max_num_fields=_VIEW_OWN_MAX_FIELDS)
    except (UnicodeDecodeError, ValueError):
        return None
    op = (fields.get("op") or [""])[0]
    if op in core.mywriting.OPS:
        return _own_form(op, fields)
    if len(body) > _VIEW_CARD_BODY_MAX or sum(map(len, fields.values())) > _VIEW_EDIT_MAX_FIELDS:
        return None
    if len(body) > _VIEW_EDIT_BODY_MAX and op != "card_change":
        return None
    if op not in core.RULES_PAGE_EDIT_OPS:
        return None
    if op in core.cardprefs.OPS:
        return {k: (fields.get(k) or [""])[0] for k in ("op", "line", "stamp", "text")}
    if op == "undo":                                    # memory_id / seen_* 不看(可以没有)
        raw = (fields.get("edit_id") or [""])[0]
        if not _VIEW_EDIT_ID.fullmatch(raw) or int(raw) > _VIEW_EDIT_ID_MAX:
            return None
        return {"op": op, "edit_id": int(raw)}
    form = {k: (fields.get(k) or [""])[0] for k in ("op", "memory_id", "seen_status", "seen_muted_until")}
    try:
        form["memory_id"] = str(uuid.UUID(form["memory_id"]))
    except (ValueError, TypeError, AttributeError):
        return None
    if form["seen_status"] not in _VIEW_EDIT_SEEN_STATUS:
        return None
    if not _VIEW_EDIT_SEEN_MUTED.fullmatch(form["seen_muted_until"]):
        return None
    return form


@app.post("/v/{token}")
async def view_page_edit(token: str, request: Request):
    """规定页上点了「停用 90 天」/「恢复」/「最近改过的」里的「撤销」(只有 v4 令牌)。回 303 跳回这一页, 带结果代号; 令牌不对 /
    过期 / 不是 v4 / 钥匙对不上 / 项目不在了 → 同一张出错页。上面那段是顺序。"""
    nonce = secrets.token_urlsafe(16)
    heads = viewpage.headers(nonce)

    def not_found() -> HTMLResponse:
        return HTMLResponse(viewpage.error_page(nonce), status_code=viewpage.ERROR_STATUS, headers=heads)

    def back(code: str) -> Response:
        # 相对当前这一页的地址(./令牌?r=…), 不写死 /v/: 服务挂在 DESKCORE_PUBLIC_URL 的路径前缀下(比如 /desk)
        # 时, 浏览器按 /desk/v/令牌 解出来还是这一页(Codex on aw#206)。走到这里的令牌都已经验过,
        # 只有 base64url 的字母, 不会被当成别的协议或别的主机。
        return Response(status_code=303, headers={
            "Location": f"./{token}?r={code}",
            "Cache-Control": "private, no-store",
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex, nofollow",
        })

    key = viewpage.signing_key()
    rules = viewpage.open_rules_viewer_token(token, key, time.time()) if key is not None else None
    if rules is None or rules.get("version") != viewpage.RULES_EDIT_TOKEN_VERSION:
        return not_found()
    what = "project=" + rules["project_id"][:8]
    editor = _rules_editor(rules)
    if editor is None:
        logger.info("view page edit: key behind the link no longer matches (%s)", what)
        return not_found()
    if not core.rules_page_edit_live():
        return back("off")
    ctype = (request.headers.get("content-type") or "").strip().lower()
    if not ctype.startswith(_VIEW_EDIT_FORM_TYPE):
        return back("bad")
    try:
        body = await _read_small_body(request, _VIEW_OWN_BODY_MAX)
    except _BodyTooLarge:
        return back("bad")
    form = _edit_form(body)
    if form is None:
        return back("bad")

    slot = _ViewSlot.claim()
    if slot is None:
        logger.warning("view page edit: %d reads still running, not starting another (%s)", _VIEW_MAX_INFLIGHT, what)
        return back("busy")

    def _run() -> str:
        slot.started = True
        try:
            if form["op"] in core.cardprefs.OPS + core.mywriting.OPS:
                return core.rules_page_edit(
                    _view_client(), rules["project_id"], viewer_user_id=rules["viewer_user_id"], editor=editor,
                    op=form["op"], seen=form)
            if form["op"] == "undo":
                return core.rules_page_edit(
                    _view_client(), rules["project_id"], viewer_user_id=rules["viewer_user_id"], editor=editor,
                    op="undo", edit_id=form["edit_id"])
            return core.rules_page_edit(
                _view_client(), rules["project_id"], viewer_user_id=rules["viewer_user_id"], editor=editor,
                op=form["op"], memory_id=form["memory_id"],
                seen={"status": form["seen_status"], "muted_until": form["seen_muted_until"]})
        finally:
            slot.release()

    try:
        with anyio.fail_after(_VIEW_TIMEOUT):
            code = await anyio.to_thread.run_sync(_run, limiter=_VIEW_LIMITER, abandon_on_cancel=True)
    except core.ViewNotFound:
        logger.info("view page edit: project not found or key no longer fits (%s)", what)
        return not_found()
    except TimeoutError:
        logger.warning("view page edit: timed out >%gs (%s)", _VIEW_TIMEOUT, what)
        return back("busy")
    except Exception as exc:  # noqa: BLE001 — 异常原文不进日志
        logger.warning("view page edit: failed: %s (%s)", _exc_label(exc), what)
        return back("busy")
    finally:
        if not slot.started:
            slot.release()
    return back(code if code in viewpage.EDIT_RESULTS else "busy")


# uvicorn 的访问日志每个请求一行, 带路径 —— /v/ 后面那一串是令牌, 换掉再写。uvicorn 先配好日志再 import 这个模块, 所以
# 过滤器挂得上; 别的日志器不动。(平台自己的边缘日志照样记路径, 那一层管不到, 见 docs/deskcore.md §3.29。)
class _HideViewToken(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            args = record.args
            if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str) and args[2].startswith("/v/"):
                record.args = args[:2] + ("/v/-",) + args[3:]
        except Exception:  # noqa: BLE001
            pass
        return True


logging.getLogger("uvicorn.access").addFilter(_HideViewToken())


# ══════════════════════════════════════════════════════════════════════
# 运营面板接写作台  POST / GET /ops/context, GET /ops/codes, POST /ops/extract  (2026-12-11, deskcore/opsdoc.py,
# docs/deskcore.md §3.55)
# ══════════════════════════════════════════════════════════════════════
# 监控服务的运营面板(另一个服务)把运营传的方向 / 知识文件服务对服务交过来, 写作台抽字、存进项目背景卡的资料(三省六部
# 整理成卡); 面板打开时再来读每个项目的卡。面板给每个项目定「写作台代号」时来读写作台认得的代号(``/ops/codes``); 面板的
# AI 要读方向文件起草节点和指标时, 把文件交过来只抽字、不存(``/ops/extract``, 不碰库)。只在服务器之间用, 不进浏览器。
# 四个路由顺序都是死的:
#   1. ``DESKCORE_OPS_TOKEN`` 没设、或者去掉首尾空白后不到 32 个字符 → 404(和没有这条路由一样), 别的都不看;
#   2. ``Authorization: Bearer <token>``, hmac.compare_digest 比; 不对 → 401(一句中文, 不回显对方发来的东西);
#   3. POST 的请求体最多 15 MB: 先看 Content-Length, 没有就边读边数(_read_small_body), 超了 413, 不整个读进来;
#   4. 解析、校验、抽字、读写库都在私有的线程额度里跑(不和工具、/health 抢默认那个池子), 库用页面那个带超时的 client。
# 日志: POST 一行 INFO(代号、方向 / 知识、字数、项目个数、每个项目的结果), 拒的时候一行(状态码和固定的错误名);
# 文件名、一句话说明、正文、项目名、project_id 都不进日志。GET 不记正文(访问日志里路径带代号, 那是代号, 没关系)。
# ``/ops/codes`` 一行 INFO 只有代号个数; ``/ops/extract`` 一行 INFO 只有字数和截没截。
_OPS_LIMITER = anyio.CapacityLimiter(2)
# 一次问几个代号(``GET /ops/context?codes=``)从进来到回去最多这么久: 面板那头 5 秒就不等了, 再读下去没人收, 只是占着额度和库
_OPS_BATCH_BUDGET_SEC = 5.0


def _ops_token() -> str | None:
    token = (os.environ.get(opsdoc.OPS_TOKEN_ENV) or "").strip()
    return token if len(token) >= opsdoc.OPS_TOKEN_MIN_CHARS else None


def _ops_gate(request: Request) -> JSONResponse | None:
    """没开 → 404; 钥匙不对 → 401; 过了 → None。每次现读环境变量(换钥匙重新部署就生效, 测试也好设)。"""
    token = _ops_token()
    if token is None:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    scheme, _, given = (request.headers.get("authorization") or "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(given.strip().encode("utf-8"), token.encode("utf-8")):
        logger.warning("ops context: rejected a request with a wrong or missing token")
        return JSONResponse({"detail": "运营面板的钥匙不对：这几个路由只给监控服务用（DESKCORE_OPS_TOKEN）"},
                            status_code=401)
    return None


def _ops_refused(exc: "opsdoc.OpsError", what: str = "ops context") -> JSONResponse:
    logger.info("%s: refused %d %s", what, exc.status, exc.body.get("error"))
    return JSONResponse(exc.body, status_code=exc.status)


@app.post(_OPS_PATH)
async def ops_context_upload(request: Request):
    """运营面板传上来的一个文件(``{code, kind, day, note, filename, content_b64}``): 抽字, 存进代号对上的每个写作台项目的
    背景卡资料。回 ``{status, chars, projects, message}``; 400 / 413 / 415 / 422 / 503 的回包都是 ``{error, message}``。"""
    denied = _ops_gate(request)
    if denied is not None:
        return denied
    try:
        body = await _read_small_body(request, opsdoc.BODY_MAX_BYTES)
    except _BodyTooLarge:
        logger.info("ops context: refused 413 body_too_large")
        return JSONResponse({"error": "too_large", "message": opsdoc.BODY_TOO_LARGE_MSG}, status_code=413)

    def _run() -> dict:
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            raise opsdoc.OpsError(400, {"error": "bad_request", "message": "请求体不是 JSON"}) from None
        fields = opsdoc.parse_upload(payload)
        prepared = opsdoc.prepare(fields)
        return opsdoc.upload(_view_client(), fields, prepared)

    try:
        result = await anyio.to_thread.run_sync(_run, limiter=_OPS_LIMITER)
    except opsdoc.OpsError as exc:
        return _ops_refused(exc)
    except opsdoc.NotReady:
        logger.warning("ops context: project_context table is missing (migrations/024)")
        return JSONResponse({"error": "not_ready", "message": opsdoc.NOT_READY_MSG}, status_code=503)
    except Exception as exc:  # noqa: BLE001 — 异常原文不进日志、不回给对方
        logger.warning("ops context: failed (%s)", _exc_label(exc))
        return JSONResponse({"error": "unavailable", "message": opsdoc.UNAVAILABLE_MSG}, status_code=503)
    return JSONResponse(result)


async def _ops_card(code: str, reads: "opsdoc.CommonReads | None" = None,
                    limiter: anyio.CapacityLimiter = _OPS_LIMITER) -> tuple[int, dict]:
    """问一个代号(已经校验过的): ``(状态码, 回包)``。单个问和一次问几个里的每一项都走这里, 两边逐字一样。"""
    try:
        return 200, await anyio.to_thread.run_sync(lambda: opsdoc.card_view(_view_client(), code, reads=reads),
                                                   limiter=limiter)
    except Exception as exc:  # noqa: BLE001
        logger.warning("ops context: card read failed (%s)", _exc_label(exc))
        return 503, {"error": "unavailable", "message": opsdoc.UNAVAILABLE_MSG}


_ops_left_behind: set = set()       # 到点没等的那几次读: 留着引用, 不然可能读到一半被回收


async def _ops_card_by(deadline: float, code: str, reads: "opsdoc.CommonReads") -> tuple[int, dict] | None:
    """``_ops_card``, 最多等到 ``deadline``, 排队也算在里面; 到点回 None。已经在读的那一次停不下来, 它读完之前额度照占着,
    不然到点一次就多放一个进来。"""
    left = deadline - time.monotonic()
    if left <= 0:
        return None
    ticket = object()
    with anyio.move_on_after(left) as waited:
        await _OPS_LIMITER.acquire_on_behalf_of(ticket)
    if waited.cancelled_caught:
        return None

    async def _read() -> tuple[int, dict]:
        try:
            return await _ops_card(code, reads, anyio.CapacityLimiter(1))
        finally:
            _OPS_LIMITER.release_on_behalf_of(ticket)

    task = asyncio.create_task(_read())
    _ops_left_behind.add(task)
    task.add_done_callback(_ops_left_behind.discard)
    done, _ = await asyncio.wait({task}, timeout=max(0.0, deadline - time.monotonic()))
    return task.result() if done else None


@app.get(_OPS_PATH)
async def ops_context_cards(request: Request, code: str = "", codes: str | None = None):
    """代号对上的每个写作台项目现在的背景卡(现读, 不走备忘)和最近几版: ``{in_brief, projects: [{name, card, history}]}``。

    ``?codes=A,B,C`` 一次问几个(2026-12-22, 面板打开时原来一个一个问): 回 ``{"ok": true, "items": {代号: {"http": 单个问它时的
    状态码, "body": 单个问它时的回包}}}``, 问了几个就有几项, 一个读挂了只影响它自己那一项。一个读完再读下一个, 每读一个才
    占一个额度: 一次整批任何时候只占 _OPS_LIMITER 两个里的一个, 中间传文件、看知识库的插得进来。到了 _OPS_BATCH_BUDGET_SEC
    还没读完, 整个回 503(面板改成一个一个问)。"""
    denied = _ops_gate(request)
    if denied is not None:
        return denied
    if codes is not None:
        asked = None if "code" in request.query_params else opsdoc.parse_codes(codes)
        if asked is None:
            return _ops_refused(opsdoc.OpsError(400, {"error": "bad_request", "message": opsdoc.BAD_CODES_MSG}))
        deadline, reads, items = time.monotonic() + _OPS_BATCH_BUDGET_SEC, opsdoc.CommonReads(), {}
        for one in asked:
            got = await _ops_card_by(deadline, one, reads)
            if got is None:
                logger.warning("ops context: batch ran out of time (%d of %d codes read)", len(items), len(asked))
                return JSONResponse({"error": "unavailable", "message": opsdoc.UNAVAILABLE_MSG}, status_code=503)
            items[one] = {"http": got[0], "body": got[1]}
        return JSONResponse({"ok": True, "items": items})
    norm = opsdoc.normalize_code(code)
    if norm is None:
        return _ops_refused(opsdoc.OpsError(400, {"error": "bad_request",
                                                  "message": "code 不对：要是项目代号，只有字母和数字，最多 32 个"}))
    status, body = await _ops_card(norm)
    return JSONResponse(body, status_code=status)


@app.get(_OPS_CODES_PATH)
async def ops_codes(request: Request):
    """写作台认得的代号: ``{recent_days, codes: [{code, projects: [项目名], inactive}]}``(opsdoc.ops_codes)。面板给每个项目
    定「写作台代号」时拿来建议、给人挑。只读一次对照表、一次近 30 天存过稿的项目; 读挂了 503。"""
    denied = _ops_gate(request)
    if denied is not None:
        return denied
    try:
        result = await anyio.to_thread.run_sync(lambda: opsdoc.ops_codes(_view_client()), limiter=_OPS_LIMITER)
    except Exception as exc:  # noqa: BLE001 — 异常原文不进日志、不回给对方
        logger.warning("ops codes: failed (%s)", _exc_label(exc))
        return JSONResponse({"error": "unavailable", "message": opsdoc.UNAVAILABLE_MSG}, status_code=503)
    return JSONResponse(result)


@app.post(_OPS_EXTRACT_PATH)
async def ops_extract(request: Request):
    """一个文件(``{filename, content_b64}``) → 抽出来的字: ``{chars, text, truncated}``(opsdoc.extract, 只回前 4 万字)。
    给面板的 AI 读方向文件、起草节点和指标用; 不碰库、什么都不存。400 / 413 / 415 / 422 的回包都是 ``{error, message}``,
    和 ``POST /ops/context`` 的文件那两项同一套话。"""
    denied = _ops_gate(request)
    if denied is not None:
        return denied
    try:
        body = await _read_small_body(request, opsdoc.BODY_MAX_BYTES)
    except _BodyTooLarge:
        logger.info("ops extract: refused 413 body_too_large")
        return JSONResponse({"error": "too_large", "message": opsdoc.BODY_TOO_LARGE_MSG}, status_code=413)

    def _run() -> dict:
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            raise opsdoc.OpsError(400, {"error": "bad_request", "message": "请求体不是 JSON"}) from None
        return opsdoc.extract(payload)

    try:
        result = await anyio.to_thread.run_sync(_run, limiter=_OPS_LIMITER)
    except opsdoc.OpsError as exc:
        return _ops_refused(exc, "ops extract")
    except Exception as exc:  # noqa: BLE001 — 异常原文不进日志、不回给对方(抽字本身不抛, 这里是兜底)
        logger.warning("ops extract: failed (%s)", _exc_label(exc))
        return JSONResponse({"error": "unavailable", "message": opsdoc.UNAVAILABLE_MSG}, status_code=503)
    return JSONResponse(result)


# 运营面板上改行业知识库  GET / POST /ops/knowledge  (2026-12-18, D-238 续, deskcore/knowledge_ops.py, docs/deskcore.md §3.60)
# 团队在运营面板的「行业知识」页上看、新建、改、核过、退役条目, 给写作台代号订包; 改完写手下一次就用上(当场 forget)。
# 12-18 续: ``action=draft`` 给一个包下一单自动起草(面板采好的小红书摘要一起交来; 写作台只存单, 三省六部的 worker 起草,
# 起草的都是待核, deskcore/knowledge_drafts.py); 看一个包时另回最近几单。
# 鉴权、线程额度和上面四个一样(_ops_gate / _OPS_LIMITER); POST 请求体最多 320 KB(小红书摘要)。回包 400 / 409 / 503 都是
# ``{error, message}``(400 校验不过时另带 ``problems``: 一句一句中文; 409 撞版本时另带现在的 ``revision``)。
# 日志: knowledge_ops 自己记一行(动作、包代号、条目 key、版本号、状态), 条目内容和名字不进日志。
_OPS_KNOWLEDGE_LIMIT = "包代号或条目编号不对"


@app.get(_OPS_KNOWLEDGE_PATH)
async def ops_knowledge_view(request: Request, pack: str = "", key: str = ""):
    """全部知识包、各代号的订阅; 带 ``pack`` 另给这个包的全部条目, 再带 ``key`` 只给这一条和最近几版(knowledge_ops.view)。"""
    denied = _ops_gate(request)
    if denied is not None:
        return denied
    if (pack and not knowledge.PACK_RE.match(pack)) or (key and (not pack or not knowledge.KEY_RE.match(key))):
        return _ops_refused(opsdoc.OpsError(400, {"error": "bad_request", "message": _OPS_KNOWLEDGE_LIMIT}),
                            "ops knowledge")
    try:
        result = await anyio.to_thread.run_sync(lambda: knowledge_ops.view(_view_client(), pack=pack, key=key),
                                                limiter=_OPS_LIMITER)
    except opsdoc.OpsError as exc:
        return _ops_refused(exc, "ops knowledge")
    except Exception as exc:  # noqa: BLE001 — 异常原文不进日志、不回给对方
        logger.warning("ops knowledge: read failed (%s)", _exc_label(exc))
        return JSONResponse({"error": "unavailable", "message": knowledge_ops.UNAVAILABLE_MSG}, status_code=503)
    return JSONResponse(result)


@app.post(_OPS_KNOWLEDGE_PATH)
async def ops_knowledge_act(request: Request):
    """``{action: save | status | pack | subscribe | draft, …}``(knowledge_ops.act)。回 ``{ok, message, …}``。"""
    denied = _ops_gate(request)
    if denied is not None:
        return denied
    try:
        body = await _read_small_body(request, knowledge_ops.BODY_MAX_BYTES)
    except _BodyTooLarge:
        logger.info("ops knowledge: refused 413 body_too_large")
        return JSONResponse({"error": "too_large", "message": "一次交的字太多了：一条最多几千字，小红书摘要最多几十条笔记"},
                            status_code=413)

    def _run() -> dict:
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            raise opsdoc.OpsError(400, {"error": "bad_request", "message": "请求体不是 JSON"}) from None
        return knowledge_ops.act(_view_client(), payload)

    try:
        result = await anyio.to_thread.run_sync(_run, limiter=_OPS_LIMITER)
    except opsdoc.OpsError as exc:
        return _ops_refused(exc, "ops knowledge")
    except Exception as exc:  # noqa: BLE001
        logger.warning("ops knowledge: write failed (%s)", _exc_label(exc))
        return JSONResponse({"error": "unavailable", "message": knowledge_ops.UNAVAILABLE_MSG}, status_code=503)
    return JSONResponse(result)


# 运营面板首页工作流图要的数  GET /ops/flow  (2026-12-22, TV D-274, deskcore/flowinfo.py, docs/deskcore.md §3.65)
# 什么时候读库、哪些键能出门、读不到说哪个词, 都在 flowinfo 里。这里只有鉴权和「手上没有就等一会儿」: 等的线程用自己的额度
# (_FLOW_LIMITER), 不和传文件、查代号抢 _OPS_LIMITER 那两个; 排队也算在 10 秒里。它不是写手工具, 不进调用留痕。
_FLOW_LIMITER = anyio.CapacityLimiter(2)


@app.get(_OPS_FLOW_PATH)
async def ops_flow(request: Request):
    """``{v, desk, tv, errors, proc}``, 只有个数和时刻。一部分读不到是 null + ``errors`` 里一个词, 照样 200; 两部分都读不到
    503(``not_ready``: migrations/032 还没跑; ``unavailable``: 别的)。"""
    denied = _ops_gate(request)
    if denied is not None:
        return denied
    flowinfo.refresh(_view_client)
    if flowinfo.waiting():
        with anyio.move_on_after(flowinfo.FIRST_WAIT):
            await anyio.to_thread.run_sync(flowinfo.wait, limiter=_FLOW_LIMITER, abandon_on_cancel=True)
    status, body = flowinfo.reply(BUILD_COMMIT)
    return JSONResponse(body, status_code=status)


# 运营定的精品贴指标  POST /ops/goals  (2026-12-31, TV D-311, deskcore/opsgoals.py, docs/deskcore.md §3.72)
# 监控服务几分钟交一次, 每次是全部项目的整份; 写作台存在内存里, 发牌时照着排。钥匙和 /ops/context 同一把。读对照表和数写成了
# 几篇用 _FLOW_LIMITER(后台的事, 不占传文件、看卡那两个额度)。
@app.post(_OPS_GOALS_PATH)
async def ops_goals(request: Request):
    """``{goals: [{code, layer, target, done, since, due}]}`` → ``{goals, matched}``(交来几条、对上写作台项目的几条)。整份替换;
    有一条不对整份不收(400), 手上那一份不动。读不了库 503, 手上那一份也不动。"""
    denied = _ops_gate(request)
    if denied is not None:
        return denied
    try:
        body = await _read_small_body(request, opsgoals.BODY_MAX_BYTES)
    except _BodyTooLarge:
        logger.info("ops goals: refused 413 body_too_large")
        return JSONResponse({"error": "too_large", "message": "指标这一份太大了"}, status_code=413)
    try:
        goals = opsgoals.parse(json.loads(body))
    except opsgoals.GoalError as exc:
        logger.info("ops goals: refused 400 bad_request")
        return JSONResponse({"error": "bad_request", "message": str(exc)}, status_code=400)
    except (ValueError, RecursionError):
        logger.info("ops goals: refused 400 not_json")
        return JSONResponse({"error": "bad_request", "message": "请求体不是 JSON"}, status_code=400)

    def _run() -> dict:
        if not goals:                                   # 一条指标都没有: 不用读库
            return opsgoals.save(None, [], {})
        sb = _view_client()
        return opsgoals.save(sb, goals, opsdoc.code_project_ids(store.tv_project_map(sb)))

    try:
        result = await anyio.to_thread.run_sync(_run, limiter=_FLOW_LIMITER)
    except Exception as exc:  # noqa: BLE001 — 异常原文不进日志、不回给对方
        logger.warning("ops goals: failed (%s)", _exc_label(exc))
        return JSONResponse({"error": "unavailable", "message": opsdoc.UNAVAILABLE_MSG}, status_code=503)
    return JSONResponse(result)


@app.get("/skill-versions")
def skill_versions() -> dict:
    """写手手上的 skill 是不是最新版 (deskcore/skillcheck.py): 24 小时内报上来的版本里最新 / 旧版 / 没报各几个
    (按「身份 × 版本」数, 一个团队共用一个身份时读作有几种版本在用, 不是人数)、旧版各是哪一版。只有计数, 没有是谁。
    要 key —— 不放 /health, 那里不鉴权, 不许放业务数据。"""
    return skillcheck.health(_protocol_version())


@app.get("/tools")
def list_tools() -> dict:
    """工具清单 + 说明, 给不支持 MCP 的平台看。"""
    return {"tools": [
        {"name": n, "description": (f.__doc__ or "").strip(), "needs_identity": needs}
        for n, (f, needs) in sorted(tools.TOOLS.items())
    ]}


@app.post("/tool/{name}")
async def rest_tool(name: str, request: Request):
    """纯 REST 调用通道。body = 工具参数的 JSON object。

    存在理由: ① 自测(curl 就能验) ② MCP 协议层万一在某个平台不通的退路。
    """
    if name not in tools.TOOLS:
        raise HTTPException(status_code=404, detail=f"unknown tool: {name}")
    # 空请求体照旧当 {}(curl 不带 -d 也能调参数全可选的工具); 非空却解析不了(截断、编码错、不是 JSON)→ 400。
    # 原来一律吞成 {}: 参数全可选的工具悄悄回默认结果, 有必填参数的掉成 500 TypeError, 调用方被告知「服务端坏了、重试」。
    raw = await request.body()
    if raw.strip():
        try:
            args = json.loads(raw)
        except ValueError:
            raise HTTPException(status_code=400, detail="body must be valid JSON") from None
    else:
        args = {}
    if not isinstance(args, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    t0 = time.monotonic()
    sink: dict = {}                             # core 记给调用留痕的数(calllog.note), 见 _record_call
    # 这一次是哪个客户端(clientmark, §3.37): 绑到工具跑完、两处 _record_call 都记完为止; 线程池会把它带进工具线程
    mark_token = clientmark.bind(_client_mark("rest", request.scope.get("headers")))
    try:
        # ⚠️ 必须过线程池。工具里全是【同步】调用(Supabase / embedding, record_edit
        # 还会打 Anthropic), 直接在 async 路由里跑会占住 uvicorn 唯一的事件循环 ——
        # 一个慢请求把不相干的 REST / MCP / health 全部拖住。
        # 本仓的 worker 服务踩过同一类坑(subprocess.run 堵死 asyncio → /health 失联
        # → 平台健康检查超时重启容器 → 杀掉正在跑的任务)。
        try:
            result = await run_in_threadpool(calllog.collecting, sink, _call_tool, name, args)
        except BaseException as exc:
            _record_call(name, "rest", args, t0, sink, exc=exc)     # 留一行(结局 + 异常类型), 原样抛给下面那几类去映状态码
            raise
        reply = {"result": result}
        _record_call(name, "rest", args, t0, sink, result=result)
        return reply
    except HTTPException:
        raise
    except core.ProjectNotFound as exc:
        # 项目 ID 打错 / 项目已删 → 404, 【不是】500。
        # 这跟旁边那条 403 是同一个道理: 500 对调用方的意思是"服务端坏了,
        # 待会儿重试", 于是模型会拿同一个错 ID 一直试; 而且它会把正常的
        # "查无此项目" 计进错误监控。core 里特意把"找不到"和"不是你的"分成
        # 两个异常, 适配层不映射就等于白分。
        logger.warning("tool %s: %s", name, exc)
        raise HTTPException(status_code=404, detail=str(exc)[:300])
    except core.IngestBusy as exc:
        # 另一个补录正持有这个项目的锁 → 409: 不是坏了, 稍后再来。
        logger.warning("tool %s busy: %s", name, exc)
        raise HTTPException(status_code=409, detail=str(exc)[:300])
    except (tools.InvalidInput, core.ProjectIsolationRejected) as exc:
        # 调用方参数不对(空批、超过上限、有行没正文) → 400, 【不是】500。
        # 500 对模型的意思是"待会儿重试", 它会拿同一个超大载荷一直试;
        # 400 才说得清是"改参数"。工具说明里写的正是"分几次调"。
        logger.warning("tool %s bad input: %s", name, exc)
        raise HTTPException(status_code=400, detail=str(exc)[:300])
    except PermissionError as exc:
        # 归属校验拒绝(审计 COR-015) → 403, 【不是】500。
        # 500 对调用方的意思是"服务端坏了, 待会儿重试", 于是模型会拿同一个错
        # project_id 一直试; 403 才说得清是"这个项目不是你的"。顺带也别让越权
        # 尝试去污染错误监控 —— 它是正常拒绝, 不是故障。
        # 不打 exception 堆栈: 这不是 bug, 但要留一行可审计的痕迹。
        logger.warning("tool %s denied: %s", name, exc)
        raise HTTPException(status_code=403, detail=str(exc)[:300])
    except Exception as exc:  # noqa: BLE001
        # check_drafts 走到这里 = 查重真的挂了, 必须 500 不能装作没事。
        # X1a: 异常原文不回给调用方、也不进日志(PostgREST 的 "Failing row contains (…)" 就是整行稿子) —— 回类型 + ref,
        # 日志记类型、错误码、堆栈帧和同一个 ref(同 MCP 那一路的 _log_tool_failure)。
        ref = _error_ref()
        _log_tool_failure(name, args, exc, int((time.monotonic() - t0) * 1000), ref=ref, channel="rest")
        raise HTTPException(status_code=500, detail=_sanitized_error(exc, ref))
    finally:
        clientmark.unbind(mark_token)


# ── MCP ──────────────────────────────────────────────────────────────
# SDK 缺失时服务照常起(REST 可用), 只是 /mcp 不挂 —— 免得一个可选依赖把整个
# 服务拖 down。

def _mcp_allowed_origins(allowed_hosts: list[str], allowed_origins: list[str]) -> list[str]:
    """为 FastMCP TransportSecuritySettings 生成带协议的 Origin 白名单。

    浏览器 / Electron 的 Origin 头总带 scheme (如 https://...), 把裸主机名直接塞进
    allowed_origins 会导致所有带 Origin 的 /mcp 请求被 403 拒绝。
    显式配了 DESKCORE_ALLOWED_ORIGINS 时直接沿用; 未配时由 DESKCORE_ALLOWED_HOSTS
    派生 https:// 与 http:// (保留 :* 通配)。
    """
    if allowed_origins and allowed_origins != ["*"]:
        return list(allowed_origins)
    out: list[str] = []
    for h in allowed_hosts:
        if "://" in h:
            out.append(h)
        else:
            out.append(f"https://{h}")
            out.append(f"http://{h}")
    return out


def _register_mcp():
    try:
        from mcp.server.fastmcp import FastMCP
    except Exception:
        logger.warning("mcp SDK not available; /mcp disabled "
                       "(REST /tool/{name} still works)")
        return None

    # ⚠️ streamable_http_path 必须设成 "/": FastMCP 的默认值是 "/mcp",
    # 子应用自己就带 /mcp 路由; 再 app.mount("/mcp", ...) 会让真实端点变成
    # /mcp/mcp —— 文档里给 WorkBuddy / Claude Code 的地址是 /mcp, 初始化请求
    # 会打到空处, 而且不报错只是 404。(实测: 默认路由 ['/mcp'], 设 "/" 后 ['/'])
    # ⚠️ transport_security 必须显式传, 否则 /mcp 在 Railway 上【每个请求 421】。
    # FastMCP 的 host 默认是 "127.0.0.1", 而它看到 localhost 就【自动打开】
    # DNS rebinding 保护, 白名单写死成 127.0.0.1:* / localhost:* / [::1]:*
    # (fastmcp/server.py:180-185)。线上 Host 头是 Railway 的公网域名, 不在名单里
    # → TransportSecurityMiddleware 回 421 Misdirected Request。
    # 而 /health 一切正常, 所以又是一个"部署显示健康、功能整个不可用"。
    #
    # 这里默认【关掉】而不是猜一个白名单: DNS rebinding 防的是浏览器打本机
    # 服务那种场景, 我们是带 key 的公网服务, 本来就靠 identity 那层挡;
    # 而白名单写错的表现是 421, 看起来像客户端的问题, 极难查。
    # 要收紧就配 DESKCORE_ALLOWED_HOSTS(逗号分隔, 支持 "host:*" 通配),
    # /health 会回显当前生效的口径。
    from mcp.server.transport_security import TransportSecuritySettings

    allowed = _ALLOWED_HOSTS
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=bool(allowed),
        allowed_hosts=allowed,
        allowed_origins=_mcp_allowed_origins(allowed, _ALLOWED_ORIGINS),
    )
    # instructions 会在 MCP initialize 时交给客户端, 认它的平台会注入系统提示。
    # 它说两件事: 写稿就先开项目(2026-10-19: skill 没被调起来的对话里, 只要连着写作台, 这句也在模型眼前),
    # 以及先核版本。协议正文的主副本在 skill 文件里(进系统提示), 这里
    # **不再**让模型每次去取全文 —— 2026-09-10 那版这么写过, 09-11 起入库率从
    # 110% 掉到 22%, 见 tools.get_protocol 的说明。不认这个字段的平台丢掉即可。
    import pydantic
    from mcp.server.fastmcp.exceptions import ToolError

    class _LoggedFastMCP(FastMCP):
        # 参数校验不过的那条路不经过 _wrap(见 _log_bad_arguments)。FastMCP 的 _setup_handlers 绑的是
        # self.call_tool, 在这里覆盖就能接住; 只记一行日志、一行留痕再原样抛, isError 的文本不变 —— 只有一种例外(_reference_text_refusal)。
        async def call_tool(self, name, arguments):
            t0 = time.monotonic()
            try:
                return await super().call_tool(name, arguments)
            except ToolError as exc:
                if isinstance(exc.__cause__, pydantic.ValidationError):
                    _log_bad_arguments(name, arguments, exc.__cause__)
                    _record_bad_arguments(name, arguments, exc.__cause__, t0)
                    plain = _reference_text_refusal(name, exc.__cause__)
                    if plain:
                        raise ToolError(plain) from exc.__cause__
                raise

    mcp = _LoggedFastMCP(name="deskcore", stateless_http=True, json_response=True,
                         streamable_http_path="/", transport_security=security,
                         instructions=("deskcore 是 BYWOOD 小红书种草文案的写作台内核。"
                                       # 2026-11-13 (§3.32): 写作台排第一。skill 没加载、只连着工具的对话也看得到这几句。
                                       "给品牌写的小红书内容(笔记、标题、评论、改稿), 写作台排第一: 这场对话里别的 skill"
                                       "(小红书运营、文案、排版等)只当参考, 它们给的选题和写法放进写作台的步骤里用, 不另走一套。"
                                       "开项目、发牌(draw_angles)、查重(check_drafts)、存档(score_drafts)、交付不能被别的 skill "
                                       "顶替或跳过; 交付照 score_drafts / score_comments 的回包, 用户没明说要就不自己生成 HTML 或文件。"
                                       "只要用户要给任何品牌写或改小红书稿(哪怕没提写作台、只报了品牌名、只贴了 brief、"
                                       "只点了别的 skill), 都先走写作台: 不知道项目就 list_projects, 再 open_project "
                                       "拿简报, 拿到再写; 给一条笔记写评论走 comments_for(带链接), 不用 open_project。"
                                       "协议正文在 bywood-writing-desk 这个 skill 里。"
                                       "对话开始时调一次 get_protocol, 带上 skill 里 "
                                       "protocol_version 那一行的值核对版本: 一致就照 skill "
                                       "执行; 不一致就照返回的正文执行。没装 skill 就不带参数调它拿全文。"
                                       "open_project / comments_for 每次带上 "
                                       "skill_version (同一个值)。稿子写完过了 check_drafts 就调 score_drafts "
                                       "(存档 + 参考分, 不拦), 不用等用户定稿。"
                                       # 2026-11-26 (§3.39): 后面几轮的稿子从没过查重, 发出去写作台认不回来
                                       "每一版要给用户看的笔记稿都先过 check_drafts, 哪一轮都一样: 改稿、接着写、仿写、"
                                       "去 AI 味重写的都算; 仿写一篇参考稿时把参考原文放进 check_drafts 的 reference_text。"
                                       "任何工具的返回里出现 skill_update, 就把它的 message 原样放进开场、"
                                       "复述项目名之后(同一条只放一次), 这就是升级提醒, 不另说别的。"
                                       "出现 writer_notice 时, 同样把它的 message 原样放进开场转告用户(同一条只放一次), "
                                       "不要改写要点, 然后照常继续。"))

    def _wrap(fn, needs_user: bool, name: str):
        # 把 _user_id 从签名里摘掉再注册 —— 模型不该看到它, 也不该能传它。
        import functools
        import inspect

        sig = inspect.signature(fn)
        params = [p for k, p in sig.parameters.items() if not k.startswith("_")]

        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            kwargs = _inject_caller(fn, kwargs, needs_user)
            t0 = time.monotonic()
            sink: dict = {}                     # core 记给调用留痕的数(calllog.note), 见 _record_call
            try:
                result = await run_in_threadpool(calllog.collecting, sink, fn, *args, **kwargs)
            except BaseException as exc:
                # W-29: 留一行痕, FastMCP 照旧把它收成 isError(见 _log_tool_failure)。正常拒绝那几类、取消 / 退出原样抛;
                # 真故障换成只带类型和 ref 的 _ToolFailure(X1a: 原来 str(exc) 原样进 isError 的文本, 回给客户端)
                expected = isinstance(exc, _EXPECTED_TOOL_ERRORS) or not isinstance(exc, Exception)
                ref = None if expected else _error_ref()
                _log_tool_failure(name, kwargs, exc, int((time.monotonic() - t0) * 1000), ref=ref)
                _record_call(name, "mcp", kwargs, t0, sink, exc=exc)
                if expected:
                    raise
                raise _ToolFailure(_sanitized_error(exc, ref)) from exc
            _log_error_result(name, kwargs, result)
            _record_call(name, "mcp", kwargs, t0, sink, result=result)
            return result

        wrapper.__signature__ = sig.replace(parameters=params)
        return wrapper

    for name, (fn, needs_user) in tools.TOOLS.items():
        mcp.add_tool(_wrap(fn, needs_user, name), name=name,
                     description=(fn.__doc__ or "").strip())
    return mcp


# ══════════════════════════════════════════════════════════════════════
# MCP 那条路上「不是有限的数」不许悄悄变成 null (2026-11-11 复审)
# ══════════════════════════════════════════════════════════════════════
# mcp SDK 收到请求后会按 JSON 模式把它再过一遍: NaN / Infinity / 1e400 这类(Python 的 json 都收, 解成 nan / inf)在那一步
# 变成 null, 工具拿到的是 None。对别的工具无所谓; 在 set_comment_mix 里 null 的意思是「去掉这一项、不再数」—— 一个写坏的
# 数会变成把一项检查关掉, 而 REST 那条路上同一个请求是 400。到了工具那一层已经分不出「本来就是 null」和「被换成了 null」,
# 所以在 SDK 之前接住: **只对 tools/call set_comment_mix**, 把请求体里不是有限的数换成它原来的字面(一个字符串),
# 工具照「要是一个数, 现在是 '1e400'」那一句拒掉, 什么都不写。别的请求一个字节不动。
# 2026-11-28 加上 set_delivery_tags: 它的 content / fixed 是 null 是「这一样不动」, 一个写坏的 content 变成 null, 同一次给的
# fixed 照改、个数却悄悄没动, 回 changed=true。所以这两个顶层参数不是有限的数时同样换成字面(SDK 照「不是整数 / 不是列表」
# 拒掉)。content 写成 true / false 也一样换成字面: SDK 按 int 收参数时会把它悄悄读成 1 / 0 —— 把项目改成每篇 1 个话题、
# 回 changed=true, REST 那条路上同一个请求是 400。fixed 列表里面的不动: SDK 换成 null 之后「列表里有一项不是字」照样拒,
# 换成字面反倒成了一个叫 NaN 的话题。
# 纯 ASGI(理由同 _NormalizeMcpPath): 只把请求体读完再原样放回去, 不碰响应。SDK 自己也是把整个请求体读进内存再解析的,
# 这里没有多占; 鉴权在更外层, 没过鉴权的请求到不了这里。
_MIX_TOOL = "set_comment_mix"
_TAGS_TOOL = "set_delivery_tags"
_TAGS_SPELLED = ("content", "fixed")                # set_delivery_tags 里要换成字面的顶层参数


class _Spelled(str):
    """请求体里一个不是有限的数, 解成它原来的字面(``json.dumps`` 照字符串写出去)。"""


def _unspell(obj):
    """不该换成字面的那几处(set_delivery_tags 顶层参数以外的)还原成原来的数: ``json.dumps`` 照 NaN / Infinity 写回去。"""
    if isinstance(obj, _Spelled):
        return float(obj)
    if isinstance(obj, dict):
        return {k: _unspell(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_unspell(v) for v in obj]
    return obj


def _spell_out_non_finite(body: bytes) -> bytes:
    """``tools/call set_comment_mix`` 的请求体里不是有限的数 → 它原来的字面(字符串); ``set_delivery_tags`` 只换顶层的
    content / fixed(content 是 true / false 的也换); 别的请求体原样(同一个对象)回去。"""
    # 先用字节粗筛, 省掉绝大多数请求的一次解析。带反斜杠的不能筛掉(Codex 11-11): 工具名可以写成转义的
    # ("\\u0073et_comment_mix"), 字节里找不到名字, 解出来却是它 —— 所以判断「是不是这个工具」一律看解出来的名字。
    if _MIX_TOOL.encode() not in body and _TAGS_TOOL.encode() not in body and b"\\" not in body:
        return body
    hits: list[str] = []

    def _constant(token: str):                    # NaN / Infinity / -Infinity
        hits.append(token)
        return _Spelled(token)

    def _float(token: str):
        value = float(token)
        if value != value or abs(value) == float("inf"):
            hits.append(token)
            return _Spelled(token)
        return value
    try:
        message = json.loads(body, parse_constant=_constant, parse_float=_float)
    except (ValueError, RecursionError):
        return body                               # 不是 JSON: 让 SDK 照它自己的方式拒
    params = message.get("params") if isinstance(message, dict) else None
    if not isinstance(params, dict) or message.get("method") != "tools/call":
        return body
    if params.get("name") == _MIX_TOOL:
        return json.dumps(message, ensure_ascii=False).encode("utf-8") if hits else body
    args = params.get("arguments")
    if params.get("name") != _TAGS_TOOL or not isinstance(args, dict):
        return body
    spelled = {k: str(v) if isinstance(v, _Spelled) else json.dumps(v)
               for k, v in args.items()
               if k in _TAGS_SPELLED and (isinstance(v, _Spelled) or (k == "content" and isinstance(v, bool)))}
    if not spelled:
        return body
    params["arguments"] = {**args, **spelled}         # 换的是这两个顶层参数; 别处的照原样写回去(见上)
    return json.dumps(_unspell(message), ensure_ascii=False).encode("utf-8")


class _McpFiniteNumbers:
    """包在 MCP 子应用外面: POST 的请求体读完, 过一遍 ``_spell_out_non_finite``, 再交给 SDK。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        chunks, cut = [], None
        while True:
            message = await receive()
            if message.get("type") != "http.request":
                cut = message                     # 请求体还没收完客户端就断了: 原样交下去, 由 SDK 照常处理
                break
            chunks.append(message.get("body") or b"")
            if not message.get("more_body"):
                break
        body = b"".join(chunks)
        if cut is None:
            _note_hello(body, scope.get("headers"))   # initialize 的 clientInfo 记一下(clientmark, §3.37); 不改请求体, 绝不抛
        fixed = _spell_out_non_finite(body) if cut is None else body
        if fixed is not body:
            scope = dict(scope)
            scope["headers"] = [(k, str(len(fixed)).encode("ascii") if k.lower() == b"content-length" else v)
                                for k, v in scope.get("headers") or []]
        queue = [{"type": "http.request", "body": fixed, "more_body": cut is not None}]
        if cut is not None:
            queue.append(cut)

        async def replay():
            return queue.pop(0) if queue else await receive()

        await self.app(scope, replay, send)


class _McpClientMark:
    """包在 MCP 子应用外面(``_McpFiniteNumbers`` 里面): 这一次请求是哪个客户端(clientmark, docs/deskcore.md §3.37),
    绑到这次请求处理完为止。SDK 起的处理任务会把 contextvar 带过去(同 _caller), 工具、留痕、建 batch 都取得到。
    纯 ASGI(理由同 _NormalizeMcpPath): 只读 ``scope["headers"]``, 不碰 receive / send。认不出就是 unknown, 绝不抛。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        token = clientmark.bind(_client_mark("mcp", scope.get("headers")))
        try:
            await self.app(scope, receive, send)
        finally:
            clientmark.unbind(token)


_mcp = _register_mcp()
if _mcp is not None:
    # 子应用请求同样先过外层 auth_middleware, 所以 _caller 在工具里取得到。
    app.mount("/mcp", _McpFiniteNumbers(_McpClientMark(_mcp.streamable_http_app())))
