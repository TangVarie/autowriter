"""写作台 skill 版本探针 —— 服务端核对这次调用报上来的 skill 版本, 是旧版就在工具返回值里带上升级提醒。

为什么在服务端做: 不管哪一版 skill, 写稿都要调 deskcore 的工具; 而 skill 文件拷到写手机器上之后, 改了没人知道。
skill 自己核版本 (get_protocol) 靠模型愿不愿意调, 更老的 skill 连 protocol_version 那一行都没有。服务端每次都在,
所以由它来核:

  · 入口工具报版本: ``open_project(skill_version=…)`` / ``comments_for(skill_version=…)`` / ``get_protocol(local_version=…)``
    带 skill 里 protocol_version
    那一行的 12 位值。工具说明随服务端更新 (MCP tools/list 现取), 所以已经装好的 skill 也会照新说明传 ——
    **不改协议、不改 skill 文件**, 写手不用为这个再导一次。
  · **提醒只看这一次调用报上来的版本** (2026-10-30 发布收尾): 最新 → 不提醒; 旧版 → 返回值带 ``skill_update``;
    没报 (或报的是「无」「none」这类占位) → 只记一笔给计数, 不提醒。其它工具不带提醒。
  · ``skill_update.message`` 末尾两行是升级入口, 模型照抄给写手。默认是仓库里 skill 的地址 + WorkBuddy 的
    「更新技能/bywood-writing-desk」; 配了 ``DESKCORE_SKILL_FROM_DESK=1`` 就换成从写作台下载、在 WorkBuddy 里上传
    (本仓转私有以后 GitHub 那个地址打不开, 12-25)。

原来按写手 (key 映射到的 user_id) 记最近一次报的版本, 没报就沿用 12 小时内的记录、没有就提醒「没核到版本, 请升级」,
其它工具再按记录抽查 (30 分钟一次)。可写作台现在是**一个团队共用一个身份** (一个 user_id): 一个人手上的旧 skill
让所有人都收到升级提醒; 进程一重启记录清零, 没带版本的 open_project 又给每场开头报一句「没核到版本」。按人记在这种
用法下既认不出是谁, 也说不准 —— 所以不再按身份推断, 只认这一次调用自己报的。

不拦任何调用: 旧版 skill 照样能写 (get_protocol 在版本对不上时会把新正文发下去), 提醒只是让写手尽快升级。
计数状态只在进程内存 (deskcore 单进程, Railway 启动命令的 uvicorn 没开 --workers)。计数走要 key 的 /skill-versions,
不放 /health —— /health 不鉴权, 按 app.py 的规矩不许放业务数据。
"""

from __future__ import annotations

import os
import re
import threading
import time
from typing import Optional

from . import skillpkg

UPDATE_URL = ("https://github.com/TangVarie/autowriter/tree/claude/xhs-content-workstation-BSEuH/"
              "skills/bywood-writing-desk")
UPDATE_COMMAND = "更新技能/bywood-writing-desk"
FROM_DESK_ENV = "DESKCORE_SKILL_FROM_DESK"
# 12-25: WorkBuddy 的说明没写同名的会不会覆盖, 所以让写手先卸载旧的。
UPLOAD_STEPS = "在浏览器里点开上面的链接下载（7 天内有效），再打开 WorkBuddy 的「专家·技能·连接器」→「技能」，先卸载旧的写作台技能，再点「添加技能」→「上传技能」选这个文件"
# 某一版对写手来说变了什么: 一句大白话, 放在升级提醒的第一行里。**按版本号记**(复审 2026-11-13): 协议下一次改一个字版本号
# 就变, 那一版没在这里写就只说「有新版」, 不会把上一版的这句话再说一遍。值得说的那一版, 发版时加一行(runbook §6.5)。
WHATS_NEW: dict[str, str] = {
    "6f23eba491fd": "和别的 skill 一起用时，写作台现在排第一",   # 2026-11-13 (§3.32)
    "00ff79b30fcc": "给你看的每一版稿子都先查重，仿写时还会查有没有照抄参考稿",   # 2026-11-26 (§3.39)
    "d55e604f2184": "说明短了一截，查行业知识、导出飞书、存项目资料这几样也写进去了",   # 2026-12-22 (§3.64)
    "d9213fdfee95": "行业知识没人核、或者这个项目还没有时，会说一声，写评论时也说",   # 2026-12-24 (§3.60)
    "4cb330f6f6d7": "自己的规则能分享给同项目的同事，同事分享的不想用，可以只对自己关掉",   # 2026-12-28 (§3.69)
    "ba62272d1daa": "交稿后会提醒你可以直接导出到飞书，带上稿件编号，才知道发出去的是哪篇稿",   # 2026-12-29 (§3.70)
    "fb71e6f2580e": "精品贴单开一条通道：有自己的规则和参考帖，和产品贴分开算",   # 2026-12-31 (§3.71)
}

UP_TO_DATE, OUTDATED, UNKNOWN = "up_to_date", "outdated", "unknown"
HEALTH_WINDOW_S = 24 * 3600

# 模型在 skill 里找不到 protocol_version 那一行时, 不传空而是传一个「没有」—— 和没报同一个意思, 不算一个版本。
_PLACEHOLDERS = frozenset({"无", "没有", "空", "未知", "none", "null", "n/a", "na", "unknown", "-"})

