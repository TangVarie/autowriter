"""/health 要当场看得见被截短或占位的 DESKCORE_KEYS 条目(2026-11-04 写手连不上那次)。"""

import json

from deskcore import identity

UID = "00000000-0000-4000-8000-000000000001"


def _set(monkeypatch, keys: dict) -> None:
    monkeypatch.delenv("DESKCORE_API_KEY", raising=False)
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps(keys, ensure_ascii=False))


def test_full_keys_are_ok(monkeypatch):
    _set(monkeypatch, {"k-a-0123456789abcdefABCDEF": {"user_id": UID, "name": "A"},
                       "k-b-0123456789abcdefABCDEF": {"user_id": UID, "name": "B"}})
    ok, note = identity.auth_health()
    assert ok, note
    assert note == "2 key(s)"


def test_elided_keys_turn_health_red_by_position_only(monkeypatch):
    _set(monkeypatch, {"k-demo-…": {"user_id": UID, "name": "Demo"},
                       "k-b-...": {"user_id": UID, "name": "B"},
                       "k-c-0123456789abcdefABCDEF": {"user_id": UID, "name": "C"},
                       "k-d with space": {"user_id": UID, "name": "D"}})
    ok, note = identity.auth_health()
    assert not ok
    assert "[1, 2, 4]" in note
    # /health 不带鉴权: 不回显 key 本身, 也不回显名字
    for leaked in ("k-demo", "k-b-", "Demo", "k-d with"):
        assert leaked not in note


def test_elided_key_never_authenticates(monkeypatch):
    _set(monkeypatch, {"k-demo-…": {"user_id": UID, "name": "Demo"}})
    try:
        identity.resolve("k-demo-fullvalue0123456789")
    except identity.AuthError:
        pass
    else:  # pragma: no cover
        raise AssertionError("a full key must not match an elided entry")


# ── 单钥匙模式(只配 DESKCORE_API_KEY): 比对走 hmac.compare_digest, 含非 ASCII 的输入照样 401、不抛 TypeError ──
SINGLE = "k-single-0123456789abcdefABCDEF"


def _set_single(monkeypatch, single: str = SINGLE) -> None:
    monkeypatch.delenv("DESKCORE_KEYS", raising=False)
    monkeypatch.delenv("DESKCORE_ALLOW_ANONYMOUS", raising=False)
    monkeypatch.setenv("DESKCORE_API_KEY", single)
    monkeypatch.setenv("DESKCORE_DEFAULT_USER_ID", UID)


def _rejected(provided: str) -> identity.AuthError:
    try:
        identity.resolve(provided)
    except identity.AuthError as exc:
        return exc
    raise AssertionError("expected AuthError")  # pragma: no cover


def test_single_key_exact_and_trimmed_pass(monkeypatch):
    _set_single(monkeypatch)
    for provided in (SINGLE, f"  {SINGLE}\t", f"\u00a0{SINGLE}\u3000"):
        caller = identity.resolve(provided)
        assert caller.user_id == UID and caller.authenticated


def test_single_key_off_by_one_is_rejected(monkeypatch):
    _set_single(monkeypatch)
    for provided in (SINGLE[:-1] + "G", SINGLE[:-1], SINGLE + "0", f"Bearer {SINGLE}"):
        exc = _rejected(provided)
        assert exc.reason.startswith("invalid")


def test_single_key_non_ascii_input_rejected_without_typeerror(monkeypatch):
    _set_single(monkeypatch)
    for provided in (SINGLE + "…", "钥匙" + SINGLE, SINGLE[:-1] + "é"):
        exc = _rejected(provided)
        assert exc.reason.startswith("invalid")


def test_single_key_non_ascii_configured_key_still_matches_itself(monkeypatch):
    # 配置里那把本身带非 ASCII(配错了也一样): 原样发过来照旧对上, 别的照旧 401, 都不抛 TypeError
    configured = SINGLE + "…"
    _set_single(monkeypatch, configured)
    assert identity.resolve(configured).user_id == UID
    assert _rejected(SINGLE).reason.startswith("invalid")
