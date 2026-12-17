"""
TV 飞轮馆员客户端 (R-032) —— 通道2 pull 模型的消费侧。

背景
────
通道2 已从 push(TV 预先把爆款塞进 ``autowriter.items``)改为 pull:TV 当
图书馆,autowriter 写稿时按本次 brief 来"借阅"匹配的真实爆款经验:写作台(deskcore)
放进简报回给调用方模型;已停的老生成链路经 user turn 注入(R-038 起,原先在 system
prompt 的 P2 会话层)。TV 侧的馆员服务已上线 Railway,本模块
只负责发 brief、收 selected,其余(结果缓存 / Anthropic prompt caching /
走中转站)都在馆员服务内部,autowriter 不关心。

契约(见 docs/15 §0)
────────────────────
    POST {LIBRARIAN_URL}/librarian   header X-Librarian-Key: <key>
    body  = brief(见 ``build_brief``)
    → 200 {"selected": [ {hook_type, why_it_worked, borrow_what,
                          why_relevant, excerpt, tier, structure,
                          transferable_tactic, source_note_id}, ...0-5 条 ]}
    空库 / 馆员内部出错 → {"selected": []}(不是 500)。

降级语义(重要)
──────────────
飞轮是**增强项,不是写稿前置依赖**。未配 URL/KEY、超时、网络错、4xx/5xx、
返回非预期结构 —— 一律 fail-open 成 ``[]``,绝不阻塞或拖慢写稿。调用方拿到
``[]`` 就当"这次没飞轮料",照常用 owner 自有正例写稿。

实现说明
────────
用同步 ``requests``(不是 httpx):仓库已直接依赖 requests(exporter.py 的
飞书 webhook 就用它),httpx 只是 supabase 的传递依赖。写作台在后台线程里调、
限时等(core._borrow_for_brief_bounded),老链路的 generate_batch 在 worker daemon
线程里,同步 HTTP 即可。
"""

from __future__ import annotations

import json
import re
import time
from typing import Optional

import requests

import config
import telemetry
from logger_utils import mask_secrets


def build_brief(
    project: dict,
    *,
    tactic: str = "",
    key_messages: str = "",
    target_audience: str = "",
    tone: str = "",
    extra_instructions: str = "",
    draft_topic: str = "",
) -> dict:
    """组装借阅 brief:项目级稳定字段(馆员会 prompt-cache 这部分)+ 本批 delta。

    字段集对齐 docs/15 §0 契约(R-032 回执:delta 加了 ``key_messages``,馆员
    按同卖点优先匹配)。``project`` 缺某列时对应值为 ``None``,馆员服务按缺失
    处理(不会 500)。``draft_topic`` 可选——核心卖点走 ``key_messages`` 自己的
    槽,与"选题"语义不同,aw 暂无真选题字段时不带这一键。
    """
    brief = {
        "consumer": "autowriter",
        "project_id": project.get("id"),
        # —— 项目级稳定字段 ——
        "brand": project.get("brand"),
        "project_name": project.get("name"),
        "system_prompt": project.get("system_prompt"),
        "system_prompt_tone": project.get("system_prompt_tone"),
        "system_prompt_exec": project.get("system_prompt_exec"),
        "tactics": project.get("tactics"),
        "calibration_notes": project.get("calibration_notes"),
        # —— 本次 batch 的 delta ——
        "tactic": tactic,
        "key_messages": key_messages,
        "target_audience": target_audience,
        "tone": tone,
        "extra_instructions": extra_instructions,
    }
    if draft_topic:
        brief["draft_topic"] = draft_topic
    return brief


