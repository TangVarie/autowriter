"""运营面板传文件 → 项目背景卡的资料(deskcore/opsdoc.py, deskcore/app.py 的 ``/ops/context``, docs/deskcore.md §3.55)。

钉住:
  · 鉴权: ``DESKCORE_OPS_TOKEN`` 没设 / 去掉首尾空白后不到 32 个字符 → 两个路由 404(和没有这条路由一样); 钥匙不对 → 401
    (一句中文, 不回显对方发来的); 对了才往下走; 这个路径上别的动词、带斜杠的路径照旧要写手钥匙;
  · 体积: 声明的、没声明边读边数的请求体超过 15 MB → 413; 文件 base64 解出来超过 10 MB → 413;
  · 校验: code / kind / day / note / filename / content_b64 逐项, 400 / 415 的回包;
  · 抽字: md / txt 的 utf-8、BOM、gb18030; docx 的段落和表格(一行的格子用「｜」连); pdf(pypdf, 每页之间空一行);
    扫描件样子的空 PDF、要密码的、坏的都当空 → 422 no_text; 超过 4 万字 → 422 too_long(带实际字数);
  · 代号 → 写作台项目: 等于 / 「代号_」开头 / 不分大小写; DEMO2 不被 DEMO 吃进去; 30 天没存过稿的、归档的不算;
  · 存: 一个项目一次请求的几段一次写进同一版(store.insert_context_batch), 要么全存下、要么一段都没存; 第一段带
    「【方向文件 …】」那一行; 方向文件带 note、知识文件不带(沿用上一版的方向); source 记 ops; 重复的不再整理; 挤掉的段数
    照回执报; 和上一版有几段一字不差时这一次的段一段不少; ContextBusy 等一秒再试一次; 缺表整个请求 503;
  · 日志: 文件名、note、正文、项目名一个字都不进日志; 运营面板这一路自己的日志里也没有 project_id;
  · GET: none / pending / building / ready(带 show、gaps、open)/ failed / invalid / unavailable; 最近几版最多 5 条;
    对不上 = []; in_brief 跟背景卡的开关;
  · 新加的文件里没有登记过的真品牌、没有 UUID 样子的串(仓库是公开的)。

全部是合成数据: 代号 DEMO / DEMO2, 写作台项目号 ``p-demo-…``, 「示例牌」是虚构的品牌。
"""
from __future__ import annotations

import base64
import io
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from deskcore import context, core, opsdoc, priors, store
from tests.fakes import FakeClient
from tests.test_project_context_card import card

REPO = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 12, 7, 0, tzinfo=timezone.utc)
DAY = "2026-12-12"
RECENT = (NOW - timedelta(days=3)).isoformat()
STALE = (NOW - timedelta(days=40)).isoformat()

P1, P2, P_STALE, P_ARCH, P_OTHER = "p-demo-1", "p-demo-2", "p-demo-stale", "p-demo-arch", "p-demo2-1"
NAMEMARK = "项目名标记NAMEMARK"
FILEMARK = "文件名标记FILEMARK"
NOTEMARK = "说明标记NOTEMARK"
BODYMARK = "正文标记BODYMARK"


def _project(pid, name, *, archived=False) -> dict:
    return {"id": pid, "name": name, "brand": "示例牌", "owner_id": "u-demo-1",
            "default_params": json.dumps({"archived": True}) if archived else "{}"}


def _client(ctx=None, cls=FakeClient) -> FakeClient:
    return cls(rows={
        "projects": [_project(P1, "示例项目B" + NAMEMARK), _project(P2, "示例项目A" + NAMEMARK),
                     _project(P_STALE, "示例项目丙"), _project(P_ARCH, "示例项目丁", archived=True),
                     _project(P_OTHER, "示例项目戊")],
        "batches": [{"id": "b-demo-1", "project_id": P1, "created_at": RECENT},
                    {"id": "b-demo-2", "project_id": P2, "created_at": RECENT},
                    {"id": "b-demo-3", "project_id": P_STALE, "created_at": STALE},
                    {"id": "b-demo-4", "project_id": P_ARCH, "created_at": RECENT},
                    {"id": "b-demo-5", "project_id": P_OTHER, "created_at": RECENT}],
        "tv_project_map": [
            {"tv_project_id": "DEMO", "project_id": P1, "ingest_target": True, "note": None},
            {"tv_project_id": " demo_phase2 ", "project_id": P2, "ingest_target": False, "note": None},
            {"tv_project_id": "DEMO_STALE", "project_id": P_STALE, "ingest_target": False, "note": None},
            {"tv_project_id": "DEMO_ARCH", "project_id": P_ARCH, "ingest_target": False, "note": None},
            {"tv_project_id": "DEMO2", "project_id": P_OTHER, "ingest_target": True, "note": None},
            {"tv_project_id": "DEMO2_PHASE2", "project_id": P_OTHER, "ingest_target": False, "note": None},
        ],
        "project_context": list(ctx or []),
    })


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _payload(**over) -> dict:
    base = {"code": "DEMO", "kind": "方向", "day": DAY, "note": "先讲适合谁", "filename": "周会纪要.md",
            "content_b64": _b64("这周定的方向：先讲清楚适合谁。".encode("utf-8"))}
    base.update(over)
    return base


def _rows(c, pid):
    return sorted((r for r in c.rows["project_context"] if r["project_id"] == pid), key=lambda r: r["version"])


def _fields(text: str, **over) -> dict:
    return opsdoc.parse_upload(_payload(content_b64=_b64(text.encode("utf-8")), **over))


def _upload(c, text: str, sleep=None, **over) -> dict:
    fields = _fields(text, **over)
    return opsdoc.upload(c, fields, opsdoc.prepare(fields), now=NOW, sleep=sleep or (lambda s: None))


