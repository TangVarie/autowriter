"""deskcore/viewpage.py — 一批稿子排好版的页面(2026-11-12)。

写手那边要的是一张排好版的页面: 一篇一行, 左边笔记(小标签、【标题】、分好段的正文、话题单独一行), 右边这篇的评论。
让写手的模型每次自己写 HTML 太慢; 版式又是每批都一样的东西 —— 所以页面由服务端拿已经存下的稿子拼, 回包里带一个链接
(``GET /v/{令牌}``, deskcore/app.py), 写手那边的模型一个字不用多写。改稿重存之后刷新页面, 看到的就是现在那一版。
一次交付分几组存的(一次最多存 10 篇), 后一组拿到的链接把前面几组一起带上, 一页上连着编号(core._view_session_batches)。

这个模块是纯函数, 不连库、不联网(同 delivery.py / isolation.py):

  · 令牌: 不落库, 自己带着 1~4 个 batch 的 id 和到期时间, HMAC-SHA256 签名(截到 16 字节), 有版本号。验签是常数时间比较。
    签名用的钥匙: 配了 ``DESKCORE_VIEW_SECRET`` 用它, 没配就从服务本来就必须有的 ``SUPABASE_SERVICE_ROLE_KEY`` 派生
    (HMAC-SHA256 + 固定标签; 派生是单向的, 令牌里看不出原来那把)。选它不选 ``DESKCORE_KEYS``: 后者每加减一个写手就变,
    发出去的链接会跟着全部失效。⚠️ 轮换 service_role 的那一次, 没到期的链接也一起失效(写手再存一次就有新的)。
  · 对外的地址: ``DESKCORE_PUBLIC_URL`` → ``https://`` + ``RAILWAY_PUBLIC_DOMAIN`` → 这次请求自己的地址(https 或本机,
    Host 过了 app 的白名单, 由 app.py 判好放进 ``REQUEST_BASE``) → 都没有就不发链接。
  · 总开关: ``DESKCORE_VIEW_PAGE=0`` —— 不发链接, 已经发出去的也打不开。
  · ``render``: 一份自带样式的 HTML。库里来的每一个字都转义; 样式和那一小段复制用的脚本都内联、带这次响应的 nonce;
    不向任何外部地址发请求; 不开 JavaScript 也能看(只是没有复制按钮)。

⚠️ 令牌和整条链接**不进日志、不进任何一张表**: 拿到链接就能看那一批稿子, 它和钥匙是一类东西。要留痕只留「发没发」和
batch id 的前 8 位。平台自己的访问日志会记请求路径, 那一层这里管不到(见 docs/deskcore.md §3.29)。

2026-12-02 同一条路由上多一种页面: 「本项目的规定」(项目级, 只读; 文件后半「本项目的规定」那一段, docs/deskcore.md §3.46)。
它的令牌带的是一个项目的 id, 和按批的令牌是两种, 互相冒充不了; 钥匙、对外地址、总开关、响应头都是上面这一套。
2026-12-10 规定页多一种令牌(v4, 带发链接那把钥匙的指纹): 写手能在页面上停用 / 恢复自己能改的本项目规则(docs/deskcore.md
§3.50)。只有 v4 的页面有表单, 也只有它的响应头是 ``form-action 'self'``; v2 / v3 的页面和响应头一个字不变。
"""

from __future__ import annotations

import base64
import contextvars
import hashlib
import hmac
import html
import os
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import validator

from . import delivery

# ══════════════════════════════════════════════════════════════════════
# 开关、钥匙、对外地址
# ══════════════════════════════════════════════════════════════════════

VALID_DAYS = 14                 # 链接的有效期(只这一处)
MAX_BATCHES = 4                 # 一个链接最多带几个 batch(改稿挂的旧 batch + 这次新建的 + 同一次交付里前面几组存的)
MAX_POSTS = 200                 # 一页最多排几篇: 一次存最多 10 篇, 一次交付两三组二三十篇, 这只是不让一页无限长
TOKEN_VERSION = 1
SIG_BYTES = 16
MIN_SECRET_CHARS = 16

SWITCH_ENV = "DESKCORE_VIEW_PAGE"
SECRET_ENV = "DESKCORE_VIEW_SECRET"
PUBLIC_URL_ENV = "DESKCORE_PUBLIC_URL"
RAILWAY_DOMAIN_ENV = "RAILWAY_PUBLIC_DOMAIN"

_KEY_LABEL = b"deskcore.viewpage.key.v1"
_SIG_LABEL = b"deskcore.viewpage.token.v1"
_HOST = r"(?:[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|\[[0-9A-Fa-f:]{2,39}\])(?::\d{1,5})?"
_HOST_RE = re.compile(_HOST)
_BASE_RE = re.compile(rf"(https?)://({_HOST})((?:/[A-Za-z0-9._~-]+)*)/?")
_LOCAL_NAMES = ("localhost", "127.0.0.1", "[::1]")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]+")
_TOKEN_SIZES = {1 + 4 + 16 * n + SIG_BYTES for n in range(1, MAX_BATCHES + 1)}
_TOKEN_MAX_CHARS = (max(_TOKEN_SIZES) * 4 + 2) // 3

# 这次请求自己的地址(``https://host`` 或本机的 ``http://localhost:端口``), app.py 的中间件判好了放进来; 不可信 / 不在
# 请求里是 None。工具在线程池里跑, starlette 会把 contextvars 一并带过去(同 app._caller)。
REQUEST_BASE: contextvars.ContextVar[str | None] = contextvars.ContextVar("deskcore_view_request_base", default=None)

# 回包里那一句(写手那边原样带给用户): score_drafts 把它放进 view.note, 有交付稿时接在 delivery.text 的最后一行
# (core._attach_view)。⚠️ 改写法要连 tvlink._VIEW_NOTE_RE 一起改: tv-sync 靠它认出这一行不是稿子(tests/test_view_reply.py 钉着)。
NOTE = "排好版的页面(逐篇可复制, 改稿后刷新就是最新): {url}"

_BEIJING = timezone(timedelta(hours=8))


def host_is_local(host: str) -> bool:
    """Host 头是不是本机(localhost / 127.0.0.1 / [::1], 带不带端口都算)。"""
    h = (host or "").strip().lower()
    name = h[:h.index("]") + 1] if h.startswith("[") and "]" in h else h.rsplit(":", 1)[0] if ":" in h else h
    return name in _LOCAL_NAMES


def request_base(scheme: str, host: str, forwarded_proto: str = "") -> str | None:
    """一次请求自己的地址能不能拿来拼链接: https(直连, 或者前面的代理说是 https)或者本机才行, Host 得是个正常的主机名。
    Host 在不在 app 的白名单里由调用方先判。回 ``https://host`` / ``http://localhost:端口`` / None。"""
    host = (host or "").strip()
    if not _HOST_RE.fullmatch(host):
        return None
    proto = (forwarded_proto or "").split(",")[0].strip().lower() or (scheme or "").lower()
    if proto == "https" or (scheme or "").lower() == "https":
        return f"https://{host}"
    if host_is_local(host):
        return f"http://{host}"
    return None


def _server_secret() -> str:
    """服务本来就必须有的那把(service_role), 同 app.py / db.py 读它的口径。读不到是空串。"""
    try:
        import config
        return getattr(config, "SUPABASE_SERVICE_ROLE_KEY", "") or ""
    except Exception:  # noqa: BLE001
        return ""


def _switched_off(env) -> bool:
    return str(env.get(SWITCH_ENV, "")).strip().lower() in ("0", "false", "off", "no")


def _key_and_why(env) -> tuple[bytes | None, str | None]:
    own = str(env.get(SECRET_ENV, "") or "").strip()
    if own:
        # 配了但太短: 不退回去用另一把(配了就是想用它), 直接算没法用, /health 上看得见
        return (derive_key(own), None) if len(own) >= MIN_SECRET_CHARS else (None, "secret_too_short")
    base = _server_secret()
    return (derive_key(base), None) if len(base) >= MIN_SECRET_CHARS else (None, "no_secret")


def _base_and_why(env) -> tuple[str | None, str | None]:
    configured = str(env.get(PUBLIC_URL_ENV, "") or "").strip()
    if configured:
        m = _BASE_RE.fullmatch(configured)
        if not m or (m.group(1) != "https" and not host_is_local(m.group(2))):
            return None, "bad_public_url"           # 配了但不是 https://主机(本机才许 http): 不猜, 不发
        return f"{m.group(1)}://{m.group(2)}{m.group(3)}", None
    domain = str(env.get(RAILWAY_DOMAIN_ENV, "") or "").strip()
    if domain and _HOST_RE.fullmatch(domain):
        return f"https://{domain}", None
    here = REQUEST_BASE.get()
    return (here, None) if here else (None, "no_public_url")


def derive_key(secret: str) -> bytes:
    """一把服务端的秘密 → 签令牌用的钥匙(HMAC-SHA256 + 固定标签)。"""
    return hmac.new(secret.encode("utf-8"), _KEY_LABEL, hashlib.sha256).digest()


def signing_key(env=None) -> bytes | None:
    """签 / 验令牌的钥匙; 总开关关了或者没有能用的秘密是 None。"""
    env = os.environ if env is None else env
    return None if _switched_off(env) else _key_and_why(env)[0]


def public_base(env=None) -> str | None:
    """链接的前半截(不带末尾的 /); 定不下来是 None。"""
    return _base_and_why(os.environ if env is None else env)[0]


def status(env=None) -> dict:
    """/health 回显的那一小块: 现在发不发得出链接; 发不出时一个固定的原因名。没有钥匙、没有地址。"""
    env = os.environ if env is None else env
    if _switched_off(env):
        return {"enabled": False, "reason": "switched_off"}
    for _value, why in (_key_and_why(env), _base_and_why(env)):
        if why:
            return {"enabled": False, "reason": why}
    return {"enabled": True}


# ══════════════════════════════════════════════════════════════════════
# 令牌
# ══════════════════════════════════════════════════════════════════════

def _sign(payload: bytes, key: bytes, label: bytes = _SIG_LABEL) -> bytes:
    return hmac.new(key, label + payload, hashlib.sha256).digest()[:SIG_BYTES]


def make_token(batch_ids, expires_at: int, key: bytes) -> str:
    """1~``MAX_BATCHES`` 个 batch id + 到期时间(unix 秒) → 令牌。id 不是 UUID、个数不对、时间装不下都抛 ValueError。"""
    ids = list(dict.fromkeys(str(uuid.UUID(str(b))) for b in batch_ids))
    if not 1 <= len(ids) <= MAX_BATCHES:
        raise ValueError(f"a view token carries 1..{MAX_BATCHES} batches, got {len(ids)}")
    exp = int(expires_at)
    if not 0 < exp < 2 ** 32:
        raise ValueError("expiry out of range")
    if not isinstance(key, (bytes, bytearray)) or len(key) < 16:
        raise ValueError("signing key too short")
    payload = bytes([TOKEN_VERSION]) + exp.to_bytes(4, "big") + b"".join(uuid.UUID(b).bytes for b in ids)
    return base64.urlsafe_b64encode(payload + _sign(payload, bytes(key))).rstrip(b"=").decode("ascii")


def open_token(token, key: bytes | None, now: float) -> tuple[list[str], int] | None:
    """令牌 → (batch id 列表, 到期时间); 形状不对、被改过、过期、太长、版本不认识、钥匙不对都是 None(不分原因)。"""
    if not key or not isinstance(token, str) or not 0 < len(token) <= _TOKEN_MAX_CHARS \
            or not _TOKEN_RE.fullmatch(token):
        return None
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except (ValueError, TypeError):
        return None
    # 同一串字节只认一种写法: base64 末尾多出来的那几位改了也解得开, 不认
    if len(raw) not in _TOKEN_SIZES or base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != token:
        return None
    payload, sig = raw[:-SIG_BYTES], raw[-SIG_BYTES:]
    if not hmac.compare_digest(sig, _sign(payload, bytes(key))):
        return None
    if payload[0] != TOKEN_VERSION:
        return None
    exp = int.from_bytes(payload[1:5], "big")
    if exp <= now:
        return None
    return [str(uuid.UUID(bytes=payload[i:i + 16])) for i in range(5, len(payload), 16)], exp


