"""「本项目的规定」只读页(2026-12-02, docs/deskcore.md §3.46): 项目级的令牌、页面、读库那一步、my_rules 带链接、record_rule 记原话。

钉住:
  1. 令牌: 项目级的和按批的是两种, 互相冒充不了(哪怕一样长); 过期、被改、钥匙不对都是 None; 有效期不长于按批的那种;
     回包里那一句万一跟着稿子存回来, 认页面链接的那段正则同样把它拿掉;
  2. 页面: 四块都在(硬约束 / 软规则、交付稿的话题连最近的改动、评论、项目总要求 —— 12-09 前叫「项目基线」); 库里来的每一个字
     都转义; 没有脚本、表单、按钮、链接, 不向外发请求; 每条本项目的规则带一句整句可选中的话(所有项目通用的不带, 写要改找
     负责人); 没记过原话的写「当时没有记」(每条下面「用没用上」那一行另在 tests/test_rules_page_use.py);
  3. 读库那一步: 只有这一个项目的东西(别的项目的规则、话题、基线, 别人名下的 global 规则都不在); 状态和 my_rules 一个判法;
     基线先打码再截; 模板坏了页面照样出; 只读不写;
  4. 路由: 还是只有 ``GET /v/<一段>`` 不带钥匙; 拿项目的 id 签成按批的令牌(或者反过来)打不开; 过期、关了总开关是同一张
     出错页; 令牌没验过不碰库; 令牌和完整的项目 id 不进日志;
  5. my_rules 的回包带 ``page``(发不出时没有, 别的照旧), 工具说明叫模型把链接给用户; 开项目的简报不带它;
  6. record_rule 的 ``user_said`` 存进 source_feedback(限长、打码, 里面的页面链接换掉不存), 带了别的项目专属词的不存
     (规则照记), 再记一次留着第一次的那一句, 老规则不回填; my_rules 和页面都带得出来。
所有文本都是合成的, 钥匙是测试里现编的。
"""
from __future__ import annotations

import base64
import json
import logging
import re
import time
import uuid

import pytest

from deskcore import core, delivery, tools, tvlink, viewpage
from tests.fakes import FakeClient
from tests.test_viewpage import _Doc

SECRET = "xianbian-de-guiding-miyao-0001"                  # 现编的
KEY = viewpage.derive_key(SECRET)
OTHER_KEY = viewpage.derive_key("xianbian-de-guiding-miyao-0002")
BASE = "https://desk.example.com"
NOW = 1_800_000_000
EXP = NOW + 3600
ME = "22222222-2222-2222-2222-222222222222"
STRANGER = "99999999-9999-9999-9999-999999999999"
PROJ = "aaaaaaaa-0000-0000-0000-0000000000b1"              # 示例项目甲: 有交付模板、有配比、有基线
PROJ_PLAIN = "aaaaaaaa-0000-0000-0000-0000000000b2"        # 示例项目乙: 什么都没配
PROJ_ELSE = "aaaaaaaa-0000-0000-0000-0000000000b3"         # 别人的项目

TAG_LOG = [{"at": "2026-11-28T02:20:00+00:00", "by": "示例写手", "before": {"content": 3, "fixed": ["甲固定", "乙固定"]},
            "after": {"content": 4, "fixed": ["甲固定"]}}]
PARAMS = {"delivery": {"layout": "blocks",
                       "tags": {"content": 4, "fixed": ["甲固定", "锁住的话题"], "locked": ["锁住的话题"],
                                "conditional": [{"when_any": ["示例词甲", "示例词乙"], "add": "条件话题"}]},
                       "comments": {"min": 1, "max": 3, "label_reader": "读者：", "label_author": "作者回复：",
                                    "must_mention_any": ["示例牌"]}},
          "comment_set": {"brand_max": 0.6, "neutral_min": 0.2, "short_min": 0.3, "short_chars": 12},
          "delivery_tags_log": TAG_LOG, "isolation_terms": ["甲专属词"]}
BASELINE = "示例项目甲的整体要求第一段, 写给新来的同事看。\n\n第二段不该出现在页面上。"


def _rule(i: int, **kw) -> dict:
    row = {"id": f"{i:08x}-1111-4111-8111-{i:012x}", "content": f"合成规则第{i}条", "severity": "soft", "scope": "project",
           "project_id": PROJ, "user_id": ME, "status": "confirmed", "memory_type": "rule", "muted_until": None,
           "rule_kind": None, "rule_payload": None, "created_at": f"2026-11-{i:02d}T03:00:00+00:00", "frequency": 1,
           "applicability": None, "embedding": [0.1], "source_feedback": "deskcore"}
    row.update(kw)
    return row


def _db(rules=None, **project) -> FakeClient:
    rows = [
        {"id": PROJ, "name": "示例项目甲", "brand": "示例牌", "owner_id": ME, "system_prompt": BASELINE,
         "default_params": json.dumps(PARAMS, ensure_ascii=False), **project},
        {"id": PROJ_PLAIN, "name": "示例项目乙", "brand": "乙牌", "owner_id": ME,
         "default_params": json.dumps({"isolation_terms": ["乙专属词"]}, ensure_ascii=False)},
        {"id": PROJ_ELSE, "name": "别人的项目", "brand": "丙牌", "owner_id": STRANGER, "system_prompt": "别人的基线"},
    ]
    return FakeClient(rows={"projects": rows, "memories": list(rules or [])})


def _page(db, project_id=PROJ, *, viewer_user_id=None) -> dict:
    return core.rules_page_data(db, project_id, EXP, viewer_user_id=viewer_user_id)


def _html(db, project_id=PROJ, *, viewer_user_id=None) -> str:
    return viewpage.render_rules(_page(db, project_id, viewer_user_id=viewer_user_id), "n0nce")


def _words(out: str) -> str:
    return "\n".join(text for tag, text in _Doc(out).text if tag not in ("style", "script", "title"))


def _rows(out: str) -> list[dict]:
    """规则那几行: 录入日、原文、小标签、原话、变没变淡、点开之后的字。"""
    rows = []
    for cls, chunk in re.findall(r'<article class="(rule[^"]*)">(.*?)</article>', out, re.S):
        said = re.search(r'<q class="said">(.*?)</q>', chunk, re.S)
        top = chunk.split("</summary>", 1)[0]
        rows.append({"when": re.search(r'<time class="when"[^>]*>([^<]*)</time>', top).group(1),
                     "body": re.search(r'<span class="body">(.*?)</span>', top, re.S).group(1),
                     "chips": re.findall(r'<span class="chip[^"]*"[^>]*>([^<]*)</span>', top),
                     "said": said.group(1) if said else None, "off": "off" in cls.split(),
                     "more": chunk.split('<div class="in">', 1)[1].split("</div>", 1)[0]})
    return rows