def _long_text(n: int, mark: str = "") -> str:
    """n 个字左右的多行资料(每行一句, 有句号)。"""
    line = "这是一段示例资料，讲课程怎么排、适合谁。"
    out, size = [mark] if mark else [], len(mark)
    while size < n:
        out.append(line)
        size += len(line) + 1
    return "\n".join(out)[:n]


# ══════════════════════════════════════════════════════════════════════
# 校验
# ══════════════════════════════════════════════════════════════════════

def test_a_good_payload_parses_and_the_code_is_normalized():
    f = opsdoc.parse_upload(_payload(code=" ｄｅｍｏ ", note="  先讲\n适合谁  ", filename="C:\\docs\\周会纪要.MD"))
    assert f["code"] == "DEMO", "全角、空白、小写都认"
    assert f["note"] == "先讲 适合谁" and f["filename"] == "周会纪要.MD" and f["day"] == DAY
    assert f["data"] == "这周定的方向：先讲清楚适合谁。".encode("utf-8")
    assert opsdoc.parse_upload(_payload(filename="../a/b/plan.pdf"))["filename"] == "plan.pdf", "只留最后一段"
    assert opsdoc.parse_upload(_payload(kind="知识", note=None))["note"] == "", "知识文件可以不写 note"
    assert opsdoc.normalize_code("de mo 2") == "DEMO2"


@pytest.mark.parametrize("over, word", [
    ({"code": ""}, "code"), ({"code": "DEMO-1"}, "code"), ({"code": "示例"}, "code"), ({"code": "A" * 33}, "code"),
    ({"code": 12}, "code"), ({"code": None}, "code"),
    ({"kind": "其他"}, "kind"), ({"kind": None}, "kind"),
    ({"day": "2026-13-01"}, "day"), ({"day": "2026/12/12"}, "day"), ({"day": "20261212"}, "day"), ({"day": None}, "day"),
    ({"note": ""}, "note"), ({"note": "   "}, "note"), ({"note": None}, "note"), ({"note": ["x"]}, "note"),
    ({"note": "长" * 101}, "100"),
    ({"filename": None}, "filename"), ({"filename": "a/"}, "filename"), ({"filename": "长" * 118 + ".md"}, "120"),
    ({"content_b64": "不是base64!!"}, "base64"), ({"content_b64": None}, "content_b64"),
])
def test_bad_fields_are_a_400_that_names_the_field(over, word):
    with pytest.raises(opsdoc.OpsError) as e:
        opsdoc.parse_upload(_payload(**over))
    assert e.value.status == 400 and e.value.body["error"] == "bad_request"
    assert word in e.value.body["message"]


def test_note_is_optional_for_knowledge_but_capped():
    assert opsdoc.parse_upload(_payload(kind="知识", note="长" * 100))["note"] == "长" * 100
    with pytest.raises(opsdoc.OpsError) as e:
        opsdoc.parse_upload(_payload(kind="知识", note="长" * 101))
    assert e.value.status == 400


@pytest.mark.parametrize("name", ["纪要.doc", "纪要.xlsx", "纪要", "纪要.md.exe", "纪要.png"])
def test_other_file_types_are_a_415(name):
    with pytest.raises(opsdoc.OpsError) as e:
        opsdoc.parse_upload(_payload(filename=name))
    assert e.value.status == 415
    assert e.value.body == {"error": "bad_type", "message": "只收 PDF、Word（.docx）、MD、TXT；别的格式请另存成这几种再传"}


def test_a_decoded_file_over_10mb_is_a_413():
    for extra in (1, 3):                                # 1: 编码后的长度还在上限里, 解出来才知道; 3: 编码后就超了
        with pytest.raises(opsdoc.OpsError) as e:
            opsdoc.parse_upload(_payload(content_b64=_b64(b"a" * (opsdoc.FILE_MAX_BYTES + extra))))
        assert e.value.status == 413 and e.value.body["error"] == "too_large"
    assert len(opsdoc.parse_upload(_payload(content_b64=_b64(b"a" * opsdoc.FILE_MAX_BYTES)))["data"]) == \
        opsdoc.FILE_MAX_BYTES, "正好 10 MB 收"


# ══════════════════════════════════════════════════════════════════════
# 抽字
# ══════════════════════════════════════════════════════════════════════

def test_plain_text_utf8_bom_and_gb18030():
    text = "标题\n正文第一行"
    assert opsdoc.extract_text("a.md", text.encode("utf-8")) == text
    assert opsdoc.extract_text("a.md", b"\xef\xbb\xbf" + text.encode("utf-8")) == text, "去 BOM"
    assert opsdoc.extract_text("a.TXT", text.encode("gb18030")) == text, "utf-8 不行再 gb18030"
    assert opsdoc.extract_text("a.txt", b"") == ""


def test_text_is_normalized():
    raw = "  标题\r\n\r\n\r\n\r\n\r\n正文\x00第一行\x07\t缩进\r第二行\x1b\n\n\n\n尾  "
    assert opsdoc.extract_text("a.md", raw.encode("utf-8")) == "标题\n\n\n正文第一行\t缩进\n第二行\n\n\n尾"
    assert opsdoc.normalize_text("甲\n\n\n乙") == "甲\n\n\n乙", "两个空行不动"


def _docx_bytes() -> bytes:
    import docx

    d = docx.Document()
    d.add_paragraph("第一段" + BODYMARK)
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text, t.cell(0, 1).text = "甲", "乙"
    t.cell(1, 0).text, t.cell(1, 1).text = "丙", "丁"
    d.add_paragraph("表后一段")
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def test_docx_paragraphs_and_tables_in_document_order():
    assert opsdoc.extract_text("纪要.docx", _docx_bytes()) == f"第一段{BODYMARK}\n甲｜乙\n丙｜丁\n表后一段"


