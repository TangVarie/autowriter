"""scripts/phrase_dryrun_run.py — W-62 ① 用词清单的跑数脚本(D-166 / D-167; 只读、工程手动跑、不接线、写手看不到)。

在哪跑: TV 仓里只能手动点的 workflow ``phrase-dryrun.yml``(用 TV 已有的库钥匙, 只跑本仓默认分支上合过的版本,
只出计数, 什么文件都不留), 或者任何有生产库钥匙的机器。

做什么
  1. 只读地从生产库取对照对。一对 = ``autowriter.tv_edit_diffs`` 里当前口径(``diff_rev`` = ``tvlink.DIFF_REV``)的一行:
     tv-sync 每晚已经判过这一对能不能算「人在发布前改了什么」(真对上、写作台那版不晚于发布、两边都有正文、不是写手
     手改版转正的、飞书里没删)。稿 = ``autowriter.versions.body``; 帖 = ``truth_vault.notes`` 的正文(``tvlink.Note``
     同一套解析、剥话题); 发布时间 = ``truth_vault.notes.publish_time``; ``lag_days`` = ``autowriter.tv_note_links.lag_days``;
     品类 = ``truth_vault.projects.category``(去首尾空格), 换成 ``CAT_xxxxxx`` 代号再交给模块。代号是带私钥的 HMAC
     (钥匙在 ``--out-dir`` 里, 第一次跑时生成, 权限 600): 没有钥匙从代号猜不回品类名(品类名只有两三个字, 不带钥匙的
     哈希一查表就能反推)。同一个 ``--out-dir`` 每次跑代号一样; 换了 ``--out-dir`` 或删了钥匙, 代号整套换掉。
     同一篇稿、同一篇帖在 TV 里记成了几条(几个 note_id、同一天、同一个项目)只算一对(``duplicate_text_pair``)。
     品牌 / 产品叫法(不进清单)取全部写作台项目的 brand、项目名、交付模板的 must_mention_any、isolation_terms,
     加全部 TV 项目的 brand / product —— 宁可多挡。
  2. 按发布时间切两批(W-62 ④ 时间外回测): ``--select-until`` 之前发的挑词, ``--verify-from`` 当天起发的核验, 中间
     空着的那段两边都不进。不给日子时用模块的默认(按篇数对半切)。核验那批里稿或帖的文字在挑词那批出现过的对先去掉并
     计数(``verify_reused_text``; 防同一篇稿在两批里各出现一次, 11-30 的生产数据在 10-01 这个切点上是 0); 模块自己的
     闸(``SplitViolation``)照旧在最后把关。
  3. 跑 ``deskcore.phrase_dryrun``: ``select_candidate_phrases``(挑词那批)→ ``evaluate_phrase_edits``(核验那批)。门槛
     全用模块里预先定好的常数; 脚本**没有**改门槛的开关(免得跑完再调线)。
  4. 只出计数: 读了几行、每一步丢了几对和原因、两批各几对、每个品类代号几对、用时、模块的摘要(计数、比例、区间、
     过线标记)。打到标准输出, 同一份写进 ``--out-dir``(默认在系统临时目录; 不许在任何 git 仓库里)。

不做什么(``tests/test_phrase_dryrun_run.py`` 钉着)
  · **不写库**。读库只有一条路 ``ReadOnlyRest.select``: 只读 ``READS`` 白名单里六张表的固定几列, 过滤只认几种比较,
    路径里不能有 ``rpc``; 底下的 HTTP 会话只放 GET, 别的方法在发出去之前就抛 ``WriteAttempt``; PostgREST 把 GET 放在只读
    事务里跑, 就算走到一个会写的东西也写不进去。不 import supabase / db / config / deskcore.store / deskcore.core。
  · **钥匙不出这台库**: 不跟重定向(服务端回 3xx 就当读库失败), 带着 service_role 钥匙的请求头不会被转到别的主机。
  · **读全**: 翻页读到空页才停(服务端 db-max-rows 把一页钳短时不当成读完, 同 store._paged / 审计 COR-005、COR-008)。
  · **不打印、不落盘原文**: 稿和帖的字、挑出来的说法、品牌名、项目名、品类名、完整 id 都不出现在输出里(写出去之前按结构查一遍:
    只认数、固定的几个英文词、时间和品类代号, 整份是 ASCII)。挑出来的说法只在 ``--write-phrases`` 时写进 ``--out-dir`` 下的一个文件(权限 600); 品类代号对应
    的品类名、品类代号的钥匙同样只写在 ``--out-dir`` 里。这几样都不要贴进仓库、PR、issue 或对话。
  · **不接线**: 不在 deskcore 包里; 本仓没有 cli 子命令、MCP 工具、定时任务、workflow 引用它; 写手看不到。TV 那个手动
    workflow 只在工程点的时候跑一趟, 不定时、不接进任何写手用的东西。
  · 不调模型、不花钱。

用法(仓库根目录; 要生产库的 ``SUPABASE_URL`` / ``SUPABASE_SERVICE_ROLE_KEY`` 两个环境变量, 和 deskcore cli 同名):
  python scripts/phrase_dryrun_run.py --select-until 2026-11-01 --verify-from 2026-11-01
  python scripts/phrase_dryrun_run.py --sample 40      # 冒烟: 只取前 40 对, 输出里标 smoke, 不是正式读数
日子按北京日历日(TV 的 publish_time 是北京那天的 0 点): ``--select-until D`` 收 D 之前发的, ``--verify-from D`` 收
D 当天起发的; ``--select-from`` / ``--verify-until`` 可以再把两头收窄(``--verify-until D`` 不含 D)。
退出码: 0 跑完(过没过线看输出里的 ``gate_passed``); 2 参数不对; 3 读库失败; 4 挑词和核验两批碰上了(模块拒绝出读数)。
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

import requests
from requests.adapters import HTTPAdapter

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deskcore import commentstyle, delivery, isolation, tvlink  # noqa: E402
from deskcore import fingerprint as fp  # noqa: E402
from deskcore import phrase_dryrun as pd  # noqa: E402

# 本脚本的口径版本(输出里的 runner_rev): 取数、切批、丢弃规则变了就 +1。模块自己的口径看输出里的 dryrun.dryrun_rev。
# 2 (11-30 复审): 同一篇稿 + 同一篇帖记成几条 TV 行的只算一对(duplicate_text_pair); 品类代号改成带私钥的 HMAC
#   (代号和 rev 1 的不通用); 翻页读到空页才停; 不跟重定向。
RUNNER_REV = 2
CN_TZ = timezone(timedelta(hours=8))
PAGE = 1000                 # 一页要这么多行; 服务端 db-max-rows 可能钳得更短, 所以翻到空页才停
IN_CHUNK = 100              # in.(…) 一次最多这么多个 id
HTTP_TIMEOUT = (10, 120)    # (连接, 读) 秒
DEFAULT_OUT_DIR = Path(os.environ.get("W62_OUT_DIR") or Path(tempfile.gettempdir()) / "w62-phrase-dryrun")
CATEGORY_KEY_FILE = "category-key"   # --out-dir 里品类代号的私钥(32 字节随机, 权限 600)
CATEGORY_KEY_BYTES = 32

# 只读这六张表的这几列。改这里就是改读库的面, 要过 review。
READS: dict[tuple[str, str], tuple[str, ...]] = {
    ("autowriter", "tv_edit_diffs"): ("note_id", "tv_project_id", "project_id", "version_id", "diff_rev"),
    ("autowriter", "versions"): ("id", "body", "created_at"),
    ("autowriter", "tv_note_links"): ("note_id", "lag_days"),
    ("autowriter", "projects"): ("id", "name", "brand", "default_params"),
    ("truth_vault", "notes"): ("note_id", "project_id", "publish_time", "title", "body", "raw_content"),
    ("truth_vault", "projects"): ("project_id", "brand", "product", "category"),
}
FILTER_OPS = frozenset({"eq", "gt", "in"})
_NAME = re.compile(r"[a-z_][a-z0-9_]*")


class WriteAttempt(RuntimeError):
    """只读脚本里出现了会写的东西: 不是 GET 的请求, 或者白名单外的表 / 列 / 比较。"""


class ReadError(RuntimeError):
    """读库失败。消息里只有表名、HTTP 状态和 PostgREST 的错误代号, 没有请求地址、参数和返回的正文。"""


# ── 只读的读库通道 ───────────────────────────────────────────────────────────────────────────────

class GetOnlyAdapter(HTTPAdapter):
    """只放 GET 出去的 HTTP 适配器: 别的方法在建连接之前就抛 ``WriteAttempt``。"""

    ALLOWED = frozenset({"GET"})

    def send(self, request, *args, **kwargs):  # noqa: D401 — requests 的接口
        if str(request.method or "").upper() not in self.ALLOWED:
            raise WriteAttempt(f"只读脚本不发 {request.method} 请求")
        return super().send(request, *args, **kwargs)


def get_only_session() -> requests.Session:
    """http / https 两个前缀都换成 ``GetOnlyAdapter`` 的会话(requests 按前缀挑适配器, 没有别的路)。
    不跟重定向(``max_redirects = 0``; ``ReadOnlyRest.select`` 另外传 ``allow_redirects=False``): 跨主机重定向时 requests
    只摘掉 Authorization, ``apikey`` 头照样带过去 —— 那就是 service_role 钥匙。"""
    s = requests.Session()
    s.max_redirects = 0
    adapter = GetOnlyAdapter()
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


def _quote_in(values: Iterable[Any]) -> str:
    parts = []
    for v in values:
        s = str(v).replace("\\", "\\\\").replace('"', '\\"')
        parts.append(f'"{s}"')
    return "(" + ",".join(parts) + ")"


class ReadOnlyRest:
    """PostgREST 的只读读取器。只有 ``select`` 一个读法; 没有写、没有 RPC、没有任意 SQL。"""

    __slots__ = ("_base", "_key", "_session", "_timeout", "requests")

    def __init__(self, base_url: str, key: str, *, session: Any = None, timeout: Any = HTTP_TIMEOUT) -> None:
        if not base_url or not key:
            raise ReadError("缺 SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY 环境变量")
        self._base = base_url.rstrip("/") + "/rest/v1/"
        self._key = key
        self._session = session if session is not None else get_only_session()
        self._timeout = timeout
        self.requests = 0

    def select(self, schema: str, table: str, *, filters: Iterable[tuple[str, str, Any]] = (),
               order: str | None = None, limit: int | None = None) -> list[dict]:
        cols = READS.get((schema, table))
        if cols is None or not _NAME.fullmatch(table):
            raise WriteAttempt("这张表不在只读白名单里")
        params: list[tuple[str, str]] = [("select", ",".join(cols))]
        for col, op, val in filters:
            if col not in cols or op not in FILTER_OPS:
                raise WriteAttempt("过滤条件不在白名单里")
            params.append((col, f"in.{_quote_in(val)}" if op == "in" else f"{op}.{val}"))
        if order is not None:
            if order not in cols:
                raise WriteAttempt("排序列不在白名单里")
            params.append(("order", f"{order}.asc"))
        if limit is not None:
            params.append(("limit", str(int(limit))))
        headers = {"apikey": self._key, "Authorization": f"Bearer {self._key}",
                   "Accept-Profile": schema, "Accept": "application/json"}
        self.requests += 1
        try:
            resp = self._session.get(self._base + table, params=params, headers=headers, timeout=self._timeout,
                                     allow_redirects=False)
        except WriteAttempt:
            raise
        except requests.TooManyRedirects:
            # max_redirects = 0 时 requests 算下一跳就抛这个(不发出去): 和下面的 3xx 一样当读库失败
            raise ReadError(f"读 {schema}.{table} 失败: HTTP 3xx(服务端要重定向, 不跟; 查 SUPABASE_URL)") from None
        except requests.RequestException as exc:
            raise ReadError(f"读 {schema}.{table} 失败: {type(exc).__name__}") from None
        if 300 <= resp.status_code < 400:
            # 不跟: SUPABASE_URL 写错了或者网关在转发, 都不该把钥匙带到下一跳。地址不进消息。
            raise ReadError(f"读 {schema}.{table} 失败: HTTP {resp.status_code}(服务端要重定向, 不跟; 查 SUPABASE_URL)")
        if resp.status_code >= 400:
            code = ""
            try:
                body = resp.json()
                code = str(body.get("code") or "") if isinstance(body, dict) else ""
            except ValueError:
                pass
            raise ReadError(f"读 {schema}.{table} 失败: HTTP {resp.status_code}" + (f" ({code[:16]})" if code else ""))
        rows = resp.json()
        if not isinstance(rows, list):
            raise ReadError(f"读 {schema}.{table} 失败: 返回的不是行列表")
        return rows


def read_all(rest: ReadOnlyRest, schema: str, table: str, key: str, *,
             filters: Iterable[tuple[str, str, Any]] = (), cap: int | None = None) -> list[dict]:
    """按 ``key`` 翻页读全表(带 ``filters``); ``cap`` 给了就只读前这么多行(冒烟用)。

    读到**空页**才停, 不按短页停: 服务端的 db-max-rows 比 ``PAGE`` 小时每一页都是短页, 后面明明还有行, 按短页收工就是
    静默截断(store._paged / 审计 COR-005、COR-008 同一条规矩)。代价是末尾多发一次拿到空页的请求。"""
    out: list[dict] = []
    after: Any = None
    base = list(filters)
    while True:
        want = PAGE if cap is None else min(PAGE, cap - len(out))
        if want <= 0:
            return out
        f = base + ([(key, "gt", after)] if after is not None else [])
        rows = rest.select(schema, table, filters=f, order=key, limit=want)
        if not rows:
            return out
        out.extend(rows)
        nxt = rows[-1].get(key)
        if nxt is None or nxt == after:
            raise ReadError(f"读 {schema}.{table} 翻页停不下来")
        after = nxt


def read_in(rest: ReadOnlyRest, schema: str, table: str, key: str, values: Iterable[Any]) -> list[dict]:
    """按 ``key in (…)`` 分块读。"""
    vals = sorted({str(v) for v in values if v not in (None, "")})
    out: list[dict] = []
    for i in range(0, len(vals), IN_CHUNK):
        out.extend(rest.select(schema, table, filters=[(key, "in", vals[i:i + IN_CHUNK])]))
    return out


# ── 取数 → 模块的输入 ─────────────────────────────────────────────────────────────────────────────

@dataclass
class Source:
    """从库里读到的几样(都只在内存里)。"""

    diffs: list[dict]
    versions: dict[str, dict]
    notes: dict[str, dict]
    lags: dict[str, Any]
    aw_projects: list[dict]
    tv_projects: list[dict]


def load_source(rest: ReadOnlyRest, *, sample: int | None = None) -> Source:
    diffs = read_all(rest, "autowriter", "tv_edit_diffs", "note_id",
                     filters=[("diff_rev", "eq", tvlink.DIFF_REV)], cap=sample)
    note_ids = [d.get("note_id") for d in diffs]
    versions = {str(r["id"]): r for r in read_in(rest, "autowriter", "versions", "id",
                                                 [d.get("version_id") for d in diffs])}
    notes = {str(r["note_id"]): r for r in read_in(rest, "truth_vault", "notes", "note_id", note_ids)}
    lags = {str(r["note_id"]): r.get("lag_days") for r in read_in(rest, "autowriter", "tv_note_links", "note_id", note_ids)}
    aw_projects = read_all(rest, "autowriter", "projects", "id")
    tv_projects = read_all(rest, "truth_vault", "projects", "project_id")
    return Source(diffs=diffs, versions=versions, notes=notes, lags=lags,
                  aw_projects=aw_projects, tv_projects=tv_projects)


def category_key(out_dir: Path) -> bytes:
    """品类代号的私钥: ``out_dir/category-key``, 第一次跑时生成(32 字节随机, 权限 600), 以后同一个 ``out_dir`` 一直用它。

    为什么要钥匙: 品类名只有两三个字, 不带钥匙的 sha256 前几位一查常用词表、或者把两个汉字的组合全试一遍(约 4 亿次)就能
    反推, 代号一贴进公开的仓库就等于贴了品类名。带钥匙以后, 没有这个文件的人从代号推不回品类名。钥匙和代号对照表一样,
    只在本机, 不进仓、不贴出去。"""
    p = out_dir / CATEGORY_KEY_FILE
    try:
        fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        key = p.read_bytes()
    else:
        key = secrets.token_bytes(CATEGORY_KEY_BYTES)
        with os.fdopen(fd, "wb") as fh:
            fh.write(key)
    if len(key) < CATEGORY_KEY_BYTES:
        raise ValueError(f"--out-dir 里的 {CATEGORY_KEY_FILE} 不对(不到 {CATEGORY_KEY_BYTES} 字节); 删掉它会换一整套品类代号")
    return key


def category_code(category: str, key: bytes) -> str:
    """品类 → 代号(带私钥的 HMAC-SHA256 前 6 位)。同一把钥匙下同一个品类每次都是同一个代号; 代号对应哪个品类只写在
    --out-dir 里。"""
    return "CAT_" + hmac.new(key, category.encode("utf-8"), hashlib.sha256).hexdigest()[:6].upper()


def _raw_mentions(raw_params: Any) -> list[str]:
    """交付模板校验不过时(写坏了 / 缺键), 照样从 ``default_params.delivery.comments.must_mention_any`` 里捞字符串: 多挡不少挡。"""
    try:
        params = delivery.parse_params(raw_params)
    except Exception:                                   # noqa: BLE001 — 连 JSON 都不是: 没得捞
        return []
    tpl = params.get("delivery")
    comments = tpl.get("comments") if isinstance(tpl, dict) else None
    vals = comments.get("must_mention_any") if isinstance(comments, dict) else None
    return [v for v in vals if isinstance(v, str)] if isinstance(vals, list) else []


def exclude_terms(aw_projects: Iterable[Mapping[str, Any]], tv_projects: Iterable[Mapping[str, Any]]) -> list[str]:
    """不进清单的品牌 / 产品叫法: 全部写作台项目的 brand、项目名、交付模板的 must_mention_any、isolation_terms
    (``commentstyle.brand_aliases`` + ``isolation.markers``), 加全部 TV 项目的 brand / product。宁可多挡。"""
    terms: set[str] = set()
    for p in aw_projects:
        try:
            tpl = delivery.template_of(dict(p))
            extra = list(((tpl or {}).get("comments") or {}).get("must_mention_any") or [])
        except Exception:                               # noqa: BLE001 — 模板校验不过: 不校验, 直接从原样里捞
            extra = _raw_mentions(p.get("default_params"))
        terms |= set(commentstyle.brand_aliases(p.get("brand"), p.get("name"), extra))
        terms |= isolation.markers(dict(p))
    for t in tv_projects:
        for k in ("brand", "product"):
            v = t.get(k)
            if isinstance(v, str) and v.strip():
                terms.add(v.strip())
    return sorted(t for t in terms if t)


BUILD_COUNTS = ("diff_rows", "duplicate_note", "missing_version", "missing_note", "empty_draft", "empty_published",
                "duplicate_text_pair", "no_category", "no_link_row", "pairs")


def build_pairs(src: Source, key: bytes) -> tuple[list[dict], dict[str, int], dict[str, str]]:
    """``Source`` → 模块要的对照对 ``{category, draft_body, published_body, publish_time, lag_days?}``。

    回 (对照对, 每种丢法的计数, {品类代号: 品类名})。丢的: 同一个 note_id 出现两次(``duplicate_note``; 生产库 note_id 是
    主键, 这一项应该总是 0)、版本或笔记没读到(``missing_version`` / ``missing_note``)、稿或帖去掉话题和标点后是空的
    (``empty_draft`` / ``empty_published``)、稿和帖的文字都和前面某一对一样(``duplicate_text_pair``: 同一篇稿、同一篇帖
    在 TV 里记成了几个 note_id; 11-30 生产库 5 篇稿 12 对, 多出 7 对。只留一对, 发布时间取几条里最早的那个, lag_days
    跟着那条走)。品类是空的那对照样交下去, 由模块在核验那批里跳过并计数(``skipped_no_category``); 这里另记
    ``no_category``。``lag_days`` 原样交下去(脏值由模块跳过并计数)。品类代号用 ``key``(``category_key``)算。"""
    stats: Counter[str] = Counter({k: 0 for k in BUILD_COUNTS})
    cat_of_tv = {str(t.get("project_id")): t.get("category") for t in src.tv_projects}
    codes: dict[str, str] = {}
    seen: set[str] = set()
    by_text: dict[tuple[str, str], dict] = {}
    pairs: list[dict] = []
    for d in src.diffs:
        stats["diff_rows"] += 1
        nid = str(d.get("note_id") or "")
        if not nid or nid in seen:
            stats["duplicate_note"] += 1
            continue
        seen.add(nid)
        v = src.versions.get(str(d.get("version_id") or ""))
        if v is None:
            stats["missing_version"] += 1
            continue
        n = src.notes.get(nid)
        if n is None:
            stats["missing_note"] += 1
            continue
        draft = str(v.get("body") or "").strip()
        note = tvlink.Note.from_row(n)
        if not fp.normalize(tvlink.strip_hashtags(draft)):
            stats["empty_draft"] += 1
            continue
        if not fp.normalize(note.body):
            stats["empty_published"] += 1
            continue
        tk = (pd._text_key(draft), pd._text_key(note.body))
        prev = by_text.get(tk)
        if prev is not None:
            # 同一篇稿 + 同一篇帖记成了几条 TV 行: 只算一次, 不然这篇稿的句子在计数里算几遍、挑词的「几篇稿里出现过」也虚高
            stats["duplicate_text_pair"] += 1
            t = note.publish_time
            if t is not None and (prev["publish_time"] is None or t < prev["publish_time"]):
                prev["publish_time"] = t
                if nid in src.lags:
                    prev["lag_days"] = src.lags[nid]
            continue
        raw_cat = cat_of_tv.get(str(d.get("tv_project_id") or ""))
        cat = raw_cat.strip() if isinstance(raw_cat, str) else ""
        code = None
        if cat:
            code = category_code(cat, key)
            if codes.setdefault(code, cat) != cat:
                raise RuntimeError("两个品类撞了同一个代号, 把 category_code 的位数加长")
        else:
            stats["no_category"] += 1
        pair: dict[str, Any] = {"category": code, "draft_body": draft, "published_body": note.body,
                                "publish_time": note.publish_time}
        if nid in src.lags:
            pair["lag_days"] = src.lags[nid]
        else:
            stats["no_link_row"] += 1
        pairs.append(pair)
        by_text[tk] = pair
    stats["pairs"] = len(pairs)
    return pairs, dict(stats), codes


# ── 按发布时间切两批(W-62 ④) ────────────────────────────────────────────────────────────────────

def parse_day(text: str | None) -> datetime | None:
    """``2026-11-01`` → 北京那天的 0 点; 带时区的完整时间原样认。"""
    if text is None:
        return None
    s = str(text).strip()
    try:
        if len(s) == 10:
            return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=CN_TZ)
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"认不出的日子: {s!r}(写成 2026-11-01)") from exc
    return d if d.tzinfo else d.replace(tzinfo=CN_TZ)


@dataclass(frozen=True)
class Windows:
    select_from: datetime | None = None
    select_until: datetime | None = None
    verify_from: datetime | None = None
    verify_until: datetime | None = None

    @property
    def auto(self) -> bool:
        return self.select_until is None and self.verify_from is None

    def resolved(self) -> "Windows":
        """补齐 select_until / verify_from(只给一个时两个相同), 并查两批不重叠、每批起止有先后。"""
        if self.auto:
            if self.select_from is not None or self.verify_until is not None:
                raise ValueError("给了 --select-from / --verify-until 就要给 --select-until 或 --verify-from")
            return self
        su = self.select_until or self.verify_from
        vf = self.verify_from or self.select_until
        if vf < su:
            raise ValueError("--verify-from 不能早于 --select-until: 挑词和核验两批不能重叠")
        if self.select_from is not None and self.select_from >= su:
            raise ValueError("--select-from 要早于 --select-until")
        if self.verify_until is not None and self.verify_until <= vf:
            raise ValueError("--verify-until 要晚于 --verify-from")
        return Windows(self.select_from, su, vf, self.verify_until)


def split_pairs(pairs: list[dict], windows: Windows) -> tuple[list[dict], list[dict], dict[str, Any]]:
    """切成挑词 / 核验两批, 回 (挑词, 核验, 计数)。

    给了日子: ``select_from ≤ t < select_until`` 挑词, ``verify_from ≤ t < verify_until`` 核验; 两批中间那段
    (``gap``)、挑词那批之前(``before_select``)、核验那批之后(``after_verify``)、没有发布时间的(``without_time``)两边都不进。
    没给日子: 用模块的 ``split_pairs_by_time``(按篇数对半切)。
    最后从核验那批去掉稿或帖的文字在挑词那批里出现过的对(``verify_reused_text``): 同一篇稿对上了两篇帖时, 不让它在
    两批里各出现一次。模块的 ``SplitViolation`` 是最后一道闸, 这里先把会撞的拿掉, 免得整份读数被拒。"""
    w = windows.resolved()
    stats: dict[str, Any] = {"without_time": 0, "before_select": 0, "gap": 0, "after_verify": 0}
    if w.auto:
        sp = pd.split_pairs_by_time(pairs)
        select, verify = list(sp.select), list(sp.verify)
        stats["without_time"] = sp.without_time
        stats["auto_cutoff"] = sp.cutoff.isoformat() if sp.cutoff else None
    else:
        select, verify = [], []
        for p in pairs:
            t = p.get(pd.DEFAULT_TIME_KEY)
            if not isinstance(t, datetime):
                stats["without_time"] += 1
            elif w.select_from is not None and t < w.select_from:
                stats["before_select"] += 1
            elif t < w.select_until:
                select.append(p)
            elif t < w.verify_from:
                stats["gap"] += 1
            elif w.verify_until is not None and t >= w.verify_until:
                stats["after_verify"] += 1
            else:
                verify.append(p)
    used = {k for p in select for k in (pd._text_key(p.get("draft_body")), pd._text_key(p.get("published_body"))) if k}
    kept = [p for p in verify
            if pd._text_key(p.get("draft_body")) not in used and pd._text_key(p.get("published_body")) not in used]
    stats["verify_reused_text"] = len(verify) - len(kept)
    stats["select"] = len(select)
    stats["verify"] = len(kept)
    return select, kept, stats


def _iso(d: datetime | None) -> str | None:
    return d.isoformat() if d is not None else None


# ── 输出: 只有计数 ───────────────────────────────────────────────────────────────────────────────

LABEL_SMOKE = "smoke test - not the 12-07 reading"
LABEL_RUN = "W-62 phrase dry-run, counts only"
DAY_BOUNDARY = "Beijing calendar day (UTC+8)"
# 报告里允许出现的字符串值: 固定的几个词、时间、品类代号。别的字符串一律不认(说法、原文、品牌名、品类名都进不来)。
_REPORT_WORDS = frozenset({LABEL_SMOKE, LABEL_RUN, DAY_BOUNDARY, "auto_half", "dates", "split_violation",
                           "sentence_changed_lift", "selected", "manual", pd.MULTIPLE_COMPARISON})
_REPORT_KEY = re.compile(r"[a-z0-9_]+|CAT_[0-9A-F]{6}|NO_CATEGORY")
_REPORT_VALUE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?([+-]\d{2}:\d{2}|Z)?|CAT_[0-9A-F]{6}")


def check_report_shape(obj: Any) -> None:
    """要打印 / 落盘的报告只能有: 数、真假、空、``_REPORT_WORDS`` 里的固定词、时间、品类代号; 键只能是小写英文加下划线
    或品类代号。别的字符串(哪怕只有一个)整份不打印、不落盘, 也不说是哪一个。按结构查, 不按词查: 英文品牌名碰巧和
    哪个键里的单词一样也不会误报。"""
    if obj is None or isinstance(obj, (bool, int, float)):
        return
    if isinstance(obj, str):
        if obj in _REPORT_WORDS or _REPORT_VALUE.fullmatch(obj):
            return
        raise RuntimeError("报告里有不认识的字符串: 不打印、不落盘")
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if not isinstance(k, str) or not _REPORT_KEY.fullmatch(k):
                raise RuntimeError("报告里有不认识的键: 不打印、不落盘")
            check_report_shape(v)
        return
    if isinstance(obj, (list, tuple)):
        for v in obj:
            check_report_shape(v)
        return
    raise RuntimeError("报告里有不认识的值: 不打印、不落盘")


def ensure_outside_git(path: Path) -> Path:
    """``path`` 和它往上的每一层都不能是 git 仓库(有 .git): 说法、品类名这些只能落在仓库外面。"""
    p = path.expanduser().resolve()
    for d in (p, *p.parents):
        if (d / ".git").exists():
            raise ValueError("--out-dir 不能在 git 仓库里(说法和品类名只落在仓库外面)")
    return p


def _write_private(path: Path, obj: Any) -> None:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def run(rest: ReadOnlyRest, windows: Windows, *, key: bytes, sample: int | None = None,
        clock=time.monotonic) -> tuple[dict, pd.CandidateSet | None, dict[str, str], list[str]]:
    """读库 → 对照对 → 切两批 → 模块。回 (只有计数的报告, 候选说法, {代号: 品类}, 品牌叫法)。后三样只在内存里。
    ``key`` 是品类代号的私钥(``category_key``)。"""
    t0 = clock()
    src = load_source(rest, sample=sample)
    t_read = clock()
    pairs, build_stats, codes = build_pairs(src, key)
    terms = exclude_terms(src.aw_projects, src.tv_projects)
    t_build = clock()
    select, verify, split_stats = split_pairs(pairs, windows)
    w = windows.resolved()
    per_cat: dict[str, Counter[str]] = {}
    for name, batch in (("pairs", pairs), ("select", select), ("verify", verify)):
        for p in batch:
            per_cat.setdefault(p.get("category") or "NO_CATEGORY", Counter())[name] += 1
    report: dict[str, Any] = {
        "runner_rev": RUNNER_REV,
        "label": LABEL_SMOKE if sample else LABEL_RUN,
        "smoke": bool(sample),
        "sample_limit": sample,
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "source": {
            "diff_rev": tvlink.DIFF_REV,
            "diff_rows": len(src.diffs),
            "versions_found": len(src.versions),
            "notes_found": len(src.notes),
            "link_rows_found": len(src.lags),
            "aw_projects": len(src.aw_projects),
            "tv_projects": len(src.tv_projects),
            "exclude_terms": len(terms),
            "http_requests": rest.requests,
        },
        "build": build_stats,
        "windows": {
            "mode": "auto_half" if w.auto else "dates",
            "day_boundary": DAY_BOUNDARY,
            "select_from": _iso(w.select_from), "select_until": _iso(w.select_until),
            "verify_from": _iso(w.verify_from), "verify_until": _iso(w.verify_until),
        },
        "split": split_stats,
        "categories": {k: {n: c[n] for n in ("pairs", "select", "verify")} for k, c in sorted(per_cat.items())},
    }
    cands: pd.CandidateSet | None = None
    t_sel = t_ver = clock()
    try:
        cands = pd.select_candidate_phrases(select, exclude_terms=terms)
        t_sel = clock()
        report["dryrun"] = pd.evaluate_phrase_edits(verify, cands)
        t_ver = clock()
    except pd.SplitViolation:
        report["error"] = "split_violation"
    report["timings_sec"] = {"read": round(t_read - t0, 2), "build": round(t_build - t_read, 2),
                             "select": round(max(0.0, t_sel - t_build), 2), "verify": round(max(0.0, t_ver - t_sel), 2),
                             "total": round(clock() - t0, 2)}
    return report, cands, codes, terms


def main(argv: list[str] | None = None, *, rest: ReadOnlyRest | None = None) -> int:
    ap = argparse.ArgumentParser(description="W-62 ① 用词清单干跑(只读, 只出计数)")
    ap.add_argument("--select-from", help="挑词那批从这天起(北京日, 含)")
    ap.add_argument("--select-until", help="挑词那批到这天之前(北京日, 不含)")
    ap.add_argument("--verify-from", help="核验那批从这天起(北京日, 含); 不早于 --select-until")
    ap.add_argument("--verify-until", help="核验那批到这天之前(北京日, 不含)")
    ap.add_argument("--sample", type=int, help="冒烟: 只读前 N 对(按 note_id), 输出标 smoke")
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR),
                    help="报告、品类代号表、品类代号的钥匙(和 --write-phrases 的说法)写到这里; 不能在 git 仓库里")
    ap.add_argument("--write-phrases", action="store_true",
                    help="把挑出来的说法写进 --out-dir 下的一个文件(权限 600; 是客户稿里的原文, 不进仓、不贴出去)")
    args = ap.parse_args(argv)
    try:
        windows = Windows(parse_day(args.select_from), parse_day(args.select_until),
                          parse_day(args.verify_from), parse_day(args.verify_until))
        windows.resolved()
        if args.sample is not None and args.sample <= 0:
            raise ValueError("--sample 要是正数")
        out_dir = ensure_outside_git(Path(args.out_dir))
    except ValueError as exc:
        print(f"参数不对: {exc}", file=sys.stderr)
        return 2
    if rest is None:
        try:
            rest = ReadOnlyRest(os.environ.get("SUPABASE_URL", ""), os.environ.get("SUPABASE_SERVICE_ROLE_KEY", ""))
        except ReadError as exc:
            print(str(exc), file=sys.stderr)
            return 3
    try:
        out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        key = category_key(out_dir)
    except (OSError, ValueError) as exc:
        print(f"参数不对: --out-dir 用不了({type(exc).__name__}: {exc})", file=sys.stderr)
        return 2
    try:
        report, cands, codes, _terms = run(rest, windows, key=key, sample=args.sample)
    except ReadError as exc:
        print(str(exc), file=sys.stderr)
        return 3
    check_report_shape(report)
    text = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
    if not text.isascii():
        raise RuntimeError("报告里有非 ASCII 的字: 不打印、不落盘")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + ("-smoke" if args.sample else "")
    (out_dir / f"report-{stamp}.json").write_text(text + "\n", encoding="utf-8")
    _write_private(out_dir / f"categories-{stamp}.json", dict(sorted(codes.items())))
    print(text)
    print(f"报告: {out_dir / f'report-{stamp}.json'}; 品类代号表: {out_dir / f'categories-{stamp}.json'}(只在本机)",
          file=sys.stderr)
    if args.write_phrases and cands is not None:
        _write_private(out_dir / f"phrases-{stamp}.json", {"dryrun_rev": pd.DRYRUN_REV, "phrases": list(cands.phrases)})
        print(f"说法 {len(cands.phrases)} 条写在 {out_dir / f'phrases-{stamp}.json'}(客户稿原文, 只在本机, 不进仓)",
              file=sys.stderr)
    return 4 if report.get("error") == "split_violation" else 0


if __name__ == "__main__":
    sys.exit(main())