@pytest.fixture()
def linked(monkeypatch):
    """页面链接发得出来的环境。"""
    monkeypatch.setenv("DESKCORE_VIEW_SECRET", SECRET)
    monkeypatch.setenv("DESKCORE_PUBLIC_URL", BASE)
    monkeypatch.delenv("DESKCORE_VIEW_PAGE", raising=False)
    monkeypatch.delenv("RAILWAY_PUBLIC_DOMAIN", raising=False)


@pytest.fixture(autouse=True)
def _no_embedding(monkeypatch):
    monkeypatch.setattr(core.dedup, "embeddings_available", lambda: False)


# ── 1. 令牌 ──────────────────────────────────────────────────────────────────────────────────────

def test_rules_token_round_trips_and_expires_at_the_stated_second():
    token = viewpage.make_rules_token(PROJ, EXP, KEY)
    assert viewpage.open_rules_token(token, KEY, NOW) == (PROJ, EXP)
    assert viewpage.open_rules_token(token, KEY, EXP - 1) == (PROJ, EXP)
    assert viewpage.open_rules_token(token, KEY, EXP) is None
    assert viewpage.open_rules_token(token, OTHER_KEY, NOW) is None
    assert set(token) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


def test_the_two_kinds_of_token_cannot_stand_in_for_each_other():
    """带一个 batch 的令牌和项目令牌一样长, 里面都是一个 UUID: 分得开靠的是签名(标签不同)和版本号, 不是长度。"""
    as_rules = viewpage.make_rules_token(PROJ, EXP, KEY)
    as_batch = viewpage.make_token([PROJ], EXP, KEY)
    assert len(as_rules) == len(as_batch) and as_rules != as_batch
    assert viewpage.open_token(as_rules, KEY, NOW) is None and viewpage.read_token(as_rules, KEY, NOW) is None
    assert viewpage.open_rules_token(as_batch, KEY, NOW) is None
    assert viewpage.open_token(as_batch, KEY, NOW) == ([PROJ], EXP)
    for token, version in ((as_rules, viewpage.TOKEN_VERSION), (as_batch, viewpage.RULES_TOKEN_VERSION)):
        raw = bytearray(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
        raw[0] = version                                   # 只改版本号那一个字节, 签名不动
        forged = base64.urlsafe_b64encode(bytes(raw)).rstrip(b"=").decode()
        assert viewpage.open_token(forged, KEY, NOW) is None and viewpage.open_rules_token(forged, KEY, NOW) is None
    for n in (2, 3, 4):                                    # 带几个 batch 的也不是项目令牌
        many = viewpage.make_token([str(uuid.UUID(int=k + 1)) for k in range(n)], EXP, KEY)
        assert viewpage.open_rules_token(many, KEY, NOW) is None


def test_changing_any_single_character_of_a_rules_token_voids_it():
    token = viewpage.make_rules_token(PROJ, EXP, KEY)
    for at in range(len(token)):
        for swap in ("A", "B", "-"):
            if token[at] != swap:
                assert viewpage.open_rules_token(token[:at] + swap + token[at + 1:], KEY, NOW) is None, at
    for forged in (token[:-1], token + "A", token + "=", " " + token, token + "。"):
        assert viewpage.open_rules_token(forged, KEY, NOW) is None, forged


@pytest.mark.parametrize("bad", ["", " ", None, 123, b"abc", "a", "abc.def", "a/b", "中文", "A" * 50, "A" * 5000, "abc\n"])
def test_malformed_rules_tokens_are_none_not_an_exception(bad):
    assert viewpage.open_rules_token(bad, KEY, NOW) is None
    assert viewpage.open_rules_token("A" * 50, None, NOW) is None


def test_make_rules_token_refuses_a_non_uuid_a_bad_expiry_and_a_short_key():
    for args in (("not-a-uuid", EXP, KEY), (PROJ, 0, KEY), (PROJ, 2 ** 32, KEY), (PROJ, EXP, b"short")):
        with pytest.raises(ValueError):
            viewpage.make_rules_token(*args)


def test_the_rules_link_does_not_outlive_a_batch_link(linked):
    assert 0 < viewpage.RULES_VALID_DAYS <= viewpage.VALID_DAYS
    got = viewpage.mint_rules(PROJ, now=NOW)
    token = got["url"].rsplit("/", 1)[1]
    assert got["url"] == f"{BASE}/v/{token}" and got["note"] == viewpage.RULES_NOTE.format(url=got["url"])
    assert viewpage.open_rules_token(token, KEY, NOW) == (PROJ, NOW + viewpage.RULES_VALID_DAYS * 86400)
    assert viewpage.open_rules_token(token, KEY, NOW + viewpage.RULES_VALID_DAYS * 86400) is None
    assert got["expires"].endswith("+08:00")


def test_no_rules_link_when_the_page_is_off_or_has_no_address_or_the_id_is_not_a_uuid(linked, monkeypatch):
    assert viewpage.mint_rules("west") is None and core.rules_page_link({"id": "west"}) is None
    assert core.rules_page_link({}) is None and core.rules_page_link(PROJ) is None, "只给过了归属闸拿到的项目行签"
    assert core.rules_page_link({"id": PROJ})["url"].startswith(BASE + "/v/")
    monkeypatch.setenv("DESKCORE_VIEW_PAGE", "0")
    assert viewpage.mint_rules(PROJ) is None
    monkeypatch.delenv("DESKCORE_VIEW_PAGE")
    monkeypatch.delenv("DESKCORE_PUBLIC_URL")
    assert viewpage.mint_rules(PROJ) is None


def test_the_note_line_is_recognised_wherever_the_batch_note_is(linked):
    """那一句万一被连着稿子存回来、贴进飞书: 认页面链接的同一段正则把它整行拿掉, 链接不进 versions、指纹、底稿。"""
    note = viewpage.mint_rules(PROJ)["note"]
    assert note.startswith(tvlink.VIEW_NOTE_HEAD)
    assert tvlink.strip_view_note(f"正文第一段。\n{note}\n") == "正文第一段。\n"
    assert core._no_view_note(f"正文第一段。\n\n> {note}") == "正文第一段。"


# ── 2. 页面 ──────────────────────────────────────────────────────────────────────────────────────

def _full_db() -> FakeClient:
    return _db([
        _rule(1, severity="hard", content="合成硬约束：不写医疗功效", source_feedback=core.RULE_SAID_PREFIX + "以后都别写功效"),
        _rule(2, content="合成软规则甲\n第二行"),
        _rule(3, content="另一个方向的规则", applicability="流量向"),
        _rule(4, content="试用档的规则", status="candidate"),
        _rule(5, content="停着的规则", muted_until="2099-01-05T00:00:00+00:00"),
        _rule(6, content="所有项目通用的硬约束", severity="hard", scope="global", project_id=None),
    ], name="示例项目甲-产品向")


def test_the_page_has_all_four_blocks():
    out = _html(_full_db())
    words = _words(out)
    for must in ("示例项目甲-产品向", "的规定", "交付稿的话题", "评论", "项目总要求"):
        assert must in words, must
    # 条数贴在标题后面, 只写数; 「只能看」不写在页头: 一个能点的开关都没有, 怎么改写在页尾
    assert '<h2>硬约束<span class="n">2</span></h2>' in out and '<h2>软规则<span class="n">4</span></h2>' in out
    assert viewpage.VIEW_FOOT in "".join(text for tag, text in _Doc(out).text if tag == "dd")
    assert "项目基线" not in words, "12-09 改名: 那是建项目时写的总要求, 不是一条规则"
    # 规则那一行: 录入日、原文、和平常不一样的才有小标签(12-22, TV D-277), 平常的(生效中、通用、只管本项目)不占行
    rows = _rows(out)
    assert [(r["when"], r["body"], r["chips"], r["said"]) for r in rows] == [
        ("11-06", "所有项目通用的硬约束", ["所有项目"], None),
        ("11-01", "合成硬约束：不写医疗功效", [], "以后都别写功效"),
        ("11-02", "合成软规则甲<br>第二行", [], None),
        ("11-03", "另一个方向的规则", ["只管流量向"], None),
        ("11-04", "试用档的规则", ["试用"], None),
        ("11-05", "停着的规则", ["停到 1 月 5 日"], None)]
    assert [r["off"] for r in rows] == [False, False, False, False, True, True], "停着的、试用的那一行变淡"
    # 平常的那几样没丢: 点开那一条还在
    assert "2026 年 11 月 1 日录入 · 团队规则 · 方向: 通用 · 只管本项目" in rows[1]["more"]
    assert "方向: 流量向 · 只管本项目 · 方向不符" in rows[3]["more"] and "所有项目通用" in rows[0]["more"]
    assert [viewpage.SAID_MISSING in r["more"] for r in rows] == [True, False, True, True, True, True], "没记过的点开写着"
    # 几个是一句话(不是虚线框, 写手会当成输入框), 固定的一个一个列, 锁住的带锁, 再说去哪改; 按条件加的、最近的改动各一行
    tags = out.split("<h2>交付稿的话题</h2>", 1)[1].split("</section>", 1)[0]
    assert ('<ul class="kv"><li>每篇 <b>4</b> 个话题，AI 写稿时按内容写</li><li>另外固定带</li></ul>'
            '<p class="tagrow"><span class="tag">#甲固定</span>'
            '<span class="tag locked" title="负责人锁的, 对话里去不掉">#锁住的话题</span></p>'
            '<p class="how">要改个数或固定带的，在写作台的对话里说，比如「这个项目以后每篇写 6 个话题」。</p>') in tags
    assert '<li>标题或正文提到「示例词甲」「示例词乙」<span class="tag">#条件话题</span></li>' in tags
    assert ('<li><time title="2026 年 11 月 28 日 10:20">11-28 10:20</time><span class="who">示例写手</span>'
            '<span class="what">每篇写的话题 3 个 → 4 个; 固定话题 #甲固定、#乙固定 → #甲固定</span></li>') in tags
    # 评论: 「一组评论里」只写一次, 数字放大; 模板要的每篇条数在后面
    comments = out.split("<h2>评论</h2>", 1)[1].split("</section>", 1)[0]
    assert re.sub(r"<[^>]+>", "|", comments).count("一组评论里") == 1
    said = [re.sub(r"</?b>", "", x) for x in re.findall(r"<li>(.*?)</li>", comments)]
    assert said[0] == "提到品牌的最多 60%" and said[1].startswith("至少 20% 是中性评论")
    assert said[2] == "至少 30% 是 12 字以内的一句话短评" and said[3] == "每篇笔记配 1~3 条评论, 每条都要提到「示例牌」里的一个"
    assert re.findall(r"<b>([^<]+)</b>", comments) == ["60%", "20%", "30%", "12", "1~3"]
    # 总要求: 多少字、开头一段, 后面的不露(全文要等后面那一步)
    assert "示例项目甲的整体要求第一段, 写给新来的同事看。…" in words and "第二段不该出现在页面上" not in out
    assert f"{len(''.join(BASELINE.split()))} 字" in words


def test_hard_rules_come_first_and_states_follow_the_ledger_order():
    out = _html(_full_db())
    hard, soft = out.index("<h2>硬约束"), out.index("<h2>软规则")
    # 同一个状态里的先后就是台账的先后(my_rules 回的那个顺序): 名下通用的在前, 本项目的在后
    assert hard < out.index("所有项目通用的硬约束") < out.index("合成硬约束：不写医疗功效") < soft
    assert soft < out.index("合成软规则甲") < out.index("另一个方向的规则") < out.index("试用档的规则") < out.index("停着的规则")


def test_each_rule_carries_one_sentence_to_paste_back_and_it_is_selectable_whole():
    db = _full_db()
    doc = _Doc(_html(db))
    says = [text for tag, text in doc.text if tag == "p" and text.startswith(("停用这条规则", "恢复这条规则", "让这条规则生效"))]
    assert len([a for _t, a in doc.tags if a.get("class") == "say"]) == len(says) == 5
    # 所有项目通用的那条(编号 00000006)不带: 贴回去停的是所有项目的(12-09), 写要改找负责人
    assert says == ["停用这条规则(编号 00000001): 「合成硬约束：不写医疗功效」",
                    "停用这条规则(编号 00000002): 「合成软规则甲」", "停用这条规则(编号 00000003): 「另一个方向的规则」",
                    "让这条规则生效(编号 00000004): 「试用档的规则」", "恢复这条规则(编号 00000005): 「停着的规则」"]
    assert _html(db).count("要改它, 把这一句复制回写作台的对话里:") == 5
    asks = [text for tag, text in doc.text if tag == "p" and text == viewpage.GLOBAL_RULE_NOTE]
    assert asks == ["所有项目通用, 要改找负责人。"]
    css = _html(db).split("<style", 1)[1].split("</style>", 1)[0]
    say_rule = next(r for r in css.split("}") if r.strip().startswith(".in .say{"))
    assert "user-select:all" in say_rule and "-webkit-user-select:all" in say_rule
    for row in db.rows["memories"]:
        assert row["id"] not in _html(db), "页面上只有编号的前 8 位"
    long = core._rule_copy_line({"memory_id": "abcdef0123", "state": "生效中", "content": "一" * 80 + "\n第二行"})
    assert long == "停用这条规则(编号 abcdef01): 「" + "一" * core.RULES_PAGE_COPY_HEAD_CHARS + "…」"


def test_the_page_is_read_only_markup():
    """没有脚本、表单、按钮、输入框、链接、图片; 除了那个空图标什么地址都没有。"""
    out = _html(_full_db())
    doc = _Doc(out)
    for tag in ("script", "form", "button", "input", "textarea", "select", "a", "img", "iframe", "object", "embed"):
        assert not doc.named(tag), tag
    assert doc.named("style") == [{"nonce": "n0nce"}]
    assert [a for a in doc.named("link")] == [{"rel": "icon", "href": "data:,"}]
    assert "http://" not in out and "https://" not in out and "url(" not in out and "@import" not in out
    assert not any(k.startswith("on") or k in ("href", "src", "action") for t, a in doc.tags if t != "link" for k in a)
    assert {"name": "robots", "content": "noindex, nofollow"} in doc.named("meta")
    assert "存档" not in _words(out) and "重存" not in _words(out)


EVIL = ['<script>alert(1)</script>', '"><img src=x onerror=alert(2)>', "</style><svg onload=alert(3)>",
        "'onmouseover='alert(4)", "<a href=javascript:alert(5)>点我</a>", "&lt;b&gt;已经转义过的&amp;"]


def test_every_word_from_the_database_is_escaped():
    evil = " ".join(EVIL)
    params = json.loads(json.dumps(PARAMS))
    params["delivery_tags_log"] = [{"at": evil, "by": evil, "before": {"content": evil, "fixed": ["甲固定"]},
                                    "after": {"content": 4, "fixed": ["甲固定", "锁住的话题"]}}]
    params["delivery"]["comments"]["must_mention_any"] = [EVIL[0], EVIL[1]]
    params["delivery"]["tags"]["conditional"] = [{"when_any": [EVIL[1], EVIL[3]], "add": "条件话题"}]
    db = _db([_rule(1, severity="hard", content=evil, source_feedback=core.RULE_SAID_PREFIX + evil, applicability=EVIL[1],
                    created_at=evil, muted_until=evil),
              _rule(2, content=evil, scope="global", project_id=None, status="candidate")],
             name=evil, system_prompt=evil, default_params=json.dumps(params, ensure_ascii=False))
    page = _page(db)
    page["rules"][0]["state"] = evil                       # 库里来不了的几样也照样只是字
    page["tags"]["fixed"] = [EVIL[0], EVIL[4]]
    page["tags"]["locked"] = [EVIL[2]]
    page["comments"].append(evil)
    out = viewpage.render_rules(page, "n0nce")
    doc = _Doc(out)
    for tag in ("script", "img", "svg", "a", "b2", "form", "button"):
        assert not doc.named(tag), tag
    assert doc.named("style") == [{"nonce": "n0nce"}] and out.count("<style") == 1 and out.count("</style>") == 1
    assert not any(k.startswith("on") for _t, a in doc.tags for k in a)
    words = _words(out)
    for piece in EVIL[:5]:
        assert piece in words, "原样当字显示: " + piece
    assert "&lt;b&gt;已经转义过的&amp;" in words, "不二次解码"
    assert "<script>alert(1)</script>" not in out and "<img src=x" not in out and "<svg" not in out
    assert doc.named("title") == [{}] and "alert(1)" in next(text for tag, text in doc.text if tag == "title")


def test_a_project_with_nothing_configured_says_so_plainly():
    out = _html(_db(), PROJ_PLAIN)
    words = _words(out)
    # 空的那几块不出(12-22, TV D-277): 一条规则都没有时说一句怎么开始, 缺的写在页头右边, 没配的写在页尾
    assert re.findall(r"<h2>([^<]+)", out) == [], "没有标题挂着「没有」"
    assert '<p class="empty">还没有规则。在写作台的对话里说一句「以后都要…」, 就记在这里。</p>' in out
    head = out.split('<header class="top">', 1)[1].split("</header>", 1)[0]
    assert '<span class="lack">没有项目总要求</span>' in head
    assert "背景卡" not in head and "背景卡：还没给写手打开" in words, "全站的开关, 不是这个项目缺什么: 只在页尾写"
    for must in ("这个项目没有交付模板: 话题照上面的规则写。", "这个项目没有另外定评论的条数和配比。"):
        assert must in words, must
    assert "要改它" not in words
    # 有硬约束、没有软规则: 那一块的标题还在, 数是「—」, 不写成 0 条
    one = _html(_db([_rule(1, severity="hard")]))
    assert '<h2>硬约束<span class="n">1</span></h2>' in one and '<h2>软规则<span class="n">—</span></h2>' in one


def test_a_template_without_a_change_log_and_one_that_leaves_tags_alone():
    params = json.loads(json.dumps(PARAMS))
    params.pop("delivery_tags_log")
    out = _html(_db(default_params=json.dumps(params, ensure_ascii=False)))
    assert "每篇 <b>4</b> 个话题" in out and '<ul class="log">' not in out, "没人改过就没有那几行"
    params["delivery"]["tags"] = {}
    out = _words(_html(_db(default_params=json.dumps(params, ensure_ascii=False))))
    assert "这个项目的交付模板不管话题: 话题照上面的规则写。" in out and "0 个" not in out
    assert "交付稿的话题" not in out, "模板不管话题的, 这一块整个不出, 页尾说一句"


@pytest.mark.parametrize("tags, said", [
    ({"content": 9}, '<ul class="kv"><li>每篇 <b>9</b> 个话题，AI 写稿时按内容写</li></ul>'),
    ({"fixed": ["甲"]}, '<ul class="kv"><li>每篇固定带</li></ul><p class="tagrow"><span class="tag">#甲</span></p>'),
    ({"content": 0, "fixed": []}, '<p class="empty">不带话题。</p>'),
    ({"conditional": [{"when_any": ["乙"], "add": "丙"}]}, ""),
])
def test_the_tag_count_is_a_sentence_not_something_that_looks_like_an_input(tags, said):
    """2026-12-29: 「自己写 9 个」画在虚线框里, 写手当成输入框, 报「这里没办法输入文本」。几个、谁写写成一句话, 后面说去哪改。"""
    out = viewpage._tags_block(tags)
    how = viewpage.TAGS_HOW.format(n=4)
    assert f'<div class="pane">{said}<p class="how">{how}</p>' in out
    assert "自己写" not in out and "tag own" not in out
    assert ".tag.own" not in viewpage._RULES_CSS and "dashed" not in viewpage._RULES_CSS.replace(viewpage._CSS, "")


def test_only_the_latest_changes_are_listed():
    params = json.loads(json.dumps(PARAMS))
    params["delivery_tags_log"] = [{"at": f"2026-11-{28 - k:02d}T02:00:00+00:00", "by": f"示例写手{k}",
                                    "before": {"content": k, "fixed": []}, "after": {"content": k + 1, "fixed": []}}
                                   for k in range(20)] + ["不是一条留痕", {"at": None}]
    page = _page(_db(default_params=json.dumps(params, ensure_ascii=False)))
    assert len(page["tags"]["log"]) == core.RULES_PAGE_LOG_MAX <= core.DELIVERY_TAGS_LOG_MAX
    assert [e["by"] for e in page["tags"]["log"][:2]] == ["示例写手0", "示例写手1"], "新的在前"


# ── 3. 读库那一步 ────────────────────────────────────────────────────────────────────────────────

def test_only_this_project_is_on_the_page():
    db = _db([
        _rule(1, content="甲项目自己的规则"),
        _rule(2, content="乙项目的规则不该在这", project_id=PROJ_PLAIN),
        _rule(3, content="别人项目的规则不该在这", project_id=PROJ_ELSE, user_id=STRANGER),
        _rule(4, content="别人名下的通用规则不该在这", scope="global", project_id=None, user_id=STRANGER),
        _rule(5, content="自己名下的通用规则", scope="global", project_id=None),
        {**_rule(6, content="不是规则的便条"), "memory_type": "note"},
    ])
    out = _html(db)
    assert "甲项目自己的规则" in out and "自己名下的通用规则" in out
    for leak in ("不该在这", "不是规则的便条", "别人的基线", "乙专属词", "示例项目乙", "别人的项目"):
        assert leak not in out, leak
    plain = _html(db, PROJ_PLAIN)
    assert "乙项目的规则不该在这" in plain and "甲项目自己的规则" not in plain and "甲固定" not in plain
    assert "示例项目甲的整体要求" not in plain
    touched = {(c["table"], c["op"]) for c in db.calls}
    # 只读。12-09 起多读两样(「用没用上」): 规则编译结果、规则池(还是 memories); 这几条规则一条都没编出题, 账本不用读。
    # 12-11 起多读一次背景卡(页头「多久没更新」那一行, §3.54)
    assert touched == {("projects", "select"), ("memories", "select"), ("rule_compiles", "select"),
                       ("project_context", "select")}
    asked = [f for c in db.calls if c["table"] == "projects" for f in c["filters"]]
    assert all(f == ("eq", "id", PROJ) or f == ("eq", "id", PROJ_PLAIN) for f in asked), "项目只按这一个 id 读"


def test_states_are_the_ledgers_own():
    db = _full_db()
    ledger = core.my_rules(db, PROJ, user_id=ME)["rules"]
    page = _page(db)["rules"]
    assert [(r["content"], r["state"], r["severity"], r["direction"]) for r in page] == \
           [(r["content"], r["state"], r["severity"], r["direction"]) for r in ledger]
    assert [r["said"] for r in page] == [r.get("user_said") for r in ledger]
    assert {r["state"] for r in page} == {"生效中", "方向不符", "试用", "已停用"}


def test_a_missing_project_or_one_without_an_owner_is_not_found():
    db = _db()
    db.rows["projects"].append({"id": "aaaaaaaa-0000-0000-0000-0000000000b4", "name": "没有归属的项目", "owner_id": None})
    for pid in (str(uuid.uuid4()), "aaaaaaaa-0000-0000-0000-0000000000b4"):
        with pytest.raises(core.ViewNotFound):
            core.rules_page_data(db, pid, EXP)
    assert all(c["table"] == "projects" for c in db.calls), "项目没找到就不读规则"


def test_the_baseline_is_masked_then_cut():
    secret = "sk-ant-" + "x" * 30                          # 现编的, 只是长得像
    long = "基线开头" + secret + "后面" + "很长" * 100
    page = _page(_db(system_prompt=long + "\n第二段"))
    head = page["baseline"]["head"]
    assert secret not in head and "REDACTED" in head and len(head) <= core.RULES_PAGE_BASELINE_CHARS
    assert page["baseline"]["more"] is True and page["baseline"]["chars"] == len(long) + 3
    one = _page(_db(system_prompt="  只有一句  "))["baseline"]
    assert one == {"chars": 4, "head": "只有一句", "more": False}
    assert _page(_db(system_prompt=None))["baseline"] == {"chars": 0, "head": "", "more": False}


@pytest.mark.parametrize("bad", ["{不是 JSON", json.dumps({"delivery": {"layout": "没有这种"}})])
def test_a_broken_template_still_gives_a_page(bad, caplog):
    db = _db([_rule(1)], default_params=bad)
    with caplog.at_level(logging.WARNING):
        page = _page(db)
    assert page["tags"] == {"broken": True} and [r["content"] for r in page["rules"]] == ["合成规则第1条"]
    # 2026-12-13(WD-4): 页面上叫写手做的是截图发 owner, 不再是「请找负责人看一下」
    out = viewpage.render_rules(page, "n")
    assert "交付模板现在读不出来, 请截图发 owner。" in _words(out)
    tags_block = out.split("<h2>交付稿的话题</h2>", 1)[1].split("</section>", 1)[0]
    assert "请找负责人看一下" not in tags_block


def test_a_broken_comment_mix_is_said_plainly():
    params = {**PARAMS, "comment_set": {"brand_max": 7}}
    lines = _page(_db(default_params=json.dumps(params, ensure_ascii=False)))["comments"]
    assert lines[0] == "一组评论的配比现在读不出来, 请截图发 owner。" and lines[1].startswith("每篇笔记配 1~3 条评论")
    assert lines[0].startswith(viewpage._COMMENT_MIX_BROKEN), "页面按这个开头认, 标黄"
    assert f'<p class="note">{lines[0]}</p>' in _html(_db(default_params=json.dumps(params, ensure_ascii=False)))


# ── 4. 路由 ──────────────────────────────────────────────────────────────────────────────────────

fastapi_testclient = pytest.importorskip("fastapi.testclient")
GOOD = "k-shili-guiding-0123456789FAKE"                    # 现编的


@pytest.fixture()
def db(monkeypatch):
    import deskcore.app as A
    deadline = time.monotonic() + 5                        # 别的用例故意留在后台的读先等它退
    while A._view_inflight and time.monotonic() < deadline:
        time.sleep(0.02)
    d = _full_db()
    d.rows["batches"] = [{"id": "bbbbbbbb-0000-0000-0000-0000000000c1", "project_id": PROJ,
                          "created_at": "2026-11-30T00:00:00+00:00", "params": {"source": "deskcore"}}]
    d.rows["items"], d.rows["versions"] = [], []
    monkeypatch.setattr(A, "_view_client", lambda: d)
    return d


@pytest.fixture()
def http(monkeypatch, linked, db):
    import deskcore.app as A
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps({GOOD: {"user_id": ME, "name": "示例写手"}}, ensure_ascii=False))
    monkeypatch.delenv("DESKCORE_API_KEY", raising=False)
    monkeypatch.delenv("DESKCORE_ALLOW_ANONYMOUS", raising=False)
    return fastapi_testclient.TestClient(A.app, raise_server_exceptions=False)