@pytest.mark.parametrize("name, data", [("坏的.docx", b"PK\x03\x04 not really a zip"), ("坏的.docx", "纯文字".encode()),
                                        ("坏的.pdf", b"%PDF-1.4 broken"), ("坏的.pdf", b"")])
def test_broken_files_read_as_empty(name, data):
    if name.endswith(".pdf"):
        pytest.importorskip("pypdf")
    assert opsdoc.extract_text(name, data) == ""


def _pdf_bytes(pages) -> bytes:
    """一份最小的、抽得出字的 PDF: ``pages`` 每页几行 ASCII 字(空列表 = 一页白纸, 像扫描件那样没有字)。"""
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    w = PdfWriter()
    for lines in pages:
        page = w.add_blank_page(612, 792)
        if not lines:
            continue
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): w._add_object(font)})})
        stream = DecodedStreamObject()
        stream.set_data(("BT /F1 12 Tf 14 TL 72 720 Td " + " ".join(f"({x}) Tj T*" for x in lines) + " ET").encode())
        page[NameObject("/Contents")] = w._add_object(stream)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def _encrypted(data: bytes, user: str) -> bytes:
    from pypdf import PdfReader, PdfWriter

    w = PdfWriter(clone_from=PdfReader(io.BytesIO(data)))
    w.encrypt(user, owner_password="demo-owner", algorithm="RC4-128")
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def test_pdf_pages_are_joined_with_a_blank_line():
    pytest.importorskip("pypdf")
    data = _pdf_bytes([["DEMO plan page one", "second line"], ["page two text"]])
    assert opsdoc.extract_text("plan.PDF", data) == "DEMO plan page one\nsecond line\n\npage two text"
    assert opsdoc.extract_text("plan.pdf", _encrypted(data, "")) == "DEMO plan page one\nsecond line\n\npage two text", \
        "只限制编辑、打印的(空的打开密码)照读"
    assert opsdoc.extract_text("plan.pdf", _encrypted(data, "demo-pass")) == "", "要打开密码的当空"


def test_a_scan_like_pdf_without_text_is_a_422_no_text():
    pytest.importorskip("pypdf")
    fields = opsdoc.parse_upload(_payload(filename="扫描件.pdf", content_b64=_b64(_pdf_bytes([[], []]))))
    with pytest.raises(opsdoc.OpsError) as e:
        opsdoc.prepare(fields)
    assert e.value.status == 422
    assert e.value.body == {"error": "no_text",
                            "message": "这个文件读不出字（多半是扫描件或图片），请上传 Word、MD，或者直接粘贴文字"}


def test_whitespace_only_text_is_a_422_no_text():
    with pytest.raises(opsdoc.OpsError) as e:
        opsdoc.prepare(_fields(" \n\t\x00 \n"))
    assert e.value.status == 422 and e.value.body["error"] == "no_text"


def test_over_forty_thousand_chars_is_a_422_too_long_with_the_count():
    text = _long_text(40001)
    with pytest.raises(opsdoc.OpsError) as e:
        opsdoc.prepare(_fields(text))
    assert e.value.status == 422
    assert e.value.body == {"error": "too_long", "chars": 40001, "message": "文件有 40001 字，后台一次最多收 4 万字，请删减后再传"}


def test_text_that_fits_but_not_with_the_head_line_is_also_a_422():
    """4 万字整、加上开头那行说明切成段以后一版放不下: 前面就拦, 不让每个项目各报一次 not_stored。"""
    with pytest.raises(opsdoc.OpsError) as e:
        opsdoc.prepare(_fields(_long_text(40000)))
    assert e.value.status == 422 and e.value.body["error"] == "too_long" and e.value.body["chars"] == 40000


def test_prepare_adds_the_head_line_and_the_direction_only_for_direction_files():
    p = opsdoc.prepare(_fields("正文", filename="纪要.md", note="先讲适合谁"))
    assert p == {"chars": 2, "chunks": [f"【方向文件 {DAY}｜纪要.md｜先讲适合谁】\n\n正文"], "direction": "先讲适合谁"}
    p = opsdoc.prepare(_fields("正文", kind="知识", note=""))
    assert p["chunks"] == [f"【知识文件 {DAY}｜周会纪要.md】\n\n正文"] and p["direction"] == "", "知识没写 note 就省掉最后一节"
    p = opsdoc.prepare(_fields("正文", kind="知识", note="产品资料"))
    assert p["chunks"] == [f"【知识文件 {DAY}｜周会纪要.md｜产品资料】\n\n正文"] and p["direction"] == ""


def test_long_text_is_cut_into_parts_within_the_store_limits():
    p = opsdoc.prepare(_fields(_long_text(30000)))
    assert len(p["chunks"]) == 3 and all(len(x) <= store.CONTEXT_PART_MAX_CHARS for x in p["chunks"])
    assert p["chunks"][0].startswith(f"【方向文件 {DAY}｜周会纪要.md｜先讲适合谁】\n\n")
    assert all(x.endswith("。") for x in p["chunks"][:-1]), "按行切, 不从半句切开(最后一段是资料自己的结尾)"


def test_the_cli_chunker_is_the_shared_one():
    from deskcore import cli

    text = _long_text(30000) + "\n" + "一" * 13000
    assert cli._context_chunks(text, store.CONTEXT_PART_MAX_CHARS) == store.context_chunks(text)
    assert store.context_chunks("一" * 7, 3) == ["一一一", "一一一", "一"], "没有句末标点的超长行照旧硬切"
    assert store.context_chunks("甲甲甲。乙乙乙乙乙", 6) == ["甲甲甲。", "乙乙乙乙乙"], "超长的一行在句末标点后面切"


# ══════════════════════════════════════════════════════════════════════
# 代号 → 写作台项目
# ══════════════════════════════════════════════════════════════════════

