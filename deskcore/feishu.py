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
import threading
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
VIEWS_PAGE = 100                    # 列出视图接口的 page_size 上限
VIEWS_MAX_PAGES = 20                # 视图分页防循环上限
VIEW_HIDDEN_MAX = 300               # 飞书单视图 hidden_fields 的最大列数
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


class ViewVerifyError(RuntimeError):
    """对外视图隐藏核验未通过(PATCH 后回读不一致、筛选/排序变化、并发改动或超出隐藏上限)。"""

    def __init__(self, reason: str, *, detail: str = ""):
        self.reason = reason
        self.detail = detail
        super().__init__(f"feishu view verify failed: {reason}")


def _filter_shape(filter_info) -> tuple | None:
    """视图筛选条件的语义形状(连接词 + 排序后的条件三元组), 忽略飞书重分配的 condition_id。"""
    if not isinstance(filter_info, dict):
        return None
    conditions = [c for c in (filter_info.get("conditions") or []) if isinstance(c, dict)]
    if not conditions:
        return None
    return (
        str(filter_info.get("conjunction") or ""),
        tuple(sorted(
            json.dumps([c.get("field_id"), c.get("operator"), c.get("value")],
                       ensure_ascii=False, sort_keys=True)
            for c in conditions
        )),
    )