def read_token(token, key: bytes | None, now: float) -> list[str] | None:
    """令牌里的 batch id; 任何不对都是 None(见 open_token)。"""
    got = open_token(token, key, now)
    return None if got is None else got[0]


def mint(batch_ids, *, now: float | None = None, env=None) -> dict | None:
    """给这几个 batch 发一个页面链接: ``{"url", "expires", "note"}``; 发不了是 None(总开关关了、没有能用的秘密、
    对外地址定不下来、一个 batch 都没有、多于 ``MAX_BATCHES`` 个、id 不是 UUID)。

    ``expires`` 是北京时间的 ISO 时间; ``note`` 是给写手的那一句(带链接)。⚠️ 回来的 url / note 不要记日志、不要落库。"""
    env = os.environ if env is None else env
    key, base = signing_key(env), public_base(env)
    if not key or not base:
        return None
    import time
    exp = int(time.time() if now is None else now) + VALID_DAYS * 86400
    try:
        token = make_token(batch_ids or [], exp, key)
    except (ValueError, TypeError, AttributeError):
        return None
    url = f"{base}/v/{token}"
    return {"url": url, "expires": datetime.fromtimestamp(exp, _BEIJING).isoformat(timespec="seconds"),
            "note": NOTE.format(url=url)}


# ── 项目级的令牌(2026-12-02, 「本项目的规定」那一页用) ─────────────────────────────────────────────
# 带的是一个项目的 id, 不是 batch。和按批的令牌分得开靠两样, 都在签名管着的范围里: 版本号不同(1 / 2), 签名时垫的标签也不同
# —— 拿按批的令牌当项目的(或者反过来), 签名对不上; 光改版本号那一个字节, 签名也对不上。不靠长度分: 带一个 batch 的令牌和
# 它一样长(都是 37 字节)。有效期 RULES_VALID_DAYS 天, 不长于按批的那种: 这一页上是项目的全部规定, 比一批稿子更该早点过期;
# 过期了写手再问一句就有新的。
RULES_VALID_DAYS = 7
RULES_TOKEN_VERSION = 2
RULES_WRITER_TOKEN_VERSION = 3
_RULES_SIG_LABEL = b"deskcore.viewpage.rules-token.v1"
_RULES_WRITER_SIG_LABEL = b"deskcore.viewpage.rules-writer-token.v1"
_RULES_TOKEN_SIZE = 1 + 4 + 16 + SIG_BYTES
_RULES_WRITER_TOKEN_SIZE = 1 + 4 + 16 + 16 + 1 + SIG_BYTES
# v4(2026-12-10, 规定页上停用 / 恢复, docs/deskcore.md §3.50): v3 那几样 + 发链接那把钥匙的指纹(identity.key_fingerprint 的
# 16 位十六进制, 8 字节), **不带**管理员标记 —— 是不是团队规则管理员、叫什么、属哪个团队, 每次打开、每次点都按指纹去现在的
# DESKCORE_KEYS 里查(identity.caller_for_key_fp)。和 v2 / v3 / 按批的分得开: 版本号、签名垫的标签、长度(61 字节)都不同。
RULES_EDIT_TOKEN_VERSION = 4
KEY_FP_BYTES = 8
_RULES_EDIT_SIG_LABEL = b"deskcore.viewpage.rules-edit-token.v1"
_RULES_EDIT_TOKEN_SIZE = 1 + 4 + 16 + 16 + KEY_FP_BYTES + SIG_BYTES
_KEY_FP_RE = re.compile(r"[0-9a-f]{16}")
# 规定页上改规则的开关(2026-12-10): 默认开; 0 / false / no / off(不分大小写)关。关了只发 v3(只读)链接, 已经发出去的 v4
# 链接照样打得开, 但没有按钮、点了也不改(core.rules_page_edit 回 off)。不是必填的。
EDIT_SWITCH_ENV = "DESKCORE_RULES_PAGE_EDIT"
# 回包里那一句(my_rules 的 page.note)。开头和 NOTE 是同一个词: 这一行万一被连着稿子一起存回来、贴进飞书, 认 NOTE 的那段
# 正则(tvlink._VIEW_NOTE_RE)同样把它整行拿掉, 链接不进 versions、指纹、底稿(tests/test_rules_page.py 钉着)。
RULES_NOTE = "排好版的页面(这个项目现在的规定, 只读, 规定改了之后刷新就是最新): {url}"
# v4 链接那一句: 开头同上, 认页面链接的那段正则同样整行拿掉(tests/test_rules_page_edit.py 钉着)。括号里带一句别转发:
# 链接有效期内谁拿到谁就能按这位写手的权限停用、恢复规则, 也没法单独作废一条; 写手常在对话里第一眼就转, 看不到页面上那句。
# 括号里的字别超过正则留的 60 个字。
RULES_EDIT_NOTE = "排好版的页面(这个项目现在的规定; 本项目的规则可以在页面上停用、恢复; 链接能改你的规则, 别转给别人): {url}"


def edit_switched_off(env=None) -> bool:
    """规定页上改规则的开关(``DESKCORE_RULES_PAGE_EDIT``)关了没有: 0 / false / no / off 是关, 不设或别的值是开。"""
    env = os.environ if env is None else env
    return str(env.get(EDIT_SWITCH_ENV, "") or "").strip().lower() in ("0", "false", "no", "off")


def make_rules_token(project_id, expires_at: int, key: bytes) -> str:
    """一个项目的 id + 到期时间(unix 秒) → 项目级的令牌(v2)。id 不是 UUID、时间装不下、钥匙太短都抛 ValueError。"""
    pid = uuid.UUID(str(project_id))
    exp = int(expires_at)
    if not 0 < exp < 2 ** 32:
        raise ValueError("expiry out of range")
    if not isinstance(key, (bytes, bytearray)) or len(key) < 16:
        raise ValueError("signing key too short")
    payload = bytes([RULES_TOKEN_VERSION]) + exp.to_bytes(4, "big") + pid.bytes
    return base64.urlsafe_b64encode(payload + _sign(payload, bytes(key), _RULES_SIG_LABEL)).rstrip(b"=").decode("ascii")


def make_rules_writer_token(project_id, user_id, expires_at: int, key: bytes, *,
                            team_rule_admin: bool = False) -> str:
    """写手维度的项目规定页令牌(v3): 带着 project_id + viewer user_id + team_rule_admin 标记, HMAC-SHA256 签名防篡改。"""
    pid = uuid.UUID(str(project_id))
    uid = uuid.UUID(str(user_id))
    exp = int(expires_at)
    if not 0 < exp < 2 ** 32:
        raise ValueError("expiry out of range")
    if not isinstance(key, (bytes, bytearray)) or len(key) < 16:
        raise ValueError("signing key too short")
    flags = 1 if team_rule_admin else 0
    payload = bytes([RULES_WRITER_TOKEN_VERSION]) + exp.to_bytes(4, "big") + pid.bytes + uid.bytes + bytes([flags])
    return base64.urlsafe_b64encode(
        payload + _sign(payload, bytes(key), _RULES_WRITER_SIG_LABEL)
    ).rstrip(b"=").decode("ascii")


def make_rules_edit_token(project_id, user_id, key_fp: str, expires_at: int, key: bytes) -> str:
    """能在页面上停用 / 恢复的规定页令牌(v4): project_id + viewer user_id + 钥匙指纹(16 位小写十六进制) + 到期时间, 签名同
    v3(标签不同)。id 不是 UUID、指纹形状不对、时间装不下、钥匙太短都抛 ValueError。"""
    pid = uuid.UUID(str(project_id))
    uid = uuid.UUID(str(user_id))
    if not isinstance(key_fp, str) or not _KEY_FP_RE.fullmatch(key_fp):
        raise ValueError("key fingerprint must be 16 lowercase hex characters")
    exp = int(expires_at)
    if not 0 < exp < 2 ** 32:
        raise ValueError("expiry out of range")
    if not isinstance(key, (bytes, bytearray)) or len(key) < 16:
        raise ValueError("signing key too short")
    payload = (bytes([RULES_EDIT_TOKEN_VERSION]) + exp.to_bytes(4, "big") + pid.bytes + uid.bytes
               + bytes.fromhex(key_fp))
    return base64.urlsafe_b64encode(
        payload + _sign(payload, bytes(key), _RULES_EDIT_SIG_LABEL)
    ).rstrip(b"=").decode("ascii")


def open_rules_viewer_token(token, key: bytes | None, now: float) -> dict | None:
    """项目规定页令牌(v2 项目级、v3 写手级、v4 写手级且能改) → ``{"project_id", "expires_at", "viewer_user_id",
    "team_rule_admin", "key_fp", "version"}``; 形状不对、被改过、过期、不是规则页令牌、钥匙不对都是 None(不分原因)。
    ``key_fp`` 只有 v4 有(16 位十六进制), v2 / v3 是 None; v4 的 ``team_rule_admin`` 是 None(看现在的钥匙记录, 不看令牌)。"""
    if not key or not isinstance(token, str) or not 0 < len(token) <= _TOKEN_MAX_CHARS \
            or not _TOKEN_RE.fullmatch(token):
        return None
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except (ValueError, TypeError):
        return None
    if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != token:
        return None
    if len(raw) == _RULES_EDIT_TOKEN_SIZE:
        payload, sig = raw[:-SIG_BYTES], raw[-SIG_BYTES:]
        if not hmac.compare_digest(sig, _sign(payload, bytes(key), _RULES_EDIT_SIG_LABEL)):
            return None
        if payload[0] != RULES_EDIT_TOKEN_VERSION:
            return None
        exp = int.from_bytes(payload[1:5], "big")
        if exp <= now:
            return None
        return {
            "project_id": str(uuid.UUID(bytes=payload[5:21])),
            "expires_at": exp,
            "viewer_user_id": str(uuid.UUID(bytes=payload[21:37])),
            "team_rule_admin": None,
            "key_fp": payload[37:37 + KEY_FP_BYTES].hex(),
            "version": RULES_EDIT_TOKEN_VERSION,
        }
    if len(raw) == _RULES_WRITER_TOKEN_SIZE:
        payload, sig = raw[:-SIG_BYTES], raw[-SIG_BYTES:]
        if not hmac.compare_digest(sig, _sign(payload, bytes(key), _RULES_WRITER_SIG_LABEL)):
            return None
        if payload[0] != RULES_WRITER_TOKEN_VERSION or payload[37] not in (0, 1):
            return None
        exp = int.from_bytes(payload[1:5], "big")
        if exp <= now:
            return None
        return {
            "project_id": str(uuid.UUID(bytes=payload[5:21])),
            "expires_at": exp,
            "viewer_user_id": str(uuid.UUID(bytes=payload[21:37])),
            "team_rule_admin": bool(payload[37] & 1),
            "key_fp": None,
            "version": RULES_WRITER_TOKEN_VERSION,
        }
    if len(raw) == _RULES_TOKEN_SIZE:
        payload, sig = raw[:-SIG_BYTES], raw[-SIG_BYTES:]
        if not hmac.compare_digest(sig, _sign(payload, bytes(key), _RULES_SIG_LABEL)):
            return None
        if payload[0] != RULES_TOKEN_VERSION:
            return None
        exp = int.from_bytes(payload[1:5], "big")
        if exp <= now:
            return None
        return {
            "project_id": str(uuid.UUID(bytes=payload[5:21])),
            "expires_at": exp,
            "viewer_user_id": None,
            "team_rule_admin": None,
            "key_fp": None,
            "version": RULES_TOKEN_VERSION,
        }
    return None