def test_code_maps_to_equal_or_prefixed_tv_projects_only():
    c = _client()
    got = opsdoc.ops_projects(c, "DEMO", NOW)
    assert [p["id"] for p in got] == [P2, P1], "等于 + 「代号_」开头(不分大小写、去空白), 按项目名排"
    assert all(p["project"]["id"] == p["id"] and p["name"] for p in got)
    assert [p["id"] for p in opsdoc.ops_projects(c, "DEMO2", NOW)] == [P_OTHER], "DEMO2 不被 DEMO 吃进去, 一个项目只算一次"
    assert opsdoc.ops_projects(c, "DEM", NOW) == [], "不是前缀匹配"
    assert opsdoc.ops_projects(c, "NOPE", NOW) == []


def test_stale_and_archived_projects_do_not_count():
    c = _client()
    ids = {p["id"] for p in opsdoc.ops_projects(c, "DEMO", NOW)}
    assert P_STALE not in ids and P_ARCH not in ids
    c.rows["batches"].append({"id": "b-demo-6", "project_id": P_STALE, "created_at": RECENT})
    assert P_STALE in {p["id"] for p in opsdoc.ops_projects(c, "DEMO", NOW)}, "最近存过稿就算"


def test_no_project_is_a_200_that_says_so():
    c = _client()
    out = _upload(c, "正文", code="NOPE")
    assert out == {"status": "no_project", "chars": 2, "projects": [],
                   "message": "写作台上代号 NOPE 近 30 天没有写过稿的项目，这次没整理（文件在运营面板上存着）；"
                              "写手在写作台写过一批以后，在这一行点「重新交给写作台」"}
    assert c.rows["project_context"] == []


# ══════════════════════════════════════════════════════════════════════
# 存
# ══════════════════════════════════════════════════════════════════════

def test_one_upload_is_one_version_per_project_with_every_part():
    c = _client()
    text = _long_text(20000, BODYMARK)
    out = _upload(c, text)
    assert out["status"] == "queued" and out["chars"] == len(text)
    assert out["projects"] == [{"name": "示例项目A" + NAMEMARK, "result": "queued", "version": 1, "dropped": 0},
                               {"name": "示例项目B" + NAMEMARK, "result": "queued", "version": 1, "dropped": 0}]
    assert out["message"] == "已交给后台：2 个写作台项目，几分钟后整理好（同一个项目一次上传整理一次）"
    for pid in (P1, P2):
        [row] = _rows(c, pid)
        assert row["status"] == "pending" and row["version"] == 1, "几段都并进同一版: 一次上传 = 一版 = 一次整理"
        assert len(row["parts"]) == 2 and {p["src"] for p in row["parts"]} == {"ops"}
        assert row["materials"].startswith(f"【方向文件 {DAY}｜周会纪要.md｜先讲适合谁】\n\n{BODYMARK}")
        assert row["direction"] == "先讲适合谁"
    assert {r["project_id"] for r in c.rows["project_context"]} == {P1, P2}, "代号对不上的项目一行不写"


def test_knowledge_files_carry_no_direction_and_the_store_keeps_the_last_one():
    c = _client()
    _upload(c, "第一份方向资料", note="先讲适合谁")
    for r in c.rows["project_context"]:
        r["status"] = "ready"
    out = _upload(c, "一份产品知识", kind="知识", note="")
    assert out["status"] == "queued"
    for pid in (P1, P2):
        new = _rows(c, pid)[-1]
        assert new["version"] == 2 and new["direction"] == "先讲适合谁", "知识文件不给方向: 沿用上一版的"
        assert new["materials"].endswith(f"【知识文件 {DAY}｜周会纪要.md】\n\n一份产品知识")
    calls = [x for x in c.calls if x["op"] == "update" and x["table"] == "project_context"]
    assert all("direction" not in x["payload"] for x in calls)


def test_the_same_file_again_is_a_duplicate():
    c = _client()
    _upload(c, _long_text(15000))
    before = [dict(r) for r in c.rows["project_context"]]
    out = _upload(c, _long_text(15000))
    assert out["status"] == "duplicate" and out["message"] == "这份文件之前传过，没有重复整理"
    assert [p["result"] for p in out["projects"]] == ["duplicate", "duplicate"]
    assert [p["version"] for p in out["projects"]] == [1, 1]
    assert c.rows["project_context"] == before, "一个字都不写"


def test_one_project_duplicate_and_one_new_is_queued_and_says_how_many_were_duplicates():
    c = _client()
    _upload(c, "同一份资料")
    c.rows["project_context"] = [r for r in c.rows["project_context"] if r["project_id"] != P2]
    out = _upload(c, "同一份资料")
    assert out["status"] == "queued" and [p["result"] for p in out["projects"]] == ["queued", "duplicate"]
    assert out["message"].endswith("；其中 1 个项目之前传过这份，没有重复整理")


def test_dropped_parts_add_up_per_project():
    c = _client()
    for i in range(3):                                  # P1 上一版: 三段各一万字, 整理好了
        store.insert_context_part(c, P1, _long_text(10000, f"旧资料{i}"), now=NOW - timedelta(days=1))
    for r in c.rows["project_context"]:
        r["status"] = "ready"
    out = _upload(c, _long_text(20000))
    by = {p["name"]: p for p in out["projects"]}
    assert by["示例项目B" + NAMEMARK]["dropped"] == 2 and by["示例项目B" + NAMEMARK]["version"] == 2, \
        "两段一次写进去, 要挤掉两段最早带过来的"
    assert by["示例项目A" + NAMEMARK]["dropped"] == 0
    assert out["message"].endswith("；其中 1 个项目一版放不下，挤掉了 2 段最早的资料（一版最多 4 段、4 万字）")
    row = _rows(c, P1)[-1]
    assert [p["carried"] for p in row["parts"]] == [True, False, False]


def _block(mark: str) -> str:
    """一行九千来字(切段时自成一段: 两行加起来超过一段的上限)。"""
    return _long_text(9000, mark).replace("\n", "")


