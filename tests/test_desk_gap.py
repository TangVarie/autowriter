"""desk_gap (TV O-04, 2026-10-19): 你名下哪个项目最近发出去的帖写作台没接住, 曾在调到写作台的对话里告诉运营。

2026-10-30 发布收尾: open_project / list_projects 不再带它, 也不再算它。一个团队共用一个身份, 每个写手每场开头
都听到别人项目的「写作台提醒」, 还推断「写的时候没调起写作台」—— 对不回来的多半是 W-38 之前写的(那时查重
不记稿子), 正在写作台里写的人还被叫「这次就在写作台里写」。看漏接走 TV 角度台账灯判据 C。

D-235: 只剩测试在调的计算(core.desk_gaps、DESK_GAP_* 与只服务它的 store 读数)一并删掉。这里只钉回包和工具说明里
都没有它。
"""
from __future__ import annotations

from deskcore import core, store, tools

ME = "u-me"


def test_open_project_and_list_projects_do_not_carry_it(monkeypatch):
    """回包里没有 desk_gap; 计算本身也不在了, 不会被谁顺手接回去。"""
    monkeypatch.setattr(core, "sb", lambda: object())
    monkeypatch.setattr(core, "build_writing_brief", lambda *a, **k: {"p0": [], "counts": {}})
    monkeypatch.setattr(core, "edit_digest", lambda *a, **k: None)
    monkeypatch.setattr(core, "list_projects", lambda *a, **k: [{"id": "p-demo"}])
    out = tools.open_project("p-demo", _user_id=ME)
    assert "desk_gap" not in out and out["p0"] == []
    assert tools.list_projects(_user_id=ME) == {"projects": [{"id": "p-demo"}]}
    assert not hasattr(tools, "_desk_gap")
    assert not hasattr(core, "desk_gaps") and not hasattr(core, "_desk_gap_cache")
    for fn in ("tv_published_note_ids", "tv_link_kinds_for_notes", "any_draw"):
        assert not hasattr(store, fn), fn


def test_tool_descriptions_no_longer_mention_it():
    """MCP 客户端拿到的是工具说明; 还写着「把 desk_gap.message 原样告诉用户」, 模型会以为漏了一段。"""
    for fn in (tools.open_project, tools.list_projects):
        doc = fn.__doc__ or ""
        assert "desk_gap" not in doc and "写作台提醒" not in doc, fn.__name__
