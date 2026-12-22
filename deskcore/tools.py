"""deskcore/tools.py — MCP 工具面。

按写稿的流程分组: 取协议 → 开项目 → 写稿前 → 写稿后(查重 → 存档 + 参考分 → 规则检查) → 收反馈,
外加三个规则台账工具(my_rules / set_rule_state / reembed_my_rules)、改项目评论配比的 set_comment_mix、改交付稿话题的
set_delivery_tags、把存过档的稿子导进飞书表的 export_to_feishu 和存项目背景资料的 project_context。
设计原则是【一次调用拿全】—— 治员工反馈里那条「一个项目一般有 5 个提示词
要重复操作 5 次, 我的工作台至少有几十个提示词」。

⚠️ **个数不写在这里** —— 它变过好几次(文档里至今留着 12/13/15/16 三四个版本的
残影), 而每次加工具都得回来改一个数字的注释, 迟早漏。要准确数字就读下面的
``TOOLS``, 或者打一下 ``/health``。

每个工具的 docstring 就是模型看到的说明, 所以写给模型看; 维护者要看的原因
写在 core.py 的注释里。

降级口径:
  · 读类工具出错 → 返回带 error 的可用结构, 不抛(不阻塞写稿)
  · check_drafts 是【唯一例外】→ 出错必须抛。静默放行就是重演
    config.py 那个 ENABLE_DEDUP_REGEN 默认关着的老问题。
  · 认不出调用者 / 项目不归你 → 一律抛 PermissionError(_require_caller /
    core.assert_project_access), 不算"出错降级", 也不回带 error 的 dict。
"""

from __future__ import annotations

import contextlib
import threading
import hashlib
import re
import logging
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import calllog, core, covernote, feishuexport, knowledge, skillcheck, tvlink, vocab, writernotice
from . import fingerprint as fp

logger = logging.getLogger("deskcore.tools")

# 写作台协议正文的【源文件】。运营机器上的 skill 文件里那份由它生成(见下面
# SKILL_PATH); get_protocol 只在版本对不上时才把它发下去。
PROTOCOL_PATH = Path(__file__).with_name("protocol.md")
# 运营机器上的那份协议: 技能文件。它进的是**系统提示**, 整场对话都在模型眼前 ——
# 这是它和 get_protocol 返回值的本质区别, 见 get_protocol 的说明。
SKILL_PATH = (PROTOCOL_PATH.parent.parent / "skills" / "bywood-writing-desk"
              / "SKILL.md")
# 技能文件里这一行以下是 protocol.md 的原样拷贝, 由 `python -m deskcore.cli
# sync-skill` 生成; 以上是手写的引线头。tests/test_protocol_tool.py 盯着两边一致。
SKILL_VERSION_MARK = "<!-- protocol_version: {version} -->"
_SKILL_MARK_RE = re.compile(r"<!-- protocol_version: ([0-9a-f]{12}) -->")


# ══════════════════════════════════════════════════════════════════════
# 协议
# ══════════════════════════════════════════════════════════════════════

def skill_head() -> str:
    """技能文件里标记行以上的部分(含 frontmatter): 手写的引线头。没有文件就是空串。"""
    try:
        skill = SKILL_PATH.read_text(encoding="utf-8")
    except OSError:
        return ""
    head, sep, _ = skill.partition("<!-- protocol_version:")
    return head.strip() if sep else ""


def _strip_frontmatter(text: str) -> str:
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            return text[end + 5:].strip()
    return text


def protocol_text() -> tuple[str, str]:
    """(协议正文, 12 位版本哈希)。每次从盘上读: 十几 KB, 微秒级, 换来热修不必重启。

    ⚠️ 版本哈希盖的是**引线头 + 正文**, 不只是 protocol.md。引线头里有几条独立
    生效的规矩(失败不编原因 / 不问"要不要跳过"…), 只改它不改正文时, 装着旧
    skill 的机器如果版本号不变, get_protocol 就会一直说 up_to_date, 那次更新
    永远送不到(codex review P2)。
    """
    text = PROTOCOL_PATH.read_text(encoding="utf-8").strip()
    if not text:
        raise RuntimeError(f"协议文件为空: {PROTOCOL_PATH}")
    digest = hashlib.sha256((skill_head() + "\n" + text).encode("utf-8")).hexdigest()[:12]
    return text, digest


def _attach_skill_update(out: Any, tool: str, user_id: str | None, raw_version,
                         current: str | None = None) -> Any:
    """入口工具的版本探针 (skillcheck.probe): 这次调用报上来的是旧版, 就在返回值上加 ``skill_update``; 最新 / 没报都不加。
    ``current`` 不给就现读协议版本。协议文件读不了、探针出任何错都只记日志 —— 探针不能把合规读 (open_project) 弄坏。"""
    if not isinstance(out, dict):
        return out
    try:
        update = skillcheck.probe(user_id, raw_version, current or protocol_text()[1])
    except Exception:  # noqa: BLE001
        logger.warning("%s: 这次没核 skill 版本(协议文件读不了或探针出错)", tool, exc_info=True)
        return out
    if update:
        out["skill_update"] = update
    # 调用留痕(calllog): 这次报上来的版本是最新 / 旧版 / 没报, 只记这一个词
    calllog.note(skill=skillcheck.OUTDATED if update else
                 skillcheck.UNKNOWN if skillcheck.normalize(raw_version) is None else skillcheck.UP_TO_DATE)
    return out


def _attach_writer_notice(out: Any, entry: str, key_fp: str | None, user_id: str | None) -> Any:
    """入口工具的写作台全员更新通知(writernotice.for_entry): 服务端开启更新通知且受众匹配时,
    在返回值上加 ``writer_notice``。任何异常只记日志, 绝不拖垮写稿和写评论。"""
    if not isinstance(out, dict) or out.get("error"):
        return out
    try:
        notice = writernotice.for_entry(entry, writer_key=key_fp or user_id)
    except Exception:  # noqa: BLE001
        logger.warning("%s: 这次没读到写作台通知, 已跳过", entry, exc_info=True)
        return out
    if notice:
        out["writer_notice"] = notice
    return out


def get_protocol(local_version: str | None = None,
                 _user_id: str | None = None) -> dict:
    """核对写作台协议的版本; 本地没有或已过期时下发全文。对话开始时调一次。

    ``local_version`` 传 skill 文件里 ``protocol_version`` 那一行的值。返回:
      · ``version``     —— 服务端协议的版本哈希
      · ``up_to_date``  —— True: 本地 skill 就是最新版, **照 skill 执行**, 本返回值
                          里没有正文; False: 本地是旧版, 正文在 ``protocol`` 里,
                          照它执行; 升级提醒就是下面的 ``skill_update``, 不另说别的;
                          None: 没传 local_version, 全文已返回
      · ``protocol``    —— 协议正文(只在需要时带)
      · ``skill_header`` —— skill 文件引线头里那几条独立规矩(和 protocol 一起带;
                          版本号盖的是两者, 头改了也算过期)
      · ``skill_update`` —— (你传的版本不是最新版时才有; 没传就没有) 升级提醒。把它的
                          ``message`` **原样**(三行都要)放进开场、复述项目名之后(同一条只放一次),
                          然后照常继续; 不另说别的升级话。

    ⚠️ 协议正文的**主副本在 skill 文件里**, 不在这个工具的返回值里。2026-09-10 曾
    反过来 —— skill 只留一根引线, 正文每次由这个工具下发 —— 结果 09-11 起定稿
    入库率从 110% 掉到 22%: 34 KB 的正文作为对话开头的一次工具返回值, 在模型
    写完十几篇稿子之后已经离得太远或被平台压缩掉, 于是它不记得还要查重和入库,
    或者记得但找不到工具名(「找不到规则操作工具」就是那个状态的原话)。技能文件
    进的是系统提示, 整场对话都在眼前, 没有这个问题。这个工具保留下来只为一件事:
    skill 拷到运营机器上之后改了没人提醒 —— 版本对不上时它把新正文发下来。

    这个工具出错就是服务端的协议文件坏了。那时**按本地 skill 那份继续**(同一份
    正文), 但要知道版本没核上; 不要说"服务掉线"。
    """
    # _user_id 收下但不用: 协议对所有人一样, 不按人裁剪。仍然走 needs_user=True
    # 是为了不给 test_all_tools_now_require_caller_identity 那条"所有工具都绑
    # 身份"的机械保险开口子 —— 一个例外就会变成下一个例外的先例。
    # 故意不包 _safe: 包成带 error 的"成功"会让模型以为版本核过了。
    text, digest = protocol_text()
    out: dict = {"version": digest, "chars": len(text)}
    # 服务端版本探针 (skillcheck): 这次报的是旧版才带升级提醒, 没报不提醒。不拦调用。
    _attach_skill_update(out, "get_protocol", _user_id, local_version, digest)
    # 宽松地取版本号: 模型可能把整行 "<!-- protocol_version: xxx -->" 或
    # "protocol_version: xxx" 原样传进来。只要里面有那 12 位十六进制就认。
    # 精确比较的后果是每场对话都判成"旧版", 全文再发一遍、还让运营白重装。
    # 与探针 (skillcheck.normalize) 同一个口径: 空串和「无」这类占位当没传, 认不出的按旧版。
    if local_version is not None:
        local_version = skillcheck.normalize(local_version)
    header = _strip_frontmatter(skill_head())
    if local_version is None:
        out["protocol"] = text
        out["skill_header"] = header
        out["up_to_date"] = None
        out["note"] = ("没带 local_version, 全文已返回, 照着执行。装了 skill 的话"
                       "下次带上它 protocol_version 那一行的值, 一致就不用再传全文。")
    elif str(local_version).strip() == digest:
        out["up_to_date"] = True
        out["note"] = "本地 skill 就是最新版, 照它执行。"
    else:
        out["protocol"] = text
        out["skill_header"] = header
        out["up_to_date"] = False
        # 升级提醒只有一种说法(2026-10-30 复审): skill_update.message 原样进开场, 不另编一句「重新导入一下」。
        out["warning"] = (
            f"本地 skill 是旧版({str(local_version).strip()[:12]}), 服务端是 "
            f"{digest}。**照本返回值里的正文执行**; skill_update.message 原样(三行)放进开场、项目名之后 —— "
            f"重新导入的链接 {skillcheck.UPDATE_URL} 和「{skillcheck.UPDATE_COMMAND}」都在它里面, 不另说别的升级话。")
    return out


def render_skill(current_skill: str, body: str, version: str) -> str:
    """把 protocol.md 全文接到技能文件的引线头下面。

    标记行以上是手写的引线头(原样保留), 以下整段替换成 ``body``。没有标记行就
    拒绝 —— 那说明有人把 SKILL.md 改回了手工维护的一整份, 生成会把他的改动盖掉。
    """
    head, sep, _ = current_skill.partition("<!-- protocol_version:")
    if not sep:
        raise RuntimeError(
            f"{SKILL_PATH} 里没有 protocol_version 标记行 —— 不知道从哪儿开始替换。")
    # 标记行之外再写一行**可见的**版本号: 有的 skill 加载器会把 HTML 注释剥掉,
    # 模型就找不到该传给 get_protocol 的值了。机器认注释, 人和模型认下面这行。
    # ⚠️ version 必须是按【这个 head + 这个 body】算出来的(见 protocol_text);
    #    调用方(cli sync-skill)先把 head 写好再算, 否则标记里的号和内容对不上。
    return (head.rstrip("\n") + "\n\n"
            + SKILL_VERSION_MARK.format(version=version) + "\n"
            + f"protocol_version: {version}\n\n" + body + "\n")


def skill_sync_state() -> dict:
    """技能文件里那份协议与 protocol.md 是不是同一份。给 sync-skill --check 和测试用。"""
    skill = SKILL_PATH.read_text(encoding="utf-8")
    body, digest = protocol_text()
    m = _SKILL_MARK_RE.search(skill)
    embedded_version = m.group(1) if m else None
    embedded_body = skill[m.end():].strip() if m else ""
    # 标记后面那行可见的 "protocol_version: xxx" 不算正文
    if embedded_body.startswith("protocol_version:"):
        embedded_body = embedded_body.split("\n", 1)[1].strip() if "\n" in embedded_body else ""
    return {
        "in_sync": embedded_version == digest and embedded_body == body,
        "skill_version": embedded_version,
        "protocol_version": digest,
        "body_matches": embedded_body == body,
        "skill_path": str(SKILL_PATH),
    }


def _safe(fn, *args, **kwargs) -> Any:
    """**可降级的读**的统一包装 —— 返回可用结构 + 【必须留痕】。

    留痕这条是硬要求: TV docs/19:180-200 记过一次事故, librarian 的模型 env
    变量名配错, 每次 LLM 调用失败被 except 吞掉降级成 [], 外面看永远 200,
    查了很久。

    ⚠️ 【什么能包、什么绝不能包】—— 加新工具前先读这段。
    本包装会把异常变成一个**看起来成功**、只多一个 error 字段的结果, 而 hint
    里明写着"写稿可以继续"。所以它只适用于:【读】+【拿不到也只是少点参考】。
    目前只有四个: list_projects / borrow_lessons / my_style / my_rules。
    (这个集合被 ci.yml 的 SAFE_OK 钉死, 增减都会红。)

    绝不能包的两类, 各有各的失败模式:
      · **合规读**(open_project) —— 拿不到 P0 硬约束就照常开写, 产出的是违规
        内容, 而调用方看到的是一份 p0 为空的正常简报。store.shared_memories()
        专门为此【故意不吞异常】, 外面再包一层 _safe 等于把那个设计原样抵消掉。
      · **写**(draw_angles / score_drafts / commit_drafts / record_rule / record_edit /
        label_example) —— 写作台协议对这些没有强制重试步骤。一条用户明确说
        「以后都这样」的 hard 合规规则写失败, 会静默缺席之后的每一份简报;
        发牌没落台账, 同一个角度下批还能再抽出来。

    判据: 失败之后【调用方还会不会当作成功继续往下走】。会 → 不能包。
    (codex review round-5 P1 ×2: open_project 与 record_rule 都踩了这一条)

    ⚠️ 【归属校验的拒绝不在兜底范围内】(审计 COR-015)。_safe 兜的是**瞬时**故障
    —— 网络抖、服务没配、库慢, 少点参考不影响写稿。PermissionError 不是这一类:
    它重试一万次也一样, 而包成"只多一个 error 字段的正常结果"会让调用方模型
    继续拿同一个错 project_id 去试下一个工具, 也让 REST 层的 403 变得只对一部分
    工具成立。所以原样上抛。

    ⚠️ 【异常原文不回、也不进日志】(同 app.py 的 X1a)。_safe 在 app 的兜底之前就把异常吞成了正常返回值, X1a 根本拿不到它,
    所以这里自己守同一条线: error 只回 ``<异常类型> (ref <8 位>)``; 日志只记函数名、类型(+ 错误码)、同一个 ref 和堆栈帧
    —— PostgREST 的 "Failing row contains (…)" 就是整行稿子, 列名、约束名也不该进写手对话。
    正常拒绝那几类(同 app._EXPECTED_TOOL_ERRORS, 去掉上面原样上抛的 PermissionError, 加上 my_style 读调校笔记的
    CalibrationReadError)不在此列: 消息是写给调用方模型的下一步(PROJECT_NOT_FOUND_NEXT、「稍后再调 my_style」)加调用方自己传的
    project_id, 不含库里的行, 照旧回 ``类型: 消息``; 日志按 app 对正常拒绝的口径记一行 warning、不带堆栈(ROC1.0 复审)。
    """
    try:
        return fn(*args, **kwargs)
    except PermissionError:
        raise
    except (core.ProjectNotFound, core.ProjectIsolationRejected, core.IngestBusy,
            core.store.CalibrationReadError, InvalidInput) as exc:
        _log_safe_failure(getattr(fn, "__name__", None) or "?", exc, None)
        return {"error": f"{type(exc).__name__}: {exc}"[:300],
                "hint": "写稿可以继续, 但这次没拿到这部分数据; 已记下, 不用你做什么"}
    except Exception as exc:  # noqa: BLE001 — 故意兜底
        ref = uuid.uuid4().hex[:8]
        _log_safe_failure(getattr(fn, "__name__", None) or "?", exc, ref)
        # hint 是念给写手的: 堆栈已经在日志里, 这里只说"写稿照常"(2026-10-30 发布收尾)
        return {"error": f"{type(exc).__name__} (ref {ref})",
                "hint": "写稿可以继续, 但这次没拿到这部分数据; 已记下, 不用你做什么"}


def _log_safe_failure(name: str, exc: BaseException, ref: str | None) -> None:
    """_safe 兜住的异常记一行: 函数名、异常类型(带模块, 内置的不带) + 错误码(有才带)、ref、堆栈帧(不含最后那行
    "类型: 消息")。和 app._exc_label / app._log_tool_failure 同一个口径(这里不 import app: app 反过来 import 本模块)。
    ``ref`` 为 None = 正常拒绝(见 _safe): 同 app 对正常拒绝的口径, 记一行 warning、不带堆栈。
    自己绝不抛 —— 留痕不能改变工具的行为。"""
    try:
        t = type(exc)
        label = t.__qualname__ if t.__module__ == "builtins" else f"{t.__module__}.{t.__qualname__}"
        code = getattr(exc, "code", None)
        if isinstance(code, (str, int)) and not isinstance(code, bool) and str(code).strip():
            label += f" code={str(code)[:16]}"
        if ref is None:
            logger.warning("%s refused (degraded read): %s", name, label)
            return
        stack = "".join(traceback.format_tb(exc.__traceback__, limit=-15))
        logger.error("%s failed (degraded read): %s ref=%s; 堆栈(不含异常消息):\n%s",
                     name, label, ref, stack.rstrip())
    except Exception:  # noqa: BLE001
        logger.warning("%s failed (degraded read) and the failure could not be logged", name)


def _require_caller(user_id: str | None, tool: str, what: str) -> None:
    """个人层 / 规则台账这几个工具认不出调用者时**拒绝**: 抛 PermissionError, 和项目归属拒绝同一个口径
    (core.assert_project_access; MCP 层收成工具错误, REST 映成 403)。

    2026-10-30 发布收尾: 原来这几个回一个带 ``error`` / ``hint`` 的 dict, 别的工具却抛 —— 同一件事两种形状, 带 error
    的 dict 在模型那边像一次成功的调用, 而 hint 里那句配置变量名会被原样念给写手。服务端怎么补(配 key 映射)只进日志。"""
    if user_id:
        return
    logger.warning("%s: 认不出调用者身份, 拒绝 —— 服务端要配 DESKCORE_KEYS(或 DESKCORE_API_KEY + "
                   "DESKCORE_DEFAULT_USER_ID)", tool)
    raise PermissionError(core.IDENTITY_REFUSED.format(what=what))


# ══════════════════════════════════════════════════════════════════════
# 写稿前
# ══════════════════════════════════════════════════════════════════════

def create_project(name: str, brand: str = "",
                   _user_id: str | None = None,
                   _team_id: str | None = None) -> dict:
    """给一个新品牌 / 新方向开一个项目。**建完立刻用返回的 project_id 调
    open_project 接管。**

    什么时候调: **只在用户明确要为一个新品牌 / 新方向开项目时**(不是在找一个已经在写的项目)。
    **找不到要写的项目不是调它的理由**: ``list_projects`` 里没有、带 include_archived=true 再查一遍也没有, 就告诉用户
    「写作台里找不到这个项目, 请找负责人看一下」, 这个项目先不写; 用户回「那你先建一个」也不建 —— 建出来的是一个空的
    同名项目, 历史稿和规则都在原来那个里, 两边互不查重。分不出说话的是不是负责人, 所以这一条不看是谁说的。

    **调之前先 list_projects(带 include_archived=true)看一眼**, 把同品牌已有的项目名念给用户确认真要新开 ——
    已经有的项目不要重建。返回值里
    ``created`` 是 false 就说明撞名了, 库里没新建, 直接用返回的那个
    project_id, 别改名重试。带 ``archived: true`` 的是撞上了标成暂时不用的同名项目: 照常用它(历史稿和规则都在
    它里面), 用户要写的就是这个品就不用跟用户提它暂时不用。

    返回里带 ``siblings`` 时要停下来问用户: 说明这个品牌名下已经有别的项目
    了(带 ``archived: true`` 的那几个标成了暂时不用)。新项目是**独立的一套历史库**, 跟它们不互相查重 —— 如果本意是
    在已有方向下继续写, 用那个已有项目才对。

    真的新建了(``created`` 是 true)时返回里带 ``judge_setup``: 新项目还没接上判定服务, 稿子照常能写, 打分、合规检查
    和规则检查暂时不跑。把它的 ``message`` **原样**告诉用户一次(负责人通没通知到, 那句话里已经分好了), 然后照常
    open_project 往下写; 不要自己去想办法接, 也不要因此不写。
    真的新建了时返回里还带 ``context_next``: 照它问用户一次有没有这个项目的 brief、产品资料或策略方向, 有就原样交给
    project_context(写作台会整理成这个项目的背景卡); 没有就照常写。

    参数:
      name  —— 项目名, 建议带上方向, 例如「途鸽-D8薪资谈判」而不是光「途鸽」。
      brand —— 品牌名, 同品牌的项目靠它归堆。同一个品的项目 brand 要写一致。

    项目建在当前团队身份名下(签名里没有归属参数)。
    """
    # 故意不包 _safe: 这是【写】操作。建失败若降级成带 error 的"成功", 调用方
    # 会拿着一个不存在的 project_id 往下走, 后面每个工具都 404 而根因看不见。
    with _core_value_errors_as_input():
        out = core.create_project(core.sb(), name, brand=brand, user_id=_user_id, team_id=_team_id)
    if isinstance(out, dict) and out.get("created"):
        out["context_next"] = CONTEXT_NEXT              # 项目背景卡(§3.47): 新项目问一次有没有资料
    return out


# 新项目建好之后那一句(2026-12-01, §3.47): 问一次有没有资料, 有就原样交给 project_context。协议冻结, 落点在这里和几个工具的说明里。
CONTEXT_NEXT = ("新项目还没有背景卡。用户手上有这个项目的 brief、产品资料或策略方向的话, 问他一次要不要贴进来(这场对话里他已经"
                "贴过的就不用问, 直接交); 贴来的原样交给 project_context: materials 放原文, 不改写、不摘要, 一段不超过 12000 字、"
                "最多 4 段; 他单独说了策略方向的放 direction。没有资料就照常写, 不用再问。这一句是给你的, 不用念给用户。")