_lock = threading.Lock()
# (身份, 报的版本 / None=没报) → 最近一次的时刻。只给 /skill-versions 计数用, 不决定提醒。按 (身份, 版本) 而不是按身份记:
# 一个团队共用一个身份时, 按身份只能留下最后报的那一个版本, 「还有人在用旧版」就看不见了。状态不存, 计数时拿当前版本现算 ——
# 协议换了版, 之前报「最新」的那一笔随之算旧版。
_seen: dict[tuple[str, Optional[str]], float] = {}


def normalize(raw) -> Optional[str]:
    """宽松取 12 位十六进制 (模型可能把整行 "protocol_version: xxx" 或 HTML 注释原样传进来)。
    空 / None / 「无」这类占位 → None (没报); 报了但认不出 12 位十六进制 (截断、乱填) → 原值前 12 个字符, 按旧版算 ——
    与 get_protocol 的 up_to_date 判定同一个口径 (那边也判 False)。"""
    if raw is None or not str(raw).strip():
        return None
    text = str(raw).strip()
    if text.lower() in _PLACEHOLDERS:
        return None
    m = re.search(r"[0-9a-f]{12}", text.lower())
    return m.group(0) if m else text[:12]


def update_lines(env=None) -> tuple[str, str]:
    """升级入口那两行。开关没开、或者下载链接发不了 (写作台自己的地址定不下来等, 见 skillpkg.link), 照旧是 GitHub 那两行。"""
    env = os.environ if env is None else env
    if str(env.get(FROM_DESK_ENV, "") or "").strip().lower() in ("1", "true", "on", "yes"):
        url = skillpkg.link(env)
        if url:
            return url, UPLOAD_STEPS
    return UPDATE_URL, UPDATE_COMMAND


def _key(user_id) -> str:
    return str(user_id or "anonymous")


def _status(local: Optional[str], current: str) -> str:
    return UNKNOWN if local is None else (UP_TO_DATE if local == current else OUTDATED)


def report(user_id, raw_version, current: str, *, now: Optional[float] = None) -> tuple[str, Optional[str]]:
    """入口工具调: 记下这次报的版本 (给计数), 回 (这次的状态, 版本)。状态只看这一次报的: 没报就是 unknown,
    不沿用之前的记录 —— 同一个身份背后可能是好几个写手。"""
    now = time.time() if now is None else now
    local = normalize(raw_version)
    with _lock:
        _seen[(_key(user_id), local)] = now
        for k in [k for k, ts in _seen.items() if now - ts >= HEALTH_WINDOW_S]:
            del _seen[k]          # 过了计数窗口的不留, 免得乱填的版本串越攒越多
    return _status(local, current), local


def notice(local: Optional[str], current: str) -> dict:
    """旧版的升级提醒。只在这次报上来的是旧版时给 (见 probe)。"""
    whats_new = WHATS_NEW.get(current, "")
    whats_new = f"：{whats_new}" if whats_new else ""   # 不写进 f-string 的花括号里: 那种写法 3.12 才认, CI 是 3.11
    link, how = update_lines()
    return {
        "status": OUTDATED,
        "local": local,
        "current": current,
        # 三行: 变了什么 + 重新导入一次; 去哪拿; 在 WorkBuddy 里怎么做。不说谁没升级, 只说有新版(2026-11-13)。
        "message": (f"写作台 skill 有新版{whats_new}（你手上的是 {local}，最新是 {current}）。重新导入一次就行：\n"
                    f"{link}\n{how}"),
        # 2026-10-30 复审: 开场顺序是 项目名 → 这条 → 改稿摘要(protocol.md 第 1 条); 原来说「放在最前面」, 会顶到项目名前面去
        "action": ("把 message 原样（三行都要）放进开场、复述项目名之后（写评论没有项目名，放在开场就行），同一条只放一次；"
                   "然后照常继续，不另说别的升级话；不要改写链接和最后那一行。"),
    }


def probe(user_id, raw_version, current: str, *, now: Optional[float] = None) -> Optional[dict]:
    """入口工具 (open_project / comments_for / get_protocol) 调: 记一笔, 这次报的是旧版才回提醒 (``skill_update``),
    最新 / 没报都回 None。"""
    status, local = report(user_id, raw_version, current, now=now)
    return notice(local, current) if status == OUTDATED else None


def health(current: str, *, now: Optional[float] = None) -> dict:
    """/skill-versions 用: 24 小时内报上来的版本各是什么状态 (只给计数, 不给是谁)。

    ``writers_24h`` 数的是 (身份, 版本) 的组合: 每个身份报过的每个不同版本各算一个, 没报版本的调用每个身份算一个 unknown。
    一个团队共用一个身份时, 它读作「这 24 小时里有几种版本在用」, 不是人数。"""
    now = time.time() if now is None else now
    counts = {UP_TO_DATE: 0, OUTDATED: 0, UNKNOWN: 0}
    old_versions: dict[str, int] = {}
    with _lock:
        for (_user, local), ts in _seen.items():
            if now - ts >= HEALTH_WINDOW_S:
                continue
            status = _status(local, current)
            counts[status] += 1
            if status == OUTDATED and local:
                old_versions[local] = old_versions.get(local, 0) + 1
    return {"current": current, "writers_24h": counts, "outdated_versions": old_versions}


def reset() -> None:
    """测试用。"""
    with _lock:
        _seen.clear()