def _other_view_props(prop: dict) -> dict:
    """除 hidden_fields 与 filter_info 外的所有非空视图属性(如 sort_info / sorts / group_info / hierarchy_config)。"""
    return {k: v for k, v in prop.items() if v is not None and k not in ("hidden_fields", "filter_info")}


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
    """一张多维表格: 取 token、列字段/视图、读/藏对外视图的敏感列、建字段、追加记录。"""

    # 注意: 这里的视图锁仅串行化当前 autowriter 进程内的并发视图读-改-写, 绝不能当作与 linkcheck 等其他服务的跨服务锁;
    # 跨服务或人工并发改视图由 PATCH 后的强制回读核对(及多视图写前终核)拦住。
    _VIEW_LOCKS_GUARD = threading.Lock()
    _VIEW_LOCKS: dict[tuple[str, str, str], threading.Lock] = {}

    @classmethod
    def _view_lock(cls, app_token: str, table_id: str, view_id: str) -> threading.Lock:
        key = (app_token, table_id, view_id)
        with cls._VIEW_LOCKS_GUARD:
            return cls._VIEW_LOCKS.setdefault(key, threading.Lock())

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

    def fields_with_pages(self) -> tuple[dict[str, dict], int]:
        """这张表的全部字段及完整翻页页数: ``({列名: {"type", "field_id", "is_primary"}}, 页数)``。"""
        raw_items: list[dict] = []
        page_token, seen, pages = "", set(), 0
        for _ in range(FIELDS_MAX_PAGES):
            url = self._url(f"fields?page_size={FIELDS_PAGE}")
            if page_token:
                url += f"&page_token={urllib.parse.quote(page_token, safe='')}"
            raw_data = self._call("fields", "GET", url, retry=True).get("data")
            if raw_data is not None and not isinstance(raw_data, dict):
                raise FeishuError("fields", KIND_OTHER, detail="invalid fields data")
            data = raw_data or {}
            items = data.get("items")
            if items is not None and not isinstance(items, list):
                raise FeishuError("fields", KIND_OTHER, detail="invalid fields items")
            pages += 1
            for f in items or []:
                if isinstance(f, dict) and f.get("field_name"):
                    raw_items.append(f)
            if not data.get("has_more"):
                has_explicit_primary = any("is_primary" in f for f in raw_items)
                out: dict[str, dict] = {}
                for idx, f in enumerate(raw_items):
                    is_primary = bool(f.get("is_primary")) if has_explicit_primary else (idx == 0)
                    out[str(f["field_name"])] = {
                        "type": f.get("type"),
                        "field_id": str(f.get("field_id") or "").strip(),
                        "is_primary": is_primary,
                    }
                return out, pages
            page_token = str(data.get("page_token") or "").strip()
            if not page_token or page_token in seen:    # 说还有、却不给下一页 / 给了同一页: 半份表头不能当成全部
                break
            seen.add(page_token)
        raise FeishuError("fields", KIND_OTHER, detail="field list paging did not end")

    def fields(self) -> dict[str, dict]:
        """这张表的全部字段: ``{列名: {"type": 类型码, "field_id": ..., "is_primary": bool}}``, 自动翻页。"""
        return self.fields_with_pages()[0]

    def views_with_pages(self) -> tuple[list[dict[str, str]], int]:
        """这张表的全部视图及完整翻页页数: ``([{"view_id", "view_name", "view_type"}], 页数)``。读不全抛 FeishuError。"""
        views: list[dict[str, str]] = []
        page_token, seen, pages = "", set(), 0
        for _ in range(VIEWS_MAX_PAGES):
            url = self._url(f"views?page_size={VIEWS_PAGE}")
            if page_token:
                url += f"&page_token={urllib.parse.quote(page_token, safe='')}"
            raw_data = self._call("list_views", "GET", url, retry=True).get("data")
            if not isinstance(raw_data, dict):
                raise FeishuError("list_views", KIND_OTHER, detail="missing views data")
            items = raw_data.get("items")
            if not isinstance(items, list):
                raise FeishuError("list_views", KIND_OTHER, detail="missing or invalid views items")
            has_more = raw_data.get("has_more")
            if not isinstance(has_more, bool):
                raise FeishuError("list_views", KIND_OTHER, detail="missing or invalid views has_more")
            pages += 1
            for item in items:
                if not isinstance(item, dict):
                    raise FeishuError("list_views", KIND_OTHER, detail="invalid view item")
                raw_name = item.get("view_name")
                if not isinstance(raw_name, str) or not raw_name.strip():
                    raise FeishuError("list_views", KIND_OTHER, detail="missing view_name")
                raw_type = item.get("view_type")
                if not isinstance(raw_type, str) or not raw_type.strip():
                    raise FeishuError("list_views", KIND_OTHER, detail="missing view_type")
                views.append({
                    "view_id": str(item.get("view_id") or "").strip(),
                    "view_name": raw_name,
                    "view_type": raw_type,
                })
            if not has_more:
                return views, pages
            page_token = str(raw_data.get("page_token") or "").strip()
            if not page_token or page_token in seen:
                break
            seen.add(page_token)
        raise FeishuError("list_views", KIND_OTHER, detail="view list paging did not end")

    def list_views(self) -> list[dict[str, str]]:
        """这张表的全部视图: ``[{"view_id", "view_name", "view_type"}]``, 自动翻页。"""
        return self.views_with_pages()[0]

    def view_property(self, view_id: str) -> dict:
        """读取单个视图的 property(含 hidden_fields / filter_info / sort_info 等)。响应缺 view 对象时抛 FeishuError。"""
        vid = str(view_id or "").strip()
        if not vid:
            raise FeishuError("get_view", KIND_OTHER, detail="empty view_id")
        url = self._url(f"views/{urllib.parse.quote(vid, safe='')}")
        raw_data = self._call("get_view", "GET", url, retry=True).get("data")
        if not isinstance(raw_data, dict) or not isinstance(raw_data.get("view"), dict):
            raise FeishuError("get_view", KIND_OTHER, detail="missing view in reply")
        prop = raw_data["view"].get("property")
        if prop is None:
            return {}
        if not isinstance(prop, dict):
            raise FeishuError("get_view", KIND_OTHER, detail="invalid view property")
        hidden = prop.get("hidden_fields")
        if hidden is not None and not isinstance(hidden, list):
            raise FeishuError("get_view", KIND_OTHER, detail="invalid hidden_fields")
        return dict(prop)

    def hide_fields_in_view(self, view_id: str, field_ids: list[str] | tuple[str, ...]) -> list[str]:
        """在单个视图中增量隐藏指定列(保留原有 hidden_fields、筛选、排序及其他属性), 并强制回读核对。

        返回本次新增隐藏的 field_id 列表(原本已隐藏的回空列表, 不发 PATCH)。
        瞬时网络/限流/写冲突重试前重新读取最新 property 再算并集, 绝不重发过期快照;
        若首次 PATCH 因超时/网络不明失败而在服务端已生效, 重试回读时仍对照首次 PATCH 前基线核对旧隐藏列、筛选及排序。
        PATCH 后回读若发现任一应藏列未藏上、原有隐藏列丢失、或筛选/排序/其他属性变化, 抛 ViewVerifyError。
        """
        vid = str(view_id or "").strip()
        if not vid:
            raise ViewVerifyError("empty_view_id", detail="protected view has empty view_id")
        wanted = [str(fid).strip() for fid in dict.fromkeys(field_ids) if str(fid or "").strip()]
        if not wanted:
            return []
        url = self._url(f"views/{urllib.parse.quote(vid, safe='')}")
        with self._view_lock(self.app_token, self.table_id, vid):
            initial_before: dict | None = None
            initial_hidden: list[str] = []
            initial_added: list[str] = []
            uncertain_patch = False
            for attempt in (0, 1):
                before = self.view_property(vid)
                raw_old = before.get("hidden_fields") or []
                if any(not isinstance(x, str) or not x.strip() for x in raw_old if x is not None):
                    raise ViewVerifyError("invalid_existing_hidden_fields", detail="non-string field_id in hidden_fields")
                old_hidden = [x.strip() for x in raw_old if isinstance(x, str) and x.strip()]
                if initial_before is None:
                    initial_before = before
                    initial_hidden = list(old_hidden)
                added = [fid for fid in wanted if fid not in old_hidden]
                if initial_before is before:
                    initial_added = list(added)
                if not added:
                    if attempt > 0 and initial_before is not None:
                        now_hidden = set(old_hidden)
                        expected_hidden = list(dict.fromkeys([*initial_hidden, *wanted]))
                        missing = [fid for fid in expected_hidden if fid not in now_hidden]
                        if missing:
                            raise ViewVerifyError("missing_after_patch",
                                                  detail=f"{len(missing)} hidden_fields missing after uncertain patch")
                        if _filter_shape(before.get("filter_info")) != _filter_shape(initial_before.get("filter_info")):
                            raise ViewVerifyError("filter_changed", detail="view filter_info changed during uncertain patch")
                        if _other_view_props(before) != _other_view_props(initial_before):
                            raise ViewVerifyError("property_changed", detail="view sort/property changed during uncertain patch")
                        return initial_added
                    return []
                if uncertain_patch and initial_before is not None:
                    now_hidden = set(old_hidden)
                    if any(fid not in now_hidden for fid in initial_hidden):
                        raise ViewVerifyError("missing_after_patch",
                                              detail="existing hidden_fields lost during uncertain patch")
                    if _filter_shape(before.get("filter_info")) != _filter_shape(initial_before.get("filter_info")):
                        raise ViewVerifyError("filter_changed", detail="view filter_info changed during uncertain patch")
                    if _other_view_props(before) != _other_view_props(initial_before):
                        raise ViewVerifyError("property_changed", detail="view sort/property changed during uncertain patch")
                merged = old_hidden + added
                if any(x not in merged for x in old_hidden):
                    raise ViewVerifyError("lost_hidden_fields", detail="merge would drop existing hidden fields")
                if len(merged) > VIEW_HIDDEN_MAX:
                    raise ViewVerifyError("hidden_limit_exceeded",
                                          detail=f"hidden_fields {len(merged)} > {VIEW_HIDDEN_MAX}")
                prop = {k: v for k, v in before.items() if v is not None and k != "hidden_fields"}
                prop["hidden_fields"] = merged
                try:
                    self._call("patch_view", "PATCH", url, payload={"property": prop}, retry=False)
                except FeishuError as exc:
                    if attempt == 0 and exc.kind in (KIND_BUSY, KIND_NETWORK):
                        uncertain_patch = bool(exc.in_doubt)
                        time.sleep(RETRY_PAUSE_SEC)
                        continue
                    raise
                after = self.view_property(vid)
                now_hidden = {x.strip() for x in (after.get("hidden_fields") or [])
                              if isinstance(x, str) and x.strip()}
                verify_base = initial_before if uncertain_patch and initial_before is not None else before
                required_hidden = list(dict.fromkeys([*(initial_hidden if uncertain_patch else []), *merged]))
                missing = [fid for fid in required_hidden if fid not in now_hidden]
                if missing:
                    raise ViewVerifyError("missing_after_patch",
                                          detail=f"{len(missing)} hidden_fields missing on re-read")
                if _filter_shape(after.get("filter_info")) != _filter_shape(verify_base.get("filter_info")):
                    raise ViewVerifyError("filter_changed", detail="view filter_info changed during patch")
                if _other_view_props(after) != _other_view_props(verify_base):
                    raise ViewVerifyError("property_changed", detail="view sort/property changed during patch")
                return initial_added if (attempt > 0 and uncertain_patch and initial_added) else added
        raise AssertionError("unreachable")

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
