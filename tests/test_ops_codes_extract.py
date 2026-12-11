"""运营面板选写作台代号、请写作台读文件的字(deskcore/opsdoc.py 的 ``ops_codes`` / ``extract``, deskcore/app.py 的
``GET /ops/codes``、``POST /ops/extract``, docs/deskcore.md §3.55)。

钉住:
  · ``/ops/codes``: 鉴权和 ``/ops/context`` 一样(没设钥匙 404、钥匙不对 401); 代号 = tv_project_id 第一个「_」前面那段
    (去首尾空白、大写), 不合 ``[A-Z0-9]{1,32}`` 的(中文、符号、空的、太长的)跳过; 一个代号一条, 按代号排; ``projects``
    就是 ``ops_projects`` 对这个代号会给的那几个项目名(近 30 天存过稿、没归档), ``inactive`` 是对上了但不算在写的项目个数,
    只有不在写的项目的代号照样列出来; 一次请求只读一次对照表、一次近 30 天存过稿的项目; 读挂了 503, 回包和日志里没有异常
    原文; 日志只有代号个数, 没有项目名、项目号;
  · ``/ops/extract``: 鉴权同上; md / txt / docx 抽字; 文件名、扩展名、base64、10 MB 的拒法和 ``parse_upload`` 一字不差;
    空的 422 no_text; 超过 4 万字只回前 4 万字、``truncated``、``chars`` 是全文字数; 一次都不碰库; 日志只有字数和截没截;
  · 写手钥匙那一层只放这四个(动词, 路径): 这几个路径上别的动词、带斜杠的、``/ops`` 照旧要写手钥匙。

全部是合成数据, 夹具和标记沿用 tests/test_ops_context.py(代号 DEMO / DEMO2 / DEMO3 / ADEMO, 「示例项目…」)。
"""
from __future__ import annotations

import json
import logging

import pytest

from deskcore import opsdoc, store
from tests.test_ops_context import (BODYMARK, FILEMARK, NAMEMARK, NOW, OPS, P1, P2, P_ARCH, P_OTHER, P_STALE, TOKEN,
                                    _b64, _client, _docx_bytes, _long_text, _payload)
from tests.test_ops_context import http  # noqa: F401 — 夹具, 和 /ops/context 的 HTTP 用例共用一份

A_NAME, B_NAME, OTHER_NAME = "示例项目A" + NAMEMARK, "示例项目B" + NAMEMARK, "示例项目戊"


def _codes_client():
    """test_ops_context 那份假库, 对照表里再加几行: 小写的、只有不在写的项目的、前缀是中文 / 符号 / 空的 / 太长的。"""
    c = _client()
    c.rows["tv_project_map"] += [
        {"tv_project_id": "demo3_phase1", "project_id": P_STALE, "ingest_target": False, "note": None},
        {"tv_project_id": "ademo_x", "project_id": P2, "ingest_target": False, "note": None},
        {"tv_project_id": "示例_一期", "project_id": P1, "ingest_target": False, "note": None},
        {"tv_project_id": "示例项目", "project_id": P1, "ingest_target": False, "note": None},
        {"tv_project_id": "DEMO-3_phase1", "project_id": P1, "ingest_target": False, "note": None},
        {"tv_project_id": "DE MO_phase1", "project_id": P1, "ingest_target": False, "note": None},
        {"tv_project_id": "_DEMO", "project_id": P1, "ingest_target": False, "note": None},
        {"tv_project_id": "A" * 33 + "_phase1", "project_id": P1, "ingest_target": False, "note": None},
    ]
    return c


EXPECTED_CODES = [
    {"code": "ADEMO", "projects": [A_NAME], "inactive": 0},
    {"code": "DEMO", "projects": [A_NAME, B_NAME], "inactive": 2},     # P_STALE 30 天没存过稿, P_ARCH 归档了
    {"code": "DEMO2", "projects": [OTHER_NAME], "inactive": 0},        # DEMO2 和 DEMO2_PHASE2 是同一个项目, 只算一次
    {"code": "DEMO3", "projects": [], "inactive": 1},                  # 对上了, 但近 30 天没写稿
]