def project_context(project_id: str, materials: str = "", direction: str = "",
                    _user_id: str | None = None,
                    _team_id: str | None = None) -> dict:
    """存这个项目的背景资料(brief / 产品资料 / 策略方向), 或者看写作台对这个项目知道什么(项目背景卡)。

    写作台会在后台把贴进来的资料整理成这个项目的背景卡(几分钟): 背景、能说的事实、红线、内容方向、调性、人群和品类。
    整理好之后每次 open_project 的 stable 里都带着它; 这一场不用等, 照用户贴的资料写。

    什么时候调:
      · 带 materials: create_project 的回包里有 context_next 时照它问用户一次; 用户贴来这个项目的 brief、产品资料、
        策略方向(「这是这个项目的资料」「背景是这样的」)时, 原样交给这个工具 —— **原样贴, 不改写、不摘要、不挑着贴,
        ≤12000 字一段, 最多 4 段**, 长的分几次调、每次一段; 用户单独说了策略方向的放 direction(只说了方向、没有别的
        资料, 也照样调: materials 空着, 方向放 direction, 写作台会按它重新整理)。
      · 不带 materials: 用户问「写作台对这个项目知道什么」「背景卡里写了什么」时调, 把回包的 card 原样给用户看。
    什么时候不调:
      · 用户说的是一条以后都要守的写法或禁忌(「以后别用感叹号」「不能提价格」): 那是规则, 调 record_rule;
      · 只是这一批要怎么写(「这批写得活泼点」): 不存, 照着写;
      · 别的项目的资料、网上找来的东西、你自己总结的话: 不存。只存用户给的原文。

    参数:
      materials —— 用户贴来的资料原文, 一段不超过 12000 字。
      direction —— 用户单独给的策略方向(不超过 2000 字, 原话), 没有就空着。

    返回:
      · 带 materials: ``received_chars``(收到几个字: 和用户贴的对一下, 少了很多说明没传全, 把漏的那段再交一次)、
        ``part``(这一版里第几段)、``status``(queued 是收下了、排着整理; not_stored 是这次没存上)、``version``、``note``。
        把 ``note`` 原样告诉用户一次, 接着照常写。``duplicate`` 是 true: 这一段之前收到过了, 不用再贴(这次带了新的
        direction 时方向照样记下, ``status`` 是 queued)。有
        ``dropped_parts``: 一版放不下, 上一版资料里最早的几段这一版没带上 —— ``note`` 里说了怎么办, 照它告诉用户。
      · 不带 materials: ``status``(none 还没有 / pending、building 在整理 / ready 有卡 / failed 没整理成 /
        invalid 这一版没通过检查 / unavailable 这次读不到)、``version``、``card``(ready 时给人看的全文)、``gaps``
        (资料里没写的几样, 写的时候别编, 要用就问)、``note``。
    报错说一段太长、段数或字数超了的, 照报错拆开或删掉用不上的部分再调; 别的报错照实告诉用户资料这次没存上, 照常写,
    不用重试。
    """
    # 故意不包 _safe: 带 materials 是【写】。存不上的两种(表还没建 / 同一个项目几次撞上)回 status=not_stored 并说清楚 ——
    # 不是装成功; 别的故障照常抛(REST 500 / MCP 工具错误)。资料原文只进库, 不进日志、不进回包。
    try:
        return core.project_context(core.sb(), project_id, materials=materials, direction=direction,
                                    user_id=_user_id, team_id=_team_id)
    except core.store.ContextInputError as exc:
        raise InvalidInput(str(exc)) from exc


def _with_knowledge_hint(out: Any, client, project_id: str) -> Any:
    """open_project 回包加 ``knowledge``(§3.60, D-238): 开关开着、项目订了包、包里有核过的条目才加; 别的情况一个字不变、
    开关关着时连项目行都不读。加在封面那两栏挪到最后之前、背景卡量长度之前(量的时候算上它)。不抛。"""
    if not knowledge.knowledge_on() or not isinstance(out, dict):
        return out
    try:
        project = core.store.project_row(client, project_id)
    except Exception as exc:  # noqa: BLE001 — 只是少一句提示
        logger.warning("open_project knowledge hint: project row unreadable (%s)", type(exc).__name__)
        return out
    hint = knowledge.brief_hint(client, project)
    if hint:
        out["knowledge"] = hint
    return out


def domain_knowledge(project_id: str, query: str = "", keys: list[str] | None = None,
                     _user_id: str | None = None, _team_id: str | None = None) -> dict:
    """查这个项目订的行业知识库: 按行业攒的、核过的专业知识(规定、数字、区别、怎么选、常见误区、不能说的话)。

    什么时候调:
      · 写笔记(正文、标题、封面文案)、评论或答疑, 要写到具体的专业知识(比如某门课怎么考、两种成分差在哪、某类人该怎么选),
        而 open_project 回包里有 knowledge、或 comments_for 回包里的 domain_knowledge 没有你要的那一条时, 带 query 调一次;
      · 用户问「写作台对这个行业知道什么」时不带 query 调, 把 index 里的目录告诉用户。
    什么时候不调:
      · 项目没订知识库(open_project 回包里没有 knowledge、comments_for 回包里没有 domain_knowledge)时不调;
      · 写感受、经历、产品卖点这类不靠专业知识的内容时不调;
      · 同一个知识点这场对话里查过了就不再查。

    参数:
      query —— 要写的知识点, 用帖子或用户的原话就行(比如「IB 选课 4 门 HL 砍哪门」「烟酰胺和 VC 能不能一起用」), 最多 2000 字。
      keys —— 只要某几条时传条目的 key(从上一次回包里抄), 最多 8 个。

    返回:
      · status —— ok(查到了) / index(没带 query, 给目录) / no_match(没对上, 给目录) / not_subscribed(项目没订) /
        off(还没对写手打开) / unavailable(这次读不到)
      · entries —— 对得上的几条(最多 8 条), 每条 {key, title, kind, tags, points, caution?, careful?, as_of}: points 是可以
        拿来写的要点; careful 为 true 的只说成「一般」「多数」, 别说成规定; caution 是最容易说错的地方
      · index —— 目录: 每个知识包 {pack, title, count, entries: ["key：标题", …]}, 太多时只列一部分
      · note —— 给你的一句(不用念给用户), 照它用: 只用这里写到的规定和数字, 查不到的别编; 和 p0、p1、hard_rules、
        comment_rules、用户这次说的不一样时以它们为准
    """
    # 不包 _safe: 读挂了 knowledge.lookup 自己回 status=unavailable(不装成功); 归属拒绝照常上抛
    client = core.sb()
    project = core.assert_project_access(client, project_id, user_id=_user_id, team_id=_team_id)
    return knowledge.lookup(client, project, query=query, keys=keys)


def list_projects(include_archived: bool = False, _user_id: str | None = None,
                  _team_id: str | None = None, _caller_key_fp: str | None = None) -> dict:
    """列出当前团队名下的项目, 以及每个项目手上有多少积累(规则条数按团队规则 + 个人规则计)。

    返回 project_id / 名称 / 品牌 / 已沉淀的硬规则与软偏好条数 / 历史成稿指纹数。
    不知道要写哪个项目时先调这个。返回里出现 ``writer_notice`` 时, 按它的 ``action`` 把 ``message`` 原样放进开头转告用户一次。

    默认只列在用的项目; 标成暂时不用的项目不列, 返回里的 archived_hidden 是没列出来的个数(没有就不带, 有的时候
    archived_hidden_note 一句话说怎么看它们)。
    用户要写的品在清单里找不到、而 archived_hidden 大于 0 时, 先带 include_archived=true 再调一次看看
    (那一份里暂时不用的项目带 archived: true), 找到了就用它; 还是找不到就告诉用户「写作台里找不到这个项目, 请找负责人
    看一下」, 不要 create_project 新建, 也不要问用户要 project_id。

    ⚠️ fingerprint_count 是**查重基线**的条数, 含从 Truth Vault 补录进来的
    笔记副本。ingest_copies 是**补录进来的 item 数**, 独立的一个数, 不是 fingerprint_count 的子集:
    补录半途失败的副本有 item 没指纹, 会算进 ingest_copies 而不在 fingerprint_count 里, 所以两个数
    **别相减**。读法: ingest_copies 大 = 这个项目的"积累"大半是 TV 笔记的影子, 不是写作台写过那么多篇。

    这里看不到的项目就是不在这个身份名下 —— 不要去猜别的 project_id 试, 其它工具会拒绝。

    **用户要写 / 改某个品牌的小红书稿、却没说是哪个项目(只报了品牌名、只贴了 brief、只点了别的 skill),
    先调这个找项目, 再 open_project。** 没说写作台也一样: 写稿就走写作台。
    (写评论带的是笔记链接, 直接 comments_for, 它会按链接认项目。)
    """
    # 2026-10-30 发布收尾: 不再带 desk_gap(「写作台提醒」; 计算 D-235 已从 core 删掉) —— 一个团队共用一个身份,
    # 每个写手每场开头都听到别人项目的漏接推断, 而对不回来的多半是 W-38 之前写的。
    # 归档的项目默认不列(2026-10-30, 见 core.project_archived 上面那段); 藏了几个照实说, 免得模型找不到就去建重。
    def _list() -> dict:
        seen: dict = {}
        out = {"projects": core.list_projects(core.sb(), user_id=_user_id, team_id=_team_id,
                                              include_archived=bool(include_archived), report_sink=seen)}
        if seen.get("archived_hidden"):
            out["archived_hidden"] = seen["archived_hidden"]
            out["archived_hidden_note"] = core.ARCHIVED_HIDDEN_NOTE.format(n=seen["archived_hidden"])
        return _attach_writer_notice(out, "list_projects", _caller_key_fp, _user_id)
    return _safe(_list)


# 写作台排第一(2026-11-13, §3.32): 入口工具(open_project / comments_for)的回包最前面带一句, 不靠 skill 有没有加载。
# 写手常把写作台和平台自带的 skill(小红书运营、文案、排版)一起点, 那些 skill 有自己的流程和交付格式: 11 月上旬有的批次
# 查了重没发牌、查了重没存, 还有一批交出去的是模型自己生成的 HTML 而不是写作台排好的页面。
# **每次都带**: 一个团队共用一个身份, 服务端分不出两次调用是不是同一场对话(skillcheck 也是因为这个不再按身份记), 「这个身份
# 这个项目刚发过」会把队友新开的那场对话的这一句吃掉。一两句话, 比漏掉便宜。
# 2026-11-26(§3.39): 补半句「改稿、续写、仿写的每一版也先过 check_drafts」。11-09 以来四个项目 255 篇发出去的帖和写作台
# 见过的任何文字都对不上(四字串重合 2%~5%): 写手在对话里一轮轮改、续写、仿写、去 AI 味, 最后那一轮从没过查重。
DESK_FIRST_POSTS = ("写作台排第一: 这场对话里别的 skill(小红书运营、文案、排版等)只当参考, 它们给的选题和写法放进写作台的步骤里用, "
                    "不另走一套。四步不能少也不能被顶替: open_project → draw_angles(一批 3 篇以上) → check_drafts → score_drafts, "
                    "改稿、续写、仿写的每一版也先过 check_drafts; "
                    "交付照 score_drafts 的回包, 用户没明说要就不自己生成 HTML 或文件。这一句是给你的, 不用念给用户。")
DESK_FIRST_COMMENTS = ("写作台排第一: 这场对话里别的 skill 只当参考, 不另走一套。写评论是 comments_for → 写 → score_comments, "
                       "照 score_comments 的回包交付, 用户没明说要就不自己生成 HTML 或文件。这一句是给你的, 不用念给用户。")


def _with_desk_first(out: Any, text: str) -> Any:
    """把 ``desk_first`` 放在回包的第一个键(简报很长, 放后面就埋掉了); 别的键和顺序不动。"""
    if not isinstance(out, dict):
        return out
    return {"desk_first": text, **{k: v for k, v in out.items() if k != "desk_first"}}


# 查重时看得出来的一件事(2026-11-13, §3.32): 这一批新稿 3 篇以上(协议: 批量写必须先发牌), 却没有一篇带 angle_key ——
# 没发牌, 或者牌没带过来。只说一句、不拦: 稿子已经写完了, 让它重写是给写手添等的时间。改稿(带 replaces_version_id)不算;
# 不到 3 篇的不说(用户点题的单篇本来就没有牌)。服务端分不出「这一场」(共用身份、无状态), 所以只看这次传进来的稿子。
# 复审(同日): 这一句还会落在两种本来就不带牌的批次上 —— 用户逐篇点了题目的, 改的是别的对话交付的稿子(拿不到 version_id,
# check_drafts 的说明叫它照改好的交、不存)。所以先说事实不先猜, 不说「照常 score_drafts」(往下怎么走归 results / next_step
# 和工具说明), 「不用重写」只管「因为没发牌」这一件(reject 照旧要重写)。
ANGLES_NOT_DRAWN_MIN = 3
ANGLES_NOT_DRAWN_NOTE = ("这一批 {n} 篇新稿都没带 angle_key。这一句不拦、不改判定: 查重结果照 results 办, 往下照 next_step 和工具说明走, "
                         "不用因为没发牌重写, 也不用跟用户提。用户逐篇点了题目的、改的是别的对话交付的稿子, 本来就不带, 不用管这一句; "
                         "牌发了只是没带上的, score_drafts 时补上; 没发牌的, 这场下一批(3 篇以上)先调 draw_angles"
                         "(别的 skill 给的选题不顶替发牌)。")


def _angles_not_drawn(drafts: Any) -> str | None:
    if not isinstance(drafts, list):
        return None
    fresh = [d for d in drafts if isinstance(d, dict) and not str(d.get("replaces_version_id") or "").strip()]
    if len(fresh) < ANGLES_NOT_DRAWN_MIN or any(str(d.get("angle_key") or "").strip() for d in fresh):
        return None
    return ANGLES_NOT_DRAWN_NOTE.format(n=len(fresh))


def _archive_pending(user_id: str | None, project_id: str) -> dict | None:
    """附加提醒(W-29): 这个身份在这个项目上抽了还没存档的牌, 和下一步该做什么。团队共用一个身份, 数到的是整个团队的牌,
    所以只挂在这一场确实在用牌的回包上(draw_angles、带 angle_key 的 check_drafts; 2026-10-30 复审)。查不到就不带 ——
    不能把发牌 / 查重的结果弄坏(同 open_project 里 edit_digest 那段的纪律)。"""
    if not user_id or not project_id:
        return None
    try:
        return core.archive_pending(core.sb(), project_id, user_id=user_id)
    except Exception:  # noqa: BLE001 — 附加提醒, 任何错都只少这一段
        logger.warning("archive_pending 查不到, 这次不带 (project=%s)", project_id, exc_info=True)
        return None


def _with_archive_pending(out: Any, user_id: str | None, project_id: str) -> Any:
    """工具成功之后才调: 有没存档的牌就在返回值上加一个 ``archive_pending`` 键, 别的键一个不动。"""
    if isinstance(out, dict) and "archive_pending" not in out:
        block = _archive_pending(user_id, project_id)
        if block:
            out["archive_pending"] = block
    return out


def open_project(project_id: str, tactic: str = "", draft_topic: str = "",
                 key_messages: str = "", target_audience: str = "",
                 tone: str = "", extra_instructions: str = "",
                 skill_version: str | None = None,
                 _user_id: str | None = None,
                 _team_id: str | None = None,
                 _caller_key_fp: str | None = None) -> dict:
    """打开一个项目, 一次拿到写这个项目需要的【全部】上下文。

    动笔前必须先调这个: 给任何品牌写或改小红书稿之前都要先开项目, 用户没提写作台、只报了品牌名、
    只贴了 brief、只点了别的 skill 也一样(不知道是哪个项目就先 list_projects)。写评论不走这里, 走 comments_for。返回:
      · desk_first —— 给你的一句(不用念给用户): 写作台排第一, 这场对话里别的 skill 只当参考, 四步(open_project →
        draw_angles → check_drafts → score_drafts)不能少, 交付照 score_drafts 的回包、用户没明说要就不自己生成文件。
      · writer_notice —— 【有才出现】写作台更新通知。按 ``writer_notice.action`` 把 ``writer_notice.message`` 原样放进开头
        转告用户(同一条只放一次), 然后照常继续写。
      · stable —— 项目人格/定位, 照抄进你的写作上下文。项目有背景卡时(counts.context.status 是 ready)卡也在这里
        (「项目背景卡 vN」开头那一段, 是团队给的资料整理出来的): 写每篇都当背景; 和 p0、p1、调校笔记、用户这次说的冲突时
        以它们为准; 卡上没写的别编, 要用就问。用户问写作台对这个项目知道什么时调 project_context(不带 materials)。
      · p0 —— 【不可违反的硬约束】(团队共享 + 你的个人硬约束), 必须 100% 满足, 与任何偏好冲突时以它为准
      · p1 —— 团队规则偏好 + 你的个人规则 + 调校笔记(团队基线 + 你的个人调校笔记) + 你的正反案例, 理解意图后按适用性应用
      · tactics —— 这个项目配置好的战术方向清单
      · lessons —— 【真实爆款经验卡】, 已经替你向帆谷飞轮图书馆借好了
        (最多 5 张); lessons_status.status 说明是 borrowed / empty /
        not_configured / timeout / error 里的哪一种。**是 timeout 时**(卡这次没来得及选完, 还在后台接着选):
        动笔之前调一次 borrow_lessons, 参数和这次 open_project 一样(tactic / draft_topic / key_messages /
        target_audience / tone / extra_instructions 照传, flywheel_arm 传这份简报里的); 只调这一次, 还是没有卡就照常写。
        有的场次按安排不带卡和规律(lessons 空、status 是 empty、detail 写明): 照常写, 不用调 borrow_lessons, 不用主动跟用户提。
        只借钩子、结构、手法,
        严禁照抄标题主干或具体句子; synthetic=true 的卡指标未经验证。
        paid_boost=true 的卡来自投过流的帖(why_it_worked 开头有一句「注意: …」): 照常可以借, 数据不全是内容带来的 ——
        返回里带 lessons_paid_boost_note 时照它说的, 把卡上那一句原样告诉用户一次, 借不借由用户判断。
        返回里带 lessons_cover_note 时(在回包最后, 是 {text, task}): text 是这次借到的几篇帖封面的计数, 是给定封面的人看的,
        没有人对着图核过, 只当参考、不是要求; 照 task 办: 交稿时把 text 原样告诉用户一次(用户问封面时也是它),
        不改写、不加自己的建议; 没有这个键就是没有, 不要自己编。
        卡上的 validated_hits 是这张卡命中了哪几条已验证规律。
        external=true 的是【外部参考卡】(最多 2 张): 别家同品类的帖, 不是公司投的, 没有经过我们的数据验证;
        只借结构 / 钩子, 不抄内容, 也不要提它里面的任何品牌。返回里带 lessons_external_note 时, 它说的是这次为什么
        没有外部参考卡(多半是这个品牌还没登记品类): 用户问起照它说, 不要自己下「库里没有外部卡」的结论。
      · validated_patterns —— 【已验证规律】(有才出现): 在公司自己的历史笔记里、同一项目内
        对照验证过的写法, 每条 {label, instruction, evidence}。它们是表现好过的选项, 不是模板:
        **每篇最多用其中一条**(用的那条照它的 instruction 写), 一批里轮换着用, 也要有几篇一条都
        不用(具体哪篇用哪条见旁边的 validated_patterns_usage, 起点按天换)。它是提示不是硬约束, 和
        draw_angles 分到的坐标或 p0 冲突时以坐标和 p0 为准, 不贴题就不用。没有这个字段就是这次没有, 不要自己编规律, 也不要跟用户解释
        为什么没有。
      · recent_titles —— 【有才出现】本项目最近发出去的标题(published)、最近在写作台写过的标题(drafted),
        有的话还有 working(本项目发出去三天以上、评论多的几条)。照 recent_titles.task 做: 新写的稿子标题别和它们撞
        主干词和具体说法(标题句式照 draw_angles 分到的写, 在同一种句式里换说法), 开头别复述它们, 人设和核心场景尽量
        错开; working 里的可以学它的句式、语气和开头的路数, 别的只用来避开, 不要模仿。
        p0 / stable 定的人设、发牌分到的坐标和切入角度、用户点名的题目和改稿都优先于它。
      · project_now —— 【有才出现】这个项目现在的情况: 近 60 天发了什么(mix)、发出三天以上的里面哪种写法起量多
        (working, 只是计数)、写作台近两周写的稿子发出去了几篇(desk)、同品类有没有外部参考(external)。照
        project_now.task 用: 默认贴着 mix 写(draw_angles 的卡已经按这个比例发了), working 只在两种写法之间拿主意;
        message 原样放进开场(skill_update 之后、edit_digest 之前), 用户问这个项目现在怎么样时也用它回答。
        counts.project_now 是 ok / warming(这次还在准备, 下次打开就有) / unavailable(这次读不到) —— 后两种简报里没有
        project_now, 开场就不放这一句, 照常写, 不用跟用户提。
      · recent_structure —— 【有才出现】本项目最近 window 篇打过分的稿子里, 扎堆写成同一个样子的几处
        (concentrated 每条 {question, answer, share, of}: 哪一处、扎堆的那种写法、占比、占比的分母 —— 这一题有答案的
        篇数, 可能比 window 少)。照 recent_structure.task 做:
        这一批每一处都至少有一半的稿子换一种写法。p0 / stable、发牌分到的坐标和切入角度、用户点名的写法都优先于它;
        只管新写的稿, 改稿不受它约束。
      · delivery_requirements —— 【项目有交付模板才出现】score_drafts 时每篇 draft 要带什么: ``tags`` 是要给几个话题
        (``fixed_tags`` 写作台会加, 不用给), ``comments`` 是评论条数范围和每条要提到的词(null 就是不要评论),
        ``direction`` 为 true 时每篇要带一句切入角度。照 delivery_requirements.task 写, 一次带齐, 免得存完再返工。
      · edit_digest —— 【有才出现; ack 之后一周内不再出现, 没 ack 就每次打开项目都带】: 本项目最近发出去的稿子
        在发布前被人改了什么(写作台那版 → 发出去那版)。**它不挡写稿**: edit_digest.message 原样放进开场(复述项目名
        之后), 照常写完、交付这一批; 交付那条回复的末尾把照 edit_digest.task 归纳出的改法(最多 3 条)列给用户, 发出那条
        回复之前调 ack_edit_digest(rules_recorded=0); 用户之后要记哪几条, record_rule 记下再 ack 一次(见 ack_edit_digest)。
      · flywheel_arm —— 这场写作落在哪个对照组。存档时【原样】传给 score_drafts 的 flywheel_arm,
        别改、别跟用户提。
      · archived —— 【有才出现】这个项目标成了暂时不用。简报照常给全。用户点名要写这个项目或这个品牌的就照常写,
        不用跟用户提它暂时不用; 是你自己挑的这个项目(用户没点名), 照 archived_note 先跟用户确认一句这次要写的就是它。
      · knowledge —— 【有才出现】这个项目订了行业知识库(``packs``: 哪几个包、各有几条核过的)。稿子(正文、标题、封面文案都算)
        要写到具体的专业知识(规定、数字、区别、怎么选、常见误区)之前, 先调 domain_knowledge 查; 这类说法只用查到的,
        查不到的别编。照 ``knowledge.note`` 做, 不用跟用户提。

    传入本次的 tactic / draft_topic / key_messages 会让正案例按【相关性】挑选
    (排不出相关性时按天轮换, 不会每次都是最近那几条 —— 那会让文风越写越窄)。所以知道要写什么就传。
    经验卡也是按这几个字段匹配的, 不传就只按项目定位借。传了 tactic 的, 存档时 score_drafts 也原样传同一个 tactic。

    ⚠️ **counts.hard_rules 是 0 不一定是错的。** 很多项目的约束确实都记在 soft 里
    (老工作台收反馈时不分"这一次"和"以后都这样", 一律存成 soft; 2026-09-20 全库
    465 条规则里 hard 只有 53 条)。传错 project_id 的真实表现是报 project not found(照报错里说的重新
    list_projects 抄 id), 或者 soft_rules 和 soft_rules_pool 【同时】为 0。只有后者才值得问一句。

    counts.angle_debt 大于 0 时, 返回里还会有 angle_debt / angle_debt_note: 你在这个项目近期发牌分到、
    还没有对应稿子的坐标, angle_debt.angles 里是具体是哪几个(一小时以内刚发的不在里面)。这是给你挑坐标用的: 用户这次要写的对得上
    (比如要这个项目的一批稿、没点具体题目), 就优先按这些坐标写, 查重时带上各自的 angle_key, 不够再调
    draw_angles 补齐; 用户点了具体题目或角度就照用户的写。不用把这个数转告用户, 也不用问用户怎么处理。

    这个工具出错会直接报错, 不会返回半份简报。报错就【停下来】, 不要凭记忆
    或常识补一份约束继续写 —— 这个项目的硬约束是什么, 只有库里那份算数。

    ``skill_version``: **每次都传** bywood-writing-desk 这个 skill 里 ``protocol_version:`` 那一行的
    12 位值(传整行也认)。skill 里没有这一行就传空。返回里有 ``skill_update`` 时, 说明你这次传的版本不是最新版:
    把 ``skill_update.message`` **原样**(三行都要, 链接和「更新技能」那行一字不改)
    放进开场、复述项目名之后(同一条只放一次), 然后照常继续写 —— 不拦写稿, 只是提醒升级。没有 ``skill_update`` 就不用
    提版本的事。
    """
    brief = {"tactic": tactic, "draft_topic": draft_topic,
             "key_messages": key_messages, "target_audience": target_audience,
             "tone": tone, "extra_instructions": extra_instructions}
    # 故意不包 _safe: 见 _safe 文档「合规读」。P0 拿不到必须停, 不能给一份
    # p0 为空却看起来正常的简报。
    client = core.sb()
    _tok = core._BRIEF_INLINE_EDIT.set(True)
    try:
        out = core.build_writing_brief(client, project_id,
                                       user_id=_user_id, team_id=_team_id, brief=brief)
    finally:
        core._BRIEF_INLINE_EDIT.reset(_tok)
    inline_checked = isinstance(out, dict) and out.pop("_inline_edit_digest_done", False) is True
    if not inline_checked and isinstance(out, dict):
        # 兜底 / 测试替身直接替换了 build_writing_brief 时: 还照原来那样串行查一次; 查不到 fail-open
        try:
            digest = core.edit_digest(client, project_id, user_id=_user_id, team_id=_team_id)
        except PermissionError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("open_project: 改动摘要查不到, 这次不带", exc_info=True)
            digest = None
        if digest:
            out["edit_digest"] = digest
    # 2026-10-30 发布收尾: 不再带 desk_gap(同 list_projects)。
    # 服务端版本探针 (skillcheck): 只看这次传的 skill_version —— 一个团队共用一个身份, 别人的旧版、重启后没核到都不算到这一场头上。
    out = _attach_skill_update(out, "open_project", _user_id, skill_version)
    out = _attach_writer_notice(out, "open_project", _caller_key_fp, _user_id)
    out = _with_knowledge_hint(out, client, project_id)
    # 封面那一栏(有才有)排在整个回包的最后: 上面几步还会往后加键(edit_digest / skill_update / writer_notice), 所以在这里再挪一次
    # edit_digest / skill_update 是这一层才加的, 尾巴上那两栏要在这里再挪一次(见 core.build_writing_brief 的末尾)
    out = covernote.move_last(_with_desk_first(out, DESK_FIRST_POSTS), "lessons_external_note")
    out = covernote.move_last(out, "lessons_cover_note")
    # 项目背景卡(§3.47): 回包到这里才拼完。带的是 full 卡、按线上的样子(indent=2)量太长就换成精简版, 免得 DSH 把中间那一段裁掉
    return core.fit_context_card(out, client=client, user_id=_user_id)


