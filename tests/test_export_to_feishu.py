"""一句话把稿子导出到飞书: 服务端直接建行, 带稿件 ID(2026-12-02, deskcore/feishuexport.py, docs/deskcore.md §3.45)。

历史教训: 以前的 export_drafts 导出一份带六个 ID 列的表让运营手抄进飞书, 三周零匹配。所以这里钉的是**服务端自己建行**:

  1. 一版一行: 正文列写的就是交付稿里笔记那一格(【标题】/【正文】/ 话题行, tv-sync 拆得回来), 六个 lineage 列的名字是 TV 认的
     那六个(手抄在这里当判据, 不从 exporter 读), ``_exported_at`` 写成飞书日期型的毫秒时间戳;
  2. 表里缺 lineage 列就自动建(只追加, 已有的列不动); 正文列不存在是清楚的错误, 不替人建业务列;
  3. 同一版重复导出不重复建行: 台账记在 batches.params 里, 再导就跳过; 台账丢了还有飞书接口的幂等键兜底;
  4. 只导本项目存过档的版本: 别人的项目照抛, 别的项目的版本查不出来;
  5. 没配置、飞书报错、网络出错都回一个结构化的结果加一句给写手看的话, 不抛; 回包和日志里没有表标识、凭证、稿子正文。
  6. 2026-12-02 复审补的: ``batch_id`` 和 ``version_ids`` 都给时以点名的为准(改稿挂在旧批上); 没有 code 的回包、行数对不上的
     回包不算成功、不记台账; 建行那一步可能已经建进去了的, 说「不确定」、不叫用户手贴; 入参不对的不念给用户; 负责人删了
     台账换一个盐能重导; 异常原文不进日志。
  7. 2026-12-02 复审(二): 建行那一步不确定建进去没有的那一次记成一条悬着的提交; 之后换一组有重叠的再导先不建行, 回一个
     让模型先原样把那一组再导一次的结果; 原样再导成了记录就清掉; 换了目标表、试跑不拦; 记录写不上时照原来的结果回。
  8. 2026-12-02 复审(三): 悬着的那一条里 version id 照送去的先后记, 照它重导时表里这一组行的先后不变; 引导重导的那一句
     要模型把第 ① 步建了哪几篇也转告用户。
  9. 2026-12-02 复审(四): 建行的前一次可能已经发到了、重发拿到的是权限这类明确的错误时, 不确定留着(照「不确定」说、记
     悬着的提交); 说明得了前一次的只有成了和幂等键重复。第一次就拿到明确的错误、读表头 / 取 token 那两步的照旧。
 10. 2026-12-02 复审(五): 悬着的提交还没核过、再导又没成(明确的错误、正文列不在之类)时, 不说「照旧自己贴」, 说先到表里
     看一眼; 建行不确定而重发回的是明确的错误时, 那一句说该找谁, 不说「过一两分钟再导」; code 解不出来的回包同没有 code 的。
 11. 2026-12-07「撰稿人」一格: 表里有这一列文本列、钥匙有备注名, 每行写那个名字, 回包一字不变; 不是文本 / 是正文列 /
     没有名字(含单钥匙模式、本地模式的占位名)时行照建、这一格不写、照实说一句; 幂等键和台账不变, 名字不进日志和回包。
 12. 2026-12-08: 表里没有「撰稿人」这一列、钥匙有名字时照 lineage 列建一列文本列再写(建列失败同 lineage 列, 一行不建),
     回包的 added_columns 里有它、「列已经建好」那一句把它和稿件 ID 列分开说; 没有名字时不建。所以第 1 节起默认的那张表
     (只有正文列)导出后多一列「撰稿人」。

全部是合成的项目、稿子、表标识和凭证; 飞书是一个假的传输层(内存里的一张表), 不联网。
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import urllib.parse
import uuid
from types import SimpleNamespace

import pytest

import exporter
from deskcore import core, delivery, feishu, feishuexport as fx, store, tools as T, tvlink
from tests.fakes import FakeClient

ME = "11111111-1111-1111-1111-111111111111"
OTHER = "99999999-9999-9999-9999-999999999999"
PROJ = "aaaaaaaa-0000-0000-0000-000000000001"
THEIRS = "aaaaaaaa-0000-0000-0000-000000000002"
BATCH = "bbbbbbbb-0000-0000-0000-000000000001"
THEIR_BATCH = "bbbbbbbb-0000-0000-0000-000000000002"
ITEMS = [f"cccccccc-0000-0000-0000-00000000000{k}" for k in (1, 2, 3)]
VERS = [f"dddddddd-0000-0000-0000-00000000000{k}" for k in (1, 2, 3)]
THEIR_ITEM = "cccccccc-0000-0000-0000-000000000009"
THEIR_VER = "dddddddd-0000-0000-0000-000000000009"
NEW_BATCH = "bbbbbbbb-0000-0000-0000-0000000000c9"         # 我的项目里后来新建的一批(一篇新稿)
NEW_ITEM = "cccccccc-0000-0000-0000-0000000000c9"
NEW_VER = "dddddddd-0000-0000-0000-0000000000c9"
REVISED = "dddddddd-0000-0000-0000-0000000000a1"           # 第 1 篇改过重存的那一版(挂在原来那一批上)

# 合成的表标识和凭证(不是任何真的表、真的应用)
APP_TOKEN = "bascnSYNTHETICAPPTOKEN01"
TABLE_ID = "tblSYNTHETICTABLE01"
TABLE_2 = "tblSYNTHETICTABLE02"
APP_ID = "cli_synthetic0001"
APP_SECRET = "synthetic-app-secret-0001"
TENANT = "t-synthetic-tenant-token-0001"
CONTENT = "笔记内容"
TARGET = {"app_token": APP_TOKEN, "table_id": TABLE_ID, "content_column": CONTENT}
SECRETS = (APP_TOKEN, TABLE_ID, APP_SECRET, TENANT)

# ⚠️ 手抄自 truth-vault(docs/11-feishu-table-setup.md「lineage 元数据列」), 同 tests/test_lineage_contract.py: 不要改成
#    exporter.LINEAGE_HEADERS —— 那样就是自己和自己比。
TV_LINEAGE_COLUMNS = ("_source_autowriter_project_id", "_source_autowriter_batch_id", "_source_autowriter_item_id",
                      "_source_autowriter_version_id", "_ai_engine", "_exported_at")

TEMPLATE = {"layout": "table",
            "columns": [{"name": "笔记", "field": "post"}, {"name": "评论", "field": "comments"}],
            "tags": {"content": 2, "fixed": ["示例固定话题"]},
            "comments": {"min": 0, "max": 3, "label_reader": "读者：", "label_author": "作者回复："}}
TITLES = ["示例标题一", "示例标题二", "示例标题三"]
BODIES = ["示例正文一的第一段。\n示例正文一的第二段。", "示例正文二, 只有一段。", "示例正文三的第一段。\n示例正文三的第二段。"]
PARTS = [{"tags": ["话题甲", "话题乙"], "comments": [{"role": "reader", "text": "示例读者评论"}], "direction": "示例方向一"},
         {"tags": ["话题丙", "话题丁"], "comments": []},
         {"tags": ["话题戊", "话题己"]}]
AT = "2026-12-02T08:00:00+00:00"
AT_MS = 1796198400000


# ══════════════════════════════════════════════════════════════════════
# 假的飞书: 内存里的一张多维表格, 只认 deskcore/feishu.py 用到的四个接口
# ══════════════════════════════════════════════════════════════════════

class FakeFeishu:
    def __init__(self, columns: dict | None = None, *, views: list[dict] | None = None):
        self.columns = dict(columns if columns is not None else {CONTENT: feishu.TYPE_TEXT})    # 列名 → 类型码
        self.field_ids: dict[str, str] = {}                 # 可选覆盖某列的 field_id(如测空 field_id)
        self.primary_column: str | None = None              # 可选显式标记 is_primary 的列名; None 时同旧假件(首列即索引列)
        self.views: list[dict] = [json.loads(json.dumps(v)) for v in (views or [])]
        self.view_page_size = 100
        self.patch_payloads: list[tuple[str, dict]] = []
        self.on_after_patch = None                          # 可选钩子 (view_id, view_dict) -> None, 模拟 PATCH 后并发篡改
        self.records: list[dict] = []
        self.tables = {TABLE_ID}                            # 认的表; 幂等键不分表(同一个键换一张表照样被拦)
        self.seen_tokens: set[str] = set()
        self.calls: list[str] = []
        # 步骤名 → 依次要回的东西(用一个弹一个): dict 是业务回包, (状态码, None) 是不是 JSON 的错误页, Exception 照抛,
        # "land_then_raise" 是建成了再断
        self.script: dict[str, list] = {}
        self.page_size = 100

    def n(self, step: str) -> int:
        return self.calls.count(step)

    def send(self, method, url, headers, body, timeout):
        parts = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parts.query))
        payload = json.loads(body) if body else None
        if parts.path.endswith("/auth/v3/tenant_access_token/internal"):
            step = "token"
        elif parts.path.endswith("/fields"):
            step = "fields" if method == "GET" else "create_field"
        elif parts.path.endswith("/views") and method == "GET":
            step = "list_views"
        elif "/views/" in parts.path and method in ("GET", "PATCH"):
            step = "get_view" if method == "GET" else "patch_view"
        elif parts.path.endswith("/records/batch_create"):
            step = "batch_create"
        else:
            raise AssertionError(f"假飞书不认识这个接口: {method} {parts.path}")
        self.calls.append(step)
        assert all(t > 0 for t in timeout), "每个请求都带超时"
        scripted = self.script.get(step) or []
        todo = scripted.pop(0) if scripted else None
        if isinstance(todo, Exception):
            raise todo
        if isinstance(todo, dict):
            return 200, todo
        if isinstance(todo, tuple):
            return todo
        if step == "token":
            if payload != {"app_id": APP_ID, "app_secret": APP_SECRET}:
                return 200, {"code": 10003, "msg": "invalid param"}
            return 200, {"code": 0, "msg": "ok", "tenant_access_token": TENANT, "expire": 7200}
        assert headers.get("Authorization") == f"Bearer {TENANT}", "业务接口要带 token"
        if not any(f"/apps/{APP_TOKEN}/tables/{t}/" in parts.path for t in self.tables):
            return 200, {"code": 1254040, "msg": "BaseTokenNotFound"}
        if step == "fields":
            names = list(self.columns)
            start = int(query.get("page_token") or 0)
            size = min(int(query["page_size"]), self.page_size)
            page = names[start:start + size]
            more = start + size < len(names)
            items = []
            for n in page:
                fid = self.field_ids[n] if n in self.field_ids else f"fld{names.index(n):04d}"
                item = {"field_id": fid, "field_name": n, "type": self.columns[n]}
                if self.primary_column is not None:
                    item["is_primary"] = (n == self.primary_column)
                items.append(item)
            return 200, {"code": 0, "data": {
                "items": items,
                "has_more": more, "page_token": str(start + size) if more else ""}}
        if step == "create_field":
            if payload["field_name"] in self.columns:
                return 200, {"code": 1254014, "msg": "FieldNameDuplicated"}
            self.columns[payload["field_name"]] = payload["type"]
            return 200, {"code": 0, "data": {"field": {"field_id": "fldNEW", "field_name": payload["field_name"]}}}
        if step == "list_views":
            start = int(query.get("page_token") or 0)
            size = min(int(query.get("page_size") or 100), self.view_page_size)
            page = self.views[start:start + size]
            more = start + size < len(self.views)
            items = [{"view_id": v.get("view_id", ""), "view_name": v.get("view_name", ""),
                      "view_type": v.get("view_type", "grid")} for v in page]
            return 200, {"code": 0, "data": {
                "items": items,
                "has_more": more, "page_token": str(start + size) if more else ""}}
        if step in ("get_view", "patch_view"):
            vid = urllib.parse.unquote(parts.path.rsplit("/views/", 1)[1])
            view = next((v for v in self.views if v.get("view_id") == vid), None)
            if view is None:
                return 200, {"code": 1254042, "msg": "ViewIdNotFound"}
            if step == "get_view":
                return 200, {"code": 0, "data": {"view": json.loads(json.dumps(view))}}
            prop = dict((payload or {}).get("property") or {})
            self.patch_payloads.append((vid, json.loads(json.dumps(prop))))
            view["property"] = json.loads(json.dumps(prop))
            if self.on_after_patch is not None:
                self.on_after_patch(vid, view)
            return 200, {"code": 0, "data": {"view": json.loads(json.dumps(view))}}
        token = query.get("client_token") or ""
        assert str(uuid.UUID(token)) == token and uuid.UUID(token).version == 4, "幂等键要是标准 uuidv4"
        if token in self.seen_tokens:
            return 200, {"code": 1255006, "msg": "IdempotentKeyConflict"}
        for rec in payload["records"]:
            for name, value in rec["fields"].items():
                if name not in self.columns:
                    return 200, {"code": 1254045, "msg": "FieldNameNotFound"}
                want = int if self.columns[name] == feishu.TYPE_DATE else str
                if self.columns[name] in (feishu.TYPE_TEXT, feishu.TYPE_DATE) and (
                        not isinstance(value, want) or isinstance(value, bool)):
                    return 200, {"code": 1254060, "msg": "TextFieldConvFail"}
        self.seen_tokens.add(token)
        table = next(t for t in self.tables if f"/tables/{t}/" in parts.path)
        created = []
        for rec in payload["records"]:
            row = {"record_id": f"recFAKE{len(self.records) + 1:04d}", "fields": dict(rec["fields"])}
            self.records.append({**row, "table": table})        # 记下建在哪张表(只在假飞书这边, 不回给调用方)
            created.append(row)
        if todo == "land_then_raise":
            raise TimeoutError(f"read timed out: {url} secret={APP_SECRET}")
        return 200, {"code": 0, "data": {"records": created}}


# ══════════════════════════════════════════════════════════════════════
# 假库: 我的项目一批三篇, 别人的项目一批一篇
# ══════════════════════════════════════════════════════════════════════

def _db(*, template=TEMPLATE, target=TARGET, batch_params=None) -> FakeClient:
    params: dict = {"isolation_terms": ["示例隔离词"]}
    if template is not None:
        params["delivery"] = template
    if target is not None:
        params[fx.TARGET_KEY] = target
    if batch_params is None:
        batch_params = {"source": "deskcore",
                        core.DELIVERY_PARTS_KEY: {"order": list(VERS), "parts": dict(zip(VERS, PARTS))}}
    items, versions = [], []
    for k, (iid, vid) in enumerate(zip(ITEMS, VERS)):
        v = {"id": vid, "item_id": iid, "title": TITLES[k], "body": BODIES[k], "keywords": [], "ai_engine": "deskcore",
             "version_num": 1}
        items.append({"id": iid, "batch_id": BATCH, "best_version_id": vid, "created_at": f"2026-12-01T00:00:0{k}Z",
                      "status": "pending", "versions": [v], "batches": {"project_id": PROJ}})
        versions.append({**v, "items": {"id": iid, "batch_id": BATCH, "batches": {"project_id": PROJ}}})
    theirs = {"id": THEIR_VER, "item_id": THEIR_ITEM, "title": "别人的示例标题", "body": "别人的示例正文。", "keywords": [],
              "ai_engine": "deskcore", "version_num": 1}
    items.append({"id": THEIR_ITEM, "batch_id": THEIR_BATCH, "best_version_id": THEIR_VER,
                  "created_at": "2026-12-01T00:00:09Z", "status": "pending", "versions": [theirs],
                  "batches": {"project_id": THEIRS}})
    versions.append({**theirs, "items": {"id": THEIR_ITEM, "batch_id": THEIR_BATCH, "batches": {"project_id": THEIRS}}})
    return FakeClient(rows={
        "projects": [{"id": PROJ, "name": "示例项目", "brand": "示例品牌", "owner_id": ME,
                      "default_params": json.dumps(params, ensure_ascii=False)},
                     {"id": THEIRS, "name": "别人的项目", "brand": "别的品牌", "owner_id": OTHER,
                      "default_params": json.dumps({fx.TARGET_KEY: TARGET}, ensure_ascii=False)}],
        "batches": [{"id": BATCH, "project_id": PROJ, "params": batch_params, "created_at": "2026-12-01T00:00:00Z"},
                    {"id": THEIR_BATCH, "project_id": THEIRS, "params": {"source": "deskcore"},
                     "created_at": "2026-12-01T00:00:00Z"}],
        "items": items, "versions": versions})


def _add_version(db: FakeClient, k: int, vid: str, title: str, body: str, part: dict | None = None) -> None:
    """第 k 篇改过重存: 往它的 item 上加一版, 指成现在的那一版(同 commit_drafts 带 replaces_version_id)。"""
    item = next(it for it in db.rows["items"] if it["id"] == ITEMS[k])
    v = {"id": vid, "item_id": ITEMS[k], "title": title, "body": body, "keywords": [], "ai_engine": "deskcore",
         "version_num": len(item["versions"]) + 1}
    item["versions"].append(v)
    item["best_version_id"] = vid
    db.rows["versions"].append({**v, "items": {"id": ITEMS[k], "batch_id": BATCH, "batches": {"project_id": PROJ}}})
    if part is not None:
        _batch(db)["params"][core.DELIVERY_PARTS_KEY]["parts"][vid] = part


def _add_new_batch(db: FakeClient) -> None:
    """同一个项目里后来又存了一篇新稿: 新建一批(score_drafts 回包里的 batch_id 指的就是这种新建的批)。"""
    v = {"id": NEW_VER, "item_id": NEW_ITEM, "title": "示例新稿", "body": "示例新稿的正文。", "keywords": [],
         "ai_engine": "deskcore", "version_num": 1}
    db.rows["batches"].append({"id": NEW_BATCH, "project_id": PROJ, "created_at": "2026-12-02T00:00:00Z",
                               "params": {"source": "deskcore", core.DELIVERY_PARTS_KEY: {
                                   "order": [NEW_VER], "parts": {NEW_VER: {"tags": ["话题辛", "话题壬"]}}}}})
    db.rows["items"].append({"id": NEW_ITEM, "batch_id": NEW_BATCH, "best_version_id": NEW_VER,
                             "created_at": "2026-12-02T00:00:01Z", "status": "pending", "versions": [v],
                             "batches": {"project_id": PROJ}})
    db.rows["versions"].append({**v, "items": {"id": NEW_ITEM, "batch_id": NEW_BATCH, "batches": {"project_id": PROJ}}})


def _batch(db: FakeClient, batch_id: str = BATCH) -> dict:
    return next(b for b in db.rows["batches"] if b["id"] == batch_id)


def _ledger(db: FakeClient, table_id: str = TABLE_ID, batch_id: str = BATCH) -> dict:
    """这一批在这张表的台账 ``{version_id: 那一条}``: 直接读存下的形状(``rows`` 底下先按目标表的 8 位代号分), 不借
    feishuexport 自己的读法。"""
    t8 = fx._target8({**TARGET, "table_id": table_id})
    return ((_batch(db, batch_id)["params"].get(fx.LEDGER_KEY) or {}).get("rows") or {}).get(t8) or {}


@pytest.fixture()
def fs(monkeypatch):
    """假飞书接上、凭证配上。每条用例一张新表。"""
    fake = FakeFeishu()
    monkeypatch.setattr(feishu, "send", fake.send)
    monkeypatch.setattr(feishu, "RETRY_PAUSE_SEC", 0)
    monkeypatch.setenv(fx.ENV_APP_ID, APP_ID)
    monkeypatch.setenv(fx.ENV_APP_SECRET, APP_SECRET)
    return fake


def _export(db, **kw):
    kw.setdefault("user_id", ME)
    kw.setdefault("by", "示例写手甲")
    kw.setdefault("at", AT)
    return fx.export_to_feishu(db, kw.pop("project_id", PROJ), **kw)


def _no_secrets(*texts) -> None:
    for text in texts:
        for s in SECRETS:
            assert s not in text, "表标识 / 凭证漏出来了"


def _no_bodies(*texts) -> None:
    for text in texts:
        for body in BODIES:
            assert body.split("\n")[0] not in text, "稿子正文漏出来了"


# ══════════════════════════════════════════════════════════════════════
# 1 · 正常导出
# ══════════════════════════════════════════════════════════════════════

def test_a_batch_becomes_one_row_per_draft_with_the_note_cell_and_the_six_ids(fs, caplog):
    db = _db()
    with caplog.at_level(logging.DEBUG):
        out = _export(db, batch_id=BATCH)
    assert out["ok"] is True and out["status"] == "exported" and out["created"] == 3 and out["skipped"] == 0
    assert "error" not in out
    assert len(fs.records) == 3
    # 笔记那一格: 和交付稿里那一格一字不差(模板拼的标记、话题行、固定话题都在), 不是旧 exporter 的「标题：/正文：」
    tpl = delivery.template_of(db.rows["projects"][0])
    drafts = [{**PARTS[k], "title": TITLES[k], "body": BODIES[k]} for k in range(3)]
    want = [r["post"] for r in delivery.rows(tpl, drafts)[0]]
    assert [r["fields"][CONTENT] for r in fs.records] == want, "顺序同交付稿, 一篇一格"
    assert want[0] == "【标题】示例标题一\n【正文】示例正文一的第一段。\n示例正文一的第二段。\n#话题甲 #话题乙 #示例固定话题"
    assert "标题：" not in want[0] and "示例读者评论" not in want[0], "评论不进笔记那一格"
    assert tvlink.parse_raw(want[0])[0] == "示例标题一", "tv-sync 按这两个标记拆得回标题"
    # 六个 lineage 列: 名字是 TV 认的那六个, 值是这一版的 id
    for k, rec in enumerate(fs.records):
        f = rec["fields"]
        assert set(f) == {CONTENT, *TV_LINEAGE_COLUMNS, fx.WRITER_COLUMN}, "七列, 加上「撰稿人」(第 13 节)"
        assert f["_source_autowriter_project_id"] == PROJ and f["_source_autowriter_batch_id"] == BATCH
        assert f["_source_autowriter_item_id"] == ITEMS[k] and f["_source_autowriter_version_id"] == VERS[k]
        assert f["_ai_engine"] == "deskcore"
        assert f["_exported_at"] == AT_MS and not isinstance(f["_exported_at"], str), "飞书日期型: 毫秒时间戳"
    # 回包: 每篇的行号; 台账: version_id → record_id、时刻、调用者备注名
    assert [r["outcome"] for r in out["rows"]] == ["created"] * 3
    assert [r["record_id"] for r in out["rows"]] == [r["record_id"] for r in fs.records]
    assert [r["version_id"] for r in out["rows"]] == VERS
    ledger = _ledger(db)
    assert set(ledger) == set(VERS)
    assert ledger[VERS[0]] == {"record_id": fs.records[0]["record_id"], "at": AT, "by": "示例写手甲",
                               "target": fx._target8(TARGET)}
    assert "3 篇" in out["message"] and "稿件 ID" in out["message"]
    assert fs.calls == ["token", "fields", "list_views", *["create_field"] * 7, "batch_create"], "六个稿件 ID 列和「撰稿人」"
    # 别的 batch 参数原样(交付用的那一份不能被台账盖掉)
    assert _batch(db)["params"][core.DELIVERY_PARTS_KEY]["order"] == VERS and _batch(db)["params"]["source"] == "deskcore"
    _no_secrets(json.dumps(out, ensure_ascii=False), caplog.text, json.dumps(_batch(db)["params"], ensure_ascii=False))
    _no_bodies(caplog.text)


def test_the_six_column_names_are_the_ones_truth_vault_declares():
    """导出用的列名取 exporter.LINEAGE_COLUMNS; 这里拿手抄的 TV 那六个当判据, 日期型的那一个也在里面。"""
    assert exporter.LINEAGE_HEADERS == TV_LINEAGE_COLUMNS
    assert fx.DATE_COLUMNS == {"_exported_at"} and fx.DATE_COLUMNS < set(TV_LINEAGE_COLUMNS)
    assert fx.VERSION_COLUMN in TV_LINEAGE_COLUMNS


def test_a_project_without_a_template_gets_the_plain_note_cell(fs):
    db = _db(template=None)
    out = _export(db, batch_id=BATCH)
    assert out["status"] == "exported"
    assert fs.records[0]["fields"][CONTENT] == ("【标题】示例标题一\n【正文】示例正文一的第一段。\n示例正文一的第二段。\n"
                                                 "#话题甲 #话题乙")
    drafts = [{**PARTS[k], "title": TITLES[k], "body": BODIES[k]} for k in range(3)]
    assert [r["fields"][CONTENT] for r in fs.records] == [r["post"] for r in delivery.plain_rows(drafts)]


def test_dry_run_reads_the_table_and_writes_nothing(fs):
    db = _db()
    out = _export(db, batch_id=BATCH, dry_run=True)
    assert out["ok"] is True and out["status"] == "dry_run" and out["created"] == 0
    assert out["would_create"] == 3 and out["would_add_columns"] == [*TV_LINEAGE_COLUMNS, fx.WRITER_COLUMN]
    assert [r["outcome"] for r in out["rows"]] == ["would_create"] * 3
    assert fs.calls == ["token", "fields", "list_views"] and fs.records == [] and list(fs.columns) == [CONTENT]
    assert _ledger(db) == {}, "试跑不记台账"
    assert "什么都没变" in out["message"]


# ══════════════════════════════════════════════════════════════════════
# 2 · 按 version_ids 挑篇
# ══════════════════════════════════════════════════════════════════════

def test_picking_by_version_ids_exports_only_those_in_the_order_given(fs):
    db = _db()
    out = _export(db, version_ids=[VERS[2], VERS[0]])
    assert out["status"] == "exported" and out["created"] == 2
    assert [r["fields"]["_source_autowriter_version_id"] for r in fs.records] == [VERS[2], VERS[0]]
    assert set(_ledger(db)) == {VERS[0], VERS[2]}
    # 之后整批导: 只建剩下的那一篇, 另外两篇跳过并说明
    again = _export(db, batch_id=BATCH)
    assert again["status"] == "exported" and again["created"] == 1 and again["skipped"] == 2
    assert len(fs.records) == 3 and fs.records[2]["fields"]["_source_autowriter_version_id"] == VERS[1]
    assert [r["outcome"] for r in again["rows"]] == ["already_exported", "created", "already_exported"]
    assert "另有 2 篇之前导出过" in again["message"]


def test_batch_and_version_ids_together_go_by_the_named_versions(fs):
    db = _db()
    out = _export(db, batch_id=BATCH, version_ids=[VERS[1], THEIR_VER])
    assert out["created"] == 1 and out["missing_version_ids"] == [THEIR_VER]
    assert [r["fields"]["_source_autowriter_version_id"] for r in fs.records] == [VERS[1]]


def test_named_versions_in_another_batch_of_the_same_project_are_exported_not_reported_missing(fs):
    """score_drafts 的回包: ``batch_id`` 只是这次新建的那一批, ``version_ids`` 里还有挂在旧批上的改稿。模型把两样都传过来时,
    改稿那一篇不能被当成「没找到(不属于这个项目, 或者还没存档)」丢掉(2026-12-02 复审)。"""
    db = _db()
    _add_version(db, 0, REVISED, "示例标题一(改)", "示例正文一改过之后的样子。", {"tags": ["话题甲", "话题庚"]})
    _add_new_batch(db)
    out = _export(db, batch_id=NEW_BATCH, version_ids=[REVISED, NEW_VER, THEIR_VER])
    assert out["status"] == "exported" and out["created"] == 2
    assert out["missing_version_ids"] == [THEIR_VER], "只有真不在这个项目里的才算没找到"
    assert [(r["fields"]["_source_autowriter_version_id"], r["fields"]["_source_autowriter_batch_id"])
            for r in fs.records] == [(REVISED, BATCH), (NEW_VER, NEW_BATCH)], "各自的行写各自所在的那一批"
    assert set(_ledger(db)) == {REVISED} and set(_ledger(db, batch_id=NEW_BATCH)) == {NEW_VER}
    assert "两个都给时以 version_ids 为准" in T.export_to_feishu.__doc__


def test_exporting_an_older_version_after_the_newer_one_does_not_ask_to_delete_the_newer_row(fs):
    """先导了改稿后的新版, 再点名导旧版: 表里那一行是新版, 回包只说「不是最新的一版」, 不叫用户「把旧的那一行删掉」。"""
    db = _db()
    _add_version(db, 0, REVISED, "示例标题一(改)", "示例正文一改过之后的样子。", {"tags": ["话题甲", "话题庚"]})
    assert _export(db, version_ids=[REVISED])["created"] == 1
    old = _export(db, version_ids=[VERS[0]])
    assert old["created"] == 1 and old["rows"][0]["superseded"] is True
    assert "earlier_version_exported" not in old["rows"][0]
    assert "不是最新的一版" in old["message"] and "旧的那一行" not in old["message"]


def test_a_revised_draft_exports_its_current_version_and_says_the_old_row_is_still_there(fs):
    db = _db()
    _export(db, version_ids=[VERS[0]])
    new = REVISED
    _add_version(db, 0, new, "示例标题一(改)", "示例正文一改过之后的样子。", {"tags": ["话题甲", "话题庚"]})
    out = _export(db, batch_id=BATCH)                       # 整批导: 每篇现在的那一版
    assert out["created"] == 3 and out["skipped"] == 0
    row = next(r for r in out["rows"] if r["version_id"] == new)
    assert row["earlier_version_exported"] is True and "旧的那一行" in out["message"]
    assert len(fs.records) == 4, "旧的那一行写作台不改不删"
    assert fs.records[1]["fields"][CONTENT].startswith("【标题】示例标题一(改)\n【正文】示例正文一改过之后的样子。")
    # 点名旧版: 照点名的导(台账里有, 跳过), 回包里标出不是最新的一版
    old = _export(db, version_ids=[VERS[0]])
    assert old["status"] == "nothing_new" and old["rows"][0]["superseded"] is True


# ══════════════════════════════════════════════════════════════════════
# 3 · 没配置: 说清找负责人, 别的照常
# ══════════════════════════════════════════════════════════════════════

def test_without_credentials_it_says_not_configured_and_calls_nothing(fs, monkeypatch, caplog):
    monkeypatch.delenv(fx.ENV_APP_SECRET)
    db = _db()
    with caplog.at_level(logging.WARNING):
        out = _export(db, batch_id=BATCH)
    assert out["ok"] is False and out["status"] == out["error"] == "not_configured" and out["created"] == 0
    assert "负责人" in out["message"] and fs.calls == []
    assert "DESKCORE" not in json.dumps(out, ensure_ascii=False), "环境变量名不念给写手"
    assert fx.ENV_APP_SECRET in caplog.text, "怎么补进了日志"
    assert _ledger(db) == {}


def test_a_project_without_a_target_is_told_to_ask_the_owner(fs):
    out = _export(_db(target=None), batch_id=BATCH)
    assert out["ok"] is False and out["status"] == "no_target" and "负责人" in out["message"]
    assert "示例项目" in out["message"] and fs.calls == []


def test_a_broken_target_is_refused_without_calling_feishu(fs, caplog):
    with caplog.at_level(logging.WARNING):
        out = _export(_db(target={"app_token": "../" + APP_TOKEN, "table_id": TABLE_ID, "content_column": CONTENT}),
                      batch_id=BATCH)
    assert out["status"] == "target_broken" and fs.calls == []
    _no_secrets(json.dumps(out, ensure_ascii=False))


# ══════════════════════════════════════════════════════════════════════
# 4 · 正文列不存在 / 列的类型不对: 清楚的错误, 不替人建业务列
# ══════════════════════════════════════════════════════════════════════

def test_a_missing_content_column_is_a_clear_error_and_nothing_is_created(fs):
    fs.columns = {"别的业务列": feishu.TYPE_TEXT}
    db = _db()
    out = _export(db, batch_id=BATCH)
    assert out["ok"] is False and out["status"] == "content_column_missing"
    assert f"「{CONTENT}」" in out["message"] and "负责人" in out["message"]
    assert fs.calls == ["token", "fields"], "不建正文列, 也不先把 lineage 列建上"
    assert list(fs.columns) == ["别的业务列"] and fs.records == [] and _ledger(db) == {}


def test_a_content_column_that_is_not_text_is_refused(fs):
    fs.columns = {CONTENT: 3}                               # 单选
    out = _export(_db(), batch_id=BATCH)
    assert out["status"] == "content_column_not_text" and fs.records == [] and fs.n("create_field") == 0


def test_an_id_column_of_the_wrong_type_is_refused_and_never_changed(fs):
    fs.columns = {CONTENT: feishu.TYPE_TEXT, "_source_autowriter_version_id": 2}     # 数字
    out = _export(_db(), batch_id=BATCH)
    assert out["status"] == "lineage_column_not_text" and "_source_autowriter_version_id" in out["message"]
    assert fs.columns["_source_autowriter_version_id"] == 2 and fs.records == [] and fs.n("create_field") == 0


# ══════════════════════════════════════════════════════════════════════
# 5 · 自动建 lineage 列: 只追加
# ══════════════════════════════════════════════════════════════════════

def test_missing_id_columns_are_added_and_existing_columns_are_left_alone(fs):
    fs.columns = {"状态": 3, CONTENT: feishu.TYPE_TEXT, "_ai_engine": feishu.TYPE_TEXT}
    fs.page_size = 2                                        # 表头分两页回: 翻页拉全, 不把第二页的列当成缺的
    out = _export(_db(), batch_id=BATCH)
    assert out["status"] == "exported"
    assert out["added_columns"] == [*(c for c in TV_LINEAGE_COLUMNS if c != "_ai_engine"), fx.WRITER_COLUMN]
    assert fs.columns == {"状态": 3, CONTENT: feishu.TYPE_TEXT, "_ai_engine": feishu.TYPE_TEXT,
                          "_source_autowriter_project_id": feishu.TYPE_TEXT,
                          "_source_autowriter_batch_id": feishu.TYPE_TEXT,
                          "_source_autowriter_item_id": feishu.TYPE_TEXT,
                          "_source_autowriter_version_id": feishu.TYPE_TEXT,
                          "_exported_at": feishu.TYPE_DATE, fx.WRITER_COLUMN: feishu.TYPE_TEXT}
    assert fs.n("create_field") == 6 and fs.n("fields") == 2
    assert all("状态" not in r["fields"] for r in fs.records), "不写状态这些单选列"
    assert "稿件 ID 列" in out["message"]
    # 第二次导(别的版本): 列都在了, 不再建
    db2 = _db()
    again = _export(db2, version_ids=[VERS[0]])
    assert again["status"] == "exported" and "added_columns" not in again and fs.n("create_field") == 6


def test_an_exported_at_column_someone_made_as_text_gets_the_iso_string(fs):
    fs.columns = {CONTENT: feishu.TYPE_TEXT, "_exported_at": feishu.TYPE_TEXT}
    out = _export(_db(), version_ids=[VERS[0]])
    assert out["status"] == "exported" and fs.records[0]["fields"]["_exported_at"] == AT
    assert fs.columns["_exported_at"] == feishu.TYPE_TEXT, "已有的列不改类型"


# ══════════════════════════════════════════════════════════════════════
# 6 · 重复导出不重复建行: 台账 + 幂等键
# ══════════════════════════════════════════════════════════════════════

def test_exporting_the_same_versions_again_creates_nothing_and_says_so(fs):
    db = _db()
    first = _export(db, batch_id=BATCH)
    again = _export(db, batch_id=BATCH, at="2026-12-03T08:00:00+00:00")
    assert again["ok"] is True and again["status"] == "nothing_new" and again["created"] == 0 and again["skipped"] == 3
    assert len(fs.records) == 3 and fs.n("batch_create") == 1, "第二次连飞书都不用找"
    assert [r["outcome"] for r in again["rows"]] == ["already_exported"] * 3
    assert [r["record_id"] for r in again["rows"]] == [r["record_id"] for r in first["rows"]]
    assert all(r["exported_at"] == AT for r in again["rows"])
    assert "之前都导进" in again["message"] and "2026-12-02" in again["message"]
    assert _ledger(db)[VERS[0]]["at"] == AT, "台账里是第一次导出的时刻"


def test_when_the_ledger_is_lost_the_idempotency_key_stops_a_second_set_of_rows(fs):
    db = _db()
    _export(db, batch_id=BATCH)
    _batch(db)["params"].pop(fx.LEDGER_KEY)                 # 台账没了(比如那次没记上)
    again = _export(db, batch_id=BATCH)
    assert again["ok"] is True and again["status"] == "already_submitted" and again["created"] == 0
    assert len(fs.records) == 3, "飞书按幂等键认出同一批, 没有重复建行"
    assert [r["outcome"] for r in again["rows"]] == ["already_submitted"] * 3
    assert _ledger(db)[VERS[0]]["record_id"] is None and _ledger(db)[VERS[0]]["via"] == "client_token"
    third = _export(db, batch_id=BATCH)
    assert third["status"] == "nothing_new" and fs.n("batch_create") == 2


def test_a_reply_lost_after_the_rows_landed_does_not_create_them_twice(fs, caplog):
    """请求发出去了、行也建了, 回答没回来: 客户端带同一个幂等键再发一次, 飞书认出来, 不多建。"""
    fs.script["batch_create"] = ["land_then_raise"]
    db = _db()
    with caplog.at_level(logging.DEBUG):
        out = _export(db, batch_id=BATCH)
    assert out["ok"] is True and out["status"] == "already_submitted"
    assert len(fs.records) == 3 and fs.n("batch_create") == 2
    assert set(_ledger(db)) == set(VERS)
    _no_secrets(json.dumps(out, ensure_ascii=False), caplog.text)


def test_the_idempotency_key_is_the_same_for_the_same_versions_and_a_standard_uuid4():
    a = feishu.idempotency_key("deskcore-export:abcd1234:" + ",".join(sorted(VERS)))
    assert a == feishu.idempotency_key("deskcore-export:abcd1234:" + ",".join(sorted(VERS)))
    assert a != feishu.idempotency_key("deskcore-export:abcd1234:" + VERS[0])
    assert uuid.UUID(a).version == 4 and str(uuid.UUID(a)) == a


def test_changing_the_target_table_lets_a_version_be_exported_into_the_new_one(fs):
    db = _db()
    _export(db, version_ids=[VERS[0]])
    params = json.loads(db.rows["projects"][0]["default_params"])
    params[fx.TARGET_KEY] = {**TARGET, "table_id": TABLE_2}
    db.rows["projects"][0]["default_params"] = json.dumps(params, ensure_ascii=False)
    out = _export(db, version_ids=[VERS[0]])
    # 假飞书还不认第二张表: 新表查不到 → 结构化的错误; 它没有被台账当成「导出过」跳过
    assert out["status"] == "feishu_error" and out["feishu_kind"] == feishu.KIND_NOT_FOUND
    # 认了第二张表: 同一版导得进去 —— 幂等键里有目标表的代号, 不然假飞书会按第一次的键回「提交过」
    fs.tables.add(TABLE_2)
    out = _export(db, version_ids=[VERS[0]])
    assert out["status"] == "exported" and out["created"] == 1 and len(fs.records) == 2
    assert len(fs.seen_tokens) == 2, "两张表两次的幂等键不同"
    assert _ledger(db, TABLE_2)[VERS[0]]["target"] == fx._target8(params[fx.TARGET_KEY]) != fx._target8(TARGET)
    assert _ledger(db)[VERS[0]]["target"] == fx._target8(TARGET), "原来那张表的那一条还在, 没被新表的盖掉"


def _retarget(db: FakeClient, table_id: str) -> None:
    """负责人把这个项目的导出目标换成同一个多维表格里的另一张表(同 export-target --set)。"""
    params = json.loads(db.rows["projects"][0]["default_params"])
    params[fx.TARGET_KEY] = {**TARGET, "table_id": table_id}
    db.rows["projects"][0]["default_params"] = json.dumps(params, ensure_ascii=False)


def _in_table(fs: FakeFeishu, table_id: str) -> list[str]:
    """假飞书里这张表的行各是哪一版(照建的先后)。"""
    return [r["fields"]["_source_autowriter_version_id"] for r in fs.records if r["table"] == table_id]


def test_switching_to_another_table_and_back_does_not_create_a_row_twice_in_the_first_one(fs):
    """Codex 复审(P2): 台账原来一版只记一条(带目标表代号)。换了目标表再导, 这一版在原来那张表的那一条被新表的盖掉; 换回
    原来那张表就认不出导过 —— 第 1、2 篇导进表 A, 第 2 篇导进表 B, 再把第 2、3 篇导进 A, 第 2 篇在 A 里又建一行(这一组和
    最初那一组不同, 幂等键也挡不住)。现在按「目标表 + 版本」分开记, 一张表一份, 判断导过没有只看这次的目标表。"""
    db = _db()
    fs.tables.add(TABLE_2)
    first = _export(db, version_ids=[VERS[0], VERS[1]])
    assert first["status"] == "exported" and first["created"] == 2
    _retarget(db, TABLE_2)
    in_b = _export(db, version_ids=[VERS[1]])
    assert in_b["status"] == "exported" and in_b["created"] == 1, "换到 B: 在 A 里导过的照样导得进 B"
    _retarget(db, TABLE_ID)
    back = _export(db, version_ids=[VERS[1], VERS[2]])
    assert _in_table(fs, TABLE_ID) == [VERS[0], VERS[1], VERS[2]] and _in_table(fs, TABLE_2) == [VERS[1]]
    assert back["status"] == "exported" and back["created"] == 1 and back["skipped"] == 1
    assert [r["outcome"] for r in back["rows"]] == ["already_exported", "created"]
    assert back["rows"][0]["record_id"] == first["rows"][1]["record_id"], "报的是 A 里的那一行, 不是 B 里的"
    # 同一版在两张表各一条, 互不覆盖
    a, b = _ledger(db), _ledger(db, TABLE_2)
    assert set(a) == set(VERS) and set(b) == {VERS[1]}
    assert a[VERS[1]]["record_id"] == first["rows"][1]["record_id"]
    assert b[VERS[1]]["record_id"] == in_b["rows"][0]["record_id"] != a[VERS[1]]["record_id"]
    assert a[VERS[1]]["target"] == fx._target8(TARGET) != b[VERS[1]]["target"]
    # 再换到 B: 只看 B 的那一份 —— 第 2 篇跳过, 第 1、3 篇照常建; 再导一次什么都不建
    _retarget(db, TABLE_2)
    again = _export(db, batch_id=BATCH)
    assert again["status"] == "exported" and again["created"] == 2 and again["skipped"] == 1
    assert _in_table(fs, TABLE_2) == [VERS[1], VERS[0], VERS[2]] and len(_in_table(fs, TABLE_ID)) == 3
    assert _export(db, batch_id=BATCH)["status"] == "nothing_new" and len(fs.records) == 6
    assert set(_ledger(db)) == set(_ledger(db, TABLE_2)) == set(VERS)


def test_an_earlier_version_counts_only_if_it_went_into_the_table_exported_to_now(fs):
    """「这一篇的上一版之前导出过, 请把旧的那一行删掉」只看这次的目标表: 上一版导进的是另一张表时, 这张表里没有旧的那一行。"""
    db = _db()
    fs.tables.add(TABLE_2)
    _retarget(db, TABLE_2)
    assert _export(db, version_ids=[VERS[0]])["created"] == 1                  # 第 1 篇的原版导进 B
    _add_version(db, 0, REVISED, "示例标题一(改)", "示例正文一改过之后的样子。", {"tags": ["话题甲", "话题庚"]})
    _retarget(db, TABLE_ID)
    in_a = _export(db, version_ids=[REVISED])
    assert in_a["created"] == 1 and "earlier_version_exported" not in in_a["rows"][0]
    assert "旧的那一行" not in in_a["message"]
    _retarget(db, TABLE_2)
    in_b = _export(db, version_ids=[REVISED])
    assert in_b["created"] == 1 and in_b["rows"][0]["earlier_version_exported"] is True
    assert "旧的那一行" in in_b["message"]


def test_a_ledger_in_the_earlier_one_entry_per_version_shape_is_still_read(fs):
    """本分支早先的写法 ``rows: {version_id: {…, "target": 代号}}``(还没上线, 生产库里没有; 防御性地认): 照它记的代号算
    那张表的; 读不懂的条目当没有。记台账时整份改写成按表分开的形状, 别的表的那几条原样留着。"""
    db = _db()
    a8, b8 = fx._target8(TARGET), fx._target8({**TARGET, "table_id": TABLE_2})
    old_a = {"record_id": "recOLD0001", "at": AT, "by": "示例写手甲", "target": a8}
    old_b = {"record_id": "recOLD0002", "at": AT, "by": "示例写手甲", "target": b8, "via": "client_token"}
    _batch(db)["params"][fx.LEDGER_KEY] = {"rows": {VERS[0]: old_a, VERS[1]: old_b, VERS[2]: "读不懂的一条"},
                                           "salt": "redo-0"}
    out = _export(db, batch_id=BATCH)
    assert out["status"] == "exported" and out["created"] == 2 and out["skipped"] == 1
    assert [r["outcome"] for r in out["rows"]] == ["already_exported", "created", "created"]
    assert out["rows"][0]["record_id"] == "recOLD0001" and out["rows"][0]["exported_at"] == AT
    assert _in_table(fs, TABLE_ID) == [VERS[1], VERS[2]]
    rows = _batch(db)["params"][fx.LEDGER_KEY]["rows"]
    assert set(rows) == {a8, b8}, "改写成按表分开的形状; 读不懂的那一条不留"
    assert _ledger(db)[VERS[0]] == old_a and set(_ledger(db)) == set(VERS)
    assert _ledger(db, TABLE_2) == {VERS[1]: old_b}, "B 的那一条原样留着"
    assert _batch(db)["params"][fx.LEDGER_KEY]["salt"] == "redo-0"
    # 换到 B: 早先记在 B 的那一篇跳过, 别的照常建
    fs.tables.add(TABLE_2)
    _retarget(db, TABLE_2)
    in_b = _export(db, batch_id=BATCH)
    assert in_b["created"] == 2 and [r["outcome"] for r in in_b["rows"]] == ["created", "already_exported", "created"]
    assert _in_table(fs, TABLE_2) == [VERS[0], VERS[2]]


def test_after_the_owner_clears_the_ledger_a_new_salt_lets_the_same_versions_be_exported_again(fs):
    """docs「已知限制」里负责人的补救: 表里那几行没了(被误删, 或者飞书把一次没成的请求也算进了幂等键)。只删台账不够 ——
    同一组版本算出的还是原来那个键; 同一处换一个盐才是一次新的提交(2026-12-02 复审)。"""
    db = _db()
    _export(db, batch_id=BATCH)
    fs.records.clear()
    _batch(db)["params"][fx.LEDGER_KEY] = {"rows": {}}
    again = _export(db, batch_id=BATCH)
    assert again["status"] == "already_submitted" and fs.records == [], "只删台账: 飞书照旧说提交过"
    _batch(db)["params"][fx.LEDGER_KEY] = {"rows": {}, "salt": " redo-1 "}
    redo = _export(db, batch_id=BATCH)
    assert redo["status"] == "exported" and redo["created"] == 3 and len(fs.records) == 3
    assert set(_ledger(db)) == set(VERS) and _ledger(db)[VERS[0]]["record_id"] == fs.records[0]["record_id"]
    assert _batch(db)["params"][fx.LEDGER_KEY]["salt"] == " redo-1 ", "记台账不把盐抹掉"
    assert _export(db, batch_id=BATCH)["status"] == "nothing_new"


def test_two_exports_of_overlapping_versions_at_once_do_not_create_a_row_twice(fs, monkeypatch):
    """一个项目的导出在进程里排队, 排到了再读台账。不排队的话两边各读到空台账, 重叠的那一篇各建一行(两组版本不同, 幂等键
    也不同, 飞书拦不住)。第一个调用停在建行那一步等第二个: 排着队的第二个进不来, 等满就接着走。"""
    db = _db()
    in_create, second_done = threading.Event(), threading.Event()
    real = fs.send

    def send(method, url, headers, body, timeout):
        if "/records/batch_create" in url and not in_create.is_set():
            in_create.set()
            second_done.wait(0.4)
        return real(method, url, headers, body, timeout)
    monkeypatch.setattr(feishu, "send", send)
    outs: dict = {}

    def second():
        outs["b"] = _export(db, version_ids=[VERS[1], VERS[2]])
        second_done.set()
    a = threading.Thread(target=lambda: outs.update(a=_export(db, version_ids=[VERS[0], VERS[1]])))
    b = threading.Thread(target=second)
    a.start()
    assert in_create.wait(10)
    b.start()
    a.join(10)
    b.join(10)
    assert outs["a"]["created"] == 2 and outs["b"]["created"] == 1 and outs["b"]["skipped"] == 1
    assert sorted(r["fields"]["_source_autowriter_version_id"] for r in fs.records) == sorted(VERS), "重叠的那一篇只有一行"
    assert set(_ledger(db)) == set(VERS)


def test_the_ledger_is_written_under_the_project_write_lock(fs, monkeypatch):
    """存档那条路(改稿重存记话题 / 评论)也是读、并、写 batches.params: 不排同一个队会互相盖掉。"""
    db = _db()
    held: list[str] = []
    real_lock, real_merge = core._project_write_lock, store.merge_batch_params

    @contextlib.contextmanager
    def lock(client, project_id, holder):
        with real_lock(client, project_id, holder) as got:
            held.append(str(project_id))
            try:
                yield got
            finally:
                held.pop()

    def merge(*a, **k):
        assert held == [PROJ], "写台账时没拿着项目写锁"
        return real_merge(*a, **k)
    monkeypatch.setattr(core, "_project_write_lock", lock)
    monkeypatch.setattr(store, "merge_batch_params", merge)
    out = _export(db, batch_id=BATCH)
    assert out["status"] == "exported" and "ledger_warning" not in out and set(_ledger(db)) == set(VERS)


def test_rows_created_but_ledger_not_recorded_is_said_out_loud(fs, monkeypatch, caplog):
    db = _db()

    def boom(*_a, **_k):
        # PostgREST 的报错原文里就是整行(batches.params 里有话题和评论): 只记类型, 原文不进日志(§2.2.1 X1a)
        raise RuntimeError(f"db down while writing {APP_TOKEN}: Failing row contains ({BODIES[0]})")
    monkeypatch.setattr(store, "merge_batch_params", boom)
    with caplog.at_level(logging.DEBUG):
        out = _export(db, batch_id=BATCH)
    assert out["ok"] is True and out["created"] == 3 and len(fs.records) == 3
    assert out["ledger_warning"] and "不要对这几篇再说一次导出" in out["message"]
    assert "台账没记上" in caplog.text and "RuntimeError" in caplog.text
    assert "Failing row" not in caplog.text
    _no_secrets(caplog.text)
    _no_bodies(caplog.text)


# ══════════════════════════════════════════════════════════════════════
# 6b · 悬着的提交: 回答丢了之后换一组有重叠的再导, 不重复建行(2026-12-02 复审(二))
# ══════════════════════════════════════════════════════════════════════

def _pending(db: FakeClient, batch_id: str = BATCH) -> list:
    return (_batch(db, batch_id)["params"].get(fx.LEDGER_KEY) or {}).get(fx.PENDING_KEY) or []


def _lose_the_reply(fs: FakeFeishu) -> None:
    """建行的请求发出去了、行也建了, 回答没回来; 重发的那一次也没拿到回答(这次调用里的重试用完了)。"""
    fs.script["batch_create"] = ["land_then_raise", TimeoutError("read timed out")]


def _held(versions: list[str], target: dict = TARGET, at: str = AT) -> dict:
    """悬着的那一条: version id 照那一次送去的先后记(不排序 —— 照它重导时表里这一组行的先后才和原来一样)。"""
    return {"versions": list(versions), "target": fx._target8(target), "at": at}


def test_after_a_lost_reply_an_overlapping_set_creates_no_row_and_the_two_guided_steps_both_succeed(fs, caplog):
    """第 1、2 篇建进去了、回答丢了, 台账没记。幂等键只认同一组: 接着导第 2、3 篇算出的是另一个键, 原来第 2 篇会被再建一行。
    现在那一次记成一条悬着的提交: 有重叠又不是同一组的先不建行, 让模型先原样把那一组再导一次, 成了再导这次的。"""
    db = _db()
    _lose_the_reply(fs)
    first = _export(db, version_ids=[VERS[0], VERS[1]])
    assert first["status"] == "feishu_error" and "不确定这几篇建进去没有" in first["message"]
    assert first["next_step"] == fx.RETRY_NEXT_STEP, "不确定的那一次回的还是原来的结果"
    assert len(fs.records) == 2 and _ledger(db) == {}
    assert _pending(db) == [_held(VERS[:2])], "整组 version id、目标表代号、时刻"
    calls = len(fs.calls)
    with caplog.at_level(logging.DEBUG):
        out = _export(db, version_ids=[VERS[1], VERS[2]])
    assert out["ok"] is False and out["status"] == out["error"] == "pending_first" and out["created"] == 0
    assert out["retry_version_ids"] == VERS[:2] and out["next_step"] == fx.PENDING_NEXT_STEP
    assert "2 篇不确定导进飞书没有" in out["message"] and "核一遍" in out["message"]
    assert len(fs.calls) == calls and len(fs.records) == 2, "这一次不找飞书, 一行不建"
    assert _pending(db) == [_held(VERS[:2])] and _ledger(db) == {}
    _no_secrets(json.dumps(out, ensure_ascii=False), caplog.text, json.dumps(_batch(db)["params"], ensure_ascii=False))
    _no_bodies(caplog.text)
    # 照 next_step 的第 ① 步: 原样把那一组再导一次 —— 飞书按幂等键认出来, 台账记上, 悬着的那一条清掉
    step1 = _export(db, version_ids=out["retry_version_ids"])
    assert step1["ok"] is True and step1["status"] == "already_submitted" and len(fs.records) == 2
    assert set(_ledger(db)) == set(VERS[:2]) and fx.PENDING_KEY not in _batch(db)["params"][fx.LEDGER_KEY]
    # 第 ② 步: 用户这次要的 —— 重叠的那一篇跳过, 只建新的那一篇
    step2 = _export(db, version_ids=[VERS[1], VERS[2]])
    assert step2["status"] == "exported" and step2["created"] == 1 and step2["skipped"] == 1
    assert sorted(r["fields"]["_source_autowriter_version_id"] for r in fs.records) == sorted(VERS), "每一版只有一行"
    assert _batch(db)["params"][core.DELIVERY_PARTS_KEY]["order"] == VERS, "别的 batch 参数原样"


def test_retrying_the_same_set_goes_through_and_clears_the_record_whether_or_not_the_rows_had_landed(fs):
    db = _db()
    fs.script["batch_create"] = [(502, None), (502, None)]  # 网关的错误页: 不确定, 其实一行都没建进去
    assert _export(db, version_ids=[VERS[0], VERS[1]])["status"] == "feishu_error"
    assert fs.records == [] and _pending(db) == [_held(VERS[:2])]
    again = _export(db, version_ids=[VERS[1], VERS[0]])     # 同一组(先后不同也是同一组): 照常提交, 这次真建了
    assert again["status"] == "exported" and again["created"] == 2 and len(fs.records) == 2
    assert _pending(db) == [] and set(_ledger(db)) == set(VERS[:2])
    # 行数对不上的那种不确定也记; 原样再导还是不确定的, 记录还是一条(换成这一次的时刻), 不越记越多
    fs.script["batch_create"] = [{"code": 0, "data": {"records": []}}]
    assert _export(db, version_ids=[VERS[2]])["status"] == "feishu_error"
    assert _pending(db) == [_held([VERS[2]])]
    fs.script["batch_create"] = [(502, None), (502, None)]
    later = "2026-12-02T09:00:00+00:00"
    assert _export(db, version_ids=[VERS[2]], at=later)["status"] == "feishu_error"
    assert _pending(db) == [_held([VERS[2]], at=later)]
    assert _export(db, batch_id=BATCH)["status"] == "exported", "整批导: 要建的只剩这一篇, 和悬着的那一组相同"
    assert _pending(db) == [] and len(fs.records) == 3 and set(_ledger(db)) == set(VERS)


def test_reexporting_by_retry_version_ids_keeps_the_rows_in_the_order_they_were_first_sent(fs):
    """点名第 3、1 篇, 回答丢了而且其实一行都没建进去: 照 ``retry_version_ids`` 重导的那一步才把这一组真的建出来。那一条里的
    version id 要照送去的先后记 —— 线上的 version id 是随机的, 排过序再存, 表里这一组行的先后就不是写手点名的先后了。"""
    db = _db()
    fs.script["batch_create"] = [(502, None), (502, None)]  # 网关的错误页: 不确定, 其实一行都没建进去
    first = _export(db, version_ids=[VERS[2], VERS[0]])
    assert first["status"] == "feishu_error" and fs.records == []
    assert _pending(db) == [_held([VERS[2], VERS[0]])], "照送去的先后记, 不排序"
    held = _export(db, version_ids=[VERS[0], VERS[1]])      # 换一组(和那一组有重叠): 被拦, 一行不建
    assert held["status"] == "pending_first" and fs.records == []
    assert held["retry_version_ids"] == [VERS[2], VERS[0]]
    step1 = _export(db, version_ids=held["retry_version_ids"])
    assert step1["status"] == "exported" and step1["created"] == 2 and _pending(db) == []
    assert [r["fields"]["_source_autowriter_version_id"] for r in fs.records] == [VERS[2], VERS[0]], "先后仍是第 3、1 篇"
    step2 = _export(db, version_ids=[VERS[0], VERS[1]])
    assert step2["status"] == "exported" and step2["created"] == 1 and step2["skipped"] == 1
    assert [r["fields"]["_source_autowriter_version_id"] for r in fs.records] == [VERS[2], VERS[0], VERS[1]]


def test_a_dry_run_is_not_held_back_by_a_pending_submission_and_does_not_clear_it(fs):
    db = _db()
    _lose_the_reply(fs)
    _export(db, version_ids=[VERS[0], VERS[1]])
    out = _export(db, batch_id=BATCH, dry_run=True)
    assert out["ok"] is True and out["status"] == "dry_run" and out["would_create"] == 3
    assert _pending(db) == [_held(VERS[:2])] and len(fs.records) == 2 and fs.n("batch_create") == 2
    held = _export(db, batch_id=BATCH)                      # 真导整批: 比悬着的那一组多一篇, 也算有重叠又不相同
    assert held["status"] == "pending_first" and held["retry_version_ids"] == VERS[:2] and len(fs.records) == 2


def test_a_pending_submission_for_another_table_does_not_hold_the_export_back(fs):
    db = _db()
    _lose_the_reply(fs)
    _export(db, version_ids=[VERS[0], VERS[1]])
    params = json.loads(db.rows["projects"][0]["default_params"])
    params[fx.TARGET_KEY] = {**TARGET, "table_id": TABLE_2}
    db.rows["projects"][0]["default_params"] = json.dumps(params, ensure_ascii=False)
    fs.tables.add(TABLE_2)
    out = _export(db, version_ids=[VERS[1], VERS[2]])       # 换了目标表: 那一条说的是原来那张表, 不拦
    assert out["status"] == "exported" and out["created"] == 2
    assert _pending(db) == [_held(VERS[:2])], "原来那张表的那一条没核过, 留着"
    params[fx.TARGET_KEY] = TARGET                          # 换回原来那张表: 照样拦
    db.rows["projects"][0]["default_params"] = json.dumps(params, ensure_ascii=False)
    held = _export(db, version_ids=[VERS[1], VERS[2]])
    assert held["status"] == "pending_first" and held["retry_version_ids"] == VERS[:2]
    # 照引导两步做完(台账按表分开记之后): 原来那张表每一版一行, B 的那一份原样
    step1 = _export(db, version_ids=held["retry_version_ids"])
    assert step1["status"] == "already_submitted" and _pending(db) == []
    step2 = _export(db, version_ids=[VERS[1], VERS[2]])
    assert step2["status"] == "exported" and step2["created"] == 1 and step2["skipped"] == 1
    assert _in_table(fs, TABLE_ID) == VERS and _in_table(fs, TABLE_2) == [VERS[1], VERS[2]]
    assert set(_ledger(db)) == set(VERS) and set(_ledger(db, TABLE_2)) == {VERS[1], VERS[2]}


def test_a_pending_record_whose_versions_are_already_in_the_ledger_does_not_hold_anything_back(fs):
    """那几版台账里已经记成导出过(比如清记录那一步没写上): 悬着的记录不再拦; 形状不对的记录不认。"""
    db = _db()
    assert _export(db, version_ids=[VERS[0], VERS[1]])["status"] == "exported"
    _batch(db)["params"][fx.LEDGER_KEY][fx.PENDING_KEY] = [_held(VERS[:2]), "不是一条记录", {"versions": "x", "target": 1}]
    out = _export(db, version_ids=[VERS[1], VERS[2]])
    assert out["status"] == "exported" and out["created"] == 1 and out["skipped"] == 1 and len(fs.records) == 3
    # 那一组只记上了一半(一篇在台账里、一篇不在): 点名不在的那一篇先被引去核整组, 照 retry_version_ids 再导就过得去,
    # 不会一直被拦
    db2 = _db()
    assert _export(db2, version_ids=[VERS[0]])["status"] == "exported"
    _batch(db2)["params"][fx.LEDGER_KEY][fx.PENDING_KEY] = [_held(VERS[:2])]
    held = _export(db2, version_ids=[VERS[1]])
    assert held["status"] == "pending_first" and held["retry_version_ids"] == VERS[:2]
    through = _export(db2, version_ids=held["retry_version_ids"])
    assert through["status"] == "exported" and through["created"] == 1 and through["skipped"] == 1
    assert _pending(db2) == [] and set(_ledger(db2)) == set(VERS[:2])


def test_a_pending_submission_across_two_batches_is_found_from_either_batch(fs):
    db = _db()
    _add_new_batch(db)
    _lose_the_reply(fs)
    assert _export(db, version_ids=[VERS[0], NEW_VER])["status"] == "feishu_error"
    assert _pending(db) == _pending(db, NEW_BATCH) == [_held([VERS[0], NEW_VER])], "涉及的每个批里都记着整组"
    from_new = _export(db, batch_id=NEW_BATCH)              # 只导新的那一批: 要建的是那一组里的一篇
    from_old = _export(db, version_ids=[VERS[0], VERS[1]])
    assert from_new["status"] == from_old["status"] == "pending_first"
    assert from_new["retry_version_ids"] == from_old["retry_version_ids"] == [VERS[0], NEW_VER]
    assert len(fs.records) == 2
    assert _export(db, version_ids=[VERS[2]])["status"] == "exported", "和那一组没有重叠的照常导"
    assert _pending(db) == [_held([VERS[0], NEW_VER])], "没有重叠的导出不清那一条"
    again = _export(db, version_ids=from_new["retry_version_ids"])
    assert again["status"] == "already_submitted" and len(fs.records) == 3
    assert _pending(db) == [] and _pending(db, NEW_BATCH) == [], "两个批里的都清掉"
    assert set(_ledger(db)) == {VERS[0], VERS[2]} and set(_ledger(db, batch_id=NEW_BATCH)) == {NEW_VER}


def test_when_the_pending_record_cannot_be_written_the_result_is_what_it_was_before(fs, monkeypatch, caplog):
    db = _db()
    _lose_the_reply(fs)
    real = store.merge_batch_params

    def boom(*_a, **_k):
        raise RuntimeError(f"db down while writing {APP_TOKEN}: Failing row contains ({BODIES[0]})")
    monkeypatch.setattr(store, "merge_batch_params", boom)
    with caplog.at_level(logging.DEBUG):
        out = _export(db, version_ids=[VERS[0], VERS[1]])
    assert out["ok"] is False and out["status"] == "feishu_error" and out["feishu_kind"] == feishu.KIND_NETWORK
    assert out["message"].startswith(fx.MSG_FEISHU_IN_DOUBT) and out["next_step"] == fx.RETRY_NEXT_STEP
    assert "没记上" in caplog.text and "RuntimeError" in caplog.text and "Failing row" not in caplog.text
    _no_secrets(json.dumps(out, ensure_ascii=False), caplog.text)
    _no_bodies(caplog.text)
    assert _pending(db) == [] and len(fs.records) == 2
    monkeypatch.setattr(store, "merge_batch_params", real)
    # 记录写不上就退回原来的行为: 拦不住换一组的, 重叠的会重复建行。导第 2、3 篇时第 2 篇又建了一行; 再点名第 1、2 篇时
    # 第 2 篇已经在台账里, 要建的只剩第 1 篇 —— 算出的是另一个幂等键, 飞书认不出是上次那一组, 第 1 篇也又建了一行
    assert _export(db, version_ids=[VERS[1], VERS[2]])["status"] == "exported"
    assert _export(db, version_ids=[VERS[0], VERS[1]])["status"] == "exported"
    made = [r["fields"]["_source_autowriter_version_id"] for r in fs.records]
    assert len(made) == 5 and [made.count(v) for v in VERS] == [2, 2, 1], "三篇建了五行: 第 1、2 篇各重复了一行"


def test_the_two_steps_are_for_the_model_and_the_writer_hears_one_plain_sentence():
    for must in ("retry_version_ids", "不传 batch_id", "ok 是 true", "不用等用户再说", "不要让用户自己把这几篇贴进飞书"):
        assert must in fx.PENDING_NEXT_STEP, must
    # 上次其实没建进去时, 第 ① 步会把上次那一整组真的建出来(可能有这次没点名的): 它建了哪几篇也要转告用户
    for must in ("第 ① 步的结果也要用一句话转告用户", "新建了哪几篇", "用户这次没点名的"):
        assert must in fx.PENDING_NEXT_STEP, must
    said = fx.MSG_PENDING_FIRST.format(n=2)
    assert "2 篇不确定导进飞书没有" in said and "核一遍" in said and "还没有建行" in said
    assert not [w for w in ("幂等", "version", "retry", "id", "台账") if w in said], "工程细节不念给写手"
    for must in ("pending_first", "retry_version_ids", "分四种"):
        assert must in T.export_to_feishu.__doc__, must


# ══════════════════════════════════════════════════════════════════════
# 6c · 重发拿到一个明确的错误, 前一次留下的不确定不能丢(2026-12-02 复审(四))
# ══════════════════════════════════════════════════════════════════════

NO_PERMISSION = {"code": 1254302, "msg": f"RolePermNotAllow for table {TABLE_ID}"}


@pytest.mark.parametrize("reply, kind", [
    (NO_PERMISSION, feishu.KIND_PERMISSION),
    ({"code": 99991663, "msg": "token expired"}, feishu.KIND_AUTH),
    ({"code": 1254041, "msg": "TableIdNotFound"}, feishu.KIND_NOT_FOUND),
    ({"code": 4242424, "msg": "something new"}, feishu.KIND_OTHER),
])
def test_a_definite_error_on_the_resend_does_not_turn_a_create_that_may_have_landed_into_not_exported(
        fs, caplog, reply, kind):
    """建行的第一次请求其实建进去了、回答丢了; 重发的那一次回的是权限这类明确的错误。重发的回答说明不了第一次的结果: 原来报成
    「这次没有导出、可以照旧自己贴」, 不记悬着的提交, 之后换一组有重叠的再导, 重叠的那一篇又建了一行。"""
    db = _db()
    fs.script["batch_create"] = ["land_then_raise", reply]
    with caplog.at_level(logging.DEBUG):
        first = _export(db, version_ids=[VERS[0], VERS[1]])
    assert first["ok"] is False and first["status"] == "feishu_error" and first["created"] == 0
    assert len(fs.records) == 2 and fs.n("batch_create") == 2 and _ledger(db) == {}, "行其实已经在表里"
    # 建列成了、建行不确定: 「不确定」的那一句后面照旧跟着「列已经建好」。复审(五): 重发回的是明确的错误, 过一两分钟再导
    # 多半还是它 —— 那一句说不确定、说该找谁, 不说「过一两分钟再说一次导出就行」; next_step 不叫重试, 也不说可以手贴
    why = fx.MSG_FEISHU_WHY[kind].format(code=reply["code"])
    assert first["message"] == fx.MSG_FEISHU_IN_DOUBT_THEN.format(why=why) + fx.MSG_COLUMNS_ADDED_WITH_WRITER.format(n=6)
    assert "不确定这几篇建进去没有" in first["message"] and "负责人" in first["message"]
    assert "没有导出" not in first["message"] and "过一两分钟" not in first["message"]
    assert first["added_columns"] == [*TV_LINEAGE_COLUMNS, fx.WRITER_COLUMN]
    assert first["next_step"] == fx.LOOK_FIRST_NEXT_STEP and "照旧" not in first["next_step"], "不叫用户先手贴"
    assert first["feishu_kind"] == kind and first["feishu_code"] == reply["code"], "重发那一次回的码照样给负责人"
    assert "in_doubt=True" in caplog.text and f"code={reply['code']}" in caplog.text
    assert _pending(db) == [_held(VERS[:2])], "记成一条悬着的提交"
    _no_secrets(json.dumps(first, ensure_ascii=False), caplog.text, json.dumps(_batch(db)["params"], ensure_ascii=False))
    # 之后换一组有重叠的: 被拦, 一行不建; 照引导原样再导那一组, 飞书按幂等键认出来; 再导这次要的, 每一版只有一行
    held = _export(db, version_ids=[VERS[1], VERS[2]])
    assert held["status"] == "pending_first" and held["retry_version_ids"] == VERS[:2] and len(fs.records) == 2
    step1 = _export(db, version_ids=held["retry_version_ids"])
    assert step1["status"] == "already_submitted" and len(fs.records) == 2 and _pending(db) == []
    step2 = _export(db, version_ids=[VERS[1], VERS[2]])
    assert step2["status"] == "exported" and step2["created"] == 1 and step2["skipped"] == 1
    assert sorted(r["fields"]["_source_autowriter_version_id"] for r in fs.records) == sorted(VERS), "每一版只有一行"


def test_a_permission_error_on_the_first_try_is_still_a_plain_no_and_leaves_nothing_pending(fs):
    """没有前一次: 第一次就被权限挡在门外。照旧是明确的权限话术(不重发、不说「不确定」), 不记悬着的提交, 之后换一组的照常导。"""
    db = _db()
    fs.script["batch_create"] = [NO_PERMISSION]
    out = _export(db, version_ids=[VERS[0], VERS[1]])
    assert out["status"] == "feishu_error" and out["feishu_kind"] == feishu.KIND_PERMISSION
    assert out["message"] == fx.MSG_FEISHU[feishu.KIND_PERMISSION] + fx.MSG_COLUMNS_ADDED_WITH_WRITER.format(n=6)
    assert "不确定" not in out["message"] and out["next_step"] == fx.FAIL_NEXT_STEP
    assert fs.records == [] and fs.n("batch_create") == 1, "明确的错误不重发"
    assert _pending(db) == [] and _ledger(db) == {}
    after = _export(db, version_ids=[VERS[1], VERS[2]])
    assert after["status"] == "exported" and after["created"] == 2 and len(fs.records) == 2, "没有悬着的, 换一组照常导"


@pytest.mark.parametrize("first, second, kind, in_doubt", [
    # 前一次可能已经发到了 → 重发拿到的说明不了那一次: 不确定留着
    ("land_then_raise", NO_PERMISSION, feishu.KIND_PERMISSION, True),
    (TimeoutError("read timed out"), {"code": 1254045, "msg": "FieldNameNotFound"}, feishu.KIND_FIELD, True),
    ((502, None), {"code": 99991663, "msg": "token expired"}, feishu.KIND_AUTH, True),
    ((504, {"code": 1255040, "msg": "request timeout"}), {"code": 1254040, "msg": "BaseTokenNotFound"},
     feishu.KIND_NOT_FOUND, True),
    ({"code": 1254002, "msg": "Fail"}, {"code": 4242424, "msg": "something new"}, feishu.KIND_OTHER, True),
    ("land_then_raise", {"code": 1254291, "msg": "Write conflict"}, feishu.KIND_BUSY, True),      # 这一种原来就留着
    # 重发的回答说明了那一次: 幂等键重复 = 那一次提交成过(假飞书自己认出来的)
    ("land_then_raise", None, feishu.KIND_DUPLICATE, False),
    # 前一次是明说没写的(写冲突 / 限流), 重发拿到明确的错误或者又是明说没写: 没有悬念
    ({"code": 1254291, "msg": "Write conflict"}, NO_PERMISSION, feishu.KIND_PERMISSION, False),
    ((429, {"code": 1254290, "msg": "TooManyRequest"}), {"code": 1254291, "msg": "Write conflict"},
     feishu.KIND_BUSY, False),
])
def test_what_the_resend_leaves_of_the_doubt_about_the_first_request(fs, first, second, kind, in_doubt):
    table = feishu.Bitable(APP_ID, APP_SECRET, APP_TOKEN, TABLE_ID)
    fs.script["batch_create"] = [first] + ([second] if second is not None else [])
    with pytest.raises(feishu.FeishuError) as exc:
        table.batch_create([{"fields": {CONTENT: "示例"}}], client_token=feishu.idempotency_key("示例的一组"))
    assert (exc.value.kind, exc.value.in_doubt) == (kind, in_doubt) and fs.n("batch_create") == 2
    _no_secrets(str(exc.value), exc.value.detail)


def test_a_step_that_is_never_resent_reports_its_only_reply_as_before(fs):
    """建列没有幂等键, 不重发: 走不到第二次, 明确的错误照旧不带 in_doubt。"""
    table = feishu.Bitable(APP_ID, APP_SECRET, APP_TOKEN, TABLE_ID)
    fs.script["create_field"] = [NO_PERMISSION]
    with pytest.raises(feishu.FeishuError) as exc:
        table.create_field("示例列", feishu.TYPE_TEXT)
    assert exc.value.kind == feishu.KIND_PERMISSION and exc.value.in_doubt is False and fs.n("create_field") == 1


@pytest.mark.parametrize("step, reply, kind", [
    ("token", {"code": 10003, "msg": "invalid param"}, feishu.KIND_AUTH),
    ("fields", {"code": 91403, "msg": "Forbidden"}, feishu.KIND_PERMISSION),
])
def test_doubt_about_a_read_is_never_reported_as_doubt_about_the_rows(fs, step, reply, kind):
    """取 token、读表头也会重发: 第一次没连上、第二次回明确的错误时, 抛出来的错误上带着 in_doubt(请求可能到过飞书), 但这两步
    什么都不写 —— 照旧是那一类明确的话术, 不说「不确定建进去没有」, 不记悬着的提交。"""
    db = _db()
    fs.script[step] = [ConnectionError("connection reset"), reply]
    out = _export(db, batch_id=BATCH)
    assert out["status"] == "feishu_error" and out["feishu_kind"] == kind and out["feishu_step"] == step
    assert out["message"] == fx.MSG_FEISHU[kind] and out["next_step"] == fx.FAIL_NEXT_STEP
    assert fs.n(step) == 2 and fs.n("batch_create") == 0 and fs.records == [] and _pending(db) == []


# ══════════════════════════════════════════════════════════════════════
# 6d · 悬着的提交还没核过、再导又没成: 行可能在表里, 不说「照旧自己贴」(2026-12-02 复审(五))
# ══════════════════════════════════════════════════════════════════════

FORBIDDEN = {"code": 91403, "msg": "Forbidden"}


def _hold_the_first_two(fs: FakeFeishu) -> FakeClient:
    """第 1、2 篇建进去了、回答丢了, 重发回的是权限错误: 表里两行, 台账空, 记着一条悬着的提交。"""
    db = _db()
    fs.script["batch_create"] = ["land_then_raise", NO_PERMISSION]
    first = _export(db, version_ids=[VERS[0], VERS[1]])
    assert first["status"] == "feishu_error" and len(fs.records) == 2 and _pending(db) == [_held(VERS[:2])]
    return db


@pytest.mark.parametrize("step, reply, kind", [
    ("fields", FORBIDDEN, feishu.KIND_PERMISSION),
    ("batch_create", NO_PERMISSION, feishu.KIND_PERMISSION),
    ("token", {"code": 10003, "msg": "invalid param"}, feishu.KIND_AUTH),
    ("batch_create", {"code": 4242424, "msg": "something new"}, feishu.KIND_OTHER),
])
def test_while_a_submission_is_pending_a_definite_error_on_the_reexport_does_not_say_paste_by_hand(
        fs, step, reply, kind):
    """照第一次回包的引导原样再导, 权限这类明确的错误还在: 原来回「这次没有导出…不用重试」加 FAIL_NEXT_STEP(「用户可以照旧
    自己把稿子贴进飞书」), 而行已经在表里 —— 「叫用户照旧手贴」那句话晚一轮照样说出来。"""
    db = _hold_the_first_two(fs)
    fs.script[step] = [reply]
    out = _export(db, version_ids=[VERS[0], VERS[1]])
    assert out["ok"] is False and out["status"] == "feishu_error"
    assert (out["feishu_kind"], out["feishu_code"], out["feishu_step"]) == (kind, reply["code"], step)
    assert out["message"] == fx.MSG_FEISHU[kind].format(code=reply["code"]) + fx.MSG_UNSETTLED, "那一类的话照说, 后面补半句"
    assert out["next_step"] == fx.LOOK_FIRST_NEXT_STEP
    assert "照旧" not in out["next_step"] and "照旧" not in out["message"]
    assert len(fs.records) == 2 and _ledger(db) == {} and _pending(db) == [_held(VERS[:2])], "悬着的那一条还在"
    # 负责人处理好之后原样再导: 飞书按幂等键认出来, 台账记上, 悬着的那一条清掉
    again = _export(db, version_ids=[VERS[0], VERS[1]])
    assert again["status"] == "already_submitted" and len(fs.records) == 2 and _pending(db) == []


def test_the_guided_first_step_failing_on_a_definite_error_does_not_say_paste_by_hand_either(fs):
    """换一组被拦之后照引导做第 ① 步, 读表头就被权限挡住: PENDING_NEXT_STEP 说「第 ① 步没成就照它自己的 next_step 做」,
    而它的 next_step 原来是「可以照旧自己贴」, 和同一段里的「两步做完之前不要让用户自己贴」相反。"""
    db = _hold_the_first_two(fs)
    held = _export(db, version_ids=[VERS[1], VERS[2]])
    assert held["status"] == "pending_first" and held["retry_version_ids"] == VERS[:2]
    fs.script["fields"] = [FORBIDDEN]
    step1 = _export(db, version_ids=held["retry_version_ids"])
    assert step1["ok"] is False and step1["feishu_kind"] == feishu.KIND_PERMISSION
    assert step1["message"] == fx.MSG_FEISHU[feishu.KIND_PERMISSION] + fx.MSG_UNSETTLED
    assert step1["next_step"] == fx.LOOK_FIRST_NEXT_STEP and "照旧" not in step1["next_step"]
    assert len(fs.records) == 2 and _pending(db) == [_held(VERS[:2])]
    # 第 ① 步倒在读得到批之前的那几种(没配凭证 / 没配目标 / 读库出错)另查悬着的提交(见 6e); 没配凭证 / 没配目标查不了时
    # 回的还是原来的 next_step, 读库出错查不了时回 RETRY_NEXT_STEP: 引导里写明以这一句为准
    assert "第 ① 步的 next_step 说可以自己贴的也一样" in fx.PENDING_NEXT_STEP


@pytest.mark.parametrize("columns, status", [
    ({}, "content_column_missing"),
    ({CONTENT: feishu.TYPE_DATE}, "content_column_not_text"),
    ({CONTENT: feishu.TYPE_TEXT, "_source_autowriter_version_id": feishu.TYPE_DATE}, "lineage_column_not_text"),
])
def test_while_a_submission_is_pending_a_table_that_cannot_take_the_rows_does_not_say_paste_by_hand(fs, columns, status):
    db = _hold_the_first_two(fs)
    fs.columns = dict(columns)                              # 那之后有人动了表头
    out = _export(db, version_ids=[VERS[0], VERS[1]])
    assert out["ok"] is False and out["status"] == status and out["message"].endswith(fx.MSG_UNSETTLED)
    assert out["next_step"] == fx.LOOK_FIRST_NEXT_STEP and "照旧" not in out["next_step"]
    assert len(fs.records) == 2 and fs.n("batch_create") == 2 and _pending(db) == [_held(VERS[:2])]
    # 对照: 同样的表头, 导和悬着的那一组没有重叠的一篇 —— 照旧是原来那一句和原来的 next_step
    plain = _export(db, version_ids=[VERS[2]])
    assert plain["status"] == status and plain["next_step"] == fx.FAIL_NEXT_STEP
    assert fx.MSG_UNSETTLED not in plain["message"]


def test_while_a_submission_is_pending_a_failure_that_says_try_again_is_reported_as_before(fs):
    """连不上 / 正忙的照旧是过一会儿再试: 那个 next_step 本来就不叫手贴, 原样再导成了悬着的那一条也就清了。"""
    db = _hold_the_first_two(fs)
    fs.script["fields"] = [ConnectionError("connection reset"), ConnectionError("connection reset")]
    out = _export(db, version_ids=[VERS[0], VERS[1]])
    assert out["feishu_kind"] == feishu.KIND_NETWORK and out["message"] == fx.MSG_FEISHU[feishu.KIND_NETWORK]
    assert out["next_step"] == fx.RETRY_NEXT_STEP and "照旧" not in out["next_step"]
    # 这一次建行又是不确定: 照旧是「不确定」的那一句(它自己就说了先别贴)
    fs.script["batch_create"] = [(502, None), (502, None)]
    out = _export(db, version_ids=[VERS[0], VERS[1]])
    assert out["message"] == fx.MSG_FEISHU_IN_DOUBT and out["next_step"] == fx.RETRY_NEXT_STEP
    assert len(fs.records) == 2 and _pending(db) == [_held(VERS[:2])]


def test_a_dry_run_that_fails_while_a_submission_is_pending_does_not_say_paste_by_hand(fs):
    """试跑不拦(比悬着的那一组多一篇也照跑), 但没跑成时的那一句同样不能叫用户照旧手贴。"""
    db = _hold_the_first_two(fs)
    fs.script["fields"] = [FORBIDDEN]
    out = _export(db, batch_id=BATCH, dry_run=True)
    assert out["status"] == "feishu_error" and out["dry_run"] is True
    assert out["message"] == fx.MSG_FEISHU[feishu.KIND_PERMISSION] + fx.MSG_UNSETTLED
    assert out["next_step"] == fx.LOOK_FIRST_NEXT_STEP and _pending(db) == [_held(VERS[:2])]
    ok = _export(db, batch_id=BATCH, dry_run=True)          # 跑成了的试跑照旧
    assert ok["status"] == "dry_run" and ok["would_create"] == 3 and ok["next_step"] == fx.DRY_NEXT_STEP


def test_a_pending_submission_for_other_drafts_or_another_table_leaves_a_plain_failure_as_it_was(fs):
    db = _hold_the_first_two(fs)
    fs.script["fields"] = [FORBIDDEN]
    out = _export(db, version_ids=[VERS[2]])                # 和悬着的那一组没有重叠
    assert out["message"] == fx.MSG_FEISHU[feishu.KIND_PERMISSION] and out["next_step"] == fx.FAIL_NEXT_STEP
    params = json.loads(db.rows["projects"][0]["default_params"])
    params[fx.TARGET_KEY] = {**TARGET, "table_id": TABLE_2}
    db.rows["projects"][0]["default_params"] = json.dumps(params, ensure_ascii=False)
    fs.tables.add(TABLE_2)
    fs.script["fields"] = [FORBIDDEN]
    out = _export(db, version_ids=[VERS[0], VERS[1]])       # 换了目标表: 悬着的那一条说的是原来那张表
    assert out["message"] == fx.MSG_FEISHU[feishu.KIND_PERMISSION] and out["next_step"] == fx.FAIL_NEXT_STEP


def test_the_sentences_for_rows_that_may_be_in_the_table_name_who_to_ask_and_never_say_paste_or_wait_a_minute():
    definite = (feishu.KIND_AUTH, feishu.KIND_PERMISSION, feishu.KIND_NOT_FOUND, feishu.KIND_FIELD, feishu.KIND_OTHER)
    assert set(fx.MSG_FEISHU_WHY) == set(definite)
    for kind in definite:
        why = fx.MSG_FEISHU_WHY[kind]
        cause = why.rsplit(", 请", 1)[0]
        assert fx.MSG_FEISHU[kind].startswith(cause + ", 这次没有导出"), "和 MSG_FEISHU 里那一类说的是同一件事"
        said = fx.MSG_FEISHU_IN_DOUBT_THEN.format(why=why).format(code=4242424)
        for must in ("不确定这几篇建进去没有", "负责人", "先不要自己把这几篇贴进飞书", "不会重复建行"):
            assert must in said, must
        assert not [w for w in ("过一两分钟", "没有导出", "照旧", "{") if w in said], said
    for must in ("不重试", "不要让用户直接把这几篇贴进飞书", "先到飞书表里看一眼这几篇在不在"):
        assert must in fx.LOOK_FIRST_NEXT_STEP, must
    assert "照旧" not in fx.LOOK_FIRST_NEXT_STEP and "过一两分钟" not in fx.LOOK_FIRST_NEXT_STEP
    assert "先到飞书表里看一眼" in fx.MSG_UNSETTLED and "照旧" not in fx.MSG_UNSETTLED
    assert "不要让用户直接贴" in T.export_to_feishu.__doc__ and "分四种" in T.export_to_feishu.__doc__


@pytest.mark.parametrize("reply", [(200, {"code": "oops", "msg": "?"}), (200, {"code": -5, "msg": "?"}),
                                   (403, {"code": "Forbidden"})])
def test_a_reply_whose_code_cannot_be_read_is_treated_like_a_reply_without_one(fs, reply):
    """code 解不成整数、或者是负数的回包只会出自中间一层(复审(五)): 请求到没到飞书说不准, 同没有 code 的回包。原来当成一个
    业务码 —— 建行那一步报成「读不懂, 这次没有导出…不用重试」加可以手贴, 不记悬着的提交。"""
    db = _db()
    fs.script["batch_create"] = [reply]
    out = _export(db, version_ids=[VERS[0], VERS[1]])
    assert out["status"] == "feishu_error" and (out["feishu_kind"], out["feishu_code"]) == (feishu.KIND_OTHER, -1)
    assert out["message"] == fx.MSG_FEISHU_IN_DOUBT + fx.MSG_COLUMNS_ADDED_WITH_WRITER.format(n=6)
    assert out["next_step"] == fx.RETRY_NEXT_STEP and fs.n("batch_create") == 1
    assert _pending(db) == [_held(VERS[:2])] and _ledger(db) == {}
    # 读表头那一步什么都不写: 照旧是「读不懂」的那一句, 不当成建行的不确定
    fs.script["fields"] = [reply]
    out = _export(db, version_ids=[VERS[2]])
    assert out["feishu_step"] == "fields" and out["message"] == fx.MSG_FEISHU_ODD and out["next_step"] == fx.FAIL_NEXT_STEP
    assert _pending(db) == [_held(VERS[:2])] and fs.records == []


# ══════════════════════════════════════════════════════════════════════
# 6e · 没走到读悬着的提交就没成的那几种(没配凭证 / 没配目标 / 设置读不了 / 写作台出错), 同样不说「照旧自己贴」(Codex 复审 P2)
# ══════════════════════════════════════════════════════════════════════

def test_a_retry_that_finds_the_app_not_configured_still_says_look_first(fs, monkeypatch):
    """第 1、2 篇建进去了、回答丢了(记着一条悬着的提交); 之后负责人把应用凭证撤了, 照引导原样再导。原来回「没接上飞书, 配好之前
    照旧自己贴」加 FAIL_NEXT_STEP —— 没配凭证出在读到批之前, 看不到悬着的提交, 而行在表里。"""
    db = _db()
    _lose_the_reply(fs)
    first = _export(db, version_ids=[VERS[0], VERS[1]])
    assert first["next_step"] == fx.RETRY_NEXT_STEP and len(fs.records) == 2 and _pending(db) == [_held(VERS[:2])]
    monkeypatch.delenv(fx.ENV_APP_SECRET)
    calls = len(fs.calls)
    out = _export(db, version_ids=[VERS[0], VERS[1]])
    assert out["ok"] is False and out["status"] == "not_configured" and out["created"] == 0
    assert out["message"] == fx.MSG_NOT_CONFIGURED + fx.MSG_UNSETTLED, "原来那一句照说, 后面补半句"
    assert out["next_step"] == fx.LOOK_FIRST_NEXT_STEP and "照旧" not in out["next_step"]
    assert len(fs.calls) == calls and len(fs.records) == 2 and _pending(db) == [_held(VERS[:2])]


@pytest.mark.parametrize("target, status, said", [
    (None, "no_target", fx.MSG_NO_TARGET.format(name="示例项目")),
    ({"app_token": "../" + APP_TOKEN, "table_id": TABLE_ID, "content_column": CONTENT}, "target_broken",
     fx.MSG_TARGET_BROKEN.format(name="示例项目")),
], ids=["no_target", "target_broken"])
def test_a_retry_that_finds_the_target_gone_or_broken_still_says_look_first(fs, target, status, said):
    db = _db()
    _lose_the_reply(fs)
    _export(db, version_ids=[VERS[0], VERS[1]])
    params = json.loads(db.rows["projects"][0]["default_params"])
    params[fx.TARGET_KEY] = target                          # 那之后目标被清掉 / 改坏了: 不知道是哪张表, 不按表筛
    db.rows["projects"][0]["default_params"] = json.dumps(params, ensure_ascii=False)
    out = _export(db, batch_id=BATCH)                       # 只给 batch_id: 那一批里有悬着的就算
    assert out["status"] == status and out["message"] == said + fx.MSG_UNSETTLED
    assert out["next_step"] == fx.LOOK_FIRST_NEXT_STEP and len(fs.records) == 2


def test_a_desk_error_while_a_submission_is_pending_or_cannot_be_checked_does_not_say_paste_by_hand(fs, monkeypatch):
    """写作台这边的意外(_export 里抛了)那一句本来就说过一会儿再试: 有悬着的、或者查不了的, 同过一会儿再试的那几种回
    RETRY_NEXT_STEP(不叫手贴); 查得了、确实没有的照原来的。"""
    def boom(*_a, **_k):
        raise RuntimeError("示例的意外")
    db, plain = _hold_the_first_two(fs), _db()
    monkeypatch.setattr(delivery, "rows", boom)
    out = _export(plain, version_ids=[VERS[0], VERS[1]])
    assert out["status"] == "desk_error" and out["message"] == fx.MSG_DESK_ERROR and out["next_step"] == fx.FAIL_NEXT_STEP
    out = _export(db, version_ids=[VERS[0], VERS[1]])
    assert out["status"] == "desk_error" and out["message"] == fx.MSG_DESK_ERROR
    assert out["next_step"] == fx.RETRY_NEXT_STEP and "照旧" not in out["next_step"]
    monkeypatch.setattr(store, "batch_drafts", boom)        # 库读不了: 查不了有没有悬着的, 照样不叫手贴
    out = _export(plain, version_ids=[VERS[2]])
    assert out["status"] == "desk_error" and out["next_step"] == fx.RETRY_NEXT_STEP
    assert len(fs.records) == 2 and _pending(db) == [_held(VERS[:2])]


def test_an_early_failure_without_a_pending_submission_for_these_drafts_is_as_it_was(fs, monkeypatch):
    db = _hold_the_first_two(fs)
    _add_new_batch(db)
    _batch(db, THEIR_BATCH)["params"][fx.LEDGER_KEY] = {fx.PENDING_KEY: [_held([THEIR_VER])]}
    monkeypatch.delenv(fx.ENV_APP_SECRET)
    for kw in ({"version_ids": [VERS[2]]},                  # 悬着的那一组里没有它
               {"batch_id": NEW_BATCH},                     # 别的批
               {"batch_id": THEIR_BATCH}, {"version_ids": [THEIR_VER]}):     # 别的项目的: 查不到, 不漏出有没有
        out = _export(db, **kw)
        assert out["message"] == fx.MSG_NOT_CONFIGURED and out["next_step"] == fx.FAIL_NEXT_STEP, kw
    assert _export(db, version_ids=[VERS[1], VERS[2]])["next_step"] == fx.LOOK_FIRST_NEXT_STEP, "有一篇重叠就算"

    def boom(*_a, **_k):
        raise RuntimeError("示例的库故障")
    monkeypatch.setattr(store, "batch_drafts", boom)        # 查不了: 照原来的回
    out = _export(db, version_ids=[VERS[0], VERS[1]])
    assert out["message"] == fx.MSG_NOT_CONFIGURED and out["next_step"] == fx.FAIL_NEXT_STEP


# ══════════════════════════════════════════════════════════════════════
# 7 · 跨项目: 别人的项目照抛, 别的项目的版本查不出来
# ══════════════════════════════════════════════════════════════════════

def test_someone_elses_project_is_refused_before_anything_is_read_from_feishu(fs):
    db = _db()
    with pytest.raises(PermissionError):
        _export(db, project_id=THEIRS, batch_id=THEIR_BATCH)
    with pytest.raises(core.ProjectNotFound):
        _export(db, project_id="aaaaaaaa-0000-0000-0000-00000000dead", batch_id=BATCH)
    with pytest.raises(PermissionError):
        _export(db, user_id=None, batch_id=BATCH)
    assert fs.calls == [] and fs.records == []


def test_versions_and_batches_of_another_project_are_never_exported(fs):
    db = _db()
    out = _export(db, version_ids=[THEIR_VER])
    assert out["ok"] is False and out["status"] == "nothing_to_export" and out["missing_version_ids"] == [THEIR_VER]
    assert "别人的示例标题" not in json.dumps(out, ensure_ascii=False), "别的项目的稿子连标题都不回"
    out = _export(db, batch_id=THEIR_BATCH)
    assert out["status"] == "nothing_to_export"
    mixed = _export(db, version_ids=[VERS[0], THEIR_VER, "不是一个id"])
    assert mixed["status"] == "exported" and mixed["created"] == 1
    assert mixed["missing_version_ids"] == ["不是一个id", THEIR_VER] and "没找到" in mixed["message"]
    assert [r["fields"]["_source_autowriter_version_id"] for r in fs.records] == [VERS[0]]
    assert all(r["fields"]["_source_autowriter_project_id"] == PROJ for r in fs.records)
    assert (_batch(db, THEIR_BATCH)["params"].get(fx.LEDGER_KEY)) is None


def test_ingested_copies_of_published_posts_are_not_exported_back(fs):
    db = _db(batch_params={"source": "ingest", "file": "示例表"})
    out = _export(db, batch_id=BATCH)
    assert out["status"] == "nothing_to_export" and out["not_exportable"] == 3 and "补录" in out["message"]
    assert fs.calls == [] and fs.records == []


# ══════════════════════════════════════════════════════════════════════
# 8 · 上限、入参
# ══════════════════════════════════════════════════════════════════════

def test_more_than_the_cap_is_refused_and_the_writer_is_told_to_split(fs, monkeypatch):
    assert fx.MAX_ROWS <= 200
    db = _db()
    many = [str(uuid.UUID(int=k)) for k in range(1, fx.MAX_ROWS + 2)]
    out = _export(db, version_ids=many)
    assert out["ok"] is False and out["status"] == "too_many" and f"最多导出 {fx.MAX_ROWS} 篇" in out["message"]
    assert db.calls[1:] == [], "超了上限: 过了归属那一次读之后什么都不查"
    monkeypatch.setattr(fx, "MAX_ROWS", 2)
    out = _export(db, batch_id=BATCH)                       # 这一批 3 篇, 上限 2
    assert out["status"] == "too_many" and "分几次导" in out["message"]
    assert fs.calls == [] and fs.records == []


@pytest.mark.parametrize("kw, part", [
    ({}, "要导出哪几篇"),
    ({"batch_id": "", "version_ids": []}, "要导出哪几篇"),
    ({"version_ids": ["", "  "]}, "要导出哪几篇"),
    ({"batch_id": "不是 id"}, "batch_id"),
    ({"batch_id": 12}, "batch_id"),
    ({"version_ids": [1, 2]}, "version_ids"),
    ({"version_ids": {"a": 1}}, "version_ids"),
])
def test_bad_arguments_are_a_sentence_not_an_exception(fs, kw, part):
    out = _export(_db(), **kw)
    assert out["ok"] is False and out["status"] == "bad_request" and part in out["message"]
    assert fs.calls == []
    assert out["next_step"] == fx.ARGS_NEXT_STEP, "入参不对是调用这一边的事: 改对了再调, 不念给用户"


def test_argument_mistakes_are_for_the_model_to_fix_and_other_failures_are_for_the_user(fs, monkeypatch):
    """2026-12-02 复审: 入参不对的三种不叫模型把「batch_id 不对」这类话念给写手、也不叫它停手; 飞书 / 配置的问题照旧念给用户。"""
    for must in ("不用把 message 念给用户", "改对了再调一次", "最近一次 score_drafts 返回的"):
        assert must in fx.ARGS_NEXT_STEP, must
    assert "已经存档" not in fx.ARGS_NEXT_STEP and "换参数试" not in fx.ARGS_NEXT_STEP
    db = _db()
    nothing = _export(db, version_ids=[THEIR_VER])
    assert nothing["status"] == "nothing_to_export" and nothing["next_step"] == fx.ARGS_NEXT_STEP
    many = _export(db, version_ids=[str(uuid.UUID(int=k)) for k in range(1, fx.MAX_ROWS + 2)])
    assert many["status"] == "too_many" and many["next_step"] == fx.ARGS_NEXT_STEP
    ingested = _export(_db(batch_params={"source": "ingest"}), batch_id=BATCH)
    assert ingested["next_step"] == fx.INGEST_NEXT_STEP and "贴进飞书" not in ingested["next_step"]
    monkeypatch.delenv(fx.ENV_APP_SECRET)
    assert _export(db, batch_id=BATCH)["next_step"] == fx.FAIL_NEXT_STEP, "没接上飞书: 念给用户, 用户照旧自己贴"
    for must in ("参数不对", "不用念给用户", "不要让用户自己把这几篇贴进飞书"):
        assert must in T.export_to_feishu.__doc__, must


def test_a_list_of_blank_ids_next_to_a_batch_id_means_the_whole_batch(fs):
    """模型拿空串填 version_ids: 同没传, 不是「点名了 0 篇」。"""
    out = _export(_db(), batch_id=BATCH, version_ids=["", "  "])
    assert out["status"] == "exported" and out["created"] == 3


def test_ids_are_matched_whatever_their_case(fs):
    out = _export(_db(), batch_id=BATCH.upper(), version_ids=[VERS[1].upper()])
    assert out["status"] == "exported" and out["rows"][0]["version_id"] == VERS[1]


# ══════════════════════════════════════════════════════════════════════
# 9 · 出错: 结构化的结果 + 一句人话, 不抛; 表标识、凭证、正文不进回包和日志
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("step, reply, kind, part", [
    ("token", {"code": 10003, "msg": f"invalid param app_secret={APP_SECRET}"}, feishu.KIND_AUTH, "凭证"),
    ("fields", {"code": 91403, "msg": f"Forbidden for app {APP_TOKEN} table {TABLE_ID}"}, feishu.KIND_PERMISSION, "编辑权限"),
    ("fields", {"code": 1254041, "msg": f"TableIdNotFound {TABLE_ID}"}, feishu.KIND_NOT_FOUND, "找不到"),
    ("batch_create", {"code": 1254045, "msg": "FieldNameNotFound"}, feishu.KIND_FIELD, "对不上"),
    ("batch_create", {"code": 4242424, "msg": f"something new about {APP_TOKEN}"}, feishu.KIND_OTHER, "错误码 4242424"),
])
def test_feishu_errors_come_back_as_a_sentence_with_everything_masked(fs, caplog, step, reply, kind, part):
    fs.script[step] = [reply]
    db = _db()
    with caplog.at_level(logging.DEBUG):
        out = _export(db, batch_id=BATCH)
    assert out["ok"] is False and out["status"] == out["error"] == "feishu_error"
    assert out["feishu_kind"] == kind and out["feishu_code"] == reply["code"] and out["feishu_step"] == step
    assert part in out["message"] and out["created"] == 0
    assert fs.records == [] and _ledger(db) == {}
    assert f"code={reply['code']}" in caplog.text, "错误码进了日志, 负责人查得到"
    _no_secrets(json.dumps(out, ensure_ascii=False), caplog.text)
    _no_bodies(caplog.text)


def test_a_network_error_never_leaks_the_url_and_says_try_again(fs, caplog):
    boom = ConnectionError(f"Max retries exceeded with url: /open-apis/bitable/v1/apps/{APP_TOKEN}/tables/{TABLE_ID}/fields "
                           f"(Authorization: Bearer {TENANT})")
    fs.script["fields"] = [boom, boom]
    with caplog.at_level(logging.DEBUG):
        out = _export(_db(), batch_id=BATCH)
    assert out["ok"] is False and out["feishu_kind"] == feishu.KIND_NETWORK and "过一两分钟" in out["message"]
    assert fs.n("fields") == 2, "读接口歇一下再试一次"
    assert "ConnectionError" in caplog.text
    _no_secrets(json.dumps(out, ensure_ascii=False), caplog.text)


def test_a_busy_table_is_retried_once_then_reported(fs, monkeypatch):
    fs.script["fields"] = [{"code": 1254290, "msg": "TooManyRequest"}]
    assert _export(_db(), batch_id=BATCH)["status"] == "exported", "限流一次: 歇一下再读就过了"
    fs2 = FakeFeishu()
    fs2.script["batch_create"] = [{"code": 1254291, "msg": "Write conflict"}] * 2
    monkeypatch.setattr(feishu, "send", fs2.send)
    out = _export(_db(), batch_id=BATCH)
    assert out["status"] == "feishu_error" and out["feishu_kind"] == feishu.KIND_BUSY
    assert "不会重复建行" in out["message"] and fs2.records == [] and fs2.n("batch_create") == 2
    assert "没有导进去" in out["message"], "写冲突是被挡在门外的, 不算「不确定」"
    assert out["next_step"] == fx.RETRY_NEXT_STEP and "照旧" not in out["next_step"], "要重试的不叫用户先手贴"
    # 不认识的业务码配着 HTTP 429 / 5xx: 是限流 / 网关那一层, 归 busy(读接口重发一次), 不说成「不用重试、转给负责人」
    fs3 = FakeFeishu()
    fs3.script["fields"] = [(429, {"code": 99999001, "msg": "frequency limit"})] * 2
    monkeypatch.setattr(feishu, "send", fs3.send)
    out = _export(_db(), batch_id=BATCH)
    assert out["feishu_kind"] == feishu.KIND_BUSY and out["feishu_code"] == 99999001 and fs3.n("fields") == 2
    assert "过一两分钟" in out["message"] and "不用重试" not in out["message"]


@pytest.mark.parametrize("reply", [(504, {"code": 1255040, "msg": "request timeout"}),
                                   (200, {"code": 1254002, "msg": "Fail"}),
                                   (500, {"code": 1255001, "msg": "InternalError"}),
                                   (503, {"code": 99999002, "msg": "upstream"})])
def test_a_create_that_feishu_may_have_carried_out_is_reported_as_not_sure(fs, reply):
    """这几个码在写接口上「可能其实写进去了, 只是回包说失败」(linkcheck 的线上注释); 5xx 配着不认识的码也说不准。建行那一步
    遇到它们不说「没有导进去」, 也不叫用户照旧手贴 —— 行要是已经在表里, 手贴就是重复的一行。"""
    fs.script["batch_create"] = [reply, reply]
    db = _db()
    out = _export(db, batch_id=BATCH)
    assert out["status"] == "feishu_error" and out["feishu_kind"] == feishu.KIND_BUSY and fs.n("batch_create") == 2
    assert "不确定这几篇建进去没有" in out["message"] and "没有导进去" not in out["message"]
    assert "先不要自己把这几篇贴进飞书" in out["message"]
    assert out["next_step"] == fx.RETRY_NEXT_STEP and _ledger(db) == {}
    # 同样的码出在读表头那一步: 什么都没写, 照「正忙」说
    fs.script["fields"] = [reply, reply]
    out = _export(db, batch_id=BATCH)
    assert out["feishu_step"] == "fields" and "这会儿正忙" in out["message"] and "不确定" not in out["message"]


def test_a_create_that_may_have_landed_before_the_time_ran_out_is_not_called_nothing_created(fs, monkeypatch):
    """建行的请求发出去了(行已建)、回答没回来, 重发之前时间预算用完: 原来报成「没连上, 一行都没建」(2026-12-02 复审)。"""
    clock = {"t": 1000.0}
    monkeypatch.setattr(feishu, "time", SimpleNamespace(monotonic=lambda: clock["t"], sleep=lambda _s: None))
    real = fs.send

    def slow(method, url, headers, body, timeout):
        if "/records/batch_create" in url:
            clock["t"] += feishu.BUDGET_SEC                 # 这一次把剩下的时间都用完了
        return real(method, url, headers, body, timeout)
    monkeypatch.setattr(feishu, "send", slow)
    fs.script["batch_create"] = ["land_then_raise"]
    db = _db()
    out = _export(db, batch_id=BATCH)
    assert out["status"] == "feishu_error" and out["feishu_kind"] == feishu.KIND_NETWORK
    assert len(fs.records) == 3 and fs.n("batch_create") == 1 and _ledger(db) == {}
    assert "不确定这几篇建进去没有" in out["message"] and "一行都没建" not in out["message"]
    assert out["next_step"] == fx.RETRY_NEXT_STEP
    # 过一会儿原样再导: 飞书按幂等键认出来, 不重复建行
    monkeypatch.setattr(feishu, "send", real)
    again = _export(db, batch_id=BATCH)
    assert again["status"] == "already_submitted" and len(fs.records) == 3 and set(_ledger(db)) == set(VERS)


def test_a_reply_without_a_code_or_with_the_wrong_number_of_rows_is_never_recorded_as_exported(fs):
    """2026-12-02 复审: 网关回的错误 JSON(没有 code 字段)原来被当成功 —— 报「已把 3 篇导进」并记进台账, 之后再导永远是
    「之前都导进了」, 而表里一行都没有。code 是 0、回的行数却和送去的不一样, 也一样不算数。"""
    db = _db()
    fs.script["batch_create"] = [(502, {"message": "Bad Gateway"})] * 2
    out = _export(db, batch_id=BATCH)
    assert out["ok"] is False and out["status"] == "feishu_error" and out["feishu_kind"] == feishu.KIND_BUSY
    assert "不确定这几篇建进去没有" in out["message"] and fs.n("batch_create") == 2
    assert fs.records == [] and _ledger(db) == {}
    fs.script["batch_create"] = [{"code": 0, "data": {"records": []}}]
    out = _export(db, batch_id=BATCH)
    assert out["ok"] is False and out["status"] == "feishu_error" and out["created"] == 0
    assert "不确定这几篇建进去没有" in out["message"] and out["next_step"] == fx.RETRY_NEXT_STEP
    assert _ledger(db) == {}, "行数对不上的不记台账"
    again = _export(db, batch_id=BATCH)                     # 原样再导: 这次真建了, 才记
    assert again["status"] == "exported" and len(fs.records) == 3 and set(_ledger(db)) == set(VERS)


def test_an_upstream_failure_while_reading_the_header_is_not_reported_as_a_missing_column(fs):
    # 没有 code 的 500; code 是 0 但 HTTP 是 502(中间一层回的): 都不是「读到了一张没有列的表」
    fs.script["fields"] = [(500, {"error": "internal"}), (502, {"code": 0, "data": {"items": []}})]
    out = _export(_db(), batch_id=BATCH)
    assert out["status"] == "feishu_error" and out["feishu_kind"] == feishu.KIND_BUSY and fs.n("fields") == 2
    assert "过一两分钟" in out["message"] and "这一列" not in out["message"]
    fs.script["fields"] = [(200, {"message": "ok"})]        # 2xx 但没有 code: 读不懂, 不是一张没有列的表
    out = _export(_db(), batch_id=BATCH)
    assert out["status"] == "feishu_error" and out["feishu_kind"] == feishu.KIND_OTHER and "读不懂" in out["message"]
    assert fs.records == []


def test_a_gateway_error_page_is_reported_as_not_sure_and_a_spent_budget_calls_nothing(fs):
    fs.script["batch_create"] = [(502, None), (502, None)]
    out = _export(_db(), batch_id=BATCH)
    assert out["status"] == "feishu_error" and "不确定这几篇建进去没有" in out["message"] and fs.n("batch_create") == 2
    assert out["next_step"] == fx.RETRY_NEXT_STEP and "贴" in out["next_step"] and "照旧" not in out["next_step"]
    # 时间用完了: 一个请求都不再发, 当成没连上(没发出去, 不算「不确定」)
    table = feishu.Bitable(APP_ID, APP_SECRET, APP_TOKEN, TABLE_ID, budget_sec=0)
    before = len(fs.calls)
    with pytest.raises(feishu.FeishuError) as exc:
        table.fields()
    assert exc.value.kind == feishu.KIND_NETWORK and exc.value.in_doubt is False and len(fs.calls) == before
    _no_secrets(str(exc.value), exc.value.detail)


def test_a_table_header_that_never_finishes_paging_is_an_error_not_half_a_header(fs):
    fs.script["fields"] = [{"code": 0, "data": {"items": [{"field_name": "别的业务列", "type": 1}], "has_more": True,
                                                "page_token": ""}}]
    out = _export(_db(), batch_id=BATCH)
    assert out["status"] == "feishu_error" and out["feishu_kind"] == feishu.KIND_OTHER and "读不懂" in out["message"]
    assert "错误码" not in out["message"] and fs.n("create_field") == 0 and fs.records == []


def test_table_identifiers_are_escaped_before_they_go_into_the_address():
    """第二道(第一道是 validate_target 的字符集): 带 / 或 .. 的标识不能把带着 token 的请求改到别的接口上。"""
    url = feishu.Bitable(APP_ID, APP_SECRET, "../../auth/v3", "tbl/x?y=1")._url("fields")
    assert url == f"{feishu.BASE}/bitable/v1/apps/..%2F..%2Fauth%2Fv3/tables/tbl%2Fx%3Fy%3D1/fields"


def test_a_failure_while_adding_columns_says_which_ones_are_already_there(fs):
    fs.script["create_field"] = [None, None, {"code": 91403, "msg": "Forbidden"}]
    db = _db()
    out = _export(db, batch_id=BATCH)
    assert out["status"] == "feishu_error" and out["added_columns"] == list(TV_LINEAGE_COLUMNS[:2])
    assert fs.records == [] and _ledger(db) == {}


def test_a_database_failure_is_a_sentence_too(fs, monkeypatch, caplog):
    class RowError(RuntimeError):                           # 样子同 PostgREST 的 APIError: 原文里是整行, 另带一个错误码
        code = "23502"

    def boom(*_a, **_k):
        raise RowError(f"Failing row contains ({BODIES[0]})")
    monkeypatch.setattr(store, "drafts_for_export", boom)
    with caplog.at_level(logging.DEBUG):
        out = _export(_db(), batch_id=BATCH)
    assert out["ok"] is False and out["status"] == "desk_error" and "稿子已经存档" in out["message"]
    assert fs.calls == [] and "RowError code=23502" in caplog.text, "日志里是类型和错误码"
    assert "Failing row" not in caplog.text, "异常原文不进日志(docs/deskcore.md §2.2.1 X1a)"
    _no_bodies(caplog.text)


def test_the_app_secret_is_on_the_log_masking_list(monkeypatch):
    """R-040: 没有可认前缀的密钥要按值登记, 不然哪天谁把它带进异常文本, 就原样进日志。"""
    import logger_utils
    monkeypatch.setattr(logger_utils, "_VALUE_SECRETS", None)
    monkeypatch.setenv(fx.ENV_APP_SECRET, APP_SECRET)
    assert APP_SECRET not in logger_utils.mask_secrets(f"boom app_secret={APP_SECRET}")


def test_nothing_said_to_the_writer_carries_an_engineering_instruction():
    """同 tests/test_writer_facing_text.py 的口径: 念给写手的话里没有命令、环境变量名、「运维」。"""
    forbidden = ("python -m", "deskcore.cli", "export-target", "运维", "工程侧", "服务端日志", "堆栈", "migrations/",
                 "DESKCORE_", "app_token", "table_id", "tenant", "调用者")
    said = [v for k, v in vars(fx).items() if k.startswith("MSG_") or k.endswith(("_NEXT_STEP", "_WHY"))]
    texts = [t for v in said for t in (v.values() if isinstance(v, dict) else [v])]
    assert len(texts) > 20
    for text in texts:
        assert isinstance(text, str) and not [f for f in forbidden if f in text], text


# ══════════════════════════════════════════════════════════════════════
# 10 · 工具面: 登记、身份、留痕里的名字
# ══════════════════════════════════════════════════════════════════════

def test_the_tool_is_registered_requires_identity_and_signs_the_ledger_with_the_key_name(fs, monkeypatch, caplog):
    db = _db()
    monkeypatch.setattr(core, "sb", lambda: db)
    fn, needs_user = T.TOOLS["export_to_feishu"]
    assert fn is T.export_to_feishu and needs_user is True
    with caplog.at_level(logging.WARNING, logger="deskcore.tools"):
        with pytest.raises(PermissionError) as exc:
            fn(PROJ, batch_id=BATCH, _user_id=None)
    assert "无法识别调用者身份" in str(exc.value) and "DESKCORE" not in str(exc.value) and db.calls == []
    with pytest.raises(PermissionError):
        fn(THEIRS, batch_id=THEIR_BATCH, _user_id=ME)
    fs.columns[fx.WRITER_COLUMN] = feishu.TYPE_TEXT
    out = fn(PROJ, version_ids=[VERS[0]], _user_id=ME, _caller_name="  示例写手乙  ")
    assert out["status"] == "exported" and _ledger(db)[VERS[0]]["by"] == "示例写手乙"
    assert fs.records[0]["fields"][fx.WRITER_COLUMN] == "示例写手乙", "「撰稿人」那一格同台账的名字"
    out = fn(PROJ, batch_id=BATCH, _user_id=ME)            # 钥匙没有备注名: 记 user 前 8 位
    assert out["created"] == 2 and _ledger(db)[VERS[1]]["by"] == f"user {ME[:8]}"
    assert out["writer_not_written"] == 2 and all(fx.WRITER_COLUMN not in r["fields"] for r in fs.records[1:]), \
        "user 前 8 位不写进「撰稿人」"
    assert "writer_not_written" in T.export_to_feishu.__doc__
    import inspect
    assert "_safe(" not in inspect.getsource(fn), "写操作不包 _safe(ci.yml 的 SAFE_OK)"


def test_rest_call_exports_and_takes_the_name_from_the_key(fs, monkeypatch):
    testclient = pytest.importorskip("fastapi.testclient")
    import deskcore.app as A
    db = _db()
    key = "k-exporttest-0123456789abcdefFAKE"               # 测试里现编的, 不是任何真钥匙
    monkeypatch.setenv("DESKCORE_KEYS", json.dumps({key: {"user_id": ME, "name": "示例写手丙"}}, ensure_ascii=False))
    monkeypatch.setattr(core, "sb", lambda: db)
    fs.columns[fx.WRITER_COLUMN] = feishu.TYPE_TEXT
    client = testclient.TestClient(A.app, raise_server_exceptions=False)
    r = client.post("/tool/export_to_feishu", headers={"X-Deskcore-Key": key},
                    json={"project_id": PROJ, "version_ids": [VERS[0]], "_caller_name": "冒名", "_user_id": OTHER})
    assert r.status_code == 200, r.text
    assert r.json()["result"]["status"] == "exported" and _ledger(db)[VERS[0]]["by"] == "示例写手丙"
    assert fs.records[0]["fields"][fx.WRITER_COLUMN] == "示例写手丙", "「撰稿人」写的是钥匙的名字, 调用方传不进来"
    assert "示例写手丙" not in r.text
    _no_secrets(r.text)
    denied = client.post("/tool/export_to_feishu", headers={"X-Deskcore-Key": key},
                         json={"project_id": THEIRS, "batch_id": THEIR_BATCH})
    assert denied.status_code == 403
    listed = {t["name"] for t in client.get("/tools", headers={"X-Deskcore-Key": key}).json()["tools"]}
    assert "export_to_feishu" in listed
    anyio = pytest.importorskip("anyio")
    schema = {t.name: t for t in anyio.run(A._mcp.list_tools)}["export_to_feishu"].inputSchema
    assert set(schema["properties"]) == {"project_id", "batch_id", "version_ids", "dry_run"}, "_user_id / _caller_name 不露出来"
    assert schema["required"] == ["project_id"]

    # /health: 只回凭证配没配的一个布尔(和工具读的是同一个函数), 没有凭证本身
    class _Dead:
        def table(self, *_a, **_k):
            raise RuntimeError("no db in this test")
    monkeypatch.setattr(A, "_health_probe_client", lambda: _Dead())
    health = client.get("/health")
    assert health.json()["config"]["feishu_export"] == {"configured": True}
    _no_secrets(health.text)
    assert APP_ID not in health.text
    monkeypatch.delenv(fx.ENV_APP_ID)
    assert client.get("/health").json()["config"]["feishu_export"] == {"configured": False}


# ══════════════════════════════════════════════════════════════════════
# 11 · 负责人的命令: export-target show / set / clear
# ══════════════════════════════════════════════════════════════════════

def _args(**kw):
    base = {"project": PROJ, "show": False, "set_table": None, "content_column": None, "clear": False}
    return SimpleNamespace(**{**base, **kw})


def test_export_target_set_show_clear_keeps_the_other_settings_and_masks_the_table(capsys):
    db = _db(target=None)
    url = f"https://example.feishu.cn/base/{APP_TOKEN}?table={TABLE_ID}&view=vewSYNTHETIC01"
    assert fx.cli(db, _args(set_table=url, content_column=f" {CONTENT} ")) == 0
    row = db.rows["projects"][0]
    assert isinstance(row["default_params"], str), "仍存成 JSON 字符串"
    params = json.loads(row["default_params"])
    assert params[fx.TARGET_KEY] == TARGET and params["isolation_terms"] == ["示例隔离词"] and "delivery" in params
    shown = capsys.readouterr().out
    _no_secrets(shown)
    assert APP_TOKEN[-4:] in shown and CONTENT in shown and '"written": true' in shown
    assert "config.feishu_export.configured" in shown, "线上的凭证配没配看 /health(这条命令读不到线上的环境变量)"
    assert fx.cli(db, _args(show=True)) == 0
    shown = capsys.readouterr().out
    _no_secrets(shown)
    assert '"written"' not in shown and f"共 {len(APP_TOKEN)} 位" in shown
    assert f'"code": "{fx._target8(TARGET)}"' in shown, "负责人手工删台账要按代号找那张表的那一份"
    assert fx.target_of(db.rows["projects"][0]) == TARGET
    assert fx.cli(db, _args(clear=True)) == 0
    params = json.loads(db.rows["projects"][0]["default_params"])
    assert fx.TARGET_KEY not in params and params["isolation_terms"] == ["示例隔离词"] and "delivery" in params
    assert '"target": null' in capsys.readouterr().out


@pytest.mark.parametrize("table, column", [
    ("https://example.feishu.cn/docx/abc", CONTENT),        # 不是多维表格的地址
    (f"{APP_TOKEN}", CONTENT),                              # 缺 table_id
    (f"{APP_TOKEN}:../{TABLE_ID}", CONTENT),                # 标识里有不该有的字符
    (f"{APP_TOKEN}:{TABLE_ID}", ""),                        # 没给正文列
    (f"{APP_TOKEN}:{TABLE_ID}", "_source_autowriter_version_id"),
])
def test_export_target_refuses_bad_input_without_writing_or_echoing_it(capsys, table, column):
    db = _db(target=None)
    before = db.rows["projects"][0]["default_params"]
    assert fx.cli(db, _args(set_table=table, content_column=column)) == 1
    assert db.rows["projects"][0]["default_params"] == before
    _no_secrets(capsys.readouterr().out)


def test_export_target_accepts_the_short_form_and_reports_a_missing_project(capsys):
    db = _db(target=None)
    assert fx.cli(db, _args(set_table=f"{APP_TOKEN}:{TABLE_ID}", content_column=CONTENT)) == 0
    assert fx.target_of(db.rows["projects"][0]) == TARGET
    capsys.readouterr()
    assert fx.cli(db, _args(project="aaaaaaaa-0000-0000-0000-00000000dead", show=True)) == 1
    assert "项目不存在" in capsys.readouterr().out


def test_export_target_will_not_merge_into_unparseable_settings(capsys):
    db = _db(target=None)
    db.rows["projects"][0]["default_params"] = "{不是 JSON"
    assert fx.cli(db, _args(set_table=f"{APP_TOKEN}:{TABLE_ID}", content_column=CONTENT)) == 1
    assert db.rows["projects"][0]["default_params"] == "{不是 JSON", "拿 {} 去合并会把别的键抹掉"


def test_cli_parser_knows_the_subcommand():
    from deskcore import cli
    assert "export-target" in cli.__doc__
    with pytest.raises(SystemExit):
        cli.main(["export-target", "--project", PROJ])      # show / set / clear 必须给一个


# ══════════════════════════════════════════════════════════════════════
# 12 · 采用数: 排期表里还没发的行不算发出去
# ══════════════════════════════════════════════════════════════════════

def _adoption_db(notes: list[dict]) -> FakeClient:
    links = [{"note_id": "t1", "version_id": "v1", "match_kind": "tv_lineage"},      # 导进排期表, 还没发
             {"note_id": "t2", "version_id": "v2", "match_kind": "tv_lineage"},      # 发了: 有发布时间
             {"note_id": "t3", "version_id": "v3", "match_kind": "tv_lineage"},      # 发了: 只有发布链接
             {"note_id": "t4", "version_id": "v4", "match_kind": "tv_lineage"},      # TV 里查不到这一篇: 照旧算
             {"note_id": "t5", "version_id": "v5", "match_kind": "body_exact"},      # 按内容对上的: 不看
             {"note_id": "t6", "version_id": "v1", "match_kind": "fuzzy"}]           # v1 另有一篇按内容对上的帖
    return FakeClient(rows={"tv_note_links": links, "tv_edit_diffs": [], "truth_vault.notes": notes})


NOTES = [{"note_id": "t1", "publish_time": None, "publish_url": None},
         {"note_id": "t2", "publish_time": "2026-12-01T16:00:00+00:00", "publish_url": None},
         {"note_id": "t3", "publish_time": None, "publish_url": "https://example.com/explore/synthetic"},
         {"note_id": "t5", "publish_time": None, "publish_url": None}]


def test_adoption_does_not_count_a_scheduled_row_that_has_no_publish_info():
    got = store.desk_adoption(_adoption_db(NOTES), ["v1", "v2", "v3", "v4", "v5"])
    assert got["published"] == 5, "v1 靠另一篇按内容对上的帖算发了; 排期表里那一行本身不算"
    assert got["by_version"]["v1"]["note_id"] == "t6" and got["by_version"]["v1"]["match_kind"] == "fuzzy"
    assert got["by_version"]["v5"]["note_id"] == "t5", "按内容对上的不看发布信息"
    db = _adoption_db(NOTES)
    db.rows["tv_note_links"].pop()                          # v1 只剩排期表里那一行
    got = store.desk_adoption(db, ["v1", "v2", "v3", "v4", "v5"])
    assert got["published"] == 4 and "v1" not in got["by_version"]
    assert set(got["by_version"]) == {"v2", "v3", "v4", "v5"}
    tv_reads = [q for q in db.calls if q["table"] == "truth_vault.notes"]
    assert len(tv_reads) == 1 and tv_reads[0]["cols"] == "note_id, publish_time, publish_url", "只取这三列, 不取正文"
    assert set(tv_reads[0]["filters"][0][2]) == {"t1", "t2", "t3", "t4"}, "只问 tv_lineage 的那几篇"


def test_adoption_counts_as_before_when_truth_vault_cannot_be_read_or_nothing_is_lineage():
    class NoTV(FakeClient):
        def schema(self, name):
            raise RuntimeError("truth_vault unreadable")
    db = NoTV(rows=_adoption_db(NOTES).rows)
    db.rows["tv_note_links"].pop()
    assert store.desk_adoption(db, ["v1", "v2", "v3", "v4", "v5"])["published"] == 5, "读不到就照旧都算, 不把数算少"
    plain = FakeClient(rows={"tv_note_links": [{"note_id": "t5", "version_id": "v5", "match_kind": "body_exact"}],
                             "tv_edit_diffs": []})
    assert store.desk_adoption(plain, ["v5"])["published"] == 1
    assert not [q for q in plain.calls if q["table"] == "truth_vault.notes"], "没有 tv_lineage 的对照就不多读这一次"


# ══════════════════════════════════════════════════════════════════════
# 13 · 「撰稿人」一格: 每行写调用者的备注名, 表里缺这一列就建(2026-12-07 / 12-08, docs/deskcore.md §3.49)
# ══════════════════════════════════════════════════════════════════════

WRITER = fx.WRITER_COLUMN
NAME = "示例写手甲"                                         # _export 默认的 by
# 表里已有「撰稿人」文本列时, 一张只有正文列和它的表第一次整批导出回的那一句(手抄的字面值: 写进去了的时候 message 一字
# 不变; 「列已经建好」那一句只说稿件 ID 列, 也和这一格出现之前一字不差)
PLAIN = ("已把 3 篇导进「示例项目」的飞书表: 一篇一行, 正文在「笔记内容」那一列, 每行都带稿件 ID。"
         "(表里原来没有的 6 个稿件 ID 列这次已经建好, 留着不用删。)")
# 表里连「撰稿人」也没有、钥匙有名字时(2026-12-08 起把它一起建上)回的那一句, 同样手抄
PLAIN_WITH_WRITER = ("已把 3 篇导进「示例项目」的飞书表: 一篇一行, 正文在「笔记内容」那一列, 每行都带稿件 ID。"
                     "(表里原来没有的 6 个稿件 ID 列和「撰稿人」列这次已经建好, 留着不用删。)")
ALL_ID_COLUMNS = {c: feishu.TYPE_DATE if c == "_exported_at" else feishu.TYPE_TEXT for c in TV_LINEAGE_COLUMNS}


def _writer_said(why: str, n: int = 3) -> str:
    return f"这 {n} 行的「{WRITER}」没填（{why}）。"


def test_a_text_writer_column_gets_the_callers_name_on_every_row_and_the_reply_is_unchanged(fs, caplog):
    fs.columns[WRITER] = feishu.TYPE_TEXT
    db = _db()
    with caplog.at_level(logging.DEBUG):
        out = _export(db, batch_id=BATCH)
    assert out["status"] == "exported" and out["created"] == 3
    assert [r["fields"][WRITER] for r in fs.records] == [NAME] * 3
    assert all(set(r["fields"]) == {CONTENT, *TV_LINEAGE_COLUMNS, WRITER} for r in fs.records)
    assert fs.n("create_field") == 6 and fs.columns[WRITER] == feishu.TYPE_TEXT, "只建缺的稿件 ID 列, 这一列不动"
    assert out["added_columns"] == list(TV_LINEAGE_COLUMNS)
    assert out["message"] == PLAIN and "writer_not_written" not in out
    assert _ledger(db)[VERS[0]]["by"] == NAME, "台账照旧"
    assert NAME not in caplog.text and NAME not in json.dumps(out, ensure_ascii=False), "名字只进飞书那一格"
    assert "writer=ok" in caplog.text


def test_a_missing_writer_column_is_created_as_text_after_the_id_columns_and_then_filled(fs, caplog):
    """2026-12-08: 表里没有这一列、钥匙有名字, 照缺的 lineage 列建上(文本列, 排在它们后面), 每行写名字。"""
    db = _db()
    with caplog.at_level(logging.DEBUG):
        out = _export(db, batch_id=BATCH)
    assert out["ok"] is True and out["status"] == "exported" and out["created"] == 3
    assert fs.columns[WRITER] == feishu.TYPE_TEXT, "建成文本列"
    assert fs.calls == ["token", "fields", "list_views", *["create_field"] * 7, "batch_create"]
    assert out["added_columns"] == [*TV_LINEAGE_COLUMNS, WRITER], "回包里列出来, 排在稿件 ID 列后面"
    assert [r["fields"][WRITER] for r in fs.records] == [NAME] * 3
    assert out["message"] == PLAIN_WITH_WRITER and "writer_not_written" not in out
    assert _ledger(db)[VERS[0]]["by"] == NAME, "台账照旧"
    assert NAME not in caplog.text and NAME not in json.dumps(out, ensure_ascii=False), "名字只进飞书那一格"
    assert "writer=ok" in caplog.text and "added_columns=7" in caplog.text
    # 再导别的: 这一列在了, 不再建, 照写
    again = _export(_db(), version_ids=[VERS[0]])
    assert again["status"] == "exported" and "added_columns" not in again and "建好" not in again["message"]
    assert fs.n("create_field") == 7 and fs.records[-1]["fields"][WRITER] == NAME


def test_when_only_the_writer_column_is_missing_the_replies_name_just_that_column(fs):
    fs.columns.update(ALL_ID_COLUMNS)
    dry = _export(_db(), batch_id=BATCH, dry_run=True)
    assert dry["would_add_columns"] == [WRITER] and dry["would_write_writer"] is True and fs.n("create_field") == 0
    assert dry["message"] == ("试跑, 飞书里什么都没变: 会在「示例项目」的飞书表里新建 3 行(正文写进「笔记内容」, 带稿件 ID), "
                              "表里缺的「撰稿人」列到时会自动建。")
    out = _export(_db(), batch_id=BATCH)
    assert out["added_columns"] == [WRITER] and fs.n("create_field") == 1 and fs.columns[WRITER] == feishu.TYPE_TEXT
    assert out["message"] == ("已把 3 篇导进「示例项目」的飞书表: 一篇一行, 正文在「笔记内容」那一列, 每行都带稿件 ID。"
                              "(表里原来没有的「撰稿人」列这次已经建好, 留着不用删。)")


def test_the_columns_added_sentence_is_unchanged_for_id_columns_and_names_the_writer_column_apart():
    ids = list(TV_LINEAGE_COLUMNS)
    assert fx._columns_added(ids) == "(表里原来没有的 6 个稿件 ID 列这次已经建好, 留着不用删。)", "只有稿件 ID 列: 原来那一句"
    assert fx._columns_added(ids[:2]) == "(表里原来没有的 2 个稿件 ID 列这次已经建好, 留着不用删。)"
    assert fx._columns_added([*ids, WRITER]) == "(表里原来没有的 6 个稿件 ID 列和「撰稿人」列这次已经建好, 留着不用删。)"
    assert fx._columns_added([WRITER]) == "(表里原来没有的「撰稿人」列这次已经建好, 留着不用删。)"
    assert fx._columns_added([]) == ""


@pytest.mark.parametrize("column", [feishu.TYPE_DATE, 11, 3])
def test_a_writer_column_that_is_not_text_is_not_written_and_not_recreated(fs, caplog, column):
    """日期 / 人员(11)/ 单选(3)列: 一律不写(往这些列里写一个字符串, 飞书可能把整批拒掉), 行照建, 不改类型也不另建。"""
    fs.columns[WRITER] = column
    db = _db()
    with caplog.at_level(logging.DEBUG):
        out = _export(db, batch_id=BATCH)
    assert out["ok"] is True and out["status"] == "exported" and out["created"] == 3
    assert all(set(r["fields"]) == {CONTENT, *TV_LINEAGE_COLUMNS} for r in fs.records), "还是原来那七列"
    assert out["writer_not_written"] == 3 and out["message"] == PLAIN + _writer_said("表里这一列不是文本列")
    assert fs.columns[WRITER] == column and fs.n("create_field") == 6, "已有的不改类型, 也不另建"
    assert out["added_columns"] == list(TV_LINEAGE_COLUMNS)
    assert out["next_step"] == fx.OK_NEXT_STEP and _ledger(db)[VERS[0]]["by"] == NAME
    assert NAME not in caplog.text and NAME not in json.dumps(out, ensure_ascii=False)
    assert "writer=not_text" in caplog.text
    for bad in ("加一列", "建一列", "手动", "自己填"):
        assert bad not in _writer_said("表里这一列不是文本列")


def test_a_content_column_named_like_the_writer_column_is_never_overwritten(fs):
    fs.columns = {WRITER: feishu.TYPE_TEXT}
    db = _db(target={**TARGET, "content_column": WRITER})
    dry = _export(db, batch_id=BATCH, dry_run=True)
    assert dry["would_write_writer"] is False and dry["would_add_columns"] == list(TV_LINEAGE_COLUMNS)
    out = _export(db, batch_id=BATCH)
    assert out["status"] == "exported"
    assert fs.records[0]["fields"][WRITER].startswith("【标题】示例标题一"), "正文列写的还是笔记那一格"
    assert out["writer_not_written"] == 3 and out["message"].endswith(_writer_said("表里这一列是正文列"))
    assert out["added_columns"] == list(TV_LINEAGE_COLUMNS) and fs.n("create_field") == 6, "也不为它另建一列"
    assert fs.columns[WRITER] == feishu.TYPE_TEXT


@pytest.mark.parametrize("by", ["", "   ", "default", "dev"])
def test_without_a_name_on_the_key_the_cell_stays_empty_and_the_ledger_is_as_before(fs, by):
    """钥匙没有备注名(台账里记的是 user <前 8 位>)、单钥匙模式和本地免钥匙模式的占位名: 都不是人名, 不写。"""
    fs.columns[WRITER] = feishu.TYPE_TEXT
    db = _db()
    out = _export(db, batch_id=BATCH, by=by)
    assert out["status"] == "exported" and all(WRITER not in r["fields"] for r in fs.records)
    assert out["writer_not_written"] == 3 and out["message"] == PLAIN + _writer_said("写作台不知道这次是谁导出的")
    assert _ledger(db)[VERS[0]]["by"] == (by.strip() or f"user {ME[:8]}"), "台账照旧"


def test_an_already_submitted_batch_that_creates_the_writer_column_says_so(fs):
    """没名字的那次建了行(不建这一列)、台账没记上; 再用有名字的钥匙导: 先建这一列, 飞书认出同一批不重复建行。
    回包列了这一列, 话里也要说一句(和建行、失败那两路一样), 不然 added_columns 和 message 对不上。"""
    db = _db()
    first = _export(db, batch_id=BATCH, by="")
    assert first["status"] == "exported" and WRITER not in fs.columns
    _batch(db)["params"].pop(fx.LEDGER_KEY)                 # 台账没了(比如那次没记上)
    again = _export(db, batch_id=BATCH)
    assert again["status"] == "already_submitted" and again["created"] == 0 and len(fs.records) == 3
    assert again["added_columns"] == [WRITER] and fs.columns[WRITER] == feishu.TYPE_TEXT
    assert again["message"].endswith("(表里原来没有的「撰稿人」列这次已经建好, 留着不用删。)")


@pytest.mark.parametrize("by", ["", "   ", "default", "dev"])
def test_without_a_name_on_the_key_a_missing_writer_column_is_not_created(fs, caplog, by):
    """没有名字就没有要写的: 不为它建一列(建了也是空的), 行照建, 照实说一句原因。"""
    db = _db()
    with caplog.at_level(logging.DEBUG):
        out = _export(db, batch_id=BATCH, by=by)
    assert out["ok"] is True and out["status"] == "exported" and out["created"] == 3
    assert WRITER not in fs.columns and fs.n("create_field") == 6 and out["added_columns"] == list(TV_LINEAGE_COLUMNS)
    assert all(set(r["fields"]) == {CONTENT, *TV_LINEAGE_COLUMNS} for r in fs.records)
    assert out["writer_not_written"] == 3 and out["message"] == PLAIN + _writer_said("写作台不知道这次是谁导出的")
    assert "writer=no_name" in caplog.text
    dry = _export(_db(), batch_id=BATCH, by=by, dry_run=True)
    assert dry["would_write_writer"] is False and WRITER not in dry["would_add_columns"]
    assert dry["message"].endswith(f"这 3 行的「{WRITER}」不会填（写作台不知道这次是谁导出的）。")


def test_the_placeholder_names_are_the_ones_identity_gives(monkeypatch):
    from deskcore import identity
    key = "k-single-0123456789abcdefFAKE"                  # 测试里现编的, 不是任何真钥匙
    monkeypatch.delenv("DESKCORE_KEYS", raising=False)
    monkeypatch.setenv("DESKCORE_API_KEY", key)
    monkeypatch.setenv("DESKCORE_DEFAULT_USER_ID", ME)
    assert identity.resolve(key).name in fx._NOT_A_NAME, "单钥匙模式"
    monkeypatch.delenv("DESKCORE_API_KEY")
    monkeypatch.setenv("DESKCORE_ALLOW_ANONYMOUS", "1")
    assert identity.resolve(None).name in fx._NOT_A_NAME, "本地免钥匙模式"


def test_dry_run_says_the_missing_writer_column_would_be_created_and_filled(fs):
    out = _export(_db(), batch_id=BATCH, dry_run=True)
    assert out["status"] == "dry_run" and fs.records == [] and list(fs.columns) == [CONTENT], "试跑不建列"
    assert out["would_add_columns"] == [*TV_LINEAGE_COLUMNS, WRITER] and out["would_write_writer"] is True
    assert "writer_not_written" not in out
    assert out["message"] == ("试跑, 飞书里什么都没变: 会在「示例项目」的飞书表里新建 3 行(正文写进「笔记内容」, 带稿件 ID), "
                              "表里缺的 6 个稿件 ID 列和「撰稿人」列到时会自动建。")


@pytest.mark.parametrize("column, why", [(feishu.TYPE_TEXT, None), (3, "表里这一列不是文本列")])
def test_dry_run_says_whether_it_would_fill_an_existing_writer_column(fs, column, why):
    fs.columns[WRITER] = column
    out = _export(_db(), batch_id=BATCH, dry_run=True)
    assert out["status"] == "dry_run" and fs.records == [] and "batch_create" not in fs.calls
    assert out["would_write_writer"] is (why is None) and ("writer_not_written" in out) is (why is not None)
    assert out["would_add_columns"] == list(TV_LINEAGE_COLUMNS), "已有的这一列不另建"
    assert (WRITER in out["message"]) is (why is not None)
    if why:
        assert out["message"].endswith(f"这 3 行的「{WRITER}」不会填（{why}）。")
    else:
        assert out["message"] == ("试跑, 飞书里什么都没变: 会在「示例项目」的飞书表里新建 3 行(正文写进「笔记内容」, "
                                  "带稿件 ID), 表里缺的 6 个稿件 ID 列到时会自动建。"), "只缺稿件 ID 列: 和原来一字不差"


def test_a_failure_creating_the_writer_column_stops_the_export_like_an_id_column_failure(fs, caplog):
    """建「撰稿人」这一列被飞书拒了: 同建 lineage 列失败(第 9 节), 一行不建、不记台账、照那一类错误说, 回包列出已经建好的。"""
    fs.script["create_field"] = [None] * 6 + [{"code": 91403, "msg": "Forbidden"}]
    db = _db()
    with caplog.at_level(logging.DEBUG):
        out = _export(db, batch_id=BATCH)
    assert out["ok"] is False and out["status"] == "feishu_error" and out["created"] == 0
    assert out["feishu_kind"] == feishu.KIND_PERMISSION and out["feishu_step"] == "create_field"
    assert fs.n("create_field") == 7 and fs.n("batch_create") == 0 and fs.records == []
    assert WRITER not in fs.columns and out["added_columns"] == list(TV_LINEAGE_COLUMNS)
    assert out["message"] == fx.MSG_FEISHU[feishu.KIND_PERMISSION] + PLAIN[PLAIN.index("(表里"):], "建好的只有稿件 ID 列"
    assert out["next_step"] == fx.FAIL_NEXT_STEP and _ledger(db) == {} and _pending(db) == [], "建列失败不是不确定"
    assert NAME not in caplog.text and NAME not in json.dumps(out, ensure_ascii=False)
    # 负责人处理好之后再导: 只差这一列, 建上再建行
    again = _export(db, batch_id=BATCH)
    assert again["status"] == "exported" and again["added_columns"] == [WRITER]
    assert [r["fields"][WRITER] for r in fs.records] == [NAME] * 3


def test_the_idempotency_key_and_ledger_do_not_depend_on_the_writer_cell(fs):
    """同样这几版: 表里有这一列、缺了现建、不是文本列不写, 算出的是同一个幂等键、记的是同一份台账。"""
    tokens, ledgers = [], []
    for column in (feishu.TYPE_TEXT, None, 3):
        fs.columns = {CONTENT: feishu.TYPE_TEXT, **({WRITER: column} if column is not None else {})}
        fs.records.clear()
        fs.seen_tokens.clear()
        db = _db()
        _export(db, batch_id=BATCH)
        assert fs.columns[WRITER] == (column or feishu.TYPE_TEXT) and len(fs.records) == 3
        tokens.append(set(fs.seen_tokens))
        ledgers.append(_ledger(db))
    assert tokens[0] == tokens[1] == tokens[2]
    assert ledgers[0] == ledgers[1] == ledgers[2], "台账一样(假飞书清空后行号从头编)"


def test_when_feishu_recognises_the_batch_the_reply_and_log_say_nothing_about_the_writer_cell(fs, caplog):
    """飞书按幂等键认出同一批、这次没建行(台账没了再导): 表里那一格是前一次建行时的样子, 回包不提它, 日志记 writer=-。"""
    fs.columns[WRITER] = 3                                  # 单选列: 不写, 第一次照说一句
    db = _db()
    assert "writer_not_written" in _export(db, batch_id=BATCH)
    _batch(db)["params"].pop(fx.LEDGER_KEY)
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        again = _export(db, batch_id=BATCH)
    assert again["status"] == "already_submitted" and len(fs.records) == 3
    assert "writer_not_written" not in again and WRITER not in again["message"]
    assert "writer=-" in caplog.text and "writer=not_text" not in caplog.text


def test_a_failed_create_keeps_the_name_out_of_the_logs_and_the_reply(fs, caplog):
    fs.columns[WRITER] = feishu.TYPE_TEXT
    fs.script["batch_create"] = [{"code": 1254045, "msg": "FieldNameNotFound"}]
    with caplog.at_level(logging.DEBUG):
        out = _export(_db(), batch_id=BATCH)
        dry = _export(_db(), batch_id=BATCH, dry_run=True)
    assert out["status"] == "feishu_error" and fs.records == [] and dry["would_write_writer"] is True
    for text in (caplog.text, json.dumps(out, ensure_ascii=False), json.dumps(dry, ensure_ascii=False)):
        assert NAME not in text


@pytest.mark.parametrize("state", ["text", "missing", "not_text"])
def test_with_a_cover_text_too_each_cell_follows_its_own_rule_and_the_writer_sentence_comes_first(fs, state):
    parts = [dict(p) for p in PARTS]
    parts[0][delivery.COVER_FIELD] = "示例封面大字"
    db = _db(batch_params={"source": "deskcore",
                           core.DELIVERY_PARTS_KEY: {"order": list(VERS), "parts": dict(zip(VERS, parts))}})
    if state == "text":
        fs.columns[WRITER] = fs.columns[delivery.COVER_LABEL] = feishu.TYPE_TEXT
    elif state == "not_text":
        fs.columns[WRITER] = 3
    out = _export(db, batch_id=BATCH)
    assert out["status"] == "exported" and out["created"] == 3
    cover_said = f"这 1 篇的{delivery.COVER_LABEL}没写进飞书（表里没有这一列），交付稿和页面里有。"
    if state == "text":
        assert fs.records[0]["fields"][WRITER] == NAME and fs.records[0]["fields"][delivery.COVER_LABEL] == "示例封面大字"
        assert out["message"] == PLAIN
    elif state == "missing":
        assert fs.records[0]["fields"][WRITER] == NAME and delivery.COVER_LABEL not in fs.columns, "封面文案那一列照旧不建"
        assert out["message"] == PLAIN_WITH_WRITER + cover_said
    else:
        assert out["message"] == PLAIN + _writer_said("表里这一列不是文本列") + cover_said


# ══════════════════════════════════════════════════════════════════════
# 14 · 导出前核验对外视图(帖子清单*)与只读核查模板(Task A · P0)
# ══════════════════════════════════════════════════════════════════════

def _shared_columns(*, with_cover: bool = False, with_writer: bool = True) -> dict:
    cols = {"序号": feishu.TYPE_TEXT, CONTENT: feishu.TYPE_TEXT}
    if with_cover:
        cols[delivery.COVER_LABEL] = feishu.TYPE_TEXT
    cols.update(ALL_ID_COLUMNS)
    if with_writer:
        cols[WRITER] = feishu.TYPE_TEXT
    return cols


def _fid_of(fs: FakeFeishu, name: str) -> str:
    return fs.field_ids[name] if name in fs.field_ids else f"fld{list(fs.columns).index(name):04d}"


def test_brand_view_matching_strips_whitespace_and_skips_form_views():
    assert exporter.is_brand_view({"view_id": "vew1", "view_name": "帖子清单", "view_type": "grid"}) is True
    assert exporter.is_brand_view({"view_id": "vew2", "view_name": "  帖子清单 12 月  ", "view_type": "kanban"}) is True
    assert exporter.is_brand_view({"view_id": "vew3", "view_name": "帖子清单", "view_type": "form"}) is False
    assert exporter.is_brand_view({"view_id": "vew4", "view_name": "对外帖子清单", "view_type": "grid"}) is False
    assert exporter.is_brand_view({"view_id": "vew5", "view_name": "全部排期", "view_type": "grid"}) is False


def test_shared_view_hides_all_sensitive_columns_merges_existing_hidden_preserves_filters_sorts_and_rereads(fs, caplog):
    fs.columns = _shared_columns(with_cover=True)
    filter_before = {
        "conjunction": "and",
        "conditions": [{"field_id": "fld0000", "operator": "isNotEmpty", "value": [], "condition_id": "cond01"}],
    }
    sort_before = [{"field_id": "fld0000", "desc": True}]
    fs.views = [
        {"view_id": "vewAll", "view_name": "全部排期", "view_type": "grid", "property": {"hidden_fields": []}},
        {"view_id": "vewForm", "view_name": "帖子清单提交表单", "view_type": "form", "property": {}},
        {
            "view_id": "vewBrand",
            "view_name": " 帖子清单 12 月 ",
            "view_type": "grid",
            "property": {
                "hidden_fields": ["fldCustomOld"],
                "filter_info": filter_before,
                "sort_info": sort_before,
                "hierarchy_config": {"field_id": "fld0000"},
            },
        },
    ]
    parts = [dict(p) for p in PARTS]
    parts[0][delivery.COVER_FIELD] = "示例封面大字"
    db = _db(batch_params={"source": "deskcore",
                           core.DELIVERY_PARTS_KEY: {"order": list(VERS), "parts": dict(zip(VERS, parts))}})
    with caplog.at_level(logging.DEBUG):
        out = _export(db, batch_id=BATCH)
    assert out["ok"] is True and out["status"] == "exported" and out["created"] == 3
    assert len(fs.records) == 3 and set(_ledger(db)) == set(VERS)
    # 仅 PATCH 受保护的非表单视图, 且写完立即回读核对一次(before + after 共 2 次 get_view)
    assert [vid for vid, _ in fs.patch_payloads] == ["vewBrand"]
    assert fs.n("get_view") == 2 and fs.n("patch_view") == 1 and fs.n("create_field") == 0
    brand_prop = next(v for v in fs.views if v["view_id"] == "vewBrand")["property"]
    sensitive_fids = [_fid_of(fs, c) for c in (*TV_LINEAGE_COLUMNS, WRITER)]
    assert brand_prop["hidden_fields"] == ["fldCustomOld", *sensitive_fids], "保留旧隐藏列并增量加上全部内部敏感列"
    assert _fid_of(fs, CONTENT) not in brand_prop["hidden_fields"], "正文列保持可见"
    assert _fid_of(fs, delivery.COVER_LABEL) not in brand_prop["hidden_fields"], "封面文案列保持可见"
    assert brand_prop["filter_info"] == filter_before and brand_prop["sort_info"] == sort_before
    assert brand_prop["hierarchy_config"] == {"field_id": "fld0000"}
    assert next(v for v in fs.views if v["view_id"] == "vewAll")["property"] == {"hidden_fields": []}
    _no_secrets(json.dumps(out, ensure_ascii=False), caplog.text)
    # 后续导出(所有敏感列已在对外视图中藏好, 即使调用者无备注名): 不再多余发 PATCH, 仍正常导出
    db2 = _db()
    out2 = _export(db2, version_ids=[VERS[0]], by="")
    assert out2["ok"] is True and out2["status"] == "exported" and fs.n("patch_view") == 1


def test_existing_writer_column_is_still_hidden_when_caller_has_no_name_and_content_writer_is_preserved(fs):
    """表内已有「撰稿人」列而本次调用者无名字(by='')时, 旧列仍可能含历史内部数据, 必须照藏;
    但若该表把 content_column 配成了「撰稿人」, 则它是合法可见正文列, 不得误藏。"""
    fs.columns = _shared_columns(with_writer=True)
    fs.views = [{"view_id": "vewBrand", "view_name": "帖子清单", "view_type": "grid", "property": {"hidden_fields": []}}]
    out = _export(_db(), version_ids=[VERS[0]], by="")
    assert out["ok"] is True and out["status"] == "exported"
    hidden = set(fs.views[0]["property"]["hidden_fields"])
    assert _fid_of(fs, WRITER) in hidden, "即使本次不写撰稿人, 表内既有撰稿人列仍须隐藏"

    fs2 = FakeFeishu(columns={"序号": feishu.TYPE_TEXT, WRITER: feishu.TYPE_TEXT, **ALL_ID_COLUMNS},
                     views=[{"view_id": "vewB", "view_name": "帖子清单", "view_type": "grid", "property": {}}])
    db2 = _db(target={**TARGET, "content_column": WRITER})
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(feishu, "send", fs2.send)
        mp.setattr(feishu, "RETRY_PAUSE_SEC", 0)
        out2 = _export(db2, version_ids=[VERS[0]])
    assert out2["ok"] is True and out2["status"] == "exported"
    hidden2 = set(fs2.views[0]["property"]["hidden_fields"])
    assert _fid_of(fs2, WRITER) not in hidden2, "正文列恰好叫撰稿人时属于合法可见业务列"
    assert {_fid_of(fs2, c) for c in TV_LINEAGE_COLUMNS} <= hidden2


def test_multipage_fields_and_multipage_views_paginate_completely_before_writing(fs):
    fs.columns = _shared_columns()
    fs.page_size = 2
    fs.view_page_size = 2
    fs.views = [
        {"view_id": "vew1", "view_name": "内部一", "view_type": "grid", "property": {}},
        {"view_id": "vew2", "view_name": "内部二", "view_type": "grid", "property": {}},
        {"view_id": "vew3", "view_name": "帖子清单表单", "view_type": "form", "property": {}},
        {"view_id": "vew4", "view_name": "内部三", "view_type": "grid", "property": {}},
        {"view_id": "vew5", "view_name": "  帖子清单 第3页 ", "view_type": "grid", "property": {"hidden_fields": []}},
    ]
    out = _export(_db(), batch_id=BATCH)
    assert out["ok"] is True and out["status"] == "exported" and len(fs.records) == 3
    assert fs.n("fields") == 5 and fs.n("list_views") == 3
    assert [vid for vid, _ in fs.patch_payloads] == ["vew5"]
    assert set(fs.views[4]["property"]["hidden_fields"]) == {_fid_of(fs, c) for c in (*TV_LINEAGE_COLUMNS, WRITER)}


@pytest.mark.parametrize("bad_pages", [
    [{"code": 0, "data": {"items": [{"view_id": "vew1", "view_name": "内部", "view_type": "grid"}],
                          "has_more": True, "page_token": ""}}],
    [
        {"code": 0, "data": {"items": [{"view_id": "vew1", "view_name": "内部", "view_type": "grid"}],
                             "has_more": True, "page_token": "tokA"}},
        {"code": 0, "data": {"items": [{"view_id": "vew2", "view_name": "内部2", "view_type": "grid"}],
                             "has_more": True, "page_token": "tokB"}},
        {"code": 0, "data": {"items": [{"view_id": "vew3", "view_name": "内部3", "view_type": "grid"}],
                             "has_more": True, "page_token": "tokA"}},
    ],
])
def test_incomplete_or_cyclic_view_pagination_refuses_export_with_zero_writes(fs, bad_pages):
    fs.columns = _shared_columns()
    fs.script["list_views"] = list(bad_pages)
    db = _db()
    out = _export(db, batch_id=BATCH)
    assert out["ok"] is False and out["status"] == "feishu_error" and out["feishu_step"] == "list_views"
    assert fs.n("batch_create") == 0 and fs.records == [] and _ledger(db) == {} and _pending(db) == []


def test_multiple_protected_views_all_hidden_or_refused_if_any_fails_or_races(fs):
    fs.columns = _shared_columns()
    fs.views = [
        {"view_id": "vewNov", "view_name": "帖子清单 11 月", "view_type": "grid", "property": {"hidden_fields": ["fldKeep1"]}},
        {"view_id": "vewAll", "view_name": "全部", "view_type": "grid", "property": {}},
        {"view_id": "vewDec", "view_name": "帖子清单 12 月", "view_type": "grid", "property": {"hidden_fields": ["fldKeep2"]}},
    ]
    db = _db()
    out = _export(db, version_ids=[VERS[0]])
    assert out["ok"] is True and out["status"] == "exported" and len(fs.records) == 1
    assert [vid for vid, _ in fs.patch_payloads] == ["vewNov", "vewDec"]
    need = {_fid_of(fs, c) for c in (*TV_LINEAGE_COLUMNS, WRITER)}
    assert need < set(fs.views[0]["property"]["hidden_fields"]) and "fldKeep1" in fs.views[0]["property"]["hidden_fields"]
    assert need < set(fs.views[2]["property"]["hidden_fields"]) and "fldKeep2" in fs.views[2]["property"]["hidden_fields"]

    # 第二个保护视图 PATCH 被拒(91403): 整单拒绝写行, 0 行写入、0 台账、0 假待办
    fs.views[0]["property"]["hidden_fields"] = []
    fs.views[2]["property"]["hidden_fields"] = []
    fs.script["patch_view"] = [None, {"code": 91403, "msg": "permission denied"}]
    denied = _export(db, version_ids=[VERS[1]])
    assert denied["ok"] is False and denied["status"] == "feishu_error" and denied["feishu_step"] == "patch_view"
    assert len(fs.records) == 1 and VERS[1] not in _ledger(db) and _pending(db) == []

    # 跨服务并发: PATCH 第二个视图期间, 第一个视图被其他服务改回可见 → 写前终核拦截, 拒绝写行
    fs.views[0]["property"]["hidden_fields"] = []
    fs.views[2]["property"]["hidden_fields"] = []

    def race_first_view(vid, _view):
        if vid == "vewDec":
            fs.views[0]["property"]["hidden_fields"] = []

    fs.on_after_patch = race_first_view
    raced = _export(db, version_ids=[VERS[1]])
    assert raced["ok"] is False and raced["status"] == "brand_view_verify_failed"
    assert len(fs.records) == 1 and VERS[1] not in _ledger(db) and _pending(db) == []


@pytest.mark.parametrize("explicit_primary", [False, True])
def test_sensitive_column_as_primary_column_is_refused_before_patch_and_write(fs, explicit_primary):
    if explicit_primary:
        fs.columns = _shared_columns()
        fs.primary_column = "_ai_engine"
    else:
        # 假件不显式传 is_primary 时, 表的第一列即飞书无法隐藏的索引首列
        fs.columns = {"_source_autowriter_project_id": feishu.TYPE_TEXT, CONTENT: feishu.TYPE_TEXT,
                      **{k: v for k, v in ALL_ID_COLUMNS.items() if k != "_source_autowriter_project_id"},
                      WRITER: feishu.TYPE_TEXT}
    fs.views = [{"view_id": "vewBrand", "view_name": "帖子清单", "view_type": "grid", "property": {}}]
    db = _db()
    out = _export(db, batch_id=BATCH)
    assert out["ok"] is False and out["status"] == "brand_view_primary_column"
    assert "第一列" in out["message"] and "负责人" in out["message"]
    assert fs.n("patch_view") == 0 and fs.n("batch_create") == 0
    assert fs.records == [] and _ledger(db) == {} and _pending(db) == []


def test_empty_field_id_on_sensitive_column_is_refused_before_patch_and_write(fs):
    fs.columns = _shared_columns()
    fs.field_ids["_ai_engine"] = ""
    fs.views = [{"view_id": "vewBrand", "view_name": "帖子清单", "view_type": "grid", "property": {}}]
    db = _db()
    out = _export(db, batch_id=BATCH)
    assert out["ok"] is False and out["status"] == "brand_view_field_id_missing"
    assert "字段编号" in out["message"] and fs.n("patch_view") == 0 and fs.n("batch_create") == 0
    assert fs.records == [] and _ledger(db) == {} and _pending(db) == []


@pytest.mark.parametrize("tamper", ["unhide", "drop_filter", "drop_sort"])
def test_concurrent_reexposure_or_filter_sort_tampering_after_patch_refuses_export(fs, tamper):
    fs.columns = _shared_columns()
    fs.views = [{
        "view_id": "vewBrand",
        "view_name": "帖子清单",
        "view_type": "grid",
        "property": {
            "hidden_fields": ["fldOld"],
            "filter_info": {"conjunction": "and",
                            "conditions": [{"field_id": "fld0000", "operator": "is", "value": ["1"], "condition_id": "c1"}]},
            "sort_info": [{"field_id": "fld0000", "desc": False}],
        },
    }]

    def corrupt(_vid, view):
        if tamper == "unhide":
            view["property"]["hidden_fields"] = ["fldOld"]
        elif tamper == "drop_filter":
            view["property"]["filter_info"] = None
        else:
            view["property"]["sort_info"] = [{"field_id": "fld0000", "desc": True}]

    fs.on_after_patch = corrupt
    db = _db()
    out = _export(db, batch_id=BATCH)
    assert out["ok"] is False and out["status"] == "brand_view_verify_failed"
    assert fs.n("patch_view") == 1 and fs.n("batch_create") == 0
    assert fs.records == [] and _ledger(db) == {} and _pending(db) == []


def test_condition_id_regeneration_passes_reread_and_transient_conflict_rereads_fresh_property(fs):
    """飞书在 PATCH 后重分配 condition_id 但筛选语义不变时应通过; 写冲突重试前必须重读最新 property 再合并。"""
    fs.columns = _shared_columns()
    fs.views = [{
        "view_id": "vewBrand",
        "view_name": "帖子清单",
        "view_type": "grid",
        "property": {
            "hidden_fields": ["fldKeepA"],
            "filter_info": {"conjunction": "and",
                            "conditions": [{"field_id": "fld0000", "operator": "is", "value": ["甲"], "condition_id": "old_cid"}]},
        },
    }]
    # 第一次 PATCH 遇到写冲突(1254291), 期间另一处给该视图新增了隐藏列 fldConcurrent 与排序 sort_info
    real_send = fs.send
    conflict_fired = {"done": False}

    def send_with_conflict(method, url, headers, body, timeout):
        if method == "PATCH" and "/views/vewBrand" in url and not conflict_fired["done"]:
            conflict_fired["done"] = True
            fs.calls.append("patch_view")
            fs.views[0]["property"]["hidden_fields"].append("fldConcurrent")
            fs.views[0]["property"]["sort_info"] = [{"field_id": "fld0000", "desc": True}]
            return 200, {"code": 1254291, "msg": "Write conflict"}
        return real_send(method, url, headers, body, timeout)

    fs.on_after_patch = lambda _vid, view: view["property"]["filter_info"]["conditions"][0].update(condition_id="new_cid")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(feishu, "send", send_with_conflict)
        out = _export(_db(), batch_id=BATCH)
    assert out["ok"] is True and out["status"] == "exported" and len(fs.records) == 3
    prop = fs.views[0]["property"]
    assert "fldKeepA" in prop["hidden_fields"] and "fldConcurrent" in prop["hidden_fields"]
    assert prop["sort_info"] == [{"field_id": "fld0000", "desc": True}]


@pytest.mark.parametrize("only_writer_missing", [False, True])
def test_missing_sensitive_columns_on_protected_view_refuses_before_create_field_and_dry_run_never_mutates(
        fs, only_writer_missing):
    fs.columns = {"序号": feishu.TYPE_TEXT, CONTENT: feishu.TYPE_TEXT, **(ALL_ID_COLUMNS if only_writer_missing else {})}
    before_cols = dict(fs.columns)
    fs.views = [{"view_id": "vewBrand", "view_name": "帖子清单", "view_type": "grid",
                 "property": {"hidden_fields": ["fld0001"]}}]
    db = _db()
    dry = _export(db, batch_id=BATCH, dry_run=True)
    assert dry["ok"] is False and dry["status"] == "brand_view_missing_columns"
    assert fs.n("create_field") == 0 and fs.n("patch_view") == 0 and fs.n("batch_create") == 0
    assert fs.columns == before_cols

    out = _export(db, batch_id=BATCH)
    assert out["ok"] is False and out["status"] == "brand_view_missing_columns"
    assert fs.n("create_field") == 0 and fs.n("patch_view") == 0 and fs.n("batch_create") == 0
    assert fs.columns == before_cols and fs.records == [] and _ledger(db) == {} and _pending(db) == []


def test_dry_run_on_shared_table_with_existing_visible_columns_never_patches_views_or_writes_rows(fs):
    fs.columns = _shared_columns()
    fs.views = [{"view_id": "vewBrand", "view_name": "帖子清单", "view_type": "grid",
                 "property": {"hidden_fields": ["fld0001"]}}]
    db = _db()
    out = _export(db, batch_id=BATCH, dry_run=True)
    assert out["ok"] is True and out["status"] == "dry_run" and out["would_create"] == 3
    assert fs.n("list_views") == 1 and fs.n("get_view") == 1
    assert fs.n("patch_view") == 0 and fs.n("create_field") == 0 and fs.n("batch_create") == 0
    assert fs.views[0]["property"]["hidden_fields"] == ["fld0001"], "dry_run 绝不改动视图"
    assert fs.records == [] and _ledger(db) == {}


def test_in_doubt_submission_preserves_pending_state_across_view_failure_and_resumes_idempotently(fs):
    fs.columns = _shared_columns()
    fs.views = [{"view_id": "vewBrand", "view_name": "帖子清单", "view_type": "grid", "property": {"hidden_fields": []}}]
    db = _db()
    _lose_the_reply(fs)
    first = _export(db, version_ids=[VERS[0], VERS[1]])
    assert first["ok"] is False and first["status"] == "feishu_error"
    assert len(fs.records) == 2 and _pending(db) == [_held(VERS[:2])] and _ledger(db) == {}

    # 悬着未核期间换重叠子集: 先被 pending_first 拦下, 绝不盲发新批次
    overlap = _export(db, version_ids=[VERS[1], VERS[2]])
    assert overlap["ok"] is False and overlap["status"] == "pending_first"
    assert overlap["retry_version_ids"] == VERS[:2] and len(fs.records) == 2

    # 原样重试悬着的那一组时恰逢视图被外部改露且 PATCH 无权限: 保留原有 pending 记录、提示先看表、不盲建也不清账
    fs.views[0]["property"]["hidden_fields"] = []
    fs.script["patch_view"] = [{"code": 91403, "msg": "permission denied"}]
    blocked = _export(db, version_ids=VERS[:2])
    assert blocked["ok"] is False and blocked["status"] == "feishu_error" and blocked["feishu_step"] == "patch_view"
    assert blocked["message"].endswith(fx.MSG_UNSETTLED) and blocked["next_step"] == fx.LOOK_FIRST_NEXT_STEP
    assert _pending(db) == [_held(VERS[:2])] and len(fs.records) == 2

    # 视图权限恢复后按同一组幂等续作: 隐藏核对通过 → client_token 命中幂等键 → 清掉 pending 且零重复建行
    resumed = _export(db, version_ids=VERS[:2])
    assert resumed["ok"] is True and resumed["status"] == "already_submitted"
    assert len(fs.records) == 2 and _pending(db) == [] and set(_ledger(db)) == set(VERS[:2])


def test_read_only_target_audit_is_offline_by_default_sanitized_and_never_mutates_when_probing(fs, capsys):
    db = _db()
    # 新增第二个项目指向第二张目标表, 且第一张表已有导出台账记录
    t2 = {"app_token": APP_TOKEN, "table_id": TABLE_2, "content_column": CONTENT}
    db.rows["projects"][1]["default_params"] = json.dumps({fx.TARGET_KEY: t2}, ensure_ascii=False)
    t1_code, t2_code = fx._target8(TARGET), fx._target8(t2)
    _batch(db)["params"][fx.LEDGER_KEY] = {"rows": {t1_code: {VERS[0]: {"record_id": "recFAKE0001", "at": AT, "by": "甲"}}}}

    # 1. 默认 probe_feishu=False: 完全离线, 零飞书请求, 脱敏输出且无任何表标识 / 品牌名 / UUID
    offline = fx.audit_configured_targets(db, lc_codes={t1_code}, at=AT)
    assert len(offline) == 2 and fs.calls == []
    by_code = {r["target_code"]: r for r in offline}
    assert by_code[t1_code]["batch_ledger_covered"] == "已覆盖" and by_code[t1_code]["lc_patrol_registered"] == "已登记"
    assert by_code[t2_code]["batch_ledger_covered"] == "未见导出记录" and by_code[t2_code]["lc_patrol_registered"] == "未登记"
    assert all(r["permission"] == "未知" and r["actual_share_scope"] == "未知" and r["conclusion"] == "暂停并核查"
               for r in offline)
    md = fx.format_audit_markdown(offline)
    _no_secrets(md, json.dumps(offline, ensure_ascii=False))
    for private_text in ("示例项目", "示例品牌", "别人的项目", "别的品牌", PROJ, THEIRS):
        assert private_text not in md

    # 2. 显式只读探测 probe_feishu=True: 只发 GET(token/fields/list_views/get_view), 绝不建列/PATCH/写行
    fs.columns = _shared_columns()
    fs.views = [{"view_id": "vewBrand", "view_name": "帖子清单", "view_type": "grid", "property": {"hidden_fields": []}}]
    probed = fx.audit_configured_targets(db, project_id=PROJ, probe_feishu=True, at=AT)
    assert len(probed) == 1
    row = probed[0]
    assert row["permission"] == "只读可达" and row["actual_share_scope"] == "未知"
    assert row["protected_view_count"] == 1 and row["visible_sensitive_count"] == 7
    assert row["missing_columns"] == "否" and row["is_primary_sensitive"] == "否"
    assert row["conclusion"] == "需整改"
    assert set(fs.calls) <= {"token", "fields", "list_views", "get_view"}
    assert not (set(fs.calls) & {"create_field", "patch_view", "batch_create"})

    # 即便没有帖子清单视图, 也不能仅凭空视图列表自动判定为确认私有/安全
    fs.views = []
    no_view = fx.audit_configured_targets(db, project_id=PROJ, probe_feishu=True, at=AT)[0]
    assert no_view["protected_view_count"] == 0 and no_view["actual_share_scope"] == "未知"
    assert no_view["conclusion"] == "待核实分享范围"

    # CLI export-target --audit --all 默认离线只读输出
    fs.calls.clear()
    from deskcore import cli as cli_mod
    assert fx.cli(db, SimpleNamespace(audit=True, all=True, project=None, probe_feishu=False)) == 0
    cli_out = capsys.readouterr().out
    assert "目标 01" in cli_out and "目标 02" in cli_out and fs.calls == []
    _no_secrets(cli_out)
    assert "export-target" in cli_mod.__doc__


@pytest.mark.parametrize("bad_view_reply", [
    {"code": 0, "data": {}},
    {"code": 0, "data": {"items": None, "has_more": False}},
    {"code": 0, "data": {"items": []}},
    {"code": 0, "data": {"items": [{"view_id": "vew1", "view_type": "grid"}], "has_more": False}},
    {"code": 0, "data": {"items": [{"view_id": "vew1", "view_name": "   ", "view_type": "grid"}], "has_more": False}},
    {"code": 0, "data": {"items": [{"view_id": "vew1", "view_name": "帖子清单", "view_type": ""}], "has_more": False}},
])
def test_incomplete_view_list_payloads_refuse_export_instead_of_assuming_no_views(fs, bad_view_reply):
    """list_views 返回缺 items / items=null / 缺 has_more / 缺 view_name 或 view_type 时必须拒写, 严禁当成无对外视图放行。"""
    fs.columns = _shared_columns()
    fs.script["list_views"] = [bad_view_reply]
    db = _db()
    out = _export(db, batch_id=BATCH)
    assert out["ok"] is False and out["status"] == "feishu_error" and out["feishu_step"] == "list_views"
    assert fs.n("create_field") == 0 and fs.n("batch_create") == 0
    assert fs.records == [] and _ledger(db) == {} and _pending(db) == []


@pytest.mark.parametrize("tamper", ["none", "drop_old_hidden", "drop_filter", "change_sort"])
def test_uncertain_timed_out_patch_verifies_original_pre_patch_properties_on_retry(fs, tamper):
    """首次 PATCH 已在服务端生效但响应超时时, 重试重读发现目标列已隐藏仍须核对首次 PATCH 前的旧隐藏列、筛选和排序。"""
    fs.columns = _shared_columns()
    fs.views = [{
        "view_id": "vewBrand",
        "view_name": "帖子清单",
        "view_type": "grid",
        "property": {
            "hidden_fields": ["fldLegacyHidden"],
            "filter_info": {"conjunction": "and",
                            "conditions": [{"field_id": "fld0000", "operator": "is", "value": ["1"], "condition_id": "c1"}]},
            "sort_info": [{"field_id": "fld0000", "desc": False}],
        },
    }]
    real_send = fs.send
    timed_out = {"done": False}

    def send_apply_then_timeout(method, url, headers, body, timeout):
        if method == "PATCH" and "/views/vewBrand" in url and not timed_out["done"]:
            timed_out["done"] = True
            real_send(method, url, headers, body, timeout)
            prop = fs.views[0]["property"]
            if tamper == "drop_old_hidden":
                prop["hidden_fields"] = [fid for fid in prop["hidden_fields"] if fid != "fldLegacyHidden"]
            elif tamper == "drop_filter":
                prop["filter_info"] = None
            elif tamper == "change_sort":
                prop["sort_info"] = [{"field_id": "fld0000", "desc": True}]
            raise TimeoutError("simulated patch response timeout after apply")
        return real_send(method, url, headers, body, timeout)

    db = _db()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(feishu, "send", send_apply_then_timeout)
        out = _export(db, batch_id=BATCH)

    if tamper == "none":
        assert out["ok"] is True and out["status"] == "exported" and len(fs.records) == 3
    else:
        assert out["ok"] is False and out["status"] == "brand_view_verify_failed"
        assert fs.n("batch_create") == 0 and fs.records == [] and _ledger(db) == {}


def test_audit_configured_targets_normalizes_json_string_batch_params():
    """历史批次的 batches.params 为 JSON 字符串时, audit_configured_targets 仍须准确识别已导出台账和仅历史台账目标。"""
    db = _db()
    t1_code = fx._target8(TARGET)
    orphan_code = "deadbeef"
    db.rows["batches"][0]["params"] = json.dumps({
        "source": "deskcore",
        fx.LEDGER_KEY: {
            "rows": {t1_code: {VERS[0]: {"record_id": "recFAKE0001", "at": AT, "by": "甲"}}},
            "pending": [{"target": orphan_code, "token": "tok", "versions": [VERS[1]], "at": AT}],
        },
    }, ensure_ascii=False)
    audited = fx.audit_configured_targets(db, at=AT)
    by_code = {r["target_code"]: r for r in audited}
    assert by_code[t1_code]["batch_ledger_covered"] == "已覆盖"
    assert orphan_code in by_code and by_code[orphan_code]["batch_ledger_covered"] == "已覆盖"