# ══════════════════════════════════════════════════════════════════════
# ops_codes
# ══════════════════════════════════════════════════════════════════════

def test_codes_are_the_prefix_before_the_first_underscore_one_entry_each_sorted():
    out = opsdoc.ops_codes(_codes_client(), NOW)
    assert out == {"recent_days": 30, "codes": EXPECTED_CODES}


def test_each_code_lists_exactly_what_ops_projects_gives():
    c = _codes_client()
    for entry in opsdoc.ops_codes(c, NOW)["codes"]:
        assert entry["projects"] == [p["name"] for p in opsdoc.ops_projects(c, entry["code"], NOW)], entry["code"]


def test_a_project_written_again_moves_from_inactive_to_projects():
    c = _codes_client()
    c.rows["batches"].append({"id": "b-demo-6", "project_id": P_STALE, "created_at": (NOW).isoformat()})
    got = {e["code"]: e for e in opsdoc.ops_codes(c, NOW)["codes"]}
    assert got["DEMO3"] == {"code": "DEMO3", "projects": ["示例项目丙"], "inactive": 0}
    assert got["DEMO"] == {"code": "DEMO", "projects": [A_NAME, B_NAME, "示例项目丙"], "inactive": 1}, "归档的那个还是不算"


def test_two_projects_with_the_same_name_are_both_listed():
    c = _codes_client()
    c.rows["projects"].append({"id": "p-demo-3", "name": A_NAME, "brand": "示例牌", "owner_id": "u-demo-1",
                               "default_params": "{}"})
    c.rows["batches"].append({"id": "b-demo-7", "project_id": "p-demo-3", "created_at": NOW.isoformat()})
    c.rows["tv_project_map"].append({"tv_project_id": "DEMO_PHASE3", "project_id": "p-demo-3",
                                     "ingest_target": False, "note": None})
    got = {e["code"]: e for e in opsdoc.ops_codes(c, NOW)["codes"]}
    assert got["DEMO"]["projects"] == [A_NAME, A_NAME, B_NAME] and got["DEMO"]["inactive"] == 2


def test_one_map_read_and_one_recent_read_whatever_the_number_of_codes(monkeypatch):
    c = _codes_client()
    seen = {"map": 0, "recent": 0}
    real_map, real_recent = store.tv_project_map, store.projects_written_since

    def counted_map(sb):
        seen["map"] += 1
        return real_map(sb)

    def counted_recent(sb, since):
        seen["recent"] += 1
        return real_recent(sb, since)

    monkeypatch.setattr(store, "tv_project_map", counted_map)
    monkeypatch.setattr(store, "projects_written_since", counted_recent)
    assert len(opsdoc.ops_codes(c, NOW)["codes"]) == 4
    assert seen == {"map": 1, "recent": 1}
    assert [q["table"] for q in c.calls].count("tv_project_map") == 1


def test_an_empty_map_is_no_codes_and_no_recent_read(monkeypatch):
    c = _codes_client()
    c.rows["tv_project_map"] = [{"tv_project_id": "示例_一期", "project_id": P1, "ingest_target": False, "note": None}]
    monkeypatch.setattr(store, "projects_written_since", lambda sb, since: pytest.fail("没有代号不必读近 30 天的项目"))
    assert opsdoc.ops_codes(c, NOW) == {"recent_days": 30, "codes": []}


def test_codes_log_one_line_with_the_count_only(caplog):
    caplog.set_level(logging.DEBUG)
    opsdoc.ops_codes(_codes_client(), NOW)
    lines = [r.getMessage() for r in caplog.records if r.name == "deskcore.opsdoc"]
    assert lines == ["ops codes codes=4"]
    for mark in (NAMEMARK, "示例项目", P1, P2, P_STALE, P_ARCH, P_OTHER):
        assert mark not in caplog.text


def test_a_store_failure_propagates_from_ops_codes(monkeypatch):
    def boom(sb):
        raise RuntimeError("store down")

    monkeypatch.setattr(store, "tv_project_map", boom)
    with pytest.raises(RuntimeError):
        opsdoc.ops_codes(_codes_client(), NOW)


