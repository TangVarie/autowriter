"""评论默认怎么交(2026-12-21, 评论组的需求; core.DELIVERY_COPY_NEXT_STEP / score_comments 的 delivery_copy)。

以前没配飞书那一列的项目, score_comments 不给交付的样子, 写手那边的模型交成带序号的清单, 复制进表单得一条条删序号,
写手每开一个新对话都要补一句「整理成能直接复制的版本, 帖主回复单独列出来, 不要序号」。钉住:
  1. 所有项目都回 delivery_copy: 读者评论一段、贴主回复(评论位 role 是贴主)一段, 一行一条、条内换行换成空格、不编号
     不加标签, 顺序照给的; 没有贴主回复就不带 replies, 只有贴主回复就不带 comments;
  2. delivery_copy_next_step 叫模型各放进一个代码块, 代码块里不编号、不加标签, 说明写在外面, 不再按条列一遍;
  3. 配了飞书那一列的项目: delivery_column.text 和 delivery_copy.comments 是同一份, 贴主回复不拼进那一格;
  4. 判定没判成(判定服务挂了、线程占满、查帖子出错)也带; 帖子没对上的那一种不带(要先问用户补帖子);
  5. comments_for 的 next_step 也说一句, 读者数那一句仍在最后; 工具说明写了 delivery_copy; 给模型的话写手看了也没问题。
全部是合成文字、合成品牌和假列名。
"""
from __future__ import annotations

import pytest

from deskcore import core, tools
from tests.test_comment_set_score import COL, PLAIN, _acts, _client, _judge, _view
from tests.test_deskcore_judge_tools import _Resp, wired  # noqa: F401 — fixture
from tests.test_deskcore_score_and_comments import LINK, ME
from tests.test_writer_facing_text import FORBIDDEN


def _score(c, comments, **kw):
    return core.score_comments(c, user_id=ME, link=LINK, comments=comments, **kw)


GROUP = [{"slot": "q1", "text": "作品集一般要放几个项目呀"},
         {"text": "蹲一个后续"},
         {"slot": "reply", "text": "我放了三个\n一个课程作业两个实习的"},
         {"slot": "exp", "text": "我自己是先投小公司练手的，面了七八家才找到感觉"},
         {"text": "同问价格"}]


# ── 1. delivery_copy 的样子 ─────────────────────────────────────────────────────────────────────

def test_reader_comments_and_owner_replies_come_as_two_copyable_blocks(wired):
    _, reply = wired
    reply["fn"] = _judge([_view("提问") for _ in GROUP])
    out = _score(_client(cfg=None), GROUP)
    copy = out["delivery_copy"]
    assert copy["comments"] == ("作品集一般要放几个项目呀\n蹲一个后续\n我自己是先投小公司练手的，面了七八家才找到感觉\n同问价格")
    assert copy["comments_lines"] == 4 and copy["comments"].count("\n") + 1 == 4, "一行一条, 贴几行就是几条"
    assert copy["replies"] == "我放了三个 一个课程作业两个实习的", "贴主回复单独一段, 条内换行换成空格"
    assert copy["replies_lines"] == 1
    for line in (copy["comments"] + "\n" + copy["replies"]).split("\n"):
        assert not line[:1].isdigit() and "：" not in line, "不编号、不加标签"
    assert out["delivery_copy_next_step"] == core.DELIVERY_COPY_NEXT_STEP
    assert "delivery_column" not in out, "没配那一列的项目照旧没有 delivery_column"


def test_without_an_owner_reply_there_is_no_replies_block(wired):
    _, reply = wired
    texts = PLAIN[:3]
    reply["fn"] = _judge(_acts(texts))
    out = _score(_client(cfg=None), [{"text": t} for t in texts])
    assert out["delivery_copy"] == {"comments": "蹲一个后续\n同问价格\n求一份书单", "comments_lines": 3}


def test_only_owner_replies_gives_only_the_replies_block(wired):
    _, reply = wired
    reply["fn"] = _judge([_view("回复答疑")])
    out = _score(_client(cfg=None), [{"slot": "reply", "text": "放三个就够", "reply_to_text": "作品集放几个"}])
    assert out["delivery_copy"] == {"replies": "放三个就够", "replies_lines": 1}


def test_a_custom_owner_slot_counts_as_an_owner_reply(wired):
    """用户要不止一条贴主回复时, 模型传自定义评论位(role 是贴主): 也归进 replies, 顺序照给的。"""
    _, reply = wired
    owner2 = {"id": "reply2", "role": "贴主", "reply_to": "q2", "speech_act": ["回复答疑"]}
    comments = [{"slot": "q1", "text": "零基础能学吗"}, {"slot": "q2", "text": "一周要几节课"},
                {"slot": "reply", "text": "能，我也是零基础"}, {"slot": owner2, "text": "一周两节"}]
    reply["fn"] = _judge([_view("提问"), _view("提问"), _view("回复答疑"), _view("回复答疑")])
    copy = _score(_client(cfg=None), comments)["delivery_copy"]
    assert copy["comments"] == "零基础能学吗\n一周要几节课"
    assert copy["replies"] == "能，我也是零基础\n一周两节" and copy["replies_lines"] == 2


