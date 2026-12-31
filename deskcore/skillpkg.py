"""deskcore/skillpkg.py — 从写作台下载 skill 包: 一条签了名、会过期的链接 (``GET /v/{令牌}``, docs/deskcore.md §3.67)。

为什么在这里: 写手的 skill 原来从 GitHub 上的本仓装 (skillcheck.UPDATE_URL)。本仓转成私有以后那个地址打不开,
而 WorkBuddy 自己的说明里, 自己做的技能包只有一条路: 「添加技能」→「上传技能」选本地的包 (对话里装只装技能市场的)。
写作台的地址写手连得上, 包又是随部署走的那一份, 所以下到的永远和服务端核的版本是同一版。

**不是谁都能下。** SKILL.md 的头上列着真的客户名, 正文是自己的做法: 固定地址不要钥匙就能下的话, 仓转了私有也等于没转。
链接由升级提醒当场生成 (那次调用带着写手钥匙), 写手在浏览器里点开不用再带钥匙, ``VALID_DAYS`` 天后失效。走的是排好版的
页面那一种免钥匙的形状 (``/v/<一段>``), 免钥匙的地址没有多出来; 令牌和那几种分得开: 版本号、签名垫的标签、长度都不同。
"""

from __future__ import annotations

import base64
import hmac
import io
import os
import time
import zipfile
from pathlib import Path

from . import viewpage

NAME = "bywood-writing-desk"
SKILL_FILE = Path(__file__).resolve().parent.parent / "skills" / NAME / "SKILL.md"
VALID_DAYS = 7
TOKEN_VERSION = 5                       # viewpage 用了 1~4
_SIG_LABEL = b"deskcore.skillpkg.token.v1"
_TOKEN_SIZE = 1 + 4 + viewpage.SIG_BYTES


def make_token(expires_at: int, key: bytes) -> str:
    """到期时间 (unix 秒) → 令牌。时间装不下、钥匙太短都抛 ValueError。"""
    exp = int(expires_at)
    if not 0 < exp < 2 ** 32:
        raise ValueError("expiry out of range")
    if not isinstance(key, (bytes, bytearray)) or len(key) < 16:
        raise ValueError("signing key too short")
    payload = bytes([TOKEN_VERSION]) + exp.to_bytes(4, "big")
    return base64.urlsafe_b64encode(payload + viewpage._sign(payload, bytes(key), _SIG_LABEL)).rstrip(b"=").decode("ascii")


def token_ok(token, key: bytes | None, now: float) -> bool:
    """是不是一条还能用的下载链接; 形状不对、被改过、过期、别的页面的令牌、钥匙不对都是 False (不分原因)。"""
    if not key or not isinstance(token, str) or len(token) > 64 or not viewpage._TOKEN_RE.fullmatch(token):
        return False
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except (ValueError, TypeError):
        return False
    if len(raw) != _TOKEN_SIZE or base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != token:
        return False
    payload, sig = raw[:-viewpage.SIG_BYTES], raw[-viewpage.SIG_BYTES:]
    return (hmac.compare_digest(sig, viewpage._sign(payload, bytes(key), _SIG_LABEL))
            and payload[0] == TOKEN_VERSION and int.from_bytes(payload[1:5], "big") > now)


def link(env=None, *, now: float | None = None) -> str | None:
    """现在就能点的下载地址; 发不了是 None (``DESKCORE_VIEW_PAGE=0``、没有能用的秘密、对外地址定不下来)。
    到期时间取整点, 同一次回包里出现两遍的是同一条。⚠️ 不要记日志、不要落库。"""
    env = os.environ if env is None else env
    key, base = viewpage.signing_key(env), viewpage.public_base(env)
    if not key or not base:
        return None
    hour = int(time.time() if now is None else now) // 3600 + 1
    return f"{base}/v/{make_token(hour * 3600 + VALID_DAYS * 86400, key)}"


def build() -> bytes:
    """包里只有 ``bywood-writing-desk/SKILL.md``。现读现打 (约 48 KB, 几毫秒); 读不到是部署坏了, 直接抛。"""
    entry = zipfile.ZipInfo(f"{NAME}/SKILL.md", date_time=(2026, 1, 1, 0, 0, 0))
    entry.compress_type = zipfile.ZIP_DEFLATED
    entry.external_attr = 0o644 << 16
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(entry, SKILL_FILE.read_bytes())
    return buf.getvalue()