def open_rules_token(token, key: bytes | None, now: float) -> tuple[str, int] | None:
    """项目级的令牌(v2/v3/v4) → (项目 id, 到期时间); 形状不对、被改过、过期、不是这一种令牌、钥匙不对都是 None(不分原因)。
    每一步同 open_token; 按批的令牌在这里验不过(标签和版本号都不一样)。"""
    got = open_rules_viewer_token(token, key, now)
    return None if got is None else (got["project_id"], got["expires_at"])


def mint_rules(project_id, *, now: float | None = None, env=None,
               viewer_user_id: str | None = None, team_rule_admin: bool = False,
               key_fp: str | None = None) -> dict | None:
    """给一个项目发「本项目的规定」那一页的链接: ``{"url", "expires", "note"}``; 发不了是 None(同 mint: 总开关关了、没有能用
    的秘密、对外地址定不下来、id 不是 UUID)。传了 ``viewer_user_id`` 时签 v3 写手令牌(仅展示团队规则 + 该写手自己的个人规则)。
    2026-12-10: ``viewer_user_id`` 和 ``key_fp`` 都给了、改规则的开关(``DESKCORE_RULES_PAGE_EDIT``)开着、钥匙指纹有服务端
    秘密(identity.key_fp_keyed)时签 v4(页面上能停用 / 恢复, note 用 ``RULES_EDIT_NOTE``); 差一样都照旧签 v3。
    ⚠️ 回来的 url / note 不要记日志、不要落库: 拿到链接就能看这个项目的规定(v4 的还能改)。"""
    env = os.environ if env is None else env
    key, base = signing_key(env), public_base(env)
    if not key or not base:
        return None
    import time
    exp = int(time.time() if now is None else now) + RULES_VALID_DAYS * 86400
    note = RULES_NOTE
    try:
        if viewer_user_id and key_fp and not edit_switched_off(env) and _key_fp_keyed():
            token = make_rules_edit_token(project_id, viewer_user_id, key_fp, exp, key)
            note = RULES_EDIT_NOTE
        elif viewer_user_id:
            token = make_rules_writer_token(project_id, viewer_user_id, exp, key,
                                            team_rule_admin=bool(team_rule_admin))
        else:
            token = make_rules_token(project_id, exp, key)
    except (ValueError, TypeError, AttributeError):
        return None
    url = f"{base}/v/{token}"
    return {"url": url, "expires": datetime.fromtimestamp(exp, _BEIJING).isoformat(timespec="seconds"),
            "note": note.format(url=url)}


def _key_fp_keyed() -> bool:
    from . import identity
    return identity.key_fp_keyed()


# ══════════════════════════════════════════════════════════════════════
# 页面的数据
# ══════════════════════════════════════════════════════════════════════

def build_page(project_name: str, template: dict | None, batches: list[dict], *, expires_at: int) -> dict:
    """库里读出来的几批稿子 → ``render`` 吃的那份数据。

    ``batches``: 按页面上的先后, 每批 ``{"created_at", "drafts": [{title, body, tags?, comments?, direction?, kind?}]}``
    (drafts 已经是页面上的顺序)。``template``: 项目的交付模板(校验过的)或 None。

    每篇复制出去的两段字不在这里另拼: 模板项目拿 ``delivery.rows``(和 delivery.text 里那一格同一段代码), 没模板的拿
    ``delivery.plain_rows``。页面上分开显示的正文 / 话题也从那一行来; 模板不管话题、或者没有模板时, 正文末尾那行话题只是
    显示上单独拎成一行(复制出去的还是原样留在正文里), 那一行给的话题(没模板时是写手单独传在 tags 里的)排在它后面。"""
    posts: list[dict] = []
    for b in batches:
        drafts = [d if isinstance(d, dict) else {} for d in (b.get("drafts") or [])]
        got = delivery.rows(template, drafts)[0] if template is not None else delivery.plain_rows(drafts)
        for d, r in zip(drafts, got):
            # 模板管话题的那一行: 正文已经摘过末尾的话题, 这里再摘是空的, 话题就是那一行给的
            body, lifted = delivery.lift_trailing_tags(r["body"])
            seen = {t.casefold() for t in lifted}
            tags = lifted + [t for t in r["tags"] if t.casefold() not in seen]
            kind = d.get("kind")
            posts.append({
                "n": len(posts) + 1,
                "direction": r["direction"],
                "kind": kind.strip() if isinstance(kind, str) else "",
                "title": r["title"],
                "paragraphs": [ln.strip() for ln in body.split("\n") if ln.strip()],
                "tags": tags,
                "title_chars": validator.count_chars(r["title"]),
                "body_chars": validator.count_chars(body),
                "comments": [dict(c) for c in r["comment_items"]],
                "copy_post": r["post"],
                "copy_comments": r["comments"],
                **({"cover": r["cover"]} if r.get("cover") else {}),       # 封面文案(2026-12-02): 有才带
            })
    more = max(0, len(posts) - MAX_POSTS)
    stamps = sorted(str(b.get("created_at")) for b in batches if b.get("created_at"))
    return {"project": str(project_name or "").strip(), "created_at": stamps[0] if stamps else None,
            "expires_at": int(expires_at), "posts": posts[:MAX_POSTS], "more": more}


# ══════════════════════════════════════════════════════════════════════
# HTML
# ══════════════════════════════════════════════════════════════════════

def _e(text) -> str:
    """库里来的字进 HTML(正文和属性值都用它)。换行 / 回车 / 制表写成字符引用: 放在属性里也一个不少地回得来。"""
    s = html.escape(str(text if text is not None else "").replace("\x00", ""), quote=True)
    return s.replace("\r", "&#13;").replace("\n", "&#10;").replace("\t", "&#9;")


def _beijing(value) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(value, _BEIJING)
    try:
        d = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(_BEIJING)


_CSS = """
:root{--bg:#f5f6f8;--card:#fff;--line:#e3e6ec;--text:#1f2329;--sub:#5f6672;--faint:#7a818d;
--pill-bg:#e1eeff;--pill:#1456c8;--badge-bg:#fde8e6;--badge:#b3261e;--mark:#cf2f27;--tag:#1565c0;
--head-bg:#eef1f6;--cmt-bg:#f3f5f8;--reader:#3370ff;--author:#98a0ad;--btn:#fff;--btn-line:#c9cfd9;--btn-text:#3c4350;--ok:#16713f;
--ease-out:cubic-bezier(0,0,.58,1);--ease-strong:cubic-bezier(.22,1,.36,1);--err:#b3261e}
@media (prefers-color-scheme:dark){:root{--bg:#131519;--card:#1c1f24;--line:#2f343d;--text:#e7e9ec;--sub:#a9b0bb;--faint:#8c94a1;
--pill-bg:#18305a;--pill:#a3c7ff;--badge-bg:#4a1f1c;--badge:#ffada6;--mark:#ff8a82;--tag:#7db8ff;
--head-bg:#23272e;--cmt-bg:#252930;--reader:#5b8dff;--author:#747c8a;--btn:#262a31;--btn-line:#444b57;--btn-text:#d8dce2;--ok:#62d59b;--err:#ff8a82}}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%;scrollbar-gutter:stable}
:lang(zh){text-autospace:normal;text-spacing-trim:trim-start}
button,.sub,.count,.badge,.chip,.say{text-autospace:no-autospace}
h1,h2,h3{text-wrap:balance}
p,li{text-wrap:pretty}
body{margin:0;background:var(--bg);color:var(--text);overflow-wrap:anywhere;
font:16px/1.75 -apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei","Noto Sans CJK SC","Source Han Sans SC",sans-serif}
.wrap{max-width:1200px;margin:0 auto;padding:36px 20px 72px}
.wrap.single{max-width:780px}
.top{text-align:center;margin-bottom:26px}
.pill{display:inline-block;max-width:100%;padding:4px 14px;border-radius:999px;background:var(--pill-bg);color:var(--pill);font-size:14px;font-weight:600}
h1{margin:16px 0 6px;font-size:28px;line-height:1.3}
.sub{margin:0;color:var(--sub);font-size:14px;font-variant-numeric:tabular-nums}
.sub span{display:inline-block}
.sub span+span::before{content:"·";margin:0 6px}
.top .copy{margin-top:16px;padding:6px 16px;font-size:14px}
.sheet{background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:hidden}
.cols,.row{display:grid;grid-template-columns:minmax(0,1.55fr) minmax(0,1fr)}
.single .row{grid-template-columns:minmax(0,1fr)}
.cols{background:var(--head-bg);font-weight:600;font-size:15px}
.cols>div{padding:13px 24px}
.cols>div+div{border-left:1px solid var(--line)}
.row{border-top:1px solid var(--line)}
.sheet>.row:first-child{border-top:0}
.post,.side{padding:24px 24px 22px}
.side{border-left:1px solid var(--line)}
.meta,.side-head{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;margin-bottom:10px}
.badge{display:inline-block;padding:2px 10px;border-radius:4px;background:var(--badge-bg);color:var(--badge);font-size:13px;font-weight:600;line-height:1.7;font-variant-numeric:tabular-nums}
h2{margin:0 0 12px;font-size:19px;line-height:1.5;font-weight:700}
.mk{color:var(--mark);margin-right:6px}
.body p{margin:0 0 14px}
.tags{margin:2px 0 0;color:var(--tag);font-size:15px}
.count{margin:12px 0 0;color:var(--faint);font-size:13px;font-variant-numeric:tabular-nums}
.count::before,.side-head span::before,.none::before{content:attr(data-t)}
.side-head{align-items:center;color:var(--sub);font-size:13px}
.cmt{margin:0 0 12px;padding:11px 14px;background:var(--cmt-bg);border-left:3px solid var(--reader);border-radius:0 8px 8px 0;font-size:15px}
.cmt.author{border-left-color:var(--author)}
.cmt b{margin-right:4px}
.none{margin:0;color:var(--faint);font-size:14px}
.copy{display:none;flex:none;align-items:center;justify-content:center;-webkit-user-select:none;user-select:none;padding:3px 12px;border:1px solid var(--btn-line);border-radius:8px;background:var(--btn);color:var(--btn-text);font:inherit;font-size:13px;line-height:1.6;white-space:nowrap;cursor:pointer;transition:border-color 140ms var(--ease-out),color 140ms var(--ease-out)}
.js .copy{display:inline-flex}
.copy:hover{border-color:var(--pill);color:var(--pill)}
.copy.done{border-color:var(--ok);color:var(--ok)}
.copy:focus-visible{outline:2px solid var(--pill);outline-offset:2px}
.clip{position:fixed;top:0;left:-9999px;opacity:0}
.foot{margin:18px 0 0;text-align:center;color:var(--faint);font-size:13px}
.msg{max-width:460px;margin:18vh auto 0;padding:28px 24px;background:var(--card);border:1px solid var(--line);border-radius:12px;text-align:center}
.msg h1{margin:0 0 10px;font-size:20px}
.msg p{margin:0;color:var(--sub);font-size:15px}
@media (max-width:820px){.wrap{padding:22px 12px 56px}h1{font-size:23px}.cols{display:none}
.row{grid-template-columns:minmax(0,1fr)}.post,.side{padding:20px 16px 16px}
.side{border-left:0;border-top:1px dashed var(--line)}
.sub span{display:block}.sub span+span::before{content:none}}
@supports (corner-shape:superellipse(1.25)){.sheet,.msg,.fresh,.copy,.act button,.say,.writer-card textarea,.badge,.chip{corner-shape:superellipse(1.25)}.pill{corner-shape:round}}
@media (prefers-reduced-motion:reduce){*,*::before,*::after{transition-duration:.01ms!important}}
""".strip()

