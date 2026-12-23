"""deskcore/opsdoc.py — 运营面板传上来的文件 → 项目背景卡的资料(2026-12-11, docs/deskcore.md §3.55)。

owner 12-11: 大的内容方向在会上定, 整理成文档(PDF / Word / MD), 运营在监控服务的运营面板上传, 后台整理成背景卡, 写手写稿、
评论工具自动带上。监控服务那边存原文件(飞书附件), 再把文件本身服务对服务 POST 到写作台的 ``/ops/context``(deskcore/app.py)。
这里是写作台这一头除了路由以外的全部:

  · ``parse_upload``  请求体逐项校验(代号、方向 / 知识、日期、一句话说明、文件名、base64), 不对抛 OpsError(400 / 413 / 415);
  · ``extract_text``  抽字(纯函数): .md .txt(utf-8, 不行再 gb18030)、.docx(段落 + 表格)、.pdf(pypdf, 不做 OCR)。
                      打不开的、坏的、加密的都当空;
  · ``prepare``       抽出来的字 + 第一行「【方向文件 日期｜文件名｜一句话说明】」→ 几段(store.context_chunks);
                      空的、超过 4 万字的、切成段一版放不下的抛 OpsError(422);
  · ``ops_projects``  代号 → 写作台项目: tv_project_map 里 TV 项目 id 等于代号、或以「代号_」开头的, 只留近 30 天存过稿、
                      没归档的;
  · ``ops_codes``     ``GET /ops/codes`` 那一路: 写作台认得的全部代号, 每个代号下是 ops_projects 会给的那几个项目名、
                      和对上了但不算在写的项目个数(面板给每个项目定「写作台代号」时拿来建议、给人挑);
  · ``extract``       ``POST /ops/extract`` 那一路: 文件 → 字(同 parse_upload 的文件名、base64 校验, 同 extract_text),
                      只回前 4 万字, 不碰库、不存(面板的 AI 读方向文件、草拟节点和指标用);
  · ``upload``        每个项目一次写进去(store.insert_context_batch, source="ops"): 这一次切出来的几段都算这一次贴的,
                      不会被同一次的后几段挤掉; 要么全存下、要么一段都没存 —— 一个项目一次上传 = 一版 = 一次整理;
  · ``card_view``     GET 那一路: 每个项目现在的卡(现读, 不走 10 分钟的备忘)和最近几版;
  · ``parse_codes``   GET 一次问几个代号(``?codes=A,B``, 12-22)时那一串的校验; ``CommonReads`` 让这几个代号共用两次读。

写作台一次模型都不调; 整理是三省六部的 worker 做的(花费走背景卡现成的上限)。日志只有代号、字数、项目个数、结果:
文件名、一句话说明、正文、项目名、project_id 一个字都不进日志(``ops_codes`` 只记代号个数, ``extract`` 只记字数和截没截)。
"""

from __future__ import annotations

import base64
import binascii
import io
import logging
import re
import time
import unicodedata
import zipfile
from datetime import date, datetime, timedelta, timezone

from . import context, core, priors, store

logger = logging.getLogger("deskcore.opsdoc")