# ══════════════════════════════════════════════════════════════════════
# extract
# ══════════════════════════════════════════════════════════════════════

def _file(filename="纪要.md", data=b"", **over) -> dict:
    body = {"filename": filename, "content_b64": _b64(data)}
    body.update(over)
    return body


def test_extract_reads_md_and_txt():
    assert opsdoc.extract(_file("纪要.md", "标题\r\n正文".encode("utf-8"))) == \
        {"chars": 5, "text": "标题\n正文", "truncated": False}
    assert opsdoc.extract(_file("C:\\docs\\纪要.TXT", "标题\n正文".encode("gb18030")))["text"] == "标题\n正文"


def test_extract_reads_docx():
    text = f"第一段{BODYMARK}\n甲｜乙\n丙｜丁\n表后一段"
    assert opsdoc.extract(_file("纪要.docx", _docx_bytes())) == {"chars": len(text), "text": text, "truncated": False}


def test_extract_cuts_at_forty_thousand_chars_and_reports_the_full_length():
    full = _long_text(40000)
    assert opsdoc.extract(_file("a.md", full.encode("utf-8"))) == {"chars": 40000, "text": full, "truncated": False}
    longer = _long_text(52345)
    out = opsdoc.extract(_file("a.md", longer.encode("utf-8")))
    assert out == {"chars": 52345, "text": longer[:opsdoc.TEXT_MAX_CHARS], "truncated": True}


def test_extract_with_no_text_is_a_422_no_text():
    for data in (b"", b"   \n\t ", b"\x00\x01"):
        with pytest.raises(opsdoc.OpsError) as e:
            opsdoc.extract(_file("a.txt", data))
        assert e.value.status == 422 and e.value.body == {"error": "no_text", "message": opsdoc.NO_TEXT_MSG}


@pytest.mark.parametrize("over", [
    {"filename": None}, {"filename": 12}, {"filename": "a/"}, {"filename": "   "}, {"filename": "长" * 118 + ".md"},
    {"filename": "纪要.doc"}, {"filename": "纪要"}, {"filename": "纪要.md.exe"},
    {"content_b64": None}, {"content_b64": "不是base64!!"}, {"content_b64": "YQ"},
    {"content_b64": _b64(b"a" * (opsdoc.FILE_MAX_BYTES + 1))},
])
def test_extract_refuses_file_fields_exactly_like_parse_upload(over):
    with pytest.raises(opsdoc.OpsError) as want:
        opsdoc.parse_upload(_payload(**over))
    body = {"filename": "纪要.md", "content_b64": _b64("正文".encode("utf-8"))}
    body.update(over)
    with pytest.raises(opsdoc.OpsError) as got:
        opsdoc.extract(body)
    assert (got.value.status, got.value.body) == (want.value.status, want.value.body)


def test_extract_status_codes_for_type_base64_and_size():
    cases = [({"filename": "纪要.xlsx"}, 415, {"error": "bad_type", "message": opsdoc.BAD_TYPE_MSG}),
             ({"content_b64": "不是base64!!"}, 400, {"error": "bad_request", "message": "content_b64 不是有效的 base64"}),
             ({"content_b64": _b64(b"a" * (opsdoc.FILE_MAX_BYTES + 1))}, 413,
              {"error": "too_large", "message": opsdoc.FILE_TOO_LARGE_MSG})]
    for over, status, body in cases:
        with pytest.raises(opsdoc.OpsError) as e:
            opsdoc.extract(_file(**over))
        assert (e.value.status, e.value.body) == (status, body)
    for payload in ([1, 2], "纪要.md", None):
        with pytest.raises(opsdoc.OpsError) as e:
            opsdoc.extract(payload)
        assert e.value.status == 400 and e.value.body["error"] == "bad_request"