@pytest.mark.parametrize("day2, tail, kept, dropped", [
    # 换了日子: 第一段的抬头变了(A′), B、C 和上一版一字不差 → 新的一版正好是这一次的 [A′, B, C, E], 挤掉 A 和 D
    ("2026-12-13", ["乙", "丙", "戊"], [], 2),
    # 同一天、同文件名、同说明、开头没改: 第一段 A 和上一版一字不差 → [D, A, B, X], 只挤掉 C
    (DAY, ["乙", "新"], ["丁"], 1),
])
def test_an_upload_sharing_parts_with_the_last_version_keeps_every_part_of_this_upload(day2, tail, kept, dropped):
    """一段一段存时, 和上一版一样的段当重复、在新开的一版里仍算带过来的, 同一次的后几段放不下就先把它挤掉
    (回包还写 queued)。现在一个项目一次写进去: 这一次的段一段不少。"""
    c = _client()
    _upload(c, "\n".join(_block(m) for m in ("甲", "乙", "丙", "丁")))
    for r in c.rows["project_context"]:
        assert len(r["parts"]) == 4
        r["status"] = "ready"
    fields = _fields("\n".join(_block(m) for m in ["甲"] + tail), day=day2)
    chunks = opsdoc.prepare(fields)["chunks"]
    assert len(chunks) == 1 + len(tail)
    out = opsdoc.upload(c, fields, opsdoc.prepare(fields), now=NOW, sleep=lambda s: None)
    assert out["status"] == "queued"
    assert [(p["result"], p["version"], p["dropped"]) for p in out["projects"]] == [("queued", 2, dropped)] * 2
    for pid in (P1, P2):
        old, new = _rows(c, pid)
        assert [p["sha"] for p in new["parts"] if not p["carried"]] == [store._sha256(x) for x in chunks], \
            "这一次的段一段不少、都算这一次的, 顺序照原样"
        assert [t for m, t in store._context_parts(new) if m["carried"]] == [_block(m) for m in kept], \
            "带过来的只剩上一版里和这一次不重样、放得下的"
        assert [p["carried"] for p in new["parts"]] == [True] * len(kept) + [False] * len(chunks)


def test_context_busy_is_retried_once_after_a_second(monkeypatch):
    c = _client()
    real, seen, slept = store.insert_context_batch, [], []

    def flaky(sb, pid, texts, **kw):
        seen.append(pid)
        if pid == P1 and seen.count(P1) == 1:
            raise store.ContextBusy("撞上了")
        return real(sb, pid, texts, **kw)

    monkeypatch.setattr(store, "insert_context_batch", flaky)
    out = _upload(c, "正文", sleep=slept.append)
    assert slept == [1.0] and out["status"] == "queued"
    assert [p["result"] for p in out["projects"]] == ["queued", "queued"]


def test_context_busy_twice_is_not_stored_and_the_request_is_partial(monkeypatch):
    c = _client()
    real, slept = store.insert_context_batch, []

    def busy_for_p1(sb, pid, texts, **kw):
        if pid == P1:
            raise store.ContextBusy("撞上了")
        return real(sb, pid, texts, **kw)

    monkeypatch.setattr(store, "insert_context_batch", busy_for_p1)
    out = _upload(c, "正文", sleep=slept.append)
    assert slept == [1.0], "只再试一次"
    assert out["status"] == "partial"
    assert out["projects"][1] == {"name": "示例项目B" + NAMEMARK, "result": "not_stored", "version": None, "dropped": 0,
                                  "message": opsdoc.BUSY_NOTE}
    assert out["message"] == "1 个写作台项目交给了后台，1 个没存上（原因看各项目的说明），过几分钟重新上传一次"
    assert _rows(c, P1) == [] and len(_rows(c, P2)) == 1


def test_input_errors_and_other_failures_are_not_stored_for_that_project(monkeypatch, caplog):
    c = _client()
    seen = []

    def refused(sb, pid, texts, **kw):
        seen.append((pid, len(texts)))
        if pid == P2:
            raise store.ContextInputError("这一版的资料放不下了(示例)")
        raise RuntimeError("connection reset " + BODYMARK)

    monkeypatch.setattr(store, "insert_context_batch", refused)
    caplog.set_level(logging.DEBUG)
    out = _upload(c, _long_text(20000))
    assert seen == [(P2, 2), (P1, 2)], "一个项目只调一次, 这一份的两段一起交"
    p2, p1 = out["projects"]
    assert p2 == {"name": "示例项目A" + NAMEMARK, "result": "not_stored", "version": None, "dropped": 0,
                  "message": "这一版的资料放不下了(示例)"}, "整份没存上: 就那句话, 不再说前几段存下了"
    assert p1["result"] == "not_stored" and p1["message"] == opsdoc.FAILED_NOTE
    assert out["status"] == "partial"
    assert c.rows["project_context"] == [], "要么全存下、要么一段都没存"
    assert "RuntimeError" in caplog.text and BODYMARK not in caplog.text, "别的异常只记类型"


class _NoTable(FakeClient):
    def _execute(self, q):
        if q.table_name == "project_context":
            raise RuntimeError("PGRST205 Could not find the table 'autowriter.project_context' in the schema cache")
        return super()._execute(q)


def test_a_missing_table_fails_the_whole_request():
    with pytest.raises(opsdoc.NotReady):
        _upload(_client(cls=_NoTable), "正文")