OPS_TOKEN_ENV = "DESKCORE_OPS_TOKEN"
OPS_TOKEN_MIN_CHARS = 32
BODY_MAX_BYTES = 15 * 1024 * 1024
FILE_MAX_BYTES = 10 * 1024 * 1024
# base64 解出来最多 FILE_MAX_BYTES: 编码后的长度超过这个就不必解了
_B64_MAX_CHARS = 4 * ((FILE_MAX_BYTES + 2) // 3)
TEXT_MAX_CHARS = 40000
NOTE_MAX_CHARS = 100
FILENAME_MAX_CHARS = 120
EXTENSIONS = (".md", ".txt", ".docx", ".pdf")
KINDS = ("方向", "知识")
RECENT_DAYS = 30
HISTORY_MAX = 5
CODES_MAX = 40                     # GET /ops/context?codes= 一次最多问几个代号(去重后)
BUSY_RETRY_SEC = 1.0
# .docx 是个 zip: 解开以后各部分加起来超过这么多就不读(当空), 免得一个 10 MB 的压缩炸弹把内存吃光
DOCX_MAX_UNZIPPED_BYTES = 200 * 1024 * 1024

_CODE = re.compile(r"[A-Z0-9]{1,32}")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")         # 控制字符, 留 \t \n(\r 先换成 \n)
_BLANK_RUN = re.compile(r"\n(?:[^\S\n]*\n){3,}")                 # 连续三个以上空行

NO_TEXT_MSG = "这个文件读不出字（多半是扫描件或图片），请上传 Word、MD，或者直接粘贴文字"
TOO_LONG_MSG = "文件有 {n} 字，后台一次最多收 4 万字，请删减后再传"
TOO_LONG_PARTS_MSG = "文件有 {n} 字，加上开头那行说明切成段以后一版放不下（一版最多 4 段、4 万字），请删减后再传"
BAD_TYPE_MSG = "只收 PDF、Word（.docx）、MD、TXT；别的格式请另存成这几种再传"
FILE_TOO_LARGE_MSG = "文件超过 10 MB，请删减或拆开再传"
BODY_TOO_LARGE_MSG = "请求超过 15 MB，请删减或拆开再传"
NO_PROJECT_MSG = ("写作台上代号 {code} 近 30 天没有写过稿的项目，这次没整理（文件在运营面板上存着）；"
                  "写手在写作台写过一批以后，在这一行点「重新交给写作台」")
BAD_CODES_MSG = (f"codes 不对：用英文逗号隔开的项目代号，每个只有大写字母和数字、最多 32 个，去重后 1～{CODES_MAX} 个；"
                 "不能和 code 一起给")
NOT_READY_MSG = "写作台的背景卡表还没建，找工程"
UNAVAILABLE_MSG = "写作台这会儿读不了库，过几分钟重新上传一次"
QUEUED_MSG = "已交给后台：{n} 个写作台项目，几分钟后整理好（同一个项目一次上传整理一次）"
QUEUED_SOME_DUP_TAIL = "；其中 {k} 个项目之前传过这份，没有重复整理"
DROPPED_TAIL = "；其中 {m} 个项目一版放不下，挤掉了 {d} 段最早的资料（一版最多 4 段、4 万字）"
DUPLICATE_MSG = "这份文件之前传过，没有重复整理"
PARTIAL_MSG = "{ok} 个写作台项目交给了后台，{bad} 个没存上（原因看各项目的说明），过几分钟重新上传一次"
BUSY_NOTE = "这个项目这会儿有别的资料在存，这一份没存上"
FAILED_NOTE = "这个项目这一份没存上"


class OpsError(Exception):
    """路由照 ``status`` 和 ``body`` 原样回。body 里没有对方发来的文件内容。"""

    def __init__(self, status: int, body: dict):
        super().__init__(body.get("error") or str(status))
        self.status = status
        self.body = body


class NotReady(Exception):
    """背景卡的表(migrations/024)还没建: 整个请求 503。"""


def _bad(message: str) -> OpsError:
    return OpsError(400, {"error": "bad_request", "message": message})


# ══════════════════════════════════════════════════════════════════════
# 校验
# ══════════════════════════════════════════════════════════════════════

def normalize_code(raw) -> str | None:
    """项目代号: NFKC、去掉所有空白、大写, 只许 ``[A-Z0-9]{1,32}``; 不合回 None。"""
    if not isinstance(raw, str):
        return None
    code = "".join(unicodedata.normalize("NFKC", raw).split()).upper()
    return code if _CODE.fullmatch(code) else None


def parse_codes(raw: str) -> list[str] | None:
    """``?codes=A,B,C`` → 去重后的代号(先后不变)。每个都得整个合 ``[A-Z0-9]{1,32}``(不像 normalize_code 那样替人改写:
    回包按代号点名, 改写过就对不上号了)、去重后 1～CODES_MAX 个; 不合回 None。"""
    codes = list(dict.fromkeys(raw.split(",")))
    return codes if len(codes) <= CODES_MAX and all(_CODE.fullmatch(c) for c in codes) else None


def _one_line(value: str) -> str:
    return " ".join(_CONTROL.sub("", value).split())


def _ext(filename: str) -> str:
    return "." + filename.rsplit(".", 1)[1].lower() if "." in filename else ""


def _check_filename(raw) -> str:
    """文件名: 只留最后一段、去控制字符和多余空白, 非空、≤ FILENAME_MAX_CHARS 字, 扩展名(小写)在 EXTENSIONS 里。
    不对抛 OpsError(400 / 415)。parse_upload 和 parse_file 共用这一份, 拒的话一字不差。"""
    if not isinstance(raw, str):
        raise _bad("filename 要是文件名")
    filename = _one_line(re.split(r"[\\/]", raw)[-1])
    if not filename:
        raise _bad("filename 是空的")
    if len(filename) > FILENAME_MAX_CHARS:
        raise _bad(f"文件名最多 {FILENAME_MAX_CHARS} 字")
    if _ext(filename) not in EXTENSIONS:
        raise OpsError(415, {"error": "bad_type", "message": BAD_TYPE_MSG})
    return filename


def _check_content(raw) -> bytes:
    """``content_b64`` → 文件的字节: 去掉空白后要是有效的 base64, 解出来 ≤ FILE_MAX_BYTES。不对抛 OpsError(400 / 413)。"""
    if not isinstance(raw, str):
        raise _bad("content_b64 要是文件的 base64")
    compact = "".join(raw.split())
    if len(compact) > _B64_MAX_CHARS:
        raise OpsError(413, {"error": "too_large", "message": FILE_TOO_LARGE_MSG})
    try:
        data = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError):
        raise _bad("content_b64 不是有效的 base64") from None
    if len(data) > FILE_MAX_BYTES:
        raise OpsError(413, {"error": "too_large", "message": FILE_TOO_LARGE_MSG})
    return data


