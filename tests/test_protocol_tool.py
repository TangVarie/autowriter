"""写作台协议从服务端下发 (get_protocol) 的契约。

背景: 本地 SKILL.md 拷到 WorkBuddy 之后改了没人提醒, 一次「评论规则更新」的请求
因为旧协议没有"评论"的落点, 模型跑去翻交付文档反复读同一个文件, 被平台判定
死循环强杀。所以协议正文搬到 deskcore/protocol.md, 由 get_protocol 每次下发;
skills/bywood-writing-desk/SKILL.md 缩成一根引线。

这里锁四件事:
  1. get_protocol 返回的就是盘上那份 protocol.md, 不带 frontmatter, 不为空
  2. 协议正文覆盖 TOOLS 里的每一个工具 —— 加工具不写协议, 模型就不知道何时调它
  3. skill 文件携带【完整协议】且与 protocol.md 逐字一致 —— 正文的主副本在
     skill 里(进系统提示), get_protocol 只核版本, 版本对不上时才下发正文。
     (2026-09-10 曾反过来只留引线, 09-11 起入库率从 110% 掉到 22%, 见
     tools.get_protocol 的说明)
  4. REST 通道打得通, 且协议对所有人一样 —— 它是流程文本, 不按人裁剪
     (工具照旧绑身份, 那是 test_all_tools_now_require_caller_identity 守着的
     总保险, 不为它开例外)
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path

import pytest

import deskcore.tools as T

REPO = Path(__file__).resolve().parent.parent
STUB = REPO / "skills" / "bywood-writing-desk" / "SKILL.md"


def test_get_protocol_returns_the_file_on_disk():
    out = T.get_protocol()
    on_disk = T.PROTOCOL_PATH.read_text(encoding="utf-8").strip()
    assert out["protocol"] == on_disk
    assert out["chars"] == len(on_disk) > 1000, "协议不该是一句话"
    assert re.fullmatch(r"[0-9a-f]{12}", out["version"])
    assert not out["protocol"].startswith("---"), "协议正文不该带 skill frontmatter"


def test_protocol_version_tracks_content(tmp_path, monkeypatch):
    before = T.get_protocol()["version"]
    p = tmp_path / "protocol.md"
    p.write_text(T.PROTOCOL_PATH.read_text(encoding="utf-8") + "\n多一行\n",
                 encoding="utf-8")
    monkeypatch.setattr(T, "PROTOCOL_PATH", p)
    assert T.get_protocol()["version"] != before


def test_empty_protocol_raises_instead_of_returning_success(tmp_path, monkeypatch):
    """协议拿不到必须停, 不能回一个带 error 的"成功"让模型按旧版本继续。"""
    p = tmp_path / "protocol.md"
    p.write_text("   \n", encoding="utf-8")
    monkeypatch.setattr(T, "PROTOCOL_PATH", p)
    with pytest.raises(RuntimeError):
        T.get_protocol()


# 协议冻结期间加的工具(协议版本不动, 写手不用重导 skill): 协议里没有它的名字, 落点在别的工具的回包和它自己的说明里。
# 2026-12-22(§3.64): 协议升了一版, 下面五个都写进了协议, 这张表现在是空的。下次冻结期里再加工具时照旧记在这里。
# 加进这张表的条件钉在 test_tools_outside_the_protocol_have_a_landing_point 里, 不是「懒得写协议」的口子。
#   set_comment_mix(2026-11-11): comments_for 的 comment_set 第一句、next_step 和 score_comments 的 set_next_step 都点它的名。
#   set_delivery_tags(2026-11-28): 用户说「以后话题…」时模型先想到的 record_rule, 和列规则台账的 my_rules, 两个说明都点它的名。
#   export_to_feishu(2026-12-02): 稿子存完档那一刻模型手里的 score_drafts 的说明点它的名(用户说要导出、或者对提醒点了头才调)。
#   project_context(2026-12-01, §3.47): 新项目建好时 create_project 回包里的 context_next(和 create_project 自己的说明)、简报里
#     stable 那一条(open_project 的说明: 用户问写作台知道什么时调它)、用户贴来一整份 brief 时模型先想到的 record_rule 的说明。
OUTSIDE_PROTOCOL: set[str] = set()


def test_protocol_mentions_every_tool():
    text = T.get_protocol()["protocol"]
    missing = [n for n in T.TOOLS if f"`{n}`" not in text and n not in OUTSIDE_PROTOCOL]
    assert not missing, f"这些工具在协议里没有落点, 模型不会知道何时调它: {missing}"
    stale = sorted(n for n in OUTSIDE_PROTOCOL if n not in T.TOOLS or f"`{n}`" in text)
    assert not stale, f"这几个已经进了协议或不在 TOOLS 里了, 从 OUTSIDE_PROTOCOL 里拿掉: {stale}"


def test_tools_outside_the_protocol_have_a_landing_point():
    """冻结期里加的五个工具: 协议里现在有了, 但手上还是旧协议的写手只能从别处知道什么时候调: 说明里自己写清「什么时候调 / 什么时候不调」, 而且用到它的那一刻
    模型看得到的话里点了它的名 —— 改配比: 每次写评论都会拿到的那几句(comments_for 的 comment_set 第一句和 next_step、
    score_comments 的 set_next_step); 改话题: 用户说「以后…」时协议叫它调的 record_rule, 和列规则的 my_rules;
    导出到飞书: 稿子存完档那一刻模型手里的 score_drafts 的说明。"""
    from deskcore import core, knowledge
    handed_out = {"set_comment_mix": (core.COMMENT_SET_HEAD, core.COMMENT_SET_NEXT_STEP, core.USER_MIX_NOTE,
                                      T.comments_for.__doc__, T.score_comments.__doc__),
                  "set_delivery_tags": (T.record_rule.__doc__, T.my_rules.__doc__),
                  "export_to_feishu": (T.score_drafts.__doc__,),
                  "project_context": (T.CONTEXT_NEXT, T.create_project.__doc__, T.open_project.__doc__,
                                      T.record_rule.__doc__),
                  # 行业知识库(§3.60): 订了包的项目 open_project 回包里的 knowledge.note、comments_for 的 domain_knowledge.note
                  "domain_knowledge": (T.open_project.__doc__, T.comments_for.__doc__, knowledge.BRIEF_NOTE,
                                       knowledge.COMMENT_NOTE)}
    assert OUTSIDE_PROTOCOL <= set(handed_out), "协议里没写的工具, 这里要有落点"
    for name, texts in handed_out.items():
        doc = T.TOOLS[name][0].__doc__
        assert "什么时候调" in doc and "什么时候不调" in doc and "返回" in doc, name
        for t in texts:
            assert name in t, (name, t[:40])


def test_get_protocol_is_the_same_for_everyone():
    fn, needs_user = T.TOOLS["get_protocol"]
    assert fn is T.get_protocol
    assert needs_user is True, "不给「所有工具都绑身份」那条保险开例外"
    a = T.get_protocol(_user_id="11111111-1111-1111-1111-111111111111")
    b = T.get_protocol(_user_id=None)
    assert a == b, "协议不按人裁剪"


def test_skill_carries_the_full_protocol_and_is_in_sync():
    """⚠️ 正文的主副本在 skill 文件里 —— 它进系统提示, 整场对话都在模型眼前。

    2026-09-10 曾反过来: skill 只留引线, 正文每次由 get_protocol 下发。09-11 起
    定稿入库率从 110% 掉到 22%, 写出去的稿子没有指纹, 下一批查重看不见它们。
    这条盯着两件事: skill 里真的有全文, 且和 protocol.md 逐字一致(否则又是
    两份正文各改各的)。改了 protocol.md 就跑 `deskcore.cli sync-skill`。
    """
    stub = STUB.read_text(encoding="utf-8")
    assert stub.startswith("---\nname: bywood-writing-desk\n")
    assert "`get_protocol`" in stub and "protocol_version" in stub
    state = T.skill_sync_state()
    assert state["in_sync"], (
        f"skill 里的协议({state['skill_version']})和 protocol.md"
        f"({state['protocol_version']})不是同一份 —— 跑 python -m deskcore.cli sync-skill")
    for heading in ("## 标准流程", "### 一、动笔前", "### 三、收反馈"):
        assert heading in stub, f"skill 里缺协议正文的章节: {heading}"


def test_get_protocol_with_the_current_version_is_tiny():
    """版本一致时**不发正文** —— 发了就等于回到 09-10 那个每场对话开头塞 34 KB 的形态。"""
    _, current = T.protocol_text()
    out = T.get_protocol(local_version=current)
    assert out["up_to_date"] is True
    assert "protocol" not in out
    assert out["version"] == current


def test_get_protocol_with_a_stale_version_sends_the_body_and_says_to_reimport():
    out = T.get_protocol(local_version="deadbeefcafe")
    assert out["up_to_date"] is False
    assert out["protocol"] == T.protocol_text()[0]
    assert "重新导入" in out["warning"]


def test_get_protocol_without_a_version_sends_the_body():
    """没装 skill 的客户端(或老客户端)照样能拿到全文。"""
    out = T.get_protocol()
    assert out["up_to_date"] is None
    assert out["protocol"] == T.protocol_text()[0]


def test_render_skill_refuses_a_file_without_the_marker():
    """没有标记行说明有人把 SKILL.md 改回了手工维护的一整份 —— 生成会盖掉他的改动。"""
    with pytest.raises(RuntimeError):
        T.render_skill("---\nname: x\n---\n# 手写的\n", "正文", "abcdef012345")


def test_render_skill_keeps_the_hand_written_head_and_replaces_the_body():
    head = "---\nname: x\n---\n\n# 引线头\n\n<!-- protocol_version: 000000000000 -->\n\n旧正文\n"
    out = T.render_skill(head, "新正文", "abcdef012345")
    assert out == ("---\nname: x\n---\n\n# 引线头\n\n"
                   "<!-- protocol_version: abcdef012345 -->\n"
                   "protocol_version: abcdef012345\n\n新正文\n")
    assert "旧正文" not in out


# ══════════════════════════════════════════════════════════════════════
# 「调用失败」不许被讲成「服务掉线」
#
# 2026-09-17 现场: 运营连着两天看到「DeskCore 服务又中断了（找不到规则操作
# 工具）。要重试连接，还是暂时跳过规则更新？」—— 而同一时刻 /health 是
# ok、18 个工具全在、`record_rule` 和 `set_rule_state` 一个不少。模型给自己
# 的困惑编了一个基础设施理由, 然后**让运营在这个假前提上做选择题**。
#
# 真正的伤害不是那句假话, 是那道选择题: 运营点「跳过」, 以为只是跳过一次
# 重连, 实际是那条规矩永久没进库 —— 而它不报错, 之后每次生成静默缺席。
# ══════════════════════════════════════════════════════════════════════

# 模型爱用的那几个编出来的原因。它们只许以「不许这么说」的形式出现。
FABRICATED_CAUSES = ("服务中断", "掉线", "网络波动")
FORBIDDING = ("不许", "不要", "不说", "不该")


def _blocks_about(text: str, needle: str) -> list[str]:
    """按 markdown 标题切块(标题连着它下面的正文算一块), 再挑出提到 needle 的。

    不按空行切: 标题天然自成一段, 而"这一段在讲什么"恰恰写在标题里 ——
    `## 工具调用失败 ≠ 服务掉线` 这行本身就是那条禁令。按空行切会把标题
    和它的正文拆开, 于是标题永远被判成"一段没有禁止语气的话"。
    """
    blocks, cur = [], []
    for line in text.splitlines():
        if line.startswith("#") and cur:
            blocks.append("\n".join(cur))
            cur = []
        cur.append(line)
    if cur:
        blocks.append("\n".join(cur))
    return [b for b in blocks if needle in b]


@pytest.mark.parametrize("cause", FABRICATED_CAUSES)
def test_protocol_only_ever_mentions_a_made_up_cause_to_forbid_it(cause):
    """协议里出现「服务中断」这种词, 只能是在禁止模型这么说。

    如果哪天它出现在一句陈述里(比如"服务中断时可以跳过"), 这条就该红 ——
    模型读到的是同一份文本, 它分不清哪句是禁令哪句是许可。
    """
    text = T.get_protocol()["protocol"]
    said = _blocks_about(text, cause)
    assert said, f"协议里没有管住「{cause}」这个说法"
    for p in said:
        assert any(w in p for w in FORBIDDING), \
            f"「{cause}」出现在一段没有禁止语气的话里:\n{p}"


def test_protocol_tells_the_model_how_to_actually_check_the_service():
    """光禁止不够 —— 不给判定手段, 模型只会换个词接着编。

    `get_protocol` 是最轻的一个工具, 拿它探活是唯一不用猜的办法。
    """
    text = T.get_protocol()["protocol"]
    probe = [p for p in _blocks_about(text, "get_protocol")
             if "连不上" in p or "活" in p]
    assert probe, "协议没告诉模型怎么判断服务是不是真没了"


def test_protocol_forbids_offering_to_skip_a_rule_update():
    """⚠️ 这条钉的是那道选择题本身。

    「要不要跳过」不是一个可以抛给运营的问题: 跳过的代价(规矩永久不落库、
    且无声)他看不见, 而他看到的「跳过更新」四个字听起来毫无风险。
    """
    text = T.get_protocol()["protocol"]
    said = _blocks_about(text, "跳过")
    assert said, "协议里没有管住「跳过」"
    assert any(any(w in p for w in FORBIDDING) for p in said), \
        "「跳过」没有以禁令的形式出现"
    assert any("无声" in p or "静默" in p for p in said), \
        "要说清跳过的代价是无声的 —— 不说清, 禁令就只是一句没理由的规定"


@pytest.mark.parametrize("must_carry", ["重试", "跳过"] + list(FABRICATED_CAUSES))
def test_the_stub_carries_these_rules_on_its_own(must_carry):
    """⚠️ 这条是这一组里最要紧的。

    这两条要写在引线头里 —— 正文之前、模型读到的第一段。它们管的正是
    「`get_protocol` 没调通」和「随便哪个工具失败了」的那一刻, 模型最容易在
    那一刻编一个原因、再抛一道选择题给运营。

    以后有人来精简引线头、理由是"这些正文里已经写了", 这条会拦住他。
    """
    stub = STUB.read_text(encoding="utf-8")
    said = _blocks_about(stub, must_carry)
    assert said, f"引线里没有「{must_carry}」—— 协议拿不到时这条规矩就失效了"
    if must_carry in FABRICATED_CAUSES:
        assert any(any(w in p for w in FORBIDDING) for p in said), \
            f"引线里「{must_carry}」不是以禁令出现的"


def test_rest_channel_serves_protocol(monkeypatch):
    testclient = pytest.importorskip("fastapi.testclient")
    import deskcore.app as A

    monkeypatch.setenv("DESKCORE_KEYS",
                       '{"k-test": {"user_id": "22222222-2222-2222-2222-222222222222", "name": "t"}}')
    client = testclient.TestClient(A.app, raise_server_exceptions=False)

    with_key = client.post("/tool/get_protocol", json={},
                           headers={"Authorization": "Bearer k-test"})
    assert with_key.status_code == 200
    assert with_key.json()["result"]["protocol"] == T.get_protocol()["protocol"]

    listed = client.get("/tools", headers={"Authorization": "Bearer k-test"}).json()
    assert any(t["name"] == "get_protocol" for t in listed["tools"])


# ══════════════════════════════════════════════════════════════════════
# code review 2026-09-17: 版本号要宽松地认, 且在 skill 里可见
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("form", [
    "{v}", " {v} ", "<!-- protocol_version: {v} -->", "protocol_version: {v}", "{V}",
])
def test_get_protocol_accepts_the_version_in_any_reasonable_form(form):
    """模型可能把整行原样传进来。精确比较的后果是每场对话都判成旧版, 全文再发
    一遍、还让运营白重装一次 skill。"""
    _, v = T.protocol_text()
    out = T.get_protocol(local_version=form.format(v=v, V=v.upper()))
    assert out["up_to_date"] is True, form
    assert "protocol" not in out


def test_skill_shows_the_version_as_plain_text_not_only_an_html_comment():
    """有的 skill 加载器会把 HTML 注释剥掉 —— 那模型就找不到该传的值了。"""
    stub = STUB.read_text(encoding="utf-8")
    _, v = T.protocol_text()
    assert f"protocol_version: {v}" in stub.replace(f"<!-- protocol_version: {v} -->", "")
    assert T.skill_sync_state()["in_sync"]


def test_the_probe_advice_never_says_to_call_get_protocol_bare():
    """探活那句要是让模型不带参数调, 返回的正是 34 KB 全文 —— 这个 PR 诊断出的
    病根会被协议自己请回来。"""
    text = T.get_protocol()["protocol"]
    for p in _blocks_about(text, "再调一次 `get_protocol`"):
        assert "local_version" in p, p
        assert "不带参数，它是最轻的一个" not in p
    stub = STUB.read_text(encoding="utf-8")
    assert "（最轻的一个）" not in stub


def test_version_changes_when_only_the_skill_header_changes(tmp_path, monkeypatch):
    """codex review P2: 引线头里有几条独立生效的规矩。只改它不改正文时版本号
    不变的话, 装着旧 skill 的机器永远等不到这次更新。"""
    _, before = T.protocol_text()
    stale = tmp_path / "SKILL.md"
    stale.write_text(STUB.read_text(encoding="utf-8").replace("## 四条在任何时候都生效的规矩",
                                                             "## 五条在任何时候都生效的规矩"),
                     encoding="utf-8")
    monkeypatch.setattr(T, "SKILL_PATH", stale)
    _, after = T.protocol_text()
    assert after != before


def test_a_stale_client_also_receives_the_header_rules():
    out = T.get_protocol(local_version="deadbeefcafe")
    assert "skill_header" in out and "不要问运营" in out["skill_header"]
    assert not out["skill_header"].startswith("---"), "frontmatter 不是规矩, 不发"
    assert "skill_header" not in T.get_protocol(local_version=T.protocol_text()[1])


# ── 2026-12-22(§3.64): 说明压短了一截, 这几条防它悄悄长回去、防说法再过时 ─────────────────────────────

# 写手的模型每个新对话都固定带着协议和全部工具说明。压短之前是 21615 / 51081 个字, 压完 19000 / 40500 上下。
# 要加新规矩就先看有没有能删的; 真放不下再抬这两个数, 顺手在 docs/deskcore.md 写一句为什么。
PROTOCOL_MAX, TOOL_DOCS_MAX = 20_000, 43_000


def test_what_every_conversation_carries_stays_short():
    body = T.PROTOCOL_PATH.read_text(encoding="utf-8")
    docs = {name: inspect.cleandoc(fn.__doc__ or "") for name, (fn, _who) in T.TOOLS.items()}
    assert len(body) <= PROTOCOL_MAX, f"协议 {len(body)} 字"
    total = sum(map(len, docs.values()))
    assert total <= TOOL_DOCS_MAX, (total, sorted(((len(d), n) for n, d in docs.items()), reverse=True)[:5])


def test_no_doc_says_the_whole_team_shares_one_identity():
    """D-208 起写手一人一把钥匙, 规则和笔记分团队的和个人的。原来几处还写「团队共用一个身份」, 模型会把个人的说成大家的。"""
    texts = {"协议": T.PROTOCOL_PATH.read_text(encoding="utf-8"),
             **{name: fn.__doc__ or "" for name, (fn, _who) in T.TOOLS.items()}}
    for name, text in texts.items():
        for old in ("共用一个身份", "共用写作台的一个身份", "不分是哪位写手"):
            assert old not in text, (name, old)
    assert "规则和调校笔记有团队共用的，也有只管他一个人的" in texts["协议"]


@pytest.mark.parametrize("tool, when", [
    ("export_to_feishu", "用户明说要把定下来的稿子导出、放进飞书排期表"),
    ("project_context", "用户贴来这个项目的 brief、产品资料、策略方向"),
    ("domain_knowledge", "写到具体的专业知识"),
    ("set_comment_mix", "一组评论里提品牌、中性、一句话短评各占几成"),
    ("set_delivery_tags", "交付稿每篇几个话题"),
])
def test_the_protocol_says_when_to_call_the_five_newer_tools(tool, when):
    """原来只有工具自己的说明里写着, 协议里连名字都没有; 还有一处叫写手自己把稿子贴进飞书。"""
    body = T.PROTOCOL_PATH.read_text(encoding="utf-8")
    near = [ln for ln in body.splitlines() if f"`{tool}`" in ln and when in ln]
    assert near, (tool, when)


def test_a_failed_write_that_does_not_raise_is_named():
    """「写类工具报错 = 没写进去」那一段: 出错不抛、只在回包里说的那几个要点名, 不然模型以为没报错就是成了。"""
    text = T.PROTOCOL_PATH.read_text(encoding="utf-8")
    part = text[text.index("### 写类工具报错"):text.index("### 三、")]
    for must in ("`export_to_feishu` 没导成照它的 `next_step` 办", "`not_stored`", "`fingerprint_error`"):
        assert must in part, must


def test_early_hints_are_never_called_a_reject():
    """aw-30: 查重时先报的那几样只是提醒。说明写成硬拦, 模型就会为一句「建议改」把整篇重写。"""
    doc = " ".join((T.check_drafts.__doc__ or "").split())
    assert "**不改判定、不算 reject**" in doc and "没带不等于规则都守住了" in doc
    body = T.PROTOCOL_PATH.read_text(encoding="utf-8")
    assert "它不改判定、也不是 reject" in body


def test_draft_id_is_optional_in_the_docs():
    """aw-16: 只传 draft_id 是省事的办法, 不是新规矩: 一直传全文的老写法照旧能存。"""
    for doc in (T.check_drafts.__doc__, T.score_drafts.__doc__):
        assert "``draft_id``" in doc and "可以只传" in " ".join(doc.split())
    assert "动过的" in T.score_drafts.__doc__ and "传全文" in T.score_drafts.__doc__