def test_logs_carry_no_file_name_note_text_or_project_name(caplog):
    caplog.set_level(logging.DEBUG)
    c = _client()
    _upload(c, _long_text(15000, BODYMARK), filename=FILEMARK + ".md", note=NOTEMARK)
    _upload(c, _long_text(15000, BODYMARK), filename=FILEMARK + ".md", note=NOTEMARK)     # 重复的那一路也看
    _upload(c, BODYMARK, code="NOPE", filename=FILEMARK + ".md", note=NOTEMARK)
    text = caplog.text
    for mark in (FILEMARK, NOTEMARK, BODYMARK, NAMEMARK, "示例项目"):
        assert mark not in text
    lines = [r.getMessage() for r in caplog.records if r.name == "deskcore.opsdoc"]
    assert f"ops context code=DEMO kind=方向 chars={len(_long_text(15000, BODYMARK))} projects=2 results=queued,queued" \
        in lines
    assert f"ops context code=NOPE kind=方向 chars={len(BODYMARK)} projects=0 results=-" in lines
    # 运营面板这一路自己记的日志里没有 project_id。背景卡的存法(store.insert_context_batch)那一行照背景卡存法一贯的写法
    # 记 project_id(CLI、project_context 工具存资料时 store.insert_context_part 也是这样记), 不在这一路改。
    own = [r.getMessage() for r in caplog.records if r.name in ("deskcore", "deskcore.opsdoc")]
    assert own and not any(pid in m for m in own for pid in (P1, P2, P_OTHER))


# ══════════════════════════════════════════════════════════════════════
# GET: 每个项目现在的卡
# ══════════════════════════════════════════════════════════════════════

def _materials_for(c) -> str:
    quotes = [f["quote"] for f in (c or {}).get("facts") or []]
    return "示例牌的资料。\n" + "\n".join(quotes)


def _ctx(pid, version, status, c=None, **kw) -> dict:
    at = f"2026-12-{version:02d}T07:00:00+00:00"
    return {"id": f"ctx-{pid}-{version}", "project_id": pid, "version": version, "status": status, "card": c,
            "error_class": None, "attempts": 0, "direction": "", "parts": [], "created_at": at,
            "updated_at": f"2026-12-{version:02d}T08:00:00+00:00",
            "ready_at": f"2026-12-{version:02d}T09:00:00+00:00" if status in ("ready", "retired") else None,
            "retired_at": f"2026-12-{version:02d}T10:00:00+00:00" if status == "retired" else None,
            "materials": kw.pop("materials", _materials_for(c)), **kw}


def _view(c, code="DEMO") -> dict:
    out = opsdoc.card_view(c, code, NOW)
    return {p["name"]: p for p in out["projects"]} | {"_in_brief": out["in_brief"]}


def test_no_version_yet_is_none():
    v = _view(_client())
    assert v["示例项目B" + NAMEMARK]["card"] == {"status": "none", "version": None, "at": None, "open": None, "show": "",
                                               "gaps": []}
    assert v["示例项目B" + NAMEMARK]["history"] == []


@pytest.mark.parametrize("status", ["pending", "building"])
def test_an_open_version_without_a_ready_card(status):
    v = _view(_client([_ctx(P1, 1, status)]))
    got = v["示例项目B" + NAMEMARK]["card"]
    assert got["status"] == status and got["open"] == status and got["show"] == "" and got["gaps"] == []
    assert v["示例项目A" + NAMEMARK]["card"]["status"] == "none"


def test_a_ready_card_comes_with_show_gaps_and_the_open_version():
    c = _client([_ctx(P1, 1, "ready", card()), _ctx(P1, 2, "pending")])
    got = _view(c)["示例项目B" + NAMEMARK]["card"]
    want = context.render(card(), context.SHOW, version=1, built_at="2026-12-01T09:00:00+00:00")
    assert want and got == {"status": "ready", "version": 1, "at": "2026-12-01T09:00:00+00:00", "open": "pending",
                            "show": want, "gaps": ["价格", "老师的资历"], "open_at": "2026-12-02T07:00:00+00:00"}
    assert "示例牌的资料" not in json.dumps(_view(c), ensure_ascii=False), "资料原文不进回包"


def test_reads_are_live_not_the_ten_minute_memo(monkeypatch):
    monkeypatch.setattr(core, "_ctx_memo", {P1: (1e18, {"status": "ready", "v": 9, "card": card()})})
    assert _view(_client([_ctx(P1, 1, "pending")]))["示例项目B" + NAMEMARK]["card"]["status"] == "pending"


def test_a_failed_version_and_an_invalid_card():
    c = _client([_ctx(P1, 1, "failed", error_class="budget"),
                 _ctx(P2, 1, "ready", card(), materials="资料里没有卡上的出处")])
    v = _view(c)
    assert v["示例项目B" + NAMEMARK]["card"]["status"] == "failed"
    bad = v["示例项目A" + NAMEMARK]["card"]
    assert bad["status"] == "invalid" and bad["show"] == "" and bad["gaps"] == [] and bad["version"] == 1


def test_a_failed_version_says_why_with_the_class_only():
    """2026-12-13：运营面板要说清楚为什么没整理成（资料太长 / 账户问题 / 模型忙），不再一律叫人重新交。"""
    c = _client([_ctx(P1, 1, "failed", error_class="budget"),
                 _ctx(P2, 1, "failed", error_class="厂商说：余额不足 balance")])
    v = _view(c)
    assert v["示例项目B" + NAMEMARK]["card"]["error_class"] == "budget"
    assert v["示例项目A" + NAMEMARK]["card"]["error_class"] == "other", "不是固定样子的类别一律 other，不回原话"
    assert "余额不足" not in json.dumps(_view(c), ensure_ascii=False)


def test_a_ready_card_with_a_newer_failed_version_says_so():
    c = _client([_ctx(P1, 1, "ready", card()), _ctx(P1, 2, "failed", error_class="timeout")])
    got = _view(c)["示例项目B" + NAMEMARK]["card"]
    assert got["status"] == "ready" and got["newer_failed"] == {"version": 2, "error_class": "timeout"}
    assert "open_at" not in got and "error_class" not in got
    older = _client([_ctx(P1, 1, "failed", error_class="timeout"), _ctx(P1, 2, "ready", card())])
    assert "newer_failed" not in _view(older)["示例项目B" + NAMEMARK]["card"], "比整理好的旧的失败不算"


