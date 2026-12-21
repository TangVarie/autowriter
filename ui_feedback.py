"""⚠️ 只给已退役的根目录 Streamlit 界面（app.py）和 memory.py 里的 Streamlit 渲染函数用（12-21 标记）。
memory.py 顶层 import 本文件，所以写作台进程会加载它，但 deskcore 的代码路径不调用这里的函数；
写作台的提示和反馈做在 deskcore/。见仓根 AGENTS.md。

写作台 UI 反馈分流（D-228）。

把「一次性的成功提示」「跨 rerun 仍要保留的告警」「可撤销的上一步操作」
拆成三个纯状态机，全部只改传入的 mapping（通常是 ``st.session_state``）：

  - toast：排队给下一次页面/片段重跑开头统一 ``drain_toasts`` 播放，保留最新 2 条。
  - notice：按 scope 长期保留，直到用户点「知道了」或后续成功清掉；
    错误/告警文本出栈前统一过 ``logger_utils.mask_secrets``。
  - undo：按 scope 记上一步可撤销载荷，默认 30 秒过期后静默消失。

本模块不 import streamlit，也不依赖运行中的 Streamlit 上下文；没传 ``state``
时退回进程内字典，方便单测直接 import。渲染只提供纯 HTML 片段，不执行 IO。
"""

from __future__ import annotations

import html as _html
import time
from typing import Any, MutableMapping, Optional

import logger_utils

TOASTS_KEY = "_aw_ui_toasts"
NOTICES_KEY = "_aw_ui_notices"
UNDOS_KEY = "_aw_ui_undos"
TOAST_LIMIT = 2
UNDO_TTL_SEC = 30.0
NOTICE_KINDS = ("error", "warning", "info", "success")

_FALLBACK_STATE: dict[str, Any] = {}


def _resolve_state(state: Optional[MutableMapping[str, Any]]) -> MutableMapping[str, Any]:
    return state if state is not None else _FALLBACK_STATE


def _mask(value: Any) -> str:
    text = "" if value is None else str(value)
    try:
        masked = logger_utils.mask_secrets(text)
    except Exception:
        return text
    return masked if isinstance(masked, str) else text


def _now() -> float:
    return time.time()


# ── toast ──────────────────────────────────────────────────────────────────

def queue_toast(text: Any, icon: str = "✅", state: Optional[MutableMapping[str, Any]] = None) -> None:
    """把一条一次性提示排进队列；只保留最新 ``TOAST_LIMIT`` 条。"""
    s = _resolve_state(state)
    try:
        queue = list(s.get(TOASTS_KEY) or [])
    except Exception:
        queue = []
    queue.append({"text": _mask(text), "icon": str(icon or "✅")})
    s[TOASTS_KEY] = queue[-TOAST_LIMIT:]


def drain_toasts(st_mod: Any, state: Optional[MutableMapping[str, Any]] = None) -> list[dict]:
    """播放并清空队列中的 toast；单条播放失败不影响其余提示。"""
    s = _resolve_state(state)
    try:
        queue = list(s.pop(TOASTS_KEY, []) or [])
    except Exception:
        try:
            queue = list(s.get(TOASTS_KEY) or [])
            s[TOASTS_KEY] = []
        except Exception:
            queue = []
    emitted: list[dict] = []
    for item in queue:
        if not isinstance(item, dict):
            continue
        text = _mask(item.get("text"))
        icon = str(item.get("icon") or "✅")
        if not text:
            continue
        try:
            try:
                st_mod.toast(text, icon=icon)
            except TypeError:
                st_mod.toast(text)
        except Exception:
            continue
        emitted.append({"text": text, "icon": icon})
    return emitted


# ── persistent notice ──────────────────────────────────────────────────────