def _rules_token(project_id=PROJ, expires_in: int = 3600) -> str:
    return viewpage.make_rules_token(project_id, int(time.time()) + expires_in, KEY)


def test_the_rules_page_opens_without_a_key_and_only_reads(http, db):
    r = http.get(f"/v/{_rules_token()}")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert "本项目的规定" in r.text and "合成硬约束：不写医疗功效" in r.text and "以后都别写功效" in r.text
    csp = r.headers["content-security-policy"]
    for part in ("default-src 'none'", "base-uri 'none'", "form-action 'none'", "frame-ancestors 'none'"):
        assert part in csp
    assert r.headers["cache-control"] == "private, no-store" and r.headers["x-robots-tag"] == "noindex, nofollow"
    assert r.headers["referrer-policy"] == "no-referrer" and "<script" not in r.text
    assert db.calls and {c["op"] for c in db.calls} == {"select"}, "页面不写库"


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE", "HEAD"])
def test_other_verbs_with_a_rules_token_still_need_a_key(http, db, method):
    assert http.request(method, f"/v/{_rules_token()}").status_code == 401
    assert not db.calls


def test_a_post_with_a_read_only_rules_token_is_the_error_page_and_touches_nothing(http, db):
    # 2026-12-10(§3.50): POST /v/<一段> 不要钥匙了, 但只认 v4 令牌; v2 / v3 / 按批的令牌一律出错页, 不读请求体、不碰库
    exp = int(time.time()) + 3600
    for token in (_rules_token(), viewpage.make_rules_writer_token(PROJ, ME, exp, KEY),
                  viewpage.make_token([db.rows["batches"][0]["id"]], exp, KEY)):
        r = http.post(f"/v/{token}", data={"op": "mute", "memory_id": str(uuid.uuid4())}, follow_redirects=False)
        assert r.status_code == 404 and "这个链接打不开了" in r.text
    assert not db.calls