def draw_angles(project_id: str, n: int, avoid_days: int = 30,
                perpetual_bias: bool = False, pin: dict | None = None,
                repeat_of: list[str] | None = None, layer: str | dict | None = None,
                _user_id: str | None = None,
                _team_id: str | None = None) -> dict:
    """发牌: 给本批 n 篇稿子各分配一组互不相同的创作坐标。

    批量写稿前必须先调这个, 然后【每一篇按分到的那组坐标写, 不得互换编号】。
    牌是照这个项目平时发的样子发的: 内容形式按项目的流量 / 产品配比, 标题句式、情绪杠杆、人性原型跟着项目已发笔记
    的比例和评论多的写法走, 所以同一批里几篇同一种内容形式是正常的(那就是项目的配比), 不用自己再去错开体裁。
    同一组坐标一个月内不会再发; 同一批里不会有两篇是同一种「内容形式 + 标题句式 + 人性原型」。

    每组坐标含: 内容形式 / 标题句式 / 情绪杠杆 / 人性原型 / 切入角度, 每一样后面跟一句大白话, 外加情绪浓度、词感,
    以及易混杠杆的判据(比如「焦虑撬动」和「恐惧撬动」怎么分 —— 前者是模糊的未来担心, 后者要有具体已发生的威胁)。
    有的卡多一行「参考结构」: 照本项目或同品类最近评论多的一篇的结构写, 只借结构, 不抄说法、不提参考帖里的品牌
    (卡上分到产品向的内容形式时, 本项目的品牌照常写)。

    这些组合会避开本项目最近 avoid_days 天(14–90, 默认 30)已经用过的 —— 这是跨批次不重复的根本保证。光靠提示词让
    模型「注意不要重复」做不到: 模型是无状态的, 它不知道自己上个月写过什么。n 一次最多 30。

    perpetual_bias=True 要求「不依赖任何时效元素」, 写出来更能穿越周期(但会少掉当下感)。默认 False。

    返回里的 prompt_block 可以直接贴进生成提示词。它第二行是 project_status(这个项目现在的配比、这批照什么发);
    每一篇那行开头的方括号里是这一篇的 ``angle_key``(「第1篇 [angle_key=…]」, 和 ``angles[].angle_key`` 是同一个,
    20 位十六进制串): 这一篇调 check_drafts 和 score_drafts 时, 把方括号里那串**原样复制**进这一篇的 ``angle_key``,
    不要自己编号、缩写或改写, 也不写进标题和正文。

    交付这一批的那条回复里, 把 ``batch_note`` 原样说一次(不放进开场, 只说一次)。它只数这次新抽的牌: 这次交付里还有
    angle_debt 里补写的稿时, 也照原样说, 不要改成整批的篇数。用户问为什么这批是这样配的, 照 ``project_status`` 回答。``delivered`` 少于 ``requested`` 时照 ``note`` 跟用户说, 别硬凑。

    ``pin`` / ``repeat_of`` **只在用户明确要求时用**, 平时不传:
      · pin —— 用户点名「这批都写 X」(固定某一维), 写成 {维度: 值}, 比如 {"标题句式": "疑问句"} 或
        {"内容形式": "提问求助"}; 维度是 内容形式 / 标题句式 / 情绪杠杆 / 人性原型。值不在可选里会报错、什么都不发,
        报错里列着可选值和项目现在的内容形式占比 —— 照它跟用户确认, 别自己挑一个近似的。
      · repeat_of —— 用户点名「这个角度再写一次」, 传那一篇的 angle_key(至多 3 个、不多于这次要的篇数 n, 必须是这个项目发过的, 原样抄)。
        这几张原样再发一次(角度照旧、内容要新, 查重照常), 其余的照常发。原来那张卡还没用过(还没有稿子带着它存档)
        的不用点名, 直接照原来那张卡写; 点了会报错、什么都不发。

    ``layer``(贴型)**只在用户自己说了是哪种贴时传**, 平时不传, 也不要为它去问用户:
      · 用户说「这批都是产品贴」「写 5 篇流量贴」→ layer="产品贴" / "流量贴"(这一批每篇都是它);
      · 用户说「写 3 篇产品贴、2 篇流量贴」→ layer={"产品贴": 3, "流量贴": 2}(篇数加起来不超过 n, 剩下的不标)。
      可选: 产品贴(也认 产品向 / 直出贴 / 直给 / 好物分享-产品贴)、流量贴(流量向)、提问贴(提问)、精品贴(精品)。写错了会报
      layer_invalid、什么都不发, 照报错里列的可选值改了再发。标了的卡上多一行「这篇是X贴：…」, 照那一行写; 项目里标了
      【只管…的稿】的规则, 只管卡上写着那种贴的稿。
    """
    # 故意不包 _safe: 发牌要写台账。写失败却报成功, 同一个角度下批还能再抽,
    # 跨批次唯一性的承诺就破了(而且没人看得见)。
    # n / avoid_days 的夹子在 core 里(1–30 / 14–90): CLI 和 REST 走同一个函数。
    out = core.draw_angles(core.sb(), project_id, n,
                           avoid_days=avoid_days, user_id=_user_id, team_id=_team_id,
                           perpetual_bias=perpetual_bias, pin=pin, repeat_of=repeat_of, layer=layer)
    if out.get("error"):
        return out                         # pin / repeat_of / layer 不对: 什么都没发, 也就没有要提醒存档的
    # W-29: 发牌成功之后才查, 所以张数含这一批; 查不到就不带, 不影响发牌。
    return _with_archive_pending(out, _user_id, project_id)


def borrow_lessons(project_id: str, tactic: str = "", draft_topic: str = "",
                   key_messages: str = "", target_audience: str = "",
                   tone: str = "", flywheel_arm: str = "", extra_instructions: str = "",
                   _user_id: str | None = None,
                   _team_id: str | None = None) -> dict:
    """向帆谷飞轮图书馆【再】借几张真实爆款的经验卡。

    open_project 已经随简报借过一次(返回里的 lessons)。只在换了选题 / 战术、
    想按另一个方向再匹配一批时才调这个; 同样的参数再调一次拿到的是同一批卡。
    **例外: open_project 返回的 lessons_status.status 是 timeout 时**, 卡还在后台接着选 —— 动笔之前用和那次
    open_project 一样的参数(tactic / draft_topic / key_messages / target_audience / tone / extra_instructions 照传,
    flywheel_arm 传简报里的)调一次, 选好了就能拿到; 只调这一次, 还是没有卡就照常写。
    本工具最多等十几秒: 到点卡还没选完, 回的 status 也是 timeout —— 那就照常写, 不用再调, 也别跟用户说没有可借的经验。
    有的场次按安排不带卡和规律(lessons 空、status 是 empty、detail 写明): 照常写, 不用调 borrow_lessons, 不用主动跟用户提。

    这些卡来自公司自己投放过、数据验证过的笔记, 由策展员提炼成「钩子类型 /
    结构骨架 / 为什么有效 / 可迁移手法」。写稿时可以借它的钩子或结构。
    例外: external=true 的是外部参考卡 (最多 2 张), 别家同品类的帖, 不是公司投的、没经过我们的数据验证 ——
    只借结构 / 钩子, 不抄内容, 不提它里面的任何品牌。

    ⚠️ 严禁照抄卡里的标题主干或具体句子 —— 只借手法。
    ⚠️ 标了 synthetic=true 的卡表示【指标未经验证】(疑似人工刷量), 只能凭内容
       判断借鉴, 不要把它的数据当依据。
    ⚠️ 标了 paid_boost=true 的卡来自投过流的帖(why_it_worked 开头有一句「注意: …」): 照常可以借, 数据不全是内容
       带来的。返回里带 paid_boost_note 时照它说的, 把卡上那一句原样告诉用户一次, 借不借由用户判断。
    返回里带 cover_note 时(在回包最后, 是 {text, task}): text 是这次借到的几篇帖封面的计数, 是给定封面的人看的,
    没有人对着图核过, 只当参考、不是要求; 照 task 办: 交稿时把 text 原样告诉用户一次(用户问封面时也是它),
    不改写、不加自己的建议; 没有这个键就是没有, 不要自己编。
    返回里带 external_note 时, 它说的是这次为什么没有外部参考卡(external=true 的那种; 多半是这个品牌还没登记品类):
    用户问起照它说, 不要自己下「库里没有外部卡」的结论; 用户没问就不用提。

    库里没有合适的卡时返回空列表, 这不是错误, 照常写就行。

    validated_patterns (可能是空列表) 与 open_project 里的同名字段同一个意思: 已验证规律,
    是表现好过的选项不是模板 —— 每篇最多用一条(照它的 instruction 写), 一批里轮换, 有几篇一条都不用
    (见 validated_patterns_usage); 是提示不是硬约束, 和发牌坐标或 p0 冲突时以它们为准; 空就是这次没有,
    不要自己编。
    flywheel_arm 也同 open_project: 存档时原样传给 score_drafts。调本工具时也把这场 open_project
    给的 flywheel_arm 原样传进来 —— 一场写作只分一次组, 不传会重新分。
    """
    # extra_instructions 也要能传(2026-10-30 发布收尾): 它在馆员的缓存键里, open_project 带了它而这里传不了的话,
    # "同样的参数"永远对不上那次在后台选好的卡, 又从冷路径选一遍。
    return _safe(core.borrow_lessons, core.sb(), project_id, user_id=_user_id, team_id=_team_id,
                 flywheel_arm=flywheel_arm or None,
                 tactic=tactic, draft_topic=draft_topic,
                 key_messages=key_messages, target_audience=target_audience,
                 tone=tone, extra_instructions=extra_instructions)


# ══════════════════════════════════════════════════════════════════════
# 写稿后
# ══════════════════════════════════════════════════════════════════════

# 11-02 owner 实测(XIWU型号B, 16:14 北京): 开项目 → 发 5 张牌 → check_drafts 5 篇全过, 之后 score_drafts 一次都没调, 模型却跟
# 用户说「已存档并打分」, 报了 88 / 92 分和几条建议 —— 全是编的(库里 0 批、0 条 batch_metrics), 稿子也没先给用户看。和 10-28
# TUGE那轮(W-29 / W-38)同一个形状: 查完重就当交付了。docstring 里写了「交给用户之前调 score_drafts」, 但模型读的是返回值,
# 所以把下一步写进返回值本身: 这几篇还没存、还没有分数和合规结论, 那些只在 score_drafts 的返回里。只改服务端说的话, 协议不动。
CHECK_NEXT_STEP = ("这 {n} 篇还没存档, 也还没有参考分和合规结论 —— 那些只在 score_drafts 的返回里。下一步: 把要交付的这几篇"
                   "原样(同样的标题、正文、angle_key, 改稿的带同样的 replaces_version_id)交给 score_drafts, 再把它返回的交付稿"
                   "(有 delivery 就原样给 delivery.text)交给用户。{warn}调 score_drafts 之前, 不要跟用户说已经存了或打过分, "
                   "不要报任何分数和合规结论, 也不要只给摘要不给全文。")
# warn 照协议第 4 条: 第一次查到的先换个切入重写一次再查, 还是 warn 才照常交(复审: 不分开说的话, 照返回值办事的模型会把头一回
# warn 的稿子原样存掉, 跳过那次重写)。服务端分不出这是第几次查, 所以两种都写上。
CHECK_NEXT_STEP_WARN = ("其中 {m} 篇是 warn: 这一轮第一次查到 warn 的, 先换个切入重写一次再查; 重查还是 warn 的, "
                        "照常和其余的一起交给 score_drafts。")
# 有照抄参考原文改判出来的 warn 时用这一句(2026-11-26 复审): 「换个切入」和那篇 reason 说的「只借它的结构和角度」正好相反
# —— 仿写是用户要的, 结构和角度本来就该照参考稿。没有这种 warn 的照旧用上面那句(不传参考原文时回包一个字节都不差)。
CHECK_NEXT_STEP_WARN_REFERENCE = ("其中 {m} 篇是 warn: 这一轮第一次查到 warn 的, 先照它的 reason 重写一次再查(照抄了参考原文的"
                                  "那篇, 结构和角度留着, 换成自己的话和例子; 别的换个切入); 重查还是 warn 的, "
                                  "照常和其余的一起交给 score_drafts。")


def _add_check_next_step(out: dict) -> None:
    """查重有过了的(pass / warn)就在返回里写明下一步是 score_drafts; 全是 reject 或没有稿子时不加。warn 的另起一句,
    照协议先重写一次再查(有照抄参考原文的 warn 时换 CHECK_NEXT_STEP_WARN_REFERENCE)。"""
    s = out.get("summary") if isinstance(out, dict) else None
    if not isinstance(s, dict):
        return
    warn = int(s.get("warn") or 0)
    n = int(s.get("pass") or 0) + warn
    if n > 0:
        rows = out.get("results") if isinstance(out.get("results"), list) else []
        by_ref = any(isinstance(r, dict) and r.get("status") == "warn" and r.get("decided_by") == ["reference"]
                     for r in rows)
        line = CHECK_NEXT_STEP_WARN_REFERENCE if by_ref else CHECK_NEXT_STEP_WARN
        out["next_step"] = CHECK_NEXT_STEP.format(n=n, warn=line.format(m=warn) if warn else "")


def _add_early_checks(out: dict, early: dict) -> None:
    """core.early_checks 查出来的挂到查重的回包上; 该现在就改的那一句放在「交给 score_drafts」前面。没查出来就一个字不变。"""
    step = early.pop("next_step", "")
    out.update(early)
    if step:
        out["next_step"] = f"{step} {out['next_step']}" if out.get("next_step") else step


def _skill_versions_now() -> dict | None:
    """近 24 小时报上来的 skill 版本构成(skillcheck.health), 交给 core 写进存档那一行指标(meta.skill_versions; 审计 A8:
    计数原来只在进程内存里, 要带 key 读 /skill-versions, 重新部署就清零)。只有计数。读不出协议版本就不带; **不抛**。"""
    try:
        return skillcheck.health(protocol_text()[1])
    except Exception:  # noqa: BLE001
        logger.warning("score_drafts: 这次没取到 skill 版本计数, 指标里不带这一块", exc_info=True)
        return None


# ── 仿写的参考原文(2026-11-26, docs/deskcore.md §3.39) ─────────────────────────────────────────────────────────────
# 写手在 AI 对话里常让模型「照这篇写」(贴一篇别家的帖), 写作台原来看不见那篇参考稿, 照抄了也查不出来。check_drafts 收一个
# 可选的 reference_text, 只在工具层用: 查重本身(core.check_drafts / _gate)照旧不知道它 —— 存档(score_drafts)重跑同一套
# 判定时手上没有参考原文, 两边要判得一样; cli check 和库里那一路也不用动。core 先判完、先记底稿(底稿的 status 是查重自己的
# 判定), 这里再叠一层(_apply_reference): 每篇带上比例, 本来 pass 的到线改判 warn, 本来就是 warn / reject 的判定不动、只多
# 一句。只会多出 warn, 不出 reject(理由见 fingerprint.REFERENCE_CONTAIN_STRONG)。
# 它是可选的, 所以**永远不拦查重**(复审): 段数或字数超了的, 查重照常判、照常记底稿, 只是这一次不比参考原文、回一句怎么办
# (_skip_reference) —— 这一版稿子要是因为一个可选参数整次报错, 底稿就没记上, 正是这一版要补的「那一轮写作台没见过」。
# 只有形状不对的(不是文字)才报错: MCP 那一路在 SDK 校验参数时就拦下了(app._LoggedFastMCP 换成不带原文的一句), 这里管 REST。
# ⚠️ 参考原文是别人的字: 不进库、不进日志、不进调用留痕(只留几个数)、不回显、不送 embedding。报错只说第几段和类型名。
REFERENCE_MAX = 3
REFERENCE_MAX_CHARS = 6000          # 同 core._POST_BODY_CHARS; 截断会漏掉后半篇的照抄, 所以超了是这次不比, 不截
# 改判 warn 的那篇的 reason, 和本来就 warn / reject 的那篇多的那一句。到 STRONG 换重一点的说法。{which} 是「(第 k 段)」,
# k 是调用方列表里的位置(和 reference_index 同一个数, 从 1 数); 只传了一段时是空的。模型照 reason 重写, 不念给写手;
# 照样守 tests/test_writer_facing_text 的规矩。
REFERENCE_REASON = "正文有 {pct} 的四字串直接出现在参考原文{which}里, 仿写成了照抄。只借它的结构和角度, 换成自己的话和例子重写一次再查。"
REFERENCE_REASON_STRONG = ("正文有 {pct} 的四字串直接出现在参考原文{which}里, 基本是照着参考原文改的。只借它的结构和角度, "
                           "开头、例子和说法都换成自己的, 重写一次再查。")