# ── 2. 给模型的那一句 ───────────────────────────────────────────────────────────────────────────

def test_the_next_step_asks_for_code_blocks_without_numbers():
    step = core.DELIVERY_COPY_NEXT_STEP
    assert "代码块" in step and "```" in step and "第二个代码块" in step
    assert "不编号" in step and "不加「读者：」" in step and "写在代码块外面" in step
    assert "不要再按条编号列一遍" in step, "截图里是先列一遍带序号的, 再补一个代码块"
    assert "用户这次对交付格式另有要求的, 照那个" in step
    assert "earlier_comments" in step and "同一个代码块" in step, "一批分几次判的接进同一个代码块"


@pytest.mark.parametrize("name", ["DELIVERY_COPY_NEXT_STEP", "COMMENTS_FOR_DELIVERY", "DELIVERY_COLUMN_NEXT_STEP"])
def test_the_new_texts_are_writer_safe(name):
    text = getattr(core, name)
    bad = [f for f in FORBIDDEN + ("归档", "archive", "写错", "你的错", "反馈给", "报告负责人") if f in text]
    assert not bad, (name, bad)


# ── 3. 配了飞书那一列 ───────────────────────────────────────────────────────────────────────────

def test_the_column_text_is_the_reader_block_without_the_owner_reply(wired):
    _, reply = wired
    reply["fn"] = _judge([_view("提问") for _ in GROUP])
    out = _score(_client(cfg={"column": COL}), GROUP)
    dc, copy = out["delivery_column"], out["delivery_copy"]
    assert dc["text"] == copy["comments"] and dc["lines"] == copy["comments_lines"] == 4
    assert "我放了三个" not in dc["text"], "贴主回复不拼进那一格"
    step = out["delivery_column_next_step"]
    assert "delivery_copy.comments 是同一份" in step and "第一个代码块" in step and "贴主回复不在里面" in step


def test_a_column_project_with_only_owner_replies_has_no_column_text(wired):
    _, reply = wired
    reply["fn"] = _judge([_view("回复答疑")])
    out = _score(_client(cfg={"column": COL}), [{"slot": "reply", "text": "放三个就够", "reply_to_text": "放几个"}])
    assert "delivery_column" not in out and out["delivery_copy"] == {"replies": "放三个就够", "replies_lines": 1}


# ── 4. 没判成也带 ───────────────────────────────────────────────────────────────────────────────

def test_judge_down_still_gives_the_copy(wired):
    _, reply = wired
    reply["fn"] = lambda m, u, kw: _Resp(503, {"detail": "评论判定服务未开启"})
    out = _score(_client(cfg=None), GROUP)
    assert out["judge_status"] != "ok" and out["delivery_copy"]["replies"] == "我放了三个 一个课程作业两个实习的"


def test_pool_busy_and_lookup_error_still_give_the_copy(monkeypatch):
    monkeypatch.setattr(core, "_bounded_submit", lambda *a, **k: None)
    busy = _score(_client(cfg=None), GROUP)
    assert busy["check_scope"] == core.COMMENT_SCOPE_LOCAL_STYLE_ONLY and busy["delivery_copy"]["comments_lines"] == 4
    monkeypatch.undo()

    def boom(*a, **k):
        raise RuntimeError("库挂了")
    monkeypatch.setattr(core, "_score_context", boom)
    err = _score(_client(cfg=None), GROUP)
    assert err["judge_status"] == "error" and err["delivery_copy"]["replies_lines"] == 1


def test_an_unresolved_post_has_no_copy_yet():
    out = core.score_comments(_client(cfg=None), user_id=ME, link="https://www.xiaohongshu.com/explore/ffffffffffffffffffffffff",
                              comments=[{"text": "同问"}])
    assert out["check_scope"] == core.COMMENT_SCOPE_LOCAL_STYLE_ONLY and "delivery_copy" not in out, "先问用户补帖子"


# ── 5. comments_for 和工具说明 ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("cfg", [None, {"column": COL}, {"brand_max": 0.5, "neutral_min": 0.3}])
def test_comments_for_mentions_the_delivery_once(cfg):
    step = core.comments_for(_client(cfg=cfg), user_id=ME, link=LINK)["next_step"]
    assert step.count(core.COMMENTS_FOR_DELIVERY) == 1


def test_the_tool_doc_describes_delivery_copy():
    doc = tools.score_comments.__doc__
    assert "``delivery_copy``" in doc and "代码块" in doc and "第二个代码块" in doc and "不编号" in doc
    assert "``delivery_copy_next_step``" in doc and "贴主回复不在里面" in doc