def test_no_new_public_route_shape(http):
    import deskcore.app as A
    assert A._UNAUTHENTICATED_PATHS == frozenset({"/health", "/ready", "", "/dsh/index.json"})
    assert A._VIEW_PATH.pattern == r"/v/[^/]+"
    for path in ("/v", "/v/", f"/v/{_rules_token()}/", f"/v/rules/{_rules_token()}", f"/rules/{_rules_token()}",
                 f"/p/{_rules_token()}", "/tool/my_rules"):
        assert http.get(path, follow_redirects=False).status_code == 401, path
        assert http.post(path, follow_redirects=False).status_code == 401, path     # 12-10: 多了 POST, 形状没多
    assert A._VIEW_METHODS == ("GET", "POST")


def test_a_token_of_one_kind_does_not_open_the_other_page(http, db):
    batch_id = db.rows["batches"][0]["id"]
    project_as_batch = viewpage.make_token([PROJ], int(time.time()) + 3600, KEY)
    batch_as_project = viewpage.make_rules_token(batch_id, int(time.time()) + 3600, KEY)
    for token in (project_as_batch, batch_as_project):
        r = http.get(f"/v/{token}")
        assert r.status_code == 404 and "这个链接打不开了" in r.text
        assert "合成硬约束" not in r.text and "示例项目甲" not in r.text
    assert http.get(f"/v/{viewpage.make_token([batch_id], int(time.time()) + 3600, KEY)}").status_code == 200
    assert "本项目的规定" not in http.get(f"/v/{viewpage.make_token([batch_id], int(time.time()) + 3600, KEY)}").text