def test_extract_logs_the_count_only(caplog):
    caplog.set_level(logging.DEBUG)
    opsdoc.extract(_file(FILEMARK + ".md", _long_text(41000, BODYMARK).encode("utf-8")))
    opsdoc.extract(_file(FILEMARK + ".md", BODYMARK.encode("utf-8")))
    lines = [r.getMessage() for r in caplog.records if r.name == "deskcore.opsdoc"]
    assert lines == [f"ops extract chars={len(_long_text(41000, BODYMARK))} truncated=True",
                     f"ops extract chars={len(BODYMARK)} truncated=False"]
    assert FILEMARK not in caplog.text and BODYMARK not in caplog.text


# ══════════════════════════════════════════════════════════════════════
# HTTP
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture()
def ops(http, monkeypatch):                             # noqa: F811 — http 是上面导进来的夹具
    tc, state = http
    state["client"] = _codes_client()
    real_codes = opsdoc.ops_codes
    monkeypatch.setattr(opsdoc, "ops_codes", lambda sb, now=None: real_codes(sb, NOW))
    return tc, state


def test_new_routes_are_404_until_a_token_is_set(ops, monkeypatch):
    tc, state = ops
    monkeypatch.delenv(opsdoc.OPS_TOKEN_ENV)
    for r in (tc.get("/ops/codes", headers=OPS), tc.post("/ops/extract", json=_file(data=b"x"), headers=OPS)):
        assert r.status_code == 404 and r.json() == {"detail": "Not Found"}
    monkeypatch.setenv(opsdoc.OPS_TOKEN_ENV, "short-token")
    assert tc.get("/ops/codes", headers=OPS).status_code == 404
    assert state["client"].calls == []


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong-" + "z" * 40},
                                     {"Authorization": "Basic " + TOKEN}, {"Authorization": "Bearer k-demo-writer"}])
def test_new_routes_refuse_a_wrong_token_with_a_401_from_the_route(ops, headers):
    tc, state = ops
    for r in (tc.get("/ops/codes", headers=headers), tc.post("/ops/extract", json=_file(data=b"x"), headers=headers)):
        assert r.status_code == 401
        assert set(r.json()) == {"detail"} and "DESKCORE_OPS_TOKEN" in r.json()["detail"], "路由自己拒的, 不是写手钥匙那一层"
        assert "z" * 10 not in r.text and TOKEN not in r.text
    assert state["client"].calls == []


def test_get_codes_over_http(ops):
    tc, _ = ops
    r = tc.get("/ops/codes", headers=OPS)
    assert r.status_code == 200 and r.json() == {"recent_days": 30, "codes": EXPECTED_CODES}
    assert P1 not in r.text and P2 not in r.text and P_STALE not in r.text, "回包里没有项目号"


def test_get_codes_is_a_503_when_the_store_fails_and_says_nothing_of_it(ops, monkeypatch, caplog):
    tc, _ = ops
    caplog.set_level(logging.DEBUG)
    import deskcore.app as A

    def boom(*a, **kw):
        raise RuntimeError("store down " + BODYMARK)

    monkeypatch.setattr(store, "projects_written_since", boom)
    r = tc.get("/ops/codes", headers=OPS)
    assert r.status_code == 503 and r.json() == {"error": "unavailable", "message": opsdoc.UNAVAILABLE_MSG}
    monkeypatch.setattr(A, "_view_client", boom)
    r = tc.get("/ops/codes", headers=OPS)
    assert r.status_code == 503 and r.json() == {"error": "unavailable", "message": opsdoc.UNAVAILABLE_MSG}
    assert BODYMARK not in caplog.text and "store down" not in caplog.text
    assert "ops codes: failed (RuntimeError)" in caplog.text


def test_post_extract_over_http_never_touches_the_db(ops, monkeypatch):
    tc, state = ops
    import deskcore.app as A

    monkeypatch.setattr(A, "_view_client", lambda: pytest.fail("/ops/extract 不碰库"))
    r = tc.post("/ops/extract", json=_file("纪要.md", "标题\n正文".encode("utf-8")), headers=OPS)
    assert r.status_code == 200 and r.json() == {"chars": 5, "text": "标题\n正文", "truncated": False}
    r = tc.post("/ops/extract", json=_file("纪要.docx", _docx_bytes()), headers=OPS)
    assert r.status_code == 200 and r.json()["text"].startswith("第一段" + BODYMARK)
    longer = _long_text(45000)
    r = tc.post("/ops/extract", json=_file("纪要.txt", longer.encode("utf-8")), headers=OPS)
    assert r.status_code == 200 and r.json() == {"chars": 45000, "text": longer[:40000], "truncated": True}
    assert state["client"].calls == []