# 一次借阅的**结局**。四种失败长得一模一样(都是空列表), 但对运营的含义完全
# 不同: "这次没匹配上"是正常的, "没配 key"是部署漏了, "超时"是 TV 那边慢了。
# 混成一个空列表之后, "经验到底有没有被用上"这件事就再也统计不出来了
# (2026-09-16 评测 AW-05)。
BORROW_BORROWED = "borrowed"            # 借到了
BORROW_EMPTY = "empty"                  # 通了, 但这次没有匹配的卡
BORROW_NOT_CONFIGURED = "not_configured"  # 压根没接飞轮
BORROW_TIMEOUT = "timeout"              # 超时
BORROW_ERROR = "error"                  # 网络 / 4xx / 5xx / 解析失败


# TV 回包里 external_shelf 的三个值(TV D-189, librarian/external.py 的 SHELF_*): 品牌在不在外部参考书架上。
#   registered = 登记了品类(这次有没有外部卡另说); unregistered = 一个品类都没登记, 这个项目借卡永远没有外部卡;
#   off = TV 那边书架配置读不了, 这次谁都没有外部卡。只给带了 explore 的请求(写作台每次都带)。
EXTERNAL_SHELF_REGISTERED = "registered"
EXTERNAL_SHELF_UNREGISTERED = "unregistered"
EXTERNAL_SHELF_OFF = "off"
EXTERNAL_SHELF_STATES = (EXTERNAL_SHELF_REGISTERED, EXTERNAL_SHELF_UNREGISTERED, EXTERNAL_SHELF_OFF)

# 借阅失败时 ``status["err"]`` 那个 ASCII 码(2026-12-01, 写作台调用留痕的 lessons 块; 写作台 docs/deskcore.md §3.44):
# ``detail`` 是一句给人看的话(带异常原文), 留痕里不能放; 这个码只有固定的几个词, 数得清 borrow_lessons 那些 error 到底是哪一种。
#   timeout = 读超时 / 连超时; connect = 连不上; http_NNN = 馆员回了 4xx / 5xx; bad_payload = 回了 200 但不是契约的形状
#   (不是 JSON、没有 selected、selected 不是 list); tv_degraded / tv_error = 馆员回了 200 但 status 是 degraded / error
#   (TV 侧选卡失败); other = 别的异常。借到了 / 没匹配上 / 没配都没有这个键。
BORROW_ERR_TIMEOUT = "timeout"
BORROW_ERR_CONNECT = "connect"
BORROW_ERR_BAD_PAYLOAD = "bad_payload"
BORROW_ERR_TV_DEGRADED = "tv_degraded"
BORROW_ERR_TV_ERROR = "tv_error"
BORROW_ERR_OTHER = "other"
BORROW_ERR_CODE = re.compile(r"timeout|connect|bad_payload|tv_degraded|tv_error|other|http_[1-5][0-9]{2}")

_CONNECT_TIMEOUT_CAP_SEC = 3.0


def _err_code(exc: BaseException) -> str:
    """请求那一步抛的异常 → ``status["err"]`` 的码(见上面那段)。超时先认(连超时也是连不上的一种, 记 timeout)。"""
    if isinstance(exc, requests.Timeout):
        return BORROW_ERR_TIMEOUT
    if isinstance(exc, requests.HTTPError):
        code = getattr(getattr(exc, "response", None), "status_code", None)
        return f"http_{code}" if isinstance(code, int) and 100 <= code <= 599 else BORROW_ERR_OTHER
    if isinstance(exc, requests.ConnectionError):
        return BORROW_ERR_CONNECT
    if isinstance(exc, (getattr(requests, "JSONDecodeError", json.JSONDecodeError), json.JSONDecodeError)):
        return BORROW_ERR_BAD_PAYLOAD
    return BORROW_ERR_OTHER


def configured() -> bool:
    """URL 和 key 都配了才算接上。/health 的回显也走这个函数(同源, 与 judge_client.configured 一致)。"""
    return bool(config.LIBRARIAN_URL and config.LIBRARIAN_API_KEY)


