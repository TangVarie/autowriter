"""skill 包的下载链接和「升级提醒指向写作台自己」的开关 (deskcore/skillpkg.py, skillcheck.update_lines, 12-25)。

本仓转私有以后, 写手从 GitHub 装 skill 的地址打不开。包从写作台下载, 在 WorkBuddy 里「上传技能」。
SKILL.md 头上列着真的客户名, 所以下载要一条签了名、会过期的链接, 不许有不要钥匙的固定地址。
"""

from __future__ import annotations

import base64
import io
import re
import time
import uuid
import zipfile

import pytest

from deskcore import skillcheck, skillpkg, tools, viewpage

KEYS = '{"k-skill-zip-0000": {"user_id": "22222222-2222-2222-2222-222222222222", "name": "t"}}'
CURRENT = tools.protocol_text()[1]
OLD = "0123456789ab"
GITHUB = (skillcheck.UPDATE_URL, skillcheck.UPDATE_COMMAND)
SECRET = "example-only-view-secret-0001"
KEY = viewpage.derive_key(SECRET)
OTHER = viewpage.derive_key("example-only-view-secret-0002")
ENV = {viewpage.SECRET_ENV: SECRET, viewpage.PUBLIC_URL_ENV: "https://desk.example.com"}
HEADERS = {"X-Deskcore-Key": "k-skill-zip-0000"}


@pytest.fixture()
def client(monkeypatch):
    testclient = pytest.importorskip("fastapi.testclient")
    import deskcore.app as A
    monkeypatch.setenv("DESKCORE_KEYS", KEYS)
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv(viewpage.SWITCH_ENV, raising=False)

    def no_db():
        raise AssertionError("下载 skill 包不许碰库")
    monkeypatch.setattr(A, "_view_client", no_db)
    return testclient.TestClient(A.app, raise_server_exceptions=False)


def _token(seconds: int = 3600, key: bytes = KEY) -> str:
    return skillpkg.make_token(int(time.time()) + seconds, key)


def test_the_package_is_exactly_the_skill_the_server_checks_against():
    with zipfile.ZipFile(io.BytesIO(skillpkg.build())) as z:
        assert z.testzip() is None and z.namelist() == ["bywood-writing-desk/SKILL.md"]
        raw = z.read("bywood-writing-desk/SKILL.md")
    assert raw == skillpkg.SKILL_FILE.read_bytes()
    text = raw.decode("utf-8")
    assert re.match(r"---\nname: bywood-writing-desk\n", text), "WorkBuddy 靠头上的 name 认技能"
    assert f"protocol_version: {CURRENT}" in text, "下到的就是最新版, 导完不会再被提醒"


def test_the_link_downloads_without_a_key_and_without_the_database(client):
    r = client.get(skillpkg.link(ENV).removeprefix("https://desk.example.com"))
    assert r.status_code == 200 and r.content == skillpkg.build()
    assert r.headers["content-type"] == "application/zip"
    assert 'filename="bywood-writing-desk.zip"' in r.headers["content-disposition"]
    assert "no-store" in r.headers["cache-control"] and "noindex" in r.headers["x-robots-tag"]


def test_no_fixed_address_serves_the_skill(client):
    """头上有客户名: 猜得到的地址一个都不许给, 不带钥匙一律 401。"""
    for path in ("/skill", "/skill/bywood-writing-desk.zip", "/skill.zip", "/skills/bywood-writing-desk/SKILL.md"):
        assert client.get(path).status_code == 401, path


