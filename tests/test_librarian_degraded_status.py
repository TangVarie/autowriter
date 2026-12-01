"""馆员回 200 + selected=[] + status=degraded/error 时, 借阅结局是 error 不是 empty
(TV 2026-10-08 审计 B-04)。

馆员的契约(TV-06)在响应里带 status: ok / no_match / degraded / error。前两个是结论,
后两个是故障 —— 配错的 FLYWHEEL_LIBRARIAN_MODEL、中转站断了、cache_control 被拒, 馆员
都回 200 + []。以前客户端只看 selected, 这些全变成 "empty": 写手听到"这个项目没有可借
的经验", TV 的通道 2 交通灯(降级不写缓存行)则把锅甩给 autowriter。

这里钉的【被禁止的形态】: degraded / error 被记成 empty。
"""

from __future__ import annotations

import pytest

import config
import librarian_client as lib


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


@pytest.fixture(autouse=True)
def _configured(monkeypatch):
    monkeypatch.setattr(config, "LIBRARIAN_URL", "https://example.invalid")
    monkeypatch.setattr(config, "LIBRARIAN_API_KEY", "k")


def _borrow_with(monkeypatch, payload):
    import requests
    monkeypatch.setattr(requests, "post", lambda *a, **k: _Resp(payload))
    st: dict = {}
    got = lib.fetch_flywheel_lessons({"project_id": "p", "consumer": "deskcore"}, status=st)
    return got, st


@pytest.mark.parametrize("tv_status", ["degraded", "error"])
def test_degraded_or_error_from_the_librarian_is_an_error_not_empty(monkeypatch, tv_status):
    got, st = _borrow_with(monkeypatch, {"selected": [], "status": tv_status})
    assert got == [], "仍然 fail-open"
    assert st["state"] == lib.BORROW_ERROR, f"status={tv_status} 被记成了 {st['state']!r}"
    assert tv_status in st["detail"] and "不是这次没匹配上" in st["detail"]


def test_no_match_is_still_a_normal_empty(monkeypatch):
    got, st = _borrow_with(monkeypatch, {"selected": [], "status": "no_match"})
    assert got == [] and st["state"] == lib.BORROW_EMPTY


def test_old_contract_without_status_is_unchanged(monkeypatch):
    """老馆员 / 没带 status 的响应: 行为与改动前完全一样。"""
    got, st = _borrow_with(monkeypatch, {"selected": []})
    assert got == [] and st["state"] == lib.BORROW_EMPTY
    got, st = _borrow_with(monkeypatch, {"selected": [{"source_note_id": "n1"}], "status": "ok"})
    assert len(got) == 1 and st["state"] == lib.BORROW_BORROWED


# ── 出错时的 ASCII 码(2026-12-01, 写作台调用留痕的 lessons 块): 只有固定的几个词, 数得清是哪一种 ─────────────────

@pytest.mark.parametrize("payload, err", [
    ({"selected": [], "status": "degraded"}, "tv_degraded"),
    ({"selected": [], "status": "error"}, "tv_error"),
    ({"no_selected": 1}, "bad_payload"),
    ([], "bad_payload"),
    ({"selected": "不是列表"}, "bad_payload"),
])
def test_error_results_carry_an_ascii_code(monkeypatch, payload, err):
    got, st = _borrow_with(monkeypatch, payload)
    assert got == [] and st["state"] == lib.BORROW_ERROR and st["err"] == err
    assert lib.BORROW_ERR_CODE.fullmatch(st["err"])


def _http_error(code: int):
    import requests
    resp = requests.Response()
    resp.status_code = code
    return requests.HTTPError(f"{code} 示例", response=resp)


def _raising(exc):
    def post(*_a, **_k):
        raise exc
    return post


@pytest.mark.parametrize("make, state, err", [
    (lambda r: r.ReadTimeout("示例"), lib.BORROW_TIMEOUT, "timeout"),
    (lambda r: r.ConnectTimeout("示例"), lib.BORROW_TIMEOUT, "timeout"),
    (lambda r: r.ConnectionError("示例"), lib.BORROW_ERROR, "connect"),
    (lambda r: _http_error(503), lib.BORROW_ERROR, "http_503"),
    (lambda r: _http_error(401), lib.BORROW_ERROR, "http_401"),
    (lambda r: r.JSONDecodeError("示例", "<html>", 0), lib.BORROW_ERROR, "bad_payload"),
    (lambda r: RuntimeError("示例"), lib.BORROW_ERROR, "other"),
])
def test_request_failures_carry_an_ascii_code(monkeypatch, make, state, err):
    import requests
    monkeypatch.setattr(requests, "post", _raising(make(requests)))
    st: dict = {}
    assert lib.fetch_flywheel_lessons({"project_id": "p"}, status=st) == []
    assert (st["state"], st["err"]) == (state, err)
    assert lib.BORROW_ERR_CODE.fullmatch(st["err"]) and "示例" in st["detail"], "原文只在 detail 里"


def test_a_bad_json_body_from_the_response_is_bad_payload(monkeypatch):
    import requests

    class _Bad(_Resp):
        def json(self):
            raise requests.JSONDecodeError("示例", "<html>", 0)
    monkeypatch.setattr(requests, "post", lambda *a, **k: _Bad(None))
    st: dict = {}
    lib.fetch_flywheel_lessons({"project_id": "p"}, status=st)
    assert (st["state"], st["err"]) == (lib.BORROW_ERROR, "bad_payload")


def test_success_empty_and_not_configured_have_no_code_and_a_reused_dict_drops_the_old_one(monkeypatch):
    import requests
    st: dict = {}
    monkeypatch.setattr(requests, "post", lambda *a, **k: _Resp({"selected": [], "status": "degraded"}))
    lib.fetch_flywheel_lessons({"project_id": "p"}, status=st)
    assert st["err"] == "tv_degraded"
    monkeypatch.setattr(requests, "post", lambda *a, **k: _Resp({"selected": [{"source_note_id": "n1"}]}))
    lib.fetch_flywheel_lessons({"project_id": "p"}, status=st)
    assert st["state"] == lib.BORROW_BORROWED and "err" not in st, "同一个 dict 传第二次, 上一次的码不留"
    _, st2 = _borrow_with(monkeypatch, {"selected": [], "status": "no_match"})
    assert st2["state"] == lib.BORROW_EMPTY and "err" not in st2
    monkeypatch.setattr(config, "LIBRARIAN_URL", "")
    st3: dict = {"err": "timeout"}
    lib.fetch_flywheel_lessons({"project_id": "p"}, status=st3)
    assert st3["state"] == lib.BORROW_NOT_CONFIGURED and "err" not in st3
