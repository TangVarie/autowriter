"""deskcore/feishuexport.py — 一句话把稿子导出到飞书排期表(2026-12-02, 团队会议「改版二」, docs/deskcore.md §3.45)。

写手定下要哪几篇之后说一句话, 服务端直接调飞书接口在排期表里建行, 稿件 ID 一并写进去; 之后在飞书里怎么改字, ID 不变,
TV 的夜跑按 ID 把帖认回是哪一篇、哪一批(tv-sync 记 tv_lineage), 对账不再靠文本模糊匹配。

历史教训(tvlink.py 文件头, docs/deskcore.md §3.4 / §3.7): 以前的 export_drafts 导出一份带六个 ID 列的表让运营手抄进飞书,
三周零匹配。所以这里**不产出任何要人粘贴的东西**: 行是服务端建的, ID 是服务端写的。

  · 写进正文那一格的字 = 这个项目交付稿里「笔记」那一格(delivery.rows 的 post; 没有模板的项目是 delivery.plain_rows, 和
    排好版的页面上「复制笔记」复制出去的同一段代码): 【标题】… / 【正文】… / 话题行。tv-sync 靠这两个标记把帖拆回标题和
    正文, 不用旧 exporter 的「标题：/正文：」写法。
  · 六个 lineage 列的列名取 exporter.LINEAGE_COLUMNS(和 TV 的跨仓契约, tests/test_lineage_contract.py 钉着)。表里缺就自动
    建(只追加, 不改不删已有的列); 正文列是业务列, 不替人建。第一版只写这七列, 不写方向、状态这些单选列。
  · 导出目标(飞书表标识、正文列名)一个项目一份, 存在 projects.default_params 的 ``feishu_export`` 键里(同 delivery /
    comment_set 的存法, 不加迁移), 负责人用 ``python -m deskcore.cli export-target`` 设。飞书应用凭证是两个可选的环境变量。
  · 导出台账记在 batches.params 的 ``feishu_export`` 键里(按目标表分开: 目标表代号 → version_id → 飞书 record_id、导出
    时刻、调用者备注名; 不加迁移): 同一版再导进同一张表就跳过并说明。另用飞书接口自带的幂等键兜底(同一批版本算出同一个
    client_token)。幂等键只认同一组: 建行那一步「不确定建进去没有」的那一次另记一条悬着的提交(同一处的 ``pending``),
    之后有重叠又不是同一组的导出先不建行。
  · 认不出调用者、项目不归调用者照别的工具一样抛(REST 403 / 404); 过了这道闸之后的所有失败都回一个结构化的结果加一句给
    写手看的话, 不抛。日志、回包、调用留痕里不出现表标识、凭证、稿子正文。
  · 封面文案(2026-12-02, docs/deskcore.md §3.48): 表里有一列文本列叫 ``delivery.COVER_LABEL``、又不是正文列的, 带封面文案的
    那几篇顺带写这一格; 没有这一列(或者不是文本)行照建, 这一格不写, 回包带 ``cover_not_written`` 和一句说明。不替人建这一列,
    台账和幂等键不变。这次要建的一篇都没带封面文案时, 写的还是原来那七列, 回包一个字不变。
  · 撰稿人(2026-12-07, docs/deskcore.md §3.49): 每一行顺带在 ``WRITER_COLUMN`` 那一列写调用者的备注名(钥匙在
    DESKCORE_KEYS 里的 ``name``, 同台账的 ``by``)。表里没有这一列就照 lineage 列建一列文本列(2026-12-08 负责人定的);
    这一列不是文本、正文列就叫这个名字、钥匙没有备注名: 行照建, 这一格不写(后两种也不建列), 回包带
    ``writer_not_written`` 和一句说明。台账和幂等键不变; 名字不进日志、不进回包。

为什么是新文件、core.py 一行不改: 另一个开着的改动正在动 core / store / tools, 新逻辑放这里冲突最少。所以项目写锁用的是
``core._project_write_lock``(同一个包里借用, 没有为它另开一个公开的名字)。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone

import exporter
from logger_utils import mask_secrets

from . import core, delivery, feishu, store
from .ruleaudit import POOL_SCOPE, POOL_SCOPE_NOTE, SLIM_THRESHOLD

logger = logging.getLogger("deskcore.feishuexport")

TARGET_KEY = "feishu_export"        # projects.default_params 里: 这个项目导出到哪张表
LEDGER_KEY = "feishu_export"        # batches.params 里: 这一批哪几版导出过
PENDING_KEY = "pending"             # 上面那个键里: 建行那一步「不确定建进去没有」、还没核过的那几次提交
MAX_ROWS = 100                      # 一次最多导出几篇; 超了让写手分批(一批稿子通常十几篇)
ENV_APP_ID = "DESKCORE_FEISHU_APP_ID"
ENV_APP_SECRET = "DESKCORE_FEISHU_APP_SECRET"
VERSION_COLUMN = "_source_autowriter_version_id"
DATE_COLUMNS = frozenset({"_exported_at"})          # lineage 列里飞书那边是日期型的(TV docs/11); 其余五个是文本
INGEST_SOURCE = "ingest"            # 补录的 batch(从已发的帖抄回来的): 不导出, 导回去就是飞书 → 写作台 → 飞书转一圈
WRITER_COLUMN = exporter.WRITER_HEADER  # 这一行是谁导出的(钥匙的备注名); 表里缺、钥匙有名字时建成文本列。改叫法见 exporter.WRITER_HEADER
# identity 在单钥匙模式 / 本地免钥匙模式下给的占位名, 不是人名: 不写进那一格(tests 钉着和 identity 对得上)
_NOT_A_NAME = frozenset({"default", "dev"})


# ══════════════════════════════════════════════════════════════════════
# 导出目标: 一个项目一份, 负责人设
# ══════════════════════════════════════════════════════════════════════

class TargetError(ValueError):
    """导出目标写错了。消息给负责人看(CLI); 不回显收到的表标识。"""


# 飞书的 app_token / table_id 只会是字母数字。必须校验字符集(linkcheck 同): 它们会被拼进接口地址, 而那个请求带着
# tenant_access_token。feishu.Bitable._url 里还有第二道转义。
_TOKEN_RE = re.compile(r"[A-Za-z0-9]{1,64}")
_URL_RE = re.compile(r"/(?:base|wiki)/([A-Za-z0-9]+)\S*?[?&]table=([A-Za-z0-9]+)")
_COLUMN_MAX = 100
_TARGET_KEYS = ("app_token", "table_id", "content_column")


def parse_table(text) -> tuple[str, str]:
    """``export-target --set`` 的那一段 → ``(app_token, table_id)``。认两种写法: 打开目标数据表时浏览器地址栏那一串
    (``…/base/xxx?table=tblxxx``, ``/wiki/`` 的也认: 那段 token 接口照样认, linkcheck 实测), 或者 ``app_token:table_id``。"""
    s = str(text or "").strip()
    m = _URL_RE.search(s)
    if m:
        return m.group(1), m.group(2)
    if "://" not in s and s.count(":") == 1:
        app_token, table_id = (p.strip() for p in s.split(":"))
        if app_token and table_id:
            return app_token, table_id
    raise TargetError("这一段提不出表信息: 要么是打开目标数据表时浏览器地址栏那一串(…/base/xxx?table=tblxxx), "
                      "要么写成 app_token:table_id")


def validate_target(raw) -> dict:
    """校验导出目标, 回规范形状 ``{"app_token", "table_id", "content_column"}``。"""
    if not isinstance(raw, dict):
        raise TargetError(f"{TARGET_KEY} 应该是 JSON 对象")
    bad = [k for k in raw if k not in _TARGET_KEYS]
    if bad:
        raise TargetError(f"{TARGET_KEY} 里有不认识的键 {bad}; 只认 {' / '.join(_TARGET_KEYS)}")
    for key in ("app_token", "table_id"):
        if not isinstance(raw.get(key), str) or not _TOKEN_RE.fullmatch(raw[key]):
            raise TargetError(f"{TARGET_KEY}.{key} 不合法: 飞书的表标识只会是字母和数字")
    col = raw.get("content_column")
    if not isinstance(col, str) or not col.strip() or len(col.strip()) > _COLUMN_MAX or "\n" in col:
        raise TargetError(f"{TARGET_KEY}.content_column 是正文写进哪一列的列名: 非空、一行、不超过 {_COLUMN_MAX} 字")
    if col.strip() in exporter.LINEAGE_HEADERS:
        raise TargetError(f"{TARGET_KEY}.content_column 不能是稿件 ID 的那几列之一")
    return {"app_token": raw["app_token"], "table_id": raw["table_id"], "content_column": col.strip()}


def target_of(project: dict) -> dict | None:
    """项目行 → 校验过的导出目标; 没配回 None。配坏了抛 TargetError(default_params 解析不了抛 delivery.TemplateError)。"""
    raw = delivery.parse_params((project or {}).get("default_params")).get(TARGET_KEY)
    return None if raw is None else validate_target(raw)


def masked(token: str) -> str:
    """表标识打码: 只留末 4 位和长度(同密钥的提法)。太短的整个不露。"""
    t = str(token or "")
    return f"***{t[-4:]}(共 {len(t)} 位)" if len(t) > 8 else "***"


def credentials(env=None) -> tuple[str, str] | None:
    """飞书应用凭证 ``(app_id, app_secret)``; 两个环境变量有一个没配就是 None。每次现读(同 viewpage / calllog)。"""
    env = os.environ if env is None else env
    app_id, secret = (env.get(ENV_APP_ID) or "").strip(), (env.get(ENV_APP_SECRET) or "").strip()
    return (app_id, secret) if app_id and secret else None


def _target8(target: dict) -> str:
    """导出目标的 8 位代号(台账按它分表记, 不记表标识): 换了目标表之后, 以前导出过的版本可以再导进新表; 换回原来那张表,
    那张表的那一份还在。"""
    return hashlib.sha256(f"{target['app_token']}:{target['table_id']}".encode("utf-8")).hexdigest()[:8]


def audit_target_table(
    target: dict | None,
    *,
    alias: str = "目标 01",
    target_code: str | None = None,
    config_source: str = "projects.default_params.feishu_export",
    project_count: int = 1,
    batch_ledger_covered: str = "未知",
    lc_patrol_registered: str = "未知",
    table: feishu.Bitable | None = None,
    probe_feishu: bool = False,
    owner: str = "待指派",
    at: str | None = None,
) -> dict:
    """对单个飞书导出目标执行**纯只读**核查, 输出脱敏台账行(绝不回显 app_token / table_id / 视图名 / 项目品牌)。

    默认 ``probe_feishu=False`` 完全离线, 不发任何飞书请求, 未观测字段一律记 ``未知``;
    仅当调用方显式传入 ``probe_feishu=True`` 且提供 ``table`` 时, 才只读调用 ``GET /fields``、``GET /views``
    与受保护视图的 ``GET /views/:id`` —— 严禁在核查路径中建列、PATCH 视图或写行。
    注意: 飞书多维表格视图接口看不到链接分享、知识库嵌入或其他非 ``帖子清单*`` 分享入口,
    因此 ``actual_share_scope`` 恒记为 ``未知``, 须由飞书管理员人工复核确认, 不能仅凭空视图列表推断私有。
    """
    checked_at = at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    code = target_code or (_target8(target) if isinstance(target, dict) and target.get("app_token") and target.get("table_id") else "未知")
    record: dict = {
        "alias": alias,
        "target_code": code,
        "config_source": config_source,
        "project_count": int(project_count),
        "batch_ledger_covered": batch_ledger_covered,
        "lc_patrol_registered": lc_patrol_registered,
        "permission": "未知",
        "actual_share_scope": "未知",
        "complete_pages": "未知",
        "protected_view_count": "未知",
        "other_non_form_view_count": "未知",
        "visible_sensitive_count": "未知",
        "missing_columns": "未知",
        "is_primary_sensitive": "未知",
        "checked_at": checked_at,
        "conclusion": "暂停并核查",
        "owner": owner,
    }
    if not probe_feishu or table is None or not isinstance(target, dict):
        return record

    col = str(target.get("content_column") or "").strip()
    expected = exporter.internal_export_headers(content_column=col, include_writer=(col != WRITER_COLUMN))
    try:
        fields, fields_pages = table.fields_with_pages()
    except feishu.FeishuError as exc:
        if exc.kind in (feishu.KIND_PERMISSION, feishu.KIND_AUTH):
            record["permission"] = "无权限"
        elif exc.kind == feishu.KIND_NOT_FOUND:
            record["permission"] = "目标不存在"
        elif "paging did not end" in (exc.detail or ""):
            record["permission"] = "只读受限"
            record["complete_pages"] = "残缺"
        return record

    present = [name for name in expected if name in fields]
    missing = [name for name in expected if name not in fields]
    record["missing_columns"] = "是" if missing else "否"
    record["missing_column_count"] = len(missing)
    record["is_primary_sensitive"] = "是" if any(fields[n].get("is_primary") for n in present) else "否"

    try:
        views, views_pages = table.views_with_pages()
    except feishu.FeishuError as exc:
        if exc.kind in (feishu.KIND_PERMISSION, feishu.KIND_AUTH):
            record["permission"] = "无权限"
        elif exc.kind == feishu.KIND_NOT_FOUND:
            record["permission"] = "目标不存在"
        elif "paging did not end" in (exc.detail or ""):
            record["permission"] = "只读受限"
            record["complete_pages"] = "残缺"
        if record["is_primary_sensitive"] == "是":
            record["conclusion"] = "需整改"
        return record

    record["complete_pages"] = f"列 {fields_pages} 页 / 视图 {views_pages} 页"
    record["fields_pages"] = fields_pages
    record["views_pages"] = views_pages
    brand_views = [v for v in views if exporter.is_brand_view(v)]
    other_views = [v for v in views if not exporter.is_brand_view(v)
                   and str(v.get("view_type") or "").strip().lower() not in exporter.BRAND_VIEW_SKIP_TYPES]
    record["protected_view_count"] = len(brand_views)
    record["other_non_form_view_count"] = len(other_views)

    exposed: set[str] = set()
    for view in brand_views:
        vid = str(view.get("view_id") or "").strip()
        if not vid:
            record["permission"] = "只读受限"
            record["conclusion"] = "暂停并核查"
            return record
        try:
            prop = table.view_property(vid)
        except feishu.FeishuError as exc:
            record["permission"] = "无权限" if exc.kind in (feishu.KIND_PERMISSION, feishu.KIND_AUTH) else "未知"
            record["conclusion"] = "需整改" if record["is_primary_sensitive"] == "是" else "暂停并核查"
            return record
        hidden = {str(x).strip() for x in (prop.get("hidden_fields") or []) if isinstance(x, str) and x.strip()}
        for name in present:
            meta = fields[name]
            fid = str(meta.get("field_id") or "").strip()
            if meta.get("is_primary") or not fid or fid not in hidden:
                exposed.add(name)

    record["permission"] = "只读可达"
    record["visible_sensitive_count"] = len(exposed)
    if (record["is_primary_sensitive"] == "是"
            or (brand_views and (exposed or missing))):
        record["conclusion"] = "需整改"
    else:
        # 即便 API 下未见暴露的帖子清单视图, 实际分享范围仍需飞书管理员核实其他入口, 不自动判定为确认私有/安全
        record["conclusion"] = "待核实分享范围"
    return record


def audit_configured_targets(
    client,
    *,
    project_id: str | None = None,
    creds: tuple[str, str] | None = None,
    probe_feishu: bool = False,
    lc_codes: set[str] | None = None,
    owner: str = "待指派",
    at: str | None = None,
) -> list[dict]:
    """只读汇总已配置的飞书导出目标(默认 ``probe_feishu=False`` 纯离线盘点配置与批次台账覆盖, 不连飞书)。"""
    checked_at = at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    if project_id is not None:
        row = store.project_row(client, project_id)
        if row is None:
            raise core.ProjectNotFound(f"project not found: {project_id}")
        projects = [row]
    else:
        projects = store._paged(
            lambda off, lim: client.table("projects").select("id, default_params").order("id").range(off, off + lim - 1)
        )

    ledger_codes: set[str] | None = set()
    try:
        if project_id is not None:
            batches = store._paged(
                lambda off, lim: client.table("batches").select("id, params").eq("project_id", project_id)
                .order("id").range(off, off + lim - 1)
            )
        else:
            batches = store._paged(
                lambda off, lim: client.table("batches").select("id, params").order("id").range(off, off + lim - 1)
            )
        for b in batches:
            params = b.get("params") if isinstance(b.get("params"), dict) else {}
            ledger_codes.update(_ledger_tables(params).keys())
            for pend in _pending(params):
                ledger_codes.add(pend["target"])
    except Exception as exc:                            # noqa: BLE001 — 台账读取失败记未知, 不阻断配置盘点
        logger.warning("audit_configured_targets: 批次台账盘点未完成: %s", _exc_label(exc))
        ledger_codes = None

    grouped: dict[str, dict] = {}
    broken_count = 0
    for proj in projects:
        try:
            target = target_of(proj)
        except (TargetError, delivery.TemplateError):
            broken_count += 1
            continue
        if target is None:
            continue
        code = _target8(target)
        slot = grouped.setdefault(code, {"target": target, "count": 0,
                                         "source": "projects.default_params.feishu_export"})
        slot["count"] += 1

    if project_id is None and ledger_codes:
        for orphan in sorted(ledger_codes - set(grouped)):
            grouped[orphan] = {"target": None, "count": 0,
                               "source": "batches.params.feishu_export(仅台账历史)"}

    resolved_creds = credentials() if (probe_feishu and creds is None) else creds
    records: list[dict] = []
    for idx, code in enumerate(sorted(grouped), 1):
        slot = grouped[code]
        target = slot["target"]
        covered = "未知" if ledger_codes is None else ("已覆盖" if code in ledger_codes else "未见导出记录")
        lc_state = "未知" if lc_codes is None else ("已登记" if code in lc_codes else "未登记")
        tbl = (feishu.Bitable(resolved_creds[0], resolved_creds[1], target["app_token"], target["table_id"])
               if (probe_feishu and resolved_creds is not None and isinstance(target, dict)) else None)
        records.append(audit_target_table(
            target,
            alias=f"目标 {idx:02d}",
            target_code=code,
            config_source=slot["source"],
            project_count=slot["count"],
            batch_ledger_covered=covered,
            lc_patrol_registered=lc_state,
            table=tbl,
            probe_feishu=bool(probe_feishu and tbl is not None),
            owner=owner,
            at=checked_at,
        ))
    for k in range(broken_count):
        records.append(audit_target_table(
            None,
            alias=f"目标异常 {k + 1:02d}",
            target_code="配置损坏",
            config_source="projects.default_params.feishu_export(解析失败)",
            project_count=1,
            batch_ledger_covered="未知",
            lc_patrol_registered="未知",
            probe_feishu=False,
            owner=owner,
            at=checked_at,
        ))
    return records


def format_audit_markdown(records: list[dict]) -> str:
    """将 ``audit_configured_targets`` 的脱敏结果渲染为《执行手册》Task A 第 1 步标准只读核查表。"""
    headers = (
        "| 脱敏代号 | 配置来源 | 项目数 | 批次覆盖 | LC 巡检 | 权限 | 实际分享范围 | 完整页数 | "
        "保护视图数 | 现存敏感列可见数 | 是否缺列 | 是否首列 | 核验时刻 | 结论 | 责任人 |"
    )
    sep = "|---|---|---:|---|---|---|---|---|---|---|---|---|---|---|---|"
    lines = [headers, sep]
    for r in records:
        label = f"{r['alias']} ({r['target_code']})" if r.get("target_code") not in (None, r.get("alias")) else str(r["alias"])
        lines.append(
            f"| {label} | {r['config_source']} | {r['project_count']} | {r['batch_ledger_covered']} | "
            f"{r['lc_patrol_registered']} | {r['permission']} | {r['actual_share_scope']} | {r['complete_pages']} | "
            f"{r['protected_view_count']} | {r['visible_sensitive_count']} | {r['missing_columns']} | "
            f"{r['is_primary_sensitive']} | {r['checked_at']} | {r['conclusion']} | {r['owner']} |"
        )
    return "\n".join(lines)


def export_target(client, project_id: str, *, table: str | None = None, content_column: str | None = None,
                  clear: bool = False) -> dict:
    """运维命令 ``cli export-target``: 看 / 设 / 清一个项目的导出目标(``default_params.feishu_export``)。

    不收 user: 同 delivery_format, 跑它的人握着 service_role key; 写手那边没有对应的工具 —— 导到哪张表是负责人定的。
    ``table`` 不给、``clear`` 为假是只看。写之前先校验; 写回时保留 default_params 里别的键, 仍存成 JSON 字符串;
    default_params 本身解析不了就拒绝写(delivery.TemplateError: 拿 {} 去合并会把别的键一起抹掉)。回包里表标识一律打码;
    ``code`` 是这张表的 8 位代号(台账 rows 底下那一层的键, 负责人手工删台账时按它找)。"""
    project = store.project_row(client, project_id)
    if project is None:
        raise core.ProjectNotFound(f"project not found: {project_id}")
    delivery.parse_params(project.get("default_params"))        # 解析不了: 只看也照实报, 不去等锁
    out: dict = {"project_id": project_id, "project_name": project.get("name") or ""}
    if clear or table is not None:
        new = None
        if not clear:
            app_token, table_id = parse_table(table)
            new = validate_target({"app_token": app_token, "table_id": table_id, "content_column": content_column})
        with core.params_write_lock(client, project_id):    # 拿到了再读一次, 在最新的那份上换自己这个键
            params = delivery.parse_params((store.project_row(client, project_id) or project).get("default_params"))
            params = {k: v for k, v in params.items() if k != TARGET_KEY} if clear else {**params, TARGET_KEY: new}
            store.set_project_default_params(client, project_id, json.dumps(params, ensure_ascii=False))
        out["written"] = True
        project = store.project_row(client, project_id) or {}     # 以库里实际的值回报
    try:
        target = target_of(project)
    except (TargetError, delivery.TemplateError) as exc:
        out.update(target=None, error=str(exc))
        return out
    out["target"] = (None if target is None else
                     {"app_token": masked(target["app_token"]), "table_id": masked(target["table_id"]),
                      "content_column": target["content_column"], "code": _target8(target)})
    return out


def cli(client, args) -> int:
    """``python -m deskcore.cli export-target`` 的那一段。写错了打印原因、退出码 1、一个字不写(同 delivery-format)。"""
    if getattr(args, "audit", False):
         audit_all = bool(getattr(args, "all", False))
         if not audit_all and not getattr(args, "project", None):
             print("只读核查请给 --project <项目 uuid>, 或带 --all 汇总全部已配置目标")
             return 1
         try:
             records = audit_configured_targets(
                 client,
                 project_id=None if audit_all else args.project,
                 probe_feishu=bool(getattr(args, "probe_feishu", False)),
             )
         except core.ProjectNotFound as exc:
             print(f"项目不存在: {exc}")
             return 1
         print(format_audit_markdown(records))
         return 0
    if not getattr(args, "project", None):
        print("没写进去: 请给 --project <项目 uuid>")
        return 1
    if args.set_table is not None and not (args.content_column or "").strip():
        print("没写进去: --set 要同时给 --content-column(正文写进飞书表的哪一列, 列名)")
        return 1
    try:
        out = export_target(client, args.project, table=args.set_table, content_column=args.content_column,
                            clear=args.clear)
    except core.ProjectNotFound as exc:
        print(f"项目不存在: {exc}")
        return 1
    except (TargetError, delivery.TemplateError, core.IngestBusy) as exc:
        print(f"没写进去: {exc}")
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    if out.get("target"):
        # 凭证配没配这里不报: 这条命令跑在负责人自己的机器上, 读到的环境变量不是线上服务的那一份
        print(f"\n线上服务的飞书应用凭证({ENV_APP_ID} / {ENV_APP_SECRET})配没配, 看 /health 的 config.feishu_export.configured。")
    return 1 if out.get("error") else 0


# ══════════════════════════════════════════════════════════════════════
# 给写手看的话(模型原样转告)。不带命令、环境变量名、表标识; 该谁做什么说清。
# ══════════════════════════════════════════════════════════════════════

OK_NEXT_STEP = ("把 message 原样告诉用户。这几篇已经在飞书表里了: 不用再把稿子贴一遍, 也不用让用户自己往飞书里贴这几篇; "
                "之后用户在飞书里改字不影响稿件 ID。")
DRY_NEXT_STEP = "这是试跑, 飞书里什么都没变。把 message 原样告诉用户; 用户确认要导出, 再不带 dry_run 调一次。"
FAIL_NEXT_STEP = ("把 message 原样告诉用户。稿子已经存档, 不受这次导出的影响; 导出不成时用户可以照旧自己把稿子贴进飞书。"
                  "message 里说了过一会儿再试的才重试(原样再调一次), 别的不重试、不换参数试。")
# 飞书忙 / 连不上 / 不确定建进去没有(2026-12-02 复审): 这几种原样再导一次就行, 幂等键兜着不会重复建行; 但行可能已经在表里了,
# 这时候叫用户「照旧自己贴」, 排期表里同一篇就有两行(一行带 ID、一行不带)。所以这一句不说可以手贴。
RETRY_NEXT_STEP = ("把 message 原样告诉用户。稿子已经存档, 不受这次导出的影响。过一两分钟原样再调一次(参数不变): 同样这几篇"
                   "不会重复建行。在那之前不要让用户自己把这几篇贴进飞书 —— 可能已经建进去了, 再贴就是重复的行; 再试还不行, "
                   "请用户先到飞书表里看一眼这几篇在不在, 再决定贴不贴。")
# 这几篇里有不确定建进去没有的(行可能已经在表里), 而眼下的问题过一会儿自己不会好(2026-12-02 复审(五))。两种走到这里:
#   · 上次那一组悬着的提交还没核过, 这次再导(原样再导, 或者照 pending_first 的引导做第 ① 步)撞上的是一个明确的错误、
#     正文列不在之类: 原来回 FAIL_NEXT_STEP, 「用户可以照旧自己贴」晚一轮照样说出来, 而行在表里;
#   · 建行那一步不确定, 重发那一次回的是权限 / 凭证 / 表找不到这类明确的错误: 原来回 RETRY_NEXT_STEP, 叫模型过一两分钟
#     再调, 多半还是那个错。
# 所以这一句不叫重试, 也不说可以手贴: 请用户先到表里看一眼。
LOOK_FIRST_NEXT_STEP = ("把 message 原样告诉用户。稿子已经存档, 不受这次导出的影响。这几篇里有不确定建进飞书没有的(可能已经在表里"
                        "了), 而这次遇到的问题过一会儿自己不会好: 不重试、不换参数试, 也不要让用户直接把这几篇贴进飞书 —— 再贴"
                        "可能就是重复的行。请用户先到飞书表里看一眼这几篇在不在: 在的不用贴, 不在的再贴。message 里说的问题处理好"
                        "之后用户再说导出时, 原样再调一次: 不确定的那一次不会因此重复建行。")
# 入参不对(bad_request / too_many / 没找到可导的稿子)是调用这一边的事: 不念给用户, 改对了再调。
ARGS_NEXT_STEP = ("这是调用参数的事, 不用把 message 念给用户, 也不用让用户做什么: 照 message 改对了再调一次 —— batch_id / "
                  "version_ids 原样用最近一次 score_drafts 返回的, 一次超过上限就分几次导。改对了还是不成, 再告诉用户这次"
                  "没有导出、请找负责人看一下。")
INGEST_NEXT_STEP = "把 message 原样告诉用户。这几篇本来就在飞书里: 不用重试, 也不用让用户再贴一遍。"
# 上次有一组「不确定建进去没有」的提交还悬着, 这次要建的和它有重叠又不是同一组(2026-12-02 复审): 幂等键只认同一组, 照这次的
# 建, 重叠的那几篇在表里就是两行。先原样把那一组再导一次(飞书认得出来), 成了再导这次的 —— 两步都由模型自己做完。
# 上次其实没建进去时, 第 ① 步会把上次那一整组真的建出来, 里面可能有写手这次没点名的: 第 ① 步建了哪几篇也要告诉用户。
PENDING_NEXT_STEP = ("把 message 原样告诉用户(只说这一句, 稿件 id 不用念), 然后你自己接着做两步, 不用等用户再说, 也不用用户"
                     "做什么: ① 先原样把上次那一组再导一次 —— 再调一次这个工具, version_ids 传这次返回的 retry_version_ids"
                     "(一个不多、一个不少), 不传 batch_id, 不带 dry_run; 同样这几篇不会重复建行。② 那一次的 ok 是 true 之后, "
                     "用这一次的参数原样再调一次, 把它的 message 告诉用户。第 ① 步的结果也要用一句话转告用户: 它新建了哪几篇"
                     "(念它返回的 rows 里 outcome 是 created 的标题; 上次其实没建进去的话, 上次那一整组是这一步才建出来的, "
                     "里面可能有用户这次没点名的), 一篇都没新建就照它的 message 说。"
                     "第 ① 步没成就照它自己的 next_step 做, 先不做第 ② 步; "
                     "第 ① 步回的还是这种结果就照它新给的 retry_version_ids 再做一遍, 两轮还不成就停下, 请用户找负责人看一下。"
                     "两步做完之前不要让用户自己把这几篇贴进飞书(第 ① 步的 next_step 说可以自己贴的也一样: 先请用户到飞书表里"
                     "看一眼这几篇在不在)。")
_ARGS_STATUSES = frozenset({"bad_request", "too_many", "nothing_to_export"})

MSG_NEED_IDS = "要导出哪几篇? 传 score_drafts 返回的 batch_id(整批), 或者要的那几篇的 version_ids。这次没有导出。"
MSG_BAD_BATCH = "batch_id 要原样用 score_drafts 返回的那个, 现在这个不是。这次没有导出。"
MSG_BAD_IDS = "version_ids 要是一组 score_drafts 返回的 id(字符串列表)。这次没有导出。"
MSG_TOO_MANY = "一次最多导出 {max} 篇, 这次要导的超过了。请分几次导: 每次传不超过 {max} 个 version_ids。这次没有导出。"
MSG_NOT_CONFIGURED = ("写作台还没接上飞书(负责人还没配置飞书应用), 这次没有导出。请找负责人配置; 配好之前稿子照旧自己贴进飞书, "
                      "存档和对账不受影响。")
MSG_NO_TARGET = ("「{name}」还没有设置导出到哪张飞书表, 这次没有导出。请找负责人给这个项目配置导出目标; 配好之前稿子照旧"
                 "自己贴进飞书。")
MSG_TARGET_BROKEN = "「{name}」的导出设置读不了, 这次没有导出。请找负责人看一下这个项目的导出设置, 不用重试。"
MSG_NOTHING = ("没找到可以导出的稿子: 给的 id 不属于这个项目, 或者那几篇还没存档。先用 score_drafts 存档, 再用它返回的 id 导出。"
               "这次没有导出。")
MSG_ONLY_INGESTED = "这几篇是从已经发出去的帖补录进写作台的, 本来就在飞书里, 不用导出。这次没有导出。"
MSG_COLUMN_MISSING = ("飞书表里没有「{col}」这一列(正文要写进去的那一列), 这次没有导出, 一行都没建。请找负责人核对: 是表里的列"
                      "改了名, 还是导出设置里的列名写错了。")
MSG_COLUMN_NOT_TEXT = "飞书表里「{col}」这一列不是文本类型, 正文写不进去, 这次没有导出, 一行都没建。请找负责人看一下。"
MSG_LINEAGE_NOT_TEXT = ("飞书表里的 {cols} 不是文本类型, 稿件 ID 写不进去, 这次没有导出, 一行都没建。请找负责人把这几列改成"
                        "文本类型。")
MSG_DESK_ERROR = ("写作台这边出了点问题, 这次没有导出。稿子已经存档, 不受影响; 过一会儿再试一次, 还不行请找负责人。")
MSG_FEISHU = {
    feishu.KIND_AUTH: "飞书应用的凭证不对或应用还没发布, 这次没有导出。请找负责人看一下飞书应用的配置, 不用重试。",
    feishu.KIND_PERMISSION: ("写作台的飞书应用还没有这张表的编辑权限, 这次没有导出。请找负责人在那张表里把应用加成可编辑的"
                             "协作者, 不用重试。"),
    feishu.KIND_NOT_FOUND: ("导出设置里的那张飞书表找不到(可能被删了、挪了, 或者设置写错了), 这次没有导出。请找负责人核对"
                            "导出设置, 不用重试。"),
    feishu.KIND_FIELD: ("飞书表里的列和写作台要写的对不上(列被改了名或改了类型), 这次没有导出。请找负责人看一下, 不用重试。"),
    feishu.KIND_BUSY: "飞书那边这会儿正忙, 这次没有导进去。过一两分钟再说一次导出就行: 同样这几篇不会重复建行。",
    feishu.KIND_NETWORK: "这会儿连不上飞书, 这次没有导出, 一行都没建。过一两分钟再说一次导出就行。",
    feishu.KIND_OTHER: "飞书没有接受这次导出(错误码 {code}), 这次没有导出。请把这句话转给负责人看一下, 不用重试。",
}
MSG_FEISHU_ODD = "飞书回的内容写作台读不懂, 这次没有导出。请把这句话转给负责人看一下, 不用重试。"
MSG_FEISHU_IN_DOUBT = ("飞书没有给出明确的回答, 不确定这几篇建进去没有。过一两分钟再说一次导出就行: 同样这几篇不会重复建行; "
                       "在那之前先不要自己把这几篇贴进飞书, 免得重复。")
# 建行那一步不确定, 而重发那一次回的是一个明确的错误(2026-12-02 复审(五)): 过一两分钟再导多半还是这个错, 不说「过一两
# 分钟再说一次导出就行」; 该找谁照那一类错误说({why} 取 MSG_FEISHU_WHY: 说的是 MSG_FEISHU 里同一类的那件事, 用例钉着)。
MSG_FEISHU_IN_DOUBT_THEN = ("不确定这几篇建进去没有: 第一次提交飞书没有给出明确的回答, 再提交时遇到的是另一个问题 —— {why}。"
                            "这个问题过一会儿自己不会好, 不用马上重试。先不要自己把这几篇贴进飞书, 免得重复: 可以先到飞书表里"
                            "看一眼这几篇在不在。负责人处理好之后再说一次导出就行: 同样这几篇不会重复建行。")
MSG_FEISHU_WHY = {
    feishu.KIND_AUTH: "飞书应用的凭证不对或应用还没发布, 请找负责人看一下飞书应用的配置",
    feishu.KIND_PERMISSION: "写作台的飞书应用还没有这张表的编辑权限, 请找负责人在那张表里把应用加成可编辑的协作者",
    feishu.KIND_NOT_FOUND: "导出设置里的那张飞书表找不到(可能被删了、挪了, 或者设置写错了), 请找负责人核对导出设置",
    feishu.KIND_FIELD: "飞书表里的列和写作台要写的对不上(列被改了名或改了类型), 请找负责人看一下",
    feishu.KIND_OTHER: "飞书没有接受这次导出(错误码 {code}), 请把这句话转给负责人看一下",
}
# 这次没建成、也不是这一次的不确定, 但要建的里有上次不确定建进去没有的(悬着的提交还没核过): 接在那一句后面
MSG_UNSETTLED = "另外, 这几篇里有上次导出时不确定建进去没有的: 自己往飞书里贴之前, 请先到飞书表里看一眼在不在, 在的就不用再贴。"
MSG_PENDING_FIRST = ("上次导出时有 {n} 篇不确定导进飞书没有, 这次要导的和它们有重叠。写作台先把那 {n} 篇核一遍, 再导这次要的, "
                     "免得同一篇在表里出现两行; 眼下这次还没有建行, 也先不要自己把这几篇贴进飞书。")
MSG_COLUMNS_ADDED = "(表里原来没有的 {n} 个稿件 ID 列这次已经建好, 留着不用删。)"
# 「撰稿人」那一列也是这次建的(2026-12-08): 和稿件 ID 列一起说 / 只建了它。只建了稿件 ID 列的还是上面那一句
MSG_COLUMNS_ADDED_WITH_WRITER = "(表里原来没有的 {n} 个稿件 ID 列和「" + WRITER_COLUMN + "」列这次已经建好, 留着不用删。)"
MSG_WRITER_COLUMN_ADDED = "(表里原来没有的「" + WRITER_COLUMN + "」列这次已经建好, 留着不用删。)"
MSG_LEDGER_WARNING = ("这几篇已经导进飞书了, 但写作台没记上「已导出」: 请不要对这几篇再说一次导出, 否则会重复建行; "
                      "顺便告诉负责人一声。")
# 封面文案(2026-12-02): 这次要建的里有带封面文案的、表里又没有能写它的那一列时, 接在 message 后面的一句。只说事实, 不叫谁去
# 建列、不叫谁手贴(交付稿和页面里本来就有)。{why} 取 COVER_WHY
MSG_COVER_NOT_WRITTEN = "这 {n} 篇的" + delivery.COVER_LABEL + "没写进飞书（{why}），交付稿和页面里有。"
MSG_COVER_DRY_NOT = "这 {n} 篇的" + delivery.COVER_LABEL + "不会写进飞书（{why}），交付稿和页面里有。"
MSG_COVER_DRY_YES = "带" + delivery.COVER_LABEL + "的 {n} 篇会把它写进「" + delivery.COVER_LABEL + "」那一列。"
COVER_WHY = {"missing": "表里没有这一列", "not_text": "表里这一列不是文本列", "content": "表里这一列是正文列"}
# 撰稿人(2026-12-07): 这次建的行里「撰稿人」那一格没填时, 接在 message 后面的一句。同封面文案, 只说事实, 不叫谁去建列、
# 不叫谁手填; 不带名字。{why} 取 WRITER_WHY(2026-12-08 起表里缺这一列就建, 「missing」不再出现)
MSG_WRITER_NOT_WRITTEN = "这 {n} 行的「" + WRITER_COLUMN + "」没填（{why}）。"
MSG_WRITER_DRY_NOT = "这 {n} 行的「" + WRITER_COLUMN + "」不会填（{why}）。"
WRITER_WHY = {**COVER_WHY, "no_name": "写作台不知道这次是谁导出的"}
MSG_BRAND_VIEW_MISSING_COLUMNS = (
    "这张飞书表里有对外展示的「帖子清单」视图, 表里还缺登记稿件用的内部列; 为避免新建的内部列在对外视图里露出来, "
    "这次没有导出, 一行都没建。请找负责人先在暂停分享的受控窗口补齐并隐藏内部列后再导出, 不用重试。"
)
MSG_BRAND_VIEW_PRIMARY = (
    "这张飞书表里有对外展示的「帖子清单」视图, 而登记稿件用的内部列排在表的第一列(第一列在飞书视图里藏不掉), "
    "这次没有导出, 一行都没建。请找负责人调整表头后再导出, 不用重试。"
)
MSG_BRAND_VIEW_FIELD_ID = (
    "这张飞书表里有对外展示的「帖子清单」视图, 但写作台没拿到内部列的字段编号, 没法确认它们已经隐藏, "
    "这次没有导出, 一行都没建。请找负责人核对这张表的列和视图设置后再导出, 不用重试。"
)
MSG_BRAND_VIEW_VERIFY_FAILED = (
    "这张飞书表里有对外展示的「帖子清单」视图, 写作台隐藏内部列后回读核对不一致(视图可能正被同时改动或没藏全), "
    "这次没有导出, 一行都没建。请找负责人到飞书表里确认内部列都已隐藏、筛选和排序正常后再导出, 不用重试。"
)
MSG_BRAND_VIEW_PERMISSION = (
    "写作台的飞书应用没有核验或隐藏对外视图「帖子清单」所需的权限, 为避免内部列对外露出, 这次没有导出, 一行都没建。"
    "请找负责人检查这张表的视图权限并确认内部列已隐藏后再导出, 不用重试。"
)
MSG_BRAND_VIEW_UNVERIFIED = (
    "这张飞书表的对外视图信息不完整, 没法确认内部列不会对外露出, 这次没有导出, 一行都没建。"
    "请找负责人核对这张表的视图设置后再导出, 不用重试。"
)


def _fail(status: str, message: str, *, next_step: str | None = None, **extra) -> dict:
    """没导成的回包: ``ok`` false, ``error`` / ``status`` 是机器字段(一个固定的词), ``message`` 是给写手的那一句(入参不对的
    那几种是给模型的, 见 ``ARGS_NEXT_STEP``)。``next_step`` 不给时按 status 取。"""
    return {"ok": False, "status": status, "error": status, "message": message, "created": 0, **extra,
            "next_step": next_step or (ARGS_NEXT_STEP if status in _ARGS_STATUSES else FAIL_NEXT_STEP)}


def _exc_label(exc: BaseException) -> str:
    """异常的类型名 + 错误码(有才带), **不带异常消息**(同 app._exc_label; docs/deskcore.md §2.2.1 外部评审 11-04 X1a:
    PostgREST 的 ``Failing row contains (…)`` 就是整行稿子, batches.params 里还有话题和评论, 原文不进日志)。"""
    label = type(exc).__name__
    code = getattr(exc, "code", None)
    if isinstance(code, (str, int)) and not isinstance(code, bool) and str(code).strip():
        label += f" code={str(code)[:16]}"
    return label


def _columns_added(added: list[str]) -> str:
    """这次建好了的列, 接在 message 后面的那一句; 没建不说。只建了稿件 ID 列的是原来那一句, 一字不变。"""
    ids = sum(1 for c in added if c != WRITER_COLUMN)
    if WRITER_COLUMN not in added:
        return MSG_COLUMNS_ADDED.format(n=ids) if ids else ""
    return MSG_COLUMNS_ADDED_WITH_WRITER.format(n=ids) if ids else MSG_WRITER_COLUMN_ADDED


def _done(status: str, message: str, created: int, base: dict, rows: list[dict], next_step: str, **extra) -> dict:
    """照预期做完的回包(建了行 / 都导过了 / 试跑): ``message`` 放在前面, 模型先读到要转告的那一句。"""
    return {"ok": True, "status": status, "message": message, "created": created, **base, **extra, "rows": rows,
            "next_step": next_step}


def _scrub(text, *secrets) -> str:
    """要进日志的一段字: 给的几个值换成 ***, 再过一遍通用的脱敏, 截到 300 字。"""
    s = str(text if text is not None else "")
    for secret in secrets:
        if secret:
            s = s.replace(str(secret), "***")
    return str(mask_secrets(s))[:300]


# ══════════════════════════════════════════════════════════════════════
# 导出
# ══════════════════════════════════════════════════════════════════════

_EXPORT_LOCKS: dict[str, threading.Lock] = {}
_EXPORT_LOCKS_GUARD = threading.Lock()


def _export_lock(pid: str) -> threading.Lock:
    """一个项目的导出在进程里排队(线上是单进程): 排到了再读台账, 同一版不会被两次同时进来的调用各建一行。只在过了归属
    校验之后按真的项目 id 取, 锁的个数不超过项目数。"""
    with _EXPORT_LOCKS_GUARD:
        return _EXPORT_LOCKS.setdefault(pid, threading.Lock())


def _uuid(value) -> str | None:
    """写作台给的 id → 规范写法(小写、带连字符); 不是 UUID 回 None。形状不对的不送进查询: ``versions.id`` 是 uuid 列,
    一个打错的 id 会让 PostgreSQL 在解析阶段拒掉整条查询, 连累同一批里好的(同 core._is_uuid)。"""
    try:
        return str(uuid.UUID(str(value).strip()))
    except (ValueError, AttributeError, TypeError):
        return None


def export_to_feishu(client, project_id: str, *, user_id: str | None, batch_id: str | None = None,
                     version_ids: list[str] | None = None, dry_run: bool = False, by: str = "",
                     at: str | None = None, team_id: str | None = None) -> dict:
    """把这个项目里存过档的几版稿子导进它的飞书表: 一版一行, 正文列写交付稿的笔记那一格, 六个 lineage 列写稿件 ID。

    ``batch_id``: 导这一批里每篇现在的那一版; ``version_ids``: 只导点名的这几版(两个都给时以点名的为准, 不再按 batch_id 筛:
    score_drafts 回的 batch_id 只是那次新建的一批, version_ids 里还有挂在旧批上的改稿)。``dry_run``:
    读表、算要建几行, 什么都不写(不建列、不建行、不记台账)。``by`` / ``at``: 台账里记的调用者备注名和时刻(UTC ISO),
    工具层传进来; ``by`` 同时是「撰稿人」那一格写的名字(表里没有这一列就先建一列文本列再写; 这一列不是文本、是正文列、
    钥匙没有备注名时不写, §3.49)。归属校验不过照抛; 之后的失败都回 ``{"ok": false, "status", "message", …}``, 不抛。"""
    project = core.assert_project_access(client, project_id, user_id=user_id, team_id=team_id)
    pid = str(project["id"])
    target = None
    want_batch = want_versions = None
    try:
        problem, want_batch, want_versions, invalid = _wanted(batch_id, version_ids)
        if problem:
            return _fail(*problem)

        def _early(status: str, message: str) -> dict:
            """还没走到 _export 读悬着的提交就没成的那几个出口: 这次要导的里有上次不确定建进去没有的, 同 _export 里的
            _stop(补半句、先看表); 查不了照原来的回(Codex 复审 P2)。"""
            if _unsettled_before(client, pid, want_batch, want_versions):
                return _fail(status, message + MSG_UNSETTLED, next_step=LOOK_FIRST_NEXT_STEP)
            return _fail(status, message)

        creds = credentials()
        if creds is None:
            logger.warning("export_to_feishu: 飞书应用凭证没配(%s / %s), 没有导出 (project=%s)",
                           ENV_APP_ID, ENV_APP_SECRET, pid[:8])
            return _early("not_configured", MSG_NOT_CONFIGURED)
        name = project.get("name") or ""
        try:
            target = target_of(project)
        except (TargetError, delivery.TemplateError) as exc:
            logger.warning("export_to_feishu: 项目 %s 的导出目标读不了, 没有导出: %s", pid[:8], _scrub(exc))
            return _early("target_broken", MSG_TARGET_BROKEN.format(name=name))
        if target is None:
            logger.warning("export_to_feishu: 项目 %s 没配导出目标(cli export-target), 没有导出", pid[:8])
            return _early("no_target", MSG_NO_TARGET.format(name=name))
        with _export_lock(pid):
            return _export(client, project, pid, target, creds, user_id=user_id, batch_id=want_batch,
                           version_ids=want_versions, invalid=invalid, dry_run=bool(dry_run), by=by,
                           at=at or datetime.now(timezone.utc).isoformat(timespec="seconds"))
    except Exception as exc:                            # noqa: BLE001 — 导出不成不能变成一次工具故障; 稿子早就存档了
        logger.error("export_to_feishu: 没导成 (project=%s): %s", pid[:8], _exc_label(exc))    # 只记类型和错误码
        # 这一句本来就说过一会儿再试: 有悬着的提交、或者查不了(多半是库读不了)时, 同 _export 里过一会儿再试的那几种, 回
        # RETRY_NEXT_STEP(不叫手贴); 查得了、确实没有的照原来的(Codex 复审 P2)
        clear = _unsettled_before(client, pid, want_batch, want_versions) is False
        return _fail("desk_error", MSG_DESK_ERROR, next_step=None if clear else RETRY_NEXT_STEP)


def _wanted(batch_id, version_ids) -> tuple[tuple[str, str] | None, str | None, list[str] | None, list[str]]:
    """入参 → ``((status, 那一句) | None, batch_id | None, 形状对的 version_ids | None, 形状不对的那几个)``。"""
    batch = None
    if not (batch_id is None or (isinstance(batch_id, str) and not batch_id.strip())):   # 没传 / 空字符串(模型常拿 "" 填缺省)
        batch = _uuid(batch_id) if isinstance(batch_id, str) else None
        if batch is None:
            return ("bad_request", MSG_BAD_BATCH), None, None, []
    if version_ids is None or version_ids == "" or version_ids == []:
        return (None, batch, None, []) if batch else (("bad_request", MSG_NEED_IDS), None, None, [])
    if isinstance(version_ids, str):
        version_ids = [version_ids]
    if not isinstance(version_ids, (list, tuple)) or not all(isinstance(v, str) for v in version_ids):
        return ("bad_request", MSG_BAD_IDS), None, None, []
    ids = list(dict.fromkeys(_uuid(v) or v.strip() for v in version_ids if v.strip()))
    if not ids:                                         # [""] / ["  "](模型拿空串填列表): 同没传, 不是「点名了 0 篇」
        return (None, batch, None, []) if batch else (("bad_request", MSG_NEED_IDS), None, None, [])
    if len(ids) > MAX_ROWS:
        return ("too_many", MSG_TOO_MANY.format(max=MAX_ROWS)), None, None, []
    return None, batch, [v for v in ids if _uuid(v)], [v[:60] for v in ids if not _uuid(v)]


def _ledger_tables(params: dict) -> dict[str, dict]:
    """这一批的导出台账(``batches.params.feishu_export.rows``), 按目标表分开: ``{目标表的 8 位代号: {version_id: 那一条}}``。
    同一版在不同的表各有一条, 互不覆盖(Codex 复审 P2: 原来一版只记一条, 换表再导把原来那张表的那一条盖掉, 换回去就认不出
    导过)。本分支早先的写法 ``{version_id: {…, "target": 代号}}`` 照它记的代号归进去(同一处新写法的那一条优先); 读不懂的
    条目当没有。"""
    rec = (params or {}).get(LEDGER_KEY)
    rows = rec.get("rows") if isinstance(rec, dict) else None
    out: dict[str, dict] = {}
    for key, val in (rows.items() if isinstance(rows, dict) else ()):
        if not isinstance(val, dict):
            continue
        if isinstance(val.get("target"), str):          # 早先的写法: 键是 version_id, 代号记在条目里
            out.setdefault(val["target"], {}).setdefault(key, val)
            continue
        for vid, entry in val.items():
            if isinstance(entry, dict):
                out.setdefault(key, {})[vid] = entry
    return out


def _pending(params: dict) -> list[dict]:
    """这一批记着的悬着的提交(``batches.params.feishu_export.pending``): 建行那一步不确定建进去没有的那几次, 每条
    ``{"versions": 那一次送去的全部 version id(照送去的先后), "target": 目标表的 8 位代号, "at": 时刻}``。那一次涉及几个批,
    每个批里都记着同样的一条(从哪个批看都查得到整组)。形状不对的不认。"""
    rec = (params or {}).get(LEDGER_KEY)
    raw = rec.get(PENDING_KEY) if isinstance(rec, dict) else None
    return [r for r in raw if isinstance(r, dict) and isinstance(r.get("target"), str)
            and isinstance(r.get("versions"), list) and r["versions"]
            and all(isinstance(v, str) for v in r["versions"])] if isinstance(raw, list) else []


def _unsettled_before(client, pid: str, batch_id: str | None, version_ids: list[str] | None) -> bool | None:
    """还没走到 ``_export`` 就没成时用(没配凭证 / 没配目标 / 设置读不了 / 写作台出错): 这次点名的几版所在的批里, 有没有和
    它们重叠的悬着的提交; 只给 batch_id 的, 那一批里有一条就算。读法同 ``_export``(只认本项目的批); 这时候不一定知道是
    哪张表, 不按目标表筛(宁可多提醒一句)。查不了回 None, 不抛。"""
    try:
        if version_ids is not None:
            rows = store.drafts_for_export(client, pid, version_ids=version_ids, limit=MAX_ROWS) if version_ids else []
            bids = {str(r["batch_id"]) for r in rows if r.get("batch_id")}
        else:
            bids = {batch_id} if batch_id else set()
        info = store.batch_drafts(client, pid, sorted(bids)) if bids else {}
        want = set(version_ids or ())
        return any(not want or want & set(r["versions"]) for b in info.values() for r in _pending(b["params"]))
    except Exception as exc:                            # noqa: BLE001 — 查不了照原来的回, 不能让这次的结果变得更糟
        logger.warning("export_to_feishu: 没查成有没有悬着的提交 (project=%s): %s", pid[:8], _exc_label(exc))
        return None


def _salt(params: dict) -> str:
    """这一批的重导盐(``batches.params.feishu_export.salt``; 平时没有, 负责人要重导时手工设一个, 见 docs「已知限制」)。它掺进
    幂等键: 只删台账的话同一组版本算出的还是原来那个键, 飞书照旧回「幂等键重复」, 一行都不建。"""
    rec = (params or {}).get(LEDGER_KEY)
    salt = rec.get("salt") if isinstance(rec, dict) else None
    return salt.strip()[:40] if isinstance(salt, str) else ""


def _part_for(tpl, parts: dict, version_ids: list[str], vid: str) -> dict:
    """这一版交付时的话题 / 评论 / 方向(batch 里记的那一份, core.DELIVERY_PARTS_KEY)。同排好版的页面(core.view_page_data):
    有模板的项目用这一版记的, 没记就用这一篇别的版本里版本号最大的那一份; 没有模板的项目按样叠(这一版没传的那几样沿用
    更早的版本记的, 叠到这一版为止)。"""
    if tpl is None:
        part: dict = {}
        for v in version_ids:
            if isinstance(parts.get(v), dict):
                part.update(parts[v])
            if v == vid:
                break
        return part
    if isinstance(parts.get(vid), dict):
        return parts[vid]
    return next((parts[v] for v in reversed(version_ids) if isinstance(parts.get(v), dict)), {})


def _lineage_plan(fields: dict) -> tuple[list[tuple[str, int]], list[str], str]:
    """表里现有的列 → ``(要新建的 lineage 列 [(列名, 类型码)], 类型不对、ID 写不进去的列, 导出时刻那一列怎么写)``。
    导出时刻: ``date``(日期列, 写毫秒时间戳; 缺了就建成日期列)/ ``text``(有人把它建成了文本, 写 ISO 字符串)/ ``skip``
    (别的类型: 这一格不写, 不为它拦导出)。已有的列不改类型、不删。"""
    to_add, wrong, stamp = [], [], "date"
    for name in exporter.LINEAGE_HEADERS:
        want = feishu.TYPE_DATE if name in DATE_COLUMNS else feishu.TYPE_TEXT
        have = fields.get(name)
        if have is None:
            to_add.append((name, want))
        elif name in DATE_COLUMNS:
            stamp = "date" if have.get("type") == feishu.TYPE_DATE else \
                "text" if have.get("type") == feishu.TYPE_TEXT else "skip"
        elif have.get("type") != feishu.TYPE_TEXT:
            wrong.append(name)
    return to_add, wrong, stamp


def _cover_column(fields: dict, content_column: str) -> str | None:
    """表里能不能写封面文案(2026-12-02): 能写回 None; 不能写回原因(``COVER_WHY`` 的键)。要有一列文本列叫
    ``delivery.COVER_LABEL``, 而且不是正文列(负责人把正文列设成了这个名字时, 写进去就盖掉了笔记那一格)。不替人建这一列。"""
    if content_column == delivery.COVER_LABEL:
        return "content"
    have = fields.get(delivery.COVER_LABEL)
    if have is None:
        return "missing"
    return None if have.get("type") == feishu.TYPE_TEXT else "not_text"


def _writer_cell(fields: dict, content_column: str, by: str) -> tuple[str | None, str | None, bool]:
    """「撰稿人」那一格写什么(2026-12-07): 回 ``(名字, None, 要不要先建这一列)``; 不写时回 ``(None, 原因, False)``
    (原因是 ``WRITER_WHY`` 的键)。正文列就叫 ``WRITER_COLUMN`` 的不写(写进去会盖掉笔记那一格, 同 ``_cover_column``);
    表里这一列不是文本的不写: 人员、单选、日期这些往里写一个字符串, 飞书可能把整批拒掉(单选列还可能多出一个选项; 都没在
    真表上试过), 为这一格丢了整次导出不值, 已有的列也不改类型。钥匙没有备注名的不写, 也不为它建列; 台账里没名字时记的
    ``user <前 8 位>`` 不写进来。表里没有这一列、钥匙有名字: 建一列文本列再写(2026-12-08, 同缺的 lineage 列)。"""
    if content_column == WRITER_COLUMN:
        return None, "content", False
    have = fields.get(WRITER_COLUMN)
    if have is not None and have.get("type") != feishu.TYPE_TEXT:
        return None, "not_text", False
    who = (by or "").strip()
    if not who or who in _NOT_A_NAME:
        return None, "no_name", False
    return who, None, have is None


def _stamp_value(mode: str, at: str):
    if mode == "text":
        return at
    if mode == "skip":
        return None
    try:
        when = datetime.fromisoformat(at.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        when = datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return int(when.timestamp() * 1000)


def _protect_brand_views(
    table: feishu.Bitable,
    fields: dict,
    *,
    content_column: str,
    new_columns: list[tuple[str, int]],
    writer_planned: bool,
    dry_run: bool,
    pid: str,
) -> tuple[str, str] | None:
    """写行(及自动补列)前核验并保护目标表的对外视图(``帖子清单*``, 非表单视图)。

    不变量:
      1. 完整翻页枚举全部视图(读不全由 ``list_views`` 抛 ``FeishuError`` 拒写)。
      2. 若存在受保护视图且当前表缺任何内部敏感列(``new_columns`` 非空), **在 ``create_field`` 之前直接拒绝**,
         严禁在共享表上「先建敏感列再尝试隐藏」(零暴露窗口)。
      3. 核对既有及计划写入的全部内部列(6 个 lineage 列 + 按表配置出现的 ``撰稿人`` 列, 保留合法可见的正文列和封面文案列):
         任一敏感列为首列(无法隐藏)或缺少有效 ``field_id`` 一律拒写。
      4. ``dry_run=True`` 只读核对受保护视图属性(``GET /views/:id``), 绝不发 ``PATCH``。
      5. 正式导出时对全部受保护视图增量合并 ``hidden_fields``(保留原有隐藏列、筛选、排序及其他属性)并强制回读核对;
         多保护视图发生过更新时在 ``batch_create`` 前做终核, 任一视图不符立即拒写。
    """
    views = table.list_views()
    brand_views = [v for v in views if exporter.is_brand_view(v)]
    if not brand_views:
        return None
    if any(not str(v.get("view_id") or "").strip() for v in brand_views):
        logger.warning("export_to_feishu: 受保护对外视图缺 view_id, 拒绝导出 (project=%s brand_views=%d)",
                       pid[:8], len(brand_views))
        return ("brand_view_unprotected", MSG_BRAND_VIEW_UNVERIFIED)
    if new_columns:
        logger.warning("export_to_feishu: 目标表含对外视图且缺内部列, 建列前拒绝导出 (project=%s brand_views=%d missing=%d)",
                       pid[:8], len(brand_views), len(new_columns))
        return ("brand_view_missing_columns", MSG_BRAND_VIEW_MISSING_COLUMNS)

    sensitive_names = exporter.internal_export_headers(
        fields, content_column=content_column, include_writer=writer_planned
    )
    content_fid = str((fields.get(content_column) or {}).get("field_id") or "").strip()
    sensitive_ids: list[str] = []
    for col_name in sensitive_names:
        meta = fields.get(col_name)
        if not isinstance(meta, dict):
            logger.warning("export_to_feishu: 目标表含对外视图且缺内部列, 拒绝导出 (project=%s brand_views=%d)",
                           pid[:8], len(brand_views))
            return ("brand_view_missing_columns", MSG_BRAND_VIEW_MISSING_COLUMNS)
        if meta.get("is_primary"):
            logger.warning("export_to_feishu: 内部敏感列位于首列无法隐藏, 拒绝导出 (project=%s brand_views=%d)",
                           pid[:8], len(brand_views))
            return ("brand_view_primary_column", MSG_BRAND_VIEW_PRIMARY)
        fid = str(meta.get("field_id") or "").strip()
        if not fid or (content_fid and fid == content_fid):
            logger.warning("export_to_feishu: 内部敏感列缺有效 field_id, 拒绝导出 (project=%s brand_views=%d)",
                           pid[:8], len(brand_views))
            return ("brand_view_field_id_missing", MSG_BRAND_VIEW_FIELD_ID)
        sensitive_ids.append(fid)

    if dry_run:
        for view in brand_views:
            table.view_property(view["view_id"])
        return None

    patched_any = False
    for view in brand_views:
        if table.hide_fields_in_view(view["view_id"], sensitive_ids):
            patched_any = True

    if len(brand_views) > 1 and patched_any:
        latest_brand_views = [v for v in table.list_views() if exporter.is_brand_view(v)]
        if not latest_brand_views:
            raise feishu.ViewVerifyError("brand_views_disappeared", detail="protected views vanished on final check")
        need_set = set(sensitive_ids)
        for view in latest_brand_views:
            vid = str(view.get("view_id") or "").strip()
            if not vid:
                raise feishu.ViewVerifyError("empty_view_id", detail="protected view missing view_id on final check")
            prop = table.view_property(vid)
            hidden_now = {str(x).strip() for x in (prop.get("hidden_fields") or [])
                          if isinstance(x, str) and x.strip()}
            if not (need_set <= hidden_now):
                raise feishu.ViewVerifyError("concurrent_view_exposure",
                                             detail="sensitive fields re-exposed across multi-view check")
    return None


def _export(client, project: dict, pid: str, target: dict, creds: tuple[str, str], *, user_id, batch_id, version_ids,
            invalid: list[str], dry_run: bool, by: str, at: str) -> dict:
    """``export_to_feishu`` 过了入参和配置之后的那一段(调用方持这个项目的导出锁)。"""
    name = project.get("name") or ""
    # ── 1. 要导的那几版(只认本项目的: 归属由查询里的 inner join 钉死, 别的项目的版本查不出来) ──────────────────
    if version_ids is not None:
        # 点名了就以点名的为准, 不再按 batch_id 筛(2026-12-02 复审): score_drafts 回的 batch_id 只是那次新建的一批, 而
        # version_ids 里还有挂在旧批上的改稿、同一次交付分几次存的前几批 —— 取交集会把它们报成「没找到」。归属照旧由查询钉死
        rows = store.drafts_for_export(client, pid, version_ids=version_ids, limit=MAX_ROWS) if version_ids else []
        at_pos = {v: k for k, v in enumerate(version_ids)}
        rows.sort(key=lambda r: at_pos.get(str(r.get("version_id")), len(at_pos)))    # 照写手点名的先后
    else:
        rows = store.drafts_for_export(client, pid, batch_id=batch_id, limit=MAX_ROWS + 1)
        if len(rows) > MAX_ROWS:
            return _fail("too_many", MSG_TOO_MANY.format(max=MAX_ROWS))
    rows = [r for r in rows if r.get("version_id") and r.get("item_id") and r.get("batch_id")]
    found = {str(r["version_id"]) for r in rows}
    missing = invalid + [v for v in (version_ids or []) if v not in found]
    info = store.batch_drafts(client, pid, sorted({str(r["batch_id"]) for r in rows})) if rows else {}

    # ── 2. 每一版: 所在的 batch、是不是这篇现在的那一版、交付稿里笔记那一格 ──────────────────────────────────
    try:
        tpl = delivery.template_of(project)
    except Exception:                                   # noqa: BLE001 — 模板坏了照没有模板拼(同排好版的页面)
        logger.warning("export_to_feishu: 项目 %s 的交付模板用不了, 笔记那一格按没有模板拼", pid[:8])
        tpl = None
    t8 = _target8(target)
    picked: list[dict] = []
    skipped_ingest = 0
    for r in rows:
        vid, bid = str(r["version_id"]), str(r["batch_id"])
        batch = info.get(bid)
        if batch is None:
            missing.append(vid)
            continue
        if batch["params"].get("source") == INGEST_SOURCE:
            skipped_ingest += 1
            continue
        item = next((it for it in batch["items"] if it["item_id"] == str(r["item_id"])), None)
        versions = item["version_ids"] if item else [vid]
        rec = batch["params"].get(core.DELIVERY_PARTS_KEY)
        rec = rec if isinstance(rec, dict) else {}
        parts = rec.get("parts") if isinstance(rec.get("parts"), dict) else {}
        order = [str(v) for v in rec["order"]] if isinstance(rec.get("order"), list) else []
        ledger = _ledger_tables(batch["params"]).get(t8, {})       # 只看这次的目标表那一份
        mine = ledger.get(vid)
        older = versions[:versions.index(vid)] if vid in versions else []      # versions 按版本号从旧到新
        picked.append({
            "row": r, "vid": vid, "bid": bid, "ledger": mine, "salt": _salt(batch["params"]),
            "draft": {**_part_for(tpl, parts, versions, vid), "title": r.get("title") or "", "body": r.get("body") or ""},
            # 这一版不是这篇现在的那一版(后来改过重存): 照点名的导, 回包里说一句
            "superseded": bool(item and item.get("current") and item["current"]["id"] != vid),
            # 这一篇**更早的**版本以前导进过同一张表: 这次另建一行, 旧的那一行写作台不动, 回包里说一句。只认更早的: 先导了
            # 新版、再点名导旧版时, 表里那一行是新版, 不能叫用户「把旧的那一行删掉」
            "earlier": any(v in ledger for v in older),
            "pos": next((k for k, v in enumerate(order) if v in versions), len(order)),
        })
    if version_ids is None:
        # 整批导: 照存档时记的先后(交付稿里的顺序); 没记顺序的排在后面, 保持读出来的先后(按每篇建的时刻)
        created_at = {b: str(info[b].get("created_at") or "") for b in info}
        picked.sort(key=lambda p: (created_at.get(p["bid"], ""), p["bid"], p["pos"]))
    if not picked:
        if skipped_ingest and not missing:
            return _fail("nothing_to_export", MSG_ONLY_INGESTED, next_step=INGEST_NEXT_STEP, not_exportable=skipped_ingest)
        return _fail("nothing_to_export", MSG_NOTHING, **({"missing_version_ids": missing} if missing else {}))
    drafts = [p["draft"] for p in picked]
    cells = delivery.rows(tpl, drafts)[0] if tpl is not None else delivery.plain_rows(drafts)
    for p, cell in zip(picked, cells):
        p["post"], p["title"], p["cover"] = cell["post"], cell["title"], cell["cover"]
    todo = [p for p in picked if p["ledger"] is None]
    done = [p for p in picked if p["ledger"] is not None]

    def _row(p: dict, outcome: str, record_id=None) -> dict:
        out = {"version_id": p["vid"], "title": p["title"], "outcome": outcome}
        if record_id:
            out["record_id"] = record_id
        if p["ledger"] is not None:
            out["exported_at"] = p["ledger"].get("at")
            if p["ledger"].get("record_id"):
                out["record_id"] = p["ledger"]["record_id"]
        if p["superseded"]:
            out["superseded"] = True
        if p["earlier"] and p["ledger"] is None:
            out["earlier_version_exported"] = True
        return out

    base = {"project_id": pid, "project_name": name, "dry_run": dry_run, "content_column": target["content_column"],
            "skipped": len(done)}
    if missing:
        base["missing_version_ids"] = missing
    if skipped_ingest:
        base["not_exportable"] = skipped_ingest
    tail = _tail(done=len(done), missing=len(missing), ingest=skipped_ingest,
                 superseded=sum(1 for p in todo if p["superseded"]), earlier=sum(1 for p in todo if p["earlier"]))
    if not todo:
        latest = max((str(p["ledger"].get("at") or "") for p in done), default="")
        return _done("nothing_new", (f"这 {len(done)} 篇之前都导进「{name}」的飞书表了"
                                     + (f"(最近一次 {latest[:10]})" if latest else "") + ", 这次没有再建行。"
                                     + _tail(missing=len(missing), ingest=skipped_ingest)),
                     0, base, [_row(p, "already_exported") for p in picked], OK_NEXT_STEP)
    if not dry_run:
        # 悬着的提交(_pending): 上次有一组不确定建进去没有。幂等键只认同一组 —— 这次要建的和它完全相同就照常提交(飞书认得
        # 出来, 成了之后 _record_ledger 把它清掉); 有重叠又不相同的先不建行, 让模型先原样把那一组再导一次。只看同一张目标表
        # 的; 那一组里台账已经记成导出过的不算(都记上了就不再拦)。试跑不建行, 不拦也不清(只在没成时的那一句里看, 见下)。
        want, settled = {p["vid"] for p in todo}, {p["vid"] for p in done}
        for rec in (r for b in info.values() for r in _pending(b["params"]) if r["target"] == t8):
            live = set(rec["versions"]) - settled
            if live & want and live != want:
                logger.warning("export_to_feishu: 上次有一组不确定建进去没有的提交还没核过, 这次要建的和它有重叠, 先不建行 "
                               "(project=%s pending=%d todo=%d)", pid[:8], len(rec["versions"]), len(todo))
                return _fail("pending_first", MSG_PENDING_FIRST.format(n=len(rec["versions"])),
                             next_step=PENDING_NEXT_STEP, retry_version_ids=list(rec["versions"]), **base)
    # unsettled: 这次要建的里有悬着的那几篇(走到这里的只有同一组放行的, 和上面不拦的试跑)。之后要是没建成、又不是这一次的
    # 不确定, 行可能早就在表里了 —— 那几个出口不说「照旧自己贴」, 说先到表里看一眼(2026-12-02 复审(五): 原来明确的错误还在
    # 时, 「叫用户照旧手贴、其实行在表里」那句话晚一轮照样说出来)。没走到这里的那几种(没配凭证 / 没配目标 / 读库出错)
    # 由 export_to_feishu 用 _unsettled_before 另查。
    unsettled = any(set(r["versions"]) & {p["vid"] for p in todo}
                    for b in info.values() for r in _pending(b["params"]) if r["target"] == t8)

    def _stop(status: str, message: str) -> dict:
        """读了表头或视图、发现不能安全导出的那几个主动拒绝出口。"""
        if unsettled:
            return _fail(status, message + MSG_UNSETTLED, next_step=LOOK_FIRST_NEXT_STEP, **base)
        return _fail(status, message, **base)

    # ── 3. 飞书: 读表头 → 核验并保护对外视图 → 缺的 lineage 列建上 → 建行 ──────────────────────────────────
    table = feishu.Bitable(creds[0], creds[1], target["app_token"], target["table_id"])
    col = target["content_column"]
    added: list[str] = []
    writer_why = None
    step = "fields"
    try:
        fields = table.fields()
        if col not in fields:
            return _stop("content_column_missing", MSG_COLUMN_MISSING.format(col=col))
        if fields[col].get("type") != feishu.TYPE_TEXT:
            return _stop("content_column_not_text", MSG_COLUMN_NOT_TEXT.format(col=col))
        to_add, wrong, stamp = _lineage_plan(fields)
        if wrong:
            return _stop("lineage_column_not_text",
                         MSG_LINEAGE_NOT_TEXT.format(cols="、".join(f"「{c}」" for c in wrong)))
        # 封面文案(2026-12-02): 这次要建的里有带的, 才看表里有没有能写它的那一列; 一篇都没带时什么都不多
        covered = sum(1 for p in todo if p["cover"])
        cover_why = _cover_column(fields, col) if covered else None
        # 撰稿人(2026-12-07): 每次都看(每一行都有这一格, 不像封面文案只有带了的那几篇)。表里缺这一列的, 排在缺的
        # lineage 列后面一起建(2026-12-08): 建列失败同 lineage 列, 一行都不建
        writer, writer_why, writer_new = _writer_cell(fields, col, by)
        new_columns = to_add + ([(WRITER_COLUMN, feishu.TYPE_TEXT)] if writer_new else [])
        step = "brand_views"
        refusal = _protect_brand_views(
            table,
            fields,
            content_column=col,
            new_columns=new_columns,
            writer_planned=bool(writer is not None or writer_new),
            dry_run=dry_run,
            pid=pid,
        )
        if refusal is not None:
            return _stop(*refusal)
        if dry_run:
            dry_extra: dict = {"would_write_writer": writer is not None}
            dry_tail = ""
            if writer_why:
                dry_extra["writer_not_written"] = len(todo)
                dry_tail += MSG_WRITER_DRY_NOT.format(n=len(todo), why=WRITER_WHY[writer_why])
            if covered:
                dry_extra["would_write_cover"] = cover_why is None
                if cover_why is None:
                    dry_tail += MSG_COVER_DRY_YES.format(n=covered)
                else:
                    dry_extra["cover_not_written"] = covered
                    dry_tail += MSG_COVER_DRY_NOT.format(n=covered, why=COVER_WHY[cover_why])
            new_cols = "和".join(([f" {len(to_add)} 个稿件 ID 列"] if to_add else [])
                                + ([f"「{WRITER_COLUMN}」列"] if writer_new else []))
            return _done("dry_run", (f"试跑, 飞书里什么都没变: 会在「{name}」的飞书表里新建 {len(todo)} 行(正文写进「{col}」, "
                                     "带稿件 ID)"
                                     + (f", 表里缺的{new_cols}到时会自动建" if new_cols else "") + "。" + tail
                                     + dry_tail),
                         0, base,
                         [_row(p, "already_exported" if p["ledger"] is not None else "would_create") for p in picked],
                         DRY_NEXT_STEP, would_create=len(todo), would_add_columns=[n for n, _t in new_columns],
                         **dry_extra)
        step = "create_field"
        for field_name, type_code in new_columns:
            table.create_field(field_name, type_code)
            added.append(field_name)
        stamp_value = _stamp_value(stamp, at)
        records = []
        for p in todo:
            cell = {col: p["post"]}
            for field_name, key in exporter.LINEAGE_COLUMNS:
                value = stamp_value if key is None else str(p["row"].get(key) or "")
                if value not in ("", None):
                    cell[field_name] = value
            if writer:
                cell[WRITER_COLUMN] = writer
            if p["cover"] and covered and cover_why is None:
                cell[delivery.COVER_LABEL] = p["cover"]
            records.append({"fields": cell})
        step = "batch_create"
        # 幂等键: 同一张表、同样这几版 → 同一个键。台账没记上(或者上一次的回答没回来)时原样再导一次, 飞书认得出来。
        # 这几版所在的批设了重导盐的(_salt, 平时没有)掺进去: 负责人删了台账要重导时, 换一个盐才是一次新的提交。
        salts = sorted({p["salt"] for p in todo if p["salt"]})
        token = feishu.idempotency_key("deskcore-export:" + t8 + ":" + ",".join(sorted(p["vid"] for p in todo))
                                       + "".join(":" + s for s in salts))
        created = table.batch_create(records, client_token=token)
        record_ids = [str(r.get("record_id") or "") or None for r in created]
        via = None
    except feishu.ViewVerifyError as exc:
        logger.warning("export_to_feishu: 对外视图隐藏核验未通过, 拒绝导出 (project=%s reason=%s): %s",
                       pid[:8], exc.reason, exc.detail or "-")
        return _stop("brand_view_verify_failed", MSG_BRAND_VIEW_VERIFY_FAILED)
    except feishu.FeishuError as exc:
        if exc.kind != feishu.KIND_DUPLICATE or step != "batch_create":
            logger.warning("export_to_feishu: 飞书这一步没成 (project=%s step=%s kind=%s code=%s request_id=%s in_doubt=%s "
                           "added_columns=%d): %s", pid[:8], exc.step, exc.kind, exc.code, exc.request_id or "-",
                           exc.in_doubt, len(added), exc.detail or "-")
            # 建行那一步「可能已经建进去了」(发出去了没拿到能认的回答 / 飞书回的是可能其实写进去了的码 / 前一次是这样、重发
            # 拿到的是权限这类说明不了前一次的明确错误): 照不确定说。feishu_kind / feishu_code 照旧是最后那一次回的
            in_doubt = step == "batch_create" and exc.in_doubt
            if in_doubt:
                _record_pending(client, pid, todo, t8, at)      # 记不上照旧往下走(回的还是下面这个结果)
            odd = exc.kind == feishu.KIND_OTHER and exc.code < 0                        # 回的内容读不懂
            view_perm = (not in_doubt and exc.kind == feishu.KIND_PERMISSION
                         and exc.step in ("list_views", "get_view", "patch_view"))
            # 那一句说的是过一会儿再试: 忙 / 连不上; 不确定而最后回的又读不懂。不确定而最后回的是一个明确的错误(权限 / 凭证 /
            # 表找不到 / 列对不上 / 不认识的码)不在此列 —— 过一两分钟再导多半还是它, 说该找谁(2026-12-02 复审(五))
            again = exc.kind in (feishu.KIND_BUSY, feishu.KIND_NETWORK) or (in_doubt and odd)
            msg = (MSG_FEISHU_IN_DOUBT if in_doubt and again else
                   MSG_FEISHU_IN_DOUBT_THEN.format(why=MSG_FEISHU_WHY.get(exc.kind, MSG_FEISHU_WHY[feishu.KIND_OTHER]))
                   if in_doubt else
                   MSG_BRAND_VIEW_PERMISSION if view_perm else
                   MSG_FEISHU_ODD if odd else
                   MSG_FEISHU.get(exc.kind, MSG_FEISHU[feishu.KIND_OTHER]))
            # 行可能在表里(这一次不确定, 或者上次那一组还悬着)而这次又不是过一会儿再试的: 不说「照旧自己贴」。过一会儿再试
            # 的那几种照旧(RETRY_NEXT_STEP 本来就不叫手贴)
            look_first = not again and (in_doubt or unsettled)
            return _fail("feishu_error",
                         msg.format(code=exc.code) + (MSG_UNSETTLED if look_first and not in_doubt else "")
                         + _columns_added(added),
                         next_step=RETRY_NEXT_STEP if again else LOOK_FIRST_NEXT_STEP if look_first else None,
                         feishu_kind=exc.kind, feishu_code=exc.code, feishu_step=exc.step,
                         **({"added_columns": added} if added else {}), **base)
        # 幂等键重复: 同样这几版之前已经提交成过一次(多半是那一次的回答没回来, 或者台账没记上)。没有重复建行;
        # 行号这次拿不到, 台账照记(record_id 空着, via 记下是幂等键认出来的), 以后再导同样跳过。
        logger.warning("export_to_feishu: 飞书按幂等键认出这一批之前提交过, 没有重复建行 (project=%s rows=%d)",
                       pid[:8], len(todo))
        record_ids, via = [None] * len(todo), "client_token"
    if len(record_ids) != len(todo):
        # 飞书说成了、回的行数却和送去的不一样(空的 records、中间一层改过的回包): 建进去几行说不准。不记台账 —— 记了以后
        # 永远是「之前都导进了」, 而表里可能一行都没有; 照「不确定」说, 原样再导时幂等键认得出来(2026-12-02 复审)
        logger.warning("export_to_feishu: 飞书回的行数和送去的不一样 (project=%s sent=%d got=%d), 不记台账, 按不确定报",
                       pid[:8], len(todo), len(record_ids))
        _record_pending(client, pid, todo, t8, at)
        return _fail("feishu_error", MSG_FEISHU_IN_DOUBT + _columns_added(added),
                     next_step=RETRY_NEXT_STEP, feishu_kind=feishu.KIND_OTHER, feishu_code=0, feishu_step="batch_create",
                     **({"added_columns": added} if added else {}), **base)

    # ── 4. 台账: 这几版导出过了。行已经在飞书里, 记不上只能照实说, 不能回滚 ─────────────────────────────────
    who = (by or "").strip() or f"user {str(user_id)[:8]}"
    entries: dict[str, dict] = {}
    for p, rid in zip(todo, record_ids):
        entry = {"record_id": rid, "at": at, "by": who, "target": t8}
        if via:
            entry["via"] = via
        entries.setdefault(p["bid"], {})[p["vid"]] = entry
    ledger_ok = _record_ledger(client, pid, entries, t8)
    # writer=: 飞书认出同一批、这次没建行的记 -(表里那一格是前一次建行时的样子, 和这一次的原因无关; 回包同样不提)
    logger.info("export_to_feishu: 导出 (project=%s user=%s created=%d skipped=%d missing=%d added_columns=%d via=%s "
                "ledger=%s writer=%s)", pid[:8], str(user_id)[:8], len(todo), len(done), len(missing), len(added),
                via or "create", "ok" if ledger_ok else "failed", "-" if via else writer_why or "ok")
    rid_of = {p["vid"]: rid for p, rid in zip(todo, record_ids)}
    if via is None:
        message = (f"已把 {len(todo)} 篇导进「{name}」的飞书表: 一篇一行, 正文在「{col}」那一列, 每行都带稿件 ID。"
                   + tail + _columns_added(added))
    else:
        message = (f"这 {len(todo)} 篇之前已经提交到「{name}」的飞书表过一次(飞书认出是同一批), 这次没有重复建行。"
                   "请用户在飞书表里看一眼这几篇在不在; 不在的话告诉负责人。" + tail + _columns_added(added))
    extra: dict = {"added_columns": added} if added else {}
    if via is None and writer_why is not None:
        # 「撰稿人」那一格没填: 行照建, 照实说一句(同封面文案; 写了的时候不多这一句: 表里原来就有这一列时 message 一字不变, 这次建的列由 _columns_added 说)
        message += MSG_WRITER_NOT_WRITTEN.format(n=len(todo), why=WRITER_WHY[writer_why])
        extra["writer_not_written"] = len(todo)
    if via is None and covered and cover_why is not None:
        # 封面文案没地方写: 行照建、这一格不写, 照实说一句(不叫人建列、不叫人手贴)
        message += MSG_COVER_NOT_WRITTEN.format(n=covered, why=COVER_WHY[cover_why])
        extra["cover_not_written"] = covered
    if not ledger_ok:
        message += MSG_LEDGER_WARNING
        extra["ledger_warning"] = MSG_LEDGER_WARNING
    return _done("exported" if via is None else "already_submitted", message, len(todo) if via is None else 0, base,
                 [_row(p, "already_exported") if p["ledger"] is not None else
                  _row(p, "created" if via is None else "already_submitted", rid_of.get(p["vid"])) for p in picked],
                 OK_NEXT_STEP, **extra)


def _tail(*, done: int = 0, missing: int = 0, ingest: int = 0, superseded: int = 0, earlier: int = 0) -> str:
    """message 后面跟的几句: 跳过的、没找到的、旧版的、上一版导出过的。没有的不说。"""
    out = []
    if done:
        out.append(f"另有 {done} 篇之前导出过, 这次跳过了, 没有重复建行。")
    if missing:
        out.append(f"点名的 {missing} 篇没找到(不属于这个项目, 或者还没存档), 没有导出。")
    if ingest:
        out.append(f"{ingest} 篇是从已发的帖补录进来的, 不导出。")
    if superseded:
        out.append(f"其中 {superseded} 篇后来改过重存, 这次照点名的那一版导出的, 不是最新的一版; 要最新的用最近一次 "
                   "score_drafts 返回的 version_ids 再导。")
    if earlier:
        out.append(f"其中 {earlier} 篇的上一版之前导出过: 这次另建了一行, 飞书里旧的那一行还在(写作台不改不删飞书里已有的行), "
                   "请用户把旧的那一行删掉。")
    return "".join(out)


def _record_ledger(client, pid: str, entries: dict[str, dict], t8: str) -> bool:
    """把这次导出的几版记进各自 batch 的台账(``batches.params.feishu_export.rows``, 记在这次的目标表那一份里, 别的表的
    原样留着; 写回时一律是 ``_ledger_tables`` 的形状)。拿项目写锁、锁里重读再并: 存档那条路
    (改稿重存记话题 / 评论)也是读、并、写这一列, 不排在同一个队里会互相盖掉。``feishu_export`` 里别的键(重导盐)原样留着;
    悬着的提交(``_pending``)里同一张表、含这次记上的版本的那几条就此结了, 一并清掉。
    记不上回 False, **不抛**; 日志里只有异常的类型和错误码(``_exc_label``)。"""
    try:
        with core._project_write_lock(client, pid, f"feishu-export:{uuid.uuid4().hex[:8]}"):
            current = store.batch_params(client, list(entries))
            recorded = {vid for new in entries.values() for vid in new}
            for bid, new in entries.items():
                rec = (current.get(bid) or {}).get(LEDGER_KEY)
                rec = {k: v for k, v in rec.items() if k != PENDING_KEY} if isinstance(rec, dict) else {}
                left = [r for r in _pending(current.get(bid)) if r["target"] != t8 or not recorded & set(r["versions"])]
                tables = _ledger_tables(current.get(bid))
                tables[t8] = {**tables.get(t8, {}), **new}
                store.merge_batch_params(client, bid, {LEDGER_KEY: {
                    **rec, **({PENDING_KEY: left} if left else {}), "rows": tables}})
        return True
    except Exception as exc:                            # noqa: BLE001 — 行已经建了, 这里只能照实报
        logger.error("export_to_feishu: 飞书里的行建好了, 台账没记上 (project=%s batches=%d): %s", pid[:8], len(entries),
                     _exc_label(exc))
        return False


def _record_pending(client, pid: str, todo: list[dict], t8: str, at: str) -> bool:
    """建行那一步不确定建进去没有: 把这一次记成一条悬着的提交(``_pending``), 涉及的每个批里都记同样的一条(整组 version id、
    目标表代号、时刻; 同一组已经记着的换成这一条)。之后有重叠又不是同一组的导出先不建行(见 ``_export``)。同 ``_record_ledger``
    拿项目写锁、锁里重读再并。记不上回 False, **不抛**: 调用方照旧回「不确定」的那个结果, 只是少了这一道拦。"""
    batch_ids = sorted({p["bid"] for p in todo})
    # 照送去的先后记, 不排序: 回给模型的 retry_version_ids 就是这一串, 上次其实没建进去时照它重导, 表里这一组行的先后要和
    # 原来一样(照写手点名的先后 / 照存档时记的先后)。是不是同一组一律按集合比, 不看先后。
    new = {"versions": [p["vid"] for p in todo], "target": t8, "at": at}
    try:
        with core._project_write_lock(client, pid, f"feishu-export:{uuid.uuid4().hex[:8]}"):
            current = store.batch_params(client, batch_ids)
            for bid in batch_ids:
                rec = (current.get(bid) or {}).get(LEDGER_KEY)
                keep = [r for r in _pending(current.get(bid))
                        if r["target"] != t8 or set(r["versions"]) != set(new["versions"])]
                store.merge_batch_params(client, bid, {LEDGER_KEY: {
                    **(rec if isinstance(rec, dict) else {}), PENDING_KEY: keep + [new]}})
        return True
    except Exception as exc:                            # noqa: BLE001 — 记不上不能让这次的结果变得更糟
        logger.error("export_to_feishu: 不确定建进去没有的这一次没记上, 之后换一组有重叠的再导拦不住 (project=%s batches=%d): %s",
                     pid[:8], len(batch_ids), _exc_label(exc))
        return False


# ══════════════════════════════════════════════════════════════════════
# export-audit：只读巡检未配导出项目 + 钥匙撰稿人名字（2026-12-15 加，0 元 / 0 写）
# ══════════════════════════════════════════════════════════════════════

def _mask4(value) -> str:
    text = str(value or "")
    return (text[:4] + "***") if len(text) > 4 else "***"


def _short_code(tv_project_id: str) -> str:
    text = str(tv_project_id or "").strip()
    return re.split(r"[_\-\s]+", text, maxsplit=1)[0].upper() if text else ""


_PLACEHOLDER_NAME_MARKS = ("<", ">", "＜", "＞", "xxx", "示例", "your", "默认", "占位", "…", "...")


def _name_flags(name: str) -> list[str]:
    cleaned = " ".join(str(name or "").split())
    if not cleaned:
        return ["名字为空"]
    low = cleaned.casefold()
    if low in ("default", "dev") or any(mark in low for mark in _PLACEHOLDER_NAME_MARKS):
        return ["疑似默认占位符"]
    return []


def _audit_keys(env=None) -> dict:
    """只读核对 DESKCORE_KEYS：只回短指纹 → name | team_rule_admin，绝不回原始 key / 原始环境变量。"""
    from . import identity
    env = os.environ if env is None else env
    raw = (env.get("DESKCORE_KEYS") or "").strip()
    errors: list[str] = []
    if not raw:
        if (env.get("DESKCORE_API_KEY") or "").strip():
            single = env.get("DESKCORE_API_KEY")
            fp = identity.key_fingerprint(single)
            return {"configured": True, "mode": "single", "keys": [{
                "fingerprint": fp, "name": "default", "team_rule_admin": True,
                "flags": ["疑似默认占位符"]}], "duplicate_names": {}, "errors": []}
        return {"configured": False, "mode": "none", "keys": [], "duplicate_names": {},
                "errors": ["DESKCORE_KEYS 未设置"]}
    try:
        parsed = json.loads(raw)
    except Exception as exc:                            # noqa: BLE001
        return {"configured": True, "mode": "invalid", "keys": [], "duplicate_names": {},
                "errors": [f"DESKCORE_KEYS JSON 解析失败（{type(exc).__name__}）"]}
    if not isinstance(parsed, dict):
        return {"configured": True, "mode": "invalid", "keys": [], "duplicate_names": {},
                "errors": ["DESKCORE_KEYS 不是 JSON 对象"]}
    entries = []
    for key, entry in parsed.items():
        if not isinstance(entry, dict):
            errors.append("DESKCORE_KEYS 有一条的值不是对象（已跳过）")
            continue
        entries.append((key, entry))
    names = [" ".join(str((entry or {}).get("name") or "").split()) for _k, entry in entries]
    name_counts: dict[str, int] = {}
    for name in names:
        if name:
            name_counts[name] = name_counts.get(name, 0) + 1
    keys = []
    for (key, entry), name in zip(entries, names):
        user_id = str(entry.get("user_id") or "").strip()
        team_id = str(entry.get("team_id") or user_id).strip()
        if "team_rule_admin" in entry and entry.get("team_rule_admin") is not None:
            admin = bool(entry.get("team_rule_admin"))
        else:
            admin = bool(user_id) and team_id == user_id
        flags = _name_flags(name)
        if name and name_counts.get(name, 0) > 1:
            flags.append("跨钥匙重名")
        keys.append({"fingerprint": identity.key_fingerprint(key), "name": name,
                     "team_rule_admin": admin, "flags": flags})
    duplicates = {n: c for n, c in name_counts.items() if c > 1}
    return {"configured": True, "mode": "keys", "keys": keys, "duplicate_names": duplicates,
            "errors": errors}


def _batch_activity(client, project_ids: list[str]) -> tuple[dict[str, dict], set[str]]:
    """只读批量取每个项目的成稿批次数与最近一批日期（UTC YYYY-MM-DD；不读标题）。

    只选 project_id, created_at；排除 TV 补录副本（params.source = ingest，照 store 的写法用服务端谓词），
    按 <=100 个 id 分批、分页。返回 (stats, unknown_ids)：某批查询失败（含后页失败）时把该批 project_id
    全记入 unknown_ids，调用方不得把「没查到」当成「0 批」来给归档建议。"""
    ids = sorted({str(pid) for pid in (project_ids or ()) if pid})
    stats: dict[str, dict] = {}
    unknown: set[str] = set()
    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]
        try:
            rows = store._paged(lambda off, lim, chunk=chunk: (
                client.table("batches").select("project_id, created_at")
                      .in_("project_id", list(chunk))
                      .or_("params->>source.is.null,params->>source.neq.ingest")
                      .order("id").range(off, off + lim - 1)))
        except Exception:                               # noqa: BLE001 — 查询失败标 unknown，不伪造 0 批
            logger.warning("export_audit: batches lookup failed")
            unknown.update(str(c) for c in chunk)
            continue
        for row in rows:
            pid = str(row.get("project_id") or "")
            if not pid:
                continue
            slot = stats.setdefault(pid, {"batch_count": 0, "last_batch_date": None})
            slot["batch_count"] += 1
            created = str(row.get("created_at") or "")[:10]
            if created and (slot["last_batch_date"] is None or created > slot["last_batch_date"]):
                slot["last_batch_date"] = created
    return stats, unknown


def _triage_hint(batch_count: int, last_date: str | None, today) -> str:
    """未配导出目标的活跃项目 → 只读分诊建议（0 批 / 超 30 天未写 / 近期在写）。"""
    if batch_count == 0:
        return "0 批成稿 → 候选归档"
    if last_date:
        try:
            days = (today - datetime.strptime(last_date, "%Y-%m-%d").date()).days
        except ValueError:
            days = None
        if days is not None and days > 30:
            return f"{batch_count} 批 / 最近 {last_date}（超 30 天未写）→ 核实停投归档"
        return f"{batch_count} 批 / 最近 {last_date}（近期在写）→ 优先核实补绑"
    return f"{batch_count} 批（近期在写）→ 优先核实补绑"


def export_audit(client, *, env=None, today=None) -> dict:
    """只读巡检（0 写 / 0 额外付费请求）：
    ① tv_project_map 中所有活跃绑定项目 vs projects.default_params.feishu_export，按项目代号列出已配 / 未配；
    ② 当前 DESKCORE_KEYS 的短指纹 → name | team_rule_admin，标出空名 / 疑似占位 / 跨钥匙重名；
    ③ 只读成稿活跃度（batch_count + last_batch_date，不含标题/人名，排除 TV 补录副本）与未配项目的 triage_hint；
    ④ by_code 跨期汇总消除同代号多 phase 的归类歧义。
    表标识只回前 4 位打码；原始 key 字符串绝不出现在返回值里。"""
    env = os.environ if env is None else env
    today = today or datetime.now(timezone.utc).date()
    rows = store.tv_project_map(client)
    rows = [r for r in rows if str(r.get("project_id") or "").strip()]
    pids = sorted({str(r["project_id"]) for r in rows})
    by_id = {str(p.get("id")): p for p in store.projects_by_ids(client, pids)}
    activity, unknown_activity = _batch_activity(client, list(by_id))
    projects = []
    skipped_archived = 0
    for r in sorted(rows, key=lambda x: (str(x.get("tv_project_id") or ""), str(x.get("project_id") or ""))):
        pid = str(r["project_id"])
        proj = by_id.get(pid)
        if proj is None:
            continue
        if core.project_archived(proj):
            skipped_archived += 1
            continue
        tv_id = str(r.get("tv_project_id") or "")
        code = _short_code(tv_id)
        try:
            target = target_of(proj)
            broken = False
        except (TargetError, delivery.TemplateError):
            target, broken = None, True
        configured = target is not None
        act_unknown = pid in unknown_activity
        if act_unknown:
            act = {"batch_count": None, "last_batch_date": None}
            hint = "" if configured else "批次活跃度未查到 → 暂缓归档"
        else:
            act = activity.get(pid) or {"batch_count": 0, "last_batch_date": None}
            hint = "" if configured else _triage_hint(act["batch_count"], act["last_batch_date"], today)
        item = {"tv_project_id": tv_id, "project_code": code, "project_id": pid,
                "project_id_short": pid[:8],
                "ingest_target": bool(r.get("ingest_target")),
                "project_name": str(proj.get("name") or ""), "export_configured": configured,
                "config_broken": broken, "target_code": _target8(target) if target else None,
                "app_token_masked": _mask4(target["app_token"]) if target else None,
                "table_id_masked": _mask4(target["table_id"]) if target else None,
                "content_column": target["content_column"] if target else None,
                "batch_count": act["batch_count"], "last_batch_date": act["last_batch_date"],
                "activity_known": not act_unknown,
                "triage_hint": hint}
        projects.append(item)
    by_tv: dict[str, dict] = {}
    for p in projects:
        slot = by_tv.setdefault(p["tv_project_id"], {"code": p["project_code"], "total": 0,
                                                     "configured": 0})
        slot["total"] += 1
        slot["configured"] += 1 if p["export_configured"] else 0
    by_code: dict[str, dict] = {}
    for tv_id, slot in sorted(by_tv.items()):
        code = slot["code"]
        if not code:
            continue
        bucket = by_code.setdefault(code, {"code": code, "total": 0, "configured": 0, "phases": []})
        bucket["total"] += slot["total"]
        bucket["configured"] += slot["configured"]
        bucket["phases"].append({"tv_project_id": tv_id, "total": slot["total"],
                                 "configured": slot["configured"]})
    for bucket in by_code.values():
        if bucket["configured"] == 0:
            bucket["state"] = "未配"
        elif bucket["configured"] < bucket["total"]:
            bucket["state"] = "部分已配"
        else:
            bucket["state"] = "已配"
    missing_codes = sorted({slot["code"] for slot in by_tv.values()
                            if slot["code"] and slot["configured"] == 0})
    partial_codes = sorted({slot["code"] for slot in by_tv.values()
                            if slot["code"] and 0 < slot["configured"] < slot["total"]})
    keys = _audit_keys(env)
    return {"projects": projects, "missing_export_codes": missing_codes,
            "partial_export_codes": partial_codes, "by_tv": by_tv, "by_code": by_code,
            "skipped_archived": skipped_archived, "keys": keys}


def format_export_audit(result: dict) -> str:
    projects = result.get("projects") or []
    lines = ["== 活跃绑定项目导出目标核查（只读，0 元）=="]
    if not projects:
        lines.append("（tv_project_map 里没有活跃绑定项目）")
    for p in projects:
        status = "[已配导出目标]" if p["export_configured"] else "[未配导出目标]"
        tail = ""
        if p["export_configured"]:
            tail = (f" 目标代号={p['target_code']} app_token={p['app_token_masked']} "
                    f"table_id={p['table_id_masked']} 正文列={p['content_column']}")
        elif p.get("config_broken"):
            tail = " （配置解析失败）"
        short = p.get("project_id_short") or str(p.get("project_id") or "")[:8]
        if p.get("activity_known") is False:
            act = " 批次=未查到"
        else:
            act = f" 批次={p.get('batch_count', 0)} 最近={p.get('last_batch_date') or '-'}"
        hint = f" | {p.get('triage_hint')}" if p.get("triage_hint") else ""
        lines.append(f"- {p['tv_project_id']}（代号 {p['project_code'] or '-'} / pid {short}） "
                     f"{status}{tail}{act if not p['export_configured'] else ''}{hint}")
    by_tv = result.get("by_tv") or {}
    if by_tv:
        lines.append("")
        lines.append("按项目代号汇总（绑定项目数：已配 / 总数）：")
        for tv_id, slot in sorted(by_tv.items()):
            if slot["configured"] == slot["total"]:
                st = "[已配导出目标]"
            elif slot["configured"] == 0:
                st = "[未配导出目标]"
            else:
                st = "[部分已配]"
            lines.append(f"- {slot['code'] or tv_id}（{tv_id}） {st} {slot['configured']}/{slot['total']}")
    by_code = result.get("by_code") or {}
    if by_code:
        lines.append("")
        lines.append("按短代号跨期汇总（合并 phase；消除同代号多期歧义）：")
        for code, bucket in sorted(by_code.items()):
            phases = "、".join(
                f"{ph['tv_project_id']} {ph['configured']}/{ph['total']}" for ph in bucket.get("phases") or [])
            lines.append(f"- {code} [{bucket.get('state', '')}] {bucket['configured']}/{bucket['total']}"
                         f"（{phases}）")
    missing = result.get("missing_export_codes") or []
    partial = result.get("partial_export_codes") or []
    lines.append("")
    if missing:
        lines.append(f"尚未登记飞书导出目标的活跃项目代号清单（{len(missing)} 个）：{'、'.join(missing)}")
    else:
        lines.append("尚未登记飞书导出目标的活跃项目代号清单（0 个）：（无）")
    if partial:
        lines.append(f"仅部分绑定项目已配导出目标的代号（{len(partial)} 个）：{'、'.join(partial)}")
    keys = result.get("keys") or {}
    lines.append("")
    lines.append("== 钥匙核对（DESKCORE_KEYS；仅短指纹，不打印原始 key） ==")
    key_rows = keys.get("keys") or []
    if not keys.get("configured"):
        lines.append("DESKCORE_KEYS 未设置。")
    for k in key_rows:
        fp = k.get("fingerprint") or "（无指纹）"
        name = k.get("name") or "（空）"
        flag_text = (" | ⚠ " + "、".join(k["flags"])) if k.get("flags") else " | 正常"
        lines.append(f"- {fp} → {name} | team_rule_admin={bool(k.get('team_rule_admin'))}{flag_text}")
    for err in keys.get("errors") or []:
        lines.append(f"⚠ {err}")
    duplicates = keys.get("duplicate_names") or {}
    if duplicates:
        lines.append("⚠ 跨钥匙重名：" + "、".join(f"{n}（{c} 把）" for n, c in sorted(duplicates.items())))
    return "\n".join(lines)


def export_audit_cli(client, *, env=None) -> int:
    """``python -m deskcore.cli export-audit``：只读巡检，把脱敏结果打到终端。"""
    try:
        result = export_audit(client, env=env)
    except Exception as exc:                            # noqa: BLE001 — 不带表里的字 / 原始报错正文
        print(f"export-audit 失败：{type(exc).__name__}")
        return 1
    print(format_export_audit(result))
    return 0


# ══════════════════════════════════════════════════════════════════════
# D-232 W3/W4: 活跃写稿项目齐套巡检 desk-readiness(只读, 0 模型费用)
# ══════════════════════════════════════════════════════════════════════

DESK_READINESS_READY = "ready"
DESK_READINESS_UNMAPPED = "UNMAPPED"
DESK_READINESS_TOOLS = ("open_project", "score_drafts", "commit_drafts")
# 「规则池过大、建议瘦身」和 rule-audit / 规定页同一条线(ruleaudit.SLIM_THRESHOLD, ≥ 30 条, D-232): 原来这里另设 > 40,
# 同一个项目 rule-audit 说该瘦身、desk-readiness 却显示正常(ROC1.0 审查)。
DESK_READINESS_SLIM_RULES = SLIM_THRESHOLD


def _recent_desk_activity(client, *, days: int = 14, now: datetime | None = None) -> tuple[dict[str, dict], dict[str, tuple[str, bool]], set[str], dict[str, bool]]:
    """近 N 天 DSH 真实写稿活跃度: 成稿批数(排除 params.source == 'ingest')、成稿篇数、工具调用留痕里出现过的项目。

    返回 ``(stats, batch_info, opened_pids, errors)``:
      stats: pid -> {batches, drafts, opened}; batch_info: batch_id -> (project_id, ingest);
      opened_pids: 近 N 天 open_project / score_drafts / commit_drafts 留痕出现过的 pid(含 meta.project8 待匹配的放 errors? 不)。
    """
    days = max(1, int(days))
    now_dt = now or datetime.now(timezone.utc)
    since = (now_dt - timedelta(days=days)).isoformat()
    stats: dict[str, dict] = {}
    batch_info: dict[str, tuple[str, bool]] = {}
    opened: set[str] = set()
    errors: dict[str, bool] = {}

    def slot(pid: str) -> dict:
        return stats.setdefault(pid, {"batches": 0, "drafts": 0, "opened": False})

    # 1) batches: 窗口内真实新建的成稿批(排除 ingest 补录)
    try:
        rows = list(store._paged(lambda off, lim: (
            client.table("batches").select("id, project_id, created_at, params")
                  .gte("created_at", since).order("id").range(off, off + lim - 1))))
    except Exception as exc:                            # noqa: BLE001
        logger.warning("desk_readiness: batches lookup failed (%s)", type(exc).__name__)
        errors["batches"] = True
        rows = []
    for r in rows:
        bid, pid = str(r.get("id") or ""), str(r.get("project_id") or "")
        params = r.get("params")
        if isinstance(params, str):
            try:
                params = json.loads(params)
            except ValueError:
                params = {}
        ingest = str((params if isinstance(params, dict) else {}).get("source") or "") == "ingest"
        if bid:
            batch_info[bid] = (pid, ingest)
        if pid and not ingest:
            s = slot(pid)
            s["batches"] += 1

    # 2) versions: 窗口内的成稿篇数(经 items -> batches 归到项目; 同样排除 ingest 批)
    try:
        vrows = list(store._paged(lambda off, lim: (
            client.table("versions").select("id, item_id, created_at")
                  .gte("created_at", since).order("id").range(off, off + lim - 1))))
        item_ids = sorted({str(v.get("item_id") or "") for v in vrows if v.get("item_id")})
        item_batch: dict[str, str] = {}
        for i in range(0, len(item_ids), 100):
            chunk = item_ids[i:i + 100]
            got = (client.table("items").select("id, batch_id").in_("id", chunk).execute()).data or []
            for it in got:
                if it.get("id") and it.get("batch_id"):
                    item_batch[str(it["id"])] = str(it["batch_id"])
        missing_bids = sorted({b for b in item_batch.values() if b not in batch_info})
        for i in range(0, len(missing_bids), 100):
            chunk = missing_bids[i:i + 100]
            got = (client.table("batches").select("id, project_id, params").in_("id", chunk).execute()).data or []
            for b in got:
                bid, pid = str(b.get("id") or ""), str(b.get("project_id") or "")
                params = b.get("params")
                if isinstance(params, str):
                    try:
                        params = json.loads(params)
                    except ValueError:
                        params = {}
                ingest = str((params if isinstance(params, dict) else {}).get("source") or "") == "ingest"
                if bid:
                    batch_info[bid] = (pid, ingest)
        for v in vrows:
            bid = item_batch.get(str(v.get("item_id") or ""))
            pid, ingest = batch_info.get(bid or "", ("", False))
            if pid and not ingest:
                slot(pid)["drafts"] += 1
    except Exception as exc:                            # noqa: BLE001
        logger.warning("desk_readiness: versions/items lookup failed (%s)", type(exc).__name__)
        errors["drafts"] = True

    # 3) 工具调用留痕: 近 N 天真实 open_project / score_drafts / commit_drafts(0 元, 纯只读)
    try:
        mrows = list(store._paged(lambda off, lim: (
            client.table("batch_metrics").select("id, project_id, created_at, meta")
                  .eq("meta->>mode", "tool_call").gte("created_at", since)
                  .order("id").range(off, off + lim - 1))))
        for r in mrows:
            meta = r.get("meta")
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except ValueError:
                    meta = {}
            if not isinstance(meta, dict) or meta.get("mode") != "tool_call":
                continue
            if str(meta.get("tool") or "") not in DESK_READINESS_TOOLS:
                continue
            pid = str(r.get("project_id") or "").strip()
            if pid:
                opened.add(pid)
                slot(pid)["opened"] = True
    except Exception as exc:                            # noqa: BLE001
        logger.warning("desk_readiness: tool call log lookup failed (%s)", type(exc).__name__)
        errors["opened"] = True
    return stats, batch_info, opened, errors


def desk_readiness(client, *, days: int = 14, now: datetime | None = None) -> dict:
    """活跃写稿项目「背景卡 + 飞书导出 + 规则池」齐套巡检(D-232 W3/W4)。

    活跃项目 = 近 ``days`` 天真实产出过成稿批(排除 ingest) 或 open_project / score_drafts / commit_drafts 留痕里出现过的
    项目(不只 tv_project_map 已登记项目, 能抓出未入映射表的野生活跃工作区)。只读、脱敏输出 pid 短号, 不带项目名/品牌/
    原文/表标识全量。"""
    days = max(1, int(days))
    now_dt = now or datetime.now(timezone.utc)
    since = (now_dt - timedelta(days=days)).isoformat()
    stats, _bth, opened, errors = _recent_desk_activity(client, days=days, now=now_dt)

    # 项目行(取 id/name/brand/owner_id/default_params; 名字/brand 不打印, 只用于判断归档与 owner)
    projects: dict[str, dict] = {}
    try:
        rows = list(store._paged(lambda off, lim: (
            client.table("projects").select("id, name, brand, owner_id, default_params")
                  .order("id").range(off, off + lim - 1))))
        for r in rows:
            pid = str(r.get("id") or "")
            if pid:
                projects[pid] = r
    except Exception as exc:                            # noqa: BLE001
        logger.warning("desk_readiness: projects lookup failed (%s)", type(exc).__name__)
        errors["projects"] = True

    # tv_project_map: pid -> [tv ids]
    tv_by_pid: dict[str, list[str]] = {}
    try:
        for m in store.tv_project_map(client):
            pid = str(m.get("project_id") or "").strip()
            tv = str(m.get("tv_project_id") or "").strip()
            if pid and tv:
                tv_by_pid.setdefault(pid, []).append(tv)
    except Exception as exc:                            # noqa: BLE001
        logger.warning("desk_readiness: tv_project_map lookup failed (%s)", type(exc).__name__)
        errors["tv_map"] = True

    # 活跃 pid 并集: 有真实存稿/开项目留痕; 工具留痕里带 open_project 的项目也算
    active_pids = {pid for pid, s in stats.items() if s["batches"] or s["drafts"] or s["opened"]}
    active_pids |= {pid for pid in opened if pid}
    active_pids = {pid for pid in active_pids if pid in projects}
    skipped_archived = 0
    items: list[dict] = []
    for pid in sorted(active_pids):
        proj = projects[pid]
        if core.project_archived(proj):
            skipped_archived += 1
            continue
        s = stats.get(pid) or {"batches": 0, "drafts": 0, "opened": False}
        tvs = sorted(set(tv_by_pid.get(pid) or []))
        tv_code = _short_code(tvs[0]) if tvs else DESK_READINESS_UNMAPPED
        # 背景卡状态
        ctx_status, ctx_version = "none", None
        try:
            cur = store.current_context(client, pid)
            ready, opened_ctx, failed = cur.get("ready"), cur.get("open"), cur.get("failed")
            if ready is not None:
                ctx_status, ctx_version = DESK_READINESS_READY, ready.get("version")
            elif opened_ctx is not None:
                ctx_status = str(opened_ctx.get("status") or "pending")
            elif failed is not None:
                ctx_status = "failed"
        except Exception as exc:                        # noqa: BLE001
            if not store.context_table_missing(exc):
                ctx_status = "unavailable"
        # 飞书导出目标
        try:
            target, broken = target_of(proj), False
        except (TargetError, delivery.TemplateError):
            target, broken = None, True
        configured = target is not None
        target_short = _target8(target) if target else None
        # 活跃规则数(0 模型费用; 与简报同一个池子: confirmed + 未静音)
        owner = str(proj.get("owner_id") or "")
        rules_hard = rules_soft = None
        if owner:
            try:
                hard, soft = store.shared_memories(client, pid, owner, team_id=owner, vectors=False)
                rules_hard, rules_soft = len(hard), len(soft)
            except Exception as exc:                    # noqa: BLE001
                logger.warning("desk_readiness: rules lookup failed (project=%s, %s)", pid[:8], type(exc).__name__)
        total_rules = (rules_hard + rules_soft) if rules_hard is not None else None
        items.append({
            "project_id_short": pid[:8],
            "tv_project_code": tv_code,
            "tv_mapped": bool(tvs),
            "batches_14d": s["batches"], "drafts_14d": s["drafts"], "opened_14d": bool(s["opened"]),
            "context_status": ctx_status, "context_version": ctx_version,
            "context_ready": ctx_status == DESK_READINESS_READY,
            "export_configured": configured, "export_target_short": target_short,
            "export_config_broken": broken,
            "rules_hard": rules_hard, "rules_soft": rules_soft, "rules_total": total_rules,
            "slimming_warning": bool(total_rules is not None and total_rules >= DESK_READINESS_SLIM_RULES),
            "needs_context": ctx_status != DESK_READINESS_READY,
            "needs_export": not configured,
        })
    items.sort(key=lambda x: (-x["batches_14d"], -x["drafts_14d"], x["project_id_short"]))
    n = len(items)
    ctx_ready = sum(1 for x in items if x["context_ready"])
    export_ok = sum(1 for x in items if x["export_configured"])
    unmapped = [x["project_id_short"] for x in items if x["tv_project_code"] == DESK_READINESS_UNMAPPED]
    missing_context = [x["project_id_short"] for x in items if x["needs_context"]]
    missing_export = [x["project_id_short"] for x in items if x["needs_export"]]
    slim = [x["project_id_short"] for x in items if x["slimming_warning"]]
    return {
        "days": days, "since": since, "projects": items,
        "summary": {
            "active_projects": n,
            "context_ready": ctx_ready,
            "context_missing": n - ctx_ready,
            "context_ready_rate": round(ctx_ready / n, 4) if n else None,
            "export_configured": export_ok,
            "export_missing": n - export_ok,
            "export_configured_rate": round(export_ok / n, 4) if n else None,
            "both_ready": sum(1 for x in items if x["context_ready"] and x["export_configured"]),
            "unmapped_projects": len(unmapped),
        },
        "unmapped_project_ids": unmapped,
        "missing_context_ids": missing_context,
        "missing_export_ids": missing_export,
        "slimming_project_ids": slim,
        # 规则数的口径: 按 owner 取的 shared_memories, 其他写手的个人规则不算在内(同 rule-audit)
        "rules_scope": POOL_SCOPE,
        "rules_scope_note": POOL_SCOPE_NOTE,
        "skipped_archived": skipped_archived,
        "activity_errors": sorted(errors),
    }


def format_desk_readiness(result: dict) -> str:
    projects = result.get("projects") or []
    days = result.get("days") or 14
    lines = [f"== DSH 活跃写稿项目齐套巡检（近 {days} 天，只读，0 元；pid 短号脱敏）=="]
    if not projects:
        lines.append("（近 %d 天没有活跃写稿项目）" % days)
    for p in projects:
        maps = p.get("tv_project_code") or DESK_READINESS_UNMAPPED
        if p.get("context_status") == DESK_READINESS_READY:
            ctx = f"背景卡 ready v{p.get('context_version')}"
        else:
            ctx = f"背景卡 {p.get('context_status') or 'none'}"
        exp = (f"飞书导出 已配 {p.get('export_target_short') or '-'}" if p.get("export_configured")
               else "飞书导出 未配" + ("(配置解析失败)" if p.get("export_config_broken") else ""))
        if p.get("rules_total") is None:
            rule_text = "规则 未读到"
        else:
            rule_text = f"规则 硬{p.get('rules_hard')}/软{p.get('rules_soft')}"
            if p.get("slimming_warning"):
                rule_text += f"(≥{DESK_READINESS_SLIM_RULES} 建议瘦身)"
        flags = []
        if p.get("needs_context"):
            flags.append("需补背景卡")
        if p.get("needs_export"):
            flags.append("需配导出")
        lines.append(f"- {p.get('project_id_short')} | 代号 {maps} | 存稿 {p.get('batches_14d')} 批/"
                     f"{p.get('drafts_14d')} 篇 | {ctx} | {exp} | {rule_text}"
                     + (f" | [{' / '.join(flags)}]" if flags else ""))
    s = result.get("summary") or {}
    lines.append("")
    lines.append(f"汇总：活跃项目 {s.get('active_projects', 0)} 个；背景卡 ready {s.get('context_ready', 0)}/"
                 f"{s.get('active_projects', 0)}（缺卡 {s.get('context_missing', 0)}）；"
                 f"飞书导出已配 {s.get('export_configured', 0)}/{s.get('active_projects', 0)}"
                 f"（未配 {s.get('export_missing', 0)}）；两边都齐 {s.get('both_ready', 0)}；"
                 f"未入映射 {s.get('unmapped_projects', 0)}")
    if result.get("unmapped_project_ids"):
        lines.append("未入 tv_project_map 的活跃项目（pid 短号）：" + "、".join(result["unmapped_project_ids"]))
    if result.get("missing_context_ids"):
        lines.append("缺 ready 背景卡（pid 短号）：" + "、".join(result["missing_context_ids"]))
    if result.get("missing_export_ids"):
        lines.append("未配飞书导出（pid 短号）：" + "、".join(result["missing_export_ids"]))
    if result.get("slimming_project_ids"):
        lines.append(f"规则池 ≥{DESK_READINESS_SLIM_RULES} 条建议瘦身（pid 短号）：" + "、".join(result["slimming_project_ids"]))
    if projects:
        lines.append("规则数口径：" + str(result.get("rules_scope_note") or POOL_SCOPE_NOTE))
    if result.get("activity_errors"):
        lines.append("部分读数失败（不伪造 0）：" + "、".join(result["activity_errors"]))
    return "\n".join(lines)


def desk_readiness_cli(client, *, days: int = 14, as_json: bool = False, now: datetime | None = None) -> int:
    """``python -m deskcore.cli desk-readiness [--days 14] [--json]``：只读齐套巡检，脱敏输出。"""
    try:
        result = desk_readiness(client, days=days, now=now)
    except Exception as exc:                            # noqa: BLE001 — 不带原始报错正文
        print(f"desk-readiness 失败：{type(exc).__name__}")
        return 1
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        print(format_desk_readiness(result))
    return 0