def test_every_rules_failure_is_the_one_error_page(http, db, monkeypatch):
    import re
    good = _rules_token()
    cases = {"expired": _rules_token(expires_in=-5), "truncated": good[:-3], "unknown project": _rules_token(str(uuid.uuid4())),
             "tampered": good[:10] + ("A" if good[10] != "A" else "B") + good[11:],
             "another secret": viewpage.make_rules_token(PROJ, int(time.time()) + 3600, OTHER_KEY)}
    seen = set()
    for name, token in cases.items():
        r = http.get(f"/v/{token}")
        assert r.status_code == 404 and "这个链接打不开了" in r.text and "再问一次这个项目有哪些规定" in r.text, name
        assert "合成硬约束" not in r.text and "示例项目甲" not in r.text, name
        seen.add(re.sub(r'nonce(="|-)[A-Za-z0-9_-]+', "nonce", r.text))
    monkeypatch.setenv("DESKCORE_VIEW_PAGE", "0")
    r = http.get(f"/v/{good}")
    assert r.status_code == 404
    seen.add(re.sub(r'nonce(="|-)[A-Za-z0-9_-]+', "nonce", r.text))
    assert len(seen) == 1, "哪一种都是同一页"


def test_a_rules_token_that_does_not_verify_never_reaches_the_database(http, db, monkeypatch):
    import deskcore.app as A

    def _boom(*_a, **_k):
        raise AssertionError("the database was touched before the token verified")
    monkeypatch.setattr(A, "_view_client", _boom)
    monkeypatch.setattr(core, "rules_page_data", _boom)
    good = _rules_token()
    for token in (good[:-1], _rules_token(expires_in=-1), "A" * 50):
        assert http.get(f"/v/{token}").status_code == 404
    assert not db.calls
    assert http.get(f"/v/{good}").status_code == 503, "验过了才去读, 读不出来是 503"


