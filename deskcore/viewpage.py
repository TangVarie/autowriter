"""deskcore/viewpage.py — 一批稿子排好版的页面(2026-11-12)。

写手那边要的是一张排好版的页面: 一篇一行, 稿子像一篇真帖那样摆在中间(标题、分好段的正文、话题), 第几篇和封面文案在左边,
评论在右边。每一页怎么排、哪些话放在哪, 见 docs/deskcore.md §3.66(12-22, TV D-277: 靠位置、大小、颜色说清楚, 不靠说明字)。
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
                "copy_body": body.strip(),               # 只拿正文(2026-12-24): 摘掉末尾那行话题的, 段落之间的空行照留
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


# 2026-12-24 起是线上设计系统 v7.0 的色和尺寸(以前是一套蓝的)。四条规矩, 改样子时照着来:
#   · 墨底白字 = 要按的那一个(暗色里是青底墨字), 一屏只有一块; 青底墨字 = 现在在这一篇 / 开着; 亮橘 = 要处理的标记。
#   · 青不写字、不画细线; 写在浅底上的青字用 --deep, 橘字用 --warn。
#   · 不用渐变、阴影、毛玻璃、胶囊; 不给圆角块的某一边单独加粗。圆角: 容器 12, 控件 8, 嵌一层减 4。
#   · 字体只用系统自带的: 响应头不许加载字体(没有 font-src), 为字体去改 CSP 不值得。
_CSS = """
:root{--radius-container:12px;--radius-control:8px;--bg:#f4f5f5;--card:#fff;--line:rgba(20,20,20,.1);
--text:rgba(0,0,0,.9);--sub:rgba(0,0,0,.65);--faint:rgba(0,0,0,.55);
--primary:#141414;--on-primary:#fff;--field-brand:#7ed1cd;--on-field:#141414;--tint:#e9f7f6;--deep:#0b6b66;--hot:#ff6a2b;
--head-bg:rgba(0,0,0,.045);--btn:#fff;--btn-line:rgba(20,20,20,.2);--reader:rgba(20,20,20,.16);
--warn-bg:#fff0e8;--warn:#a83a0b;--err:#b02330;--ease-out:cubic-bezier(0,0,.58,1)}
@media (prefers-color-scheme:dark){:root{--bg:#101212;--card:#1c2020;--line:rgba(255,255,255,.1);
--text:rgba(255,255,255,.92);--sub:rgba(255,255,255,.7);--faint:rgba(255,255,255,.55);
--primary:#7ed1cd;--on-primary:#101212;--on-field:#101212;--tint:#17302f;--deep:#9adfdb;
--head-bg:rgba(255,255,255,.06);--btn:#1c2020;--btn-line:rgba(255,255,255,.24);--reader:rgba(255,255,255,.2);
--warn-bg:#3a2417;--warn:#ffb08c;--err:#ff9a9e}}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%;scrollbar-gutter:stable}
:lang(zh){text-autospace:normal;text-spacing-trim:trim-start}
button,time,.n,.badge,.chip,.say{text-autospace:no-autospace}
h1,h2,h3{text-wrap:balance}
p,li{text-wrap:pretty}
body{margin:0;background:var(--bg);color:var(--text);overflow-wrap:anywhere;
font:16px/1.75 "PingFang SC","Hiragino Sans GB","Noto Sans CJK SC","Microsoft YaHei",-apple-system,system-ui,sans-serif}
.wrap{max-width:1280px;margin:0 auto;padding:40px 32px 80px}
.wrap.single{max-width:960px}
.top{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px 24px;margin-bottom:24px}
h1{margin:0;font-size:32px;line-height:1.3;font-weight:800}
.n{color:var(--faint);font-weight:400;font-variant-numeric:tabular-nums}
h1 .n{margin-left:12px;font-size:20px}
.now{display:flex;flex-wrap:wrap;align-items:center;gap:8px;color:var(--sub);font-size:14px;font-variant-numeric:tabular-nums}
.now time{margin-right:8px}
.stale{padding:4px 12px;border-radius:var(--radius-control);background:var(--warn-bg);color:var(--warn);font-weight:600}
.go{display:none;position:sticky;top:8px;z-index:3;gap:4px;width:fit-content;max-width:100%;margin-bottom:24px;padding:4px;border:1px solid var(--line);border-radius:var(--radius-container);background:var(--card)}
.js .go{display:flex}
.nums{position:relative;display:flex;gap:4px;min-width:0;overflow-x:auto;scrollbar-width:none}
.nums::-webkit-scrollbar{display:none}
.go button{position:relative;flex:none;min-width:36px;height:40px;padding:0 4px;border:0;border-radius:var(--radius-control);background:none;color:var(--sub);font:inherit;font-weight:600;font-variant-numeric:tabular-nums;cursor:pointer}
.go button::before{content:attr(data-t)}
.go button:hover{background:var(--head-bg);color:var(--text)}
.go button[aria-current]{background:var(--field-brand);color:var(--on-field)}
.go .new::after{content:"";position:absolute;top:4px;right:4px;width:8px;height:8px;border-radius:50%;background:var(--hot)}
.go button:focus-visible{outline:2px solid var(--primary);outline-offset:-2px}
.row{display:grid;grid-template-columns:200px minmax(0,1.8fr) minmax(0,1fr);gap:0 32px;scroll-margin-top:80px}
.single .row{grid-template-columns:200px minmax(0,1fr)}
.row+.row{margin-top:48px}
.meta{position:sticky;top:80px;align-self:start}
.badge{margin:0;color:var(--sub);font-size:14px;line-height:1.6}
.badge b{display:inline-block;width:100%;color:var(--text);font-size:20px;font-weight:700;line-height:1.4;font-variant-numeric:tabular-nums}
.new .badge::after{content:"刚改过";display:block;width:fit-content;margin-top:8px;padding:0 8px;border-radius:calc(var(--radius-control) - 4px);background:var(--warn-bg);color:var(--warn);font-weight:600}
.do{display:none;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;margin-top:16px}
.js .do{display:grid}
.do [data-kind="post"]{grid-column:1/-1}
.post{align-self:start;padding:32px;background:var(--card);border:1px solid var(--line);border-radius:var(--radius-container);transition:background-color 160ms var(--ease-out)}
h2{margin:0;font-size:20px;line-height:1.5;font-weight:700}
.post h2{font-size:26px;line-height:1.4;font-weight:800;text-wrap:pretty}
.mk,.badge i{display:inline-block;width:1px;height:1em;margin-right:-1px;overflow:hidden;white-space:pre;vertical-align:top}
.post .body{margin-top:16px;border-radius:var(--radius-container);font-size:18px;line-height:1.8}
.post .body p{margin:0 0 16px}
.post .body p:last-child{margin:0}
.end{display:flex;align-items:baseline;justify-content:space-between;gap:16px;margin-top:16px}
.tags{margin:0;color:var(--deep);font-weight:600}
.count{flex:none;margin-left:auto;color:var(--faint);font-size:14px;font-weight:400;font-variant-numeric:tabular-nums}
h2 .count{margin-left:12px}
.count::before,.me::before{content:attr(data-t)}
.post h2,.tags{border-radius:var(--radius-control)}
.post h2,.post .body,.tags{transition:background-color 160ms var(--ease-out)}
.row:has(.do [data-kind="title"]:is(:focus-visible,.done)) h2,.row:has(.do [data-kind="body"]:is(:focus-visible,.done)) .post .body,.row:has(.do [data-kind="tags"]:is(:focus-visible,.done)) .tags,.row:has(.do [data-kind="post"]:is(:focus-visible,.done)) .post{background:var(--tint)}
@media (hover:hover){.row:has(.do [data-kind="title"]:hover) h2,.row:has(.do [data-kind="body"]:hover) .post .body,.row:has(.do [data-kind="tags"]:hover) .tags,.row:has(.do [data-kind="post"]:hover) .post{background:var(--tint)}}
.side{padding-top:4px}
.side>.copy{position:relative;z-index:1;float:right;margin:-4px 0 8px 12px}
.cmt{position:relative;margin:0 0 16px;padding:0 32px 0 40px;font-size:16px;line-height:1.7}
.who{display:inline-block;position:relative;width:28px;height:28px;margin:0 12px 0 -40px;overflow:hidden;border-radius:50%;background:var(--reader);vertical-align:top;color:var(--text);text-indent:40px;white-space:nowrap}
.who::before,.who::after{content:"";position:absolute;left:50%;border-radius:50%;background:var(--bg);transform:translateX(-50%)}
.who::before{top:6px;width:9px;height:9px}
.who::after{top:17px;width:18px;height:18px}
.cmt.author{margin-left:40px}
.author .who{background:var(--sub);color:var(--card)}
.me{margin-right:8px;padding:0 8px;border-radius:calc(var(--radius-control) - 4px);background:var(--head-bg);color:var(--sub);font-size:12px;font-style:normal}
.copy{display:none;flex:none;align-items:center;justify-content:center;gap:8px;-webkit-user-select:none;user-select:none;min-width:80px;min-height:40px;padding:4px 12px;border:1px solid var(--btn-line);border-radius:var(--radius-control);background:var(--btn);color:var(--text);font:inherit;font-size:14px;font-weight:600;line-height:1.5;white-space:nowrap;cursor:pointer;transition:background-color 120ms var(--ease-out)}
.js .copy{display:inline-flex}
.copy:hover{border-color:var(--primary)}
.copy:active{transform:scale(.98)}
.do .copy{min-width:0;padding:4px 8px}
.do [data-kind="post"]{min-height:44px;font-size:16px}
.on .do [data-kind="post"]{border-color:transparent;background:var(--primary);color:var(--on-primary)}
.copy.done,.on .do .copy.done{border-color:transparent;background:var(--field-brand);color:var(--on-field)}
.copy:focus-visible{outline:2px solid var(--primary);outline-offset:2px}
.one.copy{position:relative;width:44px;min-width:44px;min-height:32px;margin:-4px -44px -4px 0;padding:0;border:0;background:none;color:var(--faint);font-size:0;vertical-align:middle}
.one::before,.one::after{content:"";position:absolute;width:10px;height:10px;border:1.5px solid currentColor;border-radius:calc(var(--radius-control) - 4px)}
.one::before{left:14px;top:9px}
.one::after{left:10px;top:13px;background:var(--bg)}
.one.copy:hover{color:var(--text)}
.one.copy.done,.one.copy.bad{font-size:12px}
.one.copy.bad{width:auto}
.one.done::before,.one.done::after,.one.bad::before,.one.bad::after{display:none}
.clip{position:fixed;top:0;left:-9999px;opacity:0}
.foot{margin:32px 0 0;text-align:center;color:var(--sub)}
.msg{max-width:560px;margin:16vh auto 0;padding:32px}
.msg h1{margin:0 0 24px;font-size:40px;line-height:1.25}
.msg p{margin:0;font-size:18px;color:var(--sub)}
.msg ol{margin:0;padding:0;list-style:none;counter-reset:s}
.msg li{position:relative;padding-left:48px;font-size:18px;counter-increment:s}
.msg li::before{content:counter(s);position:absolute;left:0;top:0;width:32px;height:32px;border-radius:var(--radius-control);background:var(--field-brand);color:var(--on-field);font-weight:700;line-height:32px;text-align:center}
.msg li+li{margin-top:24px}
.msg dl{display:grid;grid-template-columns:auto minmax(0,1fr);gap:8px 16px;margin:12px 0 0;font-size:16px}
.msg dt{color:var(--sub)}
.msg dd{margin:0}
@media (hover:hover) and (min-width:961px){.on .do [data-key]:not(.done)::after,.now [data-key]::after{content:attr(data-key);color:var(--faint);font-size:12px;font-weight:600}
.on .do [data-kind="post"]:not(.done)::after{color:inherit;opacity:.7}}
@media (max-width:960px){.wrap,.wrap.single{max-width:680px;padding:24px 16px 32px}h1{font-size:28px}h1 .n{font-size:16px}.top{margin-bottom:12px}.now{flex:1 0 100%}.now time{margin-right:auto}
.go{margin-bottom:16px}
.row,.single .row{display:flex;flex-direction:column}.row+.row{margin-top:40px}
.meta{display:contents}.badge{padding:0 0 8px}.badge b{width:auto}.badge i{width:auto;margin:0;font-style:normal;overflow:visible;vertical-align:baseline}
.new .badge::after{display:inline-block;margin:0 0 0 8px;vertical-align:2px}
.post{order:1;align-self:stretch;padding:24px 20px}.post h2{font-size:22px}.post .body{font-size:16px}
.side{order:2;padding:20px 0 4px}.side:not(:has(.cmt)){display:none}
.do{order:3;position:sticky;bottom:0;z-index:2;grid-template-columns:auto repeat(3,minmax(0,1fr)) minmax(96px,1.6fr);align-items:center;margin:12px -16px 0;padding:8px 16px calc(8px + env(safe-area-inset-bottom));background:var(--card);border-top:1px solid var(--line)}
.do::before{content:attr(data-n);font-size:14px;font-weight:600;font-variant-numeric:tabular-nums}
.do .copy{min-height:44px;padding:4px}.do .copy:not([data-kind="post"]){border-color:transparent;background:var(--head-bg)}.do .copy.done{background:var(--field-brand)}
.do [data-kind="post"]{grid-column:auto;order:1;min-height:52px}}
@media (pointer:coarse){.go button{min-width:44px;height:44px}.copy,.one.copy{min-height:44px}.one.copy{margin:-12px -44px -12px 0}.one::before{top:15px}.one::after{top:19px}}
@media (prefers-reduced-motion:reduce){*,*::before,*::after{transition-duration:.01ms!important}}
""".strip()

# 封面文案(2026-12-02): 画成一张竖版封面, 一看就是封面上的大字, 不用再写「封面文案」。字由 content:attr(data-t) 画(同 .count),
# 换行照显示; 全称在 aria-label 里
_COVER_CSS = """
.cover-line{position:relative;margin-top:16px}
.cover{display:grid;align-content:end;aspect-ratio:3/4;margin:0;padding:16px 16px 64px;border-radius:var(--radius-container);background:var(--tint);font-size:24px;font-weight:900;line-height:1.35;white-space:pre-line}
.cover::before{content:attr(data-t)}
.cover-line .copy{position:absolute;right:12px;bottom:12px}
@media (max-width:960px){.cover-line{margin:0}.cover{aspect-ratio:16/9;padding:24px 20px 68px;border-radius:var(--radius-container) var(--radius-container) 0 0;font-size:28px}.cover-line~.post,.meta:has(.cover)+.post{border-radius:0 0 var(--radius-container) var(--radius-container)}}""".rstrip()

# 复制按钮。要复制的字在按钮的 data-copy 里(服务端拼的), 不从页面上看得见的排版里抠; 「复制全部笔记」把每篇那一份
# 用一个空行连起来。先试 navigator.clipboard, 不行(老浏览器、没给权限)退回选中一个看不见的文本框再 execCommand。
# 按钮上只写「复制」(它就贴在要复制的那一块上), 念给读屏听的全名在 aria-label, 复制完两样一起换再换回来。
# 复制成了按钮原地变成「已复制」、底色变青, 宽度锁在原来那么宽(旁边的按钮不挪)。
# 中间那段管拖选(写手习惯拖选一篇直接贴进飞书): 「【标题】」「读者：」不画在页面上了, 字还在, 从标题 / 评论的第一个字
# 起手往下拖时会漏掉开头那一个 —— tv-sync 靠【标题】分标题和正文。复制那一刻把起点挪回去; 只选了标题里几个字的不动。
# 最后那段(2026-12-24)是「现在在哪一篇」: 滚到哪篇, 哪篇的复制按钮是墨底的、顶上那个数是青底的; 点那个数、按 ← → 换一篇;
# 按钮上画着的那个字母就是它的快捷键, 只管现在这一篇。和 Ctrl / ⌘ 一起按的、在输入框里打的都不管。
# 刷新之后哪几篇和刷新前不一样, 靠 history.state 里那几个数认(只有数, 没有稿子的字; 关掉标签页就没了), 标一个亮橘的点,
# 页面停到第一篇改过的(改的就是第一篇时回到页顶), 停好了把滚动位置还给浏览器记。
# 点数字、按 ← → 跳过去的那一路上「现在这一篇」不变(hold), 不然会一篇篇闪过去; 写手自己一滚(滚轮、手指、拖滚动条、
# 翻页键)就马上重新认, 不然按 C 会复制到刚才那一篇。end 是兜底: 最多不认 1.6 秒。
_JS = """
(function(){var d=document,w=window;d.documentElement.className+=' js';
function all(q,r){return [].slice.call((r||d).querySelectorAll(q))}
function old(t){return new Promise(function(ok,no){var a=d.createElement('textarea');a.value=t;a.className='clip';
a.setAttribute('readonly','');d.body.appendChild(a);a.select();var g=false;try{g=d.execCommand('copy')}catch(e){}
d.body.removeChild(a);g?ok():no()})}
function put(t){if(navigator.clipboard&&w.isSecureContext){return navigator.clipboard.writeText(t).catch(function(){return old(t)})}return old(t)}
function say(b,s,c){if(!b._n)b._n=b.getAttribute('aria-label');b.style.minWidth=c&&b._w?b._w+'px':'';b.classList.toggle('done',!!c);b.classList.toggle('bad',!c);
b.textContent=s;b.setAttribute('aria-label',s);clearTimeout(b._t);
b._t=setTimeout(function(){b.textContent=b.getAttribute('data-label');b.setAttribute('aria-label',b._n);b.style.minWidth='';b.classList.remove('done','bad')},1800)}
var rows=all('.row'),nums=all('.nums button'),cur=-1,hold=0,end=0,line=0;
function on(i){if(i===cur||!rows[i])return;cur=i;rows.forEach(function(r,k){r.classList.toggle('on',k===i)});
nums.forEach(function(b,k){if(k===i)b.setAttribute('aria-current','true');else b.removeAttribute('aria-current')});
var b=nums[i],p=b&&b.parentNode;if(p)p.scrollLeft=b.offsetLeft-(p.clientWidth-b.offsetWidth)/2}
function go(i){if(!rows[i])return;on(i);hold=Date.now()+400;end=hold+1200;rows[i].scrollIntoView({block:'start',behavior:w.matchMedia('(prefers-reduced-motion:reduce)').matches?'auto':'smooth'})}
function see(){line=0;var t=Date.now();if(t<hold&&t<end){hold=t+200;return}
var h=w.innerHeight,left=d.documentElement.scrollHeight-h-w.pageYOffset,y=Math.max(h*.35,h-left),k=0;
if(w.pageYOffset<8)y=0;rows.forEach(function(r,i){if(r.getBoundingClientRect().top<=y)k=i});on(k)}
w.addEventListener('scroll',function(){if(!line)line=w.requestAnimationFrame(see)},{passive:true});
['wheel','touchmove','pointerdown','keydown'].forEach(function(n){w.addEventListener(n,function(e){
if(n==='pointerdown'?e.target===d.documentElement:n!=='keydown'||/^(Arrow(Up|Down)|Page(Up|Down)|Home|End| )$/.test(e.key))hold=0},{passive:true,capture:true})});
d.addEventListener('click',function(e){var b=e.target&&e.target.closest?e.target.closest('button'):null;if(!b)return;
if(b.hasAttribute('data-go'))return go(+b.getAttribute('data-go'));
if(b.hasAttribute('data-step'))return go(cur+ +b.getAttribute('data-step'));
if(b.getAttribute('data-key')==='R')return w.location.reload();
var r=b.closest('.row'),t=b.getAttribute('data-copy');if(r)on(rows.indexOf(r));
if(!b.style.minWidth)b._w=b.offsetWidth;
if(t===null){t=all('button.copy[data-kind="post"]').map(function(x){return x.getAttribute('data-copy')}).join('\\n\\n')}
put(t).then(function(){say(b,'已复制',1)},function(){say(b,'没复制上, 请手动选中',0)})});
d.addEventListener('keydown',function(e){if(e.ctrlKey||e.metaKey||e.altKey||e.shiftKey||e.isComposing||e.repeat&&e.key.length===1||e.target.closest&&e.target.closest('input,textarea,select'))return;
if(e.key==='ArrowRight'||e.key==='ArrowLeft'){var i=cur+(e.key==='ArrowRight'?1:-1);if(rows[i]){e.preventDefault();go(i)}return}
var k=e.key.toUpperCase();all('.top [data-key]').concat(rows[cur]?all('[data-key]',rows[cur]):[]).some(function(b){if(b.getAttribute('data-key')!==k)return false;b.click();return true})});
d.addEventListener('copy',function(){var s=d.getSelection();if(!s||!s.rangeCount)return;var r=s.getRangeAt(0),n=r.startContainer;
n=n.nodeType===1?n:n.parentElement;var h=n&&n.closest('h2,.cmt'),m=h&&h.querySelector('.mk,.who');if(!m||h.contains(r.endContainer))return;
var q=d.createRange();q.setStart(h,0);q.setEnd(r.startContainer,r.startOffset);var g=q.toString();
if(!g||g===m.textContent){q.setEnd(r.endContainer,r.endOffset);s.removeAllRanges();s.addRange(q)}});
var was=(w.history.state||{}).drafts,now=rows.map(function(r){var t=all('[data-kind=post],[data-kind=comments],[data-kind=cover]',r).map(function(b){return b.getAttribute('data-copy')}).join('\\n'),h=5381;
for(var i=0;i<t.length;i++)h=(h*33^t.charCodeAt(i))>>>0;return h}),first=-1;
if(was&&was.length)now.forEach(function(h,i){if(was.indexOf(h)>=0)return;if(first<0)first=i;rows[i].classList.add('new');
if(nums[i]){nums[i].classList.add('new');nums[i].setAttribute('aria-label',nums[i].getAttribute('aria-label')+'(刚改过)')}});
try{if(first>=0)w.history.scrollRestoration='manual';w.history.replaceState({drafts:now},'')}catch(e){}
see();if(first>=0)w.addEventListener('load',function(){setTimeout(function(){if(first)go(first);else w.scrollTo(0,0);w.history.scrollRestoration='auto'},0)})})();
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


def _button(label: str, kind: str, text: str | None = None, name: str = "", *, key: str = "", cls: str = "copy") -> str:
    """复制按钮。``label``: 按钮上的字; ``name``: 念给读屏听的全名(按钮上只写「复制」时要说清复制哪一样), 不给就同 label。
    ``key``: 快捷键那个字母, 由样式画在按钮上(只有现在这一篇的、用鼠标的宽屏才画), 见 _JS。"""
    data = ("" if text is None else f" data-copy=\"{_e(text)}\"") + (f" data-key=\"{_e(key)}\"" if key else "")
    return (f"<button type=\"button\" class=\"{_e(cls)}\" data-kind=\"{_e(kind)}\" data-label=\"{_e(label)}\""
            f" aria-label=\"{_e(name or label)}\"{data}>{_e(label)}</button>")


def _chrome(tag: str, cls: str, text: str, name: str = "") -> str:
    """页面自己的小字(字数、「作者」、封面上的字): 字放在属性里, 由样式画出来(``content:attr(data-t)``)。看得见, 但用鼠标
    拖选、全选复制时带不走 —— 写手习惯拖选一篇直接贴进飞书, 这几样不是稿子, 跟着进了格子会被 tv-sync 当成正文。不用
    ``user-select:none``: 那样从这几个字上起手拖就什么都选不中(Chromium 实测)。按钮才用它。``name``: 全称, 放在 title 里。"""
    title = f" title=\"{_e(name)}\"" if name else ""
    return f"<{tag} class=\"{_e(cls)}\"{title} data-t=\"{_e(text)}\"></{tag}>"


def _post_html(p: dict, two_columns: bool) -> str:
    """一篇: 中间一张白卡是稿子本身, 里面只有稿子, 像发出去的那一篇; 左边是第几篇、方向、封面和拿走它的那几个按钮(往下看长稿时
    留在屏幕上; 手机上这几个按钮在屏幕最底下, 拇指够得着); 右边是这篇底下的评论。字段名一个不写, 靠字号和位置认。"""
    n = int(p.get("n") or 0)
    # 「第N篇」中间不空格: 和没有模板的项目默认排法(core.PLAIN_LAYOUT_NEXT_STEP)里那一行是同一个写法, 写手拿对话里看到的
    # 「第37篇」在页面上查找能查到
    about = [x for x in (str(p.get("direction") or "").strip(), str(p.get("kind") or "").strip()) if x]
    out = [f"<article class=\"row\" id=\"p{n}\"><div class=\"meta\"><p class=\"badge\"><b>第{n}篇</b>"
           + (f"<i> · </i>{_e(' · '.join(about))}" if about else "") + "</p>"]
    # 拿走这一篇的几种拿法(2026-12-24): 整篇(贴飞书的那一格), 和发帖时一样一样贴的标题、正文、话题。哪样没有就不出那个按钮
    tags = [str(t) for t in p.get("tags") or [] if str(t).strip()]
    tag_line = " ".join("#" + t for t in tags)
    out.append(f"<div class=\"do\" data-n=\"第{n}篇\">"
               + _button("复制", "post", str(p.get("copy_post") or ""), f"复制第{n}篇笔记", key="C")
               + "".join(_button(label, kind, text, f"复制第{n}篇的{label}", key=key) for label, kind, text, key in (
                   ("标题", "title", str(p.get("title") or ""), "B"), ("正文", "body", str(p.get("copy_body") or ""), "Z"),
                   ("话题", "tags", tag_line, "H")) if text)
               + "</div>")
    # 封面文案(2026-12-02): 字由样式画(_chrome 那个道理): 拖选一篇贴进飞书时带不走 —— 它不在笔记那一格里, 跟着进了格子会被
    # tv-sync 当成正文。要用就点它上面那个按钮单独复制。「复制全部笔记」只收 data-kind="post" 的, 不带它
    cover = str(p.get("cover") or "").strip()
    if cover:
        out.append(f"<div class=\"cover-line\"><p class=\"cover\" role=\"img\" aria-label=\"{_e(delivery.COVER_LABEL)}："
                   f"{_e(cover)}\" data-t=\"{_e(cover)}\"></p>"
                   + _button("复制", "cover", cover, f"复制第{n}篇的{delivery.COVER_LABEL}") + "</div>")
    title_n, body_n = int(p.get("title_chars") or 0), int(p.get("body_chars") or 0)
    # 【标题】不画出来(.mk 只有 1px 宽: 宽是 0 的话 Chromium 复制时会跳过它), 字留着: 拖选一篇贴进飞书, tv-sync 靠它分得出哪一行是标题(tvlink.parse_raw)
    out += [f"</div><div class=\"post\"><h2><span class=\"mk\" aria-hidden=\"true\">{_e(delivery.DEFAULT_MARKERS['title'])}</span>"
            f"{_e(p.get('title'))}{_chrome('span', 'count', f'{title_n} 字', f'标题 {title_n} 字')}</h2>",
            "<div class=\"body\">" + "".join(f"<p>{_e(x)}</p>" for x in p.get("paragraphs") or []) + "</div>"]
    out.append("<div class=\"end\">" + (f"<p class=\"tags\">{_e(tag_line)}</p>" if tags else "")
               + _chrome("span", "count", f"{body_n} 字", f"正文 {body_n} 字") + "</div></div>")
    if two_columns:
        comments = [c for c in p.get("comments") or [] if isinstance(c, dict)]
        out.append(f"<section class=\"side\" aria-label=\"{f'评论 {len(comments)} 条' if comments else '这篇没有评论'}\">")
        if comments:
            out.append(_button("复制", "comments", str(p.get("copy_comments") or ""), f"复制第{n}篇的评论", key="P"))
            for k, c in enumerate(comments, 1):
                # 标签(「读者：」「作者回复：」)画成头像, 字留在里面: 拖选几条评论贴走时照样带着。后面那个小图标只拿这一条的字,
                # 不带标签: 评论是一条一条贴出去的
                author = c.get("role") == "author"
                label = str(c.get("label") or "")
                out.append(f"<div class=\"cmt {'author' if author else 'reader'}\"><b class=\"who\">{_e(label)}</b>"
                           + (_chrome("i", "me", "作者") if author else "") + _e(c.get("text"))
                           + _button("复制", "one", str(c.get("text") or ""), f"复制第{n}篇的第 {k} 条评论", cls="copy one") + "</div>")
        out.append("</section>")
    out.append("</article>")
    return "".join(out)


def _jump(posts: list[dict]) -> str:
    """顶上那一排数(2026-12-24): 点哪个数就到哪一篇, 滚动时一直在; 现在这一篇是青底。只有一篇时不出。没有脚本时不出(往下滚就是)。"""
    if len(posts) < 2:
        return ""
    # 数字和箭头由样式画(data-t), 不是元素里的字: 全选复制整页时带不走
    nums = "".join(f"<button type=\"button\" data-go=\"{i}\" data-t=\"{int(p.get('n') or 0)}\" title=\"{_e(p.get('title'))}\""
                   f" aria-label=\"到第{int(p.get('n') or 0)}篇\"></button>" for i, p in enumerate(posts))
    return (f"<div class=\"go\" role=\"group\" aria-label=\"跳到第几篇\"><div class=\"nums\">{nums}</div>"
            "<button type=\"button\" data-step=\"-1\" data-t=\"←\" aria-label=\"上一篇\"></button>"
            "<button type=\"button\" data-step=\"1\" data-t=\"→\" aria-label=\"下一篇\"></button></div>")


DUE_SOON_DAYS = 3               # 链接还剩不到这么多天才在页头写哪天到期; 平时不写


def _due(expires_at, now: float | None) -> str:
    """页头那一小格「链接 M 月 D 日到期」: 快到期(剩不到 DUE_SOON_DAYS 天)才有, 别的时候是空串。``now``: unix 秒, 不给看钟。"""
    until = _beijing(expires_at)
    if until is None:
        return ""
    if now is None:
        import time
        now = time.time()
    if not 0 <= until.timestamp() - now < DUE_SOON_DAYS * 86400:
        return ""
    return f"<span class=\"stale\">链接 {until.month} 月 {until.day} 日到期</span>"


def _valid(expires_at) -> str:
    until = _beijing(expires_at)
    return f"链接到 {until.month} 月 {until.day} 日前有效。" if until else ""


def render(page: dict, nonce: str | None = None, *, now: float | None = None) -> str:
    """页面数据(``build_page`` 的结果) → 一整份 HTML。``nonce``: 这次响应的 nonce(和 ``headers`` 用同一个); 不给就现编一个
    (存成文件直接打开时用, 那时没有 CSP 头)。``now`` 只管「链接快到期」那一格出不出(_due)。库里来的字全部转义。"""
    nonce = nonce or secrets.token_urlsafe(16)
    posts = [p for p in page.get("posts") or [] if isinstance(p, dict)]
    two = any(p.get("comments") for p in posts)
    project = str(page.get("project") or "").strip() or "写作台"
    made = _beijing(page.get("created_at"))
    more = int(page.get("more") or 0)
    total = len(posts) + more
    # 页面是直接给写手看的, 中间没有模型: 不说「存档」「重存」(协议叫模型别跟用户提这两个词, 她没有这一步)
    stamp = (f"<time datetime=\"{made.isoformat(timespec='minutes')}\" title=\"{made.year} 年 {made.month} 月 {made.day} 日 "
             f"{made:%H:%M} 写好(北京时间)。{_valid(page.get('expires_at'))}改过稿子之后刷新这个页面, 看到的就是最新的一版。\">{made:%m-%d %H:%M}</time>"
             if made else "")
    count = f"<span class=\"n\">{total} 篇</span>" if total > 1 else ""
    body = [f"<main class=\"wrap{'' if two else ' single'}\">",
            f"<header class=\"top\"><h1>{_e(project)}{count}</h1><div class=\"now\">"
            + _due(page.get("expires_at"), now) + stamp
            # 只有一篇时它和那一篇的「复制」是同一件事
            + (_button("复制全部笔记", "all") if len(posts) > 1 else "")
            # 在对话里改完稿子回到这一页要刷新: 桌面插件里开的窗口没有浏览器那个刷新
            + "<button type=\"button\" class=\"copy\" data-key=\"R\">刷新</button></div></header>" + _jump(posts)]
    body += [_post_html(p, two) for p in posts]
    if more:
        body.append(f"<p class=\"foot\">还有 {more} 篇没排上: 这一页只排前 {len(posts)} 篇。</p>")
    body.append("</main>")
    # 封面那一块的样式只在有一篇带它时才加: 一篇都没带的页面里没有它
    css = _CSS + _COVER_CSS if any(str(p.get("cover") or "").strip() for p in posts) else _CSS
    return _doc(f"{project} · {total} 篇", "\n".join(body), nonce, script=True, css=css)


# ══════════════════════════════════════════════════════════════════════
# 本项目的规定(2026-12-02): 项目级的只读页
# ══════════════════════════════════════════════════════════════════════
# 写手 12-02: 「最初那版写作台有一个入口, 我可以看到我这个项目的硬性规定是哪些。现在这些规定它自己知道, 但是它什么时候录
# 进去的、通过什么内容录进去的, 我不是特别知道 …… 最好是我问一句话, 它给我一个网页。」
# 写手眼里的「硬性规定」分在四处, 一页上都列: 规则(memories)、交付模板的话题、评论配比、项目总要求(12-09 前叫「项目基线」:
# 那是负责人建项目时写的整体要求, 不是一条规则)。只列规则会误导 —— 11-27 有个项目就是规则停了、模板里的固定话题照出。
# 数据由 core.rules_page_data 读库拼好, 这里只管排版和转义。
# 2026-12-22(TV D-277)按「能靠排版看懂的, 不再写字」重排过。一条规则一行, 四格对齐:
#   录入日 | 规则原文(后面跟着和平常不一样的那几个小标签, 底下是当时的原话) | 近 30 天守住几篇 | 开关
#   · 平常的不写: 生效中、团队规则、通用、只管本项目、下一批会带上。不一样的才有小标签: 我的、所有项目、只管流量向、试用、
#     停到几月几日、挤不进下一批(_rule_chips)。停着的、试用的整行变淡。
#   · 「用没用上」(2026-12-09, _use_bits)画成一根条加「守住/查过」, 列名在这一块的标题那一行只写一次; 没有数的写「—」。整句
#     (下一批带不带、近 30 天查了几篇守住几篇、为什么查不到、一共被记过几次)在 title 里, 也在点开那一条之后。读不到的不能
#     看着像平常: 那一格变黄, 规则前面另有一句(_unread_note)。怎么算见 core._rules_page_use 上面那段。
#   · 点开一条(原生 <details>, 没有脚本): 哪天录的、谁的、上面那一整句、怎么改。能在页面上改的说点了会怎样, 不能改的说找谁,
#     别的给一句复制回对话里的话(「停用这条规则(编号 …): …」), 由写手那边的模型用现有的工具照做; 那一句整句一点就选中
#     (user-select:all), 不靠脚本。所有项目通用的规则(global)不带那一句(复制回去停的是所有项目的)。
#   · 页头右边只写缺的、旧的(_fresh_issues); 规则体检只在有重复、有冲突或者没核验成时才有一条(_governance_block)。
#   · 原来写在每块标题下面的说明一条没丢, 都收在页尾那一个默认关着的「口径和怎么改」里(_notes)。
#   · 库里来的每一个字(规则原文、原话、话题、留痕里的名字、项目名、总要求开头)都过 _e。
# 2026-12-24(线上设计系统 v7.0): 宽屏分两栏 —— 左边规则, 右边是最近改过的、背景卡和交付的几样设置, 打开就看得到有哪些规则。
#   · 规则原文在最左边、字最大, 硬约束比软规则再大一号、再粗一档(不再靠左边那道红); 录入日退到右边, 要查才看。
#   · 全守住的只写数、不画条(.met.all); 没全守住的才有一根条, 没守住的那一段是亮橘。一眼扫下来, 有橘的那几条就是要看的。
_RULES_CSS = _CSS + """
:root{--held:#e3e6e6;--gap:var(--hot)}
@media (prefers-color-scheme:dark){:root{--held:#2e3434}}
.wrap.rules{max-width:1280px}
.rules .top{margin-bottom:8px}
.rules h1 .n{margin-left:4px;font-size:inherit;font-weight:400}
.now .lack{padding:4px 12px;border-radius:var(--radius-control);background:var(--head-bg)}
.keep{margin:0;color:var(--sub);font-size:14px}
.note{margin:16px 0 0;padding:12px 20px;border-radius:var(--radius-container);background:var(--warn-bg);color:var(--warn);font-weight:600}
.note+.note{margin-top:8px}
.cols{display:grid;grid-template-columns:minmax(0,1fr) 376px;gap:0 40px;align-items:start}
.rules>.blk{max-width:864px}
.blk{margin-top:40px}
.hd{display:flex;align-items:baseline;justify-content:space-between;gap:16px;margin:0 0 12px;padding-right:92px}
.acts-on .hd{padding-right:152px}
.rest .hd,.rules>.blk .hd:only-child{padding-right:0}
.hd .n{font-size:14px}
h2 .n{margin-left:8px;font-size:16px}
.hard h2{font-size:26px;font-weight:800;line-height:1.4}
.list,.pane{background:var(--card);border:1px solid var(--line);border-radius:var(--radius-container);overflow:hidden}
.pane{padding:20px}
.pane>:first-child{margin-top:0}.pane>:last-child{margin-bottom:0}
.empty{margin:0;color:var(--sub)}
.rule{display:grid;grid-template-columns:minmax(0,1fr) 124px 56px;gap:0 16px;align-items:start;padding:12px 20px;border-top:1px solid var(--line)}
.acts-on .rule{grid-template-columns:minmax(0,1fr) 124px 56px 44px}
.rule:first-child{border-top:0}
.rule .body{margin-right:8px;font-weight:500}
.hard .rule{padding:16px 20px}
.hard .body{font-size:18px;font-weight:700}
.rule.off .body,.rule.off .met{color:var(--faint);font-weight:400}
.rule.week{background:var(--tint)}
.txt{grid-column:1;grid-row:1}
.met,.rule>span:not([class]){grid-column:2;grid-row:1}
.when{grid-column:3;grid-row:1;padding-top:2px;color:var(--faint);font-size:14px;font-variant-numeric:tabular-nums;text-align:right;white-space:nowrap}
.rule .act,.lock{grid-column:4;grid-row:1}
.rule summary{list-style:none;cursor:pointer}
.rule summary::-webkit-details-marker{display:none}
.rule summary::after{content:"";display:inline-block;width:6px;height:6px;margin:0 -10px 3px 2px;border:solid var(--faint);border-width:0 1.5px 1.5px 0;transform:rotate(45deg)}
.rule details[open] summary::after{margin-bottom:-1px;transform:rotate(-135deg)}
.rule summary:hover::after{border-color:var(--text)}
summary:focus-visible{outline:2px solid var(--primary);outline-offset:4px;border-radius:calc(var(--radius-control) - 4px)}
.chip{display:inline-block;margin-right:8px;padding:0 8px;border-radius:calc(var(--radius-control) - 4px);background:var(--head-bg);color:var(--sub);font-size:12px;font-weight:600;line-height:20px;vertical-align:2px;font-variant-numeric:tabular-nums}
.chip.mine{background:var(--tint);color:var(--deep)}
.chip.low{background:var(--warn-bg);color:var(--warn)}
.said{display:block;margin-top:4px;color:var(--sub);font-size:14px}
.in{margin:12px 0 4px;padding:12px 16px;border-radius:var(--radius-control);background:var(--head-bg);color:var(--sub);font-size:14px}
.in p{margin:0 0 4px}
.in p:last-child{margin:0}
.in .say{margin:8px 0 0;padding:8px 12px;border-radius:calc(var(--radius-control) - 4px);background:var(--card);color:var(--text);-webkit-user-select:all;user-select:all}
.met{display:flex;align-items:center;justify-content:flex-end;gap:12px;margin:0;padding-top:2px;color:var(--text);font-size:14px;font-variant-numeric:tabular-nums}
.met b{min-width:3em;font-weight:700;text-align:right;white-space:nowrap}
.met.all,.met.none{color:var(--faint)}
.met.all b,.met.none b{font-weight:400}
.met.all meter{display:none}
.met .chip{margin:0}
.met.un b{min-width:0;padding:0 12px;border-radius:calc(var(--radius-control) - 4px);background:var(--warn-bg);color:var(--warn)}
.hard .met,.hard .when{padding-top:4px}
meter{-webkit-appearance:none;appearance:none;display:block;flex:0 1 64px;min-width:20px;height:8px;border:0;border-radius:calc(var(--radius-control) - 4px);background:var(--gap);overflow:hidden}
meter::-webkit-meter-inner-element{height:8px}
meter::-webkit-meter-bar{height:8px;border:0;border-radius:0;background:var(--gap)}
meter::-webkit-meter-optimum-value{background:var(--held)}
meter::-moz-meter-bar{background:var(--held)}
.lock{justify-self:end;position:relative;width:12px;height:9px;margin:12px 14px 0 0;background:var(--faint)}
.lock::before,.tag.locked::before{content:"";position:absolute;left:2px;bottom:100%;width:4px;height:5px;border:2px solid var(--faint);border-bottom:0;border-radius:calc(var(--radius-control) - 4px) calc(var(--radius-control) - 4px) 0 0}
.gov{overflow:hidden;margin:16px 0 0;border-radius:var(--radius-container);background:var(--warn-bg);color:var(--text)}
.note+.gov{margin-top:8px}
.gov summary{padding:12px 20px;color:var(--warn);cursor:pointer;font-weight:600}
.gov summary:focus-visible{outline-offset:-4px}
.gov ul{margin:0;padding:0 20px 16px 40px;font-size:14px}
.gov li{overflow-wrap:anywhere;margin:4px 0}
.gov code{padding:1px 6px;border-radius:calc(var(--radius-control) - 4px);background:var(--head-bg);font-variant-numeric:tabular-nums}
.tagrow{display:flex;flex-wrap:wrap;gap:8px;margin:0}
.tag{position:relative;padding:4px 12px;border-radius:var(--radius-control);background:var(--tint);color:var(--deep);font-size:14px;font-weight:600}
.kv+.tagrow{margin-top:8px}
.how{margin:12px 0 0;color:var(--sub);font-size:14px}
.tag.locked{padding-left:32px}
.tag.locked::before{left:14px;top:9px;bottom:auto}
.tag.locked::after{content:"";position:absolute;left:12px;top:15px;width:12px;height:9px;background:var(--faint)}
.cond{margin:16px 0 0;padding:0;list-style:none;color:var(--sub);font-size:14px}
.cond .tag{display:inline-block;margin-left:8px}
.log{margin:0;padding:0;list-style:none;font-size:14px}
.log li{display:grid;grid-template-columns:auto minmax(0,1fr) auto;gap:0 12px;align-items:center;padding:12px 0;border-top:1px solid var(--line)}
.log time,.log .who{color:var(--faint);font-size:14px;font-variant-numeric:tabular-nums}
.log .who{position:static;width:auto;height:auto;margin:0;overflow:visible;border-radius:0;background:none;color:var(--faint);text-indent:0;white-space:normal}
.log .who::before,.log .who::after{display:none}
.log .what{grid-column:1/-1;grid-row:1}
.how~.log{margin:16px 0 -12px}
.list .log{padding:0 20px}.list .log li:first-child{border-top:0}
.kv{margin:0;padding:0;list-style:none}
.kv li{padding:4px 0}
.kv b{font-size:20px;font-weight:800;font-variant-numeric:tabular-nums}
.lead{margin:0;color:var(--sub);font-size:14px}
.lead+.kv{margin:0 0 12px}
.head{margin:0;color:var(--text)}
.more{margin-top:48px;color:var(--sub);font-size:14px}
.more summary{width:fit-content;padding:8px 0;cursor:pointer;font-size:14px;font-weight:600}
.more dl{max-width:864px;margin:12px 0 0;padding:24px;border-radius:var(--radius-container);background:var(--card);border:1px solid var(--line)}
.more dt{color:var(--text);font-weight:600}
.more dd{margin:0 0 16px}
.more dd:last-child{margin-bottom:0}
@media (max-width:1160px){.wrap.rules{max-width:928px}.cols{display:block}.rules>.blk{max-width:none}}
@media (max-width:960px){.rules .now{justify-content:flex-start}.rules .now:empty{display:none}}
@media (pointer:coarse){.rule summary{margin:-8px 0;padding-top:8px;padding-bottom:8px}.more summary,.gov summary{min-height:44px}}
@media (max-width:780px){.hd,.acts-on .hd{padding-right:0}.hard h2{font-size:22px}
.rule,.acts-on .rule,.hard .rule{grid-template-columns:auto auto minmax(0,1fr);gap:8px 12px;padding:16px}
.txt{grid-column:1/-1}.when,.met,.rule>span:not([class]),.rule .act,.lock{grid-row:2;padding:0;align-self:center}
.met,.rule>span:not([class]){grid-column:1;justify-content:flex-start}.when{grid-column:2}.rule .act,.lock{grid-column:3;justify-self:end}
.met b{min-width:0;text-align:left}.lock{margin:8px 14px 4px 0}
.list .log{padding:0 16px}.pane{padding:16px}.more dl{padding:16px}}
""".rstrip()

# 下面这几段原来写在页头和每块标题下面, 12-22 起都收进页尾的「口径和怎么改」(_notes), 意思一条没丢。
# 生效中不说「每次写稿都带着」(复审): 软规则多了, 排不进上限的那几条下一批不带。方向不符的硬约束照样每批都带(卡上没写是
# 哪种贴的稿也照守, 简报 DIRECTION_RULE_TAIL), 所以「不算没用」那一句只说软规则。
_RULE_STATE_HINT = ("没有小标签的就是在用。硬约束是不能违反的要求, 每批都带; 软规则是调性和习惯上的偏好, 适用的时候用, 多了"
                    "排不进上限的那几条标着「挤不进下一批」。「只管流量向」「只管产品向」「只管精品向」: 管的是卡上标了那种贴的稿, 不算没用;"
                    "是硬约束的, 卡上没写是哪种贴的稿也照守(只管精品向的除外, 它只管精品贴)。「试用」: 还没生效。「停到几月几日」: 现在停着, 到期自动恢复。")
MORE_SUMMARY = "口径和怎么改"
_RULE_SCOPES = {"global": "所有项目通用", "project": "只管本项目"}
_RULE_LAYERS = {"team": "团队规则", "personal": "我的个人规则"}
SAID_MISSING = "当时没有记原话"
GLOBAL_RULE_NOTE = "所有项目通用, 要改找负责人。"
TEAM_RULE_READONLY_NOTE = "你改不了这条：团队的硬约束由团队规则管理员改，同事分享的由分享的人改。"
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
    "own_saved": "存好了，下一批就照着写。",
    "own_unchecked": "存好了。原来这条会逐篇自动查词；改过字的、新加到的项目里不一定还对得上，不再自动查。",
    "style_dropped": "撤掉了，以后也不会再学回来。撤错了，在「撤掉的」里恢复。",
    "rule_dropped": "删掉了。删错了，在「最近改过的」里撤销。",
    "own_stale": "没改：你打开这一页之后，这条已经变过了。现在是最新的样子，看一眼再改。",
    "own_none": "没存：至少选一个项目。不想要这条，点「撤掉」或「删除」。",
    "own_dup": "没存：选的项目里已经有一条一样的了。",
    "own_foreign": "没存：这条里有别的项目的品牌名或专属词，不能用在选的项目里。",
    "own_text": "没存：风格一条最多 120 字，规则最多 400 字，不能空着，也不能带密码、密钥。",
    "own_full": "没存：一个项目的风格最多 30 条，先撤掉几条再加。",
    "own_rate": "这一小时改得太多了，先停一停，过一会儿再来。",
    "own_shared": "没存：选的项目里已经有一条一样的团队规则了，不用再分享。",
    "own_wide": "没存：所有项目通用的规则不能分享给同事。",
    "own_trial": "没存：这条还在试用。先在写作台的对话里让它生效，再分享。",
    "off_me": "只对你关掉了，同事照常用。",
    "on_me": "恢复好了，你的下一批起照常用。",
    "muted": "停好了, 到期之前写稿、写评论都不带这条。点错了, 在下面「最近改过的」里撤销。",
    "unmuted": "恢复好了, 下一批起照常用。点错了, 在下面「最近改过的」里撤销。",
    "undone": "撤销好了, 这条规则回到了那次改动之前的样子。",
    "noop": "这条规则本来就是这样, 没有改。",
    "stale_read": "没改: 你打开这一页之后, 这条规则已经被改过了(可能是同事, 也可能是在对话里改的)。现在显示的是最新的样子, 看一眼再决定。",
    "changed_again": "撤销不了: 那次之后这条规则又被改过。要改, 直接点这条规则右边的开关。",
    "outside_log": ("撤销不了: 那次之后这条规则被改过, 那次改动没记在这里。要改, "
                    "直接点这条规则右边的开关。"),
    "already_undone": "这一次已经撤销过了, 不用再点。",
    "moved": "撤销不了: 这条规则后来换了归属(比如从团队规则变成了个人规则)。要改, 在写作台的对话里说。",
    "unsupported": "这一次改动在页面上撤销不了。要改, 在写作台的对话里说。",
    "not_found": "没找到这条规则或这次改动, 可能已经不在这个项目里了。刷新页面看看。",
    "forbidden": "这条你改不了: 同事分享的由分享的人改, 团队的硬约束和所有项目通用的由团队规则管理员改。",
    "bad": "这次没改成。刷新页面再点一次; 还不行, 在写作台的对话里说。",
    "rate": "这一小时里你已经改了 30 次, 先停一停, 过一会儿再来; 急的话在写作台的对话里说。",
    "busy": "这会儿没确认改没改成。刷新页面看看这条现在的样子, 再决定要不要再点。",
    "off": "这个链接现在不能改规则, 只能看。要改, 在写作台的对话里说。",
}
# 结果横幅左边框色按语义分三类（D-226）：成功 / 没成功或告警 / 中性（没变、已撤过）；标签与文案不变
RESULT_OK = frozenset({"card_saved", "muted", "unmuted", "undone", "own_saved", "own_unchecked", "style_dropped", "rule_dropped",
                       "off_me", "on_me"})
RESULT_ERR = frozenset({"own_stale", "own_none", "own_dup", "own_foreign", "own_text", "own_full", "own_rate",
                        "own_shared", "own_wide", "own_trial",
                        "card_stale", "card_invalid", "card_audit", "stale_read", "changed_again",
                        "outside_log", "moved", "unsupported", "not_found", "forbidden", "bad", "rate",
                        "busy", "off"})
EDIT_KEEP = "这个链接能改你的规则, 别转给别人"
EDIT_MUTE_LABEL = "停用 90 天"
EDIT_UNMUTE_LABEL = "恢复"
EDIT_MUTE_HINT = "关掉就是停用 90 天, 写稿、写评论都不带它; 到 {month} 月 {day} 日自动恢复, 随时能打开"
EDIT_UNMUTE_HINT = "打开后下一批起照常用"
EDIT_FOOT = "右边的开关: 关掉一条就是停用 90 天, 再点一下恢复; 在写作台的对话里说也行。团队规则改字、删除、试用转生效、改方向, 在对话里说。改完刷新这个页面就是最新的。"
EDIT_FOOT_MINE = ("右边的开关: 你自己的规则, 关掉就是停用 90 天; 团队的软规则, 关掉只对你自己, 同事照常用; 再点一下恢复。"
                  "一条团队规则大家都不该用了, 点开它, 里面有「对大家停用 90 天」(同事分享的只有分享的人有)。团队规则改字、"
                  "试用转生效、改方向, 在写作台的对话里说。改完刷新这个页面就是最新的。")
EDIT_OFF_ME_LABEL = "只对我关掉"
EDIT_OFF_ME_HINT = "关掉只对你自己, 同事照常用; 随时能打开"
EDIT_ON_ME_HINT = "你关掉了, 同事还在用; 打开后你的下一批起照常用"
EDIT_MUTE_ALL_LABEL = "对大家停用 90 天"
EDIT_SHARED_HINT = "; 同事那边也一起停"
VIEW_FOOT = "这一页只能看。要改哪一条, 点开它, 把里面那一句复制回写作台的对话里; 改完刷新这个页面, 看到的就是最新的。"
_EDIT_LABELS = {"mute": EDIT_MUTE_LABEL, "unmute": EDIT_UNMUTE_LABEL, "off_me": EDIT_OFF_ME_LABEL, "on_me": EDIT_UNMUTE_LABEL}
# 「最近改过的」(2026-12-11, §3.51; 只有 v4、改规则的开关开着): 每次改动一行, 能撤的那几行后面一个「撤销」按钮(同上, 不带
# action 的表单, 隐藏的只有 op 和 edit_id)。哪一行有按钮由 core._rules_page_recent 定, 库里还会再核一遍。
RECENT_TITLE = "最近改过的"
RECENT_HINT = ("这里列你在这一页看得到的规则最近 20 次改动(页面上点的和在对话里改的都在)。每次改动只能撤销一次; "
               "那次之后这条规则又改过的, 撤销不了, 直接点规则右边的开关。")
RECENT_UNREAD = "这次没读到最近改过的, 刷新页面再看。"
RECENT_UNDO_LABEL = "撤销"
RECENT_UNDO_PREFIX = "撤销 · "
RECENT_VIA = {"page": "在页面上改的", "chat": "在对话里改的"}
# core._recent_what 的代号 → 字(停用到哪天的那两种按北京日期填)
RECENT_WHAT = {"mute": "停用到 {month} 月 {day} 日", "unmute": "恢复", "remute": "停用改到 {month} 月 {day} 日",
               "promote": "改成生效", "demote": "降回试用", "severity": "改了软硬", "direction": "改了方向",
               "other": "改了", "projects": "改了用在哪些项目", "create": "新记", "merge": "合并", "text": "改字", "delete": "删除", "restore": "找回",
               "share": "分享给同事", "unshare": "收回来自己用"}
RECENT_WHAT_NO_DAY = {"mute": "停用", "remute": "改了停用的日子"}   # 停到哪天读不出来时
# 规则那一行的开关就是那个提交按钮: 按钮上的字(「停用 90 天」/「恢复」)鼠标移到开关上、键盘停到时才看得见, 往左铺开、盖住录入日,
# 平时只有开关(字的宽度是 0, 不会有一块看不见却点得到的地方); 触屏上没有「移到」, 只留开关, 字给读屏听、点开那一条也写着。
_RULES_EDIT_CSS = """
.result{margin:16px 0 0;padding:12px 20px;background:var(--card);border:1px solid var(--line);border-radius:var(--radius-container);font-weight:600}
.result.err{border-color:var(--err);color:var(--err)}
.result.ok{border-color:transparent;background:var(--tint);color:var(--deep)}
.act{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin:0}
.act button{min-height:40px;padding:4px 16px;border:1px solid var(--btn-line);border-radius:var(--radius-control);background:var(--btn);color:var(--text);font:inherit;font-size:14px;font-weight:600;line-height:1.5;cursor:pointer;white-space:nowrap;transition:background-color 120ms var(--ease-out)}
.act button:hover{border-color:var(--primary)}
.act button:active{background:var(--head-bg)}
.act button:focus-visible{outline:2px solid var(--primary);outline-offset:2px}
.rule .act{flex-wrap:nowrap;justify-content:flex-end;width:44px;justify-self:end}
.rule .act button{position:relative;display:inline-flex;flex:none;align-items:center;gap:12px;min-height:32px;margin:-2px 0 0;padding:0 2px;border:0;background:var(--card);color:var(--text);font-size:0}
.rule.week .act button{background:none}
.rule .act button::after{content:"";flex:none;width:40px;height:24px;margin-left:-12px;border-radius:var(--radius-control);background:var(--field-brand)}
.rule .act button::before{content:"";position:absolute;right:6px;top:50%;width:16px;height:16px;border-radius:calc(var(--radius-control) - 4px);background:var(--on-field);transform:translateY(-50%)}
.rule.off .act button::after{background:var(--faint)}
.rule.off .act button::before{background:var(--card);transform:translate(-16px,-50%)}
@media (hover:hover){.rule .act button:hover{padding-left:12px;font-size:14px}.rule .act button:hover::after{margin-left:0}}
.rule .act button:focus-visible{padding-left:12px;font-size:14px}.rule .act button:focus-visible::after{margin-left:0}
.recent .log li{gap:0 12px}
.recent .log .what{grid-column:1/3;font-weight:600}
.recent .log .of{grid-column:1/3;grid-row:2;color:var(--sub);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.recent .log time,.recent .log .who{grid-row:3}
.recent .log .act{grid-column:3;grid-row:1/4}
@media (hover:none){.rule .act button,.rule .act button:focus-visible{padding:0 2px;font-size:0}.rule .act button:focus-visible::after{margin-left:-12px}}
@media (pointer:coarse){.act button,.rule .act button{min-height:44px}}
@media (max-width:780px){.recent .log .of{white-space:normal}}""".rstrip()

# 「用没用上」那一行(core._rules_page_use 的代号 → 字)
# 停着的不说「下一批不带」(复审): 停到几点就到几点, 过了点开的那一批照带(简报每次现读), 只说到期之前的不带。
USE_NEXT = {"carried": "下一批会带上", "squeezed": "现在挤不进去", "other": "只管另一种贴",
            "other_squeezed": "只管另一种贴, 现在挤不进去", "comments": "写评论时带, 写内容时不带", "off": "现在不生效, 下一批不带",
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
USE_HINT = ("「近 {days} 天守住几篇」: 前面是守住的, 后面是查过的; 「—」是这条查不到或者还没查过, 点开那一条写着是哪一种。下一批会不会带上, "
            "照写作台挑规则的同一套算(硬约束每批都带; 软规则通用的、本项目的各最多 {cap} 条, 排不进的标「挤不进下一批」; "
            "只管另一种贴的只管卡上标了那种贴的稿, 不算没用)。"
            "按这批写什么(打法、题目)还会再筛一道, 这里没算: 跟这批不相干的会拿掉, 挤不进去的可能因此补上, 打法定了方向的那一批里"
            "另一个方向的会分到「只管另一种贴」。查了几篇只数这个项目近 {days} 天(北京时间)查过的稿子: 一篇改过几版的按判出了结果的"
            "最新一版算; 每道题都判了守住才算守住, 拿不准的、没判出来的算查了、不算守住; 规则改过字的从改完那次算起; "
            "代码查的、只看评论或话题的、项目没接查稿的, 都查不到。")
USE_UNREAD_NOTE = "{what}, 这次没读到。刷新页面再看。"
USE_COLUMN = "近 {days} 天守住几篇"


def _day(value) -> str:
    d = _beijing(value)
    return f"{d.year} 年 {d.month} 月 {d.day} 日" if d else ""


def _short_day(value, sent: datetime | None) -> str:
    """录入日那一格: 链接发出(``sent``)之前 330 天以内的是「MM-DD」(不会和去年同一天认混), 更早的是「YYYY-MM」;
    读不出来是「—」。哪年哪月哪日在 title 里。"""
    d = _beijing(value)
    if d is None:
        return "—"
    return f"{d:%m-%d}" if sent is not None and sent - d < timedelta(days=330) else f"{d:%Y-%m}"


def _edit_form(edit: dict, head: str = "") -> str:
    """一条规则右边的开关(v4): 一个不带 action 的表单, 隐藏的几项都过 _e。按钮上的字就是点了会怎样, 画成开关见 _RULES_EDIT_CSS。
    ``head``: 规则开头几个字, 只进读屏的名字 —— 一页几十个开关, 光念「停用 90 天」分不清是哪一条。"""
    op = edit.get("op") if edit.get("op") in _EDIT_LABELS else "mute"
    return _switch_form(edit, op, _EDIT_LABELS[op], head, "act")


def _switch_form(edit: dict, op: str, label: str, head: str, cls: str) -> str:
    fields = (("op", op), ("memory_id", edit.get("memory_id")), ("seen_status", edit.get("status")),
              ("seen_muted_until", edit.get("muted_until")))
    return (f"<form method=\"post\" class=\"{cls}\">"
            + "".join(f"<input type=\"hidden\" name=\"{_e(k)}\" value=\"{_e(v)}\">" for k, v in fields)
            + "<button type=\"submit\"" + (f" aria-label=\"{_e(label)}：{_e(head)}\"" if head else "")
            + f">{_e(label)}</button></form>")


def _edit_hint(edit: dict, mute_until) -> str:
    if edit.get("op") in ("off_me", "on_me"):
        return EDIT_OFF_ME_HINT if edit["op"] == "off_me" else EDIT_ON_ME_HINT
    if edit.get("op") == "unmute":
        return EDIT_UNMUTE_HINT
    until = _beijing(mute_until)
    return EDIT_MUTE_HINT.format(month=until.month, day=until.day) if until else EDIT_MUTE_HINT.split("; ")[0]


def _recent_what(code, mute_to) -> str:
    code = str(code or "")
    if code in ("mute", "remute"):
        day = _beijing(mute_to)
        return RECENT_WHAT[code].format(month=day.month, day=day.day) if day else RECENT_WHAT_NO_DAY[code]
    return RECENT_WHAT.get(code) or RECENT_WHAT["other"]


def _log_time(value) -> str:
    when = _beijing(value)
    return (f"<time title=\"{when.year} 年 {when.month} 月 {when.day} 日 {when:%H:%M}\">{when:%m-%d %H:%M}</time>" if when
            else "<time>时间不详</time>")


def _recent_row(r: dict) -> str:
    """「最近改过的」一行: 几时 | 谁 | 改了什么 | 哪条规则 | 能撤的有个按钮。在哪改的、规则编号的前 8 位在 title 里。"""
    via = RECENT_VIA.get(str(r.get("via") or ""))
    head = str(r.get("head") or "") + ("…" if r.get("more") else "")
    codes = r.get("what") if isinstance(r.get("what"), (list, tuple)) else []
    what = "、".join(_recent_what(c, r.get("mute_to")) for c in codes) or RECENT_WHAT["other"]
    if r.get("undo_row"):
        what = RECENT_UNDO_PREFIX + what
    edit_id = r.get("edit_id")
    form = ""
    if r.get("can_undo") and isinstance(edit_id, int) and not isinstance(edit_id, bool) and edit_id > 0:
        form = (f"<form method=\"post\" class=\"act\"><input type=\"hidden\" name=\"op\" value=\"{'own_undo' if r.get('own') else 'undo'}\">"
                f"<input type=\"hidden\" name=\"edit_id\" value=\"{_e(edit_id)}\">"
                f"<button type=\"submit\" aria-label=\"{_e(RECENT_UNDO_LABEL)}：{_e(what)}，{_e(head)}\">{_e(RECENT_UNDO_LABEL)}</button></form>")
    more = " · ".join(([via] if via else []) + [f"编号 {r.get('mid8') or ''}"])
    return (f"<li title=\"{_e(more)}\">{_log_time(r.get('when'))}<span class=\"who\">{_e(str(r.get('by') or '').strip() or '不详')}</span>"
            f"<span class=\"what\">{_e(what)}</span><span class=\"of\">{_e(head)}</span>{form}</li>")


def _recent_block(recent: dict) -> str:
    rows = [r for r in recent.get("rows") or [] if isinstance(r, dict)]
    if recent.get("unread"):
        inner = f"<p class=\"note\">{_e(RECENT_UNREAD)}</p>"
    elif not rows:
        return ""
    else:
        inner = "<div class=\"list\"><ul class=\"log\">" + "".join(_recent_row(r) for r in rows) + "</ul></div>"
    return f"<section class=\"blk recent\"><div class=\"hd\"><h2>{_e(RECENT_TITLE)}</h2></div>{inner}</section>"


_COPY_ID_RE = re.compile(r"编号 ([0-9a-zA-Z]{1,8})\)")


def _rule_id8(r: dict) -> str:
    """规则编号的前 8 位(库里只有能改的那几条、和带复制回对话那一句的才给得出来), 没有是空串。"""
    edit = r.get("edit")
    if isinstance(edit, dict):
        return str(edit.get("memory_id") or "")[:8]
    got = _COPY_ID_RE.search(str(r.get("copy") or ""))
    return got.group(1) if got else ""


def _head(content, most: int = 24) -> str:
    """规则第一行的开头几个字; 没写完的带省略号(「500 字」断成「50」会被看成另一个数)。"""
    lines = [ln.strip() for ln in str(content or "").split("\n") if ln.strip()]
    first = lines[0] if lines else ""
    return first[:most] + ("…" if len(first) > most or len(lines) > 1 else "")


_USED_FOR = {"写内容": "管内容", "写评论": "管评论", "写内容和写评论": "内容评论都管"}


def _rule_chips(r: dict) -> str:
    """规则原文后面的小标签: 只有和平常(生效中、团队的、通用、只管本项目、下一批会带上)不一样的才有。"""
    state = str(r.get("state") or "").strip()
    direction = str(r.get("direction") or "").strip()
    nxt = str((r.get("use") or {}).get("next") or "") if isinstance(r.get("use"), dict) else ""
    chips = []
    if str(r.get("layer") or "").strip().lower() == "personal":
        chips.append(("我的", "mine", _RULE_LAYERS["personal"]))
    by, used = str(r.get("shared_by") or "").strip(), _USED_FOR.get(str(r.get("used_for") or ""))
    if by:
        chips.append((f"{by}分享的" + (f" · {used}" if used else ""), "", ""))
    if str(r.get("scope") or "") == "global":
        chips.append(("所有项目", "", _RULE_SCOPES["global"]))
    if direction and direction != "通用":
        chips.append((f"只管{direction}", "", state if state == "方向不符" else ""))
    if state == "已停用":
        until = _beijing(r.get("muted_until"))
        chips.append((f"停到 {until.month} 月 {until.day} 日" if until else "停着", "", state))
    elif state and state not in ("生效中", "方向不符"):
        chips.append((state, "", ""))                          # 试用; 库里来不了的怪值也照原样出, 不当成在用
    if nxt in ("squeezed", "other_squeezed"):
        chips.append(("挤不进下一批", "low", USE_NEXT[nxt]))
    return "".join(f"<span class=\"chip{' ' + cls if cls else ''}\"" + (f" title=\"{_e(name)}\"" if name else "") + f">{_e(text)}</span>"
                   for text, cls, name in chips)


def _use_cell(use, days: int) -> str:
    """「守住/查过」那一格: 一根条加两个数; 只算了一部分的多「部分」两个字; 查不到的是「—」; 没读到的「—」变黄。整句在 title。"""
    if not isinstance(use, dict):
        return "<span></span>"
    check = use.get("check") if isinstance(use.get("check"), dict) else {}
    said = _use_bits(use, days)[1]
    done, held = check.get("checked"), check.get("held")
    if isinstance(done, int) and isinstance(held, int) and done > 0:
        full = " all" if held >= done else ""        # 全守住的不画条, 只写数
        part = "<span class=\"chip\">部分</span>" if check.get("partial") else ""
        return (f"<p class=\"met{full}\" title=\"{_e(said)}\">{part}<meter min=\"0\" max=\"{done}\" value=\"{held}\" aria-label=\"{_e(said)}\">"
                f"</meter><b>{held}/{done}</b></p>")
    known = bool(check.get("none")) or isinstance(done, int)
    return f"<p class=\"met{' none' if known else ' un'}\" title=\"{_e(said)}\"><b role=\"img\" aria-label=\"{_e(said)}\">—</b></p>"


def _rule_html(r: dict, days: int = 30, *, editing: bool = False, mute_until=None,
               sent: datetime | None = None) -> str:
    state = str(r.get("state") or "").strip()
    day = _day(r.get("created_at"))
    layer = str(r.get("layer") or "").strip().lower()
    edit = r.get("edit") if editing and isinstance(r.get("edit"), dict) else None
    said = str(r.get("said") or "").strip()
    copy = str(r.get("copy") or "").strip()
    use = r.get("use")
    lines = [ln.strip() for ln in str(r.get("content") or "").split("\n") if ln.strip()]
    direction = str(r.get("direction") or "").strip() or "通用"
    facts = [f"{day}录入" if day else "录入日期不详", _RULE_LAYERS.get(layer, ""), f"方向: {direction}",
             _RULE_SCOPES.get(str(r.get("scope") or ""), _RULE_SCOPES["project"]), "" if state == "生效中" else state,
             f"编号 {_rule_id8(r)}" if edit else "", "" if said or r.get("said_private") else SAID_MISSING]
    about = [f"<p>{_e(' · '.join(x for x in facts if x))}</p>"]
    if isinstance(use, dict):
        about.append(f"<p class=\"use\">{_e('; '.join(_use_bits(use, days)))}</p>")
    lock = ""
    if str(r.get("scope") or "") == "global":
        lock = PERSONAL_GLOBAL_NOTE if layer == "personal" else GLOBAL_RULE_NOTE
    elif edit is None and r.get("readonly"):
        lock = TEAM_RULE_READONLY_NOTE
    if edit is not None:
        about.append(f"<p>{_e(_edit_hint(edit, mute_until))}</p>")     # v4: 开关替掉复制回对话的那一句
        if edit.get("all"):
            about.append(_switch_form(edit, "mute", EDIT_MUTE_ALL_LABEL, _head(r.get("content")), "do-own"))
    elif lock:
        about.append(f"<p>{_e(lock)}</p>")
    elif copy:
        about.append(f"<p>要改它, 把这一句复制回写作台的对话里:</p><p class=\"say\">{_e(copy)}</p>")
    # 右边那一格: 能改的是开关, 改不了的是一把锁(为什么在 title 和点开之后); 只读的页面上谁都不能点, 这一格整个不要
    right = (_edit_form(edit, _head(r.get("content"))) if edit is not None else
             f"<span class=\"lock\" role=\"img\" aria-label=\"{_e(lock)}\" title=\"{_e(lock)}\"></span>" if editing and lock else "")
    cls = "rule" + ("" if state in ("生效中", "方向不符") else " off") + (" week" if r.get("week") else "")
    return (f"<article class=\"{cls}\"><time class=\"when\"" + (f" title=\"{_e(day)}录入\"" if day else " title=\"录入日期不详\"")
            + f">{_e(_short_day(r.get('created_at'), sent))}</time><div class=\"txt\"><details><summary><span class=\"body\">"
            + "<br>".join(_e(x) for x in lines) + f"</span>{_rule_chips(r)}</summary><div class=\"in\">{''.join(about)}</div></details>"
            + (f"<q class=\"said\">{_e(said)}</q>" if said else "") + "</div>" + _use_cell(use, days) + right + "</article>")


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


# 「多久没更新」(2026-12-11; docs/deskcore.md §3.54), 数据是 core.rules_page_data 的 ``freshness``(见 core._rules_page_freshness)。
# 12-22 起页头右边只写缺的、旧的、没读到的(_fresh_issues), 一切正常一个字不写; 原来那一整行(_fresh_line)收进页尾的
# 「口径和怎么改」。没有 ``freshness`` 的页面数据(12-11 之前的)两处都不出。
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
# 规则体检(D-232 / D-233): 只在有重复、有冲突, 或者这次没核验成时才有一条, 放在第一条规则前面。计数按全量算(明细只列前
# GOV_LIST_MAX 组 / 处, 截断不改总数), 为 0 的那一项不写; 三项全零就整条不出。没核验成和「没毛病」不能看着一样, 那一句照出。
GOV_CONFLICT = "疑似冲突 {n} 处"
GOV_DUP = "重复 {n} 组"
GOV_RETIRE = "可归档 {n} 条"
GOV_UNKNOWN = "规则里有没有重复、冲突, 这次没核验成。刷新页面再看。"
GOV_MORE_CLUSTERS = "另有 {n} 组重复没有列出来。"
GOV_MORE_CONFLICTS = "另有 {n} 处冲突没有列出来。"
GOV_NOTE = "规则满 30 条才查重复和冲突, 有才在最上面写一条; 只是统计, 不会自动改规则。"
GOV_CLEAN = "这次查了 {n} 条, 没有明显的重复和冲突。"
GOV_LIST_MAX = 12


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


def _fresh_line(fresh: dict, *, card_here: bool) -> str:
    """整行: 团队规则最后新记 · 项目底稿（共享基线） · 背景卡 · 本周方向, 收在页尾的说明里。``card_here`` 是这一页上有没有
    背景卡。字都过 _e。"""
    if fresh.get("error"):
        return f"<dd class=\"fresh\">{_e(FRESH_ERROR)}</dd>"
    parts = [_fresh_last(fresh.get("team_rule_last_added"), fresh.get("days_since"))[0]]
    if "has_shared_baseline" in fresh:
        parts.append(FRESH_BASELINE + _fresh_yes(fresh["has_shared_baseline"]))
    parts.append(FRESH_CARD + (FRESH_CARD_OFF if fresh.get("card_in_brief") is False
                               else _fresh_yes(fresh.get("has_background_card"))))
    direction = str(fresh.get("weekly_direction") or "").strip()
    if direction:
        parts.append(FRESH_DIRECTION + (WEEKLY_CARD_NOT_HERE if direction == WEEKLY_IN_CARD and not card_here else direction))
    return f"<dd class=\"fresh\">{_e(' · '.join(parts))}</dd>"


def _fresh_issues(fresh: dict, *, any_rule: bool) -> list[tuple[str, bool]]:
    """页头右边那几格(字, 标不标黄): 太久没新记、缺底稿、缺背景卡、哪一样没读到。都正常是空的。"""
    if fresh.get("error"):
        return [(FRESH_ERROR, True)]
    out: list[tuple[str, bool]] = []
    last, stale = _fresh_last(fresh.get("team_rule_last_added"), fresh.get("days_since"))
    if stale:
        out.append((f"团队规则 {fresh['days_since']} 天没新记", True))
    elif last.endswith(FRESH_UNREAD):
        out.append(("团队规则哪天新记的, 这次没读到", True))
    elif last.endswith(FRESH_NONE) and any_rule:
        out.append(("还没有团队规则", False))
    if "has_shared_baseline" in fresh and fresh["has_shared_baseline"] is not True:
        out.append(("没有项目底稿", False) if fresh["has_shared_baseline"] is False else ("项目底稿这次没读到", True))
    if fresh.get("card_in_brief") is not False and fresh.get("has_background_card") is not True:     # 开关关着是全站的事, 只在页尾写
        out.append(("没有背景卡", False) if fresh.get("has_background_card") is False else ("背景卡这次没读到", True))
    return out


# 「本周方向」那条团队规则的开头(同 core.RULES_PAGE_WEEKLY_RULE_HEADS, tests/test_rules_page_freshness.py 钉着两边一样)
WEEKLY_RULE_HEADS = ("评论区：本周方向", "评论区:本周方向")
# 方向写在背景卡里时 core 给的那一句(同 core.RULES_PAGE_WEEKLY_CARD_DIRECTION): 不缺什么, 页头不写, 页尾照写。
# 只有 v4 链接的页面上有那一块; 别的页面(只读链接、卡没读到)说「见本页」是让人白找, 换第二句
WEEKLY_IN_CARD = "已随项目背景卡同步（见本页「我的背景卡」）"
WEEKLY_CARD_NOT_HERE = "写在项目的背景卡里，写稿时会带上"


def _lift_weekly(rules: list[dict]) -> tuple[list[dict], bool]:
    """「本周方向」那条在用的团队规则提到它那一块的第一条、底色不一样: 不用在页头写一句「见下面哪条」。"""
    week = [r for r in rules if str(r.get("layer") or "team") == "team" and r.get("state") in ("生效中", "方向不符")
            and str(r.get("content") or "").lstrip().startswith(WEEKLY_RULE_HEADS)]
    return [dict(r, week=True) for r in week] + [r for r in rules if not any(r is w for w in week)], bool(week)


def _unread_note(rules: list[dict], days: int) -> str:
    """有规则的「下一批带不带」「守住几篇」没读到时, 规则前面的那一句: 没读到的不能看着像「会带上」「没查过」。"""
    uses = [r["use"] for r in rules if isinstance(r.get("use"), dict)]
    nxt = sum(1 for u in uses if str(u.get("next") or "") not in USE_NEXT)
    chk = sum(1 for u in uses if "—" in _use_cell(u, days) and "met un" in _use_cell(u, days))
    what = ([f"{'' if nxt == len(uses) else f'有 {nxt} 条规则'}下一批带不带"] if nxt else []) \
        + ([f"{'' if chk == len(uses) else f'有 {chk} 条规则'}近 {days} 天守住几篇"] if chk else [])
    return f"<p class=\"note\">{_e(USE_UNREAD_NOTE.format(what='、'.join(what)))}</p>" if what else ""


def _rules_block(title: str, cls: str, rules: list[dict], days: int = 30, *, editing: bool = False,
                 mute_until=None, sent: datetime | None = None) -> str:
    column = (f"<span class=\"n\">{_e(USE_COLUMN.format(days=days))}</span>"
              if any(isinstance(r.get("use"), dict) for r in rules) else "")
    return (f"<section class=\"blk {cls}{' acts-on' if editing else ''}\"><div class=\"hd\"><h2>{_e(title)}"
            f"<span class=\"n\">{len(rules) or '—'}</span></h2>{column}</div>"
            + ("<div class=\"list\">" + "".join(_rule_html(r, days, editing=editing, mute_until=mute_until, sent=sent)
                                                for r in rules) + "</div>" if rules else "") + "</section>")


def _tags_block(tags) -> str:
    """每篇最后那一行话题: 先一句话说几个、谁写, 固定带的照样子画出来(带锁的是负责人锁的), 再一句去哪改; 底下是按条件加的和
    最近的改动。几个原来画成虚线框「自己写 9 个」, 写手当成输入框去点(2026-12-29), 所以写成普通的一句话。
    没有交付模板、模板不管话题的项目整块不出(话题照规则写, 页尾说明里有一句)。"""
    if not isinstance(tags, dict) or tags.get("unmanaged"):
        return ""
    head = "<section class=\"blk\"><div class=\"hd\"><h2>交付稿的话题</h2></div>"
    if tags.get("broken"):
        return head + "<p class=\"note\">交付模板现在读不出来, 请截图发 owner。</p></section>"

    def _named(value) -> list[str]:
        return [str(t).strip() for t in (value if isinstance(value, (list, tuple)) else []) if str(t).strip()]
    locked = _named(tags.get("locked"))
    fixed = _named(tags.get("fixed"))
    own = tags.get("content")
    row = [f"<span class=\"tag locked\" title=\"负责人锁的, 对话里去不掉\">{_e('#' + t)}</span>" if t in locked else
           f"<span class=\"tag\">{_e('#' + t)}</span>" for t in fixed + [t for t in locked if t not in fixed]]
    conds = [c for c in tags.get("conditional") or [] if isinstance(c, dict)]
    cond = "".join("<li>标题或正文提到" + _e("".join(f"「{w}」" for w in c.get("when_any") or []))
                   + f"<span class=\"tag\">{_e('#' + str(c.get('add')))}</span></li>" for c in conds)
    log = "".join(f"<li>{_log_time(e.get('at'))}<span class=\"who\">{_e(str(e.get('by') or '').strip() or '不详')}</span>"
                  f"<span class=\"what\">{_e('; '.join(str(c) for c in e.get('changes') or []) or '没有记下改了什么')}</span></li>"
                  for e in tags.get("log") or [] if isinstance(e, dict))
    say = ([f"每篇 <b>{_e(own)}</b> 个话题，AI 写稿时按内容写"] if own else []) + (["另外固定带" if own else "每篇固定带"] if row else [])
    what = ("<ul class=\"kv\">" + "".join(f"<li>{x}</li>" for x in say) + "</ul>" if say else "" if cond else "<p class=\"empty\">不带话题。</p>") \
        + (f"<p class=\"tagrow\">{''.join(row)}</p>" if row else "")
    return (head + "<div class=\"pane\">" + what + f"<p class=\"how\">{_e(TAGS_HOW.format(n=6 if own == 4 else 4))}</p>"
            + (f"<ul class=\"cond\">{cond}</ul>" if cond else "") + (f"<ul class=\"log\">{log}</ul>" if log else "")
            + "</div></section>")


_COMMENT_SET_LEAD = "一组评论里"
_COMMENT_MIX_BROKEN = "一组评论的配比现在读不出来"       # core._rules_page_comments 的那一句, 标黄
_NUMBER_RE = re.compile(r"(\d+(?:~\d+)?%?)")


def _comments_block(lines: list[str]) -> str:
    """评论的配比和条数: 数字放大; 几条都是「一组评论里…」的归在一个组头下, 组头写一次。没有另外定的整块不出。"""
    if not lines:
        return ""

    def _li(text: str) -> str:
        return "<li>" + "".join(f"<b>{_e(x)}</b>" if i % 2 else _e(x) for i, x in enumerate(_NUMBER_RE.split(text))) + "</li>"
    group = [x[len(_COMMENT_SET_LEAD):] for x in lines if x.startswith(_COMMENT_SET_LEAD)]
    rest = [x for x in lines if not x.startswith(_COMMENT_SET_LEAD)]
    broken = "".join(f"<p class=\"note\">{_e(x)}</p>" for x in rest if x.startswith(_COMMENT_MIX_BROKEN))
    rest = [x for x in rest if not x.startswith(_COMMENT_MIX_BROKEN)]
    return ("<section class=\"blk\"><div class=\"hd\"><h2>评论</h2></div>" + broken + "<div class=\"pane\">"
            + (f"<p class=\"lead\">{_COMMENT_SET_LEAD}</p><ul class=\"kv\">{''.join(_li(x) for x in group)}</ul>" if group else "")
            + (f"<ul class=\"kv\">{''.join(_li(x) for x in rest)}</ul>" if rest else "") + "</div></section>")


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


def _governance_block(gov: dict, heads: dict[str, str] | None = None) -> str:
    """D-232 W2: 第一条规则前面的规则体检(只读; 项目规则池 >= 30 条时 core.rules_page_data 才带 ``governance``)。

    12-22 起只在有事时出声: 三项全零整条不出; 核验不成是一句话, 不补零; 有的话折叠条上只写不是零的那几项, 计数按全量
    (duplicate_clusters 的组数、retire_candidates 去重后的候选数、conflicts 的处数, 明细截断到前 GOV_LIST_MAX 项也不改总数)。
    低于门槛 core 不带这个键, 这里一个字不出。纯服务端渲染: 没有脚本、没有内联样式、没有归档入口、没有任何写操作。
    D-235: 冲突那一行不露 type 代号, 写 ruleaudit 给 CLI 定的那句固定中文说明; 明细开头的部位代号换成中文(_gov_detail)。
    ``heads``: 编号前 8 位 → 规则开头几个字(这一页上本来就有的那几条), 编号后面跟着写出来, 不用拿编号去下面找。"""
    if not isinstance(gov, dict):
        return ""
    if not _gov_verified(gov):
        return f"<p class=\"note\">{_e(GOV_UNKNOWN)}</p>"
    clusters, conflicts = gov["duplicate_clusters"], gov["conflicts"]
    retire_n = len({x for x in gov["retire_candidates"] if x})          # 去重后的候选 ID 数
    found = [t.format(n=n) for t, n in ((GOV_CONFLICT, len(conflicts)), (GOV_DUP, len(clusters)), (GOV_RETIRE, retire_n)) if n]
    if not found:
        return ""

    def _ids(values) -> str:
        shown = []
        for x in values:
            head = (heads or {}).get(str(x or "")[:8])
            shown.append(f"<code>{_gov_id(x)}</code>" + (f"「{_e(head)}」" if head else ""))
        return "、".join(shown)
    lines = []
    if conflicts:
        from . import ruleaudit                     # 冲突类型的中文说明和 CLI 用同一份(只在有冲突时才用得上)
        for c in conflicts[:GOV_LIST_MAX]:
            kind = ruleaudit.public_conflict(c)["description"]     # 写手看不懂 max_len_conflict 这类代号
            lines.append(f"<li>{_e(kind)}（{_ids(_gov_items(c.get('rule_ids'))[:4])}）：{_e(_gov_detail(c.get('detail'))[:160])}</li>")
        if len(conflicts) > GOV_LIST_MAX:
            lines.append(f"<li>{_e(GOV_MORE_CONFLICTS.format(n=len(conflicts) - GOV_LIST_MAX))}</li>")
    for c in clusters[:GOV_LIST_MAX]:
        retire = _gov_items(c.get("retire"))
        lines.append(f"<li>保留 {_ids([c.get('keep')])}" + (f"，可归档 {_ids(retire[:8])}" if retire else "")
                     + (" 等" if len(retire) > 8 else "") + "</li>")
    if len(clusters) > GOV_LIST_MAX:
        lines.append(f"<li>{_e(GOV_MORE_CLUSTERS.format(n=len(clusters) - GOV_LIST_MAX))}</li>")
    return (f"<details class=\"gov\"><summary>{_e(' · '.join(found))}</summary>"
            + (f"<ul>{''.join(lines)}</ul>" if lines else "") + "</details>")


def _notes(page: dict, *, editing: bool, days: int, use: dict, use_on: bool, fresh: dict | None) -> str:
    """页尾那一个默认关着的「口径和怎么改」: 原来散在页头和每块标题下面的说明都在这里, 只在这里写一次。"""
    tags = page.get("tags")
    managed = isinstance(tags, dict) and not tags.get("unmanaged")
    items = [("怎么改", _e((EDIT_FOOT_MINE if isinstance(page.get("mine"), dict) else EDIT_FOOT if editing else VIEW_FOOT) + _valid(page.get("expires_at")))), ("小标签", _e(_RULE_STATE_HINT))]
    if use_on:
        items.append(("用没用上", _e(USE_HINT.format(cap=int(use.get("cap") or 0), days=days))))
    gov = page.get("governance")
    if isinstance(gov, dict):
        clean = _gov_verified(gov) and not (gov["duplicate_clusters"] or gov["conflicts"] or any(gov["retire_candidates"]))
        items.append(("重复和冲突", _e(GOV_NOTE + (GOV_CLEAN.format(n=gov["total"]) if clean else ""))))
    if isinstance(page.get("mine"), dict):
        items.append((MINE_TITLE, _e(MINE_HINT)))
    if editing and isinstance(page.get("recent"), dict):
        items.append((RECENT_TITLE, _e(RECENT_HINT)))
    if editing and page.get("card"):
        version = page["card"].get("version") if isinstance(page["card"], dict) else None
        items.append(("我的背景卡", _e((f"团队的原卡现在是第 {version} 版。" if version else "") + CARD_HINT)))
    items += [("话题", _e(TAGS_HINT if managed else "这个项目的交付模板不管话题: 话题照上面的规则写。" if isinstance(tags, dict)
                        else "这个项目没有交付模板: 话题照上面的规则写。")),
              ("评论", _e(("" if page.get("comments") else "这个项目没有另外定评论的条数和配比。")
                        + "要改一组评论里提品牌、中性、短评各占几成, 在写作台的对话里直接说。")),
              ("项目总要求", _e("负责人建项目时写下的整体要求(不是一条规则), 每次写稿都带着, 这里只列开头; 要改找负责人。"))]
    body = "".join(f"<dt>{_e(k)}</dt><dd>{v}</dd>" for k, v in items)
    if fresh is not None:
        card = page.get("card") if editing else None
        body += "<dt>这个项目现在</dt>" + _fresh_line(fresh, card_here=isinstance(card, dict) and not card.get("unavailable"))
    return f"<details class=\"more\"><summary>{_e(MORE_SUMMARY)}</summary><dl>{body}</dl></details>"


TAGS_HOW = "要改个数或固定带的，在写作台的对话里说，比如「这个项目以后每篇写 {n} 个话题」。"      # {n}: 别和现在的个数一样
TAGS_HINT = ("每篇带几个话题、固定带哪几个, 交付稿按这里的设置拼; 上面的规则里写了别的个数或固定话题的, 以这里为准。话题该写什么"
             "内容照规则。要改个数和固定带的, 在写作台的对话里直接说(比如「这个项目以后每篇写 4 个话题」); 带锁的是负责人锁的, "
             "对话里去不掉, 它和按条件加的都找负责人。")
CARD_FULL = "已经满五行了, 删掉一行才能再加"
CARD_HINT = ("改动只用于你自己的写作, 不影响运营和同事。红线必须保留, 只能改建议说法; 事实里的数字要和原文一致。"
             "团队换过原文的那几处, 对照新的内容再决定要不要重新改。我的补充最多五行, 每行 60 字; 评论工具不用这里的内容。")


def render_rules(page: dict, nonce: str | None = None, *, now: float | None = None) -> str:
    """「本项目的规定」那一页的数据(``core.rules_page_data`` 的结果) → 一整份 HTML。没有脚本。没有 ``edit`` 的(v2 / v3
    令牌)只读: 没有表单、没有按钮。带 ``edit`` 的(v4, 2026-12-10)多: 页头下面一句别转给别人, ``edit.result`` 是认识的代号时
    出一句结果, 能改的那几条右边是开关; 带 ``recent`` 的(2026-12-11)在软规则后面多「最近改过的」一块, 带 ``card`` 的多写手
    自己的背景卡。怎么排见上面那段注释(12-22, TV D-277)。``nonce`` 同 ``render``, ``now`` 只管「链接快到期」那一格。
    库里来的字全部转义。"""
    nonce = nonce or secrets.token_urlsafe(16)
    project = str(page.get("project") or "").strip() or "写作台"
    rules = [r for r in page.get("rules") or [] if isinstance(r, dict)]
    fresh = page.get("freshness") if isinstance(page.get("freshness"), dict) else None
    lifted = False
    if fresh and fresh.get("weekly_direction"):
        rules, lifted = _lift_weekly(rules)
    hard = [r for r in rules if r.get("severity") == "hard"]
    soft = [r for r in rules if r.get("severity") != "hard"]
    edit = page.get("edit") if isinstance(page.get("edit"), dict) else None
    editing = edit is not None
    result_code = str((edit or {}).get("result") or "")
    result = EDIT_RESULTS.get(result_code) if editing else None
    result_class = ("result ok" if result_code in RESULT_OK else "result err" if result_code in RESULT_ERR
                    else "result")
    comments = [str(x) for x in page.get("comments") or [] if str(x).strip()]
    base = page.get("baseline") if isinstance(page.get("baseline"), dict) else {}
    chars = int(base.get("chars") or 0)
    use = page.get("use") if isinstance(page.get("use"), dict) else {}
    days = int(use.get("days") or 30)
    use_on = bool(use) and any(isinstance(r.get("use"), dict) for r in rules)
    # 录入日写不写年份照链接是哪天发的算, 不看服务器的钟: 同一份数据出同一页
    until = _beijing(page.get("expires_at"))
    sent = until - timedelta(days=RULES_VALID_DAYS) if until else None
    issues = _fresh_issues(fresh, any_rule=bool(rules)) if fresh is not None else []
    if fresh is not None and not lifted and fresh.get("weekly_direction") not in (None, "", WEEKLY_IN_CARD):
        issues.append((FRESH_DIRECTION + str(fresh["weekly_direction"]).strip(), False))     # 不在规则里的: 照数据写出来
    if isinstance(page.get("baseline"), dict) and not chars:
        issues.append(("没有项目总要求", False))
    heads = {_rule_id8(r): _head(r.get("content")) for r in rules if _rule_id8(r)}
    # 自己的风格和规则(§3.68)自己一块、排在最前; 没读到、没有自己身份的, 个人规则照旧和团队的排在一起
    mine = page.get("mine") if editing and isinstance(page.get("mine"), dict) else None
    own = [r for r in rules if r.get("own")] if mine and not mine.get("unread") else []
    if own:
        hard, soft = [r for r in hard if not r.get("own")], [r for r in soft if not r.get("own")]
    kw = {"editing": editing, "mute_until": (edit or {}).get("mute_until"), "sent": sent}
    body = ["<main class=\"wrap rules\">",
            f"<header class=\"top\"><h1>{_e(project)}<span class=\"n\">的规定</span></h1><div class=\"now\">"
            + _due(page.get("expires_at"), now)
            + "".join(f"<span class=\"stale\">{_e(t)}</span>" if warn else f"<span class=\"lack\">{_e(t)}</span>" for t, warn in issues)
            + "</div></header>"
            + (f"<p class=\"keep\">{_e(EDIT_KEEP)}</p>" if editing else "")
            + (f"<p class=\"{result_class}\" role=\"status\">{_e(result)}</p>" if result else "")
            + _unread_note(rules, days) + _governance_block(page.get("governance"), heads)]
    if len(rules) > len(own):
        main = [_rules_block("硬约束", "hard", hard, days, **kw), _rules_block("软规则", "soft", soft, days, **kw)]
    else:
        none = "还没有团队规则。" if mine else "还没有规则。在写作台的对话里说一句「以后都要…」, 就记在这里。"
        main = [f"<section class=\"blk\"><div class=\"pane\"><p class=\"empty\">{none}</p></div></section>"]
    if mine:
        main.insert(0, _mine_block(mine, own, days, (edit or {}).get("mute_until")))
    rest = [_recent_block(page["recent"]) if editing and isinstance(page.get("recent"), dict) else "",
            _writer_card(page["card"]) if editing and page.get("card") else "",
            _tags_block(page.get("tags")), _comments_block(comments),
            f"<section class=\"blk\"><div class=\"hd\"><h2>项目总要求<span class=\"n\">{chars} 字</span></h2></div>"
            f"<div class=\"pane\"><p class=\"head\">{_e(str(base.get('head') or '') + ('…' if base.get('more') else ''))}</p></div></section>"
            if chars else ""]
    if any(rest):                                   # 右边那一栏什么都没有时不分栏
        body += ["<section class=\"cols\"><div>", *main, "</div><div class=\"rest\">", *rest, "</div></section>"]
    else:
        body += main
    body += [_notes(page, editing=editing, days=days, use=use, use_on=use_on, fresh=fresh), "</main>"]
    css = _RULES_CSS + (_RULES_EDIT_CSS if editing else "") + (_CARD_CSS if editing and page.get("card") else "") + (_MINE_CSS if mine else "")
    return _doc(f"{project} · 本项目的规定", "\n".join(x for x in body if x), nonce, script=False, css=css)


# ── 我的写法(2026-12-28, docs/deskcore.md §3.68; 只有 v4、有自己身份的写手) ──────────────────────────────────────────
# 一条一行, 点开就在那一行里改: 字、必须守不守、用在哪几个项目。撤掉、删除不用先点开那一条确认: 撤错删错都找得回来。
# 数据是 core 给的 ``mine``(mywriting.load) 和带 ``own`` 的那几条规则。库里来的字全部转义。
MINE_TITLE = "我的写法"
MINE_UNREAD = "「我的写法」这次没读到，刷新页面再看。"
MINE_EMPTY = "还没有。你改过的稿攒够 3 篇，写作台会自己总结；也可以现在加一条。"
MINE_NO_RULES = "还没有。在写作台的对话里说一句「以后都要…」，或者现在加一条。"
MINE_WAITING = "还有 {n} 篇你改过的稿没学，下次写稿时会学。"
MINE_CLASH = "可能和项目红线冲突："
MINE_GLOBAL = "用在所有项目。停用、恢复在写作台的对话里说。"
MINE_STYLE_EXAMPLE = "比如：结尾停在事情上，不升华。只管评论的，开头写「评论：」"
MINE_RULE_EXAMPLE = "比如：标题不超过 18 个字"
MINE_HINT = ("风格只有你自己写稿时用, 是写作台从你改过的稿里总结的: 你贴回来的精修, 和你的稿发布前改过的地方。你写的、"
             "改过的几条以后学习不会动; 撤掉的不会再学回来。规则是你自己定的要求, 「必须守」的每批都带, 别的适用时用。"
             "平时也只有你自己用; 选「分享给同事」, 写这几个项目的同事下一批起也会带上, 只作建议(对你自己也是), 同事不想用可以只对"
             "自己关掉, 你随时能收回来。"
             "一条可以用在几个项目, 存一次, 选中的项目一起改, 取消的就删掉。和项目红线冲突的提示是照字面比出来的, 可能不准; "
             "真有冲突, 以红线为准。")
_MINE_CSS = """
.mine h2{font-size:26px;font-weight:800;line-height:1.4}
.mine h3{margin:24px 0 8px;font-size:16px}
.mine .hd+h3{margin-top:0}
.mine .list>:first-child{border-top:0}
.own{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:0 16px;align-items:start;padding:12px 20px;border-top:1px solid var(--line)}
.rule.own{grid-template-columns:minmax(0,1fr) auto}
.own .body{margin-right:8px;font-weight:500}
.own .txt{grid-column:1;grid-row:1}
.rule.own .act{grid-column:2;align-self:start}
.own summary,.more-own summary{list-style:none;cursor:pointer}
.own summary::-webkit-details-marker,.more-own summary::-webkit-details-marker{display:none}
.own:not(.rule) summary::after,.more-own summary::after{content:"";display:inline-block;width:6px;height:6px;margin:0 -10px 3px 6px;border:solid var(--faint);border-width:0 1.5px 1.5px 0;transform:rotate(45deg)}
.own:not(.rule) details[open]>summary::after,.more-own[open]>summary::after{margin-bottom:-1px;transform:rotate(-135deg)}
.own summary:hover::after,.more-own summary:hover::after{border-color:var(--text)}
.from{display:block;margin:4px 0 0;color:var(--sub);font-size:14px}
.clash{position:relative;margin:4px 0 0;padding-left:16px;color:var(--warn);font-size:14px;font-weight:600}
.clash::before{content:"";position:absolute;left:0;top:8px;width:8px;height:8px;background:var(--hot)}
.fix{display:grid;gap:12px;margin:12px 0 4px}
.fix textarea{width:100%;padding:12px;border:1px solid var(--btn-line);border-radius:var(--radius-control);background:var(--btn);color:var(--text);font:inherit;line-height:1.6;resize:vertical;field-sizing:content;min-height:56px}
.fix textarea::placeholder{color:var(--faint);opacity:1}
.fix textarea:focus-visible{outline:2px solid var(--primary);outline-offset:-1px}
.picks{display:flex;flex-wrap:wrap;gap:8px;margin:0;padding:0;border:0;min-width:0}
.picks label{position:relative;display:inline-flex;align-items:center;min-height:36px;padding:4px 12px;border-radius:var(--radius-control);background:var(--head-bg);color:var(--sub);font-size:14px;line-height:1.5;cursor:pointer}
.picks input{position:absolute;inset:0;margin:0;opacity:0;cursor:pointer}
.picks label:has(:checked){background:var(--field-brand);color:var(--on-field);font-weight:600}
.picks label:has(:focus-visible){outline:2px solid var(--primary);outline-offset:2px}
.rule:not(.own) .do-own{margin-top:8px}
.do-own{display:flex;flex-wrap:wrap;gap:8px;margin:0}
.do-own button,.own>.act button.off{min-height:40px;padding:4px 16px;border:1px solid var(--btn-line);border-radius:var(--radius-control);background:var(--btn);color:var(--text);font:inherit;font-size:14px;font-weight:600;line-height:1.5;cursor:pointer;white-space:nowrap}
.do-own button:hover{border-color:var(--primary)}
.do-own button:focus-visible{outline:2px solid var(--primary);outline-offset:2px}
.do-own .save{border-color:transparent;background:var(--primary);color:var(--on-primary)}
.do-own .gone{color:var(--err)}
.own:not(.rule)>.act button{min-height:32px;margin:-2px 0}
.more-own{padding:12px 20px;border-top:1px solid var(--line)}
.more-own>summary{color:var(--sub);font-size:14px;font-weight:600}
.more-own .own{padding:12px 0}
.more-own .own:first-of-type{margin-top:8px}
.more-own .own .body{color:var(--faint);font-weight:400}
.mine .wait{margin:8px 0 0;color:var(--sub);font-size:14px}
@media (pointer:coarse){.picks label,.do-own button,.own:not(.rule)>.act button{min-height:44px}.own summary{margin:-8px 0;padding-top:8px;padding-bottom:8px}.more-own>summary{min-height:44px;line-height:44px;margin:-12px 0}}
@media (max-width:780px){.mine h2{font-size:22px}.own,.rule.own{grid-template-columns:minmax(0,1fr) auto;gap:8px 12px;padding:16px}.rule.own .txt,.own .txt{grid-column:1}.rule.own .act{grid-column:2;grid-row:1}.more-own{padding:12px 16px}}""".rstrip()


def _mine_block(mine: dict, rules: list[dict], days: int, mute_until) -> str:
    """「我的写法」: 风格、撤掉的、自己的规则。"""
    head = f"<section class=\"blk mine\"><div class=\"hd\"><h2>{_e(MINE_TITLE)}</h2></div>"
    if mine.get("unread"):
        return head + f"<p class=\"note\">{_e(MINE_UNREAD)}</p></section>"
    names = [(str(p.get("id")), str(p.get("name") or "")) for p in mine.get("projects") or [] if isinstance(p, dict)]
    here = str(mine.get("here") or "")
    style = [x for x in mine.get("style") or [] if isinstance(x, dict)]
    gone = [x for x in mine.get("removed") or [] if isinstance(x, dict)]
    waiting = int(mine.get("waiting") or 0)
    parts = [head, "<h3>风格</h3><div class=\"list\">"]
    parts += [_own_style(x, names) for x in style] or [f"<p class=\"own empty\">{_e(MINE_EMPTY)}</p>"]
    if gone:
        parts.append(f"<details class=\"more-own\"><summary>撤掉的 {len(gone)} 条</summary>" + "".join(
            f"<div class=\"own\"><span class=\"body\">{_e(x.get('text'))}</span>"
            + _own_button("style_back", x.get("key"), "", "恢复", _head(x.get("text"))) + "</div>" for x in gone) + "</details>")
    parts += [_own_add("style_add", MINE_STYLE_EXAMPLE, 120, names, here), "</div>",
              f"<p class=\"wait\">{_e(MINE_WAITING.format(n=waiting))}</p>" if waiting else "",
              "<h3>规则</h3><div class=\"list\">"]
    parts += [_own_rule(r, names, here, days, mute_until) for r in rules] or [f"<p class=\"own empty\">{_e(MINE_NO_RULES)}</p>"]
    parts += [_own_add("rule_add", MINE_RULE_EXAMPLE, 400, names, here), "</div></section>"]
    return "".join(parts)


def _hidden(**fields) -> str:
    return "".join(f"<input type=\"hidden\" name=\"{_e(k)}\" value=\"{_e(v)}\">" for k, v in fields.items())


def _own_button(op: str, key, seen, label: str, head: str) -> str:
    """一行右边那个直接点的按钮。"""
    return (f"<form method=\"post\" class=\"act\">{_hidden(op=op, key=key, seen=seen)}"
            f"<button type=\"submit\" aria-label=\"{_e(label)}：{_e(head)}\">{_e(label)}</button></form>")


_AIMS = (("me", "自己用"), ("must", "自己用，必须守"), ("team", "分享给同事"))


def _own_fields(text: str, cap: int, names: list, chosen, *, name: str, aim=None, example: str = "", everywhere: bool = False) -> str:
    """改一条、加一条共用的几样: 字、(规则才有的)给谁用、用在哪几个项目。只有一个项目可选时不列, 直接带上。"""
    area = (f"<textarea name=\"text\" rows=\"2\" maxlength=\"{cap}\" aria-label=\"{_e(name)}\""
            + (f" placeholder=\"{_e(example)}\"" if example else "") + f" required>{_e(text)}</textarea>")
    who = ("" if aim is None else "<fieldset class=\"picks\" aria-label=\"给谁用\">" + "".join(
        f"<label><input type=\"radio\" name=\"aim\" value=\"{v}\"{' checked' if v == aim else ''}>{_e(label)}</label>"
        for v, label in _AIMS if not (everywhere and v == "team")) + "</fieldset>")
    if everywhere:
        return area + who + f"<p class=\"from\">{_e(MINE_GLOBAL)}</p>"
    if len(names) == 1:
        return area + who + _hidden(p=names[0][0])
    return (area + who + "<fieldset class=\"picks\" aria-label=\"用在哪几个项目\">" + "".join(
        f"<label><input type=\"checkbox\" name=\"p\" value=\"{_e(pid)}\"{' checked' if pid in chosen else ''}>{_e(title)}</label>"
        for pid, title in names) + "</fieldset>")


def _own_add(op: str, example: str, cap: int, names: list, here: str) -> str:
    return (f"<details class=\"more-own\"><summary>加一条</summary><form method=\"post\" class=\"fix\">"
            + _own_fields("", cap, names, {here}, name="加一条", aim="me" if op == "rule_add" else None, example=example)
            + _own_do(op) + "</form></details>")


def _own_do(save: str, *gone: tuple[str, str]) -> str:
    """点开之后最下面一排: 存, 和删除、撤掉。做哪一样由点的那个按钮带(``name=op``); 删的时候字空着也让点(formnovalidate)。"""
    return (f"<p class=\"do-own\"><button type=\"submit\" class=\"save\" name=\"op\" value=\"{save}\">存</button>" + "".join(
        f"<button type=\"submit\" class=\"gone\" name=\"op\" value=\"{op}\" formnovalidate>{_e(label)}</button>" for op, label in gone)
        + "</p>")


def _clash(line) -> str:
    return f"<p class=\"clash\">{_e(MINE_CLASH)}{_e(line)}</p>" if line else ""


def _own_style(x: dict, names: list) -> str:
    key, seen, text = x.get("key"), x.get("seen"), str(x.get("text") or "")
    source = [str(t) for t in x.get("from") or []]
    came = "看" + "、".join(t if t == "你改过的评论" else f"《{t}》" for t in source) + "学的" if source else ""
    used = [p for p in x.get("projects") or [] if any(p == pid for pid, _n in names)]
    new = "<span class=\"chip mine\">新</span>" if x.get("new") else ""
    return (f"<article class=\"own\"><div class=\"txt\"><details><summary><span class=\"body\">{_e(text)}</span>{new}</summary>"
            f"<form method=\"post\" class=\"fix\">{_hidden(key=key, seen=seen)}" + _own_fields(text, 120, names, used, name="改这一条")
            + _own_do("style_save", *([("style_drop_all", f"{len(used)} 个项目都撤")] if len(used) > 1 else [])) + "</form>"
            + (f"<p class=\"from\">{_e(came)}</p>" if came and not new else "") + "</details>"
            + (f"<span class=\"from\">{_e(came)}</span>" if came and new else "") + _clash(x.get("clash")) + "</div>"
            + _own_button("style_drop", key, seen, "撤掉", _head(text)) + "</article>")


def _own_rule(r: dict, names: list, here: str, days: int, mute_until) -> str:
    own = r["own"]
    text, everywhere = str(own.get("text") or ""), bool(own.get("global"))
    used = [p for p in own.get("projects") or [] if any(p == pid for pid, _n in names)]
    off = r.get("state") not in ("生效中", "方向不符")
    mark = {"must": "必须守", "team": "已分享"}.get(own.get("aim"))
    chips = (f"<span class=\"chip mine\">{mark}</span>" if mark else "") + _rule_chips(dict(r, layer="team", shared_by=None))
    edit = r.get("edit") if isinstance(r.get("edit"), dict) else None
    day, said = _day(r.get("created_at")), str(r.get("said") or "").strip()
    facts = [f"{day}录入" if day else "", f"原话「{said}」" if said else ""]
    use = r.get("use")
    facts += _use_bits(use, days) if isinstance(use, dict) else []
    copy = str(r.get("copy") or "").strip() if r.get("state") == "试用" else ""
    hint = _edit_hint(edit, mute_until) + (EDIT_SHARED_HINT if edit.get("op") == "mute" and own.get("aim") == "team" else "") if edit else ""
    more = (f"<p>{_e(hint)}</p>" if edit else
            f"<p>要让它生效, 把这一句复制回写作台的对话里:</p><p class=\"say\">{_e(copy)}</p>" if copy else "")
    gone = ([("rule_drop", "只在这个项目删"), ("rule_drop_all", f"{len(used)} 个项目都删")] if len(used) > 1 else [("rule_drop", "删除")])
    return (f"<article class=\"rule own{' off' if off else ''}\"><div class=\"txt\"><details><summary><span class=\"body\">"
            + "<br>".join(_e(x) for x in text.split("\n")) + f"</span>{chips}</summary>"
            f"<form method=\"post\" class=\"fix\">{_hidden(key=own['id'], seen=own.get('seen'))}"
            + _own_fields(text, 400, names, used, name="改这一条", aim=own.get("aim"), everywhere=everywhere)
            + _own_do("rule_save", *gone) + "</form>"
            + f"<div class=\"in\"><p>{_e(' · '.join(x for x in facts if x))}</p>{more}</div></details>" + _clash(own.get("clash")) + "</div>"
            + (_edit_form(edit, _head(text)) if edit else "") + "</article>")


ERROR_STATUS = 404
BUSY_STATUS = 503


def error_page(nonce: str | None = None) -> str:
    """链接不对 / 过期 / 找不到那一批: 都是这一页、同一个状态码(``ERROR_STATUS``), 不说是哪一种。

    页面上叫写手做的两件事都是做得到的: 链接没贴全的, 对话里原来那一行还在, 重新复制; 过期了的, 写作台没有「给旧稿子
    补发一个链接」这一步(链接只在存稿的回包里发), 改任意一篇之后的回包里有新的。先做哪件、后做哪件靠编号, 是哪种页面靠左边那一列。"""
    return _doc("链接打不开", "<main class=\"msg\"><h1>这个链接打不开了</h1><ol>"
                "<li>回写作台, 把那一行链接完整地再复制一次。</li>"
                "<li>还打不开就是过期了, 稿子都还在。要一个新的链接:<dl>"
                "<dt>稿子</dt><dd>让写作台改其中任意一篇, 回话里就带着</dd>"
                "<dt>规定</dt><dd>再问一次这个项目有哪些规定</dd></dl></li></ol></main>",
                nonce or secrets.token_urlsafe(16), script=False)


def busy_page(nonce: str | None = None) -> str:
    """读库慢了 / 读不出来(``BUSY_STATUS``): 链接本身没问题, 过一会儿再开。批次页和规定页共用这一页, 字不提「稿子」。"""
    return _doc("页面暂时打不开", "<main class=\"msg\"><h1>页面暂时打不开</h1>"
                "<p>内容都还在, 过一会儿刷新一下。</p></main>",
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


_CARD_CSS = """
.writer-card .pane{padding:0 20px}
.writer-card details{border-bottom:1px solid var(--line);padding:12px 0}
.writer-card details:last-of-type{border-bottom:0}
.writer-card summary{position:relative;display:grid;grid-template-columns:40px minmax(0,1fr) auto;padding-right:24px;gap:0 12px;cursor:pointer;overflow-wrap:anywhere;list-style:none}
.writer-card summary::-webkit-details-marker{display:none}
.writer-card summary::after{content:"";position:absolute;right:4px;top:9px;width:6px;height:6px;border:solid var(--faint);border-width:0 1.5px 1.5px 0;transform:rotate(45deg)}
.writer-card details[open] summary::after{top:12px;transform:rotate(-135deg)}
.writer-card summary:hover::after{border-color:var(--text)}
.writer-card .k{color:var(--sub);font-size:14px;line-height:28px}
.writer-card .chip{align-self:start;margin:4px 0 0}
.writer-card .red .k{color:var(--err);font-weight:600}
.writer-card .gone .v{color:var(--faint);text-decoration:line-through}
.writer-card .fix{display:flex;flex-wrap:wrap;align-items:flex-start;gap:8px;margin:12px 0 4px}
.writer-card .fix .act:has(textarea,select){flex:1 0 100%}
.writer-card .fix p{flex:1 0 100%;margin:0;color:var(--sub);font-size:14px}
.writer-card textarea{flex:1 1 200px;padding:.6rem;border:1px solid var(--btn-line);border-radius:var(--radius-control);background:var(--btn);color:var(--text);font:inherit;line-height:1.5;resize:vertical}
.writer-card textarea::placeholder{color:var(--faint);opacity:1}
.writer-card select{max-width:100%;min-height:44px;padding:0 12px;border:1px solid var(--btn-line);border-radius:var(--radius-control);background:var(--btn);color:var(--text);font:inherit}
.writer-card :is(textarea,select):focus-visible{outline:2px solid var(--primary);outline-offset:-1px}
.writer-card .own{display:flex;align-items:center;justify-content:space-between;gap:16px;padding:12px 0;border-top:1px solid var(--line)}
.writer-card .own p{margin:0;overflow-wrap:anywhere}
.writer-card .own .was{color:var(--sub)}
.writer-card h3{margin:24px 0 8px;font-size:16px}
.writer-card .own:first-child{border-top:0}
.writer-card .add{padding:12px 0;border-top:1px solid var(--line)}
.writer-card .add:first-child{border-top:0}
@media (pointer:coarse){.writer-card summary{margin:-8px 0;padding-top:8px;padding-bottom:8px}.writer-card summary::after{top:17px}.writer-card details[open] summary::after{top:20px}}
@media (max-width:780px){.writer-card .pane{padding:0 16px}}""".rstrip()


def _writer_card(data: dict) -> str:
    """v4 only. All changes use the existing signed POST path without script.

    一行一样: 左边一列是哪一样(连着几行同一样的只写第一次), 中间是现在的字; 改过的、停用的才有小标签; 点开那一行才出现改的地方。"""
    head = "<section class=\"blk writer-card\"><div class=\"hd\"><h2>我的背景卡</h2>"
    if data.get("unavailable"):
        return head + '</div><p class="note">这次没读到背景卡，请稍后刷新。</p></section>'
    parts = [head + "</div><div class=\"pane\">"]

    def form(op, label, key="", value="", cap=0, choices=(), example="", name=""):
        fields = {"op": op, "line": key, "stamp": data["stamp"]}
        hidden = "".join(f'<input type="hidden" name="{k}" value="{_e(v)}">' for k, v in fields.items())
        area = (f'<textarea name="text" rows="{1 if example else 2}" maxlength="{cap}" aria-label="{_e(name or label)}"'
                + (f' placeholder="{_e(example)}"' if example else "") + f' required>{_e(value)}</textarea>') if cap else ""
        if choices:
            options = "".join(f'<option value="{_e(code)}"{" selected" if code == value else ""}>{_e(title)}</option>'
                              for code, title in choices)
            area = f'<select name="text" aria-label="{_e(name or label)}">{options}</select>'
        return f'<form method="post" class="act">{hidden}{area}<button type="submit">{_e(label)}</button></form>'

    before = None
    for row in data["rows"]:
        key, label = row["key"], str(row["label"])
        chip = "已停用" if row["off"] else "已改" if row["changed"] else ""
        display = dict(row["choices"]).get(row["text"], row["text"])
        # 红线的名字里带着整条红线(「红线 · 不写… → 换成」): 左边只留「红线」, 那条红线挪到中间, 接着它换成的说法
        kind, _, rest = label.partition(" · ") if row["locked"] else (label, "", "")
        shown = f"{rest} {display}".strip()
        cls = " ".join(x for x in ("red" if row["locked"] else "", "gone" if row["off"] else "") if x)
        parts.append(f'<details{f" class={chr(34)}{cls}{chr(34)}" if cls else ""}><summary><span class="k">'
                     + (_e(kind) if kind != before else f'<span class="same" aria-label="{_e(kind)}" role="img"></span>')
                     + f'</span><span class="v">{_e(shown)}</span>'
                     + (f'<span class="chip{"" if row["off"] else " mine"}">{chip}</span>' if chip else "") + '</summary><div class="fix">')
        before = kind
        if not row["off"]:
            parts.append(form("card_change", "改字", key, row["text"], row["cap"], row["choices"], name=label))
            if label.startswith("事实"):
                parts.append("<p>数字要和原文一致</p>")
        if not row["locked"]:
            parts.append(form("card_on" if row["off"] else "card_off", "恢复" if row["off"] else "停用", key))
        if row["changed"]:
            parts.append(form("card_reset", "改回团队的", key))
        parts.append("</div></details>")
    parts.append("</div>")
    if data["stale"]:
        parts.append('<h3>团队换过原文，这几处旧改动不再生效</h3><div class="pane">')
        for key, old, new in data["stale"]:
            parts.append(f'<div class="own"><p class="was">{_e(old)} → {_e(new or "已停用")}</p>'
                         + form("card_reset", "移除旧改动", key) + "</div>")
        parts.append("</div>")
    parts.append('<h3>我的补充</h3><div class="pane">')
    for key, text in data["extras"]:
        parts.append(f'<div class="own"><p>{_e(text)}</p>' + form("card_delete", "删掉", key) + "</div>")
    if data["remaining"]:
        parts.append('<div class="add">' + form("card_add", "加一行", cap=data["max_text"], example="比如：少写参数，多写手感") + "</div>")
    else:                                           # 加的地方不见了, 不说一句会以为是坏了
        parts.append(f'<div class="own"><p class="was">{CARD_FULL}</p></div>')
    return "".join(parts) + "</div></section>"
