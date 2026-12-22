"""W-62 ③(D-188): comments_for 的 next_step 最后那一句读者数, 和调用留痕里只有数的 w62 那一块(deskcore/readernums.py)。

钉的是:
  · 形状只有整数: 条数、可见字数的中位(四舍五入)、带表情或 [xx] 贴纸的几成(「…」不算)、带问号的几成(全角半角都算);
  · 读者 = source 是 linkcheck_records、不是脚本铺的、没截断、不是贴主; 我们铺的 = source 为空、不是贴主; 这个写作台项目
    对着的几个 TV 项目合在一起算, 别的 TV 项目不算; 每种每个 TV 项目最多读 MAX_ROWS 行;
  · 先读笔记 id, 再按 100 个一批 in_("note_id", …) 读评论, 服务端只按 source 筛, 不用嵌入查询;
  · 缓存: 第一次 comments_for 是冷的(没有那一句, 记 cold), 第二次给; 2 小时内不重建, 过了 2 小时旧的照给、同时重建;
    TV 读不到时 72 小时内的旧数照给, 过了就是 cold; 双号那天不给但数照记; 读者不到 100 条或者没对上
    TV 项目都不给; 我们铺的不到 100 条只说读者那一半; 开关关着不读、记 off; 慢的构建不拖 comments_for;
  · 那一句里的数和留痕里记的一样; score_comments 记交上来这一组的计数(前面判过的不算), 都是整数。

【被禁止的形态】(STEP 12 的 6-11, 还有 5 里 comments_for 那一半和 12):
  6. 那一句跑进 style / comment_rules / hard_rules / slots / comment_set / existing_comments, 或 style 在哪一组变了样;
  7. 读者评论的字(READERMARK 记号)出现在回包、留痕那一行、日志(连库报错原文里带着它的时候)、existing_comments、
     查重用的 _existing_texts 里;
  8. 没有 source 这一列时退回不筛 source 的读法;
  9. 读者那一路调 store.tv_note_comments(W-59 那条), 或者 existing_comments 里混进 source 不为空的;
  10. 工具说明里出现「xx%」「中位 xx」这类数, 那一句里出现「必须 / 至少 / 要达到」;
  11. 留痕的 w62 里有整数和 ASCII 词以外的东西, 或者 calllog.VERSION 变了;
  5. comments_for 的回包里出现单号 / 双号 / 对照 / 留组 / holdout / withheld / w62;
  12. 本文件里出现 UUID 形状的串。

全部是合成数据: 评论是带记号的假文字, 笔记号、项目号是现编的短串(写作台项目和身份的 id 从别的用例文件里拿)。
"""

from __future__ import annotations

import json
import logging
import pathlib
import re
import threading
import time
from datetime import datetime, timezone

import pytest

from deskcore import calllog, commentstyle, core, priors, readernums, store, tools
from tests.test_comment_set_score import COL, _client as _set_client, _judge, _view
from tests.test_deskcore_commit_judge import PROJ
from tests.test_deskcore_judge_tools import wired  # noqa: F401 — fixture
from tests.test_deskcore_score_and_comments import LINK, ME, NOTE
from tests.test_mcp_surface_v1 import PINNED_PROTOCOL_VERSION

T_GIVE = datetime(2026, 12, 7, 2, tzinfo=timezone.utc)          # 北京 12-07 10:00, 单号
T_WITHHOLD = datetime(2026, 12, 8, 2, tzinfo=timezone.utc)      # 北京 12-08 10:00, 双号
TV = NOTE["project_id"]
TV2 = "FXTV_second"                                             # 同一个写作台项目对着的第二个 TV 项目(现编的)
TV_OTHER = "FXTV_other"                                         # 别的项目的 TV 项目, 不该算进来
MARK = "READERMARK甲"
OURS_MARK = "OURSMARK乙"
FORBIDDEN_WORDS = ("单号", "双号", "对照", "留组", "holdout", "withheld", "w62")
READER_COLS = "content, is_scripted, comment_role, is_truncated"
NOTE_IDS = [f"fxnote-{i:03d}" for i in range(150)]               # 150 篇: 读评论要分两批 in_
SOURCE_MISSING = 'column comments.source does not exist'


def _reader_text(i: int) -> str:
    return MARK + "字" * (i % 7) + ("😀" if i % 4 == 0 else "") + ("？" if i % 5 == 0 else "")


def _ours_text(i: int) -> str:
    return OURS_MARK + "我们铺的示例评论" + "句" * (i % 9) + ("[示例贴纸]" if i % 6 == 0 else "") + ("?" if i % 10 == 0 else "")