def test_no_log_line_carries_the_rules_token_or_the_full_project_id(http, db, caplog, monkeypatch):
    good, ghost = _rules_token(), _rules_token(str(uuid.uuid4()))
    with caplog.at_level(logging.DEBUG):
        assert http.get(f"/v/{good}").status_code == 200
        assert http.get(f"/v/{ghost}").status_code == 404
        assert http.post(f"/v/{good}").status_code == 404        # 12-10: v2 令牌的 POST 是出错页(只有 v4 能改)
        monkeypatch.setattr(core, "rules_page_data", lambda *a, **k: 1 / 0)
        assert http.get(f"/v/{good}").status_code == 503
        out = core.my_rules(db, PROJ, user_id=ME)
    logged = "\n".join(rec.getMessage() for rec in caplog.records if rec.name != "httpx")
    for secret in (good, ghost, good[:20], PROJ, SECRET, out["page"]["url"], out["page"]["url"].rsplit("/", 1)[1]):
        assert secret not in logged
    assert "view page: project not found (project=" in logged
    assert f"view page: read failed: ZeroDivisionError (project={PROJ[:8]})" in logged and "合成硬约束" not in logged


# ── 5. my_rules 带链接 ───────────────────────────────────────────────────────────────────────────

def test_my_rules_hands_out_the_page_link(linked):
    db = _full_db()
    out = core.my_rules(db, PROJ, user_id=ME)
    page = out["page"]
    token = page["url"].rsplit("/", 1)[1]
    assert page["url"].startswith(BASE + "/v/") and set(page) == {"url", "expires", "note"}
    assert viewpage.open_rules_token(token, KEY, time.time())[0] == PROJ
    assert viewpage.open_token(token, KEY, time.time()) is None
    assert page["note"].endswith(page["url"]) and "只读" in page["note"]
    assert out["page_next_step"] == core.RULES_PAGE_NEXT_STEP
    for must in ("page.note", "原样给用户", "一个字不改", "set_rule_state", "memory_id 的前 8 位"):
        assert must in out["page_next_step"], must
    assert not any(c["op"] != "select" for c in db.calls), "发链接不写库"
    assert PROJ not in page["url"], "链接里看不出是哪个项目"