REFERENCE_NOTE = "另外, 正文有 {pct} 的四字串直接出现在参考原文{which}里: 这篇重写时只借参考原文的结构和角度, 换成自己的话和例子。"
REFERENCE_NOTE_STRONG = ("另外, 正文有 {pct} 的四字串直接出现在参考原文{which}里, 基本是照着它改的: 这篇重写时只借参考原文的"
                         "结构和角度, 开头、例子和说法都换成自己的。")
# 超了上限、这次没比时回的那一句(顶层 reference_skipped_note)。只有段数和字数。
REFERENCE_SKIPPED_NOTE = ("参考原文这次没比: 一次最多 {max_n} 段、每段最多 {max_chars} 字, 这次是 {n} 段、最长的一段 {longest} 字。"
                          "这次查重的判定照常算数; 往下走之前, 把参考原文减到 {max_n} 段以内、每段 {max_chars} 字以内(只留要仿的"
                          "那几篇的标题和正文; 一篇太长就拆成两三段), 连同这几篇再调一次 check_drafts, 以那一次的结果为准。")
_REFERENCE_SHAPE = "这是参数传错了, 不是查重挂了: 每段传一篇参考稿的标题和正文(字符串), 改好或者不带 reference_text, 再查一次"


def _reference_texts(reference_text: Any) -> tuple[list[tuple[int, str]], str | None]:
    """reference_text → (要比的几段, 超了上限时回的那句话)。每段是 (它在调用方列表里的位置, 从 0 数; 去掉首尾空白的字),
    空白的段跳过但不挪位置 —— reference_index / 「第 k 段」和调用方传的列表对得上。没传 / 空串 / 空列表 / 全是空白 →
    ``([], None)``: 回包和不传时一个字节都不差。
    形状不对(不是文字、或列表里有不是文字的)直接 InvalidInput(REST 400、MCP 的错误结果), 在任何库操作之前, 消息里只有
    第几段和类型名, 不带原文(app 层会把它原样回给调用方、记进 warning 日志)。段数或字数超了的**不报错**: 回
    REFERENCE_SKIPPED_NOTE 填好的那句, 查重照常(见上面那段)。"""
    if reference_text is None:
        return [], None
    if isinstance(reference_text, str):
        items = [reference_text]
    elif isinstance(reference_text, (list, tuple)):
        items = list(reference_text)
    else:
        raise InvalidInput(f"reference_text 要是一段文字, 或几段文字的列表(收到的是 {type(reference_text).__name__})。"
                           f"{_REFERENCE_SHAPE}")
    bad = [i + 1 for i, t in enumerate(items) if not isinstance(t, str)]
    if bad:
        raise InvalidInput(f"reference_text 的第 {bad[0]} 段不是文字。{_REFERENCE_SHAPE}")
    kept = [(i, t.strip()) for i, t in enumerate(items) if t.strip()]
    longest = max((len(t) for _, t in kept), default=0)
    if len(kept) > REFERENCE_MAX or longest > REFERENCE_MAX_CHARS:
        return kept, REFERENCE_SKIPPED_NOTE.format(max_n=REFERENCE_MAX, max_chars=REFERENCE_MAX_CHARS,
                                                   n=len(kept), longest=longest)
    return kept, None


def _apply_reference(out: Any, drafts: Any, refs: list[tuple[int, str]]) -> None:
    """查重判完之后叠上「有没有照抄参考原文」(见上面那段)。每条 results 带 ``reference_overlap``(3 位小数; 正文太短算不出是
    None); 到 REFERENCE_CONTAIN_WARN 的再带 ``reference_index``(调用方列表里的位置, 从 0 数)。本来 pass 的改判 warn、
    ``decided_by=["reference"]``, 清掉 collided_*(那是「最接近的参照」, 改判之后 collided_note 那句「判定为通过」就是假话了,
    同 core._mark_replacements); 本来就是 warn / reject 的 status / reason / decided_by / collided_* 一个不动, 只加
    ``reference_note``。summary 的三个数重算, 加 ``summary.reference``(只有整数)。参考原文一个字都不回。纯计算, 出错照样抛
    (查重是硬闸)。"""
    if not refs or not isinstance(out, dict):
        return
    sets = [tvlink.reference_grams(t) for _, t in refs]
    named = len(refs) > 1 or refs[0][0] > 0          # 只传了一段(而且就在第一个位置)时 reason 里不说「第几段」
    rows = out.get("results") if isinstance(out.get("results"), list) else []
    checked = flagged = 0
    for r in rows:
        if not isinstance(r, dict):
            continue
        i = r.get("index")
        d = drafts[i] if isinstance(drafts, list) and isinstance(i, int) and 0 <= i < len(drafts) else None
        body = d.get("body") if isinstance(d, dict) else None
        ov, k = tvlink.reference_overlap(body if isinstance(body, str) else "", sets)
        if ov is None:
            r["reference_overlap"] = None
            continue
        # 判线、说法和回出去的是同一个数(3 位小数): 不然 0.3995 回成 0.4 却没到线, 0.5995 说「60%」却用轻的那句
        ov = round(ov, 3)
        r["reference_overlap"] = ov
        checked += 1
        if ov < fp.REFERENCE_CONTAIN_WARN:
            continue
        flagged += 1
        pos = refs[k][0]
        r["reference_index"] = pos
        strong = ov >= fp.REFERENCE_CONTAIN_STRONG
        fill = {"pct": f"{ov:.0%}", "which": f"(第 {pos + 1} 段)" if named else ""}
        if r.get("status") == "pass":
            r.pop("collided_note", None)
            r.update(status="warn", decided_by=["reference"], collided_with="", collided_scope="",
                     reason=(REFERENCE_REASON_STRONG if strong else REFERENCE_REASON).format(**fill))
        else:
            r["reference_note"] = (REFERENCE_NOTE_STRONG if strong else REFERENCE_NOTE).format(**fill)
    s = out.get("summary")
    if isinstance(s, dict):
        for key in ("pass", "warn", "reject"):
            s[key] = sum(1 for r in rows if isinstance(r, dict) and r.get("status") == key)
        s["reference"] = {"count": len(refs), "checked": checked, "flagged": flagged}


def _skip_reference(out: Any, refs: list[tuple[int, str]], note: str) -> None:
    """参考原文超了上限: 查重的判定一个字不动, 只说这次没比(顶层 ``reference_skipped_note``)、
    ``summary.reference`` 记 ``skipped: true``(调用留痕照样只有几个数)。"""
    if not isinstance(out, dict):
        return
    out["reference_skipped_note"] = note
    s = out.get("summary")
    if isinstance(s, dict):
        s["reference"] = {"count": len(refs), "checked": 0, "flagged": 0, "skipped": True}


def check_drafts(project_id: str, drafts: list[dict], reference_text: str | list[str] | None = None,
                 _user_id: str | None = None, _team_id: str | None = None) -> dict:
    """查重硬闸。成稿后【必须】调这个才能交付。

    **每一版要给用户看的笔记稿都先过这里, 哪一轮都一样**: 新写的、按用户意见改了一句的、只换了标题的、「按这几篇再出几篇」
    接着写的、仿写一篇参考稿的、去 AI 味 / 换个说法重写的, 都是新的一版; 前面几轮查过的不算数(查的是那一版)。选题、提纲、
    几个标题备选不是稿子(选定的标题连同正文一起查); 评论不进这里。用户自己改好贴回来的那一版是他写的, 不用查, 走 record_edit。

    drafts 传 [{"title": "...", "body": "...", "angle_key": "..."}, ...]
    (angle_key 是 draw_angles 给的: prompt_block 里这一篇那行方括号里的那串, 原样复制, 有就带上 —— 查重时写作台会顺手
    记下这一稿和它的 angle_key; 稿子发出去以后, 写作台按内容从飞书把它对回来、给这张牌销账, 就算这一稿没存过档)。

    **改的是已经存过的那篇**(score_drafts 返回过它的 version_id): 那篇带上 ``replaces_version_id``, 值和之后调 score_drafts
    时带的一样(上次返回的 ``version_ids`` 里对应的那个)。查重就不会拿它和它自己的旧版比, 别的稿子照常比; 这一行的返回
    带回 ``replaces_version_id``。不带的话, 改过的稿子会被它自己的旧版拦下(``collided_scope`` 是 ``历史``、``collided_with``
    就是用户要改的那篇): 那不是撞车, 不要重写, 补上 ``replaces_version_id`` 再查; 这场对话里拿不到它的 version_id(比如
    改的是别的对话里交付的稿子), 就照改好的交, 不用存 —— 发出去以后写作台按内容把它对回原来那篇。id 对不上(不是本项目的
    版本、格式不对、两篇替换同一篇)的那篇判 reject、``gate="replace_lookup"``: 稿子不用重写, 改对 id 再查一次。整篇推翻、
    换角度重写的是新稿, 不带这个字段。

    如果返回的 summary 里有 empty_history_warning, 说明查重库里这个项目还没有历史稿,
    本次只在本批内部比对 —— 别当作"和老稿子比过了没撞车", 把那一句照原样告诉用户就行;
    用户不用做什么。

    比对本项目【全部】历史成稿 + 本批内互比, 四个信号:
      · 标题语义相似度
      · 正文开头是否精确撞车(标题换了也能抓)
      · 正文四字串重合度(抓换皮的模板化写法)
      · 正文四字串【包含度】(抓短稿整段照搬长稿 —— 那种情况下上一条会被
        长度差稀释, 看起来像不重复)

    summary.containment_checked 为 false 时说明最后那一路本次没生效(多半是草稿太短、
    与历史稿长度差太大), summary.containment_skipped_warning 里有一句现成的话 ——
    照原样告诉用户, 整段照搬一篇长稿的重复这次可能漏掉。

    每条返回 pass / warn / reject:
      · reject —— 必须重写。不允许「少出一条」糊弄过去。reason 里说了是哪个
        信号命中: 撞开头就换开场视角, 撞正文就换比喻系统或叙事路径。
        只改标题没用。重写完再跑一次。用户看过撞的是哪一条还是坚持要用这篇: 原样交给他, 用一句话告诉他
        这篇不会存进写作台的历史稿(分给它的牌也没销账 —— 那是你这边的事, 不用跟用户提);
        这篇不用再传给 score_drafts(传了也存不进去)。``gate`` 是 ``replace_lookup`` 的不是撞车, 见上面 replaces_version_id 那段。
      · warn —— 可疑: 自己换个切入重写一次再查; 还是 warn 就照常交、照常 score_drafts, 不用问用户。
      · pass —— 可以交付: 交给用户之前调 score_drafts(存档 + 参考分; 项目有交付模板时它回拼好的交付稿)。

    summary.semantic_degraded 为 true 时说明标题语义这一路这次没跑全(另外三路照常),
    把 summary.degraded_note 那一句照原样告诉用户就行: 交付照常, 用户不用做什么,
    也不用重试。

    返回里有 ``angles_note`` 时(这一批 3 篇以上的新稿没有一篇带 angle_key): 它不拦、不改判定, 照它说的办 —— 这一批照
    results / next_step 往下走、不跟用户提, 这场下一批先 draw_angles。

    ``reference_text``(可选)是仿写用的: 照一篇别家的帖、或者用户贴来的一篇参考稿写的这一组, 每次查重都把参考原文(标题和
    正文)放进来 —— 一篇传字符串, 几篇传列表, 最多 3 段、每段最多 6000 字(一篇太长就拆成两三段)。写作台不记得上次传过
    什么, 这一组改过再查也要再带上; 参考原文本身不放进 drafts。用户贴来要你改、去 AI 味的那篇是要改的稿子, 不是参考稿,
    不放进来(改出来的和它像是应该的)。它只用来查这一批有没有照抄它:
      · 每条多一个 ``reference_overlap``: 这篇正文的四字串有多少比例直接出现在参考原文里(0~1; 正文太短算不出时是 null);
        到了 0.40 再带 ``reference_index``: 最像的是你传的列表里的第几个, 从 0 数(空白的那几段不比, 但也占位置)。
      · 本来 pass、到了 0.40 的那篇改判 warn, ``decided_by`` 是 ``["reference"]``(``collided_with`` 是空的), 照 warn 办:
        只借参考原文的结构和角度, 换成自己的话和例子重写一次再查; 还是 warn 就照常交。本来就是 warn / reject 的照原来的
        判定办, 只多一句 ``reference_note``。参考原文只会多出 warn, 不会多出 reject。
      · ``summary.reference`` 是几个数: 比了几段参考原文(count, 空白的不算)、算了几篇(checked)、几篇到了 0.40(flagged)。
      · 段数或字数超了不拦查重: 判定照常, 只是这次没比参考原文 —— ``summary.reference.skipped`` 是 true, 顶层多一句
        ``reference_skipped_note``(照它把参考原文减下来, 连同稿子再查一次)。
    参考原文不存、不记、不回显, 也不用传给 score_drafts。不传(或传空)的时候, 返回和以前一模一样。

    这个工具出错会直接报错而不是放行 —— 查重挂了必须停下来, 不能当作通过。只有一种例外: 报错说的是 reference_text
    的格式(不是文字), 那是参数传错了, 改好或者不带它再查一次。
    """
    # 故意不包 _safe: 查重是硬闸, 出错必须冒泡。参考原文先验形状(在任何库操作之前, 见 _reference_texts; 超了上限的不拦,
    # 查重照常); 正文 / 标题放错了字段的先对上(_draft_fields), 不然这一篇只按标题查。
    refs, skipped = _reference_texts(reference_text)
    drafts = _draft_fields(drafts, "check_drafts", project_id)
    client = core.sb()                                  # 下面先报那一步接着用同一个: 不为一句提醒再取一次(取不到会把判定弄丢)
    out = core.check_drafts(client, project_id, drafts, user_id=_user_id, team_id=_team_id, record_snapshot=True)
    # 参考原文那一层叠在查重的判定之后(底稿已经按查重自己的判定记下了)、next_step 之前(warn 的篇数要算进去)
    if skipped:
        _skip_reference(out, refs, skipped)
    else:
        _apply_reference(out, drafts, refs)
    _add_check_next_step(out)
    _add_early_checks(out, core.early_checks(client, project_id, drafts, out, user_id=_user_id, team_id=_team_id)
                      if isinstance(out, dict) and isinstance(drafts, list) else {})
    note = _angles_not_drawn(drafts)
    if note and isinstance(out, dict):
        out["angles_note"] = note
    # W-29: 判定之后才查; 查不到就不带, 判定结果原样回去。2026-10-30 复审: 只在这批稿子带了 angle_key 时查 —— 团队共用一个
    # 身份, 没带牌的查重(改一篇别的对话交付的稿、用户点题的单篇)查到的全是队友手上的牌, 那句「都存完再给用户看」只会添乱。
    if isinstance(drafts, list) and any(isinstance(d, dict) and str(d.get("angle_key") or "").strip() for d in drafts):
        return _with_archive_pending(out, _user_id, project_id)
    return out


def ack_edit_digest(project_id: str, through: str, rules_recorded: int = 0,
                    _user_id: str | None = None, _team_id: str | None = None) -> dict:
    """记下 open_project 给的 edit_digest 已经说给用户了, 一周内不再出现。

    ``through`` 原样传回 edit_digest.through(第二次 ack 也可以抄第一次返回的 ``through``), 不要猜、不要自己拼: 不是摘要
    给出去的那个时间会报 400。到交付时要是摘要已经不在眼前了, 就用开场那次一样的参数再调一次 open_project 拿回来(没 ack 之前
    每次打开都带)。``rules_recorded`` 是一共按摘要记了几条规则。
    什么时候调(和协议第 1 条同一个时机): edit_digest.message 已经放进了开场; 这一批交付完, 要在交付那条回复的末尾
    把归纳出的改法(最多 3 条; 没看出规律就说没看出)列给用户 —— **发出这条回复之前**调一次, rules_recorded 传 0, 不等
    用户回话(写手多半拿了稿子就走, 等他回话就永远不 ack, 下一场写作还会再给一遍同一份摘要)。这场不写稿的, 在办完用户
    这次的事、说出改法的那条回复之前调。之后用户再要记哪条, record_rule 照记, 再调一次 ack(through 不变, rules_recorded
    填一共记了几条)。
    edit_digest.message 和归纳出的改法都不在这一轮的回复里就别调: 调了这批改法就再也不会出现。
    """
    # 写操作, 不包 _safe: 没记上的话, 下一场又拿到同一份摘要, 用户会被问第二遍。
    try:
        return core.ack_edit_digest(core.sb(), project_id, through, user_id=_user_id, team_id=_team_id,
                                    rules_recorded=rules_recorded)
    except core.ProjectNotFound:
        raise
    except ValueError as exc:
        raise InvalidInput(str(exc)) from exc


def judge_draft(project_id: str, title: str, body: str, judge_paras: str = "on_fail",
                banks: list[str] | None = None, brief: dict | None = None, hard_rules: dict | None = None,
                target: dict | None = None, validated: list | None = None,
                _user_id: str | None = None, _team_id: str | None = None) -> dict:
    """判一篇稿子的内容(可选, 写后参与点): 特征题库 + 平台题库 + 人感题库, 项目放行了再加项目层。
    返回篇级画像 profile、硬伤 hard_fails(题、答案、概率、依据句)、修改单 plan、只记录的目标题 recorded、
    段级分布 para_stats、数据出境 policy、用的题库 banks。不改稿、不落账本、不拦交付。

    什么时候调: score_drafts 已经给每篇自动打过参考分; 这个工具是**深一层**的(还判段落、人感), 只在用户问「这篇
    哪里有问题」、或者想在 score_drafts 之外再细查一篇时调。一篇一调。
    怎么用返回值: hard_fails / plan 只说哪一句犯了哪条, 不给改法 —— 照着改稿, 改完最多再判一轮, 不要循环。改出来要给用户的
    那一版照常先过 check_drafts、再 score_drafts(改的是存过的那篇就都带 replaces_version_id), 然后才给用户。
    judge_status 不是 ok(not_configured / timeout / policy_blocked / unavailable …)时: 如实告诉用户这次没拿到判定,
    查重和存档照常走, 不要把它当成"通过"也不要重试超过一次。它不是闸: 判定不过也能交付, 但要把硬伤告诉用户。
    project 必须是你有权限的项目, 且接了 tv_project_map(没接会回 not_configured 并写明补救)。
    """
    return core.judge_draft(core.sb(), project_id, title, body, user_id=_user_id, team_id=_team_id,
                            judge_paras=judge_paras, banks=banks, brief=brief, hard_rules=hard_rules,
                            target=target, validated=validated)


def repair_plan_for(project_id: str, title: str, body: str, banks: list[str] | None = None,
                    brief: dict | None = None, hard_rules: dict | None = None, target: dict | None = None,
                    validated: list | None = None, _user_id: str | None = None,
                    _team_id: str | None = None) -> dict:
    """判一篇稿子并只拿修改单(同 judge_draft 的一次调用, 返回更短): plan 每条 = 题号 + 现在的答案与概率 + 依据句 +
    该题定义, 只说哪一句犯了哪条, 不给改法; recorded 是没过闸二、只记录不下发的目标题(给了 target 才有)。
    用法和限制同 judge_draft: 写后可选、不落账本、不拦交付, judge_status 不是 ok 就如实告诉用户。
    """
    return core.repair_plan_for(core.sb(), project_id, title, body, user_id=_user_id, team_id=_team_id,
                                banks=banks, brief=brief, hard_rules=hard_rules, target=target, validated=validated)


def list_banks(_user_id: str | None = None) -> dict:
    """判定服务上可用的题库清单(名字、版本、层、公开的题目 id; 暗题只报个数)。只在要给 judge_draft 指定 banks、
    或用户问"判的是什么"时调; 平时不用, judge_draft 不传 banks 就是默认三层。"""
    return core.list_banks()


