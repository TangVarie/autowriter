"""几个线程共用一个查库 client 时不许撞车(2026-12-22)。

12-17、12-21 各有一次打开项目整个失败, 日志里是 ``deque mutated during iteration`` 和网关回的 400 / 断线。根因: supabase-py
自己建的连接开着 HTTP/2, 一个 client 的所有请求挤在同一条连接上, 请求头的压缩表也只有一份; httpcore 往里写请求头那一步
没有锁(``httpcore/_sync/http2.py::_send_request_headers``), 两个线程同时写就把表写乱 —— 要么当场抛, 要么发出去的头
解不开, 服务端把整条连接断掉, 同一刻别的查询跟着一起失败。open_project 的四路查库、规定页、改稿复查都是这个用法。

这里起一个真的 TLS 服务(HTTP/2、HTTP/1.1 都会), 用真的 client 几个线程同时查: 每一次都得拿回自己问的那个答案。
"""
from __future__ import annotations

import concurrent.futures as cf
import datetime
import ipaddress
import json
import socket
import ssl
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

import pytest

import config
import db

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")   # postgrest 2.30 自己的 timeout / verify 告警

THREADS = 8
ROUNDS = 12
QUERIES = 6


def _self_signed(folder):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost"),
                                                        x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .sign(key, hashes.SHA256()))
    pem, keyfile = folder / "cert.pem", folder / "key.pem"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    keyfile.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
    return pem, keyfile


class _Server:
    """认 HTTP/2 和 HTTP/1.1 的小服务: 回 ``[{"id": <问的那个 id>}]``。请求头解不开就照协议断开整条连接(同线上的网关)。"""

    def __init__(self, folder):
        self.pem, keyfile = _self_signed(folder)
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(self.pem, keyfile)
        self.ctx.set_alpn_protocols(["h2", "http/1.1"])
        self.protocols: list[str] = []                  # 每条连接谈成了哪个协议
        self.sock = socket.create_server(("127.0.0.1", 0), backlog=128)
        self.url = f"https://localhost:{self.sock.getsockname()[1]}"
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self.sock.close()

    def _accept(self):
        while True:
            try:
                raw, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(raw,), daemon=True).start()

    def _serve(self, raw):
        try:
            raw.settimeout(5)                               # 撞坏了的连接两头会互相等: 5 秒没动静就断, 用例不挂死
            with self.ctx.wrap_socket(raw, server_side=True) as conn:
                proto = conn.selected_alpn_protocol() or "http/1.1"
                self.protocols.append(proto)
                (self._h2 if proto == "h2" else self._h1)(conn)
        except OSError:
            pass

    @staticmethod
    def _answer(path: str) -> bytes:
        asked = parse_qs(urlsplit(path).query).get("id", [""])[0].removeprefix("eq.")
        return json.dumps([{"id": asked}]).encode()

    def _h1(self, conn):
        buf = b""
        while True:
            while b"\r\n\r\n" not in buf:
                data = conn.recv(65536)
                if not data:
                    return
                buf += data
            head, _, buf = buf.partition(b"\r\n\r\n")      # 只有 GET, 没有请求体
            body = self._answer(head.split(b"\r\n")[0].split(b" ")[1].decode())
            time.sleep(0.002)
            conn.sendall(b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n"
                         b"set-cookie: __cf_bm=%d; path=/\r\ncontent-length: %d\r\n\r\n%s" % (time.time_ns(), len(body), body))

    def _h2(self, conn):
        import h2.config
        import h2.connection
        import h2.events
        import h2.exceptions
        state = h2.connection.H2Connection(h2.config.H2Configuration(client_side=False, header_encoding="utf-8"))
        state.initiate_connection()
        conn.sendall(state.data_to_send())
        while True:
            data = conn.recv(65536)
            if not data:
                return
            try:
                events = state.receive_data(data)
            except h2.exceptions.ProtocolError:
                conn.sendall(state.data_to_send())         # GOAWAY: 整条连接作废
                return
            time.sleep(0.002)
            for event in events:
                if isinstance(event, h2.events.RequestReceived):
                    body = self._answer(dict(event.headers).get(":path", ""))
                    state.send_headers(event.stream_id, [(":status", "200"), ("content-type", "application/json"),
                                                         ("content-length", str(len(body)))])
                    state.send_data(event.stream_id, body, end_stream=True)
            conn.sendall(state.data_to_send())