def test_the_link_comes_through_the_tool_and_nothing_on_the_way_is_an_engineering_instruction(linked, monkeypatch):
    """过工具那一层(_safe)链接还在; 页面和回包里念给写手的话没有命令、变量名、「找运维」这类字(同 tests/test_writer_facing_text.py)。"""
    from tests.test_writer_facing_text import FORBIDDEN
    db = _full_db()
    monkeypatch.setattr(core, "sb", lambda: db)
    out = tools.my_rules(PROJ, _user_id=ME)
    assert out["page"]["url"].startswith(BASE + "/v/") and "error" not in out
    said = [out["page_next_step"], core.RULE_SAID_ISOLATION_NOTE, core.RULE_SAID_EXISTING_NOTE, viewpage.RULES_NOTE,
            _words(_html(db)), _words(_html(db, PROJ_PLAIN)), _words(viewpage.error_page("n"))]
    assert not [(f, t[:40]) for t in said for f in FORBIDDEN if f in t]


def test_my_rules_is_unchanged_when_no_link_can_be_issued(linked, monkeypatch):
    with_link = core.my_rules(_full_db(), PROJ, user_id=ME)
    monkeypatch.setenv("DESKCORE_VIEW_PAGE", "0")
    without = core.my_rules(_full_db(), PROJ, user_id=ME)
    assert "page" not in without and "page_next_step" not in without
    assert without == {k: v for k, v in with_link.items() if k not in ("page", "page_next_step")}
    monkeypatch.setattr(viewpage, "mint_rules", lambda *_a, **_k: 1 / 0)
    assert "page" not in core.my_rules(_full_db(), PROJ, user_id=ME), "发链接出错不连累台账"


def test_the_link_is_only_for_a_project_the_caller_may_open(linked):
    with pytest.raises(PermissionError):
        core.my_rules(_full_db(), PROJ_ELSE, user_id=ME)


def test_the_tool_descriptions_tell_the_model_what_to_do():
    doc = tools.my_rules.__doc__
    for must in ("page.note", "原样给用户", "user_said", "当时没有记", "编号是 memory_id 的前 8 位", "set_rule_state"):
        assert must in doc, must
    doc = tools.record_rule.__doc__
    for must in ("user_said", "原话", "不改写", "user_said_note"):
        assert must in doc, must
    import inspect
    assert inspect.signature(tools.record_rule).parameters["user_said"].default == ""


def test_the_link_from_my_rules_opens_the_page_end_to_end(http, db):
    out = core.my_rules(db, PROJ, user_id=ME)
    path = out["page"]["url"][len(BASE):]
    r = http.get(path)
    assert r.status_code == 200 and "合成硬约束：不写医疗功效" in r.text
    first = next(e for e in out["rules"] if e["scope"] != "global")       # 所有项目通用的不带那一句(12-09)
    assert f"(编号 {first['memory_id'][:8]})" in r.text, "页面上那一句的编号在台账里找得到"


# ── 6. record_rule 记原话 ────────────────────────────────────────────────────────────────────────

def test_record_rule_stores_what_the_user_said():
    db = _db()
    out = core.record_rule(db, PROJ, "标题不超过十八个字", user_id=ME, user_said="  以后标题都别超过18个字  ")
    row = db.rows["memories"][0]
    assert row["source_feedback"] == core.RULE_SAID_PREFIX + "以后标题都别超过18个字"
    assert out["user_said"] == "以后标题都别超过18个字" and "user_said_note" not in out
    ledger = core.my_rules(db, PROJ, user_id=ME)["rules"]
    assert ledger[0]["user_said"] == "以后标题都别超过18个字"
    assert "以后标题都别超过18个字" in _html(db, viewer_user_id=ME) and viewpage.SAID_MISSING not in _words(_html(db, viewer_user_id=ME))


def test_without_it_nothing_changes_and_old_rows_are_not_backfilled():
    db = _db([_rule(1, source_feedback="手动添加"), _rule(2, source_feedback="很早以前老写作台里的一段反馈"),
              _rule(3, source_feedback=None), _rule(4, source_feedback="deskcore")])
    out = core.record_rule(db, PROJ, "结尾不要总结句", user_id=ME)
    assert db.rows["memories"][-1]["source_feedback"] == "deskcore" and "user_said" not in out
    assert all("user_said" not in r for r in core.my_rules(db, PROJ, user_id=ME)["rules"])
    words = _words(_html(db, viewer_user_id=ME))
    assert words.count(viewpage.SAID_MISSING) == 5 and "老写作台里的一段反馈" not in words and "手动添加" not in words


def test_what_was_said_is_cut_and_masked():
    db = _db()
    secret = "sk-ant-" + "y" * 30                          # 现编的, 只是长得像
    out = core.record_rule(db, PROJ, "正文不放联系方式", user_id=ME, user_said=secret + "别放联系方式" + "啊" * 500)
    assert len(out["user_said"]) == core.RULE_SAID_MAX and secret not in db.rows["memories"][0]["source_feedback"]
    for odd in (None, 123, ["一句"], "   ", "\x00"):
        got = core.record_rule(db, PROJ, f"合成规则{odd!r}", user_id=ME, user_said=odd)
        assert "user_said" not in got and db.rows["memories"][-1]["source_feedback"] == "deskcore", odd