def test_a_bad_link_is_the_ordinary_error_page(client):
    good = _token()
    batch, project = str(uuid.uuid4()), str(uuid.uuid4())
    raw = base64.urlsafe_b64decode(good + "=" * (-len(good) % 4))
    later = raw[:1] + (int.from_bytes(raw[1:5], "big") + 86400).to_bytes(4, "big") + raw[5:]
    bad = {
        "expired": _token(-5), "another secret": _token(key=OTHER), "truncated": good[:-2],
        "expiry pushed back": base64.urlsafe_b64encode(later).rstrip(b"=").decode(),
        "tampered": ("A" if good[3] != "A" else "B").join((good[:3], good[4:])),
        "unsigned label": base64.urlsafe_b64encode(raw[:5] + viewpage._sign(raw[:5], KEY)).rstrip(b"=").decode(),
    }
    for name, token in bad.items():
        assert not skillpkg.token_ok(token, KEY, time.time()), name
        r = client.get(f"/v/{token}")
        assert r.status_code == viewpage.ERROR_STATUS and "这个链接打不开了" in r.text, name
    exp = int(time.time()) + 3600
    for token in (viewpage.make_token([batch], exp, KEY), viewpage.make_rules_token(project, exp, KEY)):
        assert not skillpkg.token_ok(token, KEY, time.time()), "别的页面的令牌打不开这个"
    assert viewpage.open_token(good, KEY, time.time()) is None
    assert viewpage.open_rules_viewer_token(good, KEY, time.time()) is None, "这个令牌也打不开别的页面"
    assert not skillpkg.token_ok(good, None, time.time())


def test_a_download_link_cannot_be_posted_to(client):
    r = client.post(f"/v/{_token()}")
    assert r.status_code == viewpage.ERROR_STATUS and r.content != skillpkg.build()


def test_the_link_lasts_about_a_week_and_is_stable_within_the_hour():
    now = 1_798_200_000.0
    url = skillpkg.link(ENV, now=now)
    token = url.rsplit("/", 1)[1]
    assert url == skillpkg.link(ENV, now=now + 1), "同一次回包里出现两遍的要是同一条"
    assert skillpkg.token_ok(token, KEY, now + 7 * 86400 - 1)
    assert not skillpkg.token_ok(token, KEY, now + 7 * 86400 + 3601)


def _turn_on(monkeypatch, **over):
    monkeypatch.setenv(skillcheck.FROM_DESK_ENV, "1")
    for name, value in {**ENV, **over}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv(viewpage.SWITCH_ENV, raising=False)


def test_the_notice_still_points_to_github_until_someone_turns_it_on(monkeypatch):
    _turn_on(monkeypatch)
    assert skillcheck.update_lines() != GITHUB
    for raw in (None, "", "0", "off", "false"):
        monkeypatch.delenv(skillcheck.FROM_DESK_ENV, raising=False)
        if raw is not None:
            monkeypatch.setenv(skillcheck.FROM_DESK_ENV, raw)
        assert skillcheck.update_lines() == GITHUB, raw


def test_turned_on_the_notice_carries_a_working_link(client, monkeypatch):
    _turn_on(monkeypatch)
    out = client.post("/tool/get_protocol", headers=HEADERS, json={"local_version": OLD}).json()
    out = out.get("result", out)
    lines = out["skill_update"]["message"].splitlines()
    assert len(lines) == 3 and "上传技能" in lines[2] and "卸载" in lines[2]
    assert lines[1] in out["warning"] and lines[2] in out["warning"]
    assert "github.com" not in out["warning"] + out["skill_update"]["message"]
    assert client.get(lines[1].removeprefix("https://desk.example.com")).content == skillpkg.build()


def test_when_no_link_can_be_made_it_falls_back_to_github(monkeypatch):
    """地址定不下来、页面总开关关了: 不发一条打不开的链接。"""
    _turn_on(monkeypatch)
    monkeypatch.setenv(viewpage.SWITCH_ENV, "0")
    assert skillcheck.update_lines() == GITHUB
    _turn_on(monkeypatch)
    for name in (viewpage.PUBLIC_URL_ENV, viewpage.RAILWAY_DOMAIN_ENV):
        monkeypatch.delenv(name, raising=False)
    assert skillcheck.update_lines() == GITHUB
