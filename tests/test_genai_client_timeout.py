"""google-genai 客户端必须带请求超时(ROC1.0 审查)。

锁定的 google-genai 0.8.0 不传 ``http_options['timeout']`` 时, requests 以 timeout=None 发请求 ——
embedding 端点(或 GOOGLE_BASE_URL 中转)挂住, open_project 的软规则筛选、check_drafts / commit_drafts
的查重(commit 还在项目写锁里)和夜里 tv-sync 的补向量都会一起卡死、不报错。这里钉三件事:

  1. ``clients.get_genai_client`` 构造时总带 timeout(毫秒), 有没有中转都带, 中转地址照旧传;
  2. 真 SDK 确实把它换成秒交给请求(不联网, 只构造请求对象);
  3. 本机一个只收不回的 socket: ``dedup.embed_texts`` 到点回 None(走降级), 不会一直挂着。
"""

from __future__ import annotations

import socket
import threading
import time
from types import SimpleNamespace

import pytest

import clients
import config


@pytest.fixture
def captured(monkeypatch):
    seen: list[dict] = []

    def _client(**kwargs):
        seen.append(kwargs)
        return SimpleNamespace(kwargs=kwargs)

    monkeypatch.setattr(clients, "_GENAI_AVAILABLE", True)
    monkeypatch.setattr(clients, "_google_genai", SimpleNamespace(Client=_client))
    monkeypatch.setattr(config, "GOOGLE_API_KEY", "k")
    clients.reset_clients()
    yield seen
    clients.reset_clients()


def test_default_timeout_without_relay(captured, monkeypatch):
    monkeypatch.setattr(config, "GOOGLE_BASE_URL", "")
    assert clients.get_genai_client() is not None
    opts = captured[-1]["http_options"]
    assert opts["timeout"] == 10_000
    assert "base_url" not in opts


def test_timeout_kept_alongside_relay(captured, monkeypatch):
    monkeypatch.setattr(config, "GOOGLE_BASE_URL", "https://relay.invalid")
    clients.get_genai_client()
    opts = captured[-1]["http_options"]
    assert opts == {"timeout": 10_000, "base_url": "https://relay.invalid"}


def test_timeout_follows_optional_env(captured, monkeypatch):
    monkeypatch.setattr(config, "GOOGLE_BASE_URL", "")
    monkeypatch.setattr(config, "GOOGLE_HTTP_TIMEOUT_SEC", 3.5)
    clients.get_genai_client()
    assert captured[-1]["http_options"]["timeout"] == 3_500


def test_config_default_and_bounds(monkeypatch):
    monkeypatch.delenv("GOOGLE_HTTP_TIMEOUT_SEC", raising=False)
    assert config._bounded_number("GOOGLE_HTTP_TIMEOUT_SEC", 10.0, 1.0, 120.0) == 10.0
    for raw, want in (("8s", 10.0), ("nan", 10.0), ("0", 1.0), ("999", 120.0), ("20", 20.0)):
        monkeypatch.setenv("GOOGLE_HTTP_TIMEOUT_SEC", raw)
        assert config._bounded_number("GOOGLE_HTTP_TIMEOUT_SEC", 10.0, 1.0, 120.0) == want
    assert config.GOOGLE_HTTP_TIMEOUT_SEC > 0


def _real_genai():
    return pytest.importorskip("google.genai")


def test_real_sdk_turns_ms_into_request_seconds():
    genai = _real_genai()
    c = genai.Client(api_key="x", http_options={"timeout": 10_000})
    req = c._api_client._build_request("post", "models/m:embedContent", {})
    assert req.timeout == 10.0


def test_embed_texts_gives_up_on_a_silent_endpoint(monkeypatch):
    """只收不回的本机端点: 到点抛超时, embed_texts 原有的 except 接住、回 None。"""
    _real_genai()
    import dedup

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]
    held: list[socket.socket] = []
    stop = threading.Event()

    def _accept_and_hold():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except OSError:
                continue
            held.append(conn)   # 收下连接、一个字节都不回

    t = threading.Thread(target=_accept_and_hold, daemon=True)
    t.start()
    for var in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)   # 只打本机, 不经任何代理
    monkeypatch.setattr(config, "GOOGLE_API_KEY", "x")
    monkeypatch.setattr(config, "GOOGLE_BASE_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setattr(config, "GOOGLE_HTTP_TIMEOUT_SEC", 0.5)
    clients.reset_clients()
    try:
        assert clients.get_genai_client() is not None
        t0 = time.monotonic()
        assert dedup.embed_texts(["一条标题"]) is None
        assert time.monotonic() - t0 < 5.0
        assert held, "请求没打到本机那个只收不回的端点"
    finally:
        stop.set()
        t.join(timeout=2)
        for conn in held:
            conn.close()
        srv.close()
        clients.reset_clients()
