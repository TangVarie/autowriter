"""GET /dsh/index.json — DeepSeek Harness 插件索引从写作台的地址上给 (deskcore/dshindex.py, 12-01)。

raw.githubusercontent.com 国内常连不上 (owner 12-01 截图: Connect Timeout)。写作台地址写手连得上, 所以合一份索引放这里:
写作台插件 (本仓) + 芭梧主题 (服务器去 GitHub 取, 缓存, 取不到用上一份)。钉住: 不要钥匙、写作台那份原样、
版本的 source 原样 (更新判断靠它)、芭梧形状不对整份不用而且日志说得出是哪一处、取不到不报错。
12-28: 主题 2.0.4 起改发 npm, 只认 git 的旧判据把整份丢了 —— 官方 npm 上写死的一版也认。
"""

from __future__ import annotations

import copy
import json

import pytest

fastapi_testclient = pytest.importorskip("fastapi.testclient")

import deskcore.app as A                      # noqa: E402
from deskcore import dshindex                 # noqa: E402

KEYS = '{"k-dsh-index-0000": {"user_id": "22222222-2222-2222-2222-222222222222", "name": "t"}}'
COMMIT = "234ded8ba02278c25ccc0497c174a1e41c2b4a10"
THEME = {
    "format": 1,
    "title": {"en": "BYWOOD theme for DeepSeek Harness", "zh": "芭梧 BYWOOD · DeepSeek Harness 主题"},
    "plugins": [{
        "name": "bywood-dsh-theme",
        "title": {"en": "BYWOOD visual system", "zh": "芭梧 BYWOOD 视觉系统"},
        "icon": "data:image/svg+xml;base64,AAAA",
        "repository": {"url": "https://github.com/TangVarie/dsh-bywood"},
        "versions": [{"version": "1.0.2", "publishTimestamp": 1794926189,
                      "source": {"type": "git", "url": "https://github.com/TangVarie/dsh-bywood", "commit": COMMIT},
                      "engines": {"dsh": ">=0.2.2-rc.1 <0.3.0"}}],
    }],
}


NPM = {"version": "2.0.4", "publishTimestamp": 1796891459, "engines": {"dsh": ">=0.2.1-rc.1 <0.3.0"},
       "source": {"type": "npm", "registry": "https://registry.npmjs.org/"}}                # 12-10 上游登记的那一条


def _with_npm(**source):
    doc = copy.deepcopy(THEME)
    doc["plugins"][0]["versions"].insert(0, copy.deepcopy(NPM))
    doc["plugins"][0]["versions"][0]["source"].update(source)
    return doc


@pytest.fixture(autouse=True)
def _fresh_cache():
    dshindex._reset_cache_for_tests()
    yield
    dshindex._reset_cache_for_tests()


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("DESKCORE_KEYS", KEYS)
    return fastapi_testclient.TestClient(A.app, raise_server_exceptions=False)


def _desk_doc():
    return json.loads(dshindex.DESK_INDEX_PATH.read_text(encoding="utf-8"))  # 不经过 desk_index(), 直接读文件


def _upstream(monkeypatch, doc=None, error=None):
    calls = []

    def fake():
        calls.append(1)
        if error is not None:
            raise error
        return copy.deepcopy(doc)
    monkeypatch.setattr(dshindex, "_fetch_theme_index", fake)
    return calls


def test_served_without_a_key_with_both_plugins_and_sources_untouched(client, monkeypatch):
    _upstream(monkeypatch, THEME)
    resp = client.get("/dsh/index.json")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/json")
    body = resp.json()
    assert body["format"] == 1 and body["title"]["zh"] == "BYWOOD 插件"
    names = [p["name"] for p in body["plugins"]]
    assert names == ["bywood-writing-desk-dsh", "bywood-dsh-theme"]
    # 写作台那份逐字照抄 (版本、source、engines 一个字不改: DSH 判「有可用更新」靠 source 和安装时一致)
    assert body["plugins"][0] == _desk_doc()["plugins"][0]
    assert body["plugins"][1] == THEME["plugins"][0]


def test_only_the_get_path_itself_is_public(client):
    assert client.get("/dsh/index.json/x").status_code == 401
    assert client.get("/dsh").status_code == 401
    assert client.get("/dsh/other.json").status_code == 401


def test_upstream_down_serves_the_desk_plugin_only_and_no_error(client, monkeypatch):
    _upstream(monkeypatch, error=OSError("connect timeout"))
    resp = client.get("/dsh/index.json")
    assert resp.status_code == 200
    assert [p["name"] for p in resp.json()["plugins"]] == ["bywood-writing-desk-dsh"]


def test_cached_for_ten_minutes_then_refetched_and_last_copy_kept_on_failure(monkeypatch):
    calls = _upstream(monkeypatch, THEME)
    t0 = 1_000_000.0
    assert dshindex.theme_plugins(t0)[0]["name"] == "bywood-dsh-theme"
    dshindex.theme_plugins(t0 + dshindex.THEME_TTL_S - 1)
    assert len(calls) == 1, "缓存里新鲜的不再去 GitHub"
    _upstream(monkeypatch, error=OSError("down"))
    later = t0 + dshindex.THEME_TTL_S + 1
    assert dshindex.theme_plugins(later)[0]["name"] == "bywood-dsh-theme", "取不到就给上一份"
    calls = _upstream(monkeypatch, THEME)
    dshindex.theme_plugins(later + 1)
    assert calls == [], "刚失败过的一分钟里不再去试 (免得每个请求都等超时)"
    dshindex.theme_plugins(later + dshindex.THEME_RETRY_S + 1)
    assert calls == [1]


