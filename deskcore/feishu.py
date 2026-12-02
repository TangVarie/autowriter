"""deskcore/feishu.py — 飞书多维表格的最小写表客户端(2026-12-02, export_to_feishu 用, docs/deskcore.md §3.45)。

四个库里写多维表格的客户端只有 linkcheck 有(xhsearch/feishu.py)。这里照它的做法移植最小的一部分, 不加依赖(只用仓库里
已有的 requests): 取 tenant_access_token、列字段、建字段、batch_create(带幂等键)、把飞书的业务错误码收成几类。
读记录、改记录、删记录、建表这些这里都没有 —— 写作台只往表里**追加**行和列, 不改不删已有的。

用企业自建应用的 tenant_access_token(不绑某个人的飞书身份)。上线前负责人要做的两件事(漏了就是权限错误):
应用开多维表格的权限, 并在**那张表**里「添加文档应用」把这个应用加成可编辑的协作者。

⚠️ 不许进日志、异常文本、回包的东西: app_secret、tenant_access_token、表的 app_token / table_id。它们都在请求的地址或
请求体里, 而 requests 的异常文本会把整个地址带出来。所以:
  · 网络异常只留异常的类型名, 不留它的文本;
  · 飞书回的 msg 先把这几个值换成 *** 再留(``FeishuError.detail``), ``str(FeishuError)`` 里只有步骤、错误码、归类。
"""

from __future__ import annotations

import hashlib
import json
import time
import urllib.parse
import uuid

import requests

BASE = "https://open.feishu.cn/open-apis"

TYPE_TEXT = 1                       # 多行文本
TYPE_DATE = 5                       # 日期(写毫秒时间戳)
_CREATE_PROPERTY = {TYPE_DATE: {"date_formatter": "yyyy/MM/dd HH:mm"}}

FIELDS_PAGE = 100                   # 列出字段接口的 page_size 上限(比记录接口低, 超了会被拒)
FIELDS_MAX_PAGES = 20               # 分页防循环: 上游反复回同一个 page_token 时不能一直翻
BATCH_CREATE_MAX = 500              # 一次 batch_create 最多几行(调用方一次最多 feishuexport.MAX_ROWS 行, 不分片)

CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 15.0
BUDGET_SEC = 45.0                   # 一次导出里所有飞书请求加起来最多用这么久: 工具调用不能挂在飞书上
RETRY_PAUSE_SEC = 0.8

# 飞书的业务错误码 → 归类。linkcheck 那份(xhsearch/feishu.py 的 _HINTS 和它的重试名单)里有的照它; auth / not_found 里另外
# 几个(10014、99991661、99991668、91402、1254003、1254004、1254040、1254041)是照官方错误码表的印象补的, 没有在线上见过。
# 不认识的归 other(不重发, 那一句里带上错误码; 配着 HTTP 429 / 5xx 的归 busy, 见 _call)。归类只决定给写手的那一句怎么说、
# 要不要原样重发一次(只有 busy 重发, 表里那几个码都出自 linkcheck 的名单); 原始的码照样在 ``FeishuError.code`` 里, 负责人
# 拿它去查文档。
KIND_AUTH = "auth"                  # 凭证不对 / 应用没发布
KIND_PERMISSION = "permission"      # 应用没有这张表的权限
KIND_NOT_FOUND = "not_found"        # 表找不到
KIND_FIELD = "field"                # 列名或列的类型对不上
KIND_BUSY = "busy"                  # 限流 / 写冲突 / 飞书那边暂时出错: 过一会儿再来
KIND_DUPLICATE = "duplicate"        # 幂等键重复: 同一批之前已经提交过
KIND_NETWORK = "network"            # 没连上, 或者发出去了没拿到回答
KIND_OTHER = "other"
_KINDS = {
    10003: KIND_AUTH, 10014: KIND_AUTH, 99991661: KIND_AUTH, 99991663: KIND_AUTH, 99991668: KIND_AUTH,
    91403: KIND_PERMISSION, 99991672: KIND_PERMISSION, 1254302: KIND_PERMISSION, 1254304: KIND_PERMISSION,
    91402: KIND_NOT_FOUND, 1254003: KIND_NOT_FOUND, 1254004: KIND_NOT_FOUND, 1254040: KIND_NOT_FOUND,
    1254041: KIND_NOT_FOUND,
    1254045: KIND_FIELD, 1254060: KIND_FIELD, 1254063: KIND_FIELD,
    1254002: KIND_BUSY, 1254290: KIND_BUSY, 1254291: KIND_BUSY, 1254607: KIND_BUSY, 1255001: KIND_BUSY,
    1255040: KIND_BUSY,
    1255006: KIND_DUPLICATE,
}
# busy 里这几个在**写**接口上「可能其实写进去了, 只是回包说失败」(linkcheck xhsearch/feishu.py 的线上注释: 1254002 / 1255001
# 不进写的重发名单, 1255040 是请求超时): 抛出来时 ``in_doubt`` 为真, 建行那一步照「不确定建进去没有」说, 不说「没有导进去」。
_MAYBE_DONE = frozenset({1254002, 1255001, 1255040})