def push_notice(
    scope: str,
    kind: str,
    text: Any,
    *,
    action_key: str = "",
    state: Optional[MutableMapping[str, Any]] = None,
) -> dict:
    """写入/覆盖指定 scope 的持久提示，文本统一脱敏。"""
    s = _resolve_state(state)
    scope_key = str(scope or "global")
    notice_kind = kind if kind in NOTICE_KINDS else "info"
    notice = {
        "scope": scope_key,
        "kind": notice_kind,
        "text": _mask(text),
        "action_key": str(action_key or ""),
    }
    try:
        notices = dict(s.get(NOTICES_KEY) or {})
    except Exception:
        notices = {}
    notices[scope_key] = notice
    s[NOTICES_KEY] = notices
    return dict(notice)


def pop_notice(scope: str, state: Optional[MutableMapping[str, Any]] = None) -> Optional[dict]:
    s = _resolve_state(state)
    scope_key = str(scope or "global")
    try:
        notices = dict(s.get(NOTICES_KEY) or {})
    except Exception:
        return None
    notice = notices.pop(scope_key, None)
    s[NOTICES_KEY] = notices
    return dict(notice) if isinstance(notice, dict) else None


def get_notice(scope: str, state: Optional[MutableMapping[str, Any]] = None) -> Optional[dict]:
    s = _resolve_state(state)
    scope_key = str(scope or "global")
    try:
        notices = s.get(NOTICES_KEY) or {}
        notice = notices.get(scope_key)
    except Exception:
        return None
    return dict(notice) if isinstance(notice, dict) else None


# ── undo ───────────────────────────────────────────────────────────────────

def set_undo(scope: str, payload: Any, state: Optional[MutableMapping[str, Any]] = None) -> None:
    s = _resolve_state(state)
    scope_key = str(scope or "global")
    try:
        undos = dict(s.get(UNDOS_KEY) or {})
    except Exception:
        undos = {}
    undos[scope_key] = {"payload": payload, "ts": _now()}
    s[UNDOS_KEY] = undos


def get_undo(
    scope: str,
    ttl_sec: float = UNDO_TTL_SEC,
    state: Optional[MutableMapping[str, Any]] = None,
) -> Any:
    """读取未过期的撤销载荷；过期即静默移除并返回 None（不消费有效项）。"""
    s = _resolve_state(state)
    scope_key = str(scope or "global")
    try:
        undos = dict(s.get(UNDOS_KEY) or {})
    except Exception:
        return None
    entry = undos.get(scope_key)
    if not isinstance(entry, dict):
        return None
    try:
        ts = float(entry.get("ts") or 0.0)
        ttl = float(ttl_sec)
    except (TypeError, ValueError):
        undos.pop(scope_key, None)
        s[UNDOS_KEY] = undos
        return None
    if ttl <= 0 or (_now() - ts) >= ttl:
        undos.pop(scope_key, None)
        s[UNDOS_KEY] = undos
        return None
    return entry.get("payload")


def clear_undo(scope: str, state: Optional[MutableMapping[str, Any]] = None) -> None:
    s = _resolve_state(state)
    scope_key = str(scope or "global")
    try:
        undos = dict(s.get(UNDOS_KEY) or {})
    except Exception:
        return
    undos.pop(scope_key, None)
    s[UNDOS_KEY] = undos


# ── pure HTML fragments (hard-edge Studio, no inline styles) ───────────────

def inline_note_html(notice: Any) -> str:
    if not isinstance(notice, dict):
        return ""
    kind = notice.get("kind") if notice.get("kind") in NOTICE_KINDS else "info"
    text = _html.escape(_mask(notice.get("text")), quote=True).replace("\n", "<br>")
    return f"<div class='aw-inline-note aw-note-{kind}' role='status'>{text}</div>"


def undo_bar_html(text: Any, *, hint: str = "30 秒内可撤销") -> str:
    safe_text = _html.escape(str(_mask(text) or ""), quote=True).replace("\n", "<br>")
    safe_hint = _html.escape(str(hint or ""), quote=True)
    return (
        "<div class='aw-undo-bar' role='status'>"
        f"<span class='aw-undo-text'>{safe_text}</span>"
        f"<span class='aw-undo-hint'>{safe_hint}</span>"
        "</div>"
    )