def test_a_page_link_in_the_quote_is_not_stored(linked):
    """用户把页面链接连话一起说回来, 模型照说明「原样摘一句」传 user_said: 链接等同凭据(拿到就能在有效期内打开那一页), 令牌
    不进 memories、不回给模型、不上规定页(2026-12-02 复审)。稿子页和规定页的链接都换掉。"""
    db = _db()
    rules_url = core.my_rules(db, PROJ, user_id=ME)["page"]["url"]
    batch_url = f"{BASE}/v/" + viewpage.make_token([str(uuid.uuid4())], int(time.time()) + 3600, KEY)
    tokens = [u.rsplit("/", 1)[1] for u in (rules_url, batch_url)]
    out = core.record_rule(db, PROJ, "标题里不带感叹号", user_id=ME,
                           user_said=f"这页上第三条不对, 以后标题别带感叹号 {rules_url} 稿子在{batch_url}。")
    want = f"这页上第三条不对, 以后标题别带感叹号 {core.RULE_SAID_LINK} 稿子在{core.RULE_SAID_LINK}。"
    assert db.rows["memories"][0]["source_feedback"] == core.RULE_SAID_PREFIX + want and out["user_said"] == want
    ledger = json.dumps(core.my_rules(db, PROJ, user_id=ME)["rules"], ensure_ascii=False)
    for where in (json.dumps(db.rows["memories"], ensure_ascii=False, default=str), json.dumps(out, ensure_ascii=False),
                  ledger, _html(db, viewer_user_id=ME)):
        assert not [t for t in tokens if t in where] and "desk.example.com" not in where
    assert core.RULE_SAID_LINK in _words(_html(db, viewer_user_id=ME))
    # 没写 http 的也认(认的是 /v/ 后面那段令牌); 不是令牌的 /v/ 原样
    out = core.record_rule(db, PROJ, "结尾不要总结句", user_id=ME,
                           user_said=f"desk.example.com/v/{tokens[0]} 结尾别总结, 目录 /v/2 不是链接")
    assert out["user_said"] == f"desk.example.com{core.RULE_SAID_LINK} 结尾别总结, 目录 /v/2 不是链接"
    # 整行都是那一句(my_rules 的 page.note)时留下的也没有令牌; 这段正则每一段都封了顶, 长串不卡
    note = core.my_rules(db, PROJ, user_id=ME)["page"]["note"]
    out = core.record_rule(db, PROJ, "开头不要问句", user_id=ME, user_said=note)
    assert out["user_said"].endswith(core.RULE_SAID_LINK) and tokens[0] not in out["user_said"]
    started = time.perf_counter()
    core.record_rule(db, PROJ, "正文不要顺口溜", user_id=ME, user_said="排好版的页面http://a/v/a" * 20000)
    assert time.perf_counter() - started < 2.0


def test_a_quote_naming_another_project_is_dropped_but_the_rule_is_kept():
    db = _db()
    out = core.record_rule(db, PROJ, "标题里不带感叹号", user_id=ME, user_said="跟乙牌那边一样, 标题别带感叹号")
    row = db.rows["memories"][0]
    assert row["content"] == "标题里不带感叹号" and row["source_feedback"] == "deskcore"
    assert "user_said" not in out and out["user_said_note"] == core.RULE_SAID_ISOLATION_NOTE
    assert "乙牌" not in _html(db)
    # 自己项目的专属词在项目规则的原话里照存; 记成 global 的, 原话带任何项目的专属词都不存
    own = core.record_rule(db, PROJ, "正文第一句不提价格", user_id=ME, user_said="示例牌的稿子第一句别提价格")
    assert own["user_said"] == "示例牌的稿子第一句别提价格"
    wide = core.record_rule(db, PROJ, "所有稿子都不用省略号收尾", scope="global", user_id=ME,
                            user_said="示例牌这批看下来, 以后所有品都别用省略号收尾")
    assert "user_said" not in wide and wide["user_said_note"] == core.RULE_SAID_ISOLATION_NOTE
    assert db.rows["memories"][-1]["source_feedback"] == "deskcore" and db.rows["memories"][-1]["scope"] == "global"


def test_a_rule_whose_text_names_another_project_is_still_refused_whole():
    db = _db()
    with pytest.raises(ValueError, match="未写入"):
        core.record_rule(db, PROJ, "照乙牌的写法来", user_id=ME, user_said="干净的一句话")
    assert db.rows["memories"] == []


def test_recording_the_same_rule_again_keeps_the_first_quote():
    db = _db()
    core.record_rule(db, PROJ, "不写「绝对」「第一」", user_id=ME, user_said="以后别写绝对、第一这种词")
    again = core.record_rule(db, PROJ, "不写「绝对」「第一」", user_id=ME, severity="hard", user_said="把那条改成硬约束")
    assert len(db.rows["memories"]) == 1 and again["severity"] == "hard"
    assert again["user_said"] == "以后别写绝对、第一这种词" and again["user_said_note"] == core.RULE_SAID_EXISTING_NOTE
    # 以前没记过原话的老规则(默认归团队层), 再记一次也不补
    db = _db([_rule(1, content="老规则", source_feedback="deskcore")])
    old = core.record_rule(db, PROJ, "老规则", user_id=ME, user_said="这条再强调一下", layer="team")
    assert "user_said" not in old and old["user_said_note"] == core.RULE_SAID_EXISTING_NOTE
    assert db.rows["memories"][0]["source_feedback"] == "deskcore"
    same = core.record_rule(db, PROJ, "老规则", user_id=ME, layer="team")
    assert "user_said" not in same and "user_said_note" not in same


def test_the_tool_passes_the_quote_through(monkeypatch):
    db = _db()
    monkeypatch.setattr(core, "sb", lambda: db)
    out = tools.record_rule(PROJ, "评论区：不带链接", user_said="评论里以后都别带链接", _user_id=ME)
    assert out["user_said"] == "评论里以后都别带链接" and out["given_when_writing_comments"] is True
    assert db.rows["memories"][0]["source_feedback"].startswith(core.RULE_SAID_PREFIX)


def test_the_brief_does_not_carry_the_page_link():
    """只在 my_rules 的回包里发; 开项目的简报不动。"""
    import inspect
    for fn in (core.build_writing_brief, tools.open_project):
        src = inspect.getsource(fn)
        assert "rules_page_link" not in src and "mint_rules" not in src and "RULES_PAGE" not in src