def parse_upload(payload) -> dict:
    """POST 的请求体 → ``{code, kind, day, note, filename, data}``。按 code / kind / day / note / filename / content_b64 的
    顺序逐项校验, 第一项不对就抛 OpsError: 400(bad_request, 一句中文说哪一项不对)、415(扩展名)、413(解出来超过 10 MB)。"""
    if not isinstance(payload, dict):
        raise _bad("请求体要是一个 JSON 对象")
    code = normalize_code(payload.get("code"))
    if code is None:
        raise _bad("code 不对：要是项目代号，只有字母和数字，最多 32 个")
    kind = payload.get("kind")
    if kind not in KINDS:
        raise _bad("kind 只能是「方向」或「知识」")
    day = payload.get("day")
    day = day.strip() if isinstance(day, str) else ""
    try:
        if not _DAY.fullmatch(day):
            raise ValueError
        date.fromisoformat(day)
    except ValueError:
        raise _bad("day 不对：要是 YYYY-MM-DD 的日期") from None
    note = payload.get("note")
    if note is None:
        note = ""
    if not isinstance(note, str):
        raise _bad("note 要是一句话")
    note = _one_line(note)
    if kind == "方向" and not note:
        raise _bad("方向文件要写一句话说明（note）")
    if len(note) > NOTE_MAX_CHARS:
        raise _bad(f"一句话说明最多 {NOTE_MAX_CHARS} 字，这次有 {len(note)} 字")
    filename = _check_filename(payload.get("filename"))
    data = _check_content(payload.get("content_b64"))
    return {"code": code, "kind": kind, "day": day, "note": note, "filename": filename, "data": data}