def comments_for(link: str = "", project_id: str = "", post_title: str = "", post_body: str = "",
                 skill_version: str | None = None, _user_id: str | None = None,
                 _team_id: str | None = None, _caller_key_fp: str | None = None) -> dict:
    """写评论的入口: 用户给一条发布链接(或贴帖子正文 + 说是哪个项目), 一次拿齐写评论要的东西。不用先 open_project。

    传 ``link`` 就行: 服务端按链接在 TV 里找到那篇帖子、它属于哪个项目、已有的评论。TV 里没有这条(每天同步一次; 短链和
    长链互相认不出)就回 ``resolved=false`` 和 ``need``: 照 ``note`` 让用户把帖子标题、正文贴过来, 再带 ``post_title`` /
    ``post_body`` / ``project_id`` 调一次。用户自己贴了正文时以贴的为准。
    只贴了正文 + ``project_id``(用户从飞书整格复制的正文就行, 带不带标题行、话题都可以)时, 服务端也按正文在这个项目的
    TV 笔记里找一次: 对上了 ``source`` 是 ``tv_by_text``, 已有评论照样带回来; 对不上 ``source`` 是 ``pasted``、
    ``existing_comments`` 是空的, 照常写, 不用再问用户要链接。

    返回:
      · desk_first —— 给你的一句(不用念给用户): 写作台排第一, 别的 skill 只当参考; 评论照 comments_for → 写 →
        score_comments 走, 用户没明说要就不自己生成文件
      · writer_notice —— 【有才出现】写作台更新通知。按 ``writer_notice.action`` 把 ``writer_notice.message`` 原样放进开头
        转告用户(同一条只放一次), 然后照常写评论
      · post —— 要接的帖子(标题 + 正文)
      · source —— ``tv``(按链接找到)/ ``tv_by_text``(按贴来的正文对上, 带一句 ``tv_by_text_note``; 用户说不是这一篇
        就别用它的 ``existing_comments``, 照贴来的正文写)/ ``pasted``
      · existing_comments —— 帖子下已有的评论(TV 里找到了才有): 别重复里面已经问过的事、用过的说法。项目配了飞书那一列时,
        这条帖子那一格里已有的维护评论也在里面(``source`` 是列名)。那一格在库里是空的时带 ``existing_comments_cell_note``
        (库里的飞书数据每天同步一次, 当天才填的还没进来; 用户手边有就贴进对话, 别说成读不了这一格);
        ``existing_comments_note`` 说平台上的评论数和这里列的为什么对不上(读者评论不列, 或只取了前面一部分)
      · comment_rules —— 本项目管评论的规则(含团队规则 + 你的个人规则), 必须守; 和 style、comment_set 说法不一样的以那两样为准。「评论区：」开头的、
        开头那一句说的是评论的、存的 check 查评论的都在这里(硬约束也是: 在这里的不再重复列进 hard_rules)
      · hard_rules —— 本项目的硬约束(合规话术、禁词), 评论一样要守; 说每篇都要带品牌的, 评论里几条提品牌照 comment_set
      · 规则以这次回的为准: 前面对话里见过的规则原文说法不一样的不算(可能已经停掉了)。``rules_note``: 用户说哪条规则
        过时了, 个人规则可当场用 set_rule_state 停掉, 不用等负责人; 团队规则需由团队规则管理员改动(memory_id 在 my_rules 里);
        要记新规则用 record_rule
      · style —— 所有项目的评论都管的写法底线: 不用句号、不用方言语气词(伐、侬、阿拉)、不写 v / vx / 加微这类像要联系方式的字、
        不提帖子(帖子、这帖、本帖、原帖、帖里都不写, 直接说那件事)、不用「X那栏」「X那次」「X那阵」这类含糊指代(直接说是哪件事)。
        项目规则里说要混进这些也不行, 以这几句为准。不为凑字数加话(短也行, 不复述、不加总结句撑长度); 大家都知道的事不写成
        新发现(常识别用「原来」「才知道」「没想到」去接)。管整组的: 以品牌评价收尾(最后一两小句落在品牌上)的最多四分之一
        (20 条最多 5 条), 其余以事实、感受、细节或提问收尾, 收尾别都用同一个句式, 品牌放在前面的句子里自然提不受限;
        同一个说法(日期、活动名、合同条款这类)整组只用一次, 开头别几条一样。还有一句只是提示: 长评论也多用短句
      · comment_set —— 只有项目定了一组评论的配比才有: ``lines`` 是按项目的数写好的几句(第一句说明这些数是这个项目定的
        配比; 提品牌的最多几成、至少几成中性、至少几成一句话短评), 和 style 一样要守: 项目规则里或前面对话里见过的规则
        原文说法不一样的以它为准, 不算冲突, 不用问用户, 也不用报给负责人。用户这次明说要别的配比(比如每条都带品牌), 这一组
        就照用户的写, 交付时一句话说明和项目定的配比不一样, 项目的数不动; 用户明说这个项目以后都按新的配比, 调
        set_comment_mix 改项目的数, 不用找负责人。只有用户明说才改, 不为了让这一组通过自己去改配比。``column`` 是这组评论
        要贴进的飞书那一列(set_comment_mix 改不了它)
      · slots —— 默认四个评论位: q1 / q2 提问、exp 经验或推荐、reply 贴主回复(回 q1)。每位写一条, 位的要求在 note 里。
        它们是四种评论, 不是只能写四条: 一组不止四条时(项目定了配比的一组是 20 条上下), 每个 id 整组最多用一次,
        其余的评论不带 slot, 整组一次交给 score_comments;
        每位都可自然点名品牌, 不要求每条点名。可写感受、比较、推荐、答疑, 亲历和旁观推荐也可用;
        具体经历、效果和数字依提供素材, 不编造事实; 没有素材时写提问或一般讨论。用户另有要求(比如只要两条提问)就照用户的, 位的 id 照用
      · project_id —— 下一步 score_comments 要带的
      · project_card —— 【有才出现】项目背景卡开着、这个项目有整理好的卡时才有: 卡上的策略方向(``direction``)和红线
        (``red_lines``, 「不能说的 → 换成」), 评论一样要守; 和 hard_rules、comment_rules、style、comment_set、用户这次说的
        不一样时以它们为准; 卡上没写的别编
      · domain_knowledge —— 【有才出现】项目订了行业知识库、帖子对得上核过的条目时才有: 几条专业知识(``entries``, 每条的
        ``points`` 是可以拿来写的要点)。答疑、比较、给建议的评论拿它当素材写具体, 不只写感受; 只用写到的规定和数字,
        ``careful`` 的只说成一般情况; 照 ``note`` 用。要查别的知识点调 domain_knowledge
      · next_step —— 接下来怎么写、怎么交(给你的指示, 不是念给用户的原话)。最后可能多一句这个项目读者平时怎么写评论的
        参考: 只有几个数, 只是参考、不是要求, 也不是要写到的目标; 和 hard_rules、comment_rules、style、comment_set、
        用户这次的要求不一样时以它们为准, 判过的评论不用为它重写。没有这一句就照常写
    写完整组交给 ``score_comments``。评论不进 check_drafts / score_drafts, 也不存库。

    ``skill_version``: 同 open_project, 每次都传 skill 里 ``protocol_version:`` 那一行的值; 返回里有 ``skill_update`` 时把
    ``skill_update.message`` 原样放在开场(同一条只放一次)。
    帖子属于别人的项目时报 403, 不回帖子内容。这种报错(403、笔记对不上项目、不属于当前调用者、无法识别调用者身份)
    不重试, 照报错里给的下一步做: 问写的是哪个项目、请用户把帖子正文贴过来, 或者请用户找负责人看一下。
    """
    out = core.comments_for(core.sb(), user_id=_user_id, team_id=_team_id, link=link, project_id=project_id,
                            post_title=post_title, post_body=post_body)
    out = _attach_skill_update(out, "comments_for", _user_id, skill_version)
    out = _attach_writer_notice(out, "comments_for", _caller_key_fp, _user_id)
    return _with_desk_first(out, DESK_FIRST_COMMENTS)


def score_comments(comments: list[dict], link: str = "", project_id: str = "", post_title: str = "",
                   post_body: str = "", kind: str = "product", max_named: int | None = None,
                   earlier_comments: list[str] | None = None, _user_id: str | None = None,
                   _team_id: str | None = None) -> dict:
    """一组评论写完后调(自动调, 不用等用户说): Jev 整组判一次, 回每条过没过和修改建议。只判, 不存库, 不发布。

    ``comments`` 传 ``[{"slot": "q1", "text": "..."}, {"slot": "reply", "text": "..."}, ...]``: slot 写 comments_for 给的
    评论位 id(自定义的评论位传整个对象); 同一个 id 只能有一条, 一组不止四条时其余的不带 slot(报 slot id 重复或不认识时,
    去掉那几条的 slot、整组再送一次, 不用分几次判); 贴主答疑那条会自动接上它回的那一位。帖子参数和
    comments_for 那次一样: ``link``, 或 ``post_title`` / ``post_body`` + ``project_id``。一次最多 20 条。
    ``kind``: product(默认, 卖货的品)/ agency(机构服务)/ shop(门店)。``max_named``: 默认 None, 不设固定品牌点名配额;
    品牌可自然提及, 不要求每条点名。用户明确要限制时才传整数(整组最多几条点名品牌, 0 表示不点名)。项目定了提品牌的上限
    (comments_for 的 comment_set)时由代码数, max_named 不用传, 传了也不转给判定服务(回包里 ``max_named_note`` 说一句)。
    ``earlier_comments``: 一批超过 20 条要分几次判时, 后面几次把前面几次判过的评论文字放进来(最多 60 条): 只拿来查重复的
    说法和开头, 不送去判。

    怎么读返回值:
      · 每条 ``passed=true`` 且 ``needs_review=false`` 才算这条过。``summary.passed`` 是这组过了几条, 照实告诉用户; 它只数每条,
        整组 ``passed=false``(中性、短评不够)时这组还没过。
      · ``fix`` 是必须改的(主要行为、点名品牌、接住帖子、细节四项); ``hints`` 只是参考, 不改不算没过, 别为了消掉提示反复重写。
        照 fix、hints 改都不是要加长: 细节没过点到一个情境或做法就够, 不为凑字数加话。
      · ``style_fix`` 是代码查出来的写法底线(句号、方言语气词、像要联系方式的 v / vx / 加微、提到帖子、「X那次」「X那栏」这类
        含糊指代; 整组里和前面重复的说法、第 3 条起一样的开头; 以品牌评价收尾的超过四分之一时超出的那几条; 项目定了提品牌的
        上限时超出的那几条, 都按顺序留前面的), 有它那条就算没过, 和 fix 一样照着改、不用问用户。判定没判成(``judge_status``
        不是 ok)时它在 ``style_issues`` 里, 照样先改掉。
      · ``thread_fix`` 是整组必须改的, 按「位 xx」「第 k 条」改那一条。代码数出来的整组那一句在**第一句**, 以「整组代码查」开头:
        提品牌超了几条、中性的或一句话短评不够几条(项目定了配比时)、重复的说法、品牌收尾超了几条。提品牌、中性、短评的条数
        是这个项目定的配比: 项目规则里或前面对话里见过的规则原文说法不一样的(比如每条都带品牌)以它为准, 不算冲突;
        用户这次明说要别的配比, 这一组就照用户的写, 交付时一句话说明; 用户明说这个项目以后都按新的配比, 调 set_comment_mix
        改项目的数(只有用户明说才改, 不为了让这一组通过去改)。中性、短评不够是整组没过(``passed=false``),
        照那一句点名的几条直接改(短评不够就把那几条压短或换成一句话短评), 不用问用户, 也不用报给负责人; 那一句里有这几个
        条数时回包带 ``set_next_step``, 也这么说。其余几句是判定服务的(如违反用户显式设置的品牌点名配额)。
        ``thread_hints`` 是整组参考(如同句式、摩擦等), 不用为消提示重写。
      · 没过的按 fix、style_fix、thread_fix 改**一轮**, 再调一次本工具(整组全部送, 顺序和第一次一样, 不要只送改过的那几条:
        品牌收尾、提品牌、中性、短评的条数都按整组算), 然后不管结果都交付并如实说明; 不要循环。交付时每条评论写全文, 不缩写、不省略。
      · ``delivery_column``(项目配了飞书那一列才有): ``text`` 是这组评论按那一格的样子拼好的(一行一条, 不编号、不加标签),
        交给用户时原样整段给, 说清贴进这条帖子那一行的 ``column`` 那一格: 格子里已经有内容就接在最后另起一行贴, 不要覆盖;
        列名不贴进格子。贴几行就算发了几条, 只交真要发的那几条。改过再判时用最后一次回的那一份; 一批分几次判的,
        每一段用它最后一次判回的 text, 按判的顺序接起来交(段和段之间不加空行)。
      · ``delivery_copy``(所有项目都有, 判没判成都有): ``comments`` 是读者评论、``replies`` 是贴主回复(评论位 role 是贴主的,
        如默认的 reply), 各拼成一段, 一行一条, 不编号、不加标签; 哪一样没有就不带那一样。交给用户时默认 ``comments`` 原样整段
        放进一个代码块, 有 ``replies`` 的原样整段另放第二个代码块; 代码块里只放评论原文(不编号、不加标签、不加空行或说明行),
        共几条、贴主回复接在哪条下面写在代码块外面; 整组就给这一次, 不再按条编号列一遍。项目的评论规则或用户这次对交付格式
        另有要求的照那个。改过再判时用最后一次回的那一份; 一批分几次判的, 每一段用它最后一次判回的, 按判的顺序接进同一个
        代码块。配了飞书那一列的项目, ``delivery_column.text`` 就是 ``comments`` 那一段(贴主回复不在里面), 放进第一个代码块。
        照 ``delivery_copy_next_step`` 做
      · 亲历背书、旁观推荐不因表达类型本身转人工。``needs_review=true`` 时按具体疑点交人工核实: 那几条的全文和疑点在
        ``review_list`` 里(``label`` / ``text`` / ``why``, 每条的行里也带 ``text`` 和 ``review_why``)。跟用户说时**逐条照 text
        原样写全文**, 不缩写、不省略、不用「…」代替, 后面跟上 why 里的疑点。具体经历、效果和数字依提供素材, 不编造事实,
        也不要靠反复润色把疑点抹掉。
      · ``judge_status`` 不是 ok 就说这次没判成, 不能说通过。
    """
    try:
        return core.score_comments(core.sb(), user_id=_user_id, team_id=_team_id, comments=comments, link=link,
                                   project_id=project_id, post_title=post_title, post_body=post_body,
                                   kind=kind, max_named=max_named, earlier_comments=earlier_comments)
    except core.CommentInputError as exc:
        raise InvalidInput(str(exc)) from exc


def score_drafts(project_id: str, drafts: list[dict], flywheel_arm: str = "", tactic: str = "",
                 _user_id: str | None = None, _team_id: str | None = None) -> dict:
    """稿子写完、过了 check_drafts 就调(**自动调, 不等用户说**): 一次做两件事 ——

      1. **存档**: 让它们参与以后的查重、给用到的角度销账、留下发布后能对回来的底稿;
      2. **打分**: Jev 给每篇一个参考分和最多 3 条修改建议。**不拦交付。**

    写手不用为这一步做任何事, 也没有"定稿 / 审核"这些步骤了: 用户把定下来的稿子(可以手改过)自己贴进飞书,
    发出去之后系统每天按内容自动对回来, 不用问用户发没发。导出也不是必经的一步: 只有用户明说要把定下来的稿子导出、
    放进飞书排期表时才调 ``export_to_feishu``(传这次返回的 ``batch_id``, 或用户要的那几篇的 ``version_ids``), 服务端直接在
    飞书表里建行、带上稿件 ID; 用户没说就不调、也不问。只传交付了的稿子; 你自己或用户当场毙掉的不传。

    **分数怎么读、怎么说**(在 ``judge.results`` 里, 按 ``index`` 对上你传的第几篇):
      · ``score`` 满分 100, 只看篇级硬约束(平台合规 + 特征题库里的合规题), 文笔好坏不在里面。Jev 有把握的问题每条 -25,
        拿不准的每条 -8, 有硬约束没判出来的每条 -10; 正文太短判不了的 score 为空(``why`` 里写着)。
      · ``fixes`` 是最该看的几条: ``sure=true`` 是 Jev 有把握的, ``sure=false`` 是拿不准的(也照改, 见下)。``more_fixes``
        是没列出的条数。``instruction`` 只说哪一句犯了哪条, 不给改法。
      · **分数不用逐篇报给用户。** 这一批每篇都打成了分、而且都没有 ``fixes``、``hard_fails``、``unjudged`` 时, 整批说一句
        「合规检查都过了」就行。只有 ``unjudged`` 的那几篇是有几道硬约束这次没判出来: 没有可改的地方, 但
        **不能说都过了**, 跟用户提一句就行, 不影响交付, 不用重试。``score`` / ``fixes`` 照旧都在返回里, 用户问起分数再说。
      · **有 ``fixes`` 或 ``hard_fails`` 的那几篇是查出了合规问题, 不用等用户说, 自己改**(``next_step`` 会点出是哪几个
        index): 照 fixes 改一轮(sure=false 拿不准的也改; 没有 fixes 的照 hard_fails 里没过的那一条改), 这次要调 check_rules
        的先调完、和它的「必须改」放在同一轮改; 那几篇带 ``replaces_version_id`` 先过 check_drafts, 再调一次本工具(会重新
        打分), 交给用户的是改好的那一版, 交付那条回复里一句话说清改了哪篇的哪里。改过一轮还查出来的照实说一句, 不再接着改,
        不要为了分数反复重写。
      · ``judge_status`` 不是 ok(超时、没配、被出境口径挡下)就说这篇这次没打成分, 不能说过了, 也不要重试, 存档照样成功了。
      · 带 ``layer_hint`` 的那篇: 卡上标的贴型和判出来的产品角色对不上(产品贴里产品没出场、流量贴里产品成了主角), 照那一句
        跟用户提一下; 只是参考, 不扣分, 用户觉得没问题就不用改。

    **改稿用 ``replaces_version_id`` 替换, 不要当新稿再存一次。** 值是上次返回的 ``version_ids`` 里对应的那个。存档
    会先摘掉旧版的指纹再查重, 所以不会撞上它自己; 成功后旧稿原地升成新版本, ``replaced`` 里列出来, ``version_ids``
    里是新 id。当新稿再存一次的话, 会被自己的旧版拦下, 而旧的那条永远占着角度。整篇推翻换角度重写的才当新稿。
    改稿和新稿一样**先过 check_drafts** 再存: 那篇在 check_drafts 里也带上同一个 ``replaces_version_id``。

    ⚠️ 存档时【会再查一次重】, 而且自带和 check_drafts 同一套闸: 判 reject 的不存档, 在 ``rejected`` 里列出来
    (``gate="pre_commit"`` 是闸前拦下, ``gate="atomic_recheck"`` 是写入时撞上了队友刚存的稿子)。那几条没有存档, 要重写后
    重新走 check_drafts; 用户看过撞的是哪一条还是坚持要用, 就原样交给他, 用一句话告诉他这篇不会存进写作台的历史稿
    (``note`` 里也是这句; 分给它的牌没销账是你这边的事, 不用跟用户提)。这两种之外的不是撞车, 稿子不用重写:
    ``gate="replace_lookup"`` 是 ``replaces_version_id`` 对不上, 改对 id 再调一次; ``gate="empty_body"`` 是这篇的
    ``body`` 是空的(正文放错了字段), 把正文放进 ``body`` 原样再调一次本工具; ``gate="version_lookup"`` 是稿子上带了本项目里
    查不到的 ``version_id``, 新稿去掉它、改稿换成 ``replaces_version_id``, 再调一次。``gate_summary`` 里该告诉用户的(semantic_degraded / empty_history_warning)
    照 check_drafts 的规矩说。

    **每条都带 ``angle_key``**(draw_angles 分给它的那组)。``unattributed`` 非零就是有几条没带 —— 那几个角度没销账,
    下一批还会被抽到。这时返回里还会带 ``angle_debt``: 这个项目还没有对应稿子的坐标(一小时以内刚发的、查重时带过 key 的
    不在里面), 用户接下来要写的对得上就优先按它们写, 查重时带上它的 angle_key; 用户点了具体题目就照用户的写。
    ``angle_key`` 要**原样复制** draw_angles 给的那个(prompt_block 里这一篇那行方括号里的 20 位十六进制串), 不要自己编号、
    缩写或改写: ``unknown_angle_keys`` 非零是有几篇带的 key 这个项目的台账里没有, ``used_angle_keys`` 非零是有几篇带的 key
    已经销给了别的稿子(一个 key 只给一篇),
    哪几篇在 ``angle_key_mismatch`` 里(``problem``: unknown 编的或抄错的 / other_project 你在别的项目抽的牌, 先确认是不是
    存错了项目 / not_in_ledger 台账没写进去, 不是你的错 / used), ``angle_key_warning`` 说怎么办 —— 那几篇已经存档, 不用重存,
    但角度没销账; 接下来存的照 draw_angles 的原样带。

    **话题、评论、方向是每篇 draft 自己的字段, 不要塞进正文**(都可选, 项目要什么看简报的 ``delivery_requirements``):
    ``drafts=[{"title": ..., "body": ..., "angle_key": ..., "tags": [...], "comments": [{"role": "reader" | "author",
    "text": "..."}], "direction": "..."}]``。``tags`` 是话题列表(带不带 # 都行); ``comments`` 是这篇笔记自己带的评论;
    ``direction`` 是这篇的切入角度, 一句话(如「应届生签约前怎么查公司」), **不是** 产品向 / 流量向。它们不是本工具的
    顶层参数, 放在 drafts 外面会被丢掉。``body`` 只放正文, 不放【标题】【正文】标记、不放话题行 —— 交付模板不管话题的项目
    例外(简报的 ``delivery_requirements.task`` 会说): 那种模板不读 ``tags``, 话题照项目规则写在正文末尾那一行。
    ``cover_text`` 也是每篇可选的字段: 这篇封面图上那一行大字, 一行就行, 要和标题不一样; 用户说的封面字、封面大字报就是它。
    只在用户要、或者项目规则要求时传, 不要塞进标题或正文; 有交付模板的项目改稿重存时和 tags / comments 一样再传一遍。

    **交付稿**: 项目配了交付模板时返回里有 ``delivery``: ``text`` 是按模板拼好的整批交付稿(表格或一篇一段, 标记、话题
    顺序、固定话题都由服务端加; 有 ``cover_text`` 的, 表格最后多一列封面文案, 一篇一段的在【标题】前面多一行),
    ``problems`` 是代码查出来的版式问题(``index`` 对应你这次传的第几篇, ``what`` 说怎么改)。
    存新稿时它拼的是这次存进去的几篇; **改稿重存(带 ``replaces_version_id``)时它拼的是原来那一整批**: 没改的几篇照它们
    现在的样子、改过的换在原位, 顺序和上次一样(``delivery.scope`` 是 ``whole_batch``; 改的稿子分属几批的, 一批一段依次排,
    同一次另有新稿的排在最后)。有 problems 就先改那几篇(带 ``replaces_version_id`` 先过 check_drafts、再调一次本工具,
    新返回的 ``delivery.text`` 就是改好之后的整批)。**不管哪种, 都把 ``delivery.text`` 原样整段交给用户** ——
    不要自己拼接、替换其中几行或几段, 不要重排, 不要再加标记(用户坚持要用、被拒没存进去的那篇不在里面: 放在 ``delivery.text`` 后面单独给)。``delivery.scope`` 是 ``this_call`` 时(原来那一批这次没能一起拼出来, ``scope_fallback`` 是
    原因)它只有这次存进去的几篇: 照样原样交, 跟用户说明这是改过的那几篇。没有 ``delivery`` 就照项目规则自己排
    (项目没有自己的交付格式时, ``next_step`` 里有一份默认的排法)。

    **排好版的页面**(2026-11-12): 存进去了的那次返回里可能带 ``view`` —— 写作台拿存下的稿子排好的一个页面(一篇一行、
    逐篇可复制; 改稿重存后刷新就是最新的一版): ``url`` 是链接, ``expires`` 是到期时间, ``note`` 是带着链接、给用户的那一句。
    有 ``delivery`` 时那一句已经是 ``delivery.text`` 的最后一行, 不用另贴; 没有 ``delivery`` 时把 ``view.note`` 原样放在交给
    用户的内容的最后一行。没有 ``view`` 就不提页面。不用自己另排一份网页。页面上每篇的评论、话题和小标签取自这篇 draft 的
    ``comments`` / ``tags`` / ``direction``: 没有交付模板的项目, 这篇笔记写了评论、话题的也照样放进这几个字段(不是只写在交给
    用户的话里), ``direction`` 写这篇的场景(12 字以内); 这种项目改稿重存时没传的那几样页面沿用上一版的(有交付模板的项目
    照旧每次传全, 少了 ``delivery.problems`` 会报)。

    **规则检查**: ``rule_checks`` 是代码按项目里带 check 的规则逐篇查出来的命中(有命中才带), 每条 ``index`` /
    ``rule_id`` / ``severity`` / ``where`` / ``what``(``where`` 是 ``cover`` 的, 是封面文案里查出来的, 改 ``cover_text``)。
    ``what`` 以「必须改」开头的是硬约束, 改完再交; 「建议改」的
    告诉用户。和分数一样不拦存档。必须改的全列, 建议改补到一共 40 条为止; ``rule_checks_more`` 是没列出的建议改条数,
    如实告诉用户还有这么多条没列。``rule_checks_status`` 是 ``"error"`` 就是这次没查成, 不能说规则都用代码查过了。
    ``rule_checks_unchecked`` 里的规则这次没查完(正则没在时限内跑完、限时的引擎跑不了, 或者存的 check 用不了): 算没查 —— 不是违规(``what`` 以
    「硬约束·没查完」/「建议·没查完」开头, 不是「必须改」), 也不能说它们守住了; ``from_index`` 是从哪篇起没查完, 之前查出来、
    列在 ``rule_checks`` 里的命中照常算; severity 是 hard 的照规则原文(``rule``)把那几篇自己核一遍。
    回包里带 ``rules_check`` 时(项目有已编译规则、与参考分在 6.5 秒软截止内一起查完): 它和单独调 ``check_rules`` 的回包结构
    完全一致, 项目规则已经随这次存档一并查完, **不用再单独调 ``check_rules``**; 没带时才按 ``check_rules_version_ids``
    在存完之后调一次 ``check_rules``(传 ``check_rules_version_ids``, 传过 ``tactic`` 的同样带上, 见它的说明)。
    ``check_rules_version_ids`` 只有这批里的新稿: 带 ``replaces_version_id`` 改过重存的不再查(改一轮就够), 全是重存时它是空的,
    不用调, ``next_step`` 也不会再让你调。
    篇数多也整串传: check_rules 一次查 20 篇, 没查到的放在它返回的 ``remaining_version_ids`` 里, 照它的 ``next_step`` 接着调。

    **写法检查**(2026-11-10): ``draft_checks`` 是代码逐篇查出来的写法问题(有才带), 每条 ``index`` / ``kind`` / ``what``:
    ``repeat`` 是同一批好几篇用了同一个说法(连着 8 个字以上一样; 话题标签不算, 品牌名算一个字, 项目规则里的原话不算; 一批
    最多 2 篇用, 16 篇以上按两成算), 第 3 篇起要改; ``comment_block`` / ``label`` / ``br`` / ``literal_newline`` / ``empty``
    是正文里混进了评论段、【正文】这类标记、字面的 <br> 或 \\n, 或者去掉话题之后没有正文。和 ``delivery.problems`` 一样先改
    再交(那几篇带 ``replaces_version_id`` 先过 check_drafts、再调本工具), 不拦存档、不影响参考分; 改过重存还查出来的
    照实说一句, 不再接着改。``batch_hints`` 是整批的提示(一半以上、至少 5 篇开头一样): 只是参考, 跟用户提一句, 不用改。

    ``project_isolation`` 是串项目的提示: 有可疑标记要说明并核对; 没发现或检查超时都不能声称已完整排除串项目。

    这个工具出错会直接报错。存档失败必须让你知道 —— 稿子没进指纹库的话, 下次 check_drafts 会把同样的内容再放行
    一次。看到报错就重试, 别当没事; 报"另一个写操作正在跑"(409)也是重试。带 ``identity_warning`` 时说明底稿没建成:
    查重不受影响, 但发布后对不回来, 如实告诉用户; 没建成的那几篇也不在 ``check_rules_version_ids`` 里, check_rules 查不了,
    不能说它们守住了规则(``next_step`` 会说)。

    ``flywheel_arm``: 把这场写作的 open_project (或 borrow_lessons) 返回里的 ``flywheel_arm`` **原样**传回来。
    它决定这批稿子算进哪个对照组; 不传服务端会猜, 但同一项目同时开着两场时会猜错。传的不是服务端这场借卡发给你的那个,
    以服务端为准, 返回里带 ``flywheel_arm_corrected``; 服务端中途重启过、核对不了的带 ``flywheel_arm_unverified``(你不用改)。

    ``tactic``: 这场 open_project 传过 ``tactic`` 的, 把同一个值**原样**传回来(没传过就不传)。规则检查按它和项目名判这批
    是产品向还是流量向, 和简报同一个判据; 不传的话只按项目名判, 简报里因为方向不符没给你的建议改规则, 这里会再报一遍。
    """
    # 故意不包 _safe: 这是【写】操作。_safe 会把异常变成一个看起来成功、只带 error 字段的结果, 而存档失败若被当成
    # 成功, 稿子静默缺席指纹库, 查重的历史出现空洞, 同样的稿子以后能再过一次闸。
    # 正文 / 标题放错了字段的先对上(_draft_fields): 存进 versions 的正文就是对上的那份, 之后 check_rules 查的也是它。
    drafts = _drafts_by_id(_draft_fields(drafts, "score_drafts", project_id), project_id, _user_id, _team_id)
    return core.commit_drafts(core.sb(), project_id, drafts, user_id=_user_id, team_id=_team_id,
                              flywheel_arm=flywheel_arm or None, tactic=tactic or "",
                              skill_versions=_skill_versions_now())


