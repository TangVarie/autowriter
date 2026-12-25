"""deskcore/dshindex.py — 写作台服务器上的 DeepSeek Harness 插件索引 (``GET /dsh/index.json``, 不要钥匙)。

为什么在这里: DSH 插件页「发现」读的索引原来只放在 raw.githubusercontent.com 上, 国内常常连不上
(12-01 owner 实测: Connect Timeout, 185.199.x.133:443)。写作台的地址写手天天在用, 连得上, 所以同一份索引从这里也给一份。
``clients/dsh-plugin-index/README.md`` 早写过这条退路。

给的是一份合起来的索引: 写作台插件 (本仓 ``clients/dsh-plugin-index/index.json``, 随部署走, 每次请求现读) 加上芭梧主题
(TangVarie/dsh-bywood 的 ``index.json``, 服务器自己去 GitHub 取, 缓存 10 分钟, 取不到就用上一份取到的, 一份都没有就只给写作台)。
写手只添加一个地址, 两个插件都在「发现」里。

不改的: 每个版本的 ``source`` 原样照抄 (GitHub 上那次提交, 或 npm), 所以已经装了的机器照样认得出「有可用更新」;
插件代码本身还是 DSH 按 ``source`` 去取, 这里只解决「索引读不到」。

芭梧那一份只收形状对的: 插件名必须是 ``bywood-dsh-theme``、每个版本都得是 TangVarie/dsh-bywood 上 40 位提交号的 git 源,
或者公开 npm 上的同名包 (芭梧 2.0.4 起, 12-10; 当时这里只认 git, 整份索引被丢掉, 「发现」里芭梧消失到 12-25 才看到)。
有一处不对整份不用 (宁可只给写作台, 也不替上游转发认不得的东西)。

合到这里要动的两样 (DSH 的索引解析 @deepseek-ai/dsh-plugin-market-index 0.2.2-rc.5 照源码核过):
- 插件条目的 ``metadata`` 引用的是**它自己那份索引**顶层声明的分类 / 标签, 搬过来没有那些声明, 整份索引会被拒
  (「references undeclared id」)。所以芭梧条目的 ``metadata`` 去掉 (只管「发现」里怎么归类显示); 写作台那份索引顶层的
  ``metadata`` 原样带上。
- 相对路径的图标会按**这份索引的地址**解析, 搬到写作台的地址下就断了。芭梧条目只留 data: 或 https 的图标, 别的去掉。
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path

logger = logging.getLogger("deskcore")

DESK_INDEX_PATH = Path(__file__).resolve().parent.parent / "clients" / "dsh-plugin-index" / "index.json"
THEME_INDEX_URL = "https://raw.githubusercontent.com/TangVarie/dsh-bywood/main/index.json"
THEME_PLUGIN_NAME = "bywood-dsh-theme"
THEME_REPO = "https://github.com/TangVarie/dsh-bywood"
# DSH 找公开 npm 包认的那两个 (它的 plugin-market 里 PUBLIC_REGISTRIES 也是这两个); 索引里不写 registry 就用本机默认的。
PUBLIC_REGISTRIES = frozenset({"https://registry.npmjs.org", "https://registry.npmmirror.com"})
THEME_TTL_S = 600            # 取到之后多久再去 GitHub 取一次
THEME_RETRY_S = 60           # 取失败之后至少隔多久再试 (免得每个请求都等一次超时)
THEME_TIMEOUT_S = 5.0
MAX_UPSTREAM_BYTES = 512 * 1024

TITLE = {"en": "BYWOOD plugins", "zh": "BYWOOD 插件"}
DESCRIPTION = {
    "en": "The BYWOOD writing desk and the BYWOOD theme for DeepSeek Harness, served from the writing desk's own address.",
    "zh": "写作台插件和芭梧主题。这份索引从写作台的地址上给，国内连得上。",
}

_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_lock = threading.Lock()
_theme: dict = {"plugins": None, "fetched_at": float("-inf"), "tried_at": float("-inf")}   # 还没取过


def _fetch_theme_index() -> dict:
    """去 GitHub 取芭梧的索引原文 (测试里替换掉这个函数)。"""
    import httpx

    with httpx.Client(timeout=THEME_TIMEOUT_S, follow_redirects=False) as client:
        resp = client.get(THEME_INDEX_URL)
        resp.raise_for_status()
        if len(resp.content) > MAX_UPSTREAM_BYTES:
            raise ValueError(f"theme index too large ({len(resp.content)} bytes)")
        return resp.json()


def theme_plugins_from(doc) -> list[dict] | None:
    """芭梧索引里能转发的插件条目; 形状不对返回 None (整份不用)。"""
    if not isinstance(doc, dict) or doc.get("format") != 1 or not isinstance(doc.get("plugins"), list):
        return None
    plugins = doc["plugins"]
    if not plugins:
        return None
    for plugin in plugins:
        if not isinstance(plugin, dict) or plugin.get("name") != THEME_PLUGIN_NAME:
            return None
        versions = plugin.get("versions")
        if not isinstance(versions, list) or not versions:
            return None
        for version in versions:
            if not isinstance(version, dict) or not _known_source(version.get("source")):
                return None
    return [_portable(plugin) for plugin in plugins]


def _known_source(source) -> bool:
    """芭梧仓库里的某次提交, 或者公开 npm (包名就是插件名, 上面核过)。"""
    if not isinstance(source, dict):
        return False
    if source.get("type") == "npm":
        registry = source.get("registry")
        return registry is None or (isinstance(registry, str) and registry.rstrip("/") in PUBLIC_REGISTRIES)
    return (source.get("type") == "git" and source.get("url") == THEME_REPO
            and _COMMIT.match(str(source.get("commit") or "")) is not None)


def _portable(plugin: dict) -> dict:
    """搬到另一份索引里还成立的样子: 去掉引用原索引声明的 metadata、去掉相对路径的图标。"""
    out = {k: v for k, v in plugin.items() if k != "metadata"}
    icon = out.get("icon")
    if icon is not None and not (isinstance(icon, str) and (icon.startswith("data:") or icon.startswith("https://"))):
        out.pop("icon")
    return out


def theme_plugins(now: float | None = None) -> list[dict]:
    """芭梧的插件条目: 缓存里新鲜的直接给; 过期了去取, 取不到就给上一份; 一份都没有就是空。"""
    now = time.time() if now is None else now
    with _lock:
        fresh = _theme["plugins"] is not None and now - _theme["fetched_at"] < THEME_TTL_S
        recently_failed = now - _theme["tried_at"] < THEME_RETRY_S
        if fresh or recently_failed:
            return list(_theme["plugins"] or [])
        _theme["tried_at"] = now
        try:
            plugins = theme_plugins_from(_fetch_theme_index())
        except Exception as exc:  # noqa: BLE001 — 取不到就用上一份, 记一行
            logger.warning("dsh index: theme index fetch failed (%s); serving %s", type(exc).__name__,
                           "the last copy" if _theme["plugins"] is not None else "the desk plugin only")
            return list(_theme["plugins"] or [])
        if plugins is None:
            logger.warning("dsh index: theme index has an unexpected shape; serving %s",
                           "the last copy" if _theme["plugins"] is not None else "the desk plugin only")
            return list(_theme["plugins"] or [])
        _theme["plugins"] = plugins
        _theme["fetched_at"] = now
        return list(plugins)


def desk_index() -> dict:
    """本仓登记的写作台索引 (随部署走; 读不到是部署坏了, 直接抛)。"""
    return json.loads(DESK_INDEX_PATH.read_text(encoding="utf-8"))


def combined_index(now: float | None = None) -> dict:
    """写作台 + 芭梧 合成一份 (format 1)。同名的只留写作台仓里那一份; 顶层 metadata 用写作台索引的。"""
    desk = desk_index()
    plugins = list(desk["plugins"])
    names = {p.get("name") for p in plugins}
    plugins += [p for p in theme_plugins(now) if p.get("name") not in names]
    out = {"format": 1, "title": TITLE, "description": DESCRIPTION, "plugins": plugins}
    if "metadata" in desk:
        out["metadata"] = desk["metadata"]
    return out


def _reset_cache_for_tests() -> None:
    with _lock:
        _theme.update(plugins=None, fetched_at=float("-inf"), tried_at=float("-inf"))