def parse_file(payload) -> dict:
    """``POST /ops/extract`` 的请求体 → ``{filename, data}``。只有 filename / content_b64 两项, 校验和拒的话同
    parse_upload 的这两项(_check_filename / _check_content)。"""
    if not isinstance(payload, dict):
        raise _bad("请求体要是一个 JSON 对象")
    return {"filename": _check_filename(payload.get("filename")), "data": _check_content(payload.get("content_b64"))}


# ══════════════════════════════════════════════════════════════════════
# 抽字(纯函数)
# ══════════════════════════════════════════════════════════════════════

def normalize_text(raw: str) -> str:
    """换行统一成 ``\\n``, 去掉控制字符(留 ``\\n`` ``\\t``), 连续三个以上空行压成两个, 首尾去空白。"""
    s = (raw or "").replace("\r\n", "\n").replace("\r", "\n")
    s = _CONTROL.sub("", s)
    s = _BLANK_RUN.sub("\n\n\n", s)
    return s.strip()


def _plain_text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return ""


def _docx_text(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        if sum(i.file_size for i in zf.infolist()) > DOCX_MAX_UNZIPPED_BYTES:
            return ""
    import docx                                         # python-docx(锁文件里有)
    from docx.table import Table

    doc = docx.Document(io.BytesIO(data))
    out = []
    for block in doc.iter_inner_content():              # 段落和表格, 按文档顺序
        if isinstance(block, Table):
            for row in block.rows:
                cells, seen = [], None
                for cell in row.cells:
                    if seen is not None and cell._tc is seen:       # 横向合并的格子 python-docx 会重复给, 只算一次
                        continue
                    seen = cell._tc
                    cells.append(" ".join(cell.text.split()))
                if any(cells):
                    out.append("｜".join(cells))
        else:
            out.append(block.text)
    return "\n".join(out)


def _pdf_text(data: bytes) -> str:
    from pypdf import PdfReader

    logging.getLogger("pypdf").setLevel(logging.ERROR)  # 坏 PDF 的告警刷屏; 告警里没有正文, 但也用不上
    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted and not reader.decrypt(""):  # 只试空密码(只限制了编辑、打印的那种); 真要密码的当空
        return ""
    pages = []
    for page in reader.pages:
        try:
            pages.append(page.extract_text() or "")
        except Exception:                               # noqa: BLE001 — 一页抽不出就算空, 别的页照抽
            pages.append("")
    return "\n\n".join(pages)


def extract_text(filename: str, data: bytes) -> str:
    """文件 → 字。按扩展名(小写): ``.md`` ``.txt`` 先 utf-8(去 BOM)、不行再 gb18030; ``.docx`` 段落的字 + 表格每格的字
    (一行表格的格之间用「｜」连), 按文档顺序; ``.pdf`` 每页 extract_text(), 页之间空一行, 不做 OCR。打不开的(坏文件、
    其实不是这种格式、要密码的)、认不出的扩展名都当空。最后过一遍 normalize_text。**不抛**。"""
    ext = _ext(filename or "")
    try:
        if ext in (".md", ".txt"):
            raw = _plain_text(data)
        elif ext == ".docx":
            raw = _docx_text(data)
        elif ext == ".pdf":
            raw = _pdf_text(data)
        else:
            raw = ""
    except Exception as exc:                            # noqa: BLE001 — 打不开就是读不出字(422 no_text)
        logger.info("ops context: file could not be read (%s %s)", ext or "-", type(exc).__name__)
        raw = ""
    return normalize_text(raw)


def material_text(kind: str, day: str, filename: str, note: str, text: str) -> str:
    """存进背景卡资料的那一份: 第一行「【方向文件 2026-12-12｜周会纪要.docx｜一句话说明】」(没有说明就省掉最后一节),
    空一行, 再接抽出来的字。"""
    head = f"【{kind}文件 {day}｜{filename}" + (f"｜{note}" if note else "") + "】"
    return f"{head}\n\n{text}"


def prepare(fields: dict) -> dict:
    """抽字、加头、切段。``{chars, chunks, direction}``; 空的 422 no_text, 超过 4 万字 / 切成段一版放不下 422 too_long。"""
    text = extract_text(fields["filename"], fields["data"])
    if not text:
        raise OpsError(422, {"error": "no_text", "message": NO_TEXT_MSG})
    n = len(text)
    if n > TEXT_MAX_CHARS:
        raise OpsError(422, {"error": "too_long", "chars": n, "message": TOO_LONG_MSG.format(n=n)})
    material = material_text(fields["kind"], fields["day"], fields["filename"], fields["note"], text)
    chunks = [c.strip() for c in store.context_chunks(material, store.CONTEXT_PART_MAX_CHARS) if c.strip()]
    if (len(chunks) > store.CONTEXT_PARTS_MAX
            or len(store.CONTEXT_PART_SEP.join(chunks)) > store.CONTEXT_MATERIALS_MAX_CHARS):
        raise OpsError(422, {"error": "too_long", "chars": n, "message": TOO_LONG_PARTS_MSG.format(n=n)})
    return {"chars": n, "chunks": chunks, "direction": fields["note"] if fields["kind"] == "方向" else ""}


def extract(payload) -> dict:
    """``POST /ops/extract``: 文件 → 字, 给面板的 AI 读方向文件、草拟节点和指标用(面板那边只有标准库, 读不了 PDF / Word)。
    回 ``{chars: 全文字数, text: 前 TEXT_MAX_CHARS 个字, truncated}``; 校验不过同 parse_upload 的 400 / 413 / 415,
    抽不出字 422 no_text。超过 4 万字不拒(和 prepare 不一样): 面板只要前 4 万字拿来起草。不碰库、不存; 记一行 INFO,
    只有字数和截没截, 文件名和正文不进日志。"""
    fields = parse_file(payload)
    text = extract_text(fields["filename"], fields["data"])     # 已经过了 normalize_text
    if not text:
        raise OpsError(422, {"error": "no_text", "message": NO_TEXT_MSG})
    n = len(text)
    truncated = n > TEXT_MAX_CHARS
    logger.info("ops extract chars=%d truncated=%s", n, truncated)
    return {"chars": n, "text": text[:TEXT_MAX_CHARS], "truncated": truncated}


# ══════════════════════════════════════════════════════════════════════
# 代号 → 写作台项目
# ══════════════════════════════════════════════════════════════════════

def _tv_id(row: dict) -> str:
    return str(row.get("tv_project_id") or "").strip().upper()


def _mapped_ids(map_rows: list[dict], code: str) -> set[str]:
    """对照表的行(``store.tv_project_map``)里 TV 项目 id(去空白、大写)等于 ``code``、或以 ``code + "_"`` 开头的那些写作台
    项目 id。``DEMO2_…`` 不算 ``DEMO`` 的。"""
    ids = set()
    for row in map_rows:
        tv = _tv_id(row)
        if row.get("project_id") and (tv == code or tv.startswith(code + "_")):
            ids.add(str(row["project_id"]))
    return ids


def code_project_ids(map_rows: list[dict]) -> dict[str, set[str]]:
    """对照表的行 → ``{代号: 对上的写作台项目 id}``: 代号和 ops_codes 同一个取法(TV 项目 id 第一个「_」前面那段, 合
    ``[A-Z0-9]{1,32}``), 每个代号的项目和 ``_mapped_ids`` 同一个筛法; 不管近 30 天写没写过稿(行业知识库的订阅用:
    这会儿没在写的项目订上了, 以后写的时候就有)。"""
    prefixes = {_tv_id(row).split("_", 1)[0] for row in map_rows}
    out = {}
    for code in sorted(c for c in prefixes if _CODE.fullmatch(c)):
        ids = _mapped_ids(map_rows, code)
        if ids:
            out[code] = ids
    return out


def _recent_projects(sb, now: datetime | None) -> list[dict]:
    """近 RECENT_DAYS 天存过稿的项目(``store.projects_written_since``), 一次读。"""
    since = ((now or datetime.now(timezone.utc)) - timedelta(days=RECENT_DAYS)).isoformat()
    return store.projects_written_since(sb, since)


class CommonReads:
    """问一个代号都要先读的那两样(对照表、近 30 天存过稿的项目)。一次问几个代号时共用一份, 不每个代号各读一遍;
    读成了才留着, 读挂了不留 —— 那个代号自己报读不了, 下一个代号重新读。"""

    def __init__(self, now: datetime | None = None):
        self._now = now
        self._map: list[dict] | None = None
        self._recent: list[dict] | None = None

    def map_rows(self, sb) -> list[dict]:
        if self._map is None:
            self._map = store.tv_project_map(sb)
        return self._map

    def recent(self, sb) -> list[dict]:
        if self._recent is None:
            self._recent = _recent_projects(sb, self._now)
        return self._recent


def _in_use(ids: set[str], recent: list[dict]) -> list[dict]:
    """``ids`` 里近 RECENT_DAYS 天存过稿(在 ``recent`` 里)、没归档的项目, 一个项目一条, 按项目名排,
    ``[{"id", "name", "project"}]``。ops_projects 和 ops_codes 用的是这同一个筛法。"""
    out, seen = [], set()
    for p in recent:
        pid = str(p.get("id") or "")
        if pid in ids and pid not in seen and not core.project_archived(p):
            seen.add(pid)
            out.append({"id": pid, "name": str(p.get("name") or ""), "project": p})
    out.sort(key=lambda x: (x["name"], x["id"]))
    return out


def ops_projects(sb, code: str, now: datetime | None = None, *, reads: CommonReads | None = None) -> list[dict]:
    """``tv_project_map`` 里 TV 项目 id(去空白、大写)等于 ``code``、或以 ``code + "_"`` 开头的那些写作台项目, 只留近
    RECENT_DAYS 天存过稿(``store.projects_written_since``)、没归档的。按项目名排, ``[{"id", "name", "project"}]``。
    ``DEMO2_…`` 不算 ``DEMO`` 的。``reads`` 只有一次问几个代号时给(几个代号共用两次读)。异常原样上抛。"""
    code = (code or "").upper()
    if not code:
        return []
    reads = reads or CommonReads(now)
    ids = _mapped_ids(reads.map_rows(sb), code)
    if not ids:
        return []
    return _in_use(ids, reads.recent(sb))


def ops_codes(sb, now: datetime | None = None) -> dict:
    """``GET /ops/codes`` 的回包 ``{recent_days, codes: [{code, projects, inactive}]}``: 面板给每个项目定「写作台代号」时
    拿来建议、给人挑。

    代号 = TV 项目 id(去首尾空白、大写)第一个「_」前面那段, 合 ``[A-Z0-9]{1,32}`` 才算(中文、带符号的、空的跳过), 一个代号
    一条, 按代号排。``projects`` 是 ops_projects 对这个代号会给的那几个项目的名字(同一个筛法 _mapped_ids + _in_use, 同样
    按名排、一个项目一条); ``inactive`` 是对上了、但不在 ``projects`` 里的项目个数(近 30 天没存过稿, 或者归档了)。只有
    不在写的项目的代号照样列出来(projects 为空), 面板好说「对上了, 但近 30 天没写稿, 交了不会整理」。

    不管多少个代号, 只读一次对照表、一次近 30 天存过稿的项目(没有代号就不读后一个)。异常原样上抛。记一行 INFO, 只有
    代号个数: 项目名、project_id 不进日志。回包里只有名字, 没有 project_id。"""
    map_rows = store.tv_project_map(sb)
    prefixes = {_tv_id(row).split("_", 1)[0] for row in map_rows}
    codes = sorted(c for c in prefixes if _CODE.fullmatch(c))
    recent = _recent_projects(sb, now) if codes else []
    out = []
    for code in codes:
        ids = _mapped_ids(map_rows, code)
        if not ids:                                     # 这个代号的行都没有写作台项目(库里 project_id 非空, 防一手)
            continue
        active = _in_use(ids, recent)
        out.append({"code": code, "projects": [p["name"] for p in active],
                    "inactive": len(ids - {p["id"] for p in active})})
    logger.info("ops codes codes=%d", len(out))
    return {"recent_days": RECENT_DAYS, "codes": out}


# ══════════════════════════════════════════════════════════════════════
# 存
# ══════════════════════════════════════════════════════════════════════

def _store_one(sb, proj: dict, chunks: list[str], direction: str, now: datetime | None, sleep) -> dict:
    """一个项目: 这一份的几段一次写进去(store.insert_context_batch), 要么全存下、要么一段都没存。
    ``{"name", "result", "version", "dropped"}``(没存上的多一句 ``message``)。缺表抛 NotReady。"""
    out = {"name": proj["name"], "result": "not_stored", "version": None, "dropped": 0}
    hints = priors.context_category_hint(proj["project"])
    receipt, why = None, None
    for attempt in (1, 2):
        try:
            receipt = store.insert_context_batch(sb, proj["id"], chunks, direction=direction, source="ops",
                                                 now=now, hints=hints)
            break
        except store.ContextBusy:
            if attempt == 1:
                sleep(BUSY_RETRY_SEC)
                continue
            why = BUSY_NOTE
        except store.ContextInputError as exc:
            why = str(exc)                              # 说给人听的那句, 没有资料原文
            break
        except Exception as exc:                        # noqa: BLE001
            if store.context_table_missing(exc):
                raise NotReady() from None
            logger.warning("ops context: a project was not stored (%s)", type(exc).__name__)
            why = FAILED_NOTE
            break
    if receipt is None:
        out["message"] = why or FAILED_NOTE
        return out
    out.update(result="duplicate" if receipt.get("duplicate") else "queued", version=receipt.get("version"),
               dropped=int(receipt.get("dropped") or 0))
    return out


def upload(sb, fields: dict, prepared: dict, *, now: datetime | None = None, sleep=time.sleep) -> dict:
    """存进每个对上的项目, 回 200 的回包 ``{status, chars, projects, message}``。缺表抛 NotReady; 读项目挂了原样上抛。
    记一行 INFO(只有代号、方向 / 知识、字数、项目个数、每个项目的结果)。"""
    code, chars = fields["code"], prepared["chars"]
    projects = ops_projects(sb, code, now)
    if not projects:
        logger.info("ops context code=%s kind=%s chars=%d projects=0 results=-", code, fields["kind"], chars)
        return {"status": "no_project", "chars": chars, "projects": [], "message": NO_PROJECT_MSG.format(code=code)}
    results = [_store_one(sb, p, prepared["chunks"], prepared["direction"], now, sleep) for p in projects]
    kinds = [r["result"] for r in results]
    logger.info("ops context code=%s kind=%s chars=%d projects=%d results=%s", code, fields["kind"], chars,
                len(results), ",".join(kinds))
    bad = kinds.count("not_stored")
    if bad:
        status, message = "partial", PARTIAL_MSG.format(ok=len(kinds) - bad, bad=bad)
    elif "queued" in kinds:
        status = "queued"
        message = QUEUED_MSG.format(n=len(kinds))
        if "duplicate" in kinds:
            message += QUEUED_SOME_DUP_TAIL.format(k=kinds.count("duplicate"))
    else:
        status, message = "duplicate", DUPLICATE_MSG
    dropped = [r["dropped"] for r in results if r["dropped"]]
    if dropped:
        message += DROPPED_TAIL.format(m=len(dropped), d=sum(dropped))
    return {"status": status, "chars": chars, "projects": results, "message": message}


# ══════════════════════════════════════════════════════════════════════
# GET: 每个项目现在的卡和最近几版
# ══════════════════════════════════════════════════════════════════════

_HISTORY_AT = {"ready": "ready_at", "retired": "retired_at"}
# 失败类别(三省六部写的 error_class)只回这个样子的(小写字母和下划线); 别的一律说 other。不带资料原文、不带厂商的话。
_ERROR_CLASS = re.compile(r"[a-z_]{1,40}")


def _error_class(row: dict | None) -> str:
    value = str((row or {}).get("error_class") or "")
    return value if _ERROR_CLASS.fullmatch(value) else "other"


def _card(sb, pid: str) -> dict:
    card = {"status": "none", "version": None, "at": None, "open": None, "show": "", "gaps": []}
    try:
        cur = store.current_context(sb, pid)
    except Exception as exc:                            # noqa: BLE001
        if store.context_table_missing(exc):
            return card                                 # 表还没建: 一版都没有
        logger.warning("ops context: card read failed (%s)", type(exc).__name__)
        card["status"] = "unavailable"
        return card
    try:
        state = core._ctx_state_of(cur, pid)            # 和简报、project_context 工具同一个口径: 出处要是资料原文
    except Exception as exc:                            # noqa: BLE001 — 理不清的行当这一版不合格
        logger.warning("ops context: card row unusable (%s)", type(exc).__name__)
        state = {"status": "invalid", "v": None, "card": None}
    if not state:
        return card
    opened = state.get("open")
    card.update(status=state.get("status") or "none", version=state.get("v"), at=state.get("ready_at"),
                open=opened if opened in store.CONTEXT_OPEN else None)
    # 2026-12-13 加(运营面板要说清楚为什么没整理成、等了多久): 失败的那一版的失败类别; 有整理好的、后面又有一版失败的,
    # 那一版的版本和类别; 攒着 / 整理中的那一版是哪一刻进来的。只有类别和时刻。
    failed_row, open_row = cur.get("failed"), cur.get("open")
    if card["status"] == "failed":
        card["error_class"] = _error_class(failed_row)
    elif card["status"] == "ready" and isinstance(failed_row, dict):
        card["newer_failed"] = {"version": failed_row.get("version"), "error_class": _error_class(failed_row)}
    if isinstance(open_row, dict) and card["open"]:
        card["open_at"] = open_row.get("created_at")
    body = state.get("card")
    if card["status"] == "ready" and isinstance(body, dict):
        shown = context.render(body, context.SHOW, version=state.get("v"), built_at=state.get("ready_at"))
        if shown:
            card["show"] = shown
            card["gaps"] = [g for g in (body.get("gaps") or []) if isinstance(g, str)]
        else:
            card["status"] = "invalid"
    return card


def _history(sb, pid: str) -> list[dict]:
    try:
        rows = store.list_contexts(sb, pid, limit=HISTORY_MAX)
    except Exception as exc:                            # noqa: BLE001
        if not store.context_table_missing(exc):
            logger.warning("ops context: history read failed (%s)", type(exc).__name__)
        return []
    out = []
    for r in rows[:HISTORY_MAX]:
        status = r.get("status")
        at = r.get(_HISTORY_AT.get(status, "updated_at")) or r.get("updated_at") or r.get("created_at")
        out.append({"version": r.get("version"), "status": status, "at": at})
    return out


def card_view(sb, code: str, now: datetime | None = None, *, reads: CommonReads | None = None) -> dict:
    """GET 的回包 ``{in_brief, projects: [{name, card, history}]}``。读项目挂了原样上抛; 每个项目的卡读挂了是 unavailable。
    ``reads`` 同 ops_projects。"""
    return {"in_brief": core.context_card_on(),
            "projects": [{"name": p["name"], "card": _card(sb, p["id"]), "history": _history(sb, p["id"])}
                         for p in ops_projects(sb, code, now, reads=reads)]}