# 封面文案那一行(2026-12-02): 字由 content:attr(data-t) 画(同 .count), 换行照显示
_COVER_CSS = """
.cover-line{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;margin:0 0 10px}
.cover{margin:0;font-size:15px;font-weight:600;white-space:pre-line}
.cover::before{content:attr(data-t)}""".rstrip()

# 复制按钮。要复制的字在按钮的 data-copy 里(服务端拼的), 不从页面上看得见的排版里抠; 「复制全部笔记」把每篇那一份
# 用一个空行连起来。先试 navigator.clipboard, 不行(老浏览器、没给权限)退回选中一个看不见的文本框再 execCommand。
_JS = """
(function(){var d=document;d.documentElement.className+=' js';
function old(t){return new Promise(function(ok,no){var a=d.createElement('textarea');a.value=t;a.className='clip';
a.setAttribute('readonly','');d.body.appendChild(a);a.select();var g=false;try{g=d.execCommand('copy')}catch(e){}
d.body.removeChild(a);g?ok():no()})}
function put(t){if(navigator.clipboard&&window.isSecureContext){return navigator.clipboard.writeText(t).catch(function(){return old(t)})}return old(t)}
function say(b,s,c){if(c){if(b._w)b.style.minWidth=b._w+'px';b.classList.add('done')}else{b.style.minWidth='';b.classList.remove('done')}
b.textContent=s;clearTimeout(b._t);
b._t=setTimeout(function(){b.textContent=b.getAttribute('data-label');b.style.minWidth='';b.classList.remove('done')},1800)}
d.addEventListener('click',function(e){var b=e.target&&e.target.closest?e.target.closest('button.copy'):null;if(!b)return;
if(!b._w&&b.offsetWidth)b._w=b.offsetWidth;
var t=b.getAttribute('data-copy');
if(t===null){t=[].map.call(d.querySelectorAll('button.copy[data-kind="post"]'),function(x){return x.getAttribute('data-copy')}).join('\\n\\n')}
put(t).then(function(){say(b,'已复制',1)},function(){say(b,'没复制上, 请手动选中',0)})})})();
""".strip()


def _doc(title: str, body: str, nonce: str, script: bool, css: str = _CSS) -> str:
    n = _e(nonce)
    return ("<!doctype html>\n<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            "<meta name=\"robots\" content=\"noindex, nofollow\"><meta name=\"referrer\" content=\"no-referrer\">"
            "<meta name=\"color-scheme\" content=\"light dark\">"
            "<link rel=\"icon\" href=\"data:,\">"       # 不然浏览器会自己去要 /favicon.ico: 那条路要钥匙, 每开一次页面记一次被拒
            f"<title>{_e(title)}</title><style nonce=\"{n}\">{css}</style></head>\n<body>\n{body}\n"
            + (f"<script nonce=\"{n}\">{_JS}</script>\n" if script else "") + "</body></html>\n")


def _button(label: str, kind: str, text: str | None = None) -> str:
    data = "" if text is None else f" data-copy=\"{_e(text)}\""
    return (f"<button type=\"button\" class=\"copy\" data-kind=\"{_e(kind)}\" data-label=\"{_e(label)}\"{data}>"
            f"{_e(label)}</button>")


def _chrome(tag: str, cls: str, text: str) -> str:
    """页面自己的小字(字数那一行、「评论 N 条」、「这篇没有评论」): 字放在属性里, 由样式画出来(``content:attr(data-t)``)。
    看得见, 但用鼠标拖选、全选复制时带不走 —— 写手习惯拖选一篇直接贴进飞书, 这几行不是稿子, 跟着进了格子会被 tv-sync 当成
    正文。不用 ``user-select:none``: 那样从这几个字上起手拖就什么都选不中(Chromium 实测)。按钮才用它。"""
    cls = f" class=\"{_e(cls)}\"" if cls else ""
    return f"<{tag}{cls} data-t=\"{_e(text)}\"></{tag}>"


def _post_html(p: dict, two_columns: bool) -> str:
    # 小标签写成「第N篇」, 中间不空格: 和没有模板的项目默认排法(core.PLAIN_LAYOUT_NEXT_STEP)里那一行是同一个写法,
    # 写手拿对话里看到的「第37篇」在页面上查找能查到
    badge = " · ".join(x for x in (f"第{int(p.get('n') or 0)}篇", str(p.get("direction") or "").strip(),
                                   str(p.get("kind") or "").strip()) if x)
    out = [f"<article class=\"row\" id=\"p{int(p.get('n') or 0)}\"><div class=\"post\">",
           f"<div class=\"meta\"><span class=\"badge\">{_e(badge)}</span>"
           f"{_button('复制笔记', 'post', str(p.get('copy_post') or ''))}</div>"]
    # 封面文案(2026-12-02): 有才多一行, 在标题上面。字由样式画(_chrome): 拖选一篇贴进飞书时带不走 —— 它不在笔记那一格里,
    # 跟着进了格子会被 tv-sync 当成正文。要用就点旁边那个按钮单独复制。「复制全部笔记」只收 data-kind="post" 的, 不带它
    cover = str(p.get("cover") or "").strip()
    if cover:
        out.append("<div class=\"cover-line\">" + _chrome("p", "cover", f"{delivery.COVER_LABEL}：{cover}")
                   + _button(f"复制{delivery.COVER_LABEL}", "cover", cover) + "</div>")
    out += [f"<h2><span class=\"mk\">{_e(delivery.DEFAULT_MARKERS['title'])}</span>{_e(p.get('title'))}</h2>",
            "<div class=\"body\">" + "".join(f"<p>{_e(x)}</p>" for x in p.get("paragraphs") or []) + "</div>"]
    tags = [str(t) for t in p.get("tags") or [] if str(t).strip()]
    if tags:
        out.append("<p class=\"tags\">" + _e(" ".join("#" + t for t in tags)) + "</p>")
    out.append(_chrome("p", "count", f"标题 {int(p.get('title_chars') or 0)} 字 · 正文 {int(p.get('body_chars') or 0)} 字")
               + "</div>")
    if two_columns:
        comments = [c for c in p.get("comments") or [] if isinstance(c, dict)]
        out.append("<div class=\"side\">")
        if comments:
            out.append("<div class=\"side-head\">" + _chrome("span", "", f"评论 {len(comments)} 条")
                       + f"{_button('复制评论', 'comments', str(p.get('copy_comments') or ''))}</div>")
            for c in comments:
                role = "author" if c.get("role") == "author" else "reader"
                label = str(c.get("label") or "")
                out.append(f"<div class=\"cmt {role}\">" + (f"<b>{_e(label)}</b>" if label else "")
                           + f"{_e(c.get('text'))}</div>")
        else:
            out.append(_chrome("p", "none", "这篇没有评论"))
        out.append("</div>")
    out.append("</article>")
    return "".join(out)


def render(page: dict, nonce: str | None = None) -> str:
    """页面数据(``build_page`` 的结果) → 一整份 HTML。``nonce``: 这次响应的 nonce(和 ``headers`` 用同一个); 不给就现编一个
    (存成文件直接打开时用, 那时没有 CSP 头)。库里来的字全部转义。"""
    nonce = nonce or secrets.token_urlsafe(16)
    posts = [p for p in page.get("posts") or [] if isinstance(p, dict)]
    two = any(p.get("comments") for p in posts)
    project = str(page.get("project") or "").strip() or "写作台"
    made, until = _beijing(page.get("created_at")), _beijing(page.get("expires_at"))
    # 页面是直接给写手看的, 中间没有模型: 不说「存档」「重存」(协议叫模型别跟用户提这两个词, 她没有这一步)
    sub = [f"{made.year} 年 {made.month} 月 {made.day} 日 {made:%H:%M} 写好(北京时间)"] if made else []
    if until:
        sub.append(f"链接到 {until.month} 月 {until.day} 日前有效")
    more = int(page.get("more") or 0)
    body = [f"<main class=\"wrap{'' if two else ' single'}\">",
            f"<header class=\"top\"><span class=\"pill\">{_e(project)}</span><h1>共 {len(posts) + more} 篇笔记</h1>",
            "<p class=\"sub\">" + "".join(f"<span>{_e(x)}</span>" for x in sub) + "</p>",
            f"<div>{_button('复制全部笔记', 'all')}</div></header>",
            "<section class=\"sheet\">"]
    if two:
        body.append("<div class=\"cols\"><div>笔记</div><div>评论</div></div>")
    body += [_post_html(p, two) for p in posts]
    body.append("</section>")
    notes = ["改过稿子之后刷新这个页面, 看到的就是最新的一版。"]
    if more:
        notes.insert(0, f"这一页只排了前 {len(posts)} 篇, 还有 {more} 篇没排上。")
    body.append(f"<p class=\"foot\">{_e(''.join(notes))}</p></main>")
    # 封面文案那一行的样式只在有一篇带它时才加: 一篇都没带的页面和原来一字不差
    css = _CSS + _COVER_CSS if any(str(p.get("cover") or "").strip() for p in posts) else _CSS
    return _doc(f"{project} · {len(posts) + more} 篇", "\n".join(body), nonce, script=True, css=css)


# ══════════════════════════════════════════════════════════════════════
# 本项目的规定(2026-12-02): 项目级的只读页
# ══════════════════════════════════════════════════════════════════════
# 写手 12-02: 「最初那版写作台有一个入口, 我可以看到我这个项目的硬性规定是哪些。现在这些规定它自己知道, 但是它什么时候录
# 进去的、通过什么内容录进去的, 我不是特别知道 …… 最好是我问一句话, 它给我一个网页。」
# 写手眼里的「硬性规定」分在四处, 一页上都列: 规则(memories)、交付模板的话题、评论配比、项目总要求(12-09 前叫「项目基线」:
# 那是负责人建项目时写的整体要求, 不是一条规则)。只列规则会误导 —— 11-27 有个项目就是规则停了、模板里的固定话题照出。
# 数据由 core.rules_page_data 读库拼好, 这里只管排版和转义。
#   · 每条规则下面一行「用没用上」(2026-12-09, _use_bits): 下一批会不会带上、近 30 天查了几篇守住几篇、一共被记过几次。
#     这几样怎么算、哪几种照实写「这条查不到」、读不到写「这次没读到」见 core._rules_page_use 上面那段; 这里只把代号换成字。
#   · 只读: 没有表单、没有按钮、没有脚本。每条规则下面那一句(「停用这条规则(编号 …): …」)是给写手复制回对话里的, 由写手
#     那边的模型用现有的工具照做; 那一句整句一点就选中(user-select:all), 不靠脚本。
#   · 所有项目通用的规则(global)不带那一句(复制回去停的是所有项目的), 写「所有项目通用, 要改找负责人」。
#   · 库里来的每一个字(规则原文、原话、话题、留痕里的名字、项目名、总要求开头)都过 _e。
_RULES_CSS = _CSS + """
.rules .blk{margin-top:18px;padding:20px 24px 8px}
.rules h2{margin:0 0 4px}
.rules h3{margin:16px 0 6px;font-size:15px}
.hint{margin:0 0 12px;color:var(--sub);font-size:14px}
.empty{margin:0 0 12px;color:var(--faint);font-size:14px}
.rule{padding:16px 0;border-top:1px solid var(--line)}
.rule .body p{margin:0 0 6px}
.rule.off .body{color:var(--sub)}
.marks{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:8px}
.chip{display:inline-block;padding:2px 10px;border-radius:4px;background:var(--head-bg);color:var(--sub);font-size:13px;line-height:1.7;font-variant-numeric:tabular-nums}
.chip.on{background:var(--pill-bg);color:var(--pill);font-weight:600}
.said{margin:8px 0 0;padding:9px 14px;background:var(--cmt-bg);border-left:3px solid var(--author);border-radius:0 8px 8px 0;font-size:14px}
.said b,.kv b{margin-right:8px;font-weight:600}
.ask{margin:10px 0 4px;color:var(--faint);font-size:13px}
.say{margin:0;padding:7px 12px;border:1px dashed var(--btn-line);border-radius:8px;font-size:14px;-webkit-user-select:all;user-select:all}
.use{margin:8px 0 0;color:var(--sub);font-size:14px;font-variant-numeric:tabular-nums}
.use b{margin-right:8px;font-weight:600;color:var(--text)}
.kv,.log{margin:0 0 12px;padding:0;list-style:none}
.kv li{padding:5px 0}
.log li{padding:3px 0;color:var(--sub);font-size:14px}
.rules .more{padding:14px 24px}
.more summary{cursor:pointer;color:var(--sub);font-size:15px;font-weight:600}
.more summary:focus-visible{outline:2px solid var(--pill);outline-offset:2px}
.more[open] summary{margin-bottom:12px}
@media (max-width:820px){.rules .blk{padding:16px 16px 4px}.rules .more{padding:12px 16px}}
""".rstrip()