def _row(cid: str, note_id: str, content: str, *, source=None, role="素人", scripted=None, truncated=None,
         project=TV) -> dict:
    return {"comment_id": cid, "note_id": note_id, "project_id": project, "content": content, "source": source,
            "comment_role": role, "is_scripted": scripted, "is_truncated": truncated, "comment_order": 100,
            "parent_comment_id": None, "is_pinned": False}


def _seed(c, *, readers=120, ours=110, noise=True, tv=TV, note_ids=NOTE_IDS) -> dict:
    """往假的 TV 库里放: ``readers`` 条读者评论(一部分就在要写评论的那篇帖子下)、``ours`` 条我们铺的(在别的帖子下)、
    该被筛掉的几条(脚本铺的、截断的、贴主、digest 来源、别的 TV 项目)。回 {"reader": 该算的读者原文, "ours": …}。"""
    tvrows = c._tv.rows
    tvrows["notes"] += [{"note_id": n, "project_id": tv, "title": None, "body": None, "raw_content": "",
                         "publish_url": None, "publish_time": "2026-10-01T00:00:00", "comments_count": 0, "tier": "中"}
                        for n in note_ids]
    reader = [_reader_text(i) for i in range(readers)]
    homes = [NOTE["note_id"]] + list(note_ids)
    tvrows["comments"] += [_row(f"fxr-{tv}-{i:04d}", homes[i % len(homes)], t, source=store.TV_READER_SOURCE)
                           for i, t in enumerate(reader)]
    ours_texts = [_ours_text(i) for i in range(ours)]
    tvrows["comments"] += [_row(f"fxo-{tv}-{i:04d}", note_ids[i % len(note_ids)], t) for i, t in enumerate(ours_texts)]
    if noise:
        tvrows["comments"] += [
            _row(f"fxn-{tv}-1", NOTE["note_id"], MARK + "脚本铺的", source=store.TV_READER_SOURCE, scripted=True),
            _row(f"fxn-{tv}-2", NOTE["note_id"], MARK + "截断的", source=store.TV_READER_SOURCE, truncated=True),
            _row(f"fxn-{tv}-3", NOTE["note_id"], MARK + "贴主回的", source=store.TV_READER_SOURCE, role="贴主"),
            _row(f"fxn-{tv}-4", NOTE["note_id"], MARK + "摘要来源", source="linkcheck_digest"),
            _row(f"fxn-{tv}-5", note_ids[0], OURS_MARK + "贴主铺的", role="贴主"),
            _row(f"fxn-{tv}-6", note_ids[0], "   ", source=store.TV_READER_SOURCE),
        ]
    # 已有的那条运营评论(素人)也是我们铺的; 贴主那条不算
    ours_existing = [r["content"] for r in tvrows["comments"]
                     if r["note_id"] == NOTE["note_id"] and not r.get("source") and r.get("comment_role") != "贴主"]
    return {"reader": reader, "ours": ours_texts + (ours_existing if tv == TV else [])}


def _client(**kw):
    c = _set_client(cell="维护甲\n维护乙")
    c._tv.rows["notes"] += [{"note_id": "fxother-1", "project_id": TV_OTHER, "publish_url": None, "raw_content": ""}]
    c._tv.rows["comments"] += [_row(f"fxx-{i}", "fxother-1", MARK + "别的项目", source=store.TV_READER_SOURCE,
                                    project=TV_OTHER) for i in range(150)]
    expected = _seed(c, **kw)
    return c, expected


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    """开关恢复成生产的默认(两个都开), 钟定在单号那天; W-59 那个「没有 source 列」的记忆从空的开始。"""
    monkeypatch.delenv(core.W62_HOLDOUT_ENV, raising=False)
    monkeypatch.delenv(readernums.ENV, raising=False)
    monkeypatch.setattr(core, "_utcnow", lambda: T_GIVE)
    monkeypatch.setattr(store, "_TV_COMMENT_SOURCE_MISSING_AT", 0.0)
    yield


def _at(monkeypatch, when) -> None:
    monkeypatch.setattr(core, "_utcnow", lambda: when)


def _call(c, sink=None, **kw) -> dict:
    sink = {} if sink is None else sink
    args = kw or {"link": LINK}
    return calllog.collecting(sink, core.comments_for, c, user_id=ME, **args)


def _warm(c) -> None:
    """第一次调用: 冷缓存, 就地把那一份建好(conftest 的就地线程池)。"""
    sink: dict = {}
    out = _call(c, sink)
    assert sink["w62"]["rs"] == "cold" and readernums.READER_NUMBERS_NOTE[:6] not in out["next_step"]