@pytest.mark.parametrize("body, status, error", [
    (b"not json", 400, "bad_request"), (b"[1, 2]", 400, "bad_request"),
    (json.dumps({"filename": "纪要.doc", "content_b64": "eA=="}).encode(), 415, "bad_type"),
    (json.dumps({"filename": "纪要.md", "content_b64": "不是base64!!"}).encode(), 400, "bad_request"),
    (json.dumps({"filename": "纪要.md", "content_b64": _b64(b" \n ")}).encode(), 422, "no_text"),
    (json.dumps({"filename": "纪要.md", "content_b64": _b64(b"a" * (opsdoc.FILE_MAX_BYTES + 1))}).encode(), 413,
     "too_large"),
])
def test_post_extract_refusals_over_http(ops, body, status, error):
    tc, state = ops
    r = tc.post("/ops/extract", content=body, headers={**OPS, "Content-Type": "application/json"})
    assert r.status_code == status and r.json()["error"] == error and r.json()["message"]
    assert state["client"].calls == []


def test_post_extract_body_over_15mb_is_a_413(ops):
    tc, _ = ops
    big = b"{" + b" " * opsdoc.BODY_MAX_BYTES + b"}"
    r = tc.post("/ops/extract", content=big, headers={**OPS, "Content-Type": "application/json"})
    assert r.status_code == 413 and r.json() == {"error": "too_large", "message": opsdoc.BODY_TOO_LARGE_MSG}


def test_http_logs_for_the_new_routes_carry_no_names_ids_file_names_or_text(ops, caplog):
    tc, _ = ops
    caplog.set_level(logging.DEBUG)
    tc.get("/ops/codes", headers=OPS)
    tc.post("/ops/extract", json=_file(FILEMARK + ".md", BODYMARK.encode("utf-8")), headers=OPS)
    tc.post("/ops/extract", json=_file(FILEMARK + ".doc", BODYMARK.encode("utf-8")), headers=OPS)
    tc.post("/ops/extract", json=_file(FILEMARK + ".md", b"  "), headers=OPS)
    for mark in (NAMEMARK, "示例项目", P1, P2, P_STALE, P_ARCH, P_OTHER, FILEMARK, BODYMARK, TOKEN):
        assert mark not in caplog.text


# ══════════════════════════════════════════════════════════════════════
# 写手钥匙那一层: 只放这四个(动词, 路径)
# ══════════════════════════════════════════════════════════════════════

def test_the_four_ops_routes_skip_the_writer_key_layer_and_nothing_else(ops):
    tc, _ = ops
    assert tc.get("/ops/codes", headers=OPS).status_code == 200
    assert tc.post("/ops/extract", json=_file(data=b"x"), headers=OPS).status_code == 200
    for method, path in (("PUT", "/ops/codes"), ("POST", "/ops/codes"), ("DELETE", "/ops/codes"),
                         ("GET", "/ops/codes/"), ("GET", "/ops/extract"), ("PUT", "/ops/extract"),
                         ("POST", "/ops/extract/"), ("GET", "/ops"), ("POST", "/ops"), ("GET", "/ops/"),
                         ("GET", "/ops/codesx"), ("GET", "/ops/context/codes")):
        r = tc.request(method, path, headers=OPS)
        assert r.status_code == 401 and "reason" in r.json(), f"{method} {path} 要过写手钥匙那一层"
    for method, path in (("PUT", "/ops/codes"), ("GET", "/ops/extract")):
        r = tc.request(method, path, headers={"Authorization": "Bearer k-demo-writer"})
        assert r.status_code == 405, "带了写手钥匙才轮到路由, 这个动词没有"