# 生效中不说「每次写稿都带着」(复审): 软规则多了, 排不进上限的那几条下一批不带, 同一条下面「用没用上」写着「现在挤不进去」。
# 方向不符的硬约束照样每批都带(卡上没写是哪种贴的稿也照守, 简报 DIRECTION_RULE_TAIL), 所以那一句只说软规则不算没用。
_RULE_STATE_HINT = ("生效中: 在用; 硬约束每批都带, 软规则多了排不进上限的那几条下一批不带, 看每条下面的「用没用上」。"
                    "方向不符: 标的是另一个方向(产品向 / 流量向), 管的是卡上标了那种贴的稿, 不算没用; 是硬约束的, 卡上没写是哪种贴"
                    "的稿也照守。试用: 还没生效。已停用: 现在停着, 到期自动恢复。")
# 规定页先看到规则本身(2026-12-13, WD-3): 第一次用的写手打开就是两大段说明, 第一条规则要往下翻才看得到。页头下面只留
# 一句(USE_LEAD, 有「用没用上」那一行时才出); 上面这段和 USE_HINT 收进一个默认关着的 <details>(MORE_SUMMARY), 放在两块规则
# 后面, 第一条规则总在它们前面; 两块规则的小字只留短的那半句。软规则原来那句「每条前面那几个词的意思同上」指向的说明挪到了
# 规则后面, 那半句改成指过去(复审: 不然写手不知道下面有个关着的框; 硬约束那句照条目只留短的)。两段说明一个字没删, 只是挪了地方。
USE_LEAD = "每条下面写着：下一批会不会带上、近 {days} 天查了几篇、守住几篇。"
MORE_SUMMARY = "这些说法是什么意思"
HARD_HINT = "不能违反的要求。"
SOFT_HINT = "调性和习惯上的偏好, 适用的时候用。每条前面那几个词是什么意思, 点开所有规则下面的「" + MORE_SUMMARY + "」。"
_RULE_SCOPES = {"global": "所有项目通用", "project": "只管本项目"}
_RULE_LAYERS = {"team": "团队规则", "personal": "我的个人规则"}
SAID_MISSING = "当时没有记"
GLOBAL_RULE_NOTE = "所有项目通用, 要改找负责人。"
TEAM_RULE_READONLY_NOTE = "团队共享规则，仅团队规则管理员可修改。"
PERSONAL_GLOBAL_NOTE = "我的个人跨项目规则，可在写作台对话里修改。"

# ── 页面上停用 / 恢复(2026-12-10, 只有 v4 令牌的页面; docs/deskcore.md §3.50) ───────────────────────────────────────────
# 按钮是普通的 HTML 表单(没有脚本、没有 cookie、没有 action: 交回这一页自己的地址), POST 之后 303 回到这一页、带 ?r=<代号>,
# 页面顶上照代号出一句(EDIT_RESULTS; 不认识的代号不出)。哪条有按钮由 core.rules_page_data 定(本项目、自己能改、不是试用),
# 库里还会再核一遍。v2 / v3 的页面一个字不变(rules_page_data 不给 ``edit``)。
# 2026-12-11(§3.51): 多「最近改过的」那一块和里面的「撤销」, 结果代号多 undone 和撤销被拒的那几种。
EDIT_RESULTS = {
    "card_saved": "背景卡改好了，只有你用的这一份会变。",
    "card_stale": "背景卡刚刚有更新。请看最新内容，再改一次。",
    "card_invalid": "这次没改。请核对字数、原文里的数字和红线，补充最多五行。",
    "card_audit": "个人卡的改动记录没写成，请刷新核对当前内容并截图发 owner。",
    "muted": ("停好了。到期之前写稿、写评论都不带这条; 点错了或想提前用, 点这条下面的「恢复」, "
              "也可以在下面「最近改过的」里撤销。"),
    "unmuted": "恢复好了, 下一批起照常用。点错了再点一次「停用 90 天」, 也可以在下面「最近改过的」里撤销。",
    "undone": "撤销好了, 这条规则回到了那次改动之前的样子。",
    "noop": "这条规则本来就是这样, 没有改。",
    "stale_read": "没改: 你打开这一页之后, 这条规则已经被改过了(可能是同事, 也可能是在对话里改的)。现在显示的是最新的样子, 看一眼再决定。",
    "changed_again": "撤销不了: 那次之后这条规则又被改过。要改, 直接在这条规则下面点停用或恢复。",
    "outside_log": ("撤销不了: 那次之后这条规则被改过, 那次改动没记在这里。要改, "
                    "直接在这条规则下面点停用或恢复。"),
    "already_undone": "这一次已经撤销过了, 不用再点。",
    "moved": "撤销不了: 这条规则后来换了归属(比如从团队规则变成了个人规则)。要改, 在写作台的对话里说。",
    "unsupported": "这一次改动在页面上撤销不了。要改, 在写作台的对话里说。",
    "not_found": "没找到这条规则或这次改动, 可能已经不在这个项目里了。刷新页面看看。",
    "forbidden": "这条你改不了: 团队规则只有团队规则管理员能改, 所有项目通用的规则要找负责人。",
    "bad": "这次没改成。刷新页面再点一次; 还不行, 在写作台的对话里说。",
    "rate": "这一小时里你已经改了 30 次, 先停一停, 过一会儿再来; 急的话在写作台的对话里说。",
    "busy": "这会儿没确认改没改成。刷新页面看看这条现在的样子, 再决定要不要再点。",
    "off": "这个链接现在不能改规则, 只能看。要改, 在写作台的对话里说。",
}
# 结果横幅左边框色按语义分三类（D-226）：成功 / 没成功或告警 / 中性（没变、已撤过）；标签与文案不变
RESULT_OK = frozenset({"card_saved", "muted", "unmuted", "undone"})
RESULT_ERR = frozenset({"card_stale", "card_invalid", "card_audit", "stale_read", "changed_again",
                        "outside_log", "moved", "unsupported", "not_found", "forbidden", "bad", "rate",
                        "busy", "off"})
EDIT_SUB = ("本项目里你能改的规则可以在这里停用、恢复; 别的照旧在写作台的对话里改", "这个链接能改你的规则, 别转给别人")
EDIT_MUTE_LABEL = "停用 90 天"
EDIT_UNMUTE_LABEL = "恢复"
EDIT_MUTE_HINT = "停用后写稿、写评论都不带它; 到 {month} 月 {day} 日自动恢复, 随时能点恢复"
EDIT_UNMUTE_HINT = "恢复后下一批起照常用"
EDIT_ALSO_CHAT = "也可以在写作台的对话里改。"
EDIT_FOOT = "改完刷新这个页面就是最新的。改字、删除、试用转生效、改方向还在写作台的对话里说。"
_EDIT_LABELS = {"mute": EDIT_MUTE_LABEL, "unmute": EDIT_UNMUTE_LABEL}
# 「最近改过的」(2026-12-11, §3.51; 只有 v4、改规则的开关开着): 每次改动一行, 能撤的那几行后面一个「撤销」按钮(同上, 不带
# action 的表单, 隐藏的只有 op 和 edit_id)。哪一行有按钮由 core._rules_page_recent 定, 库里还会再核一遍。
RECENT_TITLE = "最近改过的"
RECENT_HINT = ("这里列你在这一页看得到的规则最近 20 次改动(页面上点的和在对话里改的都在)。每次改动只能撤销一次; "
               "那次之后这条规则又改过的, 撤销不了, 直接在规则下面点停用或恢复。")
RECENT_UNREAD = "这次没读到最近改过的, 刷新页面再看。"
RECENT_EMPTY = "这一页上的规则还没有改动记录。"
RECENT_UNDO_LABEL = "撤销"
RECENT_UNDO_PREFIX = "撤销 · "
RECENT_VIA = {"page": "页面", "chat": "对话"}
# core._recent_what 的代号 → 字(停用到哪天的那两种按北京日期填)
RECENT_WHAT = {"mute": "停用到 {month} 月 {day} 日", "unmute": "恢复", "remute": "停用改到 {month} 月 {day} 日",
               "promote": "改成生效", "demote": "降回试用", "severity": "改了软硬", "direction": "改了方向",
               "other": "改了", "create": "新记", "merge": "合并", "text": "改字", "delete": "删除", "restore": "找回"}
RECENT_WHAT_NO_DAY = {"mute": "停用", "remute": "改了停用的日子"}   # 停到哪天读不出来时
_RULES_EDIT_CSS = """
.result{margin:0 0 18px;padding:12px 16px;background:var(--card);border:1px solid var(--line);border-left:3px solid var(--pill);border-radius:0 8px 8px 0;font-size:15px}
.result.err{border-left-color:var(--err)}
.result.ok{border-left-color:var(--ok)}
.act{display:flex;flex-wrap:wrap;align-items:center;gap:6px 12px;margin:10px 0 4px}
.act button{padding:3px 14px;border:1px solid var(--btn-line);border-radius:8px;background:var(--btn);color:var(--btn-text);font:inherit;font-size:14px;line-height:1.6;cursor:pointer;min-height:34px;white-space:nowrap;transition:border-color 140ms var(--ease-out),color 140ms var(--ease-out)}
.act button:hover{border-color:var(--pill);color:var(--pill)}
.act button:focus-visible{outline:2px solid var(--pill);outline-offset:2px}
.act span{color:var(--sub);font-size:13px}
.log .act{display:inline-flex;margin:0 0 0 10px;vertical-align:middle}
.log .act button{padding:0 10px;font-size:13px}""".rstrip()

# 「用没用上」那一行(core._rules_page_use 的代号 → 字)
# 停着的不说「下一批不带」(复审): 停到几点就到几点, 过了点开的那一批照带(简报每次现读), 只说到期之前的不带。
USE_NEXT = {"carried": "下一批会带上", "squeezed": "现在挤不进去", "other": "只管另一种贴",
            "other_squeezed": "只管另一种贴, 现在挤不进去", "off": "现在不生效, 下一批不带",
            "muted": "现在停着, 到期之前的批次不带"}
USE_UNREAD = "这次没读到"
USE_NONE = "这条查不到"
USE_NONE_WHY = {"code": "代码查的, 不留每条的结果", "comments": "只看评论或话题, 不送去查",
                "not_checkable": "稿子本身查不了, 比如流程、交付", "uncompiled": "还没编成查稿的题",
                "not_connected": "这个项目没接查稿", "inactive": "现在不生效, 不送去查",
                "not_compilable": "编不了查稿的题, 比如原文太长", "withdrawn": "代码检查撤了, 现在没查",
                "broken": "编出来的检查用不了, 现在没查",
                "code_part": "代码查的那部分照查、不留每条的结果, 别的部分这个项目没接查稿"}
# 规则题只是这条的一部分时(core._rule_check_plan 的 partial), 「守住几篇」后面跟的那句
USE_PARTIAL_WHY = {"code": "只算送去查的那部分, 代码查的那部分不留每条的结果",
                   "unchecked": "这条只查了一部分, 没查的不在数里",
                   "both": "只算送去查的那部分, 别的部分代码查的或没查, 不在数里"}