class FeishuError(RuntimeError):
    """飞书这一步没成。``str()`` 里只有步骤、错误码和归类(进日志、进回包都安全); 飞书回的 msg 在 ``detail`` 里, 已经把
    凭证和表标识换成了 ***、截到 200 字, 只给日志用。``in_doubt``: 请求可能已经发到了飞书、做没做成说不准(发出去了没拿到
    能认的回答, 或者回的是 ``_MAYBE_DONE`` 里的码; 重发之前的那一次是这样、重发拿到的又不是成了 / 幂等键重复的, 也算 ——
    这时 ``kind`` / ``code`` 是重发那一次回的); 这一步是写的话, 调用方不能说成「没写进去」。"""

    def __init__(self, step: str, kind: str, *, code: int = -1, detail: str = "", request_id: str = "",
                 in_doubt: bool = False):
        self.step, self.kind, self.code = step, kind, code
        self.detail, self.request_id, self.in_doubt = detail, request_id, in_doubt
        super().__init__(f"feishu {step}: kind={kind} code={code}")


def idempotency_key(seed: str) -> str:
    """任意字符串 → 飞书收得下的 ``client_token``: 标准 uuidv4 的样子, 同样的 seed 永远算出同一个。

    飞书要求它是标准 uuidv4(版本位必须是 4, 不合规是错误码 1254037; linkcheck 在线上踩过两次)。SHA-256 取前 16 字节交给
    ``uuid.UUID(..., version=4)`` 把版本位和 variant 位改好。"""
    return str(uuid.UUID(bytes=hashlib.sha256(seed.encode("utf-8")).digest()[:16], version=4))


def send(method: str, url: str, headers: dict, body: str | None, timeout: tuple) -> tuple[int, object]:
    """发一个请求, 回 ``(HTTP 状态码, 解出来的 JSON 或 None)``; 非 2xx 也照回(飞书的业务错误在 body 里)。网络出错照抛
    (调用方只留异常类型)。整个模块只有这里碰网络: 用例把它换成假的。"""
    resp = requests.request(method, url, headers=headers,
                            data=None if body is None else body.encode("utf-8"), timeout=timeout)
    try:
        return resp.status_code, resp.json()
    except ValueError:
        return resp.status_code, None


def _code(raw) -> int:
    """响应里的 code → 整数; 转不了回 -1, 不抛(上游 / 代理可能回 ``{"code": "oops"}``)。"""
    if isinstance(raw, bool):
        return -1
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return -1


