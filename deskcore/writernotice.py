"""deskcore/writernotice.py — 写作台全员更新通知(覆盖写稿与评论写手, D-208 / W-76)。

为什么有这一块:
  · ``skillcheck``(skill_update) 只在写手拿着旧版 skill 时触发, 新版 WorkBuddy 和 DSH 插件都看不到;
  · ``ownernotice`` 是推给负责人的飞书群, 不是给写手的;
  · 写作台上线重要改动(比如多写手团队层 / 个人层隔离上线切完钥匙后), 要触达【所有】写手 —— 包括只调
    ``comments_for`` 写评论、不调 ``open_project`` 的写手。

配置(可选环境变量, 遵循 D-153 不加必填变量; 未配或为空 = 关闭, 零影响):

  DESKCORE_WRITER_NOTICE='{"id": "w76-2026-12-10",
                           "message": "写作台已升级为「团队层 + 个人层」隔离……",
                           "expires_at": "2026-12-20T00:00:00+08:00",
                           "audience": "all"}'

  · ``id``(必填): 通知唯一编号(改一次 id = 新通知, 写手会再收到一次);
  · ``message``(必填): 给写手看的原文(截断保护上限 MAX_MESSAGE_CHARS 字);
  · ``expires_at``(可选): ISO 时间戳(带时区; 没带时区按 UTC 算), 过期后自动停播;
  · ``audience``(可选): ``"all"``(默认, 写稿 + 评论)、``"posts"``(仅 open_project / list_projects)、
    ``"comments"``(仅 comments_for);
  · ``repeat_hours``(可选): 同一写手间隔多少小时可再次提示; 默认 0 = 同一进程生命周期内每条 id 只提示一次
    (含 SAME_TURN_GRACE_SEC 秒内的同轮入口联动宽限: 先调 list_projects 再紧接着 open_project 时两边都能带上,
    免得模型只看第二个工具结果而漏念)。

⚠️ 任何配置写错(坏 JSON、缺字段、坏时间)都**绝不抛错**, 只记一次日志并在 /health 里标明 status=bad_config ——
   可选公告不能拖垮写稿和写评论。/health 不鉴权, 只回 enabled / status / id(不回 message 正文)。
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from datetime import datetime, timezone
from typing import Mapping

logger = logging.getLogger("deskcore.writernotice")

ENV_VAR = "DESKCORE_WRITER_NOTICE"
MAX_MESSAGE_CHARS = 1200
MAX_ID_CHARS = 80
VALID_AUDIENCES = frozenset({"all", "posts", "comments"})
# 同一写手刚在 list_projects 拿到通知、几秒后紧接着调 open_project(同一开场轮)时, 允许也带一次,
# 过了这段宽限后才按 repeat_hours(默认进程内只播一次)静默。
SAME_TURN_GRACE_SEC = 60.0

NOTICE_ACTION = (
    "把 message 原样放进本次回复的开头转告用户（放项目名之后、其他提醒之前；写评论没有项目名就放开头），"
    "同一条通知在本次对话里只放一次，不要改写要点；然后照常继续用户要做的事。"
)

_lock = threading.Lock()
# (notice_id, writer_key) -> (first_shown_ts, last_shown_ts)
_shown: dict[tuple[str, str], tuple[float, float]] = {}
_warned_raw: str | None = None


def _parse_iso(raw) -> float | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("expires_at must be a string")
    if not raw.strip():
        return None
    s = raw.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _parse_config(env: Mapping[str, str] | None = None) -> tuple[dict | None, str]:
    """解析环境变量。回 ``(配置字典或 None, 状态码)``。绝不抛错。"""
    global _warned_raw
    source = os.environ if env is None else env
    raw = (source.get(ENV_VAR) or "").strip()
    if not raw:
        return None, "off"
    try:
        parsed = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        if env is None and _warned_raw != raw:
            _warned_raw = raw
            logger.warning("%s 不是合法 JSON(%s), 写作台全员通知已跳过", ENV_VAR, type(exc).__name__)
        return None, "bad_config"
    if not isinstance(parsed, dict):
        return None, "bad_config"
    raw_id = parsed.get("id")
    raw_msg = parsed.get("message")
    if not isinstance(raw_id, str) or not isinstance(raw_msg, str):
        return None, "bad_config"
    nid = raw_id.strip()[:MAX_ID_CHARS]
    msg = raw_msg.strip()
    if not nid or not msg:
        return None, "bad_config"
    msg = msg[:MAX_MESSAGE_CHARS]
    raw_aud = parsed.get("audience")
    if raw_aud is not None and not isinstance(raw_aud, str):
        return None, "bad_config"
    audience = (raw_aud or "all").strip().lower()
    if audience not in VALID_AUDIENCES:
        return None, "bad_config"
    try:
        expires_ts = _parse_iso(parsed.get("expires_at"))
    except ValueError:
        return None, "bad_config"
    repeat_raw = parsed.get("repeat_hours", 0)
    if isinstance(repeat_raw, bool):
        return None, "bad_config"
    try:
        repeat_hours = float(0 if repeat_raw is None else repeat_raw)
        if not math.isfinite(repeat_hours) or repeat_hours < 0:
            return None, "bad_config"
    except (TypeError, ValueError):
        return None, "bad_config"
    return {
        "id": nid,
        "message": msg,
        "audience": audience,
        "expires_ts": expires_ts,
        "repeat_sec": repeat_hours * 3600.0,
    }, "active"


def _audience_matches(audience: str, entry: str) -> bool:
    if audience == "all":
        return True
    if audience == "comments":
        return entry == "comments_for"
    if audience == "posts":
        return entry in ("open_project", "list_projects")
    return False


def for_entry(entry: str, *, writer_key: str | None = None,
              now: float | None = None, env: Mapping[str, str] | None = None) -> dict | None:
    """入口工具(open_project / comments_for / list_projects)调: 该播通知就回 dict, 否则 None。

    ``writer_key`` 优先用钥匙短指纹(key_fp), 没配时用 user_id, 都空时用 "anonymous"。
    """
    cfg, st = _parse_config(env)
    if cfg is None or st != "active":
        return None
    if not _audience_matches(cfg["audience"], entry):
        return None
    ts = time.time() if now is None else float(now)
    if cfg["expires_ts"] is not None and ts >= cfg["expires_ts"]:
        return None

    wkey = str(writer_key or "anonymous").strip() or "anonymous"
    k = (cfg["id"], wkey)
    with _lock:
        # 清理不再是当前 id 的旧记录, 避免内存积累
        stale = [key for key in _shown if key[0] != cfg["id"]]
        for key in stale:
            _shown.pop(key, None)
        rec = _shown.get(k)
        if rec is None:
            _shown[k] = (ts, ts)
        else:
            first_ts, last_ts = rec
            within_grace = (ts - first_ts) <= SAME_TURN_GRACE_SEC
            repeat_due = cfg["repeat_sec"] > 0 and (ts - last_ts) >= cfg["repeat_sec"]
            if within_grace:
                _shown[k] = (first_ts, ts)
            elif repeat_due:
                _shown[k] = (ts, ts)
            else:
                return None

    return {
        "id": cfg["id"],
        "message": cfg["message"],
        "action": NOTICE_ACTION,
    }


def status(*, now: float | None = None, env: Mapping[str, str] | None = None) -> dict:
    """给 /health 用: 只有开关状态、通知 id 和受众, 绝不回显正文。"""
    cfg, st = _parse_config(env)
    if cfg is None:
        return {"enabled": False, "status": st}
    ts = time.time() if now is None else float(now)
    if cfg["expires_ts"] is not None and ts >= cfg["expires_ts"]:
        return {"enabled": False, "status": "expired", "id": cfg["id"]}
    return {"enabled": True, "status": "active", "id": cfg["id"], "audience": cfg["audience"]}


def reset() -> None:
    """测试用。"""
    global _warned_raw
    with _lock:
        _shown.clear()
        _warned_raw = None