USE_HINT = ("每条规则下面那一行「用没用上」: 下一批会不会带上, 照写作台挑规则的同一套算(硬约束每批都带; 软规则通用的、本项目的"
            "各最多 {cap} 条, 排不进的写「现在挤不进去」; 「只管另一种贴」的只管卡上标了另一种贴的稿, 不算没用)。"
            "按这批写什么(打法、题目)还会再筛一道, 这里没算: 跟这批不相干的会拿掉, 挤不进去的可能因此补上, 打法定了方向的那一批里"
            "另一个方向的会分到「只管另一种贴」。查了几篇只数这个项目近 {days} 天(北京时间)查过的稿子: 一篇改过几版的按判出了结果的"
            "最新一版算; 每道题都判了守住才算守住, 拿不准的、没判出来的算查了、不算守住; 规则改过字的从改完那次算起; "
            "代码查的、只看评论或话题的、项目没接查稿的, 写「这条查不到」。")


def _day(value) -> str:
    d = _beijing(value)
    return f"{d.year} 年 {d.month} 月 {d.day} 日" if d else ""


def _hashtags(tags) -> str:
    shown = [str(t).strip() for t in (tags if isinstance(tags, (list, tuple)) else []) if str(t).strip()]
    return " ".join("#" + t for t in shown) if shown else "没有"


def _edit_form(edit: dict, mute_until) -> str:
    """一条规则下面的停用 / 恢复按钮(v4): 一个不带 action 的表单, 隐藏的几项都过 _e; 旁边一句点了会怎样。"""
    op = "unmute" if edit.get("op") == "unmute" else "mute"
    fields = (("op", op), ("memory_id", edit.get("memory_id")), ("seen_status", edit.get("status")),
              ("seen_muted_until", edit.get("muted_until")))
    if op == "mute":
        until = _beijing(mute_until)
        hint = EDIT_MUTE_HINT.format(month=until.month, day=until.day) if until else EDIT_MUTE_HINT.split("; ")[0]
    else:
        hint = EDIT_UNMUTE_HINT
    return ("<form method=\"post\" class=\"act\">"
            + "".join(f"<input type=\"hidden\" name=\"{_e(k)}\" value=\"{_e(v)}\">" for k, v in fields)
            + f"<button type=\"submit\">{_e(_EDIT_LABELS[op])}</button><span>{_e(hint)}</span></form>"
            + f"<p class=\"ask\">{_e(EDIT_ALSO_CHAT)}</p>")


def _recent_what(code, mute_to) -> str:
    code = str(code or "")
    if code in ("mute", "remute"):
        day = _beijing(mute_to)
        return RECENT_WHAT[code].format(month=day.month, day=day.day) if day else RECENT_WHAT_NO_DAY[code]
    return RECENT_WHAT.get(code) or RECENT_WHAT["other"]


def _recent_row(r: dict) -> str:
    """「最近改过的」一行: M 月 D 日 HH:MM · 名字 · 页面/对话 · 「规则开头…」(编号 前 8 位) · 改了什么, 能撤的后面一个按钮。"""
    when = _beijing(r.get("when"))
    stamp = f"{when.month} 月 {when.day} 日 {when:%H:%M}" if when else "时间不详"
    who = str(r.get("by") or "").strip() or "不详"
    via = RECENT_VIA.get(str(r.get("via") or ""))
    head = str(r.get("head") or "") + ("…" if r.get("more") else "")
    codes = r.get("what") if isinstance(r.get("what"), (list, tuple)) else []
    what = "、".join(_recent_what(c, r.get("mute_to")) for c in codes) or RECENT_WHAT["other"]
    if r.get("undo_row"):
        what = RECENT_UNDO_PREFIX + what
    line = " · ".join([stamp, who] + ([via] if via else []) + [f"「{head}」(编号 {r.get('mid8') or ''})", what])
    edit_id = r.get("edit_id")
    form = ""
    if r.get("can_undo") and isinstance(edit_id, int) and not isinstance(edit_id, bool) and edit_id > 0:
        form = ("<form method=\"post\" class=\"act\"><input type=\"hidden\" name=\"op\" value=\"undo\">"
                f"<input type=\"hidden\" name=\"edit_id\" value=\"{_e(edit_id)}\">"
                f"<button type=\"submit\">{_e(RECENT_UNDO_LABEL)}</button></form>")
    return f"<li>{_e(line)}{form}</li>"


def _recent_block(recent: dict) -> str:
    rows = [r for r in recent.get("rows") or [] if isinstance(r, dict)]
    out = [f"<section class=\"sheet blk\"><h2>{_e(RECENT_TITLE)}</h2><p class=\"hint\">{_e(RECENT_HINT)}</p>"]
    if recent.get("unread"):
        out.append(f"<p class=\"empty\">{_e(RECENT_UNREAD)}</p>")
    elif not rows:
        out.append(f"<p class=\"empty\">{_e(RECENT_EMPTY)}</p>")
    else:
        out.append("<ul class=\"log\">" + "".join(_recent_row(r) for r in rows) + "</ul>")
    return "".join(out) + "</section>"


def _rule_html(r: dict, days: int = 30, *, editing: bool = False, mute_until=None) -> str:
    state = str(r.get("state") or "").strip()
    until = _beijing(r.get("muted_until")) if state == "已停用" else None
    day = _day(r.get("created_at"))
    layer = str(r.get("layer") or "").strip().lower()
    marks = [(state + (f"(到 {until.month} 月 {until.day} 日)" if until else ""), state == "生效中")]
    if layer in _RULE_LAYERS:
        marks.append((_RULE_LAYERS[layer], False))
    marks += [("方向: " + (str(r.get("direction") or "").strip() or "通用"), False),
              (_RULE_SCOPES.get(str(r.get("scope") or ""), _RULE_SCOPES["project"]), False),
              (f"{day}录入" if day else "录入日期不详", False)]
    said = str(r.get("said") or "").strip()
    lines = [ln.strip() for ln in str(r.get("content") or "").split("\n") if ln.strip()]
    out = [f"<article class=\"rule{'' if state == '生效中' else ' off'}\"><div class=\"marks\">",
           "".join(f"<span class=\"chip{' on' if on else ''}\">{_e(text)}</span>" for text, on in marks if text.strip()),
           "</div><div class=\"body\">" + "".join(f"<p>{_e(x)}</p>" for x in lines) + "</div>",
           f"<p class=\"said\"><b>录入时的原话</b>{_e(said or SAID_MISSING)}</p>"]
    use = r.get("use")
    if isinstance(use, dict):
        out.append(f"<p class=\"use\"><b>用没用上</b>{_e('; '.join(_use_bits(use, days)))}</p>")
    copy = str(r.get("copy") or "").strip()
    if str(r.get("scope") or "") == "global":
        out.append(f"<p class=\"ask\">{_e(PERSONAL_GLOBAL_NOTE if layer == 'personal' else GLOBAL_RULE_NOTE)}</p>")
    elif editing and isinstance(r.get("edit"), dict):
        out.append(_edit_form(r["edit"], mute_until))      # v4: 按钮替掉复制回对话的那一句
    elif r.get("readonly"):
        out.append(f"<p class=\"ask\">{_e(TEAM_RULE_READONLY_NOTE)}</p>")
    elif copy:
        out.append("<p class=\"ask\">要改它, 把下面这一句复制回写作台的对话里:</p>"
                   f"<p class=\"say\">{_e(copy)}</p>")
    out.append("</article>")
    return "".join(out)


def _use_bits(use: dict, days: int) -> list[str]:
    """「用没用上」那一行的几段: 下一批带不带、近 N 天查了几篇守住几篇、一共被记过几次。读不到的那一段写「这次没读到」。"""
    bits = [USE_NEXT.get(str(use.get("next") or "")) or f"下一批带不带: {USE_UNREAD}"]
    check = use.get("check") if isinstance(use.get("check"), dict) else {}
    if isinstance(check.get("checked"), int) and isinstance(check.get("held"), int):
        part = USE_PARTIAL_WHY.get(str(check.get("partial") or "")) or (USE_PARTIAL_WHY["both"] if check.get("partial") else "")
        bits.append(f"近 {days} 天查了 {check['checked']} 篇、守住 {check['held']} 篇" + (f"({part})" if part else ""))
    elif check.get("none"):
        why = USE_NONE_WHY.get(str(check["none"]))
        bits.append(USE_NONE + (f"({why})" if why else ""))
    else:
        bits.append(f"近 {days} 天查了几篇: {USE_UNREAD}")
    times = use.get("times")
    if isinstance(times, int) and not isinstance(times, bool) and times > 0:
        bits.append(f"一共被记过 {times} 次")
    return bits


# 「多久没更新」那一行(2026-12-11; docs/deskcore.md §3.54): 页头下面一行, 数据是 core.rules_page_data 的 ``freshness``
# (见 core._rules_page_freshness)。团队规则最后新记过了 FRESH_STALE_DAYS 天的那一段标黄。没有 ``freshness`` 的页面数据
# (12-11 之前的)不出这一行、不加它的样式, 和以前一个字不差。
FRESH_STALE_DAYS = 30
FRESH_LAST = "团队规则最后新记："
FRESH_NONE = "还没有"
FRESH_TODAY = "今天"
# 2026-12-13(WD-4): 「共享基线」写手看不懂, 前面加上「项目底稿」; 背景卡进简报的开关关着(``card_in_brief`` 是 False)时
# 写手写稿时看不到卡, 那一段写 FRESH_CARD_OFF, 不写「有」(没有这一项的页面数据照旧写有 / 没有); 本周方向那一段只在
# core 给了 ``weekly_direction`` 时出(团队规则里有「评论区：本周方向」那条, 见 core._rules_page_weekly_rule)。
FRESH_BASELINE = "项目底稿（共享基线）："
FRESH_CARD = "背景卡："
FRESH_CARD_OFF = "还没给写手打开"
FRESH_DIRECTION = "本周方向："
FRESH_UNREAD = "这次没读到"
FRESH_ERROR = "这个项目多久没更新：这次没读到，刷新页面再看。"
GOV_TITLE = "规则池治理建议"
GOV_LEAD = "这个项目生效中的规则已有 {n} 条，建议先做一次规则池瘦身（只读统计，不会自动改规则）。"
GOV_DUP = "重复 / 近似规则 {clusters} 组，可归档 {retire} 条"
GOV_CONFLICT = "疑似冲突 {n} 处"
GOV_NONE = "暂未发现明显的重复或冲突。"
# D-233 U8: 折叠摘要把三项计数直接写在标题后面, 计数一律按全量算(明细只列前 GOV_LIST_MAX 组 / 处, 截断不改总数);
# 可归档按去重后的候选 ID 算。三项全零和「这次没核验成」各有一句, 后者不补零。
GOV_SUMMARY = GOV_TITLE + "（重复 {clusters} 组 · 可归档 {retire} 条 · 疑似冲突 {conflicts} 处）"
GOV_SUMMARY_NONE = GOV_TITLE + "（生效 {n} 条 · 暂无明显重复或冲突）"
GOV_SUMMARY_UNKNOWN = GOV_TITLE + "（暂无法核验）"
GOV_UNKNOWN = "这次没能核验规则池里的重复和冲突，请刷新页面再看。"
GOV_MORE_CLUSTERS = "另有 {n} 组没有列出来。"
GOV_MORE_CONFLICTS = "另有 {n} 处没有列出来。"
GOV_LIST_MAX = 12
_GOV_CSS = """
.gov{margin:0 0 18px;padding:10px 16px;background:var(--card);border:1px solid var(--line);border-radius:8px;color:var(--sub);font-size:14px}
.gov summary{cursor:pointer;font-weight:600}
.gov ul{margin:6px 0 0;padding-left:1.2rem}
.gov li{overflow-wrap:anywhere;margin:2px 0}
.gov code{padding:1px 6px;border-radius:4px;background:var(--head-bg);font-variant-numeric:tabular-nums}""".rstrip()
_FRESH_CSS = """
:root{--warn-bg:#fff3d6;--warn:#7a4f00}
@media (prefers-color-scheme:dark){:root{--warn-bg:#3d2f0b;--warn:#f2c35a}}
.fresh{margin:0 0 18px;padding:10px 16px;background:var(--card);border:1px solid var(--line);border-radius:8px;color:var(--sub);font-size:14px;text-align:center;font-variant-numeric:tabular-nums}
.fresh .stale{padding:1px 8px;border-radius:6px;background:var(--warn-bg);color:var(--warn);font-weight:600}""".rstrip()