@pytest.mark.parametrize("mutate", [
    lambda d: d["plugins"][0].update(name="something-else"),
    lambda d: d["plugins"][0]["versions"][0]["source"].update(url="https://github.com/evil/repo"),
    lambda d: d["plugins"][0]["versions"][0]["source"].update(type="npm"),
    lambda d: d["plugins"][0]["versions"][0]["source"].update(commit="main"),
    lambda d: d["plugins"][0].update(versions=[]),
    lambda d: d.update(format=2),
    lambda d: d.update(plugins=[]),
])
def test_unexpected_theme_shape_is_not_forwarded(monkeypatch, mutate):
    doc = copy.deepcopy(THEME)
    mutate(doc)
    calls = _upstream(monkeypatch, doc)
    assert dshindex.theme_plugins(1.0) == []
    assert [p["name"] for p in dshindex.combined_index(1.0)["plugins"]] == ["bywood-writing-desk-dsh"]
    assert calls == [1], "真去取过一次, 是形状闸挡下的 (不是缓存没取)"


def test_a_version_published_on_npm_is_forwarded_untouched(client, monkeypatch):
    doc = _with_npm()
    _upstream(monkeypatch, doc)
    assert client.get("/dsh/index.json").json()["plugins"][1] == doc["plugins"][0]
    del doc["plugins"][0]["versions"][0]["source"]["registry"]
    assert dshindex.theme_plugins_from(doc), "不写注册表就是默认的那个"


@pytest.mark.parametrize("version, source", [
    ("2.0.4", {"registry": "https://registry.example.com/"}),
    ("2.0.4", {"registry": "http://registry.npmjs.org/"}),
    ("2.0.4", {"registry": ""}),
    ("2.0.4", {"spec": "somewhere-else"}),
    ("latest", {}), ("^2.0.0", {}), ("2.0.4 || evil", {}), ("2.0.4\n", {}), (None, {}),
])
def test_only_an_exact_version_on_the_official_registry_counts(monkeypatch, caplog, version, source):
    doc = _with_npm(**source)
    doc["plugins"][0]["versions"][0]["version"] = version
    _upstream(monkeypatch, doc)
    with caplog.at_level("WARNING", logger="deskcore"):
        assert dshindex.theme_plugins(1.0) == []
    said = caplog.records[-1].getMessage()
    assert "plugins[0].versions[0]" in said and "source not recognised" in said and "the desk plugin only" in said
    assert "\n" not in said


def test_the_log_names_the_part_that_is_wrong():
    assert dshindex.theme_problem(THEME) is None and dshindex.theme_problem(_with_npm()) is None
    assert dshindex.theme_problem([]) == dshindex.theme_problem({**THEME, "format": 2}) == "format is not 1"
    assert dshindex.theme_problem({**THEME, "plugins": []}) == "no plugins"
    assert "plugins[0].name" in dshindex.theme_problem({**THEME, "plugins": [{"name": "other"}]})
    assert "no versions" in dshindex.theme_problem({**THEME, "plugins": [{"name": dshindex.THEME_PLUGIN_NAME}]})
    bad = copy.deepcopy(THEME)
    bad["plugins"][0]["versions"].append("nope")
    assert "versions[1]" in dshindex.theme_problem(bad)


def test_first_request_after_start_fetches_even_at_a_small_clock(monkeypatch):
    calls = _upstream(monkeypatch, THEME)
    assert dshindex.theme_plugins(1.0)[0]["name"] == "bywood-dsh-theme"
    assert calls == [1]


def test_a_theme_entry_named_like_the_desk_plugin_never_replaces_it(monkeypatch):
    # 形状闸已经挡住别的名字; 这里再钉一层: 合并时同名只留本仓那份
    monkeypatch.setattr(dshindex, "theme_plugins", lambda now=None: [{"name": "bywood-writing-desk-dsh", "x": 1}])
    plugins = dshindex.combined_index()["plugins"]
    assert plugins == _desk_doc()["plugins"]


def test_the_desk_index_ships_with_the_service():
    # 部署根是仓库根 (Railway 服务设置, 抄本 docs/railway-service-settings.json), 索引文件随部署走
    assert dshindex.DESK_INDEX_PATH.is_file()
    assert [p["name"] for p in _desk_doc()["plugins"]] == ["bywood-writing-desk-dsh"]


def test_theme_entries_drop_metadata_and_relative_icons_but_keep_everything_else(monkeypatch):
    doc = copy.deepcopy(THEME)
    doc["metadata"] = {"categories": {"theme": {"title": {"en": "Themes"}}}}
    doc["plugins"][0]["metadata"] = {"categories": ["theme"]}
    _upstream(monkeypatch, doc)
    got = dshindex.theme_plugins(1.0)[0]
    assert "metadata" not in got, "引用芭梧索引自己声明的分类, 搬过来会让整份索引被拒"
    assert got["icon"] == THEME["plugins"][0]["icon"] and got["versions"] == THEME["plugins"][0]["versions"]
    dshindex._reset_cache_for_tests()
    doc = copy.deepcopy(THEME)
    doc["plugins"][0]["icon"] = "icon.svg"
    _upstream(monkeypatch, doc)
    assert "icon" not in dshindex.theme_plugins(1.0)[0], "相对路径会按写作台的地址解析, 去掉"


def test_desk_index_metadata_is_carried_over(monkeypatch):
    _upstream(monkeypatch, error=OSError("down"))
    monkeypatch.setattr(dshindex, "desk_index", lambda: {"metadata": {"labels": {}}, "plugins": []})
    assert dshindex.combined_index(1.0)["metadata"] == {"labels": {}}