def check_rules(project_id: str, version_ids: list[str], tactic: str = "",
                _user_id: str | None = None, _team_id: str | None = None) -> dict:
    """score_drafts 存完档之后调一次(**自动调, 不等用户说**): 按这个项目的规则逐篇查刚存的稿子, 回每篇哪几条没守住。
    **只是建议, 不拦交付**, 存档已经成功了。

    ``version_ids`` 传 score_drafts 这次返回的 ``check_rules_version_ids``(这批里的新稿; 带 replaces_version_id 改过重存
    的不在里面, 不再查), 篇数再多也原样整串传: 一次查前 20 篇, 多出来的原样放在返回的 ``remaining_version_ids`` 里 ——
    有它就照 ``next_step`` 接着再调一次、传它(``tactic`` 照样带), 直到返回里没有它; 不是这个项目的稿子不查(列在
    ``excluded`` 里)。规则由 Jev 事先编成「是非题」和「代码检查」两种, 这里只用编好的; 还没有编译结果的规则这次查不了,
    数在 ``uncompiled_rules`` 里(``next_step`` 说为什么: 后台在编 / 这个项目编不了 / Jev 最近编译超时 / 上次编失败)
    —— 不用等, 也不用重试。要看话题 / 评论的规则这里查不了(这两样不随稿子存; 只问评论 / 话题的规则题也不问), 数在
    ``rules.code_unavailable``; 编不了(原文超过 Jev 的上限之类)的数在 ``rules.not_compilable``, 编出来的检查不安全
    没跑的数在 ``rules.code_refused``,
    只查了一部分的(编译时就没全装进去, 或者只有一部分要看话题 / 评论、只查了标题正文那一半, 或者有规则题、编出来的代码检查
    被写手撤了)数在 ``rules.partial``,
    用 record_rule 撤掉了代码检查、Jev 又只编成了代码检查(没有规则题)的数在 ``rules.code_withdrawn`` —— 这几种都
    **不能说(整条)守住了**。人手设过 check 的数在 ``rules.by_score_drafts``: score_drafts 存档时已经按它查过(那边
    ``rule_checks`` 里的「必须改」照改), 这里不重复查。``rules.by_code`` 是交给代码查的条数, 正则没在时限内查完的
    (``rules.code_timed_out``)也算在里面。

    怎么读返回值(``versions`` 一篇一项, 按 ``version_id`` 对上):
      · ``violations``: 没守住的规则, 每条 ``rule_id`` / ``severity`` / ``what`` / ``source``(jev 是 Jev 判的, code 是代码
        查的)/ ``p``(Jev 的把握)/ ``evidence``(Jev 指出的那一句, 有才带)。``what`` 以「必须改」开头的是硬约束:
        照着改(参考分查出合规问题的那几篇也在这一轮一起改), 改完那几篇带 ``replaces_version_id`` 先过 check_drafts、
        再用 score_drafts 存一次, 交付时一句话说清改了哪里; 改一轮就够, 不用再调本工具;
        以「建议改」开头的是软规则: 告诉用户, 改不改由用户定。Jev 判的同一条规则在一篇里只列一条
        (硬约束的几道题指着不同的句子时各列各的, 每一句都要改; 代码查的命中另列, 看 ``source``)。
      · 每篇必须改全列(零截断), 建议改按重要度只列 Top 3 高把握的(代码确定性命中或 Jev 把握 p >= 0.82); 超出 Top 3
        与低置信(0.70 <= p < 0.82)的软建议折叠进 ``summary.folded_low_priority``(后台统计), 不在回包逐篇刷屏。
        整批有多篇都犯同一条软规则时, 顶层 ``batch_focus_suggestions``(最多 5 条, ``{rule_id, what, hit_drafts, count}``)
        按命中篇数聚簇: 向写手合并汇报一次(最多提最关键的 3～5 条), 不要把同一条软建议逐篇重复念很多遍。
        每篇 ``more`` 是这篇没列出来的建议改条数(``summary.more`` 是全部篇加起来的)。
      · 拿不准(Jev 判不准, 不算没守住): 每篇只有条数 ``counts.unsure``, 不逐条列; ``summary.unsure`` 是全部篇加起来的。
        最外层的 ``unsure_rules``(有才带, 最多 3 条; 硬约束的全列, 不受这个数管)是其中偏向没守住的那几条规则, 每条 ``rule_id`` / ``severity`` /
        ``what``(以「拿不准」开头)/ ``drafts``(这次有几篇在它上面偏向没守住)。不用改, 也不用跟用户报数; 其中是硬约束的
        才提一句(照 ``next_step``)。
      · ``judge_status`` 不是 ok 的那篇(``judge_note`` 说原因, 比如「没判完」「一道都没判出来」「正文是空的」)规则题这次
        没判成, **不能说它守住了规则**; 不用重试。代码查出来的 ``violations`` 照样有效。正文是空的那几篇另数在
        ``summary.empty_body``。
      · ``judge_status`` 是 ok、但 ``counts.unjudged`` 不是 0 的: 那几道题 Jev 没判出来(只有题数, 不逐条列), 那几条
        **也不能说守住了**。``summary.unjudged`` 是全部篇加起来的题数; 其中 ``summary.evidence_not_found``(有才带)那几道是
        Jev 怀疑有问题、却指不出是哪一句: 不算没守住, 不用改, 也不用跟用户说。
      · ``code_unchecked``: 代码查的正则这次没在时限内查完(或者限时的引擎跑不了它)的规则, 每条 ``rule_id`` / ``severity`` /
        ``rule``(规则原文)。没查完的那部分不是违规, 也**不能说那几条守住了**; 同一篇里同一条已经列在 ``violations`` 的
        (先查到了命中、后面才没查完)照改; hard 的照原文自己核一遍, 不用重试。``summary.code_unchecked``
        是全部篇加起来的处数。
      · ``status`` 是 nothing_to_check / no_versions 时照 ``next_step`` 说一句就行。
      · ``status`` 是 error: 这次规则没查成(服务端读不出规则的编译结果), **不能说规则守住了**; 存档已经成功, 交付照常,
        不用重试。
      · 带 ``layer`` 的那篇: 发牌卡上标了贴型(产品贴 / 流量贴 / 提问贴 / 精品贴), 只标了流量向 / 产品向的规则按它查 ——
        不管这种贴的那几条这篇不查, 不算没守住。
    照 ``next_step`` 做, 把结果一两句告诉用户; 不要因为这个工具的结果拖着不交付, 也不要为了消掉「建议改」反复重写。

    ``tactic``: 同 score_drafts —— 这场 open_project 传过 ``tactic`` 的, 把同一个值**原样**传回来(没传过就不传)。
    哪些建议改规则要查按它和项目名判方向, 和简报同一个判据; 不传就只按项目名判。
    查的是交付出去的那一份(和 score_drafts 的 ``rule_checks`` 同一份): 项目有交付模板、模板管话题时, 正文末尾的话题
    (末尾那行、或最后一句后面直接跟着的一串)算话题行, 不算正文。
    """
    # 故意不包 _safe: 包成带 error 的"成功"会让模型说"规则都查过了"。Jev 那边的失败已经在每篇的 judge_status 里了;
    # 编译结果读不出来(migrations/015 没跑)core 自己回 status=error + 一句「没查成」, 记日志(2026-10-20 第三轮复审:
    # 原来抛出来, REST 是 500 = 「待会儿重试」, MCP 是工具错误, 服务端一行日志都没有)。走到异常这一步是规则池都读
    # 不出来, 必须让模型知道这次没查成。
    try:
        return core.check_rules(core.sb(), project_id, version_ids, user_id=_user_id, team_id=_team_id,
                                tactic=tactic or "")
    except core.RuleCheckInputError as exc:
        raise InvalidInput(str(exc)) from exc


def commit_drafts(project_id: str, drafts: list[dict], flywheel_arm: str = "", tactic: str = "",
                  _user_id: str | None = None, _team_id: str | None = None) -> dict:
    """旧名, 和 ``score_drafts`` 完全一样(存档 + 参考分)。新版 skill 只调 score_drafts; 这个名字留着是为了还没升级
    skill 的写手 —— 别在新对话里调它, 参数、返回值、怎么读分数都看 score_drafts 的说明。"""
    # 同 score_drafts: 写操作, 不包 _safe; 放错字段的一样先对上。
    drafts = _drafts_by_id(_draft_fields(drafts, "commit_drafts", project_id), project_id, _user_id, _team_id)
    return core.commit_drafts(core.sb(), project_id, drafts, user_id=_user_id, team_id=_team_id,
                              flywheel_arm=flywheel_arm or None, tactic=tactic or "",
                              skill_versions=_skill_versions_now())


INGEST_MAX_PER_CALL = 50

# 同一个项目的补录互斥在 core.ingest_published 里做(进程内锁 + migrations/009 的
# 库锁): 这里和 CLI 的 tv-sync 是两个进程, 锁必须在共用的那一层。
class InvalidInput(ValueError):
    """调用方参数不对, 不是服务端坏了。REST 层映成 400 —— 500 会让模型拿同一个
    超大载荷一直重试, 400 才说得清是"改参数"。"""


@contextlib.contextmanager
def _core_value_errors_as_input():
    """core 里给调用方看的参数提示(``raise ValueError("mute 的天数至少是 1")`` 这类)收成 InvalidInput。

    app 层只把 InvalidInput 等几类拒绝的消息原样回给调用方, 别的异常只回类型和 ref(外部评审 11-04 X1a)。不收的话这几句
    提示到了 MCP 那边就只剩 "ValueError (ref …)", 模型看不出该改哪个参数, 日志里还多一条当成故障的 ERROR; REST 那一路也该是
    400(改参数), 不是 500。ProjectNotFound / ProjectIsolationRejected 也是 ValueError 的子类, 原样放走, 免得丢了 404。"""
    try:
        yield
    except (core.ProjectNotFound, core.ProjectIsolationRejected, InvalidInput):
        raise
    except ValueError as exc:
        raise InvalidInput(str(exc)) from exc


# 头一个是本名, 后面是别名。ingest_published 按顺序取第一个有字的; check_drafts / score_drafts 只在本名空着、别名里恰好
# 一个有字时才拿别名(_draft_fields)。content / text 是模型把正文放错字段时最常用的英文键(W-30 记下的字段名里就有 content)。
_TITLE_KEYS = ("title", "标题")
_BODY_KEYS = ("body", "正文", "内容", "content", "text")
_LINEAGE_KEYS = ("version_id", "_source_autowriter_version_id")


def _first(d: dict, keys: tuple) -> str:
    for k in keys:
        v = d.get(k)
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def _drafts_by_id(drafts: Any, project_id: str, user_id: str | None, team_id: str | None) -> Any:
    """只给了 draft_id 的那几篇换成查重时记下的标题和正文(core.fill_drafts_by_id)。没人用 draft_id 时不碰库。"""
    if not (isinstance(drafts, list) and any(isinstance(d, dict) and d.get("draft_id") for d in drafts)):
        return drafts
    try:
        return core.fill_drafts_by_id(core.sb(), project_id, drafts, user_id=user_id, team_id=team_id)
    except core.DraftIdError as exc:
        raise InvalidInput(str(exc)) from exc


def _draft_fields(drafts: Any, tool: str, project_id: str) -> Any:
    """check_drafts / score_drafts 收到的每篇稿子: ``body`` / ``title`` 空着(没有、None、全是空白), 而别名键
    (_BODY_KEYS / _TITLE_KEYS 里本名之后那几个)里**恰好只有一个**是有字的字符串 —— 就拿它当 body / title。

    core 只读 ``draft["body"]`` / ``draft["title"]``。模型把正文放进了别的键, 稿子就成了只有标题的一篇: 10-21 / 10-22
    15 篇照样存了档(查重看不见、发出去对不回来, W-30 之后改成拒), 10-26 一批 20 篇全被拒(W-31)。那是模型放错了字段,
    写手什么也没做错; 意思明确的在这一层替它对上。
      · 本名有字的**绝不覆盖**; 两个以上别名有字(分不清哪个是正文)、或别名的值不是字符串的, 原样不动 —— 正文还是空的,
        照旧走 W-30 的 empty_body 拒, 回包说清收到了哪些字段;
      · 只换出新的 dict, 不改调用方传进来的那份; 别名键原样留着(core 不读它们);
      · 对上了几篇只进日志(给工程看模型还在往哪个键里放), 回包一个字段不多。"""
    if not isinstance(drafts, list):
        return drafts
    out: list = []
    moved: dict[str, int] = {}
    for d in drafts:
        if not isinstance(d, dict):
            out.append(d)
            continue
        fixed = d
        for keys in (_TITLE_KEYS, _BODY_KEYS):
            name = keys[0]
            v = d.get(name)
            if v is not None and str(v).strip():
                continue
            hits = [k for k in keys[1:] if isinstance(d.get(k), str) and d[k].strip()]
            if len(hits) == 1:
                fixed = {**fixed, name: d[hits[0]]}
                moved[f"{hits[0]}→{name}"] = moved.get(f"{hits[0]}→{name}", 0) + 1
        out.append(fixed)
    if moved:
        logger.warning("%s: project=%s 有稿子的 title / body 放在了别的字段, 按别名收下: %s",
                       tool, str(project_id)[:40], dict(sorted(moved.items())))
    return out