def _fresh_yes(value) -> str:
    return "有" if value is True else "没有" if value is False else FRESH_UNREAD


def _fresh_last(iso, days) -> tuple[str, bool]:
    """「团队规则最后新记：约 MM-DD（N 天前）」和要不要标黄。今年是哪年按那天加 ``days`` 天算(不看服务器的钟, 同一份数据
    出同一行字): 不是今年的带上年份; ``days`` 不对就写全日期、不写几天前、不标黄。日期读不出来写「这次没读到」。"""
    if not iso:
        return FRESH_LAST + FRESH_NONE, False
    try:
        day = datetime.strptime(str(iso), "%Y-%m-%d")
    except (TypeError, ValueError):
        return FRESH_LAST + FRESH_UNREAD, False
    if not (isinstance(days, int) and not isinstance(days, bool) and days >= 0):
        return f"{FRESH_LAST}约 {day:%Y-%m-%d}", False
    try:
        same_year = (day + timedelta(days=days)).year == day.year
    except OverflowError:
        same_year = False
    shown = f"{day:%m-%d}" if same_year else f"{day:%Y-%m-%d}"
    ago = FRESH_TODAY if days == 0 else f"{days} 天前"
    return f"{FRESH_LAST}约 {shown}（{ago}）", days > FRESH_STALE_DAYS


def _fresh_line(fresh: dict) -> str:
    """页头下面那一行: 团队规则最后新记 · 项目底稿（共享基线） · 背景卡 · 本周方向。字都过 _e。"""
    if fresh.get("error"):
        return f"<p class=\"fresh\">{_e(FRESH_ERROR)}</p>"
    parts: list[tuple[str, bool]] = [_fresh_last(fresh.get("team_rule_last_added"), fresh.get("days_since"))]
    if "has_shared_baseline" in fresh:
        parts.append((FRESH_BASELINE + _fresh_yes(fresh["has_shared_baseline"]), False))
    card = FRESH_CARD_OFF if fresh.get("card_in_brief") is False else _fresh_yes(fresh.get("has_background_card"))
    parts.append((FRESH_CARD + card, False))
    direction = str(fresh.get("weekly_direction") or "").strip()
    if direction:
        parts.append((FRESH_DIRECTION + direction, False))
    return ("<p class=\"fresh\">"
            + " · ".join(f"<span class=\"stale\">{_e(t)}</span>" if stale else f"<span>{_e(t)}</span>"
                         for t, stale in parts)
            + "</p>")


def _rules_block(title: str, hint: str, rules: list[dict], days: int = 30, *, editing: bool = False,
                 mute_until=None) -> str:
    return (f"<section class=\"sheet blk\"><h2>{_e(title)}({len(rules)} 条)</h2><p class=\"hint\">{_e(hint)}</p>"
            + ("".join(_rule_html(r, days, editing=editing, mute_until=mute_until) for r in rules) if rules
               else "<p class=\"empty\">现在没有。</p>") + "</section>")


def _tags_block(tags) -> str:
    head = "<section class=\"sheet blk\"><h2>交付稿的话题</h2>"
    if not isinstance(tags, dict):
        return head + "<p class=\"empty\">这个项目没有交付模板: 话题照上面的规则写。</p></section>"
    if tags.get("broken"):
        return head + "<p class=\"empty\">交付模板现在读不出来, 请截图发 owner。</p></section>"
    if tags.get("unmanaged"):
        return head + "<p class=\"empty\">这个项目的交付模板不管话题: 话题照上面的规则写。</p></section>"
    conds = [c for c in tags.get("conditional") or [] if isinstance(c, dict)]
    cond = "; ".join("标题或正文提到" + "".join(f"「{w}」" for w in c.get("when_any") or []) + f"时加 #{c.get('add')}"
                     for c in conds) or "没有"
    rows = [("每篇自己写", f"{tags.get('content')} 个话题"),
            ("固定话题(每篇都带)", _hashtags(tags.get("fixed"))),
            ("锁定的固定话题(负责人锁的, 对话里去不掉)", _hashtags(tags.get("locked"))),
            ("按条件加的话题(负责人定的)", cond)]
    log = [e for e in tags.get("log") or [] if isinstance(e, dict)]
    out = [head, "<p class=\"hint\">每篇带几个话题、固定带哪几个, 交付稿按这里的设置拼; 上面的规则里写了别的个数或固定话题的, "
                 "以这里为准。话题该写什么内容照规则。</p><ul class=\"kv\">",
           "".join(f"<li><b>{_e(k)}</b>{_e(v)}</li>" for k, v in rows), "</ul><h3>最近的改动</h3>"]
    if log:
        out.append("<ul class=\"log\">")
        for e in log:
            when = _beijing(e.get("at"))
            stamp = f"{_day(e.get('at'))} {when:%H:%M}" if when else "时间不详"
            who = str(e.get("by") or "").strip() or "不详"
            what = "; ".join(str(c) for c in e.get("changes") or []) or "没有记下改了什么"
            out.append(f"<li>{_e(stamp)} · {_e(who)}: {_e(what)}</li>")
        out.append("</ul>")
    else:
        out.append("<p class=\"empty\">还没有人在对话里改过。</p>")
    out.append("<p class=\"hint\">要改每篇写几个话题、固定带哪几个, 在写作台的对话里直接说(比如「这个项目以后每篇写 4 个话题」); "
               "锁定的和按条件加的找负责人。</p></section>")
    return "".join(out)


def _gov_id(value) -> str:
    return _e(str(value or "")[:8])


# 冲突明细开头的部位代号(ruleaudit._max_len_conflict 的「body 上限 …」, 也会拼在 hard_soft_masking 的明细里)换成中文;
# 只在这一页换, ruleaudit 和 CLI 的输出不动。
_GOV_PART_RE = re.compile(r"(^|; )(body|title|comments) ")
_GOV_PART_CN = {"body": "正文", "title": "标题", "comments": "评论"}


def _gov_detail(value) -> str:
    """冲突明细(未转义): 每一段开头的 body / title / comments 换成 正文 / 标题 / 评论, 别的原样。"""
    return _GOV_PART_RE.sub(lambda m: m.group(1) + _GOV_PART_CN[m.group(2)], str(value or ""))


def _gov_items(value) -> list:
    """明细里的一个列表(``retire`` / ``rule_ids``): 不是列表就当空的, 不去切字符串或字典。"""
    return list(value) if isinstance(value, (list, tuple)) else []


def _gov_verified(gov: dict) -> bool:
    """这份治理数据是不是一次成功的核验(``ruleaudit.audit_rules`` 的原样回包)。

    门槛是 core.rules_page_data 那边定的(规则池 >= 30 条才带 ``governance``): 带了却凑不出能算的数, 就是「已达门槛但这次
    没核验成」, 页面上写「暂无法核验」, 缺的项一律不当 0。"""
    if not isinstance(gov, dict):
        return False
    if any(gov.get(k) for k in ("error", "failed", "unavailable")):
        return False
    if gov.get("ok") is False or str(gov.get("status") or "").strip().lower() in ("error", "failed", "unavailable"):
        return False
    total = gov.get("total")
    if not (isinstance(total, int) and not isinstance(total, bool) and total >= 0):
        return False
    for key in ("duplicate_clusters", "conflicts"):
        items = gov.get(key)
        if not isinstance(items, list) or any(not isinstance(c, dict) for c in items):
            return False
    retire = gov.get("retire_candidates")
    return isinstance(retire, list) and all(isinstance(x, str) for x in retire)


def _governance_block(gov: dict) -> str:
    """D-232 W2: 规定页顶部的折叠式治理建议(只读; 项目规则池 >= 30 条时 core.rules_page_data 才带 ``governance``)。

    D-233 U8: 折叠摘要按全量计数 —— duplicate_clusters 的组数、retire_candidates 去重后的候选数、conflicts 的处数, 明细截断到
    前 GOV_LIST_MAX 项也不改总数; 三项全零(且核验成功)才写「生效 N 条 · 暂无明显重复或冲突」, 核验不成写「暂无法核验」不补零;
    低于门槛 core 不带这个键, 这里一个字不出。纯服务端渲染: 没有脚本、没有内联样式、没有归档入口、没有任何写操作。
    D-234: 冲突那一行不露 type 代号, 写 ruleaudit 给 CLI 定的那句固定中文说明; 明细开头的部位代号换成中文(_gov_detail)。"""
    if not isinstance(gov, dict):
        return ""
    if not _gov_verified(gov):
        return (f"<details class=\"gov\"><summary>{_e(GOV_SUMMARY_UNKNOWN)}</summary>"
                f"<p class=\"hint\">{_e(GOV_UNKNOWN)}</p></details>")
    clusters = gov["duplicate_clusters"]
    conflicts = gov["conflicts"]
    n = gov["total"]
    retire_n = len({x for x in gov["retire_candidates"] if x})          # 去重后的候选 ID 数
    if not clusters and not conflicts and not retire_n:
        summary = GOV_SUMMARY_NONE.format(n=n)
    else:
        summary = GOV_SUMMARY.format(clusters=len(clusters), retire=retire_n, conflicts=len(conflicts))
    lines = [f"<p class=\"hint\">{_e(GOV_LEAD.format(n=n))}</p>"]
    if clusters:
        lines.append(f"<p>{_e(GOV_DUP.format(clusters=len(clusters), retire=retire_n))}</p><ul>")
        for c in clusters[:GOV_LIST_MAX]:
            keep = _gov_id(c.get("keep"))
            retire = _gov_items(c.get("retire"))
            rest = "、".join(_gov_id(x) for x in retire[:8])
            more = " 等" if len(retire) > 8 else ""
            lines.append(f"<li>保留 <code>{keep}</code>，可归档 <code>{rest}</code>{_e(more)}</li>")
        lines.append("</ul>")
        if len(clusters) > GOV_LIST_MAX:
            lines.append(f"<p class=\"hint\">{_e(GOV_MORE_CLUSTERS.format(n=len(clusters) - GOV_LIST_MAX))}</p>")
    if conflicts:
        from . import ruleaudit                     # 冲突类型的中文说明和 CLI 用同一份(只在有冲突时才用得上)
        lines.append(f"<p>{_e(GOV_CONFLICT.format(n=len(conflicts)))}</p><ul>")
        for c in conflicts[:GOV_LIST_MAX]:
            ids = "、".join(_gov_id(x) for x in _gov_items(c.get("rule_ids"))[:4])
            kind = ruleaudit.public_conflict(c)["description"]     # 写手看不懂 max_len_conflict 这类代号
            detail = _gov_detail(c.get("detail"))
            lines.append(f"<li>{_e(kind)}（<code>{ids}</code>）：{_e(detail[:160])}</li>")
        lines.append("</ul>")
        if len(conflicts) > GOV_LIST_MAX:
            lines.append(f"<p class=\"hint\">{_e(GOV_MORE_CONFLICTS.format(n=len(conflicts) - GOV_LIST_MAX))}</p>")
    if not clusters and not conflicts and not retire_n:
        lines.append(f"<p class=\"empty\">{_e(GOV_NONE)}</p>")
    return (f"<details class=\"gov\"><summary>{_e(summary)}</summary>"
            + "".join(lines) + "</details>")