class Bitable:
    """一张多维表格。只有四件事: 取 token、列字段、建字段、追加记录。"""

    def __init__(self, app_id: str, app_secret: str, app_token: str, table_id: str, *, budget_sec: float = BUDGET_SEC):
        self.app_id, self.app_secret = app_id, app_secret
        self.app_token, self.table_id = app_token, table_id
        self._token: str | None = None
        self._deadline = time.monotonic() + budget_sec

    def scrub(self, text) -> str:
        """一段要进日志的字: 凭证和表标识换成 ***, 截到 200 字。"""
        s = str(text if text is not None else "")
        for secret in (self.app_secret, self._token, self.app_token, self.table_id, self.app_id):
            if secret:
                s = s.replace(secret, "***")
        return s[:200]

    def _url(self, suffix: str) -> str:
        # 两个标识转义后再拼(linkcheck 同): 它们来自库里的配置, 一个带 / 或 .. 的值不能把带着 token 的请求改到别的接口上
        app = urllib.parse.quote(self.app_token, safe="")
        table = urllib.parse.quote(self.table_id, safe="")
        return f"{BASE}/bitable/v1/apps/{app}/tables/{table}/{suffix}"

    def _call(self, step: str, method: str, url: str, *, payload: dict | None = None, auth: bool = True,
              retry: bool = False) -> dict:
        """发一个请求, 回整个响应 JSON(code 是 0 的)。``retry``: 没连上 / 5xx / 429 / 飞书说过一会儿再来时, 歇一下原样
        再发一次 —— 只给读、取 token 和带幂等键的写用。"""
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if auth:
            headers["Authorization"] = f"Bearer {self.token()}"
        body = None if payload is None else json.dumps(payload, ensure_ascii=False)
        maybe_sent = False                              # 前一次可能已经发到了飞书(发出去了, 没拿到能认的回答)
        for attempt in (0, 1):
            last = attempt == 1 or not retry
            left = self._deadline - time.monotonic()
            if left <= 1.0:
                # 时间用完了, 这一次不发。前一次要是发出去过, 照样是「可能已经发到了」, 不能说成一行都没建
                raise FeishuError(step, KIND_NETWORK, detail="budget used up", in_doubt=maybe_sent)
            try:
                status, data = send(method, url, headers, body, (min(CONNECT_TIMEOUT, left), min(READ_TIMEOUT, left)))
            except Exception as exc:                    # noqa: BLE001 — 异常文本里有整个地址(带表标识), 只留类型名
                if last:
                    raise FeishuError(step, KIND_NETWORK, detail=type(exc).__name__, in_doubt=True) from None
                maybe_sent = True
                time.sleep(RETRY_PAUSE_SEC)
                continue
            transient = status >= 500 or status == 429
            raw = data.get("code") if isinstance(data, dict) else None
            code = None if raw is None else _code(raw)
            if code == 0 and 200 <= status < 300:       # 只有 HTTP 2xx 且 code 明写着 0 才算成
                return data
            if code is None or code <= 0:
                # 回的不是 JSON、JSON 里没有 code、或者 code 是 0 而 HTTP 不是 2xx(网关 / 代理的错误页之类): 不当成功
                # (2026-12-02 复审: 原来没有 code 的 JSON 算成功, 一次 502 被报成「已导进」并记进了台账)。请求到没到飞书
                # 说不准, 按「可能已经发到了」算。code 解不成整数(_code 回 -1)或者是负数的也一样(复审(五)): 飞书的业务码
                # 都是正数, 这种只能是中间一层回的 —— 原来当成一个业务码, 建行那一步报成了「这次没有导出」
                if last or not transient:
                    raise FeishuError(step, KIND_BUSY if transient else KIND_OTHER, in_doubt=True,
                                      detail=f"HTTP {status}, " + ("no usable code in reply" if isinstance(data, dict)
                                                                   else "body is not JSON"))
                maybe_sent = True
                time.sleep(RETRY_PAUSE_SEC)
                continue
            # 不认识的业务码配着 HTTP 429 / 5xx(限流、网关那一层)也归 busy: 过一会儿再来, 不说成「不用重试」
            kind = _KINDS.get(code, KIND_BUSY if transient else KIND_OTHER)
            # 前一次可能已经发到了(maybe_sent)之后, 这一次的回答只要说明不了那一次的结果, 不确定就留着(2026-12-02 复审(四):
            # 原来只有 busy 才留 —— 重发拿到权限 / 凭证 / 找不到这类明确的错误时成了「没写进去」, 而第一次的行可能
            # 已经在表里)。说明得了的只有两种: 成了(上面已经 return), 和幂等键重复(那一次提交成过, 调用方照「之前提交过」
            # 处理)。只有 retry 的步骤(读、取 token、带幂等键的写)走得到第二次; 别的步骤 maybe_sent 一直是假, 取值不变。
            doubt = (code in _MAYBE_DONE or (kind == KIND_BUSY and status >= 500)
                     or (maybe_sent and kind != KIND_DUPLICATE))
            if kind == KIND_BUSY and not last:
                maybe_sent = maybe_sent or doubt
                time.sleep(RETRY_PAUSE_SEC)
                continue
            raise FeishuError(step, kind, code=code, detail=self.scrub(data.get("msg")),
                              request_id=self.scrub(data.get("request_id") or ""), in_doubt=doubt)
        raise AssertionError("unreachable")             # 循环里要么 return 要么 raise

    def token(self) -> str:
        """tenant_access_token(有效期 7200 秒; 一次导出只取一次, 不跨调用缓存: 飞书对重复请求回同一个没过期的)。"""
        if self._token is None:
            data = self._call("token", "POST", f"{BASE}/auth/v3/tenant_access_token/internal",
                              payload={"app_id": self.app_id, "app_secret": self.app_secret}, auth=False, retry=True)
            value = data.get("tenant_access_token")
            if not isinstance(value, str) or not value:
                raise FeishuError("token", KIND_AUTH, detail="no tenant_access_token in the reply")
            self._token = value
        return self._token

    def fields(self) -> dict[str, dict]:
        """这张表的全部字段: ``{列名: {"type": 类型码, "field_id": ...}}``, 自动翻页。"""
        out: dict[str, dict] = {}
        page_token, seen = "", set()
        for _ in range(FIELDS_MAX_PAGES):
            url = self._url(f"fields?page_size={FIELDS_PAGE}")
            if page_token:
                url += f"&page_token={urllib.parse.quote(page_token, safe='')}"
            data = self._call("fields", "GET", url, retry=True).get("data") or {}
            for f in data.get("items") or []:
                if isinstance(f, dict) and f.get("field_name"):
                    out[str(f["field_name"])] = {"type": f.get("type"), "field_id": str(f.get("field_id") or "")}
            if not data.get("has_more"):
                return out
            page_token = str(data.get("page_token") or "")
            if not page_token or page_token in seen:    # 说还有、却不给下一页 / 给了同一页: 半份表头不能当成全部
                break
            seen.add(page_token)
        raise FeishuError("fields", KIND_OTHER, detail="field list paging did not end")

    def create_field(self, name: str, type_code: int) -> None:
        """建一列。``POST .../fields`` 是纯追加: 这张表已有的列一个都不碰。不重发(这个接口没有幂等键)。"""
        body: dict = {"field_name": name, "type": type_code}
        if type_code in _CREATE_PROPERTY:
            body["property"] = dict(_CREATE_PROPERTY[type_code])
        self._call("create_field", "POST", self._url("fields"), payload=body)

    def batch_create(self, records: list[dict], *, client_token: str) -> list[dict]:
        """追加几行, 回飞书给的 ``[{"record_id", "fields"}]``(和传进去的顺序一样)。``client_token`` 必填: 请求发出去了、
        回答没回来时客户端分不出成没成, 没有幂等键的话重发一次就多出一批重复行。同一批内容重发要用同一个键。"""
        if not client_token:
            raise ValueError("batch_create 需要 client_token(幂等键)")
        if len(records) > BATCH_CREATE_MAX:
            raise ValueError(f"batch_create 一次最多 {BATCH_CREATE_MAX} 行")
        url = self._url("records/batch_create") + f"?client_token={urllib.parse.quote(client_token, safe='')}"
        data = self._call("batch_create", "POST", url, payload={"records": records}, retry=True).get("data") or {}
        return [r for r in data.get("records") or [] if isinstance(r, dict)]