@pytest.fixture
def server(tmp_path, monkeypatch):
    srv = _Server(tmp_path)
    monkeypatch.setattr(config, "SUPABASE_URL", srv.url)
    monkeypatch.setattr(config, "SUPABASE_SERVICE_ROLE_KEY", "sb_secret_placeholder")
    monkeypatch.setenv("SSL_CERT_FILE", str(srv.pem))
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")
    monkeypatch.setattr(db, "_service_http", None, raising=False)       # 那个共用的池子重新建(信这张证书)
    yield srv
    srv.close()


def _hammer(client) -> list[str]:
    """几个线程同时用这一个 client 查, 回出了错的那些(空 = 每一次都拿回了自己问的)。"""
    wrong: list[str] = []
    gate = threading.Barrier(THREADS)

    def lane(n: int, rnd: int):
        gate.wait(10)
        for q in range(QUERIES):
            if wrong:
                return                                    # 已经撞了, 不用再打
            asked = f"{rnd}-{n}-{q}-" + "x" * (n * 7 + q)     # 每次的头都不一样长, 压缩表一直在进出
            try:
                got = client.table("projects").select("id").eq("id", asked).execute().data
            except Exception as exc:                          # noqa: BLE001
                wrong.append(f"{type(exc).__name__}: {exc}"[:120])
                continue
            if got != [{"id": asked}]:
                wrong.append(f"问 {asked[:12]} 拿回 {str(got)[:40]}")

    with cf.ThreadPoolExecutor(max_workers=THREADS) as pool:
        for rnd in range(ROUNDS):
            for f in [pool.submit(lane, n, rnd) for n in range(THREADS)]:
                f.result(60)
    return wrong


@pytest.fixture
def busy_threads():
    """线程换得勤一点: 线上要碰上才撞, 这里每次都得碰上。"""
    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    yield
    sys.setswitchinterval(old)


def _view_client(monkeypatch):
    pytest.importorskip("fastapi")                      # CI 第一遍不装 deskcore 的依赖, 第二遍装了再跑
    import deskcore.app as A
    monkeypatch.setattr(A, "_VIEW_CLIENT", None)
    return A._view_client()


def _health_client(monkeypatch):
    pytest.importorskip("fastapi")
    import deskcore.app as A
    monkeypatch.setattr(A, "_HEALTH_PROBE_CLIENT", None)
    return A._health_probe_client()


# 库里每一个建 client 的地方: 工具和 CLI 用的、页面用的、/health 探测用的
CLIENTS = {"service": lambda mp: db.get_service_client(), "view": _view_client, "health": _health_client}


@pytest.mark.parametrize("which", sorted(CLIENTS))
def test_threads_sharing_one_client_each_get_their_own_answer(server, busy_threads, monkeypatch, which):
    wrong = _hammer(CLIENTS[which](monkeypatch))
    assert not wrong, (len(wrong), sorted(set(wrong))[:5])
    assert set(server.protocols) == {"http/1.1"}, "又走回 HTTP/2 了: 一条连接上几个线程一起写会撞"


def test_service_clients_share_the_connections_instead_of_leaving_them_behind(server):
    """client 每次工具调用都新建(core.sb), 从来不关: 连接要是跟着新建, 就会一直攒到下一次垃圾回收。"""
    for n in range(10):
        assert db.get_service_client().table("projects").select("id").eq("id", str(n)).execute().data == [{"id": str(n)}]
    assert len(server.protocols) == 1, server.protocols


def test_the_short_timeouts_still_hold(server, monkeypatch):
    """页面和 /health 的网络层超时照旧, 连读 TV 那边(``.schema()`` 另开的一条)也是。"""
    view, health = _view_client(monkeypatch), _health_client(monkeypatch)
    for client, cap in ((view, 6.0), (health, 4.0)):
        assert client.postgrest.session.timeout.read == cap
        assert client.schema("truth_vault").session.timeout.read == cap
    assert db.get_service_client().postgrest.session.timeout.read == 120