def test_an_open_version_says_when_it_came_in():
    got = _view(_client([_ctx(P1, 3, "building")]))["示例项目B" + NAMEMARK]["card"]
    assert (got["status"], got["open"], got["open_at"]) == ("building", "building", "2026-12-03T07:00:00+00:00")


def test_a_failed_read_is_unavailable_and_a_missing_table_is_none():
    class Flaky(FakeClient):
        def _execute(self, q):
            if q.table_name == "project_context":
                raise RuntimeError("timeout")
            return super()._execute(q)

    v = _view(_client(cls=Flaky))
    assert v["示例项目B" + NAMEMARK]["card"]["status"] == "unavailable" and v["示例项目B" + NAMEMARK]["history"] == []
    v = _view(_client(cls=_NoTable))
    assert v["示例项目B" + NAMEMARK]["card"]["status"] == "none"


def test_history_is_the_newest_five_with_the_right_moment():
    rows = [_ctx(P1, i, "retired", card()) for i in range(1, 5)] + [_ctx(P1, 5, "ready", card()),
                                                                    _ctx(P1, 6, "failed"), _ctx(P1, 7, "pending")]
    hist = _view(_client(rows))["示例项目B" + NAMEMARK]["history"]
    assert [h["version"] for h in hist] == [7, 6, 5, 4, 3]
    assert hist[0] == {"version": 7, "status": "pending", "at": "2026-12-07T08:00:00+00:00"}
    assert hist[2] == {"version": 5, "status": "ready", "at": "2026-12-05T09:00:00+00:00"}
    assert hist[3] == {"version": 4, "status": "retired", "at": "2026-12-04T10:00:00+00:00"}


def test_no_match_is_an_empty_list_and_in_brief_follows_the_switch(monkeypatch):
    monkeypatch.setenv(core.CONTEXT_CARD_ENV, "1")
    out = opsdoc.card_view(_client(), "NOPE", NOW)
    assert out == {"in_brief": True, "projects": []}
    monkeypatch.setenv(core.CONTEXT_CARD_ENV, "0")
    assert opsdoc.card_view(_client(), "NOPE", NOW)["in_brief"] is False
    monkeypatch.delenv(core.CONTEXT_CARD_ENV)
    assert opsdoc.card_view(_client(), "DEMO", NOW)["in_brief"] is False, "默认关"


# ══════════════════════════════════════════════════════════════════════
# HTTP: 鉴权、体积、回包
# ══════════════════════════════════════════════════════════════════════

TOKEN = "demo-ops-token-" + "x" * 30
KEYS = '{"k-demo-writer": {"user_id": "u-demo-1", "name": "示例写手"}}'
OPS = {"Authorization": "Bearer " + TOKEN}


@pytest.fixture()
def http(monkeypatch):
    testclient = pytest.importorskip("fastapi.testclient")
    import deskcore.app as A

    state = {"client": _client()}
    monkeypatch.setenv("DESKCORE_KEYS", KEYS)
    monkeypatch.setenv(opsdoc.OPS_TOKEN_ENV, TOKEN)
    monkeypatch.setattr(A, "_view_client", lambda: state["client"])

    def _no_db():                                       # /health 那一步库探测不出网: 直接当连不上
        raise RuntimeError("no database in tests")

    monkeypatch.setattr(A, "_health_probe_client", _no_db)
    real_upload = opsdoc.upload
    monkeypatch.setattr(opsdoc, "upload", lambda sb, f, p, **kw: real_upload(sb, f, p, now=NOW, sleep=lambda s: None))
    real_view = opsdoc.card_view
    monkeypatch.setattr(opsdoc, "card_view", lambda sb, code, now=None, **kw: real_view(sb, code, NOW, **kw))
    return testclient.TestClient(A.app, raise_server_exceptions=False), state


@pytest.mark.parametrize("value", [None, "", "short-token", " " + "y" * 31 + "  "])
def test_routes_are_404_until_a_long_enough_token_is_set(http, monkeypatch, value):
    tc, _ = http
    if value is None:
        monkeypatch.delenv(opsdoc.OPS_TOKEN_ENV)
    else:
        monkeypatch.setenv(opsdoc.OPS_TOKEN_ENV, value)
    for r in (tc.get("/ops/context?code=DEMO", headers=OPS), tc.post("/ops/context", json=_payload(), headers=OPS)):
        assert r.status_code == 404 and r.json() == {"detail": "Not Found"}
    assert tc.get("/health").json()["config"]["ops_context"] == {"configured": False, "in_brief": False}


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong-" + "z" * 40},
                                     {"Authorization": "Basic " + TOKEN}, {"Authorization": TOKEN},
                                     {"Authorization": "Bearer k-demo-writer"}])
def test_a_wrong_token_is_a_401_that_echoes_nothing(http, headers):
    tc, state = http
    for r in (tc.get("/ops/context?code=DEMO", headers=headers),
              tc.post("/ops/context", json=_payload(), headers=headers)):
        assert r.status_code == 401
        assert set(r.json()) == {"detail"} and "DESKCORE_OPS_TOKEN" in r.json()["detail"]
        assert "z" * 10 not in r.text and TOKEN not in r.text
    assert state["client"].rows["project_context"] == []


def test_the_right_token_passes_and_the_token_may_have_padding(http, monkeypatch):
    tc, state = http
    monkeypatch.setenv(opsdoc.OPS_TOKEN_ENV, "  " + TOKEN + "\n")
    r = tc.post("/ops/context", json=_payload(), headers=OPS)
    assert r.status_code == 200 and r.json()["status"] == "queued"
    assert [p["result"] for p in r.json()["projects"]] == ["queued", "queued"]
    r = tc.get("/ops/context", params={"code": " demo "}, headers=OPS)
    assert r.status_code == 200 and [p["card"]["status"] for p in r.json()["projects"]] == ["pending", "pending"]
    assert tc.get("/health").json()["config"]["ops_context"] == {"configured": True, "in_brief": False}
    monkeypatch.setenv(core.CONTEXT_CARD_ENV, "1")
    assert tc.get("/health").json()["config"]["ops_context"] == {"configured": True, "in_brief": True}
    assert TOKEN not in tc.get("/health").text