def fetch_flywheel_lessons(brief: dict, *,
                           status: dict | None = None) -> list[dict]:
    """向 TV 馆员借阅经验卡。

    任何异常 / 超时 / 未配 / 响应结构不对 → 返回 ``[]``(绝不抛、绝不阻塞写稿)。
    返回 list 内元素形状见模块 docstring 的契约,由下游
    ``memory.build_layered_system_prompt`` 再按 dict 逐条防御。
    **拿不到 ``selected`` 这个 list 算 ``error`` 不算 ``empty``** —— 契约里空库也
    要回 ``{"selected": []}``, 所以结构不对是故障。

    ⚠️ **空列表不等于"没匹配上"。** 传一个 dict 给 ``status``, 调用完它会被填成
    ``{"state", "count", "elapsed_ms", "detail"}`` —— ``state`` 是上面那五个之一。TV 回了
    ``external_shelf``(D-189)的, 还多一个同名键, 值是 ``EXTERNAL_SHELF_STATES`` 之一。``timeout`` / ``error`` 时
    还有 ``err``: 一个 ASCII 码(见 BORROW_ERR_CODE 那段), 只给留痕数用, 不念给谁。
    不传就只有 telemetry 记着(每种结局一个独立事件名), 调用方看不见区别。

    返回类型刻意**没变**: 借阅是增强项, 让它的失败去改生成路径的函数签名不值当。
    """
    st = status if status is not None else {}
    st.update({"state": BORROW_ERROR, "count": 0,
               "elapsed_ms": 0, "detail": "", "patterns": []})
    st.pop("external_shelf", None)      # 只在这一次 TV 回了才有(同一个 dict 传第二次, 上一次的不能留着)
    st.pop("err", None)                 # 同上: 只在这一次失败了才有
    pid = str(brief.get("project_id") or "")

    if not configured():
        st["state"] = BORROW_NOT_CONFIGURED
        st["detail"] = "LIBRARIAN_URL / LIBRARIAN_API_KEY 未配置"
        # ⚠️ 这条以前是**完全静默**的 return —— 于是"这个部署根本没接飞轮"和
        # "接了但这次没匹配"在数据上分不开, 而前者是要人去补配置的。
        telemetry.log_event("flywheel_librarian_not_configured", project_id=pid)
        return []

    started = time.monotonic()
    read_t = float(config.LIBRARIAN_TIMEOUT_SEC)
    try:
        resp = requests.post(
            f"{config.LIBRARIAN_URL.rstrip('/')}/librarian",
            headers={"X-Librarian-Key": config.LIBRARIAN_API_KEY},
            json=brief,
            timeout=(min(_CONNECT_TIMEOUT_CAP_SEC, read_t), read_t),
        )
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        # 超时 / 网络 / 4xx / 5xx / 解析全吞 —— 飞轮是增强项不是前置依赖,
        # 失败就当没有, 用 owner 自有正例照常写。mask_secrets 防 URL/key 入日志。
        timed_out = isinstance(exc, requests.Timeout)
        st["state"] = BORROW_TIMEOUT if timed_out else BORROW_ERROR
        st["err"] = _err_code(exc)
        st["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        st["detail"] = mask_secrets(str(exc))[:300]
        telemetry.log_event(
            "flywheel_librarian_unavailable",
            project_id=pid,
            state=st["state"],
            elapsed_ms=st["elapsed_ms"],
            error=st["detail"],
        )
        return []

    st["elapsed_ms"] = int((time.monotonic() - started) * 1000)

    # ⚠️ 200 但结构不对**不是** empty。契约(模块 docstring)写着空库也要回
    # {"selected": []}, 所以拿不到那个 list 就是故障: 馆员换了契约、回了错误页、
    # 或者中转站塞了别的东西。而 empty 恰恰是"不需要任何人管"的那一类结局 ——
    # 把故障归进去, 它就永远没人看了, 这正是 AW-05 要治的病
    # (codex review P2)。
    if not isinstance(payload, dict):
        bad = f"响应体不是 JSON 对象, 是 {type(payload).__name__}"
    elif "selected" not in payload:
        bad = (f"响应体里没有 selected 键(实际键: {sorted(payload)[:6]})"
               " —— 契约要求空库也回 []")
    elif not isinstance(payload["selected"], list):
        bad = f"selected 不是 list, 是 {type(payload['selected']).__name__}"
    else:
        bad = ""

    if bad:
        st["state"] = BORROW_ERROR
        st["err"] = BORROW_ERR_BAD_PAYLOAD
        st["detail"] = mask_secrets(f"馆员回了 200 但{bad}")[:300]
        telemetry.log_event(
            "flywheel_librarian_bad_payload",
            project_id=pid, state=st["state"],
            elapsed_ms=st["elapsed_ms"], error=st["detail"],
        )
        return []

    # ⚠️ 200 + selected=[] + status=degraded/error **不是** empty。馆员的契约(TV-06)在
    # 响应里带 status: ok / no_match / degraded(LLM 或内部失败, 已降级回空) / error(应用层
    # 崩溃)。前两个是结论, 后两个是故障 —— 一个配错的 FLYWHEEL_LIBRARIAN_MODEL、中转站
    # 断了、cache_control 被拒, 馆员都回 200 + []。不看 status 的话这些全部变成 "empty",
    # 写手听到的是"这个项目没有可借的经验", TV 的通道 2 交通灯(降级不写缓存行)则会把
    # 锅甩给 autowriter(TV 2026-10-08 审计 B-04)。
    # P4 (TV D-116): 馆员这次下发的闸二已验证规律。只有 brief 带了 explore 的消费方才会拿到; 老馆员没有这个键 → []。
    # 2026-11-02 外部审计 11-02 F13: 在看 status 之前读。TV 先算规律、后选卡, status=degraded(选卡那一步失败)时规律照样
    # 回来(TV 那边的注释: 写作台不该因为没有卡就连规律一起丢)。以前 degraded 在这之前就 return [], 规律丢了, 可这一批
    # 照样按 patterns 臂记 —— 对照组里混进了没看到规律的批次。卡照旧是空的、结局照旧是 error, 只是规律不丢。
    pats = payload.get("patterns")
    st["patterns"] = [p for p in pats if isinstance(p, dict)] if isinstance(pats, list) else []
    # 2026-11-30(TV D-189): 这个品牌在不在 TV 的外部参考书架上。和选卡成不成无关(TV 选卡崩了也照说), 所以和规律一样在看
    # status 之前读。只认三个词, 别的(老 TV 没有这个键、值不认得)都当没说 —— 下游就不补那句话, 和以前一样。
    shelf = payload.get("external_shelf")
    if shelf in EXTERNAL_SHELF_STATES:
        st["external_shelf"] = shelf

    tv_status = payload.get("status")
    if isinstance(tv_status, str) and tv_status in ("degraded", "error"):
        st["state"] = BORROW_ERROR
        st["err"] = BORROW_ERR_TV_DEGRADED if tv_status == "degraded" else BORROW_ERR_TV_ERROR
        st["detail"] = (f"馆员回了 200 但 status={tv_status}: TV 侧选卡失败(模型 / 中转站 / 库), "
                        "不是这次没匹配上")
        telemetry.log_event(
            "flywheel_librarian_degraded",
            project_id=pid, state=st["state"], tv_status=tv_status,
            elapsed_ms=st["elapsed_ms"], patterns=len(st["patterns"]),
        )
        return []

    lessons = payload["selected"]
    st["count"] = len(lessons)
    st["state"] = BORROW_BORROWED if lessons else BORROW_EMPTY
    telemetry.log_event(
        "flywheel_librarian_result",
        project_id=pid, state=st["state"],
        count=st["count"], elapsed_ms=st["elapsed_ms"],
    )
    return lessons