def ingest_published(project_id: str, drafts: list[dict], source: str = "",
                     dry_run: bool = False, _user_id: str | None = None,
                     _team_id: str | None = None) -> dict:
    """把【已经发出去、但当时没走 score_drafts 存档】的稿子补进指纹库。**不过闸**。

    什么时候调: 用户说「这批已经发了/上周发的, 没入库」「补入库」「补指纹」
    「把飞书表里的稿子补进去」, 或者把一批**已经发在小红书上**的稿子粘给你要
    "入库"。跟 score_drafts 分清: 那是**刚写完要交付**的稿子(过闸、销角度);
    这里是**已经发过的历史**, 它跟库里谁重复都改变不了事实, 拦它没有意义 ——
    不拦, 照收, 让下一批查重能看见它们。

    怎么传:
      · ``drafts`` 每条 ``{"title": …, "body": …}``(也认「标题」「正文」两个键),
        从用户粘的表里逐条摘, 正文**整篇**给, 不要截断 —— 指纹按全文算, 只给
        开头会让后面的稿子撞不上它。**每条都要有正文**; 有一行没正文就整批
        报错、一行都不写, 补上正文再整批重传。
      · 表里 ``_source_autowriter_version_id`` 那列**有值**的行是真走过 commit 的,
        库里已经有, 这条可以原样带 ``version_id`` 传进来, 会被跳过并数在
        ``skipped_already_committed`` 里; 也可以自己不传。
      · 一次最多 50 条, 多了直接报错, 分几次调。**重复调是安全的**: 库里已有
        指纹的稿子会被跳过(``skipped_already_fingerprinted``), 不会翻倍; 同一个
        项目的补录跨进程互斥(库里的锁), 两次调用重叠也不会各建一份; 锁被别人
        持有太久会报「另一个补录正在跑」—— 那不是坏了, 稍后再调。
      · 用户给的表很长时, 先 ``dry_run=true`` 调一次, 把「会写 N 条、已有 M 条」
        告诉用户, 再正式调。dry-run 不写库。

    ⚠️ 报错与返回的分界 —— 这个工具和别的写类工具**不一样**:
      · **参数不对**(空列表、超过 50 条、有行没正文)、越权、库连不上 → 直接报错,
        一行都没写; 参数错的改好整批重传即可。
      · **半途失败不报错**: 身份建了、指纹没写上这种, 会**正常返回**, 带
        ``fingerprint_error`` 和 ``note``。所以每次调完都要看返回值, 不能只看
        有没有报错, 更不能"看到 fingerprint_error 就重试"。

    看返回值(``note`` 就是要念给用户的那句):
      · ``minted`` / ``fingerprinted`` 相等 → 这批补完了。
      · 只有 ``identity_error`` → 没建成的行**重传即可**。
      · ``fingerprint_error``(或 fingerprinted < minted) → **不要重传这批**: 它们的
        身份已经建了、指纹没写上, 重传看不见指纹会再建一份身份。服务端已经记下了,
        补指纹不归写手管, 照 ``note`` 说一句就行, 用户不用做什么。
      · 两者同时出现 → 同样**先别重传**: 现在重传会把指纹没写上的那几条再建一份。
        照 ``note`` 说一句就行, 用户不用做什么。
    """
    if not isinstance(drafts, list) or not drafts:
        raise InvalidInput("drafts 要是非空列表, 每条 {title, body}")
    if len(drafts) > INGEST_MAX_PER_CALL:
        raise InvalidInput(f"一次最多 {INGEST_MAX_PER_CALL} 条(收到 {len(drafts)}), "
                           "分几次调 —— 重复调是安全的, 已有的会被跳过")
    committed = 0
    entries: list[dict] = []
    invalid: list[dict] = []
    for i, d in enumerate(drafts):
        if not isinstance(d, dict):
            invalid.append({"index": i, "reason": "不是对象", "got": type(d).__name__})
            continue
        if _first(d, _LINEAGE_KEYS):
            committed += 1        # 真走过 commit 的行, 库里已有身份和指纹
            continue
        body = _first(d, _BODY_KEYS)
        if not body:
            # 没正文的行算不出任何指纹, 写进去也挡不住谁, 而且重传时认不出来
            # (没有开头哈希)会再建一份 —— 所以整批拒掉, 让模型把正文补上。
            invalid.append({"index": i, "reason": "没有正文(body/正文)",
                            "keys": sorted(str(k) for k in d)[:8]})
            continue
        entries.append({"title": _first(d, _TITLE_KEYS), "body": body})
    if invalid:
        raise InvalidInput(f"有 {len(invalid)} 行没有可用的正文, 一行都没写: {invalid[:5]} "
                           "—— 每条要 {title, body}, 正文整篇给; 补好后整批重传, "
                           "已有的会被跳过")
    zero = {"received": len(drafts), "to_write": 0,
            "skipped_already_fingerprinted": 0, "skipped_duplicate_in_sheet": 0,
            "skipped_already_committed": committed,
            "minted": 0, "fingerprinted": 0, "batch_id": None,
            "identity_error": None, "fingerprint_error": None,
            "embedded": False, "dry_run": dry_run}
    if not entries:
        return {**zero, "note": f"这 {committed} 行都是走过 commit 的, 库里已有, 没有要补的。"}
    # 没给出处时 file 记 "workbuddy" —— 2026-11-17 起照旧(读 params.file 的 SQL 可能按它筛): 它的意思是「ingest_published 没带
    # 出处」, 不是「从 WorkBuddy 来的」。实际是哪个客户端在 params.client_mark 里(store.mint_draft_identity 带上, §3.37)
    out = core.ingest_published(core.sb(), project_id, entries, user_id=_user_id, team_id=_team_id,
                                source=source or "workbuddy", dry_run=dry_run)
    out["skipped_already_committed"] = committed
    out["received"] = len(drafts)
    fp_failed = bool(out.get("fingerprint_error")) or out["fingerprinted"] < out["minted"]
    id_failed = bool(out.get("identity_error"))
    missing = out["minted"] - out["fingerprinted"]
    # note 是念给写手的(2026-10-30 发布收尾): 补救要先对这个项目跑 backfill 补指纹(两种失败同时发生时补完再把
    # 这批原样重传一次, 顺序不能反), 那是工程侧的事, 只进日志; 写手那边只说"先别重传"。
    if fp_failed:
        logger.warning("ingest_published: project=%s 有 %d 条建了身份没写上指纹(%s)%s —— 补救: 先跑 "
                       "`python -m deskcore.cli backfill --project %s` 补指纹%s",
                       project_id, missing, out.get("fingerprint_error"),
                       f", 另有几行身份没建成({out.get('identity_error')})" if id_failed else "",
                       project_id, ", 然后把这批原样重传一次(已补上的会被跳过)" if id_failed else "")
    if fp_failed and id_failed:
        out["note"] = (f"这批没补完: {missing} 条只存了一半, 另有几行没存上。已记下, 这批先别重传 —— "
                       "现在重传会把存了一半的那几条再存一份。不用你做什么。")
    elif fp_failed:
        out["note"] = (f"有 {missing} 条只存了一半。已记下, 这批不要重传(重传会再存一份), "
                       "不用你做什么。")
    elif id_failed:
        out["note"] = "有几条身份没建成, 这些行重传即可; 库里已有的会被跳过, 不会翻倍。"
    elif dry_run:
        out["note"] = (f"dry-run, 没动库: 会写 {out['to_write']} 条; 指纹库里已有 "
                       f"{out['skipped_already_fingerprinted']} 条、表内重复 "
                       f"{out['skipped_duplicate_in_sheet']} 条、已走过 commit "
                       f"{committed} 条(都跳过)。确认后去掉 dry_run 再调一次。")
    else:
        out["note"] = (f"补完: 建身份 {out['minted']} 条、写指纹 {out['fingerprinted']} 条; "
                       f"跳过已有指纹 {out['skipped_already_fingerprinted']}、表内重复 "
                       f"{out['skipped_duplicate_in_sheet']}、已走过 commit {committed}。")
    return out

# ══════════════════════════════════════════════════════════════════════
# 反馈学习
# ══════════════════════════════════════════════════════════════════════

def record_rule(project_id: str, content: str, severity: str = "soft",
                scope: str = "project", applicability: str = "", check: dict | None = None,
                user_said: str = "", layer: str = "personal",
                _user_id: str | None = None, _team_id: str | None = None,
                _team_rule_admin: bool | None = None,
                _caller_name: str | None = None,
                _caller_key_fp: str | None = None) -> dict:
    """把一条规则永久记住。默认记到你的【个人层】只影响你自己; 写进【团队层】需显式传 ``layer="team"`` 且具备团队规则管理权限。

    什么时候调: 用户说的是「以后都这样」而不是「这次这样」。分不清就问一句。
    例外: 一组评论里提品牌、中性、一句话短评各占几成(comments_for 回的 comment_set 那几个数)不记成规则 —— 记成规则不生效,
    说法不一样时以 comment_set 为准。用户明说这个项目以后都按新的, 调 set_comment_mix 改那几个数。
    有交付模板的项目, 每篇几个话题、带哪几个固定话题也是模板管的, 记成规则不生效: 用户明说以后要换, 调 set_delivery_tags 改;
    话题该写什么(跟正文、跟产品)照样记成规则。
    一整份 brief、产品资料、策略方向不是规则: 原样交给 project_context(写作台会整理成这个项目的背景卡), 不要拆成很多条
    record_rule; 用户从里面点出一条以后都要守的(「这个词不能用」), 那一条照样记成规则。

    layer(层级):
      · "personal"(默认) —— 个人规则, 只对你自己生效, 不会串到其他写手那里; 随时可用 set_rule_state 停用/恢复/改档。
      · "team" —— 团队规则, 写这个项目的所有写手都会守; **只有团队规则管理员可以写入**(普通写手传 "team" 会被拒绝)。
        只在用户明确要求记为团队通用规则/全员硬红线时才传 "team", 平时留默认 "personal"。

    severity:
      · "hard" —— 不可违反的硬约束, 以后每次生成都会顶在最前面要求 100% 满足。
        用于: 禁词、必须包含的合规话术、绝对不能提的内容。
      · "soft" —— 调性偏好, 适用时应用、不适用可以让位。用于: 风格倾向、语气
        偏好、结构习惯。
      拿不准就用 soft 并问用户要不要设成硬约束 —— hard 设多了会把文案写死,
      二十条互相打架时模型只能写出四不像。

    scope: "project" 只对本项目生效; "global" 对该层级下的**所有项目**生效
    (``layer="personal"`` + ``scope="global"`` 只对你自己的所有项目生效; ``layer="team"`` + ``scope="global"`` 对全团队所有项目生效)。
    只有用户说这条「所有品都这样」时才用 global; 拿不准就用 project。

    applicability: 方向档, 只认三个值 —— ""(通用, 默认) / "产品向" / "流量向"。
      同一条技艺在两个方向上经常是相反的要求(结尾要不要收口、正文出不出品牌
      名、罗列还是叙事), 混成一条必然打架。用户说的是"写产品向的时候这样"就
      传 "产品向"; 没提方向就留空。**不确定就留空** —— 通用的多注入一条看得见,
      设错方向会让规则在该生效的项目上静默缺席。

    check(可选): 规则是**词表 / 某个词能不能出现在哪 / 字数范围**时, 再带一份代码能查的形状, 存档时服务端逐篇查,
    命中回在 score_drafts 的 ``rule_checks`` 里。content 照旧写人话, check 是它的机器版:
      · {"kind": "forbidden_word", "words": ["词1", "词2"], "where": ["title", "body"]}  —— 这些词不能出现
      · {"kind": "required_phrase", "any": ["话术1", "话术2"], "where": ["body"]}         —— 至少出现一个
      · {"kind": "max_len", "max": 300, "min": 150, "where": "body"}                       —— 字数范围(不算空白和话题),
        max / min 至少给一个, where 只认 title / body
      · {"kind": "forbidden_regex", "pattern": "...", "where": [...]}                       —— 固定写法(正则最长 300 字, 会做安全检查)
      · {"kind": "free_text"}                                                               —— 撤掉这条的代码检查(存档时、
        check_rules 里编出来的都不跑; check_rules 的规则题照判。Jev 只把它编成了代码检查、没有规则题的, 撤掉之后就没有
        东西查它了, check_rules 数在 rules.code_withdrawn, 不说它守住了)
      where 可选 title / body / tags / comments, 不传就是 ["title", "body"]。语气、结构这类判断不了的不要带 check。
      词的开头 / 结尾是英文字母数字的, 那一头按词边界认: "Q群" 不算出现在「QQ群」里、"A货" 不算出现在「AA货」「1:1A货」里
      (所以「TV信号」里也不算有 "V信") —— 两种写法都要拦就都列上。
      check 写错会报错且这条规则不落库: 照报错改了再调一次。返回里的 ``check`` 是库里存下的那份。
      规则开头那一句只说评论时, check 只查评论(where 存成 ["comments"], 返回里带 ``check_where_note``); 这条其实是说
      笔记的(比如不让正文写求评论的话), 就带着 where(如 ["title", "body"])再调一次, 明说的 where 照存。
      只说评论的规则带 max_len 时不存 check(字数检查只数标题 / 正文), 规则原文照记, 返回里同样带 ``check_where_note``。

    user_said(可选, 每次都尽量传): 用户说这条规矩时的那句原话, 原样摘一句, 不改写、不总结(最多留 300 字)。用户以后问
      「这条是什么时候、怎么录进去的」, my_rules 和「本项目的规定」那一页上给他看的就是这一句。只放说这条规矩的那一句:
      不放稿子正文, 不放别的项目的事 —— 带了别的项目专属词的这一句不会存(规则照记, 返回里带 ``user_said_note``)。
      同一条规则以前记过的, 留着的是第一次的那一句。返回里的 ``user_said`` 是库里留着的那一句。

    返回里的 ``given_when_writing_comments``: 这条规则写评论时(comments_for)给不给。管评论的规矩 content 开头写「评论区：」就给。
    带 ``muted_note`` 的是这条规则正停用着(写稿、写评论都不给), 里面说了怎么恢复。

    记下之后服务端会在后台把这条规则交给 Jev 编成写后检查(几分钟内好), 之后 ``check_rules`` 就会查它。不用等、不用管。
    """
    # 故意不包 _safe: 这是【写】操作, 且写的可能是 hard 合规规则。写失败若
    # 报成功, 这条规则会静默缺席之后的每一份简报 —— 而用户以为已经记住了。
    # 2026-12-11(docs/deskcore.md §3.53): 新记 / 合并往 rule_edits 留痕, 留痕里的名字和钥匙指纹是 app 注入的
    # _caller_name / _caller_key_fp(调用方自己传的一律被 app 摘掉), 不进工具说明、不出现在入参里。
    try:
        out = core.record_rule(core.sb(), project_id, content,
                               severity=severity, scope=scope, layer=layer,
                               user_id=_user_id, team_id=_team_id,
                               team_rule_admin=_team_rule_admin,
                               applicability=applicability, check=check, user_said=user_said,
                               by_name=_caller_name, by_key=_caller_key_fp)
    except core.rulecheck.CheckError as exc:
        # check 写错是参数问题(400), 不是服务坏了(500): 500 会让模型拿同一个 check 一直重试
        raise InvalidInput(f"check 写错了, 这条规则没记: {exc}") from exc
    except core.RuleInputError as exc:
        # 方向档 / 原文 / 档位 / 层级写错同理(外部审计 11-02 F06): 校验都在写库之前, 报这个时一行没写
        raise InvalidInput(f"这条规则没记: {exc}") from exc
    # 2026-10-30 复审: 不再带 archive_pending(W-29 原来带, 理由是记规则多半是看了稿给的反馈、改完的稿子同样要存档)。团队共用
    # 一个身份, 一场只说了「以后别用感叹号」的对话也会拿到队友没存的牌和「都存完再给用户看」; 而这场真抽了牌的, 改完的稿子
    # 照样要过 check_drafts(带 angle_key), 提醒在那里一样到。
    return out


def record_edit(project_id: str, ai_title: str, ai_body: str,
                my_title: str, my_body: str, note: str = "",
                _user_id: str | None = None, _team_id: str | None = None) -> dict:
    """用户手动改了稿子时调这个 —— 这是让文风变得像本人的【最强信号】。

    传 AI 原版和用户改成的样子。调校笔记按当前写手身份独立沉淀(只影响你自己, 与项目共享基线冲突时以你的个人调校笔记为准)。

    note 可选, 传用户自己说的原因(比如"太夸张了")会让提炼更准。

    用户改成的那一版(my_title / my_body; 没改标题就是 AI 原版的标题)写作台也会记下来: 他把这一版发出去以后, 写作台能按
    内容把帖对回来, 不用他再做什么 —— 所以 ai_* / my_* 都传整篇(标题和全文): 他只贴回改过的那一段, 就把那一段换进 AI
    原版里拼成整篇再传; 只传那一段, 学得到他改的地方, 发出去的帖却对不回来。那一版是他自己写的, 不用先过 check_drafts。
    他要你在他那版上接着改的, 你改出来的那一版照常先过 check_drafts。

    ⚠️⚠️ **这是两步里的第一步, 调完还没结束。**
    返回值里的 distillation_task 是【交给你做】的: 按 instruction 的口径, 拿
    existing_notes 和 edits 提炼出【更新后的完整笔记】, 然后调 save_my_style
    写回去。不写回去的话这次精修等于白喂 —— diff 存下来了, 但文风不会变,
    而且没有任何报错。

    为什么让你做而不是服务端做: 蒸馏就是文本提炼, 你本来就在一个有模型的环境
    里; 服务端自己调 LLM 会多一个 key、多一个故障点, 也违反"推理归平台、MCP
    只做数据操作"的分工。

    ⚠️ 只在用户【真的动手改了】的时候调。用户没改就通过的稿子不要传进来 ——
    从「没改」里推不出偏好, 硬推会让系统编造出根本不存在的风格规则。
    """
    _require_caller(_user_id, "record_edit", "调校笔记记不了")
    # 故意不包 _safe: 写。这是"裂变"的唯一入口, 静默失败 = 文风永远长不出来。
    with _core_value_errors_as_input():
        return core.record_edit(core.sb(), project_id, user_id=_user_id, team_id=_team_id,
                                ai_title=ai_title, ai_body=ai_body,
                                my_title=my_title, my_body=my_body,
                                note=note or None)


def label_example(item_id: str, label: str, _user_id: str | None = None) -> dict:
    """把某条历史稿标成正面案例或反面案例。

    label 传 "positive" / "negative" / "none"(撤销)。

    只能标当前写手自己名下的稿子, 不在名下的会报错。标了的只注入你自己的写作风格池, 不会串到其他写手。

    正例会作为学习样本注入以后的写作; 负例作为「主动规避」的反面教材。

    ⚠️ 负例只标【你看了内容、判定它就是差】的稿子。不要因为某条数据不好就标
    负例 —— 数据不好有太多与内容无关的原因(没进流量池、账号限流、时机不对),
    那样会把被埋没的好内容也标成垃圾。
    """
    _require_caller(_user_id, "label_example", "不能标正负例")
    # 故意不包 _safe: 写。标记没落库却报成功, 用户不会再标第二次。
    with _core_value_errors_as_input():
        return core.label_example(core.sb(), item_id,
                                  None if label in ("none", "", None) else label,
                                  user_id=_user_id)


def my_style(project_id: str, _user_id: str | None = None,
             _team_id: str | None = None) -> dict:
    """看这个项目上积累的风格资产: 项目共享基线、你自己的个人调校笔记、喂过多少次精修、你的正负例数。

    也用于回答「你现在记住了我什么」这类问题。项目共享基线(shared_calibration)全队共用,
    个人调校笔记(my_calibration)与正负例按写手各自独立保留。

    ⚠️ 看一眼 pending_distillation。大于 0 说明有精修【还没被吸收进笔记】——
    多半是上次调了 record_edit 却没接着调 save_my_style(比如会话中断了)。
    这时返回值里会直接带上 pending_distillation_task, **材料和口径都在里面**,
    照着提炼完调 save_my_style 就能补上, 不需要让用户把稿子再喂一遍。
    """
    _require_caller(_user_id, "my_style", "调校笔记看不了")
    return _safe(core.my_style, core.sb(), project_id, user_id=_user_id, team_id=_team_id)


def save_my_style(project_id: str, notes: str,
                  edit_ids: list[str] | None = None,
                  expected_revision: str | None = None,
                  _user_id: str | None = None,
                  _team_id: str | None = None) -> dict:
    """把提炼好的个人调校笔记写回去 —— record_edit 的【第二步】。只更新你自己的个人调校笔记, 不影响其他写手和团队共享基线。

    notes 传【完整的新笔记】, 不是增量。它会整个替换掉旧笔记, 所以要在
    existing_notes 的基础上改写(合并同类项、冲突时以新观察为准), 别只写新增的
    那几条 —— 那样会把以前积累的偏好全丢掉。

    edit_ids **原样传** distillation_task 里给你的那一份。它决定哪几条精修被
    标记为"已吸收"。
    expected_revision 也必须从同一份任务原样传回。漏了版本或任务过期会拒写, 笔记和精修都不改:
    调 my_style 重取 pending_distillation_task, 基于最新 existing_notes 重新合并后再存。
    ⚠️ 不传的话只更新笔记、不销任何账 —— 这正是「用户说这条笔记不对, 直接
    改一下」应有的行为: 手动改写笔记不等于吸收了那些待处理的精修, 顺手把它们
    标掉会让它们静默消失。所以两种用法泾渭分明:
      · 吸收精修  → 传 edit_ids
      · 手动改笔记 → 不传

    返回值里看两样: edits_absorbed(真销掉几条) 和 pending_distillation
    (还剩几条)。剩的不为 0 说明没吸收完 —— 待吸收超过一次快照(8 条)时是正常
    的, 接着做下一批。
    """
    _require_caller(_user_id, "save_my_style", "调校笔记存不了")
    # 故意不包 _safe: 写。这是"裂变"闭环的最后一步, 静默失败 = 前面白做。
    with _core_value_errors_as_input():
        return core.save_my_style(core.sb(), project_id, notes,
                                  user_id=_user_id, team_id=_team_id,
                                  edit_ids=edit_ids, expected_revision=expected_revision)


def my_rules(project_id: str, _user_id: str | None = None,
             _team_id: str | None = None,
             _team_rule_admin: bool | None = None,
             _caller_key_fp: str | None = None) -> dict:
    """列出这个项目上对你生效的**全部规则**(团队共享规则 + 你自己的个人规则, 含 global 规则, 含试用档和已停用的)。
    每条规则带 ``layer``(``"team"`` 团队规则 / ``"personal"`` 个人规则)和 ``editable``(你能否用 set_rule_state 改动它)。

    什么时候调:
      · 用户问"你现在都记着我什么规矩""这个项目守着哪些规则";
      · 用户抱怨某条规则【没生效】 —— 台账里的 state 会直接告诉他为什么
        (试用 / 已停用 / 方向不符), 不用猜;
      · 用户想清理规则库之前, 先给他看一遍。

    每条的 state:
      · 生效中   —— 这次写稿会注入
      · 方向不符 —— 它是另一个方向(产品向/流量向)的规则, 本项目不注入
      · 试用     —— 还在候选档, 不进简报、写评论也不给, 现在不用守; 等攒够票或用户手动 promote
      · 已停用   —— 用户自己 mute 掉的, muted_until 到期自动恢复

    试用、已停用的和生效中的规则或 comment_set 说法不一样, 不算冲突(``state_note`` 也这么说)。
    带 ``check`` 的是存档时代码会查的: 给的是查的时候真用的那一份(开头那一句只说评论的规则只查评论, 带一句 ``check_note``)。
    改档位用 set_rule_state: 个人规则你可随时改, 不用等负责人; 团队规则只有团队规则管理员可改(普通写手只读, 如需调整请找负责人或团队规则管理员)。
    一组评论的配比(comment_set 里提品牌、中性、短评的几个数)不在这份台账里: 用户明说要改这个项目的配比时用 set_comment_mix。
    交付稿每篇几个话题、带哪几个固定话题(有交付模板的项目)也不在这里: 用户明说要改时用 set_delivery_tags。

    返回里的 ``page``(有就给用户): ``page.note`` 是这个项目现在全部规定排好版的页面的链接 —— 团队规则、你的个人规则、
    交付稿的话题、评论的配比、项目总要求都在上面, 比这份台账全; 每条规则下面还有下一批带不带、近 30 天查了几篇守住几篇。
    ``page.note`` 里说能在页面上停用、恢复的, 用户自己能改的本项目规则在页面上点「停用 90 天」或「恢复」就改好了, 不用
    再在对话里改一遍; 页面上别的(改字、删除、试用转生效、改方向)还是在对话里说。
    用户问「这个项目有哪些规定」「哪一条是什么时候、怎么录进去的」「哪条用上了」时, 把
    ``page.note`` 那一行原样给用户, 链接一个字不改, 不用自己另排一份网页(``page_next_step`` 也这么说)。
    每条规则的 ``user_said`` 是录这条规则时用户的原话(2026-12-02 起 record_rule 记的); 没有这一项的是当时没有记, 照实说。
    用户把页面上的一句贴回来(比如「停用这条规则(编号 xxxxxxxx): …」): 编号是 memory_id 的前 8 位, 在这份台账里找到那一条,
    用 set_rule_state 照做。
    """
    _require_caller(_user_id, "my_rules", "规则台账不可用")
    # 读, 可降级: 看不到台账不影响写稿。认不出人不是"看不到台账", 上面那行已经拒了(同项目归属的口径)。
    # _caller_key_fp: 链接上带它(v4), 页面上才有停用 / 恢复的按钮; 点的时候按它查**现在的**钥匙记录(docs/deskcore.md §3.50)
    return _safe(core.my_rules, core.sb(), project_id, user_id=_user_id, team_id=_team_id,
                 team_rule_admin=_team_rule_admin, key_fp=_caller_key_fp)