def test_other_verbs_and_paths_still_need_a_writer_key(http):
    tc, _ = http
    for method in ("PUT", "DELETE", "PATCH"):
        r = tc.request(method, "/ops/context", headers=OPS)
        assert r.status_code == 401 and "reason" in r.json(), "写手钥匙那一层拒的(带 reason)"
        r = tc.request(method, "/ops/context", headers={"Authorization": "Bearer k-demo-writer"})
        assert r.status_code == 405
    r = tc.get("/ops/context/?code=DEMO", headers=OPS)
    assert r.status_code == 401 and "reason" in r.json(), "带斜杠的路径不放过"
    r = tc.get("/ops?code=DEMO", headers=OPS)
    assert r.status_code == 401 and "reason" in r.json()


def test_a_body_over_15mb_is_a_413(http):
    tc, state = http
    big = b"{" + b" " * opsdoc.BODY_MAX_BYTES + b"}"
    r = tc.post("/ops/context", content=big, headers={**OPS, "Content-Type": "application/json"})
    assert r.status_code == 413 and r.json()["error"] == "too_large"

    def chunks():                                       # 没有 Content-Length(分块传): 边读边数
        for _ in range(16):
            yield b" " * (1024 * 1024)

    r = tc.post("/ops/context", content=chunks(), headers={**OPS, "Content-Type": "application/json"})
    assert r.status_code == 413 and r.json()["error"] == "too_large"
    assert state["client"].rows["project_context"] == []


def test_a_decoded_file_over_10mb_is_a_413_over_http(http):
    tc, _ = http
    r = tc.post("/ops/context", json=_payload(content_b64=_b64(b"a" * (opsdoc.FILE_MAX_BYTES + 1))), headers=OPS)
    assert r.status_code == 413 and r.json()["error"] == "too_large"


@pytest.mark.parametrize("body, status, error", [
    (b"not json", 400, "bad_request"), (b"[1, 2]", 400, "bad_request"),
    (json.dumps(_payload(kind="其他")).encode(), 400, "bad_request"),
    (json.dumps(_payload(filename="纪要.doc")).encode(), 415, "bad_type"),
    (json.dumps(_payload(content_b64=_b64(b"   "))).encode(), 422, "no_text"),
    (json.dumps(_payload(content_b64=_b64(_long_text(40001).encode()))).encode(), 422, "too_long"),
])
def test_refusals_over_http(http, body, status, error):
    tc, state = http
    r = tc.post("/ops/context", content=body, headers={**OPS, "Content-Type": "application/json"})
    assert r.status_code == status and r.json()["error"] == error and r.json()["message"]
    assert state["client"].rows["project_context"] == []


def test_get_with_a_bad_code_is_a_400(http):
    tc, _ = http
    for q in ("", "?code=", "?code=DEMO-1", "?code=" + "A" * 33):
        r = tc.get("/ops/context" + q, headers=OPS)
        assert r.status_code == 400 and r.json()["error"] == "bad_request"


def test_a_missing_table_is_a_503_not_ready_and_a_dead_db_is_a_503(http, monkeypatch):
    tc, state = http
    state["client"] = _client(cls=_NoTable)
    r = tc.post("/ops/context", json=_payload(), headers=OPS)
    assert r.status_code == 503 and r.json() == {"error": "not_ready", "message": "写作台的背景卡表还没建，找工程"}
    import deskcore.app as A

    def boom():
        raise RuntimeError("no service role " + BODYMARK)

    monkeypatch.setattr(A, "_view_client", boom)
    for r in (tc.post("/ops/context", json=_payload(), headers=OPS), tc.get("/ops/context?code=DEMO", headers=OPS)):
        assert r.status_code == 503 and r.json()["error"] == "unavailable" and BODYMARK not in r.text


def test_http_logs_carry_nothing_from_the_file(http, caplog):
    tc, _ = http
    caplog.set_level(logging.DEBUG)
    tc.post("/ops/context", json=_payload(filename=FILEMARK + ".md", note=NOTEMARK,
                                          content_b64=_b64(BODYMARK.encode())), headers=OPS)
    tc.post("/ops/context", json=_payload(filename=FILEMARK + ".doc", note=NOTEMARK), headers=OPS)
    tc.get("/ops/context?code=DEMO", headers=OPS)
    tc.get("/ops/context?code=DEMO", headers={"Authorization": "Bearer " + "q" * 40})
    for mark in (FILEMARK, NOTEMARK, BODYMARK, NAMEMARK, TOKEN, "q" * 40):
        assert mark not in caplog.text


# ══════════════════════════════════════════════════════════════════════
# 公开仓: 新加的文件里没有真品牌、没有 UUID 样子的串
# ══════════════════════════════════════════════════════════════════════

NEW_FILES = ("deskcore/opsdoc.py", "tests/test_ops_context.py", "tests/test_comments_for_card.py",
             "tests/test_project_context_batch.py", "tests/test_ops_codes_extract.py",
             "tests/test_ops_context_batch.py")
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


@pytest.mark.parametrize("rel", NEW_FILES)
def test_new_files_carry_no_registered_brand_and_no_uuid(rel):
    text = (REPO / rel).read_text(encoding="utf-8")
    low = text.lower()
    assert not [b for b in priors.registered_brands() if b and b in low], f"{rel} 里出现了登记过的真品牌"
    assert not _UUID.search(text), f"{rel} 里有 UUID 样子的串"