def _text(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def _reader_calls(c) -> list[dict]:
    return [x for x in c._tv.calls if x["table"] == "comments" and x["cols"] == READER_COLS]


def _numbers_in(sentence: str) -> list[int]:
    return [int(a or b) for a, b in re.findall(r"(\d+) (?:条|个字)|(\d+)%", sentence)]


HEAD = "另外几个数, 只是参考"


# ══════════════════════════════════════════════════════════════════════
# 纯计算: 只有整数
# ══════════════════════════════════════════════════════════════════════

def test_shape_and_counts_are_exact_ints_on_fake_strings():
    texts = ["测试甲[假表情R]？", "测试乙…", "测试丙😀"]
    assert [commentstyle.visible_len(t) for t in texts] == [3, 3, 3], "贴纸、标点、表情都不算字"
    assert readernums.shape(texts) == {"n": 3, "len": 3, "emoji": 67, "ask": 33}, "贴纸算表情、「…」不算; 全角问号算"
    assert readernums.counts(texts) == {"n": 3, "len_med": 3, "len_sum": 9, "emoji": 2, "ask": 1}
    for out in (readernums.shape(texts), readernums.counts(texts)):
        assert all(type(v) is int for v in out.values())


def test_the_median_rounds_half_up_and_blank_texts_do_not_count():
    assert readernums.shape(["测试甲", "测试乙乙"])["len"] == 4, "3 和 4 的中位 3.5 → 4"
    assert readernums.shape(["测试甲", "测试乙乙", "测试丙丙丙丙丙"])["len"] == 4
    assert readernums.shape(["", "   ", None, 3]) == {"n": 0}
    assert readernums.counts([]) == {"n": 0, "len_sum": 0, "emoji": 0, "ask": 0}
    assert readernums.shape(["a?", "b", "c", "d", "e", "f", "g", "h"])["ask"] == 13, "12.5 → 13(四舍五入, 不是银行家舍入)"


@pytest.mark.parametrize("text, emoji", [("测试…", False), ("测试☀", True), ("测试⬆", True), ("测试" + chr(0xFE0F), True),
                                         ("测试🫠", True), ("测试[假贴纸R]", True), ("测试[这个括号里超过八个字了啊]", False),
                                         ("测试★", True), ("测试。", False),
                                         # U+1F000 那一段的低端: 麻将 / 扑克、带圈字母和汉字(🀄 🆗 🈶)也算
                                         ("测试" + chr(0x1F004), True), ("测试" + chr(0x1F197), True),
                                         ("测试" + chr(0x1F236), True), ("测试" + chr(0x1EFFF), False)])
def test_which_characters_count_as_emoji(text, emoji):
    assert readernums.shape([text])["emoji"] == (100 if emoji else 0)


# ══════════════════════════════════════════════════════════════════════
# 读库: 读者 / 我们铺的, 合并几个 TV 项目, 先笔记 id 再分批 in_
# ══════════════════════════════════════════════════════════════════════

def test_the_build_counts_only_reader_rows_and_only_our_rows():
    c, want = _client()
    got = readernums.build(c, PROJ)
    assert got == {"reader": readernums.shape(want["reader"]), "ours": readernums.shape(want["ours"]), "v": 1}
    assert got["reader"]["n"] == 120 and got["ours"]["n"] == 111, "脚本铺的、截断的、贴主、digest、空的、别的项目都不算"


def test_the_read_is_note_ids_then_chunks_of_in_with_only_the_source_filter_server_side():
    c, _ = _client()
    readernums.build(c, PROJ)
    notes = [x for x in c._tv.calls if x["table"] == "notes"]
    assert notes and all(x["cols"] == "note_id" and ("eq", "project_id", TV) in x["filters"] for x in notes)
    calls = _reader_calls(c)
    assert calls, "读了评论"
    for x in calls:
        (ins,) = [f for f in x["filters"] if f[0] == "in"]
        assert ins[1] == "note_id" and 0 < len(ins[2]) <= 100
        kinds = {(f[0], f[1]) for f in x["filters"]} - {("in", "note_id")}
        assert kinds in ({("eq", "source")}, {("is", "source")}), "服务端只按 source 筛, 别的读回来再筛"
        assert "(" not in x["cols"] and "!" not in x["cols"], "不用嵌入查询"
    chunks = {f[2] for x in calls for f in x["filters"] if f[0] == "in"}
    assert len(chunks) == 2, "151 篇笔记 → 两批"


def test_the_note_ids_are_read_once_per_tv_project_for_both_kinds(monkeypatch):
    """读者和我们铺的两种共用一份笔记 id(复审: 原来每种各翻一遍, 后台那两个线程多占一倍时间)。"""
    c, want = _client()
    c.rows["tv_project_map"].append({"tv_project_id": TV2, "project_id": PROJ, "ingest_target": False})
    _seed(c, readers=3, ours=2, noise=False, tv=TV2, note_ids=["fxsecond-0", "fxsecond-1"])
    seen: list = []
    real = store.tv_project_note_ids

    def counting(sb, tv):
        seen.append(tv)
        return real(sb, tv)
    monkeypatch.setattr(store, "tv_project_note_ids", counting)
    got = readernums.build(c, PROJ)
    assert sorted(seen) == sorted([TV, TV2]), "每个 TV 项目一次"
    assert got["reader"]["n"] == 123 and got["ours"]["n"] == 113
    notes = [x for x in c._tv.calls if x["table"] == "notes"]
    before = len(c._tv.calls)
    real(c, TV)
    real(c, TV2)
    assert len(notes) == len(c._tv.calls) - before, "笔记 id 那一读的请求数 = 两个 TV 项目各读一遍"


def test_mapped_tv_projects_are_pooled_and_other_projects_are_not():
    c, want = _client()
    c.rows["tv_project_map"].append({"tv_project_id": TV2, "project_id": PROJ, "ingest_target": False})
    more = _seed(c, readers=30, ours=5, noise=False, tv=TV2, note_ids=[f"fxsecond-{i}" for i in range(10)])
    got = readernums.build(c, PROJ)
    assert got["reader"] == readernums.shape(want["reader"] + more["reader"])
    assert got["ours"] == readernums.shape(want["ours"] + more["ours"])


def test_each_kind_reads_at_most_max_rows_per_tv_project(monkeypatch):
    c, _ = _client()
    monkeypatch.setattr(readernums, "MAX_ROWS", 40)
    got = readernums.build(c, PROJ)
    assert got["reader"]["n"] <= 40 and got["ours"]["n"] <= 40


def test_an_unmapped_project_builds_zeros_without_reading_comments():
    c, _ = _client()
    c.rows["tv_project_map"] = []
    assert readernums.build(c, PROJ) == {"reader": {"n": 0}, "ours": {"n": 0}, "v": 1}
    assert not _reader_calls(c)


# ══════════════════════════════════════════════════════════════════════
# comments_for: 冷 → 给; 双号不给; thin / 没对上 / 开关关着; 我们铺的不够只说读者
# ══════════════════════════════════════════════════════════════════════

def test_the_first_call_is_cold_and_the_second_gives_the_sentence_last():
    c, want = _client()
    first_sink: dict = {}
    first = _call(c, first_sink)
    assert HEAD not in first["next_step"]
    assert first_sink["w62"] == {"g": "give", "rs": "cold", "v": 1}
    sink: dict = {}
    second = _call(c, sink)
    note = readernums.format_note({"reader": readernums.shape(want["reader"]), "ours": readernums.shape(want["ours"])})
    assert second["next_step"] == first["next_step"] + note, "接在 next_step 最后, 前面一个字不动"
    assert second["next_step"].endswith("不用念给用户听。") and "库里我们铺的 111 条" in note
    r, o = readernums.shape(want["reader"]), readernums.shape(want["ours"])
    assert sink["w62"] == {"g": "give", "rs": "given", "v": 1,
                           "r_n": r["n"], "r_len": r["len"], "r_emoji": r["emoji"], "r_ask": r["ask"],
                           "o_n": o["n"], "o_len": o["len"], "o_emoji": o["emoji"], "o_ask": o["ask"]}
    assert {k: v for k, v in second.items() if k != "next_step"} == {k: v for k, v in first.items() if k != "next_step"}


def test_the_numbers_in_the_sentence_are_the_numbers_in_the_call_log():
    c, _ = _client()
    _warm(c)
    sink: dict = {}
    out = _call(c, sink)
    sentence = out["next_step"][out["next_step"].index(HEAD):]
    w = sink["w62"]
    assert _numbers_in(sentence) == [w["r_n"], w["r_len"], w["r_emoji"], w["r_ask"],
                                     w["o_n"], w["o_len"], w["o_emoji"], w["o_ask"]]


def test_a_withhold_day_gives_no_sentence_but_records_the_numbers(monkeypatch):
    c, want = _client()
    _warm(c)
    _at(monkeypatch, T_WITHHOLD)
    sink: dict = {}
    out = _call(c, sink)
    assert HEAD not in out["next_step"]
    r = readernums.shape(want["reader"])
    assert sink["w62"]["g"] == "withhold" and sink["w62"]["rs"] == "withheld"
    assert (sink["w62"]["r_n"], sink["w62"]["r_len"]) == (r["n"], r["len"]), "双号那天数照记"


def test_the_holdout_switch_off_gives_the_sentence_every_day(monkeypatch):
    c, _ = _client()
    _warm(c)
    monkeypatch.setenv(core.W62_HOLDOUT_ENV, "off")
    _at(monkeypatch, T_WITHHOLD)
    sink: dict = {}
    out = _call(c, sink)
    assert HEAD in out["next_step"] and sink["w62"]["g"] == "off" and sink["w62"]["rs"] == "given"


@pytest.mark.parametrize("readers, rs", [(99, "thin"), (100, "given")])
def test_fewer_than_a_hundred_readers_is_thin_and_gives_nothing(readers, rs):
    c, _ = _client(readers=readers)
    _warm(c)
    sink: dict = {}
    out = _call(c, sink)
    assert (HEAD in out["next_step"]) is (rs == "given")
    assert sink["w62"]["rs"] == rs and sink["w62"]["r_n"] == readers


def test_an_unmapped_project_gives_nothing(monkeypatch):
    c, _ = _client()
    c.rows["tv_project_map"] = []
    for _ in range(2):
        sink: dict = {}
        out = _call(c, sink, project_id=PROJ, post_body="示例正文" * 20)
        assert out["resolved"] is True and HEAD not in out["next_step"]
    assert sink["w62"]["rs"] == "thin" and sink["w62"]["r_n"] == 0 and "r_len" not in sink["w62"]


@pytest.mark.parametrize("ours", [50, 98])
def test_fewer_than_a_hundred_of_ours_says_only_the_reader_half(ours):
    c, want = _client(ours=ours)
    _warm(c)
    sink: dict = {}
    out = _call(c, sink)
    assert HEAD in out["next_step"] and "库里我们铺的" not in out["next_step"]
    assert sink["w62"]["o_n"] == ours + 1, "我们铺的那一半不说, 数照记(那篇帖子下已有的一条也算)"
    r = readernums.shape(want["reader"])
    assert out["next_step"].endswith(readernums.READER_NUMBERS_NOTE.format(
        n=r["n"], len=r["len"], emoji=r["emoji"], ask=r["ask"], ours=""))


def test_exactly_a_hundred_of_ours_says_both_halves():
    c, _ = _client(ours=99)
    _warm(c)
    out = _call(c)
    assert "库里我们铺的 100 条" in out["next_step"]


def test_the_reader_switch_off_reads_nothing_and_records_off(monkeypatch):
    monkeypatch.setenv(readernums.ENV, "off")
    c, _ = _client()
    for _ in range(2):
        sink: dict = {}
        out = _call(c, sink)
        assert HEAD not in out["next_step"]
        assert sink["w62"] == {"g": "give", "rs": "off", "v": 1}
    assert not _reader_calls(c) and priors.cached_value(readernums.CACHE_PREFIX + PROJ) is None


def test_an_unresolved_post_records_nothing():
    c, _ = _client()
    sink: dict = {}
    out = _call(c, sink, link="https://www.xiaohongshu.com/explore/000000000000000000000000")
    assert out["resolved"] is False and "w62" not in sink


def test_a_slow_build_does_not_hold_comments_for():
    """真的后台线程池: TV 慢的时候 comments_for 照样马上回(冷的, 没有那一句), 不等那一次构建。"""
    c, _ = _client()
    gate, entered = threading.Event(), threading.Event()
    real = store.tv_comment_texts

    def slow(*a, **kw):
        entered.set()
        gate.wait(3)
        return real(*a, **kw)
    priors.reset_cache()                                # 换回真的线程池(conftest 收尾时再换成就地的)
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(store, "tv_comment_texts", slow)
            started = time.monotonic()
            sink: dict = {}
            out = _call(c, sink)
            assert time.monotonic() - started < 1.0 and entered.wait(2)
            assert HEAD not in out["next_step"] and sink["w62"]["rs"] == "cold"
            gate.set()
            assert priors._POOL[0].wait_idle(5)
        sink = {}
        assert HEAD in _call(c, sink)["next_step"] and sink["w62"]["rs"] == "given"
    finally:
        gate.set()
        priors._POOL[0].wait_idle(5)


def _priors_clock(monkeypatch) -> list:
    """priors 缓存的钟(conftest 的就地线程池写缓存时也用它): 改 ``t[0]`` 就是过了多久。"""
    t = [1_000_000.0]
    monkeypatch.setattr(priors, "_NOW", [lambda: t[0]])
    return t


def _more_readers(c, k: int) -> None:
    c._tv.rows["comments"] += [_row(f"fxlate-{i:04d}", NOTE["note_id"], MARK + "后来的读者评论", source=store.TV_READER_SOURCE)
                               for i in range(k)]


def test_the_numbers_are_fresh_for_two_hours_then_served_stale_and_rebuilt_by_that_call(monkeypatch):
    """2 小时内新鲜: 不重建, 读者多了也还是那一份。过了 2 小时(72 小时以内): 这一次照给旧的那一份(不等), 同时投递重建;
    下一次就是新的数(复审: 只在缓存空着时才建, 或者过了 2 小时就当没有, 都会让写手看到的数变样)。"""
    t = _priors_clock(monkeypatch)
    c, _ = _client()
    _warm(c)
    first: dict = {}
    _call(c, first)
    n = first["w62"]["r_n"]
    _more_readers(c, 50)
    t[0] += 3600                                        # 1 小时: 还新鲜
    for _ in range(2):
        sink: dict = {}
        _call(c, sink)
        assert (sink["w62"]["rs"], sink["w62"]["r_n"]) == ("given", n), "新鲜的不重建"
    t[0] += 2 * 3600                                    # 建好之后 3 小时: 旧了, 但还能用
    stale: dict = {}
    out = _call(c, stale)
    assert (stale["w62"]["rs"], stale["w62"]["r_n"]) == ("given", n) and HEAD in out["next_step"], "旧的照给, 不等"
    fresh: dict = {}
    _call(c, fresh)
    assert (fresh["w62"]["rs"], fresh["w62"]["r_n"]) == ("given", n + 50), "上一次读到旧的时候就投递了重建"


def test_a_stale_value_outlives_failed_rebuilds_up_to_seventy_two_hours(monkeypatch):
    """TV 读不到的时候: 72 小时以内的旧数照给(每次都试着重建, 都失败); 过了 72 小时就是 cold, 没有那一句。"""
    t = _priors_clock(monkeypatch)
    c, _ = _client()
    _warm(c)
    first: dict = {}
    _call(c, first)
    n = first["w62"]["r_n"]

    def broken(*_a, **_kw):
        raise RuntimeError("示例读库失败")
    monkeypatch.setattr(store, "tv_comment_texts", broken)
    t[0] += 10 * 3600
    for _ in range(2):
        sink: dict = {}
        out = _call(c, sink)
        assert (sink["w62"]["rs"], sink["w62"]["r_n"]) == ("given", n) and HEAD in out["next_step"]
    t[0] += 61 * 3600                                   # 建好之后 71 小时: 还在 72 小时以内
    sink = {}
    assert HEAD in _call(c, sink)["next_step"] and sink["w62"]["rs"] == "given"
    t[0] += 2 * 3600                                    # 73 小时
    sink = {}
    out = _call(c, sink)
    assert sink["w62"] == {"g": "give", "rs": "cold", "v": 1} and HEAD not in out["next_step"]


# ══════════════════════════════════════════════════════════════════════
# score_comments: 这一组的计数, 都是整数
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("when, group", [(T_GIVE, "give"), (T_WITHHOLD, "withhold")])
def test_score_comments_records_int_counts_of_the_submitted_set(monkeypatch, wired, when, group):
    _, reply = wired
    _at(monkeypatch, when)
    texts = ["测试甲[假表情R]？", "测试乙…", "测试丙😀"]
    reply["fn"] = _judge([_view("提问") for _ in texts])
    c, _ = _client()
    sink: dict = {}
    # 前面判过的(只用来查重)带着表情和问号、也更长: 不算进这一组的数(复审)
    earlier = ["之前判过的一条示例评论很长很长很长😀？", "之前判过的另一条示例评论[假表情R]?"]
    calllog.collecting(sink, core.score_comments, c, user_id=ME, link=LINK, comments=[{"text": t} for t in texts],
                       earlier_comments=earlier)
    assert sink["earlier"] == 2, "前面判过的确实带进去了"
    assert sink["w62"] == {"g": group, "v": 1, "n": 3, "len_med": 3, "len_sum": 9, "emoji": 2, "ask": 1}
    assert all(type(v) is int for k, v in sink["w62"].items() if k != "g")
    assert not _reader_calls(c), "判评论不读读者评论"


# ══════════════════════════════════════════════════════════════════════
# 被禁止的形态
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("when, holdout", [(T_GIVE, None), (T_WITHHOLD, None), (T_WITHHOLD, "off")])
def test_6_the_sentence_lives_only_at_the_end_of_next_step(monkeypatch, when, holdout):
    if holdout:
        monkeypatch.setenv(core.W62_HOLDOUT_ENV, holdout)
    c, _ = _client()
    _warm(c)
    _at(monkeypatch, when)
    out = _call(c)
    assert out["style"] == list(core.COMMENT_STYLE_LINES)
    assert "comment_set" in out and any(x.get("source") == COL for x in out["existing_comments"]), "这几栏都在(用例没有空转)"
    for key in ("style", "comment_rules", "hard_rules", "slots", "comment_set", "existing_comments"):
        blob = _text(out.get(key))
        assert HEAD not in blob and "读者自己写的评论" not in blob and "不用念给用户听" not in blob, key
    given = HEAD in out["next_step"]
    assert given is (when == T_GIVE or holdout == "off")
    if given:
        assert out["next_step"].count(HEAD) == 1 and out["next_step"].endswith("不用念给用户听。")


def _caplog_all(caplog) -> str:
    return "\n".join(f"{r.getMessage()} {r.exc_text or ''}" for r in caplog.records)


def test_7_reader_text_never_reaches_the_reply_the_call_log_the_logs_or_the_existing_comments(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    c, _ = _client()
    sinks = [{}, {}]
    outs = [_call(c, sinks[0]), _call(c, sinks[1])]
    assert HEAD in outs[1]["next_step"]
    for out, sink in zip(outs, sinks):
        row = calllog.build({"tool": "comments_for", "channel": "mcp", "user_id": ME, "elapsed_ms": 5,
                             "args": {"link": LINK}, "sink": sink, "result": out})
        assert row["meta"]["w62"]["g"] == "give"
        for blob in (_text(out), _text(row)):
            assert MARK not in blob and "READERMARK" not in blob and OURS_MARK not in blob
    note = {**NOTE}
    existing = [x["text"] for x in outs[1]["existing_comments"]]
    assert existing and not any(MARK in t for t in existing)
    texts = core._existing_texts(c, note, {"column": COL})
    assert texts and not any(MARK in t for t in texts), "查重的参照里也没有读者评论"
    assert "READERMARK" not in _caplog_all(caplog)


def test_7_a_store_error_carrying_reader_text_is_logged_by_type_only(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    c, _ = _client()

    def boom(*a, **kw):
        raise RuntimeError(f'{{"message": "bad row", "details": "{MARK} 一整行的内容"}}')
    monkeypatch.setattr(store, "tv_comment_texts", boom)
    sink: dict = {}
    out = _call(c, sink)
    assert sink["w62"]["rs"] == "cold" and HEAD not in out["next_step"]
    assert readernums.build(c, PROJ) is None
    logs = _caplog_all(caplog)
    assert "READERMARK" not in logs and "一整行的内容" not in logs
    assert "RuntimeError" in logs, "异常类型是记了的"


def _source_missing_client():
    c, _ = _client()
    real = c._tv._execute

    def execute(q):
        if q.table_name == "comments" and any(f[1] == "source" for f in q.filters):
            c._tv.calls.append({"table": q.table_name, "op": q.op, "cols": q.cols, "filters": list(q.filters),
                                "range": q.rng, "count": None, "orders": list(q.orders), "payload": None})
            raise RuntimeError(f'{{"code": "42703", "message": "{SOURCE_MISSING}"}}')
        return real(q)
    c._tv._execute = execute
    return c


def test_8_a_missing_source_column_gives_no_numbers_and_no_unfiltered_retry(caplog):
    caplog.set_level(logging.DEBUG)
    c = _source_missing_client()
    assert readernums.build(c, PROJ) is None
    calls = _reader_calls(c)
    assert calls and all(any(f[1] == "source" for f in x["filters"]) for x in calls), "每一次都带着 source 的筛"
    for _ in range(2):
        sink: dict = {}
        out = _call(c, sink)
        assert out["resolved"] is True and HEAD not in out["next_step"] and sink["w62"]["rs"] == "cold"
        assert not any(k.startswith(("r_", "o_")) for k in sink["w62"])
    assert all(any(f[1] == "source" for f in x["filters"]) for x in _reader_calls(c))
    assert SOURCE_MISSING not in _caplog_all(caplog), "读者那一路只记异常类型"


def test_9_the_reader_path_never_uses_the_w59_reader_and_existing_comments_stay_ours(monkeypatch):
    c, _ = _client()
    seen: list = []
    real = store.tv_note_comments
    monkeypatch.setattr(store, "tv_note_comments", lambda *a, **kw: seen.append(a[1]) or real(*a, **kw))
    assert readernums.build(c, PROJ)["reader"]["n"] == 120
    assert seen == [], "读者数那一路不碰 tv_note_comments"
    _call(c)
    out = _call(c)
    assert HEAD in out["next_step"]
    assert seen == [NOTE["note_id"], NOTE["note_id"]], "每次 comments_for 只有已有评论那一次"
    tv_existing = [x["text"] for x in out["existing_comments"] if x.get("source") is None]
    want = sorted(r["content"] for r in c._tv.rows["comments"]
                  if r["note_id"] == NOTE["note_id"] and r.get("source") is None)
    assert sorted(tv_existing) == want and not any(MARK in t for t in tv_existing)


def test_10_the_tool_text_and_the_sentence_are_numbers_free_and_not_orders():
    doc = tools.comments_for.__doc__ or ""
    assert "参考" in doc and "不是要求" in doc and "next_step" in doc
    assert not re.search(r"\d+\s*%", doc) and not re.search(r"中位.{0,3}\d", doc)
    for text in (readernums.READER_NUMBERS_NOTE, readernums.OURS_NUMBERS_PART):
        for word in ("必须", "至少", "要达到"):
            assert word not in text, word
        for word in FORBIDDEN_WORDS:
            assert word not in text, word
    assert "参考" in readernums.READER_NUMBERS_NOTE and "不是要求" in readernums.READER_NUMBERS_NOTE
    for word in ("单号", "双号", "留组", "holdout", "withheld", "w62"):
        assert word not in doc, word


_ASCII_WORD = re.compile(r"[A-Za-z0-9_]{1,32}")


def _only_ints_and_words(block: dict) -> bool:
    return all(isinstance(k, str) and _ASCII_WORD.fullmatch(k)
               and ((type(v) is int) or (isinstance(v, str) and _ASCII_WORD.fullmatch(v)))
               for k, v in block.items())


@pytest.mark.parametrize("when", [T_GIVE, T_WITHHOLD])
def test_11_the_call_log_block_is_ints_and_ascii_words_and_the_shape_version_is_unchanged(monkeypatch, wired, when):
    _, reply = wired
    reply["fn"] = _judge([_view("提问")])
    _at(monkeypatch, when)
    c, _ = _client()
    rows = []
    for tool, fn, kw in (("comments_for", core.comments_for, {}), ("comments_for", core.comments_for, {}),
                         ("score_comments", core.score_comments, {"comments": [{"text": "测试甲[假表情R]？"}]})):
        sink: dict = {}
        out = calllog.collecting(sink, fn, c, user_id=ME, link=LINK, **kw)
        rows.append(calllog.build({"tool": tool, "channel": "rest", "user_id": ME, "elapsed_ms": 3,
                                   "args": {"link": LINK, **kw}, "sink": sink, "result": out}))
    for row in rows:
        w = row["meta"]["w62"]
        assert _only_ints_and_words(w), w
        assert row["meta"]["v"] == calllog.VERSION == 1
    assert rows[0]["meta"]["w62"]["rs"] == "cold"
    assert rows[1]["meta"]["w62"]["rs"] == ("given" if when == T_GIVE else "withheld")
    assert set(rows[2]["meta"]["w62"]) == {"g", "v", "n", "len_med", "len_sum", "emoji", "ask"}


def test_11_build_copies_only_a_dict_and_cleans_it():
    job = {"tool": "comments_for", "channel": "mcp", "user_id": ME, "elapsed_ms": 1, "args": {},
           "result": {"resolved": True, "project_id": PROJ},
           "sink": {"w62": {"g": "give", "rs": "given", "v": 1, "r_n": 120, "r_len": 1.5, "text": MARK, "list": [1]}}}
    assert calllog.build(job)["meta"]["w62"] == {"g": "give", "rs": "given", "v": 1, "r_n": 120}
    job["sink"] = {"w62": "give"}
    assert "w62" not in calllog.build(job)["meta"]
    job.update(tool="open_project", sink={"w62": {"g": "withhold"}})      # 借卡那两个工具只记组名(W-62 ②)
    assert calllog.build(job)["meta"]["w62"] == {"g": "withhold"}


@pytest.mark.parametrize("when, holdout", [(T_GIVE, None), (T_WITHHOLD, None), (T_GIVE, "off")])
def test_5_no_comments_for_reply_names_the_experiment(monkeypatch, when, holdout):
    if holdout:
        monkeypatch.setenv(core.W62_HOLDOUT_ENV, holdout)
    c, _ = _client()
    monkeypatch.setattr(core, "sb", lambda: c)
    _at(monkeypatch, when)
    for _ in range(2):
        text = _text(tools.comments_for(link=LINK, _user_id=ME))
        for word in FORBIDDEN_WORDS:
            assert word not in text, word


def test_the_protocol_and_the_call_log_version_are_untouched():
    assert tools.protocol_text()[1] == PINNED_PROTOCOL_VERSION
    assert calllog.VERSION == 1 and readernums.SHAPE_REV == 1


def test_12_this_file_has_no_uuid_shaped_strings():
    text = pathlib.Path(__file__).read_text(encoding="utf-8")
    assert not re.search(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", text)