def reembed_my_rules(batch: int = 50, _user_id: str | None = None,
                     _team_id: str | None = None,
                     _team_rule_admin: bool | None = None) -> dict:
    """给你有权维护的缺向量规则补算向量(个人规则; 若是团队规则管理员则含团队规则), 一次一批(最多 50 条)。

    什么时候调: `my_rules` 的 counts 里出现「缺向量」时。用户也可能直接说
    「补一下向量」「规则的相关性筛选没生效」。

    **没向量的规则不会报错、照常注入**, 只是不参与相关性筛选 —— 也就是跟
    这次要写的东西毫不相干时也会挤进简报。补完就正常了。

    返回 `remaining` 大于 0 就**再调一次**, 直到它变成 0。
    ⚠️ 但返回里带 `warning`(查到了却一条没补上)时**不要再调** —— 再调还是
    同一批, 只会白花钱。把 warning 原样告诉用户。
    """
    _require_caller(_user_id, "reembed_my_rules", "补算功能不可用")
    # 故意不包 _safe: 写。而且它的失败模式全是"看起来跑完了其实没干活",
    # 包成带 error 的"成功"正好把这些状态码埋掉。
    return core.reembed_my_rules(core.sb(), user_id=_user_id, batch=batch,
                                 team_id=_team_id, team_rule_admin=_team_rule_admin)


def set_rule_state(memory_id: str, action: str, days: int = 90,
                   direction: str = "", _user_id: str | None = None,
                   _team_id: str | None = None,
                   _team_rule_admin: bool | None = None,
                   _caller_name: str | None = None,
                   _caller_key_fp: str | None = None) -> dict:
    """改一条规则的档位 —— 停用 / 恢复 / 升降档 / 设方向。**不改内容**。

    memory_id 从 my_rules 的返回里拿。
    权限: 你可以随时改自己的个人规则(``layer="personal"``); 团队规则(``layer="team"``)只有团队规则管理员可改,
    普通写手尝试改动会被拒绝; 任何人都不能改其他写手的个人规则。

    action:
      · "mute"          —— 停用 days 天(默认 90)。用于"这条最近别用了"。
        到期自动恢复, 所以不确定要不要永久去掉时用这个。
      · "unmute"        —— 立刻恢复。
      · "retire"        —— 降回试用档, 不再进简报。用于"这条不对/过时了"。
        **不删行**, 以后还能 promote 回来。
      · "promote"       —— 试用 → 生效。用于用户明确说"这条留着, 以后都这样"。
      · "set_direction" —— 配合 direction 参数设成 "产品向" / "流量向" / "通用"。

    ⚠️ 用户说"别用这条了"时先问一句是**暂时**还是**以后都不要**: 前者 mute,
    后者 retire。分不清就用 mute —— 它会自己到期, 猜错的代价小。
    写评论时用户说哪条个人规则过时了, 当场改即可, 不用等负责人; 若是团队规则(``layer="team"``)且当前不是管理员, 照实请用户找负责人或团队规则管理员处理。
    """
    _require_caller(_user_id, "set_rule_state", "拒绝改动规则")
    # 故意不包 _safe: 写。静默失败 = 用户以为关掉了的规则还在每一份简报里,
    # 或者以为留下的规则其实没生效 —— 两个方向都是无声的。
    # 2026-12-11(docs/deskcore.md §3.52): 改动走 027 留痕(via='chat'), 留痕里的名字和钥匙指纹是 app 注入的
    # _caller_name / _caller_key_fp(调用方自己传的一律被 app 摘掉), 不进工具说明、不出现在入参里。
    with _core_value_errors_as_input():
        return core.set_rule_state(core.sb(), memory_id, action,
                                   user_id=_user_id, team_id=_team_id,
                                   team_rule_admin=_team_rule_admin,
                                   days=days, direction=direction,
                                   by_name=_caller_name, by_key=_caller_key_fp)


def set_comment_mix(project_id: str, mix: dict, _user_id: str | None = None,
                    _caller_name: str | None = None, _team_id: str | None = None) -> dict:
    """改这个项目一组评论的配比(comments_for 回的 comment_set 里那几个数)。**只在用户明说要改这个项目的配比时调。**

    什么时候调: 用户明说这个项目以后的评论都按新的配比写(「以后提品牌的放到七成」「这个项目不用数短评了」)。改完之后写这个
    项目的人都按新的数, 不用找负责人。这一类不用 record_rule 记: 记成规则不生效, 说法不一样时以 comment_set 为准。
    什么时候不调:
      · 用户只是这一组想要别的配比(「这次每条都带品牌」): 不调。这一组照用户说的写, 交付时一句话说明和项目定的配比不一样,
        项目的数不动;
      · 用户没说要改: 不调。score_comments 说提品牌超了、中性或短评不够时, 照它点名的几条改评论; **不为了让检查通过去改配比**,
        也不替用户决定要改。拿不准用户说的是只这一组还是以后都这样, 先问一句。

    ``mix`` 里只放要改的那几项, 没放的不动:
      · brand_max   —— 一组里提到品牌的最多几成
      · neutral_min —— 至少几成是中性评论(不提品牌、不夸也不劝)
      · short_min   —— 至少几成是一句话短评
      · short_chars —— 多少字以内算一句话短评(6~40 的整数)
    几成可以写小数(0.5)也可以写百分数(50 或 "50%"), 都是五成; 写 1 是全部(100%), 要 1% 写 0.01 或 "1%"。
    七成写 0.7 或 70, 不要写 7(7 是 7%)。
    brand_max 写 1、下限写 0 就是这一样不限了; 值写 null 是把这一项去掉(不再数)。brand_max 加 neutral_min 不能超过 100%
    (中性评论是不提品牌的): 要把提品牌的上限放到 100%, 同一次把 neutral_min 写 0 或 null。
    例: ``{"brand_max": 0.7}``、``{"short_min": null}``、``{"brand_max": 60, "neutral_min": 20}``。
    评论贴进飞书哪一列(comment_set 的 column)这里改不了: 它和发布记录里数评论的那一列是绑着的。mix 里带 column 会报错、
    什么都不改; 用户要换列请找负责人。

    返回:
      · changed —— 改了没有。和现在一样就是 false, 什么都没写
      · before / after —— 改之前、改之后的四个数(没定的是 null)
      · summary —— 一句话: 哪几项从多少改成了多少。**原样告诉用户**
      · comment_set —— 改完之后的 ``lines`` 和 ``column``, 和 comments_for 回的同一个样子(等于不限的那一项不出句子);
        一个在数的数都没有了就带一句 ``comment_set_note``(这个项目不数配比了), 项目也没配列时 comment_set 是 null
    这一组还没交的评论照新的配比写, 再判时 score_comments 用的就是新的数。谁在什么时候把什么改成了什么, 写作台留着最近
    20 次的记录。
    报错里说哪个数不对的, 照着改参数再调; 说这个项目的设置现在改不了的, 照实告诉用户、请用户找负责人看一下, 不重试。
    """
    _require_caller(_user_id, "set_comment_mix", "配比改不了")
    # 故意不包 _safe: 写。包成带 error 的"成功", 模型会以为配比改了, 接着按新的数写、按旧的数被判。
    # 时间和是谁在这一层取(留痕用): core 不看钟; 名字是服务端那把钥匙的备注名(app 注入, 调用方传不进来), 不是钥匙本身。
    at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        return core.set_comment_mix(core.sb(), project_id, user_id=_user_id, team_id=_team_id, mix=mix,
                                    by=(_caller_name or "").strip()[:40], at=at)
    except core.CommentMixError as exc:
        raise InvalidInput(str(exc)) from exc


def set_delivery_tags(project_id: str, content: int | None = None, fixed: list[str] | None = None,
                      _user_id: str | None = None, _caller_name: str | None = None,
                      _team_id: str | None = None) -> dict:
    """改这个项目交付稿的话题: 每篇写几个话题、固定加哪几个话题(open_project 的 delivery_requirements 里 tags 和 fixed_tags
    那两样)。**只在用户明说这个项目以后都这样时调。**

    什么时候调: 用户明说这个项目以后的话题个数或固定话题换了(「以后标签前4个跟正文、后5个跟痘痘, 不要那5个品牌标签」
    「这个项目以后不加固定话题了」)。改完之后写这个项目的人交付稿都按新的拼, 不用找负责人。这类话里说话题该写什么
    (跟正文、跟痘痘)的那一半照旧用 record_rule 记成规则; 个数和固定话题是交付模板管的, 记成规则不生效, 用这个工具改。
    上面第一句是每篇 9 个、不要固定话题: content=9, fixed=[]。
    什么时候不调:
      · 用户只是这一批想要别的话题(「这次多加两个」「这批先不带品牌话题」): 不调。交付稿的话题行是按项目的设置拼的, 一批
        单独改不了: 这一批照 delivery_requirements 写, 交付时一句话告诉用户这批的话题还是照项目的设置、和他这次要的哪里
        不一样, 要的话交付后他自己在稿子里改; 用户说以后都这样, 再调这个工具;
      · 用户没说要改: 不调。score_drafts 说话题不够时照它补齐; **不为了让检查通过去改话题个数或固定话题**, 也不替用户决定
        要改。拿不准用户说的是只这一批还是以后都这样, 先问一句。

    参数(至少给一个, 不给的那一样不动):
      · content —— 每篇写几个话题(0~10 的整数), 不算固定话题和按条件加的
      · fixed —— 固定话题的完整列表: 新给的一份整个换掉现在的(不是往里加), 每篇交付稿的话题行都带, 带不带 # 都行;
        不要固定话题写 []。最多 10 个(负责人锁定的另算), 新加的一个最多 20 个字
    有的固定话题是负责人锁定的(客户要求必带): fixed 里没写它也会留着, 回包的 kept_locked 列出这几个, summary 里也说了;
    跟用户说清这几个是负责人锁定的、这里去不掉。按条件加的话题(标题或正文提到某个词才加)这里改不了, 改了固定话题时
    summary 会顺带说一句它们照旧。

    返回:
      · changed —— 改了没有。和现在一样就是 false, 什么都没写
      · before / after —— 改之前、改之后的 {content, fixed}
      · kept_locked —— 【有才出现】fixed 里没写、因为锁定留下来的那几个
      · summary —— 一句话: 哪一样从什么改成了什么。**原样告诉用户**
      · delivery_requirements —— 改完之后每篇 draft 要带什么, 和 open_project 回的同一个样子: 这一批接下来照它写
      · next_step —— 接下来怎么做
    这一批还没存档的稿子照新的写; 已经交付的不用重存(之前交付过的那几批, 页面上和改其中某篇重存时也按新的设置拼, 用户要
    之前的样子用当时交给他的那一份)。谁在什么时候把什么改成了什么, 写作台留着最近 20 次的记录。
    报错里说哪个参数写得不对(不是整数、不是一组话题、有一项不是话题)的, 照着改参数再调; 超出上限的(个数 0~10、固定话题
    最多 10 个、新加的一个最多 20 个字)是用户要的, 不自己改小、删掉几个或改短了再调: 告诉用户上限, 问他要哪样。说这个项目
    改不了、请用户找负责人的, 照实告诉用户, 不重试。
    """
    _require_caller(_user_id, "set_delivery_tags", "话题设置改不了")
    # 故意不包 _safe: 写。包成带 error 的"成功", 模型会以为改了, 接着按新的个数写、交付稿却照旧的拼。
    # 时间和是谁在这一层取(留痕用, 同 set_comment_mix): core 不看钟; 名字是 app 注入的钥匙备注名, 不是钥匙本身。
    at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        return core.set_delivery_tags(core.sb(), project_id, user_id=_user_id, team_id=_team_id,
                                      content=content, fixed=fixed,
                                      by=(_caller_name or "").strip()[:40], at=at)
    except core.DeliveryTagsError as exc:
        raise InvalidInput(str(exc)) from exc


def export_to_feishu(project_id: str, batch_id: str = "", version_ids: list[str] | None = None, dry_run: bool = False,
                     _user_id: str | None = None, _caller_name: str | None = None,
                     _team_id: str | None = None) -> dict:
    """把存过档的稿子导进这个项目的飞书排期表: 服务端直接在表里建行, 一篇一行, 正文写进项目定好的那一列, 稿件 ID 一并写进去
    (之后用户在飞书里怎么改字, ID 不变, 发出去之后按 ID 对回是哪一篇、哪一批)。**只在用户明说要导出 / 放进飞书时调。**

    什么时候调: 用户定下要哪几篇之后, 明说把它们导出、导进飞书、放进排期表(「这几篇导出到飞书」「第 2、5 篇放进排期表」)。
    导的是 score_drafts 存过档的稿子: 还没存档的先存档; 用户改过的那几篇先带 ``replaces_version_id`` 重存, 再导最新的一版。
    什么时候不调:
      · 用户没说要导出: 不调, 也不主动问要不要导出。score_drafts 存完档照常把交付稿交给用户, 导出不是必经的一步;
      · 用户只是要看稿子、要一份能复制的: 给 ``delivery.text`` 或排好版的页面, 不调这个工具;
      · 评论不导: 这里只导笔记(写进去的就是交付稿里笔记那一格: 标题、正文、话题)。

    参数(``batch_id`` 和 ``version_ids`` 给一个就行):
      · batch_id —— score_drafts 返回的 ``batch_id``: 导这一批里每一篇现在的那一版(它只是那次新建的一批: 那次存的稿子里
        有改稿重存的, 改稿挂在原来那一批上, 要导就传 version_ids)
      · version_ids —— 只导这几篇: score_drafts 返回的 ``version_ids`` 里用户要的那几个(改稿重存过的用最近一次返回的)。
        两个都给时以 version_ids 为准(点名的可以分在几批里: 改稿重存的那几篇挂在原来那一批上)。一次最多 100 篇, 多了分几次
      · dry_run —— true 是试跑: 读飞书表、算会建几行, 飞书里什么都不写。用户想先看一眼会导哪几篇时用

    返回:
      · ok —— 这次有没有照预期做完; false 就是没导成
      · status —— exported(建了行)/ nothing_new(这几篇之前都导过, 没有再建)/ dry_run / already_submitted(飞书认出同一批
        之前提交过, 没有重复建行); 没导成时是原因: not_configured、no_target、content_column_missing、feishu_error 等
      · message —— 一句话: 导了几篇、跳过几篇、要注意什么; 没导成时是原因和该找谁。**原样告诉用户**(参数不对的那几种除外,
        见下面「没导成时」)
      · created / skipped —— 新建了几行、因为之前导出过跳过了几篇
      · rows —— 每篇的 ``version_id``、标题、``outcome``(created / already_exported / would_create / already_submitted)、
        飞书里的 ``record_id``
      · missing_version_ids —— 【有才出现】点名了但没导的: 不属于这个项目, 或者还没存档
      · added_columns —— 【有才出现】表里原来没有、这次自动建好的列: 稿件 ID 列, 和「撰稿人」那一列(要填名字时才建)
      · cover_not_written —— 【有才出现】带封面文案的几篇, 封面文案没写进飞书(表里没有对应的那一列文本列; 有就写进
        去)。行照样建了, 照 message 说一句就行, 不用让用户做什么
      · writer_not_written —— 【有才出现】这次建的几行「撰稿人」那一格没填(表里那一列不是文本列、正文列就叫这个名字,
        或者写作台没登记调用者的名字; 表里没有这一列时会自动建上再填)。行照样建了, 照 message 说一句就行, 不用让用户做什么
      · would_write_writer / would_write_cover —— 【dry_run 才有; 后一个是要导的里有带封面文案的才有】真导出时会不会填
        「撰稿人」那一格 / 写封面文案(true / false); 不会的同样带 writer_not_written / cover_not_written
      · retry_version_ids —— 【有才出现, status 是 pending_first】上次不确定导进去没有的那一组, 先原样再导一次(见下面)
      · next_step —— 接下来怎么做
    同一版重复导出不会重复建行: 之前导过的跳过, message 里会说。飞书里已有的行写作台不改不删: 一篇稿子导出之后又改过重存
    再导的, 飞书里会多一行新的, 旧的那一行请用户自己删(message 会说)。
    没导成(``ok`` 是 false)时照 ``next_step`` 做, 分四种:
      · 参数不对(status 是 bad_request / too_many / nothing_to_export): 这是调用这一边的事, 不用念给用户 —— 照 message
        改对了再调一次(batch_id / version_ids 原样用最近一次 score_drafts 返回的, 超过 100 篇分几次);
      · message 说了过一会儿再试的(飞书忙、连不上、不确定建进去没有): 把 message 原样告诉用户, 过一两分钟原样再调一次。
        在那之前**不要让用户自己把这几篇贴进飞书**: 可能已经建进去了, 再贴就是重复的行;
      · 上次有几篇不确定导进去没有、这次要导的和它们有重叠(status 是 pending_first): 这次没有建行。把 message 告诉用户,
        然后自己接着做两步: 先用返回的 ``retry_version_ids`` 原样再导一次(只传 version_ids), 成了再用这次的参数调一次;
      · 别的(飞书或配置的问题): 不重试, 把 message 原样告诉用户 —— 稿子不受影响, 用户照旧可以自己把稿子贴进飞书。
        不要因为这一类去重存稿子、换项目或换参数试。这一类里 message 说这几篇不确定建进去没有的是例外(这次或上次
        提交之后没拿到明确的回答, 行可能已经在表里): 同样不重试, 但**不要让用户直接贴**, 先请用户到飞书表里看一眼
        这几篇在不在, 不在的再贴。
    认不出调用者、项目不属于当前调用者时照别的工具一样报错(不重试, 请用户找负责人)。
    """
    _require_caller(_user_id, "export_to_feishu", "稿子导不出去")
    # 故意不包 _safe: 写(往飞书表里建行)。认不出人 / 项目不归调用者照抛; 过了这道闸之后的失败 feishuexport 自己收成
    # ok=false 的结果加一句给写手看的话, 不抛(导出不成不该变成一次工具故障: 稿子早就存档了, 交付不受影响)。
    # 时间和是谁在这一层取(台账用, 同 set_comment_mix): 名字是 app 注入的钥匙备注名, 不是钥匙本身。
    at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return feishuexport.export_to_feishu(core.sb(), project_id, user_id=_user_id, team_id=_team_id,
                                         batch_id=batch_id or None, version_ids=version_ids, dry_run=dry_run,
                                         by=(_caller_name or "").strip()[:40], at=at)


# 工具注册表 —— app.py 和 cli.py 共用。
# 值 = (函数, 是否需要服务端注入调用者身份)
#
# ⚠️ 审计 COR-015 之后【全部为 True】, 而且应该一直是 True。原来
# list_projects / borrow_lessons / check_drafts 三个是 False —— 那不是省事,
# 那是"这三个工具连调用者是谁都不问"的直接写照, 也正是越权读的入口:
#   · list_projects  → 全库项目台账 + 一批可以拿去喂别的工具的 project_id
#   · check_drafts   → 返回值回显撞车对象的标题, 等于一个历史标题读取接口
#   · borrow_lessons → 发给馆员的 brief 是拿项目行拼的(品牌/定位/战术)
# 新增工具时默认写 True; 想写 False 就得先说明它凭什么不需要知道是谁在调。
TOOLS = {
    "get_protocol":   (get_protocol,   True),
    "create_project": (create_project, True),
    "list_projects":  (list_projects,  True),
    "open_project":   (open_project,   True),
    "draw_angles":    (draw_angles,    True),
    "borrow_lessons": (borrow_lessons, True),
    "check_drafts":   (check_drafts,   True),
    "score_drafts":   (score_drafts,   True),
    "check_rules":    (check_rules,    True),     # 存档后按编译好的规则逐篇查, 只作建议(2026-10-20, D-121)
    "commit_drafts":  (commit_drafts,  True),     # 旧名, 等同 score_drafts(D-120 过渡期, 老 skill 还在调)
    "judge_draft":    (judge_draft,    True),
    "repair_plan_for": (repair_plan_for, True),
    "list_banks":     (list_banks,     True),
    "ack_edit_digest": (ack_edit_digest, True),
    "comments_for":   (comments_for,   True),
    "score_comments": (score_comments, True),
    "set_comment_mix": (set_comment_mix, True),  # 用户明说要改项目的评论配比时才调(2026-11-11); 协议冻结, 说明全在 docstring
    "set_delivery_tags": (set_delivery_tags, True),  # 用户明说要改项目以后的话题个数或固定话题时才调(2026-11-28); 协议冻结, 说明全在 docstring
    "export_to_feishu": (export_to_feishu, True),  # 用户明说要把存过档的稿子导进飞书时才调(2026-12-02); 协议冻结, 说明全在 docstring
    "project_context": (project_context, True),  # 存项目背景资料 / 看背景卡(2026-12-01, §3.47); 协议冻结, 落点在 create_project 的 context_next 和几个说明里
    "domain_knowledge": (domain_knowledge, True),  # 查行业知识库(2026-12-18, §3.60, D-238); 协议冻结, 落点在 open_project 的 knowledge 和 comments_for 的 domain_knowledge
    "ingest_published": (ingest_published, True),
    "record_rule":    (record_rule,    True),
    "record_edit":    (record_edit,    True),
    "save_my_style":  (save_my_style,  True),
    "label_example":  (label_example,  True),
    "my_style":       (my_style,       True),
    "my_rules":       (my_rules,       True),
    "set_rule_state": (set_rule_state, True),
    "reembed_my_rules": (reembed_my_rules, True),
}