def render_rules(page: dict, nonce: str | None = None) -> str:
    """「本项目的规定」那一页的数据(``core.rules_page_data`` 的结果) → 一整份 HTML。没有脚本。没有 ``edit`` 的(v2 / v3
    令牌)只读: 没有表单、没有按钮(字在 2026-12-13 WD-3 改过一次, 见下)。带 ``edit`` 的(v4, 2026-12-10)多: 顶上那一行换成能在这里改、
    别转给别人, ``edit.result`` 是认识的代号时出一句结果, 能改的那几条下面是停用 / 恢复的表单, 页脚换一句; 带 ``recent``
    的(2026-12-11)在软规则后面、话题前面多「最近改过的」一块。带 ``freshness`` 的(2026-12-11, §3.54)页头下面多「多久没
    更新」那一行(_fresh_line)和它的样式; 不带的一个字不变。2026-12-13(WD-3): 页头下面只留一句 USE_LEAD, 状态和「用没用上」
    的两段长说明收进软规则后面一个默认关着的 <details>。``nonce`` 同 ``render``。库里来的字全部转义。"""
    nonce = nonce or secrets.token_urlsafe(16)
    project = str(page.get("project") or "").strip() or "写作台"
    rules = [r for r in page.get("rules") or [] if isinstance(r, dict)]
    hard = [r for r in rules if r.get("severity") == "hard"]
    soft = [r for r in rules if r.get("severity") != "hard"]
    until = _beijing(page.get("expires_at"))
    edit = page.get("edit") if isinstance(page.get("edit"), dict) else None
    editing = edit is not None
    mute_until = (edit or {}).get("mute_until")
    sub = (list(EDIT_SUB) if editing else ["只能看, 不能在这里改"]) \
        + ([f"链接到 {until.month} 月 {until.day} 日前有效"] if until else [])
    result_code = str((edit or {}).get("result") or "")
    result = EDIT_RESULTS.get(result_code) if editing else None
    result_class = ("result ok" if result_code in RESULT_OK else "result err" if result_code in RESULT_ERR
                    else "result")
    comments = [str(x) for x in page.get("comments") or [] if str(x).strip()]
    base = page.get("baseline") if isinstance(page.get("baseline"), dict) else {}
    chars = int(base.get("chars") or 0)
    use = page.get("use") if isinstance(page.get("use"), dict) else {}
    days = int(use.get("days") or 30)
    # 「用没用上」怎么算, 整页说一次(只在有规则带着这一行时说): 页头下面一句 USE_LEAD, 长的 USE_HINT 收进两块规则后面
    # 那个默认关着的「这些说法是什么意思」(WD-3), 和状态那段说明放在一起
    use_on = bool(use) and any(isinstance(r.get("use"), dict) for r in rules)
    use_lead = f"<p class=\"hint\">{_e(USE_LEAD.format(days=days))}</p>" if use_on else ""
    use_hint = (f"<p class=\"hint\">{_e(USE_HINT.format(cap=int(use.get('cap') or 0), days=days))}</p>"
                if use_on else "")
    more = (f"<details class=\"sheet blk more\"><summary>{_e(MORE_SUMMARY)}</summary>"
            f"<p class=\"hint\">{_e(_RULE_STATE_HINT)}</p>{use_hint}</details>")
    fresh = page.get("freshness") if isinstance(page.get("freshness"), dict) else None
    governance = _governance_block(page.get("governance"))
    body = ["<main class=\"wrap single rules\">",
            f"<header class=\"top\"><span class=\"pill\">{_e(project)}</span><h1>本项目的规定</h1>",
            "<p class=\"sub\">" + "".join(f"<span>{_e(x)}</span>" for x in sub) + "</p></header>"
            + (_fresh_line(fresh) if fresh is not None else "")
            + (f"<p class=\"{result_class}\" role=\"status\">{_e(result)}</p>" if result else "") + use_lead
            + governance,
            _rules_block("硬约束", HARD_HINT, hard, days, editing=editing, mute_until=mute_until),
            _rules_block("软规则", SOFT_HINT, soft, days, editing=editing, mute_until=mute_until),
            more]
    if editing and isinstance(page.get("recent"), dict):
        body.append(_recent_block(page["recent"]))
    if editing and page.get("card"):
        body.append(_writer_card(page["card"]))
    body += [_tags_block(page.get("tags")),
             "<section class=\"sheet blk\"><h2>评论</h2>"
             + ("<ul class=\"kv\">" + "".join(f"<li>{_e(x)}</li>" for x in comments) + "</ul>" if comments
                else "<p class=\"empty\">这个项目没有另外定评论的条数和配比。</p>")
             + "<p class=\"hint\">要改一组评论里提品牌、中性、短评各占几成, 在写作台的对话里直接说。</p></section>",
             "<section class=\"sheet blk\"><h2>项目总要求</h2>"
             "<p class=\"hint\">负责人建项目时写下的整体要求(不是一条规则), 每次写稿都带着; 要改找负责人。</p>"
             + (f"<ul class=\"kv\"><li><b>有内容</b>共 {chars} 字</li><li><b>开头</b>"
                f"{_e(str(base.get('head') or '') + ('…' if base.get('more') else ''))}</li></ul>" if chars
                else "<p class=\"empty\">没有内容。</p>") + "</section>",
             (f"<p class=\"foot\">{_e(EDIT_FOOT)}</p>" if editing else
              "<p class=\"foot\">这一页只能看。要改哪一条, 把它下面那一句复制回写作台的对话里; 改完刷新这个页面, 看到的就是最新的。</p>")
             + "</main>"]
    css = _RULES_CSS + _RULES_EDIT_CSS if editing else _RULES_CSS
    if governance:
        css += _GOV_CSS
    if editing and page.get("card"):
        css += """
        .writer-card details {border-bottom:1px solid var(--line);padding:.8rem 0}
        .writer-card summary {cursor:pointer;overflow-wrap:anywhere}
        .writer-card select {max-width:100%;font:inherit;min-height:34px;padding:4px 8px;border:1px solid var(--btn-line);border-radius:8px;background:var(--btn);color:var(--text)}
        .writer-card p {overflow-wrap:anywhere}
        .writer-card .act {display:flex;flex-wrap:wrap;gap:.5rem;margin:.6rem 0}
        .writer-card textarea {width:100%;box-sizing:border-box;padding:.6rem;font:inherit;
            border:1px solid var(--btn-line);border-radius:8px;background:var(--btn);color:var(--text);resize:vertical}
        """
    return _doc(f"{project} · 本项目的规定", "\n".join(body), nonce, script=False,
                css=css + _FRESH_CSS if fresh is not None else css)


ERROR_STATUS = 404
BUSY_STATUS = 503


def error_page(nonce: str | None = None) -> str:
    """链接不对 / 过期 / 找不到那一批: 都是这一页、同一个状态码(``ERROR_STATUS``), 不说是哪一种。

    页面上叫写手做的两件事都是做得到的: 链接没贴全的, 对话里原来那一行还在, 重新复制; 过期了的, 写作台没有「给旧稿子
    补发一个链接」这一步(链接只在存稿的回包里发), 改任意一篇之后的回包里有新的。"""
    return _doc("链接打不开", "<main class=\"msg\"><h1>这个链接打不开了</h1>"
                "<p>链接可能不完整, 或者已经过期。先回到写作台, 把原来那一行链接完整地再复制一次; 还是打不开, 多半是"
                "过期了: 稿子都还在, 让写作台改其中任意一篇, 改好的那次会带一个新的链接。打不开的是项目规定那一页的话, "
                "在写作台里再问一次这个项目有哪些规定, 回答里会带一个新的链接。</p></main>",
                nonce or secrets.token_urlsafe(16), script=False)


def busy_page(nonce: str | None = None) -> str:
    """读库慢了 / 读不出来(``BUSY_STATUS``): 链接本身没问题, 过一会儿再开。批次页和规定页共用这一页, 字不提「稿子」。"""
    return _doc("页面暂时打不开", "<main class=\"msg\"><h1>页面暂时打不开</h1>"
                "<p>内容都还在, 只是这会儿没读出来。过一会儿刷新一下。</p></main>",
                nonce or secrets.token_urlsafe(16), script=False)


def headers(nonce: str, *, forms: bool = False) -> dict[str, str]:
    """页面(连同两张出错页)的响应头: 只许这一页自己带 nonce 的样式和脚本, 别的一概不许加载、不许被嵌、不许被收录、
    不许缓存、跳出去不带来源。``img-src data:`` 只为页面里那个空的图标(不发请求); 别的图片照样加载不了。
    ``forms``(2026-12-10, 只有 v4 的规定页): 只把 ``form-action 'none'`` 换成 ``'self'``, 表单只许交回这个站自己, 别的一样。"""
    action = "'self'" if forms else "'none'"
    return {
        "Content-Security-Policy": (f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; img-src data:; "
                                    f"base-uri 'none'; form-action {action}; frame-ancestors 'none'"),
        "X-Robots-Tag": "noindex, nofollow",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }


def _writer_card(data: dict) -> str:
    """v4 only. All changes use the existing signed POST path without script."""
    parts = ['<section class="sheet blk writer-card"><h2>背景卡（只对你）</h2>']
    if data.get("unavailable"):
        return parts[0] + '<p class="hint">这次没读到背景卡，请稍后刷新。</p></section>'

    def form(op, label, key="", value="", cap=0, choices=()):
        fields = {"op": op, "line": key, "stamp": data["stamp"]}
        hidden = "".join(f'<input type="hidden" name="{k}" value="{_e(v)}">' for k, v in fields.items())
        area = (f'<textarea name="text" rows="2" maxlength="{cap}" aria-label="{_e(label)}" required>'
                f'{_e(value)}</textarea>') if cap else ""
        if choices:
            options = "".join(f'<option value="{_e(code)}"{" selected" if code == value else ""}>{_e(title)}</option>'
                              for code, title in choices)
            area = f'<select name="text" aria-label="{_e(label)}">{options}</select>'
        return f'<form method="post" class="act">{hidden}{area}<button type="submit">{_e(label)}</button></form>'

    parts.append(f'<p class="hint">团队第 {_e(data["version"])} 版。修改只用于你自己的写作，不影响运营和同事。'
                 '红线必须保留，只能改建议说法。事实中的数字要与原文一致。</p>')
    for row in data["rows"]:
        key = row["key"]
        status = " · 已停用" if row["off"] else " · 已改" if row["changed"] else ""
        display = dict(row["choices"]).get(row["text"], row["text"])
        parts.append(f'<details><summary>{_e(row["label"])}{status} · {_e(display)}</summary>')
        if not row["off"]:
            parts.append(form("card_change", "改字", key, row["text"], row["cap"], row["choices"]))
        if not row["locked"]:
            parts.append(form("card_on" if row["off"] else "card_off", "恢复" if row["off"] else "停用", key))
        if row["changed"]:
            parts.append(form("card_reset", "改回团队的", key))
        parts.append("</details>")
    if data["stale"]:
        parts.append("<h3>团队这一版改了的</h3><p>这些旧改动已不生效。请对照新内容，再决定要不要重新改。</p>")
        for key, old, new in data["stale"]:
            parts.append(f'<p>{_e(old)} → {_e(new or "已停用")}</p>' + form("card_reset", "移除旧改动", key))
    parts.append('<h3>我的补充</h3><p class="hint">最多五行，每行 60 字。评论工具不使用这里的内容。</p>')
    for key, text in data["extras"]:
        parts.append(f'<p>{_e(text)}</p>' + form("card_delete", "删掉", key))
    if data["remaining"]:
        parts.append(form("card_add", "加一行", cap=data["max_text"]))
    return "".join(parts) + "</section>"
